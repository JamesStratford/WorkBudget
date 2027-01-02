"""Manual controls from the dashboard, obeyed by every launcher sharing the queue.

Callers that change something hold the queue's write transaction.
"""

import math
from dataclasses import replace

from . import demand
from .windows import physical_mib

START, NEXT, STOP = "start", "next", "stop"
PAUSED = "the user's pause to end"
UNTIL_RESUMED = math.inf
PAUSE_KEY = "paused_until"
SETTINGS = ("slots", "packing", "reserve_mib", "patience")
SHARED_CPU_SETTINGS = ("slots", "packing")  # Pinned slots own their processors.
MAX_SLOTS = 16
MAX_PATIENCE = 3600


def supported(db):
    """Whether the queue was upgraded by a version whose launchers obey these controls."""
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='controls'").fetchone())


def chosen(db):
    """Settings changed by hand, by name."""
    return {k: v for k, v in db.execute("SELECT k,v FROM controls") if k in SETTINGS}


def effective(db, policy):
    """The configured policy with the settings that were changed by hand."""
    changes = chosen(db)
    if not policy.workers:
        for name in SHARED_CPU_SETTINGS:
            changes.pop(name, None)
    slots = changes.pop("slots", None)
    if slots:
        changes.update(masks=[policy.masks[0]] * slots, max_jobs=max(policy.max_jobs, slots))
    return replace(policy, **changes)


def highest(name):
    # Half of the RAM still leaves room for a typical job.
    return {"slots": MAX_SLOTS, "reserve_mib": physical_mib() // 2, "patience": MAX_PATIENCE}[name]


def change(db, policy, name, value):
    """Set one setting for every launcher, or return it to the configuration with None."""
    if name not in SETTINGS:
        raise ValueError(f"Unknown setting: {name}")
    if value is None:
        db.execute("DELETE FROM controls WHERE k=?", (name,))
        return
    if name in SHARED_CPU_SETTINGS and not policy.workers:
        raise ValueError(f'{name} can only change with cpu = "shared"')
    if name == "packing":
        if value not in (demand.OFF, demand.SHADOW, demand.ON):
            raise ValueError('packing must be "off", "shadow" or "on"')
    else:
        low = 1 if name == "slots" else 0
        if type(value) is not int or not low <= value <= highest(name):
            raise ValueError(f"{name} must be an integer from {low} to {highest(name)}")
    db.execute("INSERT OR REPLACE INTO controls VALUES(?,?)", (name, value))


def pause_end(db):
    """When the pause ends, UNTIL_RESUMED, or 0 without one. It may have passed."""
    row = db.execute("SELECT v FROM controls WHERE k=?", (PAUSE_KEY,)).fetchone()
    return row[0] if row else 0


def pause(db, until):
    db.execute("INSERT OR REPLACE INTO controls VALUES(?,?)", (PAUSE_KEY, until))


def resume(db):
    db.execute("DELETE FROM controls WHERE k=?", (PAUSE_KEY,))


def ask(db, ident, request):
    """Leave a request for the launcher that owns a job. It acts within about two seconds."""
    if request not in (START, NEXT, STOP):
        raise ValueError(f"Unknown request: {request}")
    job = db.execute(
        "SELECT started,steerable,request FROM tickets WHERE id=?", (ident,)).fetchone()
    if not job:
        raise LookupError("That job is no longer in the queue.")
    if not job["steerable"]:  # A named task, or a launcher from before these controls.
        raise ValueError("That job's launcher does not take requests.")
    if job["request"] == STOP:
        raise ValueError("That job is already stopping.")
    if request != STOP and job["started"] is not None:
        raise ValueError("That job has already started.")
    db.execute("UPDATE tickets SET request=? WHERE id=?", (request, ident))


def asked_to_stop(db, ident):
    row = db.execute("SELECT request FROM tickets WHERE id=?", (ident,)).fetchone()
    return bool(row) and row["request"] == STOP
