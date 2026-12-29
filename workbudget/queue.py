"""Short, serialised admission transactions shared by independent launchers."""

import os
import sqlite3
import sys
import time
from contextlib import contextmanager

from .windows import available, birth, busy, system, timestamp

NOW = time.time
SHARED = -1


def connect(root):
    root.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(root / "queue.db", timeout=10, isolation_level=None)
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
      requested INTEGER);
    CREATE TABLE IF NOT EXISTS checks(
      id INTEGER PRIMARY KEY, digest TEXT, passed INTEGER DEFAULT 0, registered INTEGER);
    CREATE TRIGGER IF NOT EXISTS release_check AFTER DELETE ON tickets
      BEGIN DELETE FROM checks WHERE id=OLD.id; END;
    CREATE TABLE IF NOT EXISTS history(
      id INTEGER PRIMARY KEY, kind TEXT, owner TEXT, wait REAL, duration REAL, rc INTEGER,
      peak INTEGER, cpu REAL, reads INTEGER, writes INTEGER, ended REAL,
      estimated INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS stats(k TEXT PRIMARY KEY,v NUMERIC);
    """)
    # Two terminals can upgrade the same profile simultaneously. Recheck once
    # the writer lock is held, without locking already upgraded readers.
    for table, column, definition in (
        ("attempts", "detected", "REAL"),
        ("history", "estimated", "INTEGER NOT NULL DEFAULT 0"),
        ("tickets", "requested", "INTEGER"),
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


def stat(db, key):
    r = db.execute("SELECT v FROM stats WHERE k=?", (key,)).fetchone()
    return r[0] if r else 0


def put(db, key, value):
    db.execute("INSERT OR REPLACE INTO stats VALUES(?,?)", (key, value))


def reap(db):
    for r in db.execute("SELECT id,pid,born FROM tickets").fetchall():
        if birth(r["pid"]) not in (-1, r["born"]):
            db.execute(
                "UPDATE attempts SET detected=? WHERE id=? AND detected IS NULL", (NOW(), r["id"])
            )
            db.execute("DELETE FROM tickets WHERE id=?", (r["id"],))


def peak_estimate(db, kind):
    peaks = db.execute(
        """SELECT peak FROM history WHERE kind=? AND rc=0
           ORDER BY ended DESC,id DESC LIMIT 5""",
        (kind,),
    )
    return min(8192, max((r[0] for r in peaks), default=0))


def ticket(db, kind, owner, priority, mb, drive, pid=None, *, created=None):
    pid = pid or os.getpid()
    born = birth(pid)
    if born <= 0:
        raise ProcessLookupError(pid)
    effective = max(mb, peak_estimate(db, kind))
    return db.execute(
        """INSERT INTO tickets(pid,born,kind,owner,priority,requested,mb,drive,created)
        VALUES(?,?,?,?,?,?,?,?,?)""",
        (
            pid, born, kind, owner[:80], priority, mb, effective, drive,
            NOW() if created is None else created,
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


def fits(row, running, free, cpu, now, policy):
    if len(running) >= len(policy.masks):
        return "all slots occupied"
    if cpu >= 92 or (row["priority"] >= 3 and cpu >= 80):
        return "CPU pressure"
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


def admit(db, ident, cpu, policy):
    with tx(db):
        reap(db)
        _, slot, why = admit_one(db, {ident}, cpu, policy)
        return slot, why


def admit_one(db, candidates, cpu, policy):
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
    waiting = [r for r in rows if r["started"] is None and r["slot"] is None]
    missing = candidates.difference(r["id"] for r in waiting)
    if missing:
        raise ProcessLookupError(next(iter(missing)))
    # Elect the first eligible request under the admission lock. Only a running
    # match can delay another ticket, regardless of their registration order.
    for r in waiting:
        if r["id"] in candidates and r["passed"]:
            return r["id"], SHARED, ""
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
        why = fits(r, running, free, cpu, now, policy)
        if why:
            if r["id"] in candidates and not reason:
                reason = why
            continue
        ident = r["id"]
        if ident not in candidates:
            return None, None, reason or "earlier eligible job"
        slot = next(
            i for i in range(len(policy.masks)) if not any(x["slot"] == i for x in running)
        )
        db.execute("UPDATE tickets SET started=?,slot=? WHERE id=?", (now, slot, ident))
        return ident, slot, ""
    return None, None, reason


def wait(db, ident, policy):
    last = ""
    prev = system()
    time.sleep(0.35)
    while True:
        cpu = busy(prev)
        prev = system()
        slot, why = admit(db, ident, cpu, policy)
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
        if attempt["detected"] is not None:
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
    print(
        f"CPU {busy(prev)}%   available {available()} MiB   reserve {policy.reserve_mib} MiB   "
        f"slots {len(policy.masks)}   threads/slot {policy.masks[0].bit_count()}   merged {merged}"
    )
    for r in tickets:
        if birth(r["pid"]) not in (-1, r["born"]):
            continue
        label = f"slot {r['slot']}" if r["started"] else "waiting"
        if r["started"] is None and (r["passed"] or r["digest"] in running_keys):
            label = "joining verification"
        if not r["started"]:
            label += " (" + str(r["mb"]) + " MiB requested)"
        print(label, r["owner"], r["kind"], r["pid"], str(int(NOW() - r["created"])) + "s")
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
