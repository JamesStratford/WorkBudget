"""The dashboard's numbers, on histories small enough to check by hand."""

import random
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from workbudget import analytics, queue
from workbudget.analytics import Contention, Job, Occupancy

NOW = 1_800_000_000
HOUR = 3600


def job(requested, started, ended, mode="queued", key="command", rc=0, **fields):
    return Job(requested, started, ended, mode, fields.pop("owner", "owner"),
               fields.pop("label", "tool"), key, rc, **fields)


def repeated(beside, duration, runs, start):
    """Runs of one command, each with this many longer jobs alongside for all of it."""
    jobs = []
    for i in range(runs):
        begin = start + i * 1000
        jobs.append(job(begin, begin, begin + duration))
        jobs += [job(begin, begin, begin + duration, key=f"other {i} {n}") for n in range(beside)]
    return jobs


class Measures(unittest.TestCase):
    def test_occupancy_matches_counting_each_second(self):
        dice = random.Random(7)
        for _ in range(200):
            spans = [(a, a + dice.randint(0, 20)) for a in
                     (dice.randint(0, 60) for _ in range(dice.randint(0, 12)))]
            start = dice.randint(-5, 70)
            end = start + dice.randint(1, 30)
            counted = sum(a <= second < b for second in range(start, end) for a, b in spans)
            self.assertAlmostEqual(Occupancy(spans).average(start, end), counted / (end - start))

    def test_contention_compares_a_command_with_its_own_calm_runs(self):
        jobs = repeated(0, 100, 6, NOW) + repeated(3, 150, 6, NOW + 50_000)
        contention = Contention(jobs)
        self.assertEqual(contention.levels[3], {"beside": 3, "runs": 6, "ratio": 1.5})
        self.assertEqual(contention.factors, [1, 1, 1, 1.5, 1.5, 1.5])

    def test_thin_or_faster_samples_claim_no_slowdown(self):
        thin = repeated(0, 100, 6, NOW) + repeated(2, 900, 4, NOW + 50_000)
        self.assertEqual(Contention(thin).factors, [1] * 6)
        faster = repeated(0, 100, 6, NOW) + repeated(2, 50, 6, NOW + 50_000)
        self.assertEqual(Contention(faster).factors, [1] * 6)

    def test_failures_and_background_tasks_do_not_shape_the_curve(self):
        calm = repeated(0, 100, 6, NOW)
        noise = [job(NOW + 90_000 + i * 1000, NOW + 90_000 + i * 1000, NOW + 90_900 + i * 1000,
                     rc=1) for i in range(6)]
        idle = [job(NOW, NOW, NOW + 50_000, mode="background", key=None)]
        self.assertEqual(Contention(calm + noise + idle).levels, Contention(calm).levels)


class Impact(unittest.TestCase):
    def setUp(self):
        self.curve = repeated(0, 100, 6, NOW - 500_000) + repeated(1, 200, 6, NOW - 300_000)

    def impact(self, jobs):
        return analytics.impact(jobs, Contention(self.curve + jobs))

    def test_queue_gets_credit_only_for_overlap_it_prevented(self):
        first = job(NOW, NOW, NOW + 100, key="a")
        queued = self.impact([first, job(NOW, NOW + 100, NOW + 200, key="b")])
        self.assertAlmostEqual(queued["avoided"], 200)  # Each would have taken twice as long.
        self.assertEqual((queued["lost"], queued["waited"]), (0, 100))
        idle = self.impact([first, job(NOW + 100, NOW + 300, NOW + 400, key="b")])
        self.assertEqual((idle["avoided"], idle["waited"]), (0, 200))  # A wait that helped nobody.

    def test_overrides_show_up_as_contention_still_lost(self):
        result = self.impact([job(NOW, NOW, NOW + 200, key="a"),
                              job(NOW, NOW, NOW + 200, mode="override", key="b")])
        self.assertAlmostEqual(result["lost"], 200)
        self.assertEqual((result["avoided"], result["skipped"], result["admitted"]), (0, 1, 1))
        self.assertEqual((result["skipped_beside"], result["admitted_beside"]), (1, 1))

    def test_deferred_wait_is_counted_once(self):
        gave_up = job(NOW, None, NOW + 30, mode="deferred", rc=75)
        returned = job(NOW, NOW + 500, NOW + 600)
        timed_out = job(NOW, None, NOW + 900, mode="timeout", rc=125)
        result = self.impact([gave_up, returned, timed_out])
        self.assertEqual((result["waited"], result["jobs"]), (1400, 1))
        self.assertEqual((result["deferred"], result["timeouts"]), (1, 1))

    def test_background_work_costs_nobody_a_wait(self):
        result = self.impact([job(NOW, NOW + 900, NOW + 1000, mode="background")])
        self.assertEqual((result["waited"], result["jobs"], result["median_wait"]), (0, 0, None))


class Periods(unittest.TestCase):
    def test_timeline_keeps_every_second_and_every_job(self):
        dice = random.Random(3)
        jobs = []
        for _ in range(300):
            requested = NOW - dice.randint(0, 20 * HOUR)
            started = requested + dice.randint(0, 900)
            mode = dice.choice(["queued", "override", "background", "timeout"])
            jobs.append(job(requested, None if mode == "timeout" else started,
                            min(NOW, started + dice.randint(1, 900)), mode=mode))
        for hours in (6, 24, 72, 168, 720):
            buckets = analytics.timeline(jobs, [], NOW - hours * HOUR, NOW)
            self.assertLessEqual(len(buckets), analytics.MOST_BUCKETS + 2)
            counted = sum(b[k] for b in buckets for k in ("at_once", "waited", "skipped", "not_started"))
            recent = [j for j in jobs if j.foreground and j.ended >= NOW - hours * HOUR]
            self.assertEqual(counted, len(recent))
            if hours >= 24:
                busy = sum(b["running"] * (b["end"] - b["start"]) for b in buckets)
                self.assertAlmostEqual(busy, sum(j.duration for j in jobs if j.foreground), places=2)

    def test_active_jobs_extend_the_timeline_to_now(self):
        active = [Job(NOW - 600, NOW - 300, NOW, "queued", "a", "x"),
                  Job(NOW - 300, None, NOW, "queued", "b", "x")]
        last = analytics.timeline([], active, NOW - 6 * HOUR, NOW)[-1]
        self.assertGreater(last["running"], 0)
        self.assertGreater(last["waiting"], 0)

    def test_empty_history(self):
        result = analytics.summary([], [], 24, NOW)
        self.assertEqual((result["impact"]["jobs"], result["first"]), (0, None))
        self.assertEqual((result["owners"], result["blockers"]), ([], []))

    def test_history_rows_become_jobs(self):
        with tempfile.TemporaryDirectory() as root, closing(queue.connect(Path(root))) as db:
            ident = queue.ticket(db, "build", "me", 2, 64, "", command="tool")
            db.execute("UPDATE tickets SET created=created-50,blocker='CPU pressure' WHERE id=?",
                       (ident,))
            queue.record_unstarted(db, ident, 125, "timeout")
            ident = queue.ticket(db, "build", "me", 2, 64, "", command="tool")
            db.execute("UPDATE tickets SET created=created-50,started=created-20,slot=0 WHERE id=?",
                       (ident,))
            queue.complete(db, ident, 3)
            timed_out, ran = analytics.finished_jobs(db)
        self.assertIsNone(timed_out.started)
        self.assertAlmostEqual(timed_out.waited, 50, delta=2)
        self.assertEqual((timed_out.blocker, timed_out.label), ("CPU pressure", "tool"))
        self.assertAlmostEqual(ran.waited, 30, delta=2)
        self.assertAlmostEqual(ran.duration, 20, delta=2)
        self.assertEqual(ran.rc, 3)

    def test_groups_show_failures_but_not_interrupted_jobs(self):
        jobs = [job(NOW, NOW, NOW + 10, rc=rc, mode=mode) for rc, mode in
                ((0, "queued"), (1, "override"), (130, "queued"), (0, "background"))]
        row, = analytics.grouped(jobs, "owner", "run")
        self.assertEqual((row["jobs"], row["failed"], row["skipped"], row["run"]), (3, 1, 1, 30))

    def test_blockers_add_up_to_the_waits_behind_them(self):
        jobs = [job(NOW - 100, NOW, NOW, blocker="memory reserve"),
                job(NOW - 50, NOW, NOW, blocker="memory reserve"),
                job(NOW - 10, NOW, NOW), job(NOW - 1, NOW, NOW, blocker="brief")]
        self.assertEqual(analytics.blockers(jobs), [
            {"blocker": "memory reserve", "waited": 150, "jobs": 2},
            {"blocker": "not recorded", "waited": 10, "jobs": 1}])


if __name__ == "__main__":
    unittest.main()
