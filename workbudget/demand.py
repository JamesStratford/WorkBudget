"""Learn what each job uses, and decide whether more jobs fit beside the running ones."""

import math
import os

OFF, SHADOW, ON = "off", "shadow", "on"
OCCUPIED = "all slots occupied"
CPU_FULL = "CPU budget"
DISK_FULL = "disk budget"
RECENT_RUNS = 10
SIMILAR_RUNS = 3  # Fewer runs of other commands with the same label say too little.
SETTLED_SECONDS = 20  # A job's first seconds, such as a package restore, are not typical.
LIGHT_DISK_MIB_S = 10
BACKGROUND_DISK_PATIENCE = 300


def sustained(rates):
    """The rate a job stays at or below 80% of the time. A brief burst does not define it."""
    ordered = sorted(rates)
    return ordered[math.ceil(len(ordered) * 0.8) - 1] if ordered else None


def volume_of(path):
    drive = os.path.splitdrive(path)[0]
    return drive[0].upper() if drive[1:] == ":" else ""


def expected(db, kind, command, command_key):
    """Threads and disk MiB/s from this command's runs, then from similar ones, or None."""
    lookups = [("command_key", command_key, 1), ("command", command, SIMILAR_RUNS)]
    if not command_key:
        lookups = [("kind", kind, SIMILAR_RUNS)]
    for column, value, enough in lookups:
        # Runs recorded before sampling began still have a usable average. A quick failure,
        # such as a compile error, says nothing about a full run.
        runs = db.execute(
            f"""SELECT coalesce(threads,cpu/duration),coalesce(disk,(reads+writes)/duration)
                FROM history WHERE {column}=? AND duration>0 AND cpu>0 AND (rc=0 OR duration>=?)
                ORDER BY id DESC LIMIT ?""", (value, SETTLED_SECONDS, RECENT_RUNS),
        ).fetchall()
        if value and len(runs) >= enough:
            return sustained(r[0] for r in runs), sustained(r[1] for r in runs)
    return None, None


class Meter:
    """Turn a running job's cumulative counters into sustained rates."""

    def __init__(self, publish, volume, drive_times):
        self.publish, self.volume, self.drive_times = publish, volume, drive_times
        self.previous = None
        self.threads, self.disk = [], []
        self.first_drive = drive_times(volume)

    def __call__(self, sample):
        if self.previous:
            seconds = sample.time - self.previous.time
            if seconds > 0:
                self.threads.append((sample.cpu - self.previous.cpu) / seconds)
                self.disk.append((sample.transferred - self.previous.transferred) / seconds / 2**20)
        self.previous = sample
        self.publish(sample.resident, sustained(self.threads), sustained(self.disk),
                     self.drive_busy())

    def drive_busy(self):
        """Share of this job's lifetime its drive was busy, whoever was using it."""
        latest = self.drive_times(self.volume)
        if not self.first_drive or not latest or latest[1] <= self.first_drive[1]:
            return None
        idle, elapsed = (new - old for new, old in zip(latest, self.first_drive))
        return min(100, max(0, round(100 * (1 - idle / elapsed))))


def current(row, now):
    """Expected use, raised to what a settled job really uses. Unknown values are None."""
    settled = row["started"] is not None and now - row["started"] >= SETTLED_SECONDS
    rates = []
    for guess, observed in ((row["threads"], row["busy_threads"]), (row["disk"], row["busy_disk"])):
        known = [r for r in (guess, observed if settled else None) if r is not None]
        rates.append(max(known, default=None))
    return rates


def cpu_share(row, now, policy):
    """Threads to budget. Windows slows a job that wants more, so none needs over one slot."""
    fair = policy.cpu_budget / len(policy.masks)
    threads = current(row, now)[0]
    return fair if threads is None else min(threads, fair)


def cpu_blocker(row, foreground, cpu, now, policy):
    """Why this job may not run beyond the normal slots."""
    if row["threads"] is None:
        # Measured jobs cannot use up the normal slots or the last place. Otherwise a steady
        # stream of them would keep a new command from ever running and being measured.
        unmeasured = sum(r["threads"] is None for r in foreground)
        full = unmeasured >= len(policy.masks) or len(foreground) >= policy.max_jobs
        return OCCUPIED if full else ""
    if len(foreground) >= policy.max_jobs - 1:
        return OCCUPIED
    share = cpu_share(row, now, policy)
    committed = sum(cpu_share(r, now, policy) for r in foreground)
    # Programs outside the queue, such as a game, only show up in the live load.
    idle = (100 - cpu) / 100 * os.cpu_count()
    return "" if share <= min(policy.cpu_budget - committed, idle) else CPU_FULL


def heavy_disk(row, now):
    """Expected MiB/s, or 0 where it is unknown or too little to matter."""
    rate = current(row, now)[1] or 0
    return rate if row["volume"] and rate >= LIGHT_DISK_MIB_S else 0


def disk_blocker(row, others, now, policy):
    """Why this job may not share its drive. A job alone on its drive always may."""
    rate = heavy_disk(row, now)
    busy = sum(heavy_disk(r, now) for r in others if r["volume"] == row["volume"])
    return DISK_FULL if rate and busy and busy + rate > policy.disk_mib_s else ""


def competes(row, blocked, why, now):
    """Whether starting this job uses what the blocked one is waiting for."""
    if why != DISK_FULL:
        return True
    return bool(heavy_disk(row, now)) and row["volume"] == blocked["volume"]
