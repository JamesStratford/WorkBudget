"""Use private databases and synthetic load. No external services or real builds."""

import os
import sqlite3
import sys
import tempfile
import unittest
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from workbudget import cli, config, queue, runner, windows, worker


class Budget(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.enterContext(closing(queue.connect(self.root)))
        self.free = self.enterContext(patch.object(queue, "available", return_value=16000))
        self.enterContext(patch.object(queue, "physical_mib", return_value=32768))
        self.policy = config.Policy([15, 240], 6144, ("blender", "index"))
        self.tasks = {
            name: config.Task([sys.executable], self.root, name, 768, "", 0, 0, [])
            for name in ("first", "second", "post")
        }
        self.tasks["post"] = config.Task(
            [sys.executable], self.root, "post", 768, "", 3600, 0, ["first", "second"]
        )

    def new(self, kind="tests", drive="", priority=2):
        return queue.ticket(self.db, kind, "test", priority, 1536, drive)

    def admit(self, i, cpu=0):
        return queue.admit(self.db, i, cpu, self.policy)

    def test_slots_and_resources(self):
        a, c, d = self.new("blender", "C", 3), self.new(priority=1), self.new("index", "CD", 3)
        self.assertEqual(self.admit(a)[1], "earlier eligible job")
        self.assertEqual(self.admit(c)[0], 0)
        self.assertEqual(self.admit(a, 95)[1], "CPU pressure")
        self.free.return_value = 8000
        self.assertEqual(self.admit(a)[1], "memory reserve")
        self.free.return_value = 16000
        self.assertEqual(self.admit(a)[0], queue.BACKGROUND)
        self.assertEqual(self.admit(d)[1], "background job to finish")
        builds = [self.new("build"), self.new("build")]
        self.assertEqual(self.admit(builds[0])[0], 1)
        self.assertEqual(self.admit(builds[1])[1], "all slots occupied")
        self.db.execute("DELETE FROM tickets WHERE id=?", (builds[1],))
        queue.complete(self.db, c, 7)
        bulk = self.new("bulk", "D")
        self.db.execute("UPDATE tickets SET drive='CD' WHERE id=?", (a,))
        self.assertEqual(self.admit(bulk)[1], "bulk disk I/O")
        self.db.execute("DELETE FROM tickets WHERE id IN (?,?)", (bulk, builds[0]))
        queue.complete(self.db, a, 0)
        self.assertEqual(self.admit(d)[0], queue.BACKGROUND)

    def test_exclusive_kind_does_not_block_unrelated_job(self):
        a, b, c = self.new("index"), self.new("index"), self.new()
        self.assertEqual(self.admit(a)[0], 0)
        self.assertEqual(self.admit(b)[1], "exclusive workload")
        self.assertEqual(self.admit(c)[0], 1)

    def test_priority_ages_and_reserve_relaxes_only_for_foreground(self):
        a = self.new()
        self.db.execute("UPDATE tickets SET created=created-240")
        self.new(priority=1)
        self.free.return_value = 4096
        self.assertEqual(self.admit(a)[1], "memory reserve")
        self.free.return_value = 5000
        self.assertEqual(self.admit(a)[0], 0)
        self.db.execute("DELETE FROM tickets")
        b = self.new(priority=3)
        self.db.execute("UPDATE tickets SET created=created-240")
        self.assertEqual(self.admit(b)[1], "memory reserve")

    def test_history_and_stale_pid(self):
        i = self.new()
        self.admit(i)
        queue.complete(self.db, i, 0, (3000, 1, 2, 3))
        self.new()
        self.assertEqual(self.db.execute("SELECT mb FROM tickets").fetchone()[0], 3000)
        self.db.execute("UPDATE tickets SET born=born-1")
        queue.reap(self.db)
        self.assertIsNone(self.db.execute("SELECT * FROM tickets").fetchone())

    def test_waiting_reservation_tracks_latest_peaks_and_requested_floor(self):
        leader = self.new()
        self.admit(leader)
        waiting = self.new()
        queue.complete(self.db, leader, 0, (7900, 0, 0, 0))
        self.free.return_value = 10144  # 4000 MiB beyond the reserve
        self.assertEqual(self.admit(waiting)[1], "memory reserve")
        self.assertEqual(self.db.execute("SELECT mb FROM tickets").fetchone()[0], 7900)
        # Five lower peaks should age out the spike, preserving the submitted estimate.
        for _ in range(5):
            self.db.execute("INSERT INTO history(kind,rc,peak,ended) VALUES('tests',0,32,?)",
                            (queue.NOW() + 1,))
        self.assertEqual(self.admit(waiting)[0], 0)
        self.assertEqual(self.db.execute("SELECT mb FROM tickets").fetchone()[0], 1536)

    def test_test_commands_share_exclusivity(self):
        policy = replace(self.policy, exclusive=("tests",))
        leader = self.new(runner.classify(["pytest"])[0])
        queue.admit(self.db, leader, 0, policy)
        for cmd in (
            ["python", "-m", "pytest"], ["python.exe", "-m", "unittest", "discover"],
            ["py", "-3.12", "-m", "pytest"], ["vstest.console"], ["vstest.console.exe"],
            ["dotnet", "test"],
        ):
            with self.subTest(cmd=cmd):
                kind, mb = runner.classify(cmd)
                ident = queue.ticket(self.db, kind, "test", 2, mb, "")
                _, reason = queue.admit(self.db, ident, 0, policy)
                queue.complete(self.db, ident, 1)
                self.assertEqual(reason, "exclusive workload")
        self.assertEqual(runner.classify(["python", "-c", "test"])[0], "build")

    def test_safe_join(self):
        a = self.new()
        queue.register_check(self.db, "same", a)
        b = self.new()
        queue.register_check(self.db, "same", b)
        self.assertEqual(self.admit(a), (0, ""))
        self.assertIsNone(self.admit(b)[0])
        queue.complete(self.db, a, 0)
        self.assertEqual(self.admit(b)[0], queue.SHARED)
        queue.complete(self.db, b, 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM history").fetchone()[0], 1)
        with patch.dict(os.environ, WORKBUDGET_CHECK_KEY="a" * 64):
            self.assertFalse(runner.join_key(["dotnet", "build"], 10))
            key = runner.join_key(["dotnet", "test", "A"], 10)
            self.assertTrue(key)
            self.assertNotEqual(key, runner.join_key(["dotnet", "test", "B"], 10))
            self.assertNotEqual(key, runner.join_key(["dotnet", "test", "A"], 11))

    def test_classification_respects_command_boundaries(self):
        for cmd in (
            ["python", "-X", "utf8", "-W", "error", "-m", "unittest"],
            ["py", "-3", "-W", "default", "-m", "pytest"],
            ["python", "--check-hash-based-pycs", "always", "-m", "pytest"],
            ["uv", "run", "pytest"], ["uv.exe", "run", "--python", "3.12", "python", "-m", "pytest"],
            ["cargo", "test"], ["npm.cmd", "run", "test"], ["go", "test", "./..."],
        ):
            with self.subTest(cmd=cmd):
                self.assertEqual(runner.classify(cmd)[0], "tests")
        for cmd in (
            ["git", "checkout", "test"], ["echo", "test"], ["dotnet", "build", "test"],
            ["python", "script.py", "-m", "pytest"], ["uv", "run", "echo", "test"],
            ["python", "-cpass", "-m", "pytest"], ["npm", "install", "test"],
        ):
            with self.subTest(cmd=cmd):
                self.assertEqual(runner.classify(cmd)[0], "build")

    def test_only_dotnet_executable_can_share_a_pass(self):
        with patch.dict(os.environ, WORKBUDGET_CHECK_KEY="b" * 64):
            self.assertTrue(runner.join_key(["DOTNET.EXE", "test"], 10))
            self.assertFalse(runner.join_key(["dotnet.cmd", "test"], 10))
            self.assertFalse(runner.join_key(["dotnet.other", "test"], 10))

    def test_unknown_peaks_do_not_displace_real_measurements(self):
        for peak in [3000, 0, 0, 0, 0, 0]:
            ident = self.new()
            self.assertEqual(self.admit(ident)[0], 0)
            queue.complete(self.db, ident, 0, (peak, 0, 0, 0))
        self.assertEqual(queue.peak_estimate(self.db, "tests"), 3000)

    def test_impossible_memory_uses_minimum_reserve_and_refreshed_peak(self):
        with patch.object(queue, "physical_mib", return_value=8192):
            ident = queue.ticket(self.db, "tests", "exact", 2, 5120, "")
            self.free.return_value = 8191
            self.assertEqual(self.admit(ident)[1], "memory reserve")
            self.free.return_value = 8192
            self.assertEqual(self.admit(ident)[0], 0)
            follower = self.new()
            queue.complete(self.db, ident, 0, (5121, 0, 0, 0))
            with self.assertRaisesRegex(queue.AdmissionError, "5121.*3072.*8192"):
                self.admit(follower)
            background = queue.ticket(self.db, "index", "background", 3, 2049, "")
            with self.assertRaisesRegex(queue.AdmissionError, "2049.*6144.*8192"):
                self.admit(background)

    def test_solo_drains_and_excludes_all_slots_until_release(self):
        self.policy = replace(self.policy, spare_mask=256)
        first = self.new()
        self.assertEqual(self.admit(first)[0], 0)
        solo = queue.ticket(self.db, "render", "large", 2, 999999, "", solo=True)
        with closing(queue.connect(self.root)) as other:
            small = queue.ticket(other, "build", "small", 2, 128, "")
            self.assertIn("solo", queue.admit(other, small, 0, self.policy)[1])
            self.assertIsNone(self.admit(solo)[0])
            queue.complete(self.db, first, 0)
            self.free.return_value = 1
            self.assertEqual(self.admit(solo, 95)[1], "CPU pressure")
            self.assertEqual(self.admit(solo)[0], 0)
            self.free.return_value = 32000
            self.policy = replace(self.policy, masks=[15])
            self.db.execute("UPDATE tickets SET started=started-40")
            self.assertIn("solo", queue.admit(other, small, 0, self.policy, quiet=True)[1])
            queue.complete(self.db, solo, 1)
            self.assertEqual(self.admit(small)[0], 0)

    def test_expired_solo_cannot_block_or_start(self):
        solo = queue.ticket(self.db, "tests", "solo", 2, 1, "", solo=True,
                            created=queue.NOW()-10, queue_timeout=10)
        self.assertEqual(self.admit(self.new())[0], 0)
        with self.assertRaises(queue.QueueTimeout):
            self.admit(solo)

    def test_old_launcher_must_finish_before_solo_can_start(self):
        old = self.new()
        self.db.execute("UPDATE tickets SET solo=NULL,created=created-1800")
        solo = queue.ticket(self.db, "render", "large", 1, 999999, "", solo=True)
        self.free.return_value = 1
        self.assertIn("older launcher", self.admit(solo)[1])
        self.db.execute("DELETE FROM tickets WHERE id=?", (old,))
        self.assertEqual(self.admit(solo)[0], 0)

    def test_admission_refresh_scales_with_waiters(self):
        # Count SQLite instructions instead of depending on host load or wall time.
        def cost(count):
            with queue.tx(self.db):
                self.db.execute("DELETE FROM tickets")
                for i in range(count):
                    ident = self.new(kind=f"job{i}")
            steps = []
            self.db.set_progress_handler(lambda: steps.append(1), 100)
            try:
                self.assertEqual(self.admit(ident)[1], "earlier eligible job")
            finally:
                self.db.set_progress_handler(None, 0)
            return len(steps)

        small = cost(100)
        self.assertLess(cost(400), 7 * small)

    def test_urgent_verification_can_overtake_blocked_match(self):
        blocked = queue.ticket(self.db, "tests", "large", 2, 20000, "")
        queue.register_check(self.db, "same", blocked)
        urgent = self.new(priority=1)
        queue.register_check(self.db, "same", urgent)
        self.assertEqual(self.admit(urgent), (0, ""))
        queue.complete(self.db, urgent, 0)
        self.assertEqual(self.admit(blocked)[0], queue.SHARED)

    def test_reverse_verification_registration_runs_only_once(self):
        a, b = self.new(), self.new()
        with closing(queue.connect(self.root)) as other:
            queue.register_check(other, "same", b)
            queue.register_check(self.db, "same", a)
            self.assertEqual(self.admit(a), (0, ""))
            self.assertIsNone(queue.admit(other, b, 0, self.policy)[0])
            queue.complete(self.db, a, 0)
            self.assertEqual(queue.admit(other, b, 0, self.policy)[0], queue.SHARED)

    def test_failed_check_cannot_be_shared(self):
        a = self.new()
        queue.register_check(self.db, "same", a)
        b = self.new()
        queue.register_check(self.db, "same", b)
        self.admit(a)
        self.assertIsNone(self.admit(b)[0])
        queue.complete(self.db, a, 1)
        self.assertEqual(self.admit(b), (0, ""))

    def test_late_verification_cannot_join_a_follower(self):
        leader = self.new()
        queue.register_check(self.db, "same", leader)
        self.admit(leader)
        follower = self.new()
        queue.register_check(self.db, "same", follower)
        queue.complete(self.db, leader, 0)
        self.assertEqual(self.admit(follower)[0], queue.SHARED)

        # The follower hasn't collected its result yet, but execution is over.
        late = self.new()
        queue.register_check(self.db, "same", late)
        queue.complete(self.db, follower, 0)
        self.assertEqual(self.admit(late), (0, ""))

    def test_check_registered_during_accounting_runs_independently(self):
        args = Namespace(
            owner="leader", command=["dotnet", "test"], timeout=10,
            blocking=False, kind=None, memory=32, drives="",
        )
        with closing(queue.connect(self.root)) as other, patch.dict(
            os.environ, WORKBUDGET_CHECK_KEY="b" * 64
        ):
            # Exercise top-level admission even when the suite itself runs in a slot.
            os.environ.pop("WORKBUDGET_ACTIVE", None)

            def delayed_usage(job):
                # The command returned before the next terminal registered.
                with queue.tx(other):
                    late = queue.ticket(other, "tests", "late", 2, 32, "")
                    queue.register_check(other, runner.join_key(args.command, args.timeout), late)
                return (0, 0, 0, 0)

            with patch.object(runner, "run", return_value=0), patch.object(
                runner, "usage", delayed_usage
            ), patch.object(queue, "busy", return_value=0):
                self.assertEqual(runner.foreground(self.db, self.policy, args), 0)
        ident = self.db.execute("SELECT id FROM tickets WHERE owner='late'").fetchone()[0]
        self.assertEqual(self.admit(ident), (0, ""))

    def test_status_allows_writes_during_output(self):
        self.new()
        with closing(queue.connect(self.root)) as writer:
            writer.execute("PRAGMA busy_timeout=0")

            def slow_output(*args, **kwargs):
                try:
                    worker.enqueue(writer, self.tasks, "first")
                except sqlite3.OperationalError as exc:
                    self.fail(f"status blocked enqueue during output: {exc}")

            with patch("builtins.print", slow_output):
                queue.status(self.db, self.policy)
            self.assertIsNotNone(next(worker.ready(self.db, self.tasks), None))

    def test_shared_slots_leave_room_for_the_desktop_and_limit_workers(self):
        with patch.object(config, "affinity", return_value=0xFFFF):
            policy, _ = config.load(self.root)
            self.assertEqual(policy.masks, [0x3FFF, 0x3FFF])
            self.assertEqual(policy.threads(0), 8)
            self.assertEqual(policy.mask(queue.BACKGROUND), 0xFFFF)
            (self.root / "config.toml").write_text('[limits]\ncpu="pinned"\nspare_threads=2\n')
            policy, _ = config.load(self.root)
            self.assertEqual(policy.masks + [policy.spare_mask], [0xF, 0xF0, 0x300])
            self.assertEqual(policy.threads(0), 4)
        self.assertEqual(windows.shared_pool(0b1, 2), 1)

    def test_sparse_affinity(self):
        self.assertEqual(windows.partitions(0b10101010, 2, 4), [10, 160])
        self.assertEqual(windows.partitions(4, 8, 4), [4])

    def test_spare_capacity_requires_sustained_headroom_and_small_foreground_job(self):
        policy = replace(self.policy, spare_mask=0x300)
        with patch.object(queue, "NOW", return_value=2000) as clock:
            a, b = self.new(), self.new()
            self.admit(a)
            self.admit(b)
            c = self.new()
            clock.return_value += 31
            self.assertIsNone(queue.admit(self.db, c, 20, self.policy, quiet=True)[0])
            self.assertIsNone(queue.admit(self.db, c, 20, policy)[0])
            self.assertIsNone(queue.admit(self.db, c, 65, policy, quiet=True)[0])
            self.free.return_value = 9000
            self.assertIsNone(queue.admit(self.db, c, 20, policy, quiet=True)[0])
            self.free.return_value = 16000
            large = queue.ticket(self.db, "build", "large", 1, 4096, "")
            self.assertIsNone(queue.admit(self.db, large, 20, policy, quiet=True)[0])
            self.assertEqual(queue.admit(self.db, c, 20, policy, quiet=True)[0], 2)
            self.assertEqual(policy.mask(2), 0x300)
            self.assertIsNone(queue.admit(self.db, self.new(), 10, policy, quiet=True)[0])

    def test_spare_capacity_never_bypasses_startup_or_exclusivity(self):
        policy = replace(self.policy, spare_mask=0x300, exclusive=("tests",))
        with patch.object(queue, "NOW", return_value=2000) as clock:
            a, b = self.new(), self.new("build")
            self.admit(a)
            self.admit(b)
            other = self.new("build")
            self.assertIsNone(queue.admit(self.db, other, 10, policy, quiet=True)[0])
            clock.return_value += 31
            self.assertIsNone(queue.admit(self.db, self.new(priority=1), 10, policy, quiet=True)[0])
            self.assertEqual(queue.admit(self.db, other, 10, policy, quiet=True)[0], 2)

    def test_burst_and_inflight_request(self):
        def submit(_):
            with closing(queue.connect(self.root)) as db:
                worker.enqueue(db, self.tasks, "first")

        with ThreadPoolExecutor(4) as pool:
            list(pool.map(submit, range(150)))
        row = next(worker.ready(self.db, self.tasks))
        self.assertEqual(row["seq"], 150)
        self.assertEqual(queue.stat(self.db, "merged"), 149)
        submit(0)
        worker.finish(self.db, self.tasks, row, 0)
        self.assertEqual(next(worker.ready(self.db, self.tasks))["seq"], 151)

    def test_live_task_keeps_its_slot_and_a_new_request_gets_one_more_pass(self):
        worker.enqueue(self.db, self.tasks, "first")
        with queue.tx(self.db):
            ident, row, _ = worker.claim(self.db, self.policy, self.tasks, 0)
        worker.enqueue(self.db, self.tasks, "first")
        with queue.tx(self.db):
            # A replacement dispatcher has a free slot, but the original task is alive.
            self.assertIsNone(worker.claim(self.db, self.policy, self.tasks, 0)[0])
        worker.finish(self.db, self.tasks, row, 0, ident=ident)
        with queue.tx(self.db):
            second, row, _ = worker.claim(self.db, self.policy, self.tasks, 0)
        self.assertEqual(row["seq"], 2)
        worker.finish(self.db, self.tasks, row, 0, ident=second)
        self.assertFalse(list(worker.ready(self.db, self.tasks)))
        self.assertEqual(self.db.execute("SELECT count(*) FROM history").fetchone()[0], 2)

    def test_order_retry_and_cooldown(self):
        for name in ("post", "first", "second"):
            worker.enqueue(self.db, self.tasks, name)
        first, second = list(worker.ready(self.db, self.tasks))
        worker.finish(self.db, self.tasks, first, 1)
        worker.finish(self.db, self.tasks, second, 0)
        self.assertFalse(list(worker.ready(self.db, self.tasks)))
        self.db.execute("UPDATE inbox SET due=0 WHERE name='first'")
        worker.finish(self.db, self.tasks, next(worker.ready(self.db, self.tasks)), 0)
        post = next(worker.ready(self.db, self.tasks))
        self.assertEqual(post["name"], "post")
        worker.finish(self.db, self.tasks, post, 0)
        worker.enqueue(self.db, self.tasks, "post")
        self.assertFalse(list(worker.ready(self.db, self.tasks)))

    def claim(self):
        with queue.tx(self.db):
            return worker.claim(self.db, self.policy, self.tasks, 0)

    def test_legacy_dependency_progress_survives_a_fresh_burst(self):
        # Older profiles have pending requests but no dependency records.
        self.db.executemany(
            "INSERT INTO inbox VALUES(?,?,?,?,0)",
            [("post", 2, 100, 100), ("first", 4, 101, 101)],
        )
        ident, first, _ = self.claim()
        self.assertEqual(first["name"], "first")
        worker.enqueue(self.db, self.tasks, "first")
        worker.finish(self.db, self.tasks, first, 0, ident=ident)
        self.assertEqual(self.claim()[1]["name"], "post")

    def test_recovery_uses_time_of_reaping_for_duration(self):
        worker.enqueue(self.db, self.tasks, "first")
        with patch.object(queue, "NOW", return_value=1000) as clock:
            self.claim()
            clock.return_value += 5
            self.db.execute("UPDATE tickets SET born=born-1")
            with queue.tx(self.db):
                queue.reap(self.db)
            clock.return_value += 86400
            self.claim()
        history = self.db.execute("SELECT duration,ended,rc,estimated FROM history").fetchone()
        self.assertEqual(tuple(history), (5, 1005, 1, 1))

    def test_upgrade_preserves_history_and_active_attempts(self):
        profile = self.root / "old"
        profile.mkdir()
        with closing(sqlite3.connect(profile / "queue.db")) as old:
            old.executescript("""
                CREATE TABLE tickets(id INTEGER PRIMARY KEY, pid INTEGER, born INTEGER,
                    kind TEXT, owner TEXT, priority INTEGER, mb INTEGER, drive TEXT,
                    created REAL, started REAL, slot INTEGER, requested INTEGER);
                INSERT INTO tickets VALUES(20,1,2,'first','first',3,128,'',10,20,0,128);
                CREATE TABLE attempts(id INTEGER PRIMARY KEY, owner TEXT UNIQUE,
                    seq INTEGER, kind TEXT, created REAL, started REAL);
                INSERT INTO attempts VALUES(20,'first',2,'first',10,20);
                CREATE TABLE history(id INTEGER PRIMARY KEY, kind TEXT, owner TEXT,
                    wait REAL, duration REAL, rc INTEGER, peak INTEGER, cpu REAL,
                    reads INTEGER, writes INTEGER, ended REAL);
                INSERT INTO history VALUES(1,'tests','old',2,3,0,10,1,0,0,5);
            """)
        with closing(queue.connect(profile)) as db:
            active = db.execute("SELECT slot,solo,queue_timeout FROM tickets").fetchone()
            self.assertEqual(tuple(active), (0, None, None))
            previous = db.execute("SELECT duration,estimated FROM history").fetchone()
            self.assertEqual(tuple(previous), (3, 0))
            attempt = db.execute("SELECT seq,detected FROM attempts").fetchone()
            self.assertEqual(tuple(attempt), (2, None))

    def test_dispatcher_interrupt_records_130_once(self):
        worker.enqueue(self.db, self.tasks, "first")
        with patch.object(queue, "busy", return_value=0), patch.object(
            worker, "run_launcher", side_effect=KeyboardInterrupt
        ), self.assertRaises(KeyboardInterrupt):
            worker.serve(self.db, self.policy, self.tasks)
        self.claim()
        self.assertEqual([r[0] for r in self.db.execute("SELECT rc FROM history")], [130])
        self.assertEqual(self.db.execute("SELECT failures FROM inbox").fetchone()[0], 1)

    def test_unacknowledged_zero_exit_never_releases_dependents(self):
        for name in ("first", "post"):
            worker.enqueue(self.db, self.tasks, name)
        with patch.object(worker, "run_launcher", return_value=0), patch.object(
            queue, "busy", side_effect=[0, KeyboardInterrupt]
        ), self.assertRaises(KeyboardInterrupt):
            worker.serve(self.db, self.policy, self.tasks)
        self.assertFalse(list(worker.ready(self.db, self.tasks)))
        self.assertEqual(queue.stat(self.db, "done:first"), 0)
        self.assertEqual(dict(self.db.execute("SELECT name,failures FROM inbox")),
                         {"first": 1, "post": 0})
        self.assertEqual([tuple(r) for r in self.db.execute("SELECT rc,estimated FROM history")],
                         [(1, 1)])

    def locked_completion(self, ident, rc=0):
        # A writer grabs SQLite after launch and keeps it through all accounting retries.
        self.db.execute("PRAGMA busy_timeout=5")
        queue.put(self.db, "worker", os.getpid())
        policy = replace(self.policy, masks=[windows.affinity()])
        with closing(queue.connect(self.root)) as writer:
            def run(*args, **kwargs):
                writer.execute("BEGIN IMMEDIATE")
                return rc

            with patch.object(runner, "run", run), patch.object(
                runner, "usage", return_value=(3200, 1.25, 12, 4)
            ):
                return runner.named(self.db, policy, "first", self.tasks, ident, 1)

    def test_busy_dispatcher_recovers_actual_result_and_end_time(self):
        worker.enqueue(self.db, self.tasks, "first")

        def launch(*args, **kwargs):
            ident = self.db.execute("SELECT id FROM attempts").fetchone()[0]
            value = self.locked_completion(ident)
            self.before_reconcile = worker.time.time()
            return value

        with patch.object(worker, "run_launcher", launch), patch.object(
            queue, "busy", side_effect=[0, KeyboardInterrupt]
        ), self.assertRaises(KeyboardInterrupt):
            worker.serve(self.db, self.policy, self.tasks)
        result = self.db.execute("SELECT * FROM history").fetchone()
        self.assertEqual(tuple(result[k] for k in ("rc", "peak", "cpu", "reads", "writes")),
                         (0, 3200, 1.25, 12, 4))
        self.assertLess(result["ended"], self.before_reconcile - 0.1)
        self.assertEqual(queue.stat(self.db, "done:first"), result["ended"])
        self.assertFalse(self.db.execute("SELECT 1 FROM inbox").fetchone())

    def test_busy_completion_survives_reaping_restart_and_transaction_rollback(self):
        worker.enqueue(self.db, self.tasks, "first")
        ident, _, _ = self.claim()
        worker.enqueue(self.db, self.tasks, "first")
        worker.enqueue(self.db, self.tasks, "post")
        self.assertEqual(self.locked_completion(ident), 0)
        self.db.execute("UPDATE tickets SET born=born-1")
        with queue.tx(self.db):
            queue.reap(self.db)
        with self.assertRaises(RuntimeError), queue.tx(self.db):
            worker.recover(self.db)
            raise RuntimeError("rollback")
        with closing(queue.connect(self.root)) as replacement, queue.tx(replacement):
            worker.recover(replacement)
            worker.recover(replacement)
        result = self.db.execute("SELECT rc,peak,estimated FROM history").fetchall()
        self.assertEqual([tuple(r) for r in result], [(0, 3200, 0)])
        self.assertEqual([(r["name"], r["seq"]) for r in worker.ready(self.db, self.tasks)],
                         [("first", 2)])

    def test_busy_failure_preserves_exit_and_backs_off_once(self):
        worker.enqueue(self.db, self.tasks, "first")
        ident, _, _ = self.claim()
        self.assertEqual(self.locked_completion(ident, 27), 27)
        self.db.execute("UPDATE tickets SET born=born-1")
        self.assertIsNone(self.claim()[0])
        self.assertIsNone(self.claim()[0])
        self.assertEqual(self.db.execute("SELECT failures FROM inbox").fetchone()[0], 1)
        self.assertEqual(tuple(self.db.execute("SELECT rc,peak FROM history").fetchone()),
                         (27, 3200))

    def test_invalid_or_stale_result_cannot_release_dependents(self):
        for name in ("first", "post"):
            worker.enqueue(self.db, self.tasks, name)
        for contents in (b"\xff", b"[", b'[1, 0, 1, [0, [1,2,3,4], 123, 0]]'):
            with self.subTest(data=contents):
                self.db.execute("UPDATE inbox SET due=0")
                ident, _, _ = self.claim()
                self.db.execute("UPDATE tickets SET born=born-1")
                path = self.root / f".workbudget-{ident}.json"
                path.write_bytes(contents)
                self.assertIsNone(self.claim()[0])
                self.assertFalse(path.exists())
                self.assertFalse(list(worker.ready(self.db, self.tasks)))
        self.assertEqual([r[0] for r in self.db.execute("SELECT rc FROM history")], [1, 1, 1])

    def test_redirector_exit_does_not_release_live_task(self):
        worker.enqueue(self.db, self.tasks, "first")

        def redirector(*args, **kwargs):
            # Stand in for the still-live interpreter with another live process.
            pid = os.getppid()
            self.db.execute("UPDATE tickets SET pid=?,born=?", (pid, windows.birth(pid)))
            return 0

        with patch.object(worker, "run_launcher", redirector), patch.object(
            queue, "busy", side_effect=[0, KeyboardInterrupt]
        ), self.assertRaises(KeyboardInterrupt):
            worker.serve(self.db, self.policy, self.tasks)
        self.assertIsNone(self.claim()[0])
        self.assertTrue(self.db.execute("SELECT 1 FROM tickets").fetchone())
        self.assertFalse(self.db.execute("SELECT 1 FROM history").fetchone())
        self.assertEqual(self.db.execute("SELECT failures FROM inbox").fetchone()[0], 0)

    def test_forget_commits_success_recovered_for_removed_task(self):
        worker.enqueue(self.db, self.tasks, "first")
        ident, _, _ = self.claim()
        self.assertEqual(self.locked_completion(ident), 0)
        self.db.execute("UPDATE tickets SET born=born-1")
        queue.put(self.db, "worker", 0)
        with patch.dict(os.environ, WORKBUDGET_HOME=str(self.root)), patch.object(
            sys, "argv", ["workbudget", "forget", "first"]
        ):
            os.environ.pop("WORKBUDGET_ACTIVE", None)
            self.assertEqual(cli.main(), 0)
        self.assertFalse(self.db.execute("SELECT 1 FROM inbox").fetchone())
        self.assertEqual(tuple(self.db.execute("SELECT rc,peak FROM history").fetchone()), (0, 3200))
        self.assertFalse(list(self.root.glob(".workbudget-*")))

    def test_stale_verification_does_not_hold_followers(self):
        a, b = self.new(), self.new()
        queue.register_check(self.db, "same", a)
        queue.register_check(self.db, "same", b)
        self.admit(a)
        self.assertIsNone(self.admit(b)[0])
        self.db.execute("UPDATE tickets SET born=born-1 WHERE id=?", (a,))
        self.assertEqual(self.admit(b), (0, ""))

    def test_repeated_downstream_request_waits_for_latest_prerequisite(self):
        with patch.object(worker.time, "time", return_value=10000) as clock:
            for name in ("first", "post"):
                worker.enqueue(self.db, self.tasks, name)
            ident, first, _ = self.claim()
            clock.return_value += 1
            for name in ("first", "post"):
                worker.enqueue(self.db, self.tasks, name)
            clock.return_value += 1
            worker.finish(self.db, self.tasks, first, 0, ident=ident)
            ident, row, _ = self.claim()
            self.assertEqual((row["name"], row["seq"]), ("first", 2))
            # A later burst alone must not keep postponing the requested post.
            worker.enqueue(self.db, self.tasks, "first")
            clock.return_value += 1
            worker.finish(self.db, self.tasks, row, 0, ident=ident)
            _, post, _ = self.claim()
            self.assertEqual((post["name"], post["seq"]), ("post", 2))

    def test_reaped_failed_task_still_backs_off_once(self):
        worker.enqueue(self.db, self.tasks, "first")
        with closing(queue.connect(self.root)) as other:
            def crash(*args, **kwargs):
                # Simulate a dead launcher that another terminal reaps before wait returns.
                with queue.tx(other):
                    other.execute("UPDATE tickets SET born=born-1")
                    queue.reap(other)
                return 17

            with patch.object(worker, "run_launcher", crash), patch.object(
                queue, "busy", side_effect=[0, KeyboardInterrupt]
            ), self.assertRaises(KeyboardInterrupt):
                worker.serve(self.db, self.policy, self.tasks)
        self.assertFalse(list(worker.ready(self.db, self.tasks)))
        row = self.db.execute("SELECT failures,due FROM inbox").fetchone()
        self.assertEqual(row["failures"], 1)
        self.assertGreater(row["due"], worker.time.time() + 25)
        self.assertEqual([r[0] for r in self.db.execute("SELECT rc FROM history")], [17])

    def test_dispatcher_recovery_accounts_for_an_abandoned_attempt_once(self):
        worker.enqueue(self.db, self.tasks, "first")
        ident, row, _ = self.claim()
        self.db.execute("UPDATE tickets SET born=born-1")
        self.assertIsNone(self.claim()[0])
        self.assertIsNone(self.claim()[0])
        # A late acknowledgement must not apply a second retry or clear the request.
        worker.finish(self.db, self.tasks, row, 0, ident=ident)
        self.assertEqual(self.db.execute("SELECT failures FROM inbox").fetchone()[0], 1)
        self.assertEqual([r[0] for r in self.db.execute("SELECT rc FROM history")], [1])

    def test_failed_launch_and_dispatcher_acknowledge_once(self):
        worker.enqueue(self.db, self.tasks, "first")
        ident, row, _ = self.claim()
        worker.finish(self.db, self.tasks, row, 17, ident=ident)
        worker.finish(self.db, self.tasks, row, 17, ident=ident)
        self.assertEqual(self.db.execute("SELECT failures FROM inbox").fetchone()[0], 1)
        self.assertEqual([r[0] for r in self.db.execute("SELECT rc FROM history")], [17])

    def test_blocked_task_keeps_priority_when_another_runs(self):
        self.tasks["first"] = replace(self.tasks["first"], drives="D")
        with patch.object(queue, "NOW", return_value=1000) as clock:
            occupied = self.new(drive="D")
            self.admit(occupied)
            worker.enqueue(self.db, self.tasks, "first")
            self.assertEqual(self.claim()[2], "bulk disk I/O")
            # One priority boost ties fresh foreground work. The older job should win.
            clock.return_value += 130
            worker.enqueue(self.db, self.tasks, "second")
            ident, row, _ = self.claim()
            self.assertEqual(row["name"], "second")
            worker.finish(self.db, self.tasks, row, 0, ident=ident)
            queue.complete(self.db, occupied, 0)
            self.new()
            ident, first, why = self.claim()
            self.assertIsNotNone(ident, why)
            self.assertEqual(first["name"], "first")

    def test_missing_profile_environment_is_actionable(self):
        with patch.dict(os.environ):
            os.environ.pop("WORKBUDGET_HOME", None)
            os.environ.pop("LOCALAPPDATA", None)
            with self.assertRaisesRegex(ValueError, "WORKBUDGET_HOME"):
                config.home()

    def test_task_rejects_unlaunchable_windows_strings(self):
        for arg, cwd in (("x\\u0000y", "C:/"), ("x", "C:/x\\u0000y"), ("x" * 32767, "C:/")):
            with self.subTest(length=len(arg), cwd=cwd), self.assertRaises(ValueError):
                (self.root / "config.toml").write_text(
                    f"""[tasks.demo]\ncommand=['C:/example.exe',"{arg}"]\ncwd="{cwd}" """,
                    encoding="utf8",
                )
                config.load(self.root)

    def test_untrusted_or_invalid_config(self):
        with self.assertRaises(ValueError):
            worker.enqueue(self.db, self.tasks, "unknown")
        for invalid in (
            "[limits]\nslots=0",
            "[limits]\nthreads=true",
            "[limits]\nslot=1",
            "[tasks.demo]\ncommand=['relative.exe']\ncwd='C:/'",
            "[tasks.demo]\ncommand=['C:/example.exe']\ncwd='C:/'\nafter=['demo']",
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                (self.root / "config.toml").write_text(invalid, encoding="utf8")
                config.load(self.root)
