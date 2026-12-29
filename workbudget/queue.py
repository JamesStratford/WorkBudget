"""Short, serialised admission transactions shared by independent launchers."""

import os
import sqlite3
import sys
import time
from contextlib import contextmanager

from .windows import available, birth, busy, system

NOW = time.time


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
      id INTEGER PRIMARY KEY, owner TEXT UNIQUE, seq INTEGER, kind TEXT, created REAL, started REAL);
    CREATE TABLE IF NOT EXISTS tickets(
      id INTEGER PRIMARY KEY AUTOINCREMENT, pid INTEGER, born INTEGER, kind TEXT, owner TEXT,
      priority INTEGER, mb INTEGER, drive TEXT, created REAL, started REAL, slot INTEGER);
    CREATE TABLE IF NOT EXISTS history(
      id INTEGER PRIMARY KEY, kind TEXT, owner TEXT, wait REAL, duration REAL, rc INTEGER,
      peak INTEGER, cpu REAL, reads INTEGER, writes INTEGER, ended REAL);
    CREATE TABLE IF NOT EXISTS stats(k TEXT PRIMARY KEY,v NUMERIC);
    """)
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
            db.execute("DELETE FROM tickets WHERE id=?", (r["id"],))


def ticket(db, kind, owner, priority, mb, drive, pid=None, *, created=None):
    pid = pid or os.getpid()
    born = birth(pid)
    if born <= 0:
        raise ProcessLookupError(pid)
    # Allow a workload's observed high-water mark to increase its next reservation.
    prev = db.execute(
        "SELECT peak FROM history WHERE kind=? AND rc=0 ORDER BY ended DESC LIMIT 5", (kind,)
    )
    mb = max([mb] + [min(8192, r[0]) for r in prev])
    return db.execute(
        """INSERT INTO tickets(pid,born,kind,owner,priority,mb,drive,created)
        VALUES(?,?,?,?,?,?,?,?)""",
        (pid, born, kind, owner[:80], priority, mb, drive, NOW() if created is None else created),
    ).lastrowid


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
    rows = list(db.execute("SELECT * FROM tickets ORDER BY id"))
    running = [r for r in rows if r["started"]]
    waiting = [r for r in rows if not r["started"] and r["slot"] is None]
    missing = candidates.difference(r["id"] for r in waiting)
    if missing:
        raise ProcessLookupError(next(iter(missing)))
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


def complete(db, ident, rc, metrics=(0, 0, 0, 0)):
    with tx(db):
        record_completion(db, ident, rc, metrics)


def record_completion(db, ident, rc, metrics, *, named=False):
    """Record history and release the ticket inside the caller's transaction."""
    # A concurrent launcher may already have reaped a crashed task's ticket.
    source = "attempts" if named else "tickets"
    recorded = db.execute(
        f"""INSERT INTO history(kind,owner,wait,duration,rc,peak,cpu,reads,writes,ended)
           SELECT kind,owner,started-created,?-started,?,?,?,?,?,? FROM {source}
           WHERE id=? AND started IS NOT NULL""",
        (NOW(), rc, *metrics, NOW(), ident),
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
        tickets = db.execute("SELECT * FROM tickets").fetchall()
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
        if r["slot"] == -1:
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
        print(
            f"{r['kind']:20} {r['wait']:5.0f} {r['duration']:5.0f} {r['rc']:4} "
            f"{r['peak']:8} {r['cpu']:5.1f} {r['reads']:8} {r['writes']:8}"
        )
