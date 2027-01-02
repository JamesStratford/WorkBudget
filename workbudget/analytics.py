"""Turn the queue's history into what it costs and what it prevents."""

import math
import statistics
import time
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass

from .queue import INTERRUPTED

NO_WAIT_SECONDS = 5  # A free slot still takes a moment to claim.
SKIPPED = ("override", "manual")
UNSTARTED = ("deferred", "timeout", "stopped")
MOST_BESIDE = 5  # "Five or more". Busier moments are too rare to tell apart.
SHORTEST_COMPARABLE = 5  # Startup noise dominates shorter runs.
CALM_RUNS = 2  # Undisturbed runs needed before a command says what a normal run takes.
ENOUGH_RUNS = 5  # Fewer runs say too little about one level of contention.
TOP = 12
STEPS = (600, 1800, 7200, 14400, 86400)
MOST_BUCKETS = 48


@dataclass(frozen=True)
class Job:
    requested: float
    started: float | None  # None for a job that never ran, or still waits.
    ended: float  # So far, for a job that is still in the queue.
    mode: str
    owner: str
    label: str
    command_key: str | None = None
    rc: int | None = None
    blocker: str | None = None
    sooner: float | None = None

    @property
    def foreground(self):
        return self.mode != "background"

    @property
    def waited(self):
        return (self.ended if self.started is None else self.started) - self.requested

    @property
    def duration(self):
        return 0 if self.started is None else self.ended - self.started

    @property
    def counts_wait(self):
        """A deferred job that returns is recorded again, with its wait from the first request."""
        return self.foreground and self.mode != "deferred"


def finished_jobs(db):
    for r in db.execute(
        """SELECT wait,duration,ended,mode,owner,kind,command,command_key,rc,blocker,pack_saved
           FROM history WHERE ended IS NOT NULL ORDER BY id"""
    ):
        begun = r["ended"] - r["duration"]
        yield Job(
            begun - max(0, r["wait"]), None if r["mode"] in UNSTARTED else begun, r["ended"],
            r["mode"] or "queued", r["owner"], r["command"] or r["kind"], r["command_key"],
            r["rc"], r["blocker"], r["pack_saved"],
        )


def active_jobs(tickets, now, *, background_priority):
    for r in tickets:
        mode = "background" if r["priority"] >= background_priority else "queued"
        yield Job(r["created"], r["started"], now, mode, r["owner"], r["command"] or r["kind"])


class Occupancy:
    """How many intervals are open at each moment."""

    def __init__(self, intervals):
        changes = defaultdict(int)
        for start, end in intervals:
            changes[start] += 1
            changes[end] -= 1
        self.times, self.counts, self.totals = [], [], []
        count = total = previous = 0
        for moment in sorted(changes):
            total += count * (moment - previous)
            count += changes[moment]
            previous = moment
            self.times.append(moment)
            self.counts.append(count)
            self.totals.append(total)

    def until(self, moment):
        """Seconds spent open by all intervals together, up to this moment."""
        i = bisect_right(self.times, moment) - 1
        return self.totals[i] + self.counts[i] * (moment - self.times[i]) if i >= 0 else 0

    def average(self, start, end):
        return (self.until(end) - self.until(start)) / (end - start) if end > start else 0


class Contention:
    """How much longer the same command takes when others run beside it, from its own history."""

    def __init__(self, jobs):
        ran = [j for j in jobs if j.foreground and j.duration > 0]
        self.actual = Occupancy((j.started, j.ended) for j in ran)
        # Without a queue each job would have started as soon as it was requested.
        self.unqueued = Occupancy((j.requested, j.requested + j.duration) for j in ran)
        self.levels = self.measure(ran)
        self.factors = self.smooth(self.levels)

    def beside(self, job):
        return max(0, self.actual.average(job.started, job.ended) - 1)

    def beside_unqueued(self, job):
        end = job.requested + job.duration
        return max(0, self.unqueued.average(job.requested, end) - 1)

    def measure(self, ran):
        """Median run time at each level, relative to the same command's undisturbed runs."""
        runs = defaultdict(list)
        for job in ran:
            if job.command_key and job.rc == 0 and job.duration >= SHORTEST_COMPARABLE:
                runs[job.command_key].append((level(self.beside(job)), job.duration))
        ratios = defaultdict(list)
        for observed in runs.values():
            calm = [duration for beside, duration in observed if beside == 0]
            if len(calm) < CALM_RUNS:
                continue
            normal = statistics.median(calm)
            for beside, duration in observed:
                ratios[beside].append(duration / normal)
        return [
            {"beside": n, "runs": len(ratios[n]),
             "ratio": statistics.median(ratios[n]) if ratios[n] else None}
            for n in range(MOST_BESIDE + 1)
        ]

    @staticmethod
    def smooth(levels):
        """More company never counts as faster, and a thin sample adds nothing."""
        factors, highest = [], 1
        for entry in levels:
            if entry["runs"] >= ENOUGH_RUNS:
                highest = max(highest, entry["ratio"])
            factors.append(highest)
        return factors

    def slowdown(self, job):
        """Seconds this job lost to others beside it, and would have lost without a queue."""
        actual = self.factors[level(self.beside(job))]
        unqueued = self.factors[level(self.beside_unqueued(job))]
        undisturbed = job.duration / actual
        return undisturbed * (actual - 1), undisturbed * (unqueued - 1)


def level(beside):
    return min(MOST_BESIDE, int(beside + 1e-6))


def mean(values):
    values = list(values)
    return statistics.fmean(values) if values else None


def percentile(values, share):
    ordered = sorted(values)
    return ordered[math.ceil(len(ordered) * share) - 1] if ordered else None


def impact(jobs, contention):
    """Costs and benefits of the queue for jobs someone was waiting for."""
    foreground = [j for j in jobs if j.foreground]
    ran = [j for j in foreground if j.duration > 0]
    skipped = [j for j in ran if j.mode in SKIPPED]
    admitted = [j for j in ran if j.mode not in SKIPPED]
    lost = avoided = 0
    for job in ran:
        actual, unqueued = contention.slowdown(job)
        lost += actual
        avoided += unqueued - actual
    waits = [j.waited for j in admitted]
    return {
        "jobs": len(ran),
        "run": sum(j.duration for j in ran),
        "waited": sum(j.waited for j in foreground if j.counts_wait),
        "median_wait": percentile(waits, 0.5),
        "long_wait": percentile(waits, 0.9),
        "no_wait": sum(w < NO_WAIT_SECONDS for w in waits),
        "admitted": len(admitted),
        "measured": any(e["beside"] and e["runs"] >= ENOUGH_RUNS for e in contention.levels),
        "avoided": avoided,
        "lost": lost,
        "skipped": len(skipped),
        "skipped_beside": mean(contention.beside(j) for j in skipped),
        "admitted_beside": mean(contention.beside(j) for j in admitted),
        "deferred": sum(j.mode == "deferred" for j in foreground),
        "timeouts": sum(j.mode == "timeout" for j in foreground),
        "sooner_jobs": sum(j.sooner is not None for j in jobs),
        "sooner": sum(j.sooner or 0 for j in jobs),
    }


def step_for(seconds):
    return next((s for s in STEPS if seconds / s <= MOST_BUCKETS), STEPS[-1])


def edges(since, now):
    """Bucket edges on round local times, ending now."""
    step = step_for(now - since)
    offset = time.localtime(now).tm_gmtoff
    first = math.floor((since + offset) / step) * step - offset
    return [*range(int(first), math.ceil(now), step), now]


def outcome(job):
    if job.mode in SKIPPED:
        return "skipped"
    if job.started is None:
        return "not_started"
    return "at_once" if job.waited < NO_WAIT_SECONDS else "waited"


def timeline(jobs, active, since, now):
    """Average jobs running and waiting, and how jobs started, in each time bucket."""
    everything = [*jobs, *active]
    running = Occupancy((j.started, j.ended) for j in everything
                        if j.foreground and j.started is not None)
    background = Occupancy((j.started, j.ended) for j in everything
                           if not j.foreground and j.started is not None)
    waiting = Occupancy((j.requested, j.ended if j.started is None else j.started)
                        for j in everything if j.counts_wait)
    marks = edges(since, now)
    buckets = [
        {"start": start, "end": end, "running": running.average(start, end),
         "background": background.average(start, end), "waiting": waiting.average(start, end),
         "at_once": 0, "waited": 0, "skipped": 0, "not_started": 0}
        for start, end in zip(marks, marks[1:])
    ]
    for job in jobs:
        if job.foreground and job.ended >= since:
            # A job that ended this instant falls on the last edge.
            i = min(bisect_right(marks, job.ended), len(buckets)) - 1
            buckets[i][outcome(job)] += 1
    return buckets


def blockers(jobs):
    """Waiting time by the last thing that held each job."""
    totals = defaultdict(lambda: [0, 0])
    for job in jobs:
        if job.counts_wait and job.mode not in SKIPPED and job.waited >= NO_WAIT_SECONDS:
            total = totals[job.blocker or "not recorded"]
            total[0] += job.waited
            total[1] += 1
    return [{"blocker": name, "waited": waited, "jobs": count}
            for name, (waited, count) in sorted(totals.items(), key=lambda x: -x[1][0])]


def grouped(jobs, name, order):
    groups = defaultdict(list)
    for job in jobs:
        if job.foreground:
            groups[getattr(job, name)].append(job)
    rows = []
    for key, members in groups.items():
        ran = [j for j in members if j.started is not None]
        rows.append({
            "name": key, "jobs": len(ran), "run": sum(j.duration for j in ran),
            "typical": percentile([j.duration for j in ran], 0.5),
            "waited": sum(j.waited for j in members if j.counts_wait),
            "skipped": sum(j.mode in SKIPPED for j in ran),
            "failed": sum(j.rc not in (0, None, INTERRUPTED) for j in ran),
        })
    return sorted(rows, key=lambda row: -row[order])[:TOP]


def summary(jobs, active, hours, now):
    """Everything the dashboard draws for one period. All times are in seconds."""
    jobs = list(jobs)
    since = now - hours * 3600
    recent = [j for j in jobs if j.ended >= since]
    contention = Contention(jobs)
    background = [j for j in recent if not j.foreground and j.started is not None]
    return {
        "since": since, "now": now, "first": min((j.ended for j in jobs), default=None),
        "impact": impact(recent, contention),
        "background": {"jobs": len(background), "run": sum(j.duration for j in background)},
        "slowdown": contention.levels,
        "timeline": timeline(jobs, list(active), since, now),
        "blockers": blockers(recent),
        "owners": grouped(recent, "owner", "waited"),
        "commands": grouped(recent, "label", "run"),
    }
