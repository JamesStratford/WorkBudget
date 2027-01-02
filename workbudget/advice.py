"""Tell a caller why its job has not started, when it might, and what it can do instead."""

import math
import statistics

from . import controls, queue
from .windows import available

NEVER = math.inf
UNKNOWN = None
SETTLING_SECONDS = 3  # One busy CPU sample should not send an agent away.
PLACE_KEPT_SECONDS = 600


def expected_runtime(db, job):
    """Typical duration of the same command, then of similar ones. An interrupted run ended early."""
    lookups = [("command_key", job["command_key"]), ("command", job["command"])]
    if not job["command_key"]:
        lookups = [("kind", job["kind"])]
    for column, value in lookups:
        durations = [r[0] for r in db.execute(
            f"""SELECT duration FROM history WHERE {column}=? AND duration>0 AND rc!=?
                ORDER BY id DESC LIMIT ?""", (value, queue.INTERRUPTED, queue.RECENT_RUNS),
        )]
        if value and durations:
            return statistics.median(durations)
    return UNKNOWN


def remaining(db, job, now):
    expected = expected_runtime(db, job)
    if expected is UNKNOWN:
        return UNKNOWN
    elapsed = now - job["started"]
    # A job that has overrun gives no better guide than how long it has run already.
    return max(expected - elapsed, elapsed * 0.25)


def forecast(row, running, free, now, policy):
    """Earliest start in seconds as (remaining, job) pairs finish, or UNKNOWN or NEVER.

    Jobs ahead in the queue may delay it further.
    """
    finishing = sorted(running, key=lambda r: NEVER if r[0] is UNKNOWN else r[0])
    start = 0
    while True:
        active = [job for _, job in finishing]
        drained = not (row["solo"] and active)
        if drained and not queue.fits(row, active, free, 0, now, policy):
            return start
        if not finishing:
            return NEVER
        start, job = finishing.pop(0)
        free += job["mb"] if job["used"] is None else job["used"]


class Situation:
    """One consistent view of the queue from a waiting ticket's position."""

    def __init__(self, db, ident, policy):
        now = queue.NOW()
        rows, _ = queue.ticket_snapshot(db)
        self.policy = policy = controls.effective(db, policy)
        self.free = available()
        self.row = next(r for r in rows if r["id"] == ident)
        self.running = [(remaining(db, r, now), r) for r in rows if r["started"] is not None]
        self.now = now
        place = queue.ranking(self.row, now)
        self.ahead = sum(
            r["started"] is None and queue.ranking(r, now) < place for r in rows
        )
        self.measured = bool(queue.measured_memory(db, self.row["command_key"]))
        # Zero means something the forecast cannot time is in the way, such as CPU load,
        # jobs ahead or room held for a larger one.
        self.start = forecast(self.row, self.running, self.free, now, policy) or UNKNOWN
        pause_end = controls.pause_end(db)
        if pause_end == controls.UNTIL_RESUMED:
            self.start = UNKNOWN
        elif pause_end > now:
            self.start = max(self.start or 0, pause_end - now)

    def explain(self, blocker):
        row = self.row
        foreground = [r for _, r in self.running if r["priority"] < queue.BACKGROUND_PRIORITY]
        reserve = queue.reserve_for(row, foreground, self.policy)
        held = sum(queue.outstanding(r, self.now) for _, r in self.running)
        source = "as requested" if row["claimed"] else (
            "measured on earlier runs" if self.measured else "estimated")
        lines = [
            f"Blocked by: {blocker}.",
            f"Memory: needs {row['mb']} MiB ({source}) and leaves {reserve} MiB for Windows. "
            f"{self.free} MiB is free, {held} MiB of it held for running jobs.",
        ]
        for left, job in self.running:
            ends = "time left unknown" if left is UNKNOWN else f"about {duration(left)} left"
            lines.append(
                f"Running: {job['owner']}, {job['command'] or job['kind']}, "
                f"for {duration(self.now - job['started'])}, {ends}."
            )
        if self.ahead:
            lines.append(f"Queue: {self.ahead} ahead of this job.")
        lines.append("Expected start: " + self.expected_start())
        return lines

    def expected_start(self):
        if self.start == NEVER:
            return "not by waiting. Programs outside the queue are using the memory it needs."
        if self.start is UNKNOWN:
            return "not known yet."
        return f"in about {duration(self.start)}" + (", or later." if self.ahead else ".")

    def options(self, blocker, place_kept):
        choices = []
        if self.start != NEVER:
            again = "in a few minutes" if self.start is UNKNOWN else f"in {duration(self.start)}"
            kept = f" Your place is kept for {duration(place_kept)}." if place_kept else ""
            choices.append(
                "Do lighter work (reading, editing, git) and run the same command again "
                f"{again}.{kept}"
            )
            choices.append(
                "If nothing else is left to do, run it as a background task with --wait."
            )
        if controls.PAUSED not in str(blocker):  # A pause holds small jobs too.
            choices.append("Run something smaller now, such as one project or one test class.")
        if queue.MEMORY_RESERVE in str(blocker) and not self.row["claimed"]:
            doubt = "may come from an unusual run" if self.measured else "is a guess"
            choices.append(
                f"The memory figure {doubt}. If you know the real peak, pass --memory MIB."
            )
        if self.start == NEVER:
            choices.append("Use --solo to run alone. Windows may page, which slows the PC.")
        return [f"Option {i}: {choice}" for i, choice in enumerate(choices, 1)]


def duration(seconds):
    if seconds < 90:
        return f"{max(1, round(seconds))}s"
    return f"{round(seconds / 60)} min"


def place_kept(situation):
    if situation.start in (UNKNOWN, NEVER):
        return PLACE_KEPT_SECONDS
    return max(PLACE_KEPT_SECONDS, 2 * situation.start)


class Patience:
    """Decide while waiting whether to keep waiting or report back to the caller."""

    def __init__(self, db, ident, policy, limit):
        self.db, self.ident, self.policy, self.limit = db, ident, policy, limit

    def __call__(self, blocker, waited):
        # A follower gets its answer from the run it joined. Leaving would repeat that work.
        if blocker == queue.JOINING or waited < min(SETTLING_SECONDS, self.limit):
            return
        start = Situation(self.db, self.ident, self.policy).start
        predicted = 0 if start is UNKNOWN else start
        if waited >= self.limit or predicted > self.limit - waited:
            raise queue.Deferred(blocker, self.ident)
