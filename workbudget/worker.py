"""Durable, coalescing requests. Only names from the user's config are executable."""

import os
import subprocess as sp
import sys
import time
from pathlib import Path
from uuid import uuid4

from . import controls, demand, queue, results
from .queue import put, stat, ticket, tx
from .windows import birth, cancel, cancellation


def enqueue(db, tasks, name):
    if name not in tasks:
        raise ValueError(f"Unknown task: {name}")
    task = tasks[name]
    now = time.time()
    with tx(db):
        due = max(now + task.delay, stat(db, "done:" + name) + task.cooldown)
        if db.execute("SELECT 1 FROM inbox WHERE name=?", (name,)).fetchone():
            put(db, "merged", stat(db, "merged") + 1)
        db.execute(
            """INSERT INTO inbox VALUES(?,1,?,?,0)
                    ON CONFLICT(name) DO UPDATE SET seq=seq+1""",
            (name, now, due),
        )
        # A repeated request must include any newer pending prerequisite. If the
        # prerequisite arrives later, wait for its first pass without submitting it.
        db.executemany(
            """INSERT OR REPLACE INTO dependencies(task,prerequisite,required)
               VALUES(?,?,coalesce((SELECT seq FROM inbox WHERE name=?),1))""",
            [(name, p, p) for p in task.after],
        )


def finish(db, tasks, row, rc, *, ident=None, metrics=(0, 0, 0, 0), ended=None):
    """Acknowledge exactly the admitted generation as its ticket is released."""
    with tx(db):
        if ident is not None and not queue.record_completion(
            db, ident, rc, metrics, named=True, ended=ended
        ):
            return  # The task launcher already acknowledged this attempt.
        task = tasks.get(row["name"])
        delay = max(task.cooldown, task.delay) if task else 0
        acknowledge(db, row, rc, time.time() if ended is None else ended, delay)


def acknowledge(db, row, rc, ended, delay):
    name = row["name"]
    if rc:
        retry(db, name, row["failures"])
        return
    put(db, "done:" + name, ended)
    db.execute(
        "UPDATE dependencies SET required=0 WHERE prerequisite=? AND required<=?",
        (name, row["seq"]),
    )
    if db.execute("DELETE FROM inbox WHERE name=? AND seq=?", (name, row["seq"])).rowcount:
        db.execute("DELETE FROM dependencies WHERE task=?", (name,))
        return
    # A request arrived while this generation was running.
    db.execute(
        "UPDATE inbox SET first=?,due=?,failures=0 WHERE name=?",
        (ended, ended + delay, name),
    )


def retry(db, name, failures):
    backoff = min(1800, 30 * 2 ** min(6, failures))
    db.execute(
        "UPDATE inbox SET failures=failures+1,due=? WHERE name=?", (time.time() + backoff, name)
    )


def ready(db, tasks, *, include_delayed=False):
    rows = {r["name"]: r for r in db.execute("SELECT * FROM inbox ORDER BY first,rowid")}
    satisfied = {
        (r["task"], r["prerequisite"])
        for r in db.execute("SELECT task,prerequisite FROM dependencies WHERE required=0")
    }
    for name, row in rows.items():
        if name not in tasks or (not include_delayed and row["due"] > time.time()):
            continue
        # A fresh burst after a successful prerequisite must not starve downstream work.
        if any(p in rows and (name, p) not in satisfied for p in tasks[name].after):
            continue
        yield row


def run_launcher(name, ident, seq):
    token = uuid4().hex
    script = str(Path(__file__).with_name("__main__.py"))
    cmd = [sys.executable, "-I", script, "_task", name, str(ident), str(seq), token]
    with cancellation(token) as event, sp.Popen(cmd, stdin=sp.DEVNULL) as child:
        try:
            while True:
                try:
                    return child.wait(timeout=0.1)
                except sp.TimeoutExpired:
                    continue
        except KeyboardInterrupt:
            cancel(event)
            # Let the launcher stop the command tree and commit its own result.
            child.wait()
            raise


def reconcile(db, ident, exit_code=1):
    """A launcher exit alone cannot prove that its command passed."""
    ticket_owner = db.execute("SELECT pid,born FROM tickets WHERE id=?", (ident,)).fetchone()
    if ticket_owner and ticket_owner["pid"] != os.getpid():
        # A venv redirector can exit while the interpreter still owns the slot.
        if birth(ticket_owner["pid"]) in (-1, ticket_owner["born"]):
            return None
    row = db.execute(
        """SELECT a.id,a.owner AS name,a.started,a.seq,i.failures
           FROM attempts a JOIN inbox i ON i.name=a.owner WHERE a.id=?""", (ident,)
    ).fetchone()
    if not row:
        return exit_code  # Already committed by the launcher.
    result = results.read(db, row, row["seq"])
    estimated = result is None
    if estimated:
        result = results.Result(exit_code or 1, (0, 0, 0, 0), queue.NOW(), 0)
    queue.record_completion(
        db, ident, result.rc, result.metrics, named=True, recovered=estimated, ended=result.ended
    )
    acknowledge(db, row, result.rc, result.ended, result.delay)
    return result.rc


def recover(db):
    """Account for dead launchers in the caller's transaction, even for obsolete tasks."""
    queue.reap(db)
    # If the dispatcher also died, no parent is left to receive the exit code.
    abandoned = db.execute(
        """SELECT a.id FROM attempts a
           WHERE NOT EXISTS (SELECT 1 FROM tickets t WHERE t.id=a.id)"""
    ).fetchall()
    for attempt in abandoned:
        reconcile(db, attempt["id"])


def restart_waits(db):
    """A long pause must not use up the time that tasks may wait for admission."""
    db.execute("DELETE FROM tickets WHERE pid=? AND priority=3 AND started IS NULL", (os.getpid(),))
    db.execute("DELETE FROM stats WHERE k GLOB 'waiting:*'")


def claim(db, policy, tasks, cpu):
    """Refresh ready tickets and reserve one slot in the same transaction."""
    recover(db)
    if controls.pause_end(db) > queue.NOW():
        restart_waits(db)
        return None, None, controls.PAUSED
    # Old profiles and newly configured edges can lack a requirement. Capture
    # the current generation once, preserving any progress already recorded.
    pending = dict(db.execute("SELECT name,seq FROM inbox"))
    db.executemany(
        "INSERT OR IGNORE INTO dependencies(task,prerequisite,required) VALUES(?,?,?)",
        (
            (name, p, pending.get(p, 1))
            for name in pending.keys() & tasks.keys()
            for p in tasks[name].after
        ),
    )
    active = set()
    waiting = {}
    for r in db.execute("SELECT * FROM tickets WHERE priority=3"):
        if r["started"] is not None:
            # A task can outlive its dispatcher and will acknowledge its own request.
            active.add(r["owner"])
        elif r["pid"] == os.getpid():
            waiting[r["owner"]] = r["id"]

    candidates = {}
    for row in ready(db, tasks):
        name = row["name"]
        if name in active:
            continue
        ident = waiting.pop(name, None)
        if ident is None:
            task = tasks[name]
            since = stat(db, "waiting:" + name) or queue.NOW()
            put(db, "waiting:" + name, since)
            ident = ticket(
                db, task.kind, name, 3, task.memory_mib, task.drives, created=since,
                solo=task.solo, queue_timeout=policy.queue_timeout,
                volume=demand.volume_of(task.cwd),
            )
        candidates[ident] = row

    # A newly queued prerequisite can make a previously ready task ineligible.
    for ident in waiting.values():
        db.execute("DELETE FROM tickets WHERE id=?", (ident,))
    if not candidates:
        return None, None, ""
    ident, _, why = queue.admit_one(db, set(candidates), cpu, policy)
    if ident is not None:
        row = candidates[ident]
        db.execute(
            """INSERT INTO attempts(id,owner,seq,kind,created,started)
               SELECT id,owner,?,kind,created,started FROM tickets WHERE id=?""",
            (row["seq"], ident),
        )
        db.execute("DELETE FROM stats WHERE k=?", ("waiting:" + row["name"],))
        # This dispatcher runs serially. Don't block foreground jobs while it is busy.
        db.execute(
            "DELETE FROM tickets WHERE pid=? AND priority=3 AND started IS NULL", (os.getpid(),)
        )
    return ident, candidates.get(ident), why


def serve(db, policy, tasks):
    pid = os.getpid()
    with tx(db):
        other = int(stat(db, "worker"))
        if other and birth(other) in (-1, stat(db, "born")):
            return 0
        pending = {r[0] for r in db.execute("SELECT name FROM inbox")}
        if not pending:
            return 0
        put(db, "worker", pid)
        put(db, "born", birth(pid))
    try:
        unknown = pending - tasks.keys()
        if unknown and pending & tasks.keys():
            print(
                "[workbudget] skipping unconfigured tasks: " + ", ".join(sorted(unknown)),
                file=sys.stderr,
                flush=True,
            )
        last = ""
        eligible = tasks.copy()
        failure = 0
        prev = queue.system()
        time.sleep(0.35)
        while True:
            cpu = queue.busy(prev)
            prev = queue.system()
            with tx(db):
                rejected = ""
                try:
                    ident, row, why = claim(db, policy, eligible, cpu)
                except queue.AdmissionError as exc:
                    # Preserve the request and its dependencies. A fresh drain
                    # can retry it without inheriting an expired deadline.
                    name = db.execute(
                        "SELECT owner FROM tickets WHERE id=?", (exc.ident,)
                    ).fetchone()[0]
                    db.execute("DELETE FROM tickets WHERE id=?", (exc.ident,))
                    db.execute("DELETE FROM stats WHERE k=?", ("waiting:" + name,))
                    del eligible[name]
                    failure = 125 if isinstance(exc, queue.QueueTimeout) else 1
                    rejected = f"[workbudget] {name} remains pending: {exc}"
                    row = None
                stalled = failure and not row and not any(ready(db, eligible, include_delayed=True))
                pending = {r[0] for r in db.execute("SELECT name FROM inbox")}
                if not pending:
                    put(db, "worker", 0)
                    return failure
            if rejected:
                print(rejected, file=sys.stderr, flush=True)
            if stalled:
                return failure
            if rejected:
                continue
            # Report missing configuration only after recovery has committed.
            if pending.isdisjoint(tasks):
                names = ", ".join(sorted(pending))
                raise ValueError(
                    f"Unconfigured pending tasks: {names}. Restore their configuration "
                    "or remove each request with 'workbudget forget NAME'."
                )
            if not row:
                if why and why != last:
                    print("[workbudget] waiting for " + why, file=sys.stderr, flush=True)
                last = why
                time.sleep(1)
                continue
            name = row["name"]
            try:
                rc = run_launcher(name, ident, row["seq"])
            except KeyboardInterrupt:
                # The child may have exited before it could record the interrupt.
                with tx(db):
                    reconcile(db, ident, 130)
                raise
            except OSError:
                with tx(db):
                    reconcile(db, ident)
                raise
            if db.execute("SELECT 1 FROM attempts WHERE id=?", (ident,)).fetchone():
                with tx(db):
                    rc = reconcile(db, ident, rc)
            if rc:
                print(
                    f"[workbudget] {name} exited {rc}, retry scheduled",
                    file=sys.stderr,
                    flush=True,
                )
            last = ""
            prev = queue.system()
            time.sleep(0.35)
    finally:
        with tx(db):
            db.execute("DELETE FROM tickets WHERE pid=? AND priority=3", (pid,))
            if stat(db, "worker") == pid:
                put(db, "worker", 0)
