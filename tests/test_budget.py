"""Use private databases and synthetic load. No external services or real builds."""

import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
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

    def test_safe_join(self):
        a = self.new()
        runner.join_check(self.db, "same", a)
        b = self.new()
        joined, older = runner.join_check(self.db, "same", b)
        self.assertFalse(joined())
        self.assertEqual(len(older), 1)
        self.admit(a)
        self.db.execute("UPDATE checks SET passed=1 WHERE id=?", (a,))
        queue.complete(self.db, a, 0)
        self.assertTrue(joined())
        with patch.dict(os.environ, WORKBUDGET_CHECK_KEY="a" * 64):
            self.assertFalse(runner.join_key(["dotnet", "build"], 10))
            key = runner.join_key(["dotnet", "test", "A"], 10)
            self.assertTrue(key)
            self.assertNotEqual(key, runner.join_key(["dotnet", "test", "B"], 10))
            self.assertNotEqual(key, runner.join_key(["dotnet", "test", "A"], 11))

    def test_failed_check_cannot_be_shared(self):
        a = self.new()
        runner.join_check(self.db, "same", a)
        joined, _ = runner.join_check(self.db, "same", self.new())
        self.admit(a)
        queue.complete(self.db, a, 1)
        self.assertFalse(joined())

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
