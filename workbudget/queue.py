"""Short, serialised admission transactions shared by independent launchers."""

import itertools
import os
import sqlite3
import sys
import time
from contextlib import contextmanager
from dataclasses import replace

from . import controls, demand, results
from .windows import available, birth, busy, physical_mib, system, timestamp

NOW = time.time
SHARED = -1
OVERRIDE = -2  # Running outside the normal slot pool.
BACKGROUND = -3  # Named tasks have their own lane and never take a foreground slot.
BACKGROUND_PRIORITY = 3
HISTORY_LIMIT = 50_000  # Weeks of work, so the dashboard can show trends.
RECENT_RUNS = 10
INTERRUPTED = 130  # Exit code of a job ended by Ctrl+C or from the dashboard.
MEMORY_RESERVE = "memory reserve"
JOINING = "concurrent verification"
ADDED_COLUMNS = (
    ("attempts", "detected", "REAL"),
    ("history", "estimated", "INTEGER NOT NULL DEFAULT 0"),
    ("history", "command", "TEXT"),
    ("history", "command_key", "TEXT"),
    ("history", "resident", "INTEGER"),
    ("history", "blocker", "TEXT"),
    ("history", "mode", "TEXT"),
    ("tickets", "requested", "INTEGER"),
    ("tickets", "solo", "INTEGER"),
    ("tickets", "queue_timeout", "INTEGER"),
    ("tickets", "command", "TEXT"),
    # Not "digest": older launchers join tickets to checks, where that name would be ambiguous.
    ("tickets", "command_key", "TEXT"),
    ("tickets", "used", "INTEGER"),
    ("tickets", "resident", "INTEGER"),
    ("tickets", "blocker", "TEXT"),
    ("tickets", "bypassed", "INTEGER"),
    ("tickets", "claimed", "INTEGER"),  # The caller chose the estimate with --memory.
    ("tickets", "gpu", "INTEGER"),
    ("tickets", "volume", "TEXT"),  # Drive letter of the working folder.
    ("tickets", "threads", "REAL"),  # Expected use, learned from earlier runs.
    ("tickets", "disk", "REAL"),
    ("tickets", "busy_threads", "REAL"),  # Sustained use measured during this run.
    ("tickets", "busy_disk", "REAL"),
    ("tickets", "drive_busy", "INTEGER"),
    ("tickets", "pack_at", "REAL"),  # When packing would have started this job.
    ("tickets", "pack_blocker", "TEXT"),  # Why packing would have held a job that started.
    ("tickets", "steerable", "INTEGER"),  # Its launcher acts on requests from the dashboard.
    ("tickets", "request", "TEXT"),
    ("tickets", "by_hand", "INTEGER"),  # Started from the dashboard, ahead of its turn.
    ("history", "volume", "TEXT"),
    ("history", "threads", "REAL"),
    ("history", "disk", "REAL"),
    ("history", "drive_busy", "INTEGER"),
    ("history", "pack_saved", "REAL"),
    ("history", "pack_blocker", "TEXT"),
    ("checks", "registered", "INTEGER"),
)


class AdmissionError(RuntimeError):
    def __init__(self, message, ident=None):
        super().__init__(message)
        self.ident = ident


class QueueTimeout(AdmissionError):
    pass


class Deferred(AdmissionError):
    """The job would wait longer than its caller agreed to. It did not start."""


class Stopped(AdmissionError):
    """Someone stopped the job from the dashboard, before or after it started."""


def check_memory(estimate, policy, *, background, ident=None):
    reserve = policy.reserve_mib if background else policy.reserve_mib // 2
    total = physical_mib()
    if estimate + reserve > total:
        option = "solo = true for this task" if background else "--solo"
        raise AdmissionError(
            f"{estimate} MiB estimate + {reserve} MiB minimum reserve exceeds "
            f"{total} MiB physical RAM. Reduce the estimate or use {option} "
            "to run alone with Windows paging.", ident,
        )


class Connection(sqlite3.Connection):
    """Keep deferred result files until the transaction that imported them commits."""

    def __init__(self, path, **kwargs):
        super().__init__(path, **kwargs)
        self.root = path.parent
        self.consumed = set()


def connect(root):
    root.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(root / "queue.db", timeout=10, isolation_level=None, factory=Connection)
    db.row_factory = sqlite3.Row

    # Two terminals can open a brand-new profile simultaneously. Changing journal
    # mode can return SQLITE_BUSY immediately even with a connection timeout.
    for attempt in range(20):
        try:
            db.execute("PRAGMA journal_mode=WAL").fetchone()
            break
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY or attempt == 19:
                db.close()
                raise
            time.sleep(0.05)
    db.executescript("""
    CREATE TABLE IF NOT EXISTS inbox(
      name TEXT PRIMARY KEY, seq INTEGER, first REAL, due REAL, failures INTEGER);
    CREATE TABLE IF NOT EXISTS dependencies(
      task TEXT, prerequisite TEXT, required INTEGER, PRIMARY KEY(task, prerequisite));
    CREATE TABLE IF NOT EXISTS attempts(
      id INTEGER PRIMARY KEY, owner TEXT UNIQUE, seq INTEGER, kind TEXT, created REAL, started REAL,
      detected REAL);
    CREATE TABLE IF NOT EXISTS tickets(
      id INTEGER PRIMARY KEY AUTOINCREMENT, pid INTEGER, born INTEGER, kind TEXT, owner TEXT,
      priority INTEGER, mb INTEGER, drive TEXT, created REAL, started REAL, slot INTEGER,
      requested INTEGER, solo INTEGER, queue_timeout INTEGER);
    CREATE TABLE IF NOT EXISTS checks(
      id INTEGER PRIMARY KEY, digest TEXT, passed INTEGER DEFAULT 0, registered INTEGER);
    CREATE TRIGGER IF NOT EXISTS release_check AFTER DELETE ON tickets
      BEGIN DELETE FROM checks WHERE id=OLD.id; END;
    CREATE TABLE IF NOT EXISTS history(
      id INTEGER PRIMARY KEY, kind TEXT, owner TEXT, wait REAL, duration REAL, rc INTEGER,
      peak INTEGER, cpu REAL, reads INTEGER, writes INTEGER, ended REAL,
      estimated INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS stats(k TEXT PRIMARY KEY,v NUMERIC);
    CREATE INDEX IF NOT EXISTS waiting_kind ON tickets(kind) WHERE started IS NULL;
    CREATE INDEX IF NOT EXISTS successful_peaks ON history(kind,ended DESC,id DESC)
      WHERE rc=0 AND peak>0;
    """)
    upgrade(db)
    return db


def upgrade(db):
    """Add what newer versions need, keeping the history and tickets of older ones."""
    # Two terminals can upgrade the same profile simultaneously. Recheck once
    # the writer lock is held, without locking already upgraded readers.
    for table, column, definition in ADDED_COLUMNS:
        query = f"SELECT 1 FROM pragma_table_info('{table}') WHERE name=?"
        if not db.execute(query, (column,)).fetchone():
            with tx(db):
                if not db.execute(query, (column,)).fetchone():
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    db.executescript("""
    CREATE INDEX IF NOT EXISTS command_runs ON history(command_key,id DESC)
      WHERE command_key IS NOT NULL;
    CREATE INDEX IF NOT EXISTS labelled_runs ON history(command,id DESC) WHERE command IS NOT NULL;
    CREATE TABLE IF NOT EXISTS deferrals(
      command_key TEXT, owner TEXT, created REAL, expires REAL, bypassed INTEGER,
      PRIMARY KEY(command_key, owner));
    CREATE TABLE IF NOT EXISTS controls(k TEXT PRIMARY KEY, v);
    """)


@contextmanager
def tx(db, *, write=True):
    db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise
    else:
        for path in db.consumed:
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                print(f"[workbudget] result cleanup failed: {exc}", file=sys.stderr)
    finally:
        db.consumed.clear()


def stat(db, key):
    r = db.execute("SELECT v FROM stats WHERE k=?", (key,)).fetchone()
    return r[0] if r else 0


def put(db, key, value):
    db.execute("INSERT OR REPLACE INTO stats VALUES(?,?)", (key, value))


def reap(db):
    for r in db.execute("SELECT id,pid,born,started,priority FROM tickets").fetchall():
        if birth(r["pid"]) not in (-1, r["born"]):
            if r["priority"] != 3 and r["started"] is not None:
                result = results.read(db, r)
                if result:
                    record_completion(db, r["id"], result.rc, result.metrics, ended=result.ended)
                    continue
            db.execute(
                "UPDATE attempts SET detected=? WHERE id=? AND detected IS NULL", (NOW(), r["id"])
            )
            db.execute("DELETE FROM tickets WHERE id=?", (r["id"],))


def peak_estimate(db, kind):
    """Highest recent peak of a kind whose jobs all do the same work, like a named task."""
    peaks = db.execute(
        """SELECT coalesce(resident,peak) FROM history WHERE kind=? AND rc=0 AND peak>0
           ORDER BY ended DESC,id DESC LIMIT 5""",
        (kind,),
    )
    return min(8192, max((r[0] for r in peaks), default=0))


def measured_memory(db, command_key):
    """Peak physical memory of this exact command. Failed runs use memory too."""
    return db.execute(
        """SELECT coalesce(max(resident),0) FROM (SELECT resident FROM history
           WHERE command_key=? AND resident>0 ORDER BY id DESC LIMIT ?)""",
        (command_key, RECENT_RUNS),
    ).fetchone()[0]


def similar_memory(db, command):
    """Typical peak of commands with the same label. One unusual job must not dominate."""
    peaks = sorted(r[0] for r in db.execute(
        "SELECT resident FROM history WHERE command=? AND resident>0 ORDER BY id DESC LIMIT ?",
        (command, RECENT_RUNS),
    ))
    return peaks[len(peaks) // 2] if peaks else 0


def ticket(db, kind, owner, priority, mb, drive, pid=None, *, created=None,
           solo=False, queue_timeout=None, command=None, command_key=None, gpu=False,
           claimed=False, bypassed=0, volume="", steerable=False):
    pid = pid or os.getpid()
    born = birth(pid)
    if born <= 0:
        raise ProcessLookupError(pid)
    if claimed:
        effective = mb
    elif command_key:
        effective = measured_memory(db, command_key) or mb
    else:
        effective = max(mb, peak_estimate(db, kind))
    threads, disk = demand.expected(db, kind, command, command_key)
    return db.execute(
        """INSERT INTO tickets(pid,born,kind,owner,priority,requested,mb,drive,created,
                               solo,queue_timeout,command,command_key,gpu,
                               claimed,bypassed,volume,threads,disk,steerable)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            pid, born, kind, owner[:80], priority, mb, effective, drive,
            NOW() if created is None else created, solo, queue_timeout, command, command_key, gpu,
            claimed, bypassed, volume, threads, disk, steerable,
        ),
    ).lastrowid


def register_check(db, key, ident):
    db.execute("INSERT INTO checks(id,digest,registered) VALUES(?,?,?)", (ident, key, timestamp()))


def ticket_snapshot(db):
    rows = db.execute(
        """SELECT t.*,c.digest AS check_key,c.passed FROM tickets t
           LEFT JOIN checks c USING(id) ORDER BY t.id"""
    ).fetchall()
    running_keys = {r["check_key"] for r in rows if r["started"] is not None and r["check_key"]}
    return rows, running_keys


def outstanding(job, now):
    """Memory a running job has reserved but not yet touched."""
    if job["used"] is None or job["slot"] == OVERRIDE:
        # Older launchers do not report usage, and an override's estimate was never checked.
        return job["mb"] if now - job["started"] < 30 else 0
    return max(0, job["mb"] - job["used"])


def fits(row, running, free, cpu, now, policy, *, quiet=False):
    if any(r["solo"] for r in running):
        return "solo job to finish"
    background = row["priority"] >= BACKGROUND_PRIORITY
    # Older dispatchers run background tasks in the foreground slots.
    foreground = [r for r in running if r["slot"] != BACKGROUND]
    if background and any(r["priority"] >= BACKGROUND_PRIORITY for r in running):
        return "background job to finish"
    packing = policy.packing == demand.ON
    if not background and len(foreground) >= len(policy.masks):
        why = demand.OCCUPIED
        if packing:
            # Name a conflict first, since room held for this job could not resolve it.
            why = conflict(row, running, policy) or demand.cpu_blocker(
                row, foreground, cpu, now, policy)
        if why:
            spare = spare_blocker(row, running, foreground, free, cpu, now, policy, quiet=quiet)
            if spare:
                return why if packing else spare
    if cpu >= 92 or (background and cpu >= 80):
        return "CPU pressure"
    if row["solo"]:
        return ""
    # Current free memory already excludes what running jobs have allocated.
    reserved = sum(outstanding(r, now) for r in running)
    if free < reserve_for(row, foreground, policy) + row["mb"] + reserved:
        return MEMORY_RESERVE
    why = conflict(row, running, policy)
    if why or not packing:
        return why
    # Background tasks run at idle priority, so foreground work need not wait for their I/O.
    # They in turn stop waiting for a drive that never becomes quiet.
    if background and now - row["created"] >= demand.BACKGROUND_DISK_PATIENCE:
        return ""
    return demand.disk_blocker(row, running if background else foreground, now, policy)


def conflict(row, running, policy):
    """Why this job may not run beside a particular running one."""
    for r in running:
        if row["gpu"] and r["gpu"]:
            return "GPU job to finish"
        if set(row["drive"]) & set(r["drive"]):
            return "bulk disk I/O"
        if row["kind"] == r["kind"] and row["kind"] in policy.exclusive:
            return "exclusive workload"
    return ""


def spare_blocker(row, running, foreground, free, cpu, now, policy, *, quiet):
    """Only expand under sustained headroom. Keep the extra reservation separate from the
    usual startup and memory pressure thresholds."""
    if (
        not policy.spare_mask or len(foreground) > len(policy.masks)
        or row["kind"] not in ("build", "tests")
        or row["drive"] or row["mb"] > 2048
        or not quiet or cpu >= 50 or any(now - r["started"] < 30 for r in running)
    ):
        return demand.OCCUPIED
    return MEMORY_RESERVE if free < policy.reserve_mib + 2048 + row["mb"] else ""


def refresh_demand(db):
    """Let waiting jobs use measurements made since they queued."""
    alike = "started IS NULL AND kind=? AND command IS ? AND command_key IS ?"
    for kind, command, key, *known in db.execute(
        "SELECT DISTINCT kind,command,command_key,threads,disk FROM tickets WHERE started IS NULL"
    ).fetchall():
        latest = demand.expected(db, kind, command, key)
        if latest != tuple(known):
            db.execute(f"UPDATE tickets SET threads=?,disk=? WHERE {alike}",
                       (*latest, kind, command, key))


def can_be_overtaken(why, policy):
    """Whether smaller jobs can keep taking the room this blocked job needs."""
    return why == MEMORY_RESERVE or (
        policy.packing == demand.ON
        and why in (demand.OCCUPIED, demand.CPU_FULL, demand.DISK_FULL))


def shadow(db, row, why, rows, running, free, cpu, now, policy, *, quiet):
    """Note what packing would have decided, without acting on it."""
    # Jobs that packing would already have started would be using room too.
    imagined = [
        {**dict(r), "started": r["pack_at"], "used": 0,
         "slot": BACKGROUND if r["priority"] >= BACKGROUND_PRIORITY else 0}
        for r in rows if r["started"] is None and r["pack_at"] and r["id"] != row["id"]
    ]
    packed = fits(row, [*running, *imagined], free, cpu, now, replace(policy, packing=demand.ON),
                  quiet=quiet)
    if why and not packed:
        db.execute("UPDATE tickets SET pack_at=? WHERE id=? AND pack_at IS NULL", (now, row["id"]))
    elif packed and not why and row["pack_at"] is None:
        db.execute("UPDATE tickets SET pack_blocker=? WHERE id=?", (packed, row["id"]))


def reserve_for(row, foreground, policy):
    """A lone foreground job may use half the reserve instead of leaving the PC idle."""
    alone = not foreground and row["priority"] < BACKGROUND_PRIORITY
    return policy.reserve_mib // 2 if alone else policy.reserve_mib


def deserves_room(row, why, running, free, policy):
    """Whether to stop smaller jobs overtaking this one, because finishing jobs will free enough."""
    if (row["bypassed"] or 0) < policy.max_bypass or not running:
        return False
    if why != MEMORY_RESERVE:
        return True
    freed = sum(r["used"] or 0 for r in running)
    return free + freed >= reserve_for(row, [], policy) + row["mb"]


def ranking(row, now):
    return (
        row["request"] != controls.NEXT,
        max(0, row["priority"] - int((now - row["created"]) / 120)),
        row["created"],  # Reissued background tickets retain their original place.
        row["id"],
    )


def admit(db, ident, cpu, policy, *, quiet=False):
    with tx(db):
        return admit_in_transaction(db, ident, cpu, policy, quiet=quiet)


def admit_in_transaction(db, ident, cpu, policy, *, quiet=False):
    reap(db)
    _, slot, why = admit_one(db, {ident}, cpu, policy, quiet=quiet)
    return slot, why


def admit_one(db, candidates, cpu, policy, *, quiet=False):
    """Claim at most one candidate in the caller's admission transaction."""
    now = NOW()
    policy = controls.effective(db, policy)
    # Refresh every contender before ranking. A ticket from an older profile
    # has no separate request, so retain its original reservation as the floor.
    kinds = db.execute(
        "SELECT DISTINCT kind FROM tickets WHERE started IS NULL AND command_key IS NULL").fetchall()
    for (kind,) in kinds:
        peak = peak_estimate(db, kind)
        db.execute(
            """UPDATE tickets SET requested=coalesce(requested,mb),mb=max(coalesce(requested,mb),?)
               WHERE kind=? AND started IS NULL AND command_key IS NULL
               AND mb!=max(coalesce(requested,mb),?)""",
            (peak, kind, peak),
        )
    keys = db.execute(
        """SELECT DISTINCT command_key FROM tickets
           WHERE started IS NULL AND command_key IS NOT NULL AND NOT claimed""")
    for (command_key,) in keys.fetchall():
        peak = measured_memory(db, command_key)
        if peak:
            db.execute(
                """UPDATE tickets SET mb=? WHERE command_key=? AND started IS NULL
                   AND NOT claimed AND mb!=?""", (peak, command_key, peak),
            )
    if policy.packing != demand.OFF:
        refresh_demand(db)
    rows, running_keys = ticket_snapshot(db)
    running = [r for r in rows if r["started"] is not None]
    pending = [r for r in rows if r["started"] is None and r["slot"] is None]
    # An older launcher leaves solo NULL and cannot see an exclusive claim.
    # Let it finish its own admission before allowing a solo job to start.
    legacy_waiter = any(r["solo"] is None for r in pending)
    missing = candidates.difference(r["id"] for r in pending)
    if missing:
        raise ProcessLookupError(next(iter(missing)))
    # Even a suspended launcher must stop holding up other jobs at its deadline.
    waiting = []
    for r in pending:
        if r["id"] in candidates and r["request"] == controls.STOP:
            raise Stopped("Stopped from the dashboard. Command did not start.", r["id"])
        limit = r["queue_timeout"] or policy.queue_timeout
        if r["solo"] is not None and now - r["created"] >= limit:
            if r["id"] in candidates:
                raise QueueTimeout(
                    f"Queue timeout after {limit}s waiting for admission "
                    f"({r['mb']} MiB estimate). Command did not start.", r["id"],
                )
            continue
        if r["id"] in candidates and r["passed"]:
            return r["id"], SHARED, ""
        if r["id"] in candidates and r["request"] == controls.START:
            db.execute("UPDATE tickets SET started=?,slot=?,by_hand=1 WHERE id=?",
                       (now, OVERRIDE, r["id"]))
            return r["id"], OVERRIDE, ""
        if not r["solo"] and r["id"] in candidates:
            # A measurement can be a one-off. Defer such a job with advice, but never reject it.
            estimate = r["requested"] if r["command_key"] else r["mb"]
            check_memory(estimate, policy, background=r["priority"] == 3, ident=r["id"])
        waiting.append(r)
    free = available()
    paused = controls.pause_end(db) > now
    reason = ""
    overtaken = []
    held = []
    for r in sorted(waiting, key=lambda x: ranking(x, now)):
        if r["passed"] or r["check_key"] in running_keys:
            if r["id"] in candidates:
                return None, None, JOINING
            continue
        if paused:
            if r["id"] in candidates:
                reason = controls.PAUSED
            continue
        # Stop refilling slots when a solo request reaches the front. The
        # election and claim share a writer lock across all launchers.
        if r["solo"] and legacy_waiter:
            if r["id"] in candidates:
                reason = "older launcher to finish admission"
            continue
        if r["solo"] and running:
            return None, None, "active jobs to finish for solo execution"
        if r["priority"] > 1 and not r["solo"] and any(
            demand.competes(r, blocked, reason_held, now) for blocked, reason_held in held
        ):
            if r["id"] in candidates and not reason:
                reason = "larger job that has waited its turn"
            continue
        # Only the polling launcher can attest to its sustained load sample.
        # Older clients can still claim ordinary slots during a rolling upgrade.
        steady = quiet and r["id"] in candidates
        why = fits(r, running, free, cpu, now, policy, quiet=steady)
        if policy.packing == demand.SHADOW and r["id"] in candidates:
            shadow(db, r, why, rows, running, free, cpu, now, policy, quiet=steady)
        if why:
            if r["id"] in candidates and not reason:
                reason = why
            if can_be_overtaken(why, policy) and r["priority"] < BACKGROUND_PRIORITY:
                overtaken.append((r, why))
                if deserves_room(r, why, running, free, policy):
                    held.append((r, why))
            continue
        ident = r["id"]
        if ident not in candidates:
            return None, None, reason or "earlier eligible job"
        slot = BACKGROUND if r["priority"] >= BACKGROUND_PRIORITY else next(
            i for i in itertools.count() if not any(x["slot"] == i for x in running))
        db.execute("UPDATE tickets SET started=?,slot=? WHERE id=?", (now, slot, ident))
        db.executemany("UPDATE tickets SET bypassed=coalesce(bypassed,0)+1 WHERE id=?",
                       [(x["id"],) for x, cause in overtaken if demand.competes(r, x, cause, now)])
        return ident, slot, ""
    return None, None, reason


def wait(db, ident, policy, *, on_blocked=None):
    """Poll until admitted. The callback gets the blocker and seconds waited, and may raise."""
    last = ""
    began = time.monotonic()
    prev = system()
    low_since = None
    time.sleep(0.35)
    while True:
        cpu = busy(prev)
        prev = system()
        now = time.monotonic()
        if cpu >= 50:
            low_since = None
        elif low_since is None:
            low_since = now
        quiet = low_since is not None and now - low_since >= 10
        try:
            slot, why = admit(db, ident, cpu, policy, quiet=quiet)
        except QueueTimeout as exc:
            if last:
                raise QueueTimeout(f"{exc} Last blocker: {last}.", ident) from exc
            raise
        if slot is not None:
            return slot
        if why != last:
            print("[workbudget] waiting for " + why, file=sys.stderr, flush=True)
            last = why
            db.execute("UPDATE tickets SET blocker=? WHERE id=?", (why, ident))
        if on_blocked:
            on_blocked(why, time.monotonic() - began)
        time.sleep(1)


def complete(db, ident, rc, metrics=(0, 0, 0, 0), *, finished=None, ended=None):
    if finished is None:
        finished = timestamp()
    with tx(db):
        if rc == 0:
            # Publish only to checks already registered when execution finished.
            # A follower has no start time and cannot pass on an inherited result.
            db.execute(
                """UPDATE checks SET passed=1
                   WHERE id IN (SELECT id FROM tickets WHERE started IS NULL)
                   AND registered < ?
                   AND digest=(
                     SELECT digest FROM checks JOIN tickets USING(id)
                     WHERE id=? AND started IS NOT NULL)""",
                (finished, ident),
            )
        record_completion(db, ident, rc, metrics, ended=ended)


def record_completion(db, ident, rc, metrics, *, named=False, recovered=False, ended=None):
    """Record history and release the ticket inside the caller's transaction."""
    # A concurrent launcher may already have reaped a crashed task's ticket.
    source = "attempts" if named else "tickets"
    if ended is None:
        ended = NOW()
    if named:
        attempt = db.execute("SELECT detected FROM attempts WHERE id=?", (ident,)).fetchone()
        if not attempt:
            return False
        if recovered and attempt["detected"] is not None:
            ended = attempt["detected"]
            recovered = True
    recorded = db.execute(
        f"""INSERT INTO history(kind,owner,wait,duration,rc,peak,cpu,reads,writes,ended,estimated,
                               command,command_key,resident,blocker,mode,
                               volume,threads,disk,drive_busy,pack_saved,pack_blocker)
           SELECT s.kind,s.owner,s.started-s.created,?-s.started,?,?,?,?,?,?,?,
                  t.command,t.command_key,t.resident,t.blocker,
                  CASE WHEN t.by_hand THEN 'manual' WHEN t.slot=? THEN 'override'
                       WHEN t.solo THEN 'solo'
                       WHEN t.slot=? THEN 'background' ELSE 'queued' END,
                  t.volume,t.busy_threads,t.busy_disk,t.drive_busy,s.started-t.pack_at,
                  t.pack_blocker
           FROM {source} s LEFT JOIN tickets t ON t.id=s.id
           WHERE s.id=? AND s.started IS NOT NULL""",
        (ended, rc, *metrics, ended, recovered, OVERRIDE, BACKGROUND, ident),
    ).rowcount
    if named:
        db.execute("DELETE FROM attempts WHERE id=?", (ident,))
    db.execute("DELETE FROM tickets WHERE id=?", (ident,))
    trim_history(db)
    return bool(recorded)


def trim_history(db):
    db.execute("DELETE FROM history WHERE id <= (SELECT max(id) FROM history)-?", (HISTORY_LIMIT,))


def record_unstarted(db, ident, rc, mode):
    """Keep jobs that never ran in the history, or their waits would be invisible."""
    now = NOW()
    with tx(db):
        db.execute(
            """INSERT INTO history(kind,owner,wait,duration,rc,peak,cpu,reads,writes,ended,
                                   command,command_key,blocker,mode,volume,pack_saved)
               SELECT kind,owner,?-created,0,?,0,0,0,0,?,command,command_key,blocker,?,volume,
                      ?-pack_at FROM tickets
               WHERE id=? AND started IS NULL""",
            (now, rc, now, mode, now, ident),
        )
        db.execute("DELETE FROM tickets WHERE id=?", (ident,))
        trim_history(db)


def keep_place(db, command_key, owner, created, seconds, bypassed=0):
    """Let a deferred job resume its position, so polling agents are not starved."""
    with tx(db):
        db.execute("DELETE FROM deferrals WHERE expires<?", (NOW(),))
        db.execute(
            """INSERT INTO deferrals(command_key,owner,created,expires,bypassed) VALUES(?,?,?,?,?)
               ON CONFLICT DO UPDATE SET created=min(created,excluded.created),
               expires=max(expires,excluded.expires),bypassed=max(bypassed,excluded.bypassed)""",
            (command_key, owner[:80], created, NOW() + seconds, bypassed or 0),
        )


def resume_place(db, command_key, owner):
    """Claim a kept place in the caller's transaction. Return its first queue time and bypasses."""
    row = db.execute(
        """DELETE FROM deferrals WHERE command_key=? AND owner=? AND expires>=?
           RETURNING created,bypassed""",
        (command_key, owner[:80], NOW()),
    ).fetchone()
    return tuple(row) if row else (NOW(), 0)


def report_usage(db, ident, used, threads=None, disk=None, drive_busy=None):
    """Publish what a running job uses. A lost sample must never delay or stop the job."""
    try:
        timeout = db.execute("PRAGMA busy_timeout").fetchone()[0]
        db.execute("PRAGMA busy_timeout=0")
        try:
            db.execute(
                """UPDATE tickets SET used=?,resident=max(coalesce(resident,0),?),busy_threads=?,
                   busy_disk=?,drive_busy=? WHERE id=?""",
                (used, used, threads, disk, drive_busy, ident),
            )
        finally:
            db.execute(f"PRAGMA busy_timeout={timeout}")
    except sqlite3.Error:
        pass  # The next sample replaces this one. A full disk is the job's own error to report.


def status(db, policy):
    prev = system()
    time.sleep(0.25)
    # Release the snapshot before writing to a potentially blocked terminal.
    with tx(db, write=False):
        merged = int(stat(db, "merged"))
        policy, pause_end = controls.effective(db, policy), controls.pause_end(db)
        tickets, running_keys = ticket_snapshot(db)
        inbox = db.execute("SELECT * FROM inbox ORDER BY first LIMIT 20").fetchall()
        history = db.execute("SELECT * FROM history ORDER BY id DESC LIMIT 8").fetchall()
        day = db.execute(
            """SELECT count(*) AS jobs, coalesce(sum(wait),0)/60 AS waited,
               coalesce(sum(mode='deferred'),0) AS deferred,
               coalesce(sum(mode='timeout'),0) AS timeouts,
               coalesce(sum(mode='override'),0) AS overrides,
               count(pack_saved) AS sooner, coalesce(sum(pack_saved),0)/60 AS saved,
               coalesce(sum(pack_blocker=?),0) AS held
               FROM history WHERE ended>?""", (demand.DISK_FULL, NOW() - 86400)
        ).fetchone()
    spare = f"   spare threads {policy.threads(len(policy.masks))}" if policy.spare_mask else ""
    print(
        f"CPU {busy(prev)}%   available {available()} MiB   reserve {policy.reserve_mib} MiB   "
        f"slots {len(policy.masks)}   threads/slot {policy.threads(0)}{spare}   merged {merged}   "
        f"packing {policy.packing}"
    )
    if pause_end > NOW():
        ends = "" if pause_end == controls.UNTIL_RESUMED else f" for {int(pause_end - NOW())}s more"
        print(f"PAUSED by the user{ends}. Running jobs continue and no new job starts.")
    for r in tickets:
        if birth(r["pid"]) not in (-1, r["born"]):
            continue
        label = f"slot {r['slot']}" if r["started"] is not None else "waiting"
        if r["slot"] == OVERRIDE:
            label = "override"
        elif r["slot"] == BACKGROUND:
            label = "background"
        if r["started"] is None and (r["passed"] or r["check_key"] in running_keys):
            label = "joining verification"
        if r["solo"]:
            label += " solo"
        if r["started"] is None:
            label += " (" + str(r["mb"]) + " MiB requested)"
            elapsed = f"{int(NOW() - r['created'])}s"
            if r["solo"] is not None:
                elapsed += f"/{r['queue_timeout'] or policy.queue_timeout}s"
        else:
            elapsed = f"run {int(NOW() - r['started'])}s wait {int(r['started'] - r['created'])}s"
        used = f" using {r['used']} of {r['mb']} MiB" if r["used"] is not None else ""
        if r["busy_threads"] is not None:
            used += f", {r['busy_threads']:.1f} threads, {r['busy_disk']:.0f} MiB/s"
        command = f" ({r['command']})" if r["command"] else ""
        print(label, r["owner"], r["kind"] + command, r["pid"], elapsed + used)
    for r in inbox:
        print(
            "inbox", r["name"], "requests", r["seq"], "retry", r["failures"],
            "due", max(0, int(r["due"] - NOW())),
        )
    print(f"Last 24h: {day['jobs']} jobs, {day['waited']:.0f} min waiting, "
          f"{day['deferred']} deferred, {day['timeouts']} timed out, {day['overrides']} overrides")
    if policy.packing == demand.SHADOW:
        print(f"Packing trial: {day['sooner']} waits could have been shorter, by about "
              f"{day['saved']:.0f} min in all. {day['held']} jobs would have waited for a disk.")
    print("Recent work          wait/s run/s exit peak/MiB cpu/s read/MiB write/MiB")
    for r in history:
        duration = ("~" if r["estimated"] else "") + f"{r['duration']:.0f}"
        print(
            f"{r['kind']:20} {r['wait']:5.0f} {duration:>5} {r['rc']:4} "
            f"{r['peak']:8} {r['cpu']:5.1f} {r['reads']:8} {r['writes']:8}"
        )
