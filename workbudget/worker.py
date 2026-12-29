"""Durable, coalescing requests. Only names from the user's config are executable."""

import os
import subprocess as sp
import sys
import time
from pathlib import Path

from . import queue
from .queue import put, stat, ticket, tx
from .windows import birth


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
        name = row["name"]
        if rc:
            retry(db, name, row["failures"])
            return
        now = time.time()
        put(db, "done:" + name, now)
        db.execute(
            "UPDATE dependencies SET required=0 WHERE prerequisite=? AND required<=?",
            (name, row["seq"]),
        )
        if db.execute("DELETE FROM inbox WHERE name=? AND seq=?", (name, row["seq"])).rowcount:
            db.execute("DELETE FROM dependencies WHERE task=?", (name,))
            return
        # A request arrived while this generation was running.
        task = tasks[name]
        db.execute(
            "UPDATE inbox SET first=?,due=?,failures=0 WHERE name=?",
            (now, now + max(task.cooldown, task.delay), name),
        )


def retry(db, name, failures):
    backoff = min(1800, 30 * 2 ** min(6, failures))
    db.execute(
        "UPDATE inbox SET failures=failures+1,due=? WHERE name=?", (time.time() + backoff, name)
    )


def ready(db, tasks):
    rows = {r["name"]: r for r in db.execute("SELECT * FROM inbox ORDER BY first,rowid")}
    satisfied = {
        (r["task"], r["prerequisite"])
        for r in db.execute("SELECT task,prerequisite FROM dependencies WHERE required=0")
    }
    for name, row in rows.items():
        if name not in tasks or row["due"] > time.time():
            continue
        # A fresh burst after a successful prerequisite must not starve downstream work.
        if any(p in rows and (name, p) not in satisfied for p in tasks[name].after):
            continue
        yield row


def launch(*args):
    return [sys.executable, "-I", str(Path(__file__).with_name("__main__.py")), *args]


def recover(db):
    """Account for dead launchers in the caller's transaction, even for obsolete tasks."""
    queue.reap(db)
    # If the dispatcher also died, no parent is left to receive the exit code.
    abandoned = db.execute(
        """SELECT a.id,a.owner,i.failures FROM attempts a JOIN inbox i ON i.name=a.owner
           WHERE NOT EXISTS (SELECT 1 FROM tickets t WHERE t.id=a.id)"""
    ).fetchall()
    for attempt in abandoned:
        queue.record_completion(db, attempt["id"], 1, (0, 0, 0, 0), named=True, recovered=True)
        retry(db, attempt["owner"], attempt["failures"])


def claim(db, policy, tasks, cpu):
    """Refresh ready tickets and reserve one slot in the same transaction."""
    recover(db)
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
            ident = ticket(db, task.kind, name, 3, task.memory_mib, task.drives, created=since)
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
        prev = queue.system()
        time.sleep(0.35)
        while True:
            cpu = queue.busy(prev)
            prev = queue.system()
            with tx(db):
                pending = {r[0] for r in db.execute("SELECT name FROM inbox")}
                if not pending:
                    put(db, "worker", 0)
                    return 0
                ident, row, why = claim(db, policy, tasks, cpu)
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
                rc = sp.call(launch("_task", name, str(ident), str(row["seq"])), stdin=sp.DEVNULL)
            except KeyboardInterrupt:
                # The child may have exited before it could record the interrupt.
                finish(db, tasks, row, 130, ident=ident)
                raise
            except OSError:
                finish(db, tasks, row, 1, ident=ident)
                raise
            # A successful command can also lose its acknowledgement to a busy
            # database. Use the returned exit code before considering a retry.
            if db.execute("SELECT 1 FROM attempts WHERE id=?", (ident,)).fetchone():
                finish(db, tasks, row, rc, ident=ident)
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
