"""Memory learning, fair turns and the advice given to a caller whose job cannot start."""

import io
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from argparse import Namespace
from contextlib import closing, redirect_stderr
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from workbudget import advice, commands, config, queue, runner, windows


class QueueCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.enterContext(closing(queue.connect(self.root)))
        self.free = self.enterContext(patch.object(queue, "available", return_value=16000))
        self.enterContext(patch.object(advice, "available", side_effect=lambda: self.free()))
        self.enterContext(patch.object(queue, "physical_mib", return_value=32768))
        self.policy = config.Policy([15, 240], 6144, ("blender",))

    def new(self, owner="job", mb=1000, key="", **options):
        return queue.ticket(self.db, "build", owner, 2, mb, "", command=f"tool {key}",
                            command_key=key or owner, **options)

    def admit(self, ident, cpu=0):
        return queue.admit(self.db, ident, cpu, self.policy)

    def start(self, ident, used=None, age=0):
        self.db.execute(
            """UPDATE tickets SET started=?,used=?,
               slot=(SELECT count(*) FROM tickets WHERE started IS NOT NULL) WHERE id=?""",
            (queue.NOW() - age, used, ident),
        )

    def ran(self, key, resident=0, duration=60, rc=0):
        self.db.execute(
            """INSERT INTO history(kind,owner,wait,duration,rc,peak,cpu,reads,writes,ended,
               command,command_key,resident) VALUES('build','x',0,?,?,99999,0,0,0,?,?,?,?)""",
            (duration, rc, queue.NOW(), f"tool {key}", key, resident),
        )

    def reserved(self, ident):
        return self.db.execute("SELECT mb FROM tickets WHERE id=?", (ident,)).fetchone()[0]


class Memory(QueueCase):
    def test_one_large_build_does_not_inflate_another_command(self):
        self.ran("huge", 12000)
        self.free.return_value = 8000
        small = self.new(key="small")
        self.assertEqual(self.admit(small)[0], 0)
        self.assertEqual(self.reserved(small), 1000)

    def test_measurement_replaces_guesses_but_not_an_explicit_claim(self):
        self.ran("suite", 400, rc=1)
        guessed = self.new(key="suite", mb=7000)
        claimed = self.new(key="suite", mb=900, claimed=True)
        self.assertEqual((self.reserved(guessed), self.reserved(claimed)), (400, 900))
        self.admit(guessed)
        self.assertEqual(self.reserved(claimed), 900)

    def test_one_runaway_measurement_cannot_lock_a_command_out(self):
        self.ran("suite", 40000)
        guessed = self.new(key="suite")
        self.assertEqual(self.admit(guessed)[1], queue.MEMORY_RESERVE)  # Deferred, not rejected.
        self.assertIn("--memory", " ".join(
            advice.Situation(self.db, guessed, self.policy).options(queue.MEMORY_RESERVE, 0)))
        self.assertEqual(self.admit(self.new(key="suite", claimed=True))[0], 0)

    def test_waiting_job_uses_a_measurement_made_while_it_waited(self):
        ident = self.new(key="suite")
        self.ran("suite", 5000)
        self.free.return_value = 7000
        self.assertEqual(self.admit(ident)[1], queue.MEMORY_RESERVE)
        self.assertEqual(self.reserved(ident), 5000)

    def test_unused_reservation_is_held_until_the_job_ends(self):
        first, second = self.new("first", 8000), self.new("second", 5000)
        self.start(first, used=1000, age=600)
        self.free.return_value = 6144 + 5000 + 6999
        self.assertEqual(self.admit(second)[1], queue.MEMORY_RESERVE)
        self.db.execute("UPDATE tickets SET used=1001 WHERE id=?", (first,))
        self.assertEqual(self.admit(second)[0], 1)

    def test_similar_commands_use_their_typical_peak(self):
        for peak in (900, 1000, 12000):
            self.ran("same", peak)
        self.assertEqual(queue.similar_memory(self.db, "tool same"), 1000)

    def test_physical_memory_is_sampled_while_running(self):
        samples = []
        code = "import time; data = b'x' * (150 << 20); time.sleep(2.6)"
        with windows.confine() as job:
            job.on_sample = samples.append
            command = [sys.executable, "-c", code]
            self.assertEqual(windows.execute(job, command, dict(os.environ), None, 30), 0)
        self.assertGreater(max(s.resident for s in samples), 150)
        self.assertLess(max(s.resident for s in samples), 400)

    def test_usage_report_never_waits_for_a_locked_database(self):
        ident = self.new()
        with closing(queue.connect(self.root)) as other, queue.tx(other):
            began = time.monotonic()
            queue.report_usage(self.db, ident, 5)
            self.assertLess(time.monotonic() - began, 1)
        self.db.execute("PRAGMA query_only=1")
        queue.report_usage(self.db, ident, 9999)  # Any database error must spare the job.
        self.db.execute("PRAGMA query_only=0")
        queue.report_usage(self.db, ident, 700)
        queue.report_usage(self.db, ident, 300)
        row = self.db.execute("SELECT used,resident FROM tickets").fetchone()
        self.assertEqual(tuple(row), (300, 700))


class FairTurns(QueueCase):
    def overtake(self, count):
        """Let small jobs pass a large one while another job runs."""
        running, large = self.new("running", 4000), self.new("large", 9000)
        self.start(running, used=4000)
        self.free.return_value = 12000
        for i in range(count):
            small = self.new(f"small{i}")
            self.assertEqual(self.admit(large)[1], queue.MEMORY_RESERVE)
            self.assertEqual(self.admit(small)[0], 1)
            queue.complete(self.db, small, 0)
        return running, large

    def test_large_job_is_not_passed_more_than_twice(self):
        running, large = self.overtake(2)
        small = self.new("late")
        self.assertIn("larger job", self.admit(small)[1])
        queue.complete(self.db, running, 0)
        self.free.return_value = 16000
        self.assertEqual(self.admit(large)[0], 0)

    def test_room_is_not_held_for_a_job_that_cannot_fit(self):
        _, large = self.overtake(2)
        self.db.execute("UPDATE tickets SET requested=20000,mb=20000 WHERE id=?", (large,))
        self.assertEqual(self.admit(self.new("late"))[0], 1)

    def test_background_task_of_an_older_dispatcher_occupies_its_slot(self):
        old = queue.ticket(self.db, "index", "old", 3, 100, "")
        self.db.execute("UPDATE tickets SET started=?,slot=0 WHERE id=?", (queue.NOW(), old))
        self.assertEqual(self.admit(self.new("first"))[0], 1)
        self.assertEqual(self.admit(self.new("second"))[1], "all slots occupied")

    def test_kept_place_preserves_the_oldest_claim_and_its_bypasses(self):
        now = queue.NOW()
        queue.keep_place(self.db, "k", "agent", now - 1000, 600, 2)
        queue.keep_place(self.db, "k", "agent", now - 5, 600)
        self.assertEqual(queue.resume_place(self.db, "k", "agent"), (now - 1000, 2))

    def test_gpu_jobs_take_turns_without_blocking_others(self):
        first, second = self.new("first", gpu=True), self.new("second", gpu=True)
        self.assertEqual(self.admit(first)[0], 0)
        self.assertEqual(self.admit(second)[1], "GPU job to finish")
        self.assertEqual(self.admit(self.new("cpu"))[0], 1)

    def test_gpu_detection(self):
        self.assertTrue(runner.uses_gpu(["UnrealEditor-Cmd.exe", "Game.uproject"]))
        self.assertFalse(runner.uses_gpu(["UnrealEditor-Cmd.exe", "Game.uproject", "-NullRHI"]))
        self.assertFalse(runner.uses_gpu(["dotnet", "test"]))


class Forecast(QueueCase):
    def situation(self, ident):
        return advice.Situation(self.db, ident, self.policy)

    def test_start_is_when_enough_jobs_finish(self):
        self.ran("short", duration=100)
        self.ran("long", duration=500)
        for key in ("short", "long"):
            self.start(self.new(key, key=key), used=1000, age=40)
        waiting = self.new("next")
        self.assertAlmostEqual(self.situation(waiting).start, 60, delta=2)
        self.free.return_value = 7000  # Only half the reserve is needed once both have finished.
        self.db.execute("UPDATE tickets SET mb=5500 WHERE id=?", (waiting,))
        self.assertAlmostEqual(self.situation(waiting).start, 460, delta=2)

    def test_unknown_and_impossible_starts_are_distinct(self):
        for owner in ("a", "b"):
            self.start(self.new(owner), used=1000)
        waiting = self.new("next")
        self.assertIsNone(self.situation(waiting).start)
        self.db.execute("DELETE FROM tickets WHERE started IS NOT NULL")
        self.free.return_value = 2000
        self.assertEqual(self.situation(waiting).start, advice.NEVER)

    def test_patience_ends_early_only_for_a_long_forecast(self):
        self.ran("long", duration=500)
        for owner in ("a", "b"):
            self.start(self.new(owner, key="long"), used=1000)
        patience = advice.Patience(self.db, self.new("next"), self.policy, 120)
        patience("all slots occupied", 1)  # Still settling.
        with self.assertRaises(queue.Deferred):
            patience("all slots occupied", 3)
        self.db.execute("UPDATE tickets SET started=started-450 WHERE started IS NOT NULL")
        patience("all slots occupied", 3)
        with self.assertRaises(queue.Deferred):
            patience("all slots occupied", 120)
        patience(queue.JOINING, 500)

    def test_deferral_keeps_place_and_a_full_deadline(self):
        args = Namespace(owner="agent", command=["dotnet", "build"], blocking=False, kind=None,
                         memory=None, drives="", queue_timeout=None)
        key = commands.fingerprint(args.command, Path.cwd())
        queue.keep_place(self.db, key, "agent", queue.NOW() - 800, 600)
        with queue.tx(self.db):
            ident = runner.queue_job(self.db, self.policy, args)
        row = self.db.execute("SELECT * FROM tickets").fetchone()
        self.assertAlmostEqual(queue.NOW() - row["created"], 800, delta=2)
        self.assertEqual(self.admit(ident)[0], 0)  # Past the plain 900 s limit it could expire.
        self.assertAlmostEqual(row["queue_timeout"], 1700, delta=2)
        queue.keep_place(self.db, key, "agent", queue.NOW() - 800, -1)
        created, bypassed = queue.resume_place(self.db, key, "agent")
        self.assertAlmostEqual(created, queue.NOW(), delta=2)
        self.assertEqual(bypassed, 0)

    def test_blocker_that_cannot_be_timed_never_suggests_an_instant_retry(self):
        waiting = self.new("next")
        situation = self.situation(waiting)
        self.assertIs(situation.start, advice.UNKNOWN)
        self.assertIn("in a few minutes", situation.options("CPU pressure", 600)[0])


class Reporting(QueueCase):
    def run_job(self, **changes):
        options = dict(owner="agent", command=[sys.executable, "-c", "print(1)"], timeout=30,
                       blocking=False, kind=None, memory=None, drives="")
        output = io.StringIO()
        # The suite itself may run inside a WorkBudget slot.
        with patch.dict(os.environ), redirect_stderr(output):
            os.environ.pop("WORKBUDGET_ACTIVE", None)
            action = changes.pop("action", runner.foreground)
            rc = action(self.db, self.policy, Namespace(**{**options, **changes}))
        return rc, output.getvalue()

    def block(self):
        self.ran("long", duration=500)
        for owner in ("alpha", "beta"):
            self.start(self.new(owner, key="long"), used=1000, age=20)

    def test_long_wait_returns_quickly_with_reason_time_and_options(self):
        self.block()
        began = time.monotonic()
        rc, text = self.run_job()
        self.assertEqual(rc, runner.DEFERRED_EXIT)
        self.assertLess(time.monotonic() - began, 10)
        for expected in ("NOT STARTED", "all slots occupied", "alpha", "8 min", "--wait",
                         "place is kept", "smaller"):
            self.assertIn(expected, text)
        self.assertNotIn("--override", text)
        row = self.db.execute("SELECT * FROM history ORDER BY id DESC").fetchone()
        self.assertEqual((row["rc"], row["mode"], row["blocker"]),
                         (75, "deferred", "all slots occupied"))
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM tickets WHERE started IS NULL").fetchone()[0], 0)

    def test_short_wait_still_starts_without_a_retry(self):
        self.policy = replace(self.policy, masks=[windows.affinity()])
        self.ran("short", duration=5)
        blocker = self.new("alpha", key="short")
        self.start(blocker, used=10)
        with closing(queue.connect(self.root)) as other:
            finish = patch.object(advice.Patience, "__call__",
                                  lambda *_: queue.complete(other, blocker, 0))
            with finish:
                self.assertEqual(self.run_job()[0], 0)

    def test_memory_held_by_other_programs_is_reported_at_once(self):
        self.free.return_value = 2000
        rc, text = self.run_job()
        self.assertEqual(rc, runner.DEFERRED_EXIT)
        self.assertIn("not by waiting", text)
        self.assertIn("--solo", text)
        self.assertNotIn("--wait", text)

    def test_deadline_gives_the_same_advice(self):
        self.block()
        began = time.monotonic()
        with self.assertRaises(queue.QueueTimeout):
            self.run_job(queue_timeout=1)
        self.assertLess(time.monotonic() - began, 10)
        self.assertEqual(self.db.execute(
            "SELECT mode FROM history ORDER BY id DESC").fetchone()[0], "timeout")

    def test_check_changes_nothing(self):
        rc, text = self.run_job(action=runner.check)
        self.assertEqual(rc, 0, text)
        self.assertIn("CAN START NOW", text)
        self.block()
        before = list(self.db.iterdump())
        rc, text = self.run_job(action=runner.check)
        self.assertEqual(rc, runner.DEFERRED_EXIT)
        self.assertIn("all slots occupied", text)
        self.assertNotIn("place is kept", text)
        self.assertEqual(before, list(self.db.iterdump()))

    def test_check_releases_the_database_before_printing(self):
        self.block()

        def slow_terminal(lines):
            with closing(queue.connect(self.root)) as other:
                other.execute("PRAGMA busy_timeout=0")
                queue.put(other, "written", 1)

        with patch.object(runner, "report", slow_terminal):
            self.assertEqual(self.run_job(action=runner.check)[0], runner.DEFERRED_EXIT)

    def test_bookkeeping_failure_keeps_the_deferral_answer(self):
        self.block()
        locked = patch.object(runner, "keep_place", side_effect=sqlite3.OperationalError("locked"))
        with locked:
            rc, text = self.run_job()
        self.assertEqual(rc, runner.DEFERRED_EXIT)
        self.assertIn("place may be lost", text)
        self.assertEqual(self.db.execute(
            "SELECT count(*) FROM tickets WHERE started IS NULL").fetchone()[0], 0)

    def test_completed_job_records_command_and_memory(self):
        self.policy = replace(self.policy, masks=[windows.affinity()])
        rc, _ = self.run_job(command=[sys.executable, "-c", "import time; time.sleep(1)", "token"])
        self.assertEqual(rc, 0)
        row = self.db.execute("SELECT * FROM history ORDER BY id DESC").fetchone()
        self.assertGreater(row["resident"], 0)
        self.assertEqual(row["mode"], "queued")
        self.assertNotIn("token", row["command"])


class Identity(unittest.TestCase):
    def test_label_keeps_only_words_with_a_known_role(self):
        for command, expected in (
            (["C:/x/python.exe", "-m", "pytest", "tests"], "python pytest"),
            (["dotnet", "test", "D:/a/Sim.csproj", "--filter", "X"], "dotnet test Sim.csproj"),
            (["tool", "--token", "secret"], "tool"),
            (["bash", "-c", "echo secret"], "bash -c"),
            (["npm", "run", "build:web", "secret"], "npm run build:web"),
            (["python", "D:/a/deploy.py", "secret"], "python deploy.py"),
            (["cargo", "login", "secret"], "cargo login"),
            (["cross-env", "TOKEN=secret", "npm"], "cross-env"),
            (["setx", "KEY", "secret"], "setx"),
            (["curl", "https://x.example/a.json?token=secret"], "curl"),
            (["make"], "make"),
        ):
            self.assertEqual(commands.label(command), expected)

    def test_worktrees_and_output_folders_share_history_but_projects_do_not(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            git = ["git", "-c", "user.name=x", "-c", "user.email=x@example.invalid"]
            for name in ("one", "two"):
                subprocess.run([*git, "init", "-q", str(root / name)], check=True)
            one = [*git, "-C", str(root / "one")]
            subprocess.run([*one, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
            subprocess.run([*one, "worktree", "add", "-q", str(root / "tree")], check=True)

            def key(folder, output, suite="A"):
                return commands.fingerprint(["dotnet", "test", suite, output], root / folder)

            original = key("one", r"-o:C:\temp\1\out")
            self.assertEqual(original, key("tree", r"-o:D:\other\2\out"))
            self.assertNotEqual(original, key("two", r"-o:C:\temp\1\out"))
            self.assertNotEqual(original, key("one", r"-o:C:\temp\1\out", suite="B"))


if __name__ == "__main__":
    unittest.main()
