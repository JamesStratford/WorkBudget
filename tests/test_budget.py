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

from workbudget import config, queue, runner, windows, worker


class Budget(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.enterContext(closing(queue.connect(self.root)))
        self.free = self.enterContext(patch.object(queue, "available", return_value=16000))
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
        self.assertEqual(self.admit(a)[0], 1)
        self.assertEqual(self.admit(d)[1], "all slots occupied")
        queue.complete(self.db, c, 7)
        self.assertEqual(self.admit(d)[1], "bulk disk I/O")
        queue.complete(self.db, a, 0)
        self.assertEqual(self.admit(d)[0], 0)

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

    def test_sparse_affinity(self):
        self.assertEqual(windows.partitions(0b10101010, 2, 4), [10, 160])
        self.assertEqual(windows.partitions(4, 8, 4), [4])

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
                CREATE TABLE attempts(id INTEGER PRIMARY KEY, owner TEXT UNIQUE,
                    seq INTEGER, kind TEXT, created REAL, started REAL);
                INSERT INTO attempts VALUES(20,'first',2,'first',10,20);
                CREATE TABLE history(id INTEGER PRIMARY KEY, kind TEXT, owner TEXT,
                    wait REAL, duration REAL, rc INTEGER, peak INTEGER, cpu REAL,
                    reads INTEGER, writes INTEGER, ended REAL);
                INSERT INTO history VALUES(1,'tests','old',2,3,0,10,1,0,0,5);
            """)
        with closing(queue.connect(profile)) as db:
            previous = db.execute("SELECT duration,estimated FROM history").fetchone()
            self.assertEqual(tuple(previous), (3, 0))
            attempt = db.execute("SELECT seq,detected FROM attempts").fetchone()
            self.assertEqual(tuple(attempt), (2, None))

    def test_dispatcher_interrupt_records_130_once(self):
        worker.enqueue(self.db, self.tasks, "first")
        with patch.object(queue, "busy", return_value=0), patch.object(
            worker.sp, "call", side_effect=KeyboardInterrupt
        ), self.assertRaises(KeyboardInterrupt):
            worker.serve(self.db, self.policy, self.tasks)
        self.claim()
        self.assertEqual([r[0] for r in self.db.execute("SELECT rc FROM history")], [130])
        self.assertEqual(self.db.execute("SELECT failures FROM inbox").fetchone()[0], 1)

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

            with patch.object(worker.sp, "call", crash), patch.object(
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
