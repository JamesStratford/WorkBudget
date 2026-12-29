"""Measuring what jobs use, and packing more of them in when they fit together."""

import io
import os
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from workbudget import config, demand, queue, runner, windows

LIGHT, HEAVY_DISK = (1.5, 5), (1.5, 300)
HELD = "larger job that has waited its turn"


class PackingCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.enterContext(closing(queue.connect(self.root)))
        self.free = self.enterContext(patch.object(queue, "available", return_value=30000))
        self.enterContext(patch.object(queue, "physical_mib", return_value=32768))
        self.enterContext(patch.object(demand.os, "cpu_count", return_value=16))
        self.policy = config.Policy([2**14 - 1] * 2, 6144, (), workers=8, packing="on")

    def ran(self, key, threads, disk, times=1):
        for _ in range(times):
            self.db.execute(
                """INSERT INTO history(kind,owner,wait,duration,rc,peak,cpu,reads,writes,ended,
                   command,command_key,resident,threads,disk)
                   VALUES('build','x',0,60,0,1,60,0,0,?,?,?,500,?,?)""",
                (queue.NOW(), "tool " + key, key, threads, disk))

    def new(self, key, uses=None, volume="C", priority=2, **options):
        if uses:
            self.ran(key, *uses)
        return queue.ticket(self.db, "build", key, priority, 500, "", command="tool " + key,
                            command_key=key, volume=volume, **options)

    def admit(self, ident, cpu=0):
        return queue.admit(self.db, ident, cpu, self.policy)

    def running(self, *keys, uses=None, **options):
        started = [self.new(key, uses, **options) for key in keys]
        for ident in started:
            self.assertIsNotNone(self.admit(ident)[0])
        return started

    def row(self, ident):
        return self.db.execute("SELECT * FROM tickets WHERE id=?", (ident,)).fetchone()


class Packing(PackingCase):
    def test_light_jobs_run_beyond_the_slots_up_to_the_limit(self):
        self.running(*"abcde", uses=LIGHT)
        self.assertEqual(self.admit(self.new("f", LIGHT)), (None, demand.OCCUPIED))
        self.assertEqual(self.admit(self.new("new"))[0], 5)  # The last place is for new commands.
        slots = [r[0] for r in self.db.execute(
            "SELECT slot FROM tickets WHERE started IS NOT NULL ORDER BY id")]
        self.assertEqual(slots, list(range(6)))
        self.assertEqual(self.policy.mask(5), self.policy.masks[0])
        self.assertEqual(self.policy.threads(5), 8)

    def test_unmeasured_jobs_keep_to_the_slots(self):
        self.running("a", "b")
        self.assertEqual(self.admit(self.new("c")), (None, demand.OCCUPIED))

    def test_busy_jobs_fill_the_processor_budget(self):
        self.running("a", "b", uses=(12, 0))
        self.assertEqual(self.admit(self.new("c", LIGHT)), (None, demand.CPU_FULL))

    def test_load_from_other_programs_leaves_no_room_for_extra_jobs(self):
        self.running("a", "b", uses=LIGHT)
        extra = self.new("c", LIGHT)
        self.assertEqual(self.admit(extra, cpu=91), (None, demand.CPU_FULL))
        self.assertEqual(self.admit(extra, cpu=80)[0], 2)

    def test_extra_jobs_still_need_memory(self):
        self.running("a", "b", uses=LIGHT)
        self.free.return_value = 6500
        self.assertEqual(self.admit(self.new("c", LIGHT)), (None, queue.MEMORY_RESERVE))

    def test_disk_heavy_jobs_share_a_drive_only_within_its_budget(self):
        self.running("a", uses=HEAVY_DISK)
        self.assertEqual(self.admit(self.new("b", HEAVY_DISK)), (None, demand.DISK_FULL))
        self.assertEqual(self.admit(self.new("c", HEAVY_DISK, volume="D"))[0], 1)
        self.assertEqual(self.admit(self.new("d", LIGHT))[0], 2)

    def test_job_over_the_disk_budget_runs_when_its_drive_is_free(self):
        self.assertEqual(self.admit(self.new("a", (1, 5000)))[0], 0)

    def test_background_disk_use_never_delays_foreground_work(self):
        self.running("index", uses=HEAVY_DISK, priority=3)
        self.running("a", uses=HEAVY_DISK)
        self.assertEqual(queue.complete(self.db, 1, 0), None)
        self.assertEqual(self.admit(self.new("again", HEAVY_DISK, priority=3)),
                         (None, demand.DISK_FULL))

    def test_overtaken_job_eventually_gets_its_turn(self):
        first, _ = self.running("a", "b", uses=(6, 0))
        big = self.new("big", (7, 0), created=queue.NOW() - 5)
        self.assertEqual(self.admit(big), (None, demand.CPU_FULL))
        third, = self.running("c", uses=(1, 0))
        self.running("d", uses=(1, 0))
        self.assertEqual(self.admit(self.new("e", (0.1, 0))), (None, HELD))
        for ident in (first, third):
            queue.complete(self.db, ident, 0)
        self.assertEqual(self.admit(big)[0], 0)

    def test_new_command_starts_despite_a_stream_of_light_jobs(self):
        self.running(*"abcde", uses=LIGHT)
        self.admit(self.new("waiting", LIGHT))
        self.assertIsNotNone(self.admit(self.new("first run"))[0])

    def test_job_waiting_for_a_disk_only_holds_back_jobs_that_need_it(self):
        self.running("a", uses=HEAVY_DISK)
        blocked = self.new("b", HEAVY_DISK, created=queue.NOW() - 5, bypassed=2)
        self.assertEqual(self.admit(blocked), (None, demand.DISK_FULL))
        self.running("light", uses=LIGHT)
        self.running("elsewhere", uses=HEAVY_DISK, volume="D")
        self.assertEqual(self.row(blocked)["bypassed"], 2)
        self.assertEqual(self.admit(self.new("c", (1, 50))), (None, HELD))

    def test_job_waiting_for_the_gpu_does_not_hold_back_others(self):
        self.running("render", uses=LIGHT, gpu=True)
        self.running("a", uses=LIGHT)
        waiting = self.new("render2", gpu=True, created=queue.NOW() - 5, bypassed=5)
        self.assertEqual(self.admit(waiting), (None, "GPU job to finish"))
        self.running("b", "c", uses=LIGHT)

    def test_background_task_stops_waiting_for_a_drive_that_stays_busy(self):
        self.running("a", uses=HEAVY_DISK)
        task = self.new("index", HEAVY_DISK, priority=3)
        self.assertEqual(self.admit(task), (None, demand.DISK_FULL))
        self.db.execute("UPDATE tickets SET created=created-301 WHERE id=?", (task,))
        self.assertEqual(self.admit(task)[0], queue.BACKGROUND)

    def test_waiting_job_uses_a_measurement_made_while_it_waited(self):
        self.running("a", "b")
        waiting = self.new("c")
        self.assertEqual(self.admit(waiting), (None, demand.OCCUPIED))
        self.ran("c", *LIGHT)
        self.admit(waiting)
        self.assertEqual((self.row(waiting)["threads"], self.row(waiting)["disk"]), LIGHT)

    def test_running_job_counts_for_what_it_really_uses(self):
        ident, = self.running("a", uses=LIGHT)
        queue.report_usage(self.db, ident, 100, 9.0, 350.0, 50)
        now = queue.NOW()
        self.assertEqual(demand.current(self.row(ident), now), [1.5, 5])  # Still starting up.
        self.assertEqual(demand.current(self.row(ident), now + 30), [9, 350])

    def test_packing_off_changes_nothing(self):
        self.policy = replace(self.policy, packing="off")
        self.running("a", "b", uses=HEAVY_DISK)
        self.assertEqual(self.admit(self.new("c", LIGHT)), (None, demand.OCCUPIED))
        self.assertIsNone(self.row(3)["pack_at"])


class Shadow(PackingCase):
    def setUp(self):
        super().setUp()
        self.policy = replace(self.policy, packing="shadow")

    def test_shadow_records_the_time_packing_would_have_saved_without_acting(self):
        first, _ = self.running("a", "b", uses=LIGHT)
        waiting = self.new("c", LIGHT)
        self.assertEqual(self.admit(waiting), (None, demand.OCCUPIED))
        self.db.execute("UPDATE tickets SET pack_at=pack_at-60 WHERE id=?", (waiting,))
        self.admit(waiting)
        queue.complete(self.db, first, 0)
        self.assertEqual(self.admit(waiting)[0], 0)
        queue.complete(self.db, waiting, 0)
        saved = self.db.execute("SELECT pack_saved FROM history ORDER BY id DESC").fetchone()[0]
        self.assertAlmostEqual(saved, 60, delta=2)
        with redirect_stdout(io.StringIO()) as output:
            queue.status(self.db, self.policy)
        self.assertIn("1 waits could have been shorter, by about 1 min", output.getvalue())

    def test_shadow_does_not_promise_the_same_room_twice(self):
        self.policy = replace(self.policy, max_jobs=4)
        self.running("a", "b", uses=LIGHT)
        waiting = [self.new(key, LIGHT) for key in "cd"]
        for ident in waiting:
            self.admit(ident)
        self.assertEqual([self.row(i)["pack_at"] is not None for i in waiting], [True, False])

    def test_shadow_records_disk_conflicts_it_would_have_prevented(self):
        _, second = self.running("a", "b", uses=HEAVY_DISK)
        self.assertEqual(self.row(second)["pack_blocker"], demand.DISK_FULL)
        self.db.execute("UPDATE tickets SET pack_blocker=? WHERE id=1", (queue.MEMORY_RESERVE,))
        for ident in (1, second):
            queue.complete(self.db, ident, 0)
        with redirect_stdout(io.StringIO()) as output:
            queue.status(self.db, self.policy)
        self.assertIn("1 jobs would have waited for a disk", output.getvalue())


class Learning(PackingCase):
    def expected(self, key, command=None):
        return demand.expected(self.db, "build", command or "tool " + key, key)

    def test_own_runs_beat_similar_ones_and_few_similar_runs_are_ignored(self):
        self.ran("other", 6, 100, times=2)
        self.assertEqual(self.expected("mine", "tool other"), (None, None))
        self.ran("other", 6, 100)
        self.assertEqual(self.expected("mine", "tool other"), (6, 100))
        self.ran("mine", 2, 10)
        self.assertEqual(self.expected("mine", "tool other"), (2, 10))

    def test_runs_recorded_before_sampling_use_their_average(self):
        self.db.execute(
            """INSERT INTO history(kind,owner,wait,duration,rc,peak,cpu,reads,writes,ended)
               VALUES('index','x',0,10,0,1,30,150,50,0)""")
        self.assertEqual(demand.expected(self.db, "index", None, None), (None, None))
        for _ in range(2):
            self.db.execute("""INSERT INTO history(kind,owner,wait,duration,rc,peak,cpu,reads,
                writes,ended) VALUES('index','x',0,10,0,1,30,150,50,0)""")
        self.assertEqual(demand.expected(self.db, "index", None, None), (3, 20))

    def test_quick_failure_is_not_a_measurement(self):
        self.ran("mine", 0.1, 0)
        self.db.execute("UPDATE history SET rc=1,duration=2")
        self.assertEqual(self.expected("mine"), (None, None))
        self.db.execute("UPDATE history SET duration=60")
        self.assertEqual(self.expected("mine"), (0.1, 0))

    def test_one_burst_does_not_define_a_job(self):
        self.assertEqual(demand.sustained([1] * 9 + [16]), 1)
        self.assertEqual(demand.sustained([4]), 4)
        self.assertIsNone(demand.sustained([]))

    def test_meter_turns_counters_into_rates(self):
        published = []
        drive = iter([(0, 0), (900, 1000), (1000, 2000)])
        meter = demand.Meter(lambda *use: published.append(use), "C", lambda _: next(drive))
        meter(windows.Sample(10, 50, 1, 0))
        meter(windows.Sample(12, 60, 7, 40 * 2**20))
        self.assertEqual(published, [(50, None, None, 10), (60, 3, 20, 50)])

    def test_unreadable_drives_are_left_out(self):
        self.assertEqual(demand.volume_of(Path("c:/work")), "C")
        self.assertEqual(demand.volume_of(Path("//server/share/work")), "")
        self.assertIsNone(windows.drive_times(""))
        meter = demand.Meter(lambda *use: self.assertIsNone(use[3]), "", windows.drive_times)
        meter(windows.Sample(1, 1, 1, 1))

    def test_real_job_records_its_threads_and_disk_use(self):
        ident, = self.running("spin", volume=demand.volume_of(self.root))
        code = ("import sys, time; end = time.monotonic() + 4.8\n"
                "with open(sys.argv[1], 'wb') as f:\n"
                " while time.monotonic() < end: f.write(b'x' * (1 << 20)); f.seek(0)")
        with windows.confine() as job:
            job.on_sample = demand.Meter(
                runner.partial(queue.report_usage, self.db, ident),
                demand.volume_of(self.root), windows.drive_times)
            windows.execute(job, [sys.executable, "-c", code, str(self.root / "data")],
                            dict(os.environ), None, 30)
            queue.complete(self.db, ident, 0, windows.usage(job.handle))
        row = self.db.execute("SELECT * FROM history ORDER BY id DESC").fetchone()
        self.assertGreater(row["threads"], 0.3)
        self.assertLess(row["threads"], 1.5)
        self.assertGreater(row["disk"], 10)


class Settings(unittest.TestCase):
    def load(self, text):
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "config.toml").write_text("[limits]\n" + text, encoding="utf-8")
            return config.load(Path(root))[0]

    def test_packing_settings(self):
        self.assertEqual(self.load("").packing, "shadow")
        self.assertEqual(self.load('cpu = "pinned"').packing, "off")
        policy = self.load('packing = "on"\nmax_jobs = 4\ndisk_mib_s = 250')
        self.assertEqual((policy.packing, policy.max_jobs, policy.disk_mib_s), ("on", 4, 250))
        self.assertEqual(self.load("slots = 8").max_jobs, 8)
        for bad in ('packing = "yes"', 'packing = "on"\ncpu = "pinned"', "slots = 4\nmax_jobs = 3"):
            with self.subTest(bad), self.assertRaises(ValueError):
                self.load(bad)


if __name__ == "__main__":
    unittest.main()
