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
def tx(db):
    db.execute("BEGIN IMMEDIATE")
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


def ticket(db, kind, owner, priority, mb, drive, pid=None):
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
        (pid, born, kind, owner[:80], priority, mb, drive, NOW()),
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
    now = NOW()
    with tx(db):
        reap(db)
        rows = list(db.execute("SELECT * FROM tickets ORDER BY id"))
        running = [r for r in rows if r["started"]]
        waiting = [r for r in rows if not r["started"] and r["slot"] is None]
        if not any(r["id"] == ident for r in waiting):
            raise ProcessLookupError(ident)
        free = available()
        for r in sorted(
            waiting,
            key=lambda x: (max(0, x["priority"] - int((now - x["created"]) / 120)), x["id"]),
        ):
            why = fits(r, running, free, cpu, now, policy)
            if why:
                if r["id"] == ident:
                    return None, why
                continue
            if r["id"] != ident:
                return None, "earlier eligible job"
            slot = next(
                i for i in range(len(policy.masks)) if not any(x["slot"] == i for x in running)
            )
            db.execute("UPDATE tickets SET started=?,slot=? WHERE id=?", (now, slot, ident))
            return slot, ""
    raise RuntimeError("ticket disappeared")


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
        db.execute(
            """INSERT INTO history(kind,owner,wait,duration,rc,peak,cpu,reads,writes,ended)
         SELECT kind,owner,started-created,?-started,?,?,?,?,?,? FROM tickets WHERE id=? AND started IS NOT NULL""",
            (NOW(), rc, *metrics, NOW(), ident),
        )
        db.execute("DELETE FROM tickets WHERE id=?", (ident,))
        db.execute("DELETE FROM history WHERE id <= (SELECT max(id)-500 FROM history)")


def status(db, policy):
    prev = system()
    time.sleep(0.25)
    print(
        f"CPU {busy(prev)}%   available {available()} MiB   reserve {policy.reserve_mib} MiB   slots {len(policy.masks)}   threads/slot {policy.masks[0].bit_count()}   merged {int(stat(db, 'merged'))}"
    )
    with tx(db):
        for r in db.execute("SELECT * FROM tickets"):
            if birth(r["pid"]) not in (-1, r["born"]):
                continue
            label = f"slot {r['slot']}" if r["started"] else "waiting"
            if r["slot"] == -1:
                label = "joining verification"
            if not r["started"]:
                label += " (" + str(r["mb"]) + " MiB requested)"
            print(label, r["owner"], r["kind"], r["pid"], str(int(NOW() - r["created"])) + "s")
        for r in db.execute("SELECT * FROM inbox ORDER BY first LIMIT 20"):
            print(
                "inbox",
                r["name"],
                "requests",
                r["seq"],
                "retry",
                r["failures"],
                "due",
                max(0, int(r["due"] - NOW())),
            )
        print("Recent work          wait/s run/s exit peak/MiB cpu/s read/MiB write/MiB")
        for r in db.execute("SELECT * FROM history ORDER BY id DESC LIMIT 8"):
            print(
                f"{r['kind']:20} {r['wait']:5.0f} {r['duration']:5.0f} {r['rc']:4} {r['peak']:8} {r['cpu']:5.1f} {r['reads']:8} {r['writes']:8}"
            )
