"""Durable, coalescing requests. Only names from the user's config are executable."""

import os
import subprocess as sp
import sys
import time
from pathlib import Path

from .queue import put, stat, ticket, tx, wait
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


def finish(db, tasks, row, rc):
    now = time.time()
    name = row["name"]
    with tx(db):
        if rc:
            backoff = min(1800, 30 * 2 ** min(6, row["failures"]))
            db.execute(
                "UPDATE inbox SET failures=failures+1,due=? WHERE name=?", (now + backoff, name)
            )
        else:
            put(db, "done:" + name, now)
            db.execute("DELETE FROM inbox WHERE name=? AND seq=?", (name, row["seq"]))
            # A request arrived while this generation was running.
            task = tasks[name]
            db.execute(
                "UPDATE inbox SET first=?,due=?,failures=0 WHERE name=?",
                (now, now + max(task.cooldown, task.delay), name),
            )


def ready(db, tasks):
    rows = {r["name"]: r for r in db.execute("SELECT * FROM inbox ORDER BY first,rowid")}
    unknown = set(rows) - tasks.keys()
    if unknown:
        raise ValueError("Unconfigured pending task: " + ", ".join(sorted(unknown)))
    for name, row in rows.items():
        if row["due"] > time.time():
            continue
        # A fresh burst after a successful prerequisite must not starve downstream work.
        if any(
            p in rows
            and (
                rows[p]["failures"]
                or rows[p]["first"] <= row["due"]
                or stat(db, "done:" + p) < row["due"]
            )
            for p in tasks[name].after
        ):
            continue
        yield row


def launch(*args):
    return [sys.executable, "-I", str(Path(__file__).with_name("__main__.py")), *args]


def serve(db, policy, tasks):
    pid = os.getpid()
    with tx(db):
        other = int(stat(db, "worker"))
        if other and birth(other) in (-1, stat(db, "born")):
            return 0
        put(db, "worker", pid)
        put(db, "born", birth(pid))
    try:
        while True:
            with tx(db):
                if not db.execute("SELECT 1 FROM inbox").fetchone():
                    put(db, "worker", 0)
                    return 0
                row = next(ready(db, tasks), None)
            if not row:
                time.sleep(1)
                continue
            name = row["name"]
            task = tasks[name]
            ident = ticket(db, task.kind, name, 3, task.memory_mib, task.drives)
            try:
                wait(db, ident, policy)
                # Refresh after waiting so requests made before admission share one run.
                row = next((r for r in ready(db, tasks) if r["name"] == name), None)
                if row is None:
                    continue
                rc = sp.call(launch("_task", name, str(ident)), stdin=sp.DEVNULL)
                finish(db, tasks, row, rc)
                if rc:
                    print(
                        f"[workbudget] {name} exited {rc}, retry scheduled",
                        file=sys.stderr,
                        flush=True,
                    )
            finally:
                db.execute("DELETE FROM tickets WHERE id=?", (ident,))
    finally:
        with tx(db):
            if stat(db, "worker") == pid:
                put(db, "worker", 0)
