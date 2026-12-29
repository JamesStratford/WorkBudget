"""Short, serialised admission transactions shared by independent launchers."""

import os
import sqlite3
import sys
import time
from contextlib import contextmanager

from . import results
from .windows import available, birth, busy, physical_mib, system, timestamp

NOW = time.time
SHARED = -1
OVERRIDE = -2  # Running outside the normal slot pool.


class AdmissionError(RuntimeError):
    def __init__(self, message, ident=None):
        super().__init__(message)
        self.ident = ident


class QueueTimeout(AdmissionError):
    pass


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
    # Two terminals can upgrade the same profile simultaneously. Recheck once
    # the writer lock is held, without locking already upgraded readers.
    for table, column, definition in (
        ("attempts", "detected", "REAL"),
        ("history", "estimated", "INTEGER NOT NULL DEFAULT 0"),
        ("tickets", "requested", "INTEGER"),
        ("tickets", "solo", "INTEGER"),
        ("tickets", "queue_timeout", "INTEGER"),
        ("checks", "registered", "INTEGER"),
    ):
        query = f"SELECT 1 FROM pragma_table_info('{table}') WHERE name=?"
        if not db.execute(query, (column,)).fetchone():
            with tx(db):
                if not db.execute(query, (column,)).fetchone():
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    return db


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
    peaks = db.execute(
        """SELECT peak FROM history WHERE kind=? AND rc=0 AND peak>0
           ORDER BY ended DESC,id DESC LIMIT 5""",
        (kind,),
    )
    return min(8192, max((r[0] for r in peaks), default=0))


def ticket(db, kind, owner, priority, mb, drive, pid=None, *, created=None,
           solo=False, queue_timeout=None):
    pid = pid or os.getpid()
    born = birth(pid)
    if born <= 0:
        raise ProcessLookupError(pid)
    effective = max(mb, peak_estimate(db, kind))
    return db.execute(
        """INSERT INTO tickets(pid,born,kind,owner,priority,requested,mb,drive,created,
                               solo,queue_timeout) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (
            pid, born, kind, owner[:80], priority, mb, effective, drive,
            NOW() if created is None else created, solo, queue_timeout,
        ),
    ).lastrowid


def register_check(db, key, ident):
    db.execute("INSERT INTO checks(id,digest,registered) VALUES(?,?,?)", (ident, key, timestamp()))


def ticket_snapshot(db):
    rows = db.execute(
        """SELECT t.*,c.digest,c.passed FROM tickets t
           LEFT JOIN checks c USING(id) ORDER BY t.id"""
    ).fetchall()
    running_keys = {r["digest"] for r in rows if r["started"] is not None and r["digest"]}
    return rows, running_keys


def fits(row, running, free, cpu, now, policy, *, quiet=False):
    if any(r["solo"] for r in running):
        return "solo job to finish"
    if len(running) >= len(policy.masks):
        # Only expand under sustained headroom. Keep the extra reservation
        # separate from the usual startup and memory pressure thresholds.
        if (
            not policy.spare_mask or len(running) > len(policy.masks)
            or row["priority"] > 2 or row["kind"] not in ("build", "tests")
            or row["drive"] or row["mb"] > 2048
            or not quiet or cpu >= 50 or any(now - r["started"] < 30 for r in running)
        ):
            return "all slots occupied"
        if free < policy.reserve_mib + 2048 + row["mb"]:
            return "memory reserve"
    if cpu >= 92 or (row["priority"] >= 3 and cpu >= 80):
        return "CPU pressure"
    if row["solo"]:
        return ""
    # Current free memory already excludes resident allocations. Reserve startup peaks too.
    ramp = sum(r["mb"] for r in running if now - r["started"] < 30)
    reserve = policy.reserve_mib
    if not running and row["priority"] <= 2 and now - row["created"] >= 90 and cpu < 80:
        reserve = policy.reserve_mib // 2
    if free < reserve + row["mb"] + ramp:
        return "memory reserve"
    for r in running:
        if set(row["drive"]) & set(r["drive"]):
            return "bulk disk I/O"
        if row["kind"] == r["kind"] and row["kind"] in policy.exclusive:
            return "exclusive workload"
    return ""


def admit(db, ident, cpu, policy, *, quiet=False):
    with tx(db):
        reap(db)
        _, slot, why = admit_one(db, {ident}, cpu, policy, quiet=quiet)
        return slot, why


def admit_one(db, candidates, cpu, policy, *, quiet=False):
    """Claim at most one candidate in the caller's admission transaction."""
    now = NOW()
    # Refresh every contender before ranking. A ticket from an older profile
    # has no separate request, so retain its original reservation as the floor.
    kinds = db.execute("SELECT DISTINCT kind FROM tickets WHERE started IS NULL").fetchall()
    for (kind,) in kinds:
        peak = peak_estimate(db, kind)
        db.execute(
            """UPDATE tickets SET requested=coalesce(requested,mb),mb=max(coalesce(requested,mb),?)
               WHERE kind=? AND started IS NULL AND mb!=max(coalesce(requested,mb),?)""",
            (peak, kind, peak),
        )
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
        if not r["solo"] and r["id"] in candidates:
            check_memory(r["mb"], policy, background=r["priority"] == 3, ident=r["id"])
        waiting.append(r)
    free = available()
    reason = ""
    for r in sorted(
        waiting,
        key=lambda x: (
            max(0, x["priority"] - int((now - x["created"]) / 120)),
            x["created"],  # Reissued background tickets retain their original place.
            x["id"],
        ),
    ):
        if r["passed"] or r["digest"] in running_keys:
            if r["id"] in candidates:
                return None, None, "concurrent verification"
            continue
        # Stop refilling slots when a solo request reaches the front. The
        # election and claim share a writer lock across all launchers.
        if r["solo"] and legacy_waiter:
            if r["id"] in candidates:
                reason = "older launcher to finish admission"
            continue
        if r["solo"] and running:
            return None, None, "active jobs to finish for solo execution"
        # Only the polling launcher can attest to its sustained load sample.
        # Older clients can still claim ordinary slots during a rolling upgrade.
        why = fits(r, running, free, cpu, now, policy, quiet=quiet and r["id"] in candidates)
        if why:
            if r["id"] in candidates and not reason:
                reason = why
            continue
        ident = r["id"]
        if ident not in candidates:
            return None, None, reason or "earlier eligible job"
        slots = len(policy.masks) + bool(policy.spare_mask)
        slot = next(i for i in range(slots) if not any(x["slot"] == i for x in running))
        db.execute("UPDATE tickets SET started=?,slot=? WHERE id=?", (now, slot, ident))
        return ident, slot, ""
    return None, None, reason


def wait(db, ident, policy):
    last = ""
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
        f"""INSERT INTO history(kind,owner,wait,duration,rc,peak,cpu,reads,writes,ended,estimated)
           SELECT kind,owner,started-created,?-started,?,?,?,?,?,?,? FROM {source}
           WHERE id=? AND started IS NOT NULL""",
        (ended, rc, *metrics, ended, recovered, ident),
    ).rowcount
    if named:
        db.execute("DELETE FROM attempts WHERE id=?", (ident,))
    db.execute("DELETE FROM tickets WHERE id=?", (ident,))
    db.execute("DELETE FROM history WHERE id <= (SELECT max(id)-500 FROM history)")
    return bool(recorded)


def status(db, policy):
    prev = system()
    time.sleep(0.25)
    # Release the snapshot before writing to a potentially blocked terminal.
    with tx(db, write=False):
        merged = int(stat(db, "merged"))
        tickets, running_keys = ticket_snapshot(db)
        inbox = db.execute("SELECT * FROM inbox ORDER BY first LIMIT 20").fetchall()
        history = db.execute("SELECT * FROM history ORDER BY id DESC LIMIT 8").fetchall()
    spare = f"   spare threads {policy.spare_mask.bit_count()}" if policy.spare_mask else ""
    print(
        f"CPU {busy(prev)}%   available {available()} MiB   reserve {policy.reserve_mib} MiB   "
        f"slots {len(policy.masks)}   threads/slot {policy.masks[0].bit_count()}{spare}   merged {merged}"
    )
    for r in tickets:
        if birth(r["pid"]) not in (-1, r["born"]):
            continue
        label = f"slot {r['slot']}" if r["started"] is not None else "waiting"
        if r["slot"] == OVERRIDE:
            label = "override"
        if r["started"] is None and (r["passed"] or r["digest"] in running_keys):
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
        print(label, r["owner"], r["kind"], r["pid"], elapsed)
    for r in inbox:
        print(
            "inbox", r["name"], "requests", r["seq"], "retry", r["failures"],
            "due", max(0, int(r["due"] - NOW())),
        )
    print("Recent work          wait/s run/s exit peak/MiB cpu/s read/MiB write/MiB")
    for r in history:
        duration = ("~" if r["estimated"] else "") + f"{r['duration']:.0f}"
        print(
            f"{r['kind']:20} {r['wait']:5.0f} {duration:>5} {r['rc']:4} "
            f"{r['peak']:8} {r['cpu']:5.1f} {r['reads']:8} {r['writes']:8}"
        )
