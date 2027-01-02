"""What a person changes from the dashboard, and what each launcher then does."""

import itertools
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from workbudget import advice, config, controls, queue, worker

MINUTE = 60


class ControlCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.enterContext(closing(queue.connect(self.root)))
        self.enterContext(patch.object(queue, "available", return_value=16000))
        self.enterContext(patch.object(advice, "available", return_value=16000))
        self.enterContext(patch.object(queue, "physical_mib", return_value=32768))
        self.enterContext(patch.object(controls, "physical_mib", return_value=32768))
        self.policy = config.Policy([255, 255], 6144, ("blender",), workers=4)

    def new(self, owner="job", **options):
        return queue.ticket(self.db, "build", owner, 2, 1000, "", command="tool",
                            command_key=owner, steerable=True, **options)

    def admit(self, ident, cpu=0):
        return queue.admit(self.db, ident, cpu, self.policy)

    def occupy(self, count):
        for i in range(count):
            self.assertIsNotNone(self.admit(self.new(f"running {i}"))[0])

    def change(self, name, value, policy=None):
        controls.change(self.db, policy or self.policy, name, value)


class Pause(ControlCase):
    def test_pause_holds_new_jobs_until_it_ends_or_is_lifted(self):
        job = self.new()
        controls.pause(self.db, queue.NOW() + MINUTE)
        self.assertEqual(self.admit(job), (None, controls.PAUSED))
        with patch.object(queue, "NOW", return_value=time.time() + MINUTE + 1):
            self.assertEqual(self.admit(job)[0], 0)
        controls.pause(self.db, controls.UNTIL_RESUMED)
        other = self.new("other")
        self.assertEqual(self.admit(other), (None, controls.PAUSED))
        controls.resume(self.db)
        self.assertEqual(self.admit(other)[0], 1)

    def test_every_admission_outcome(self):
        """Only a manual start passes a pause or full slots, and a stop beats everything."""
        for paused, full, request in itertools.product(
            (False, True), (False, True), (None, controls.NEXT, controls.START, controls.STOP)
        ):
            with self.subTest(paused=paused, full=full, request=request):
                self.db.execute("DELETE FROM tickets")
                controls.resume(self.db)
                self.occupy(2 if full else 0)
                job = self.new()
                if paused:
                    controls.pause(self.db, controls.UNTIL_RESUMED)
                if request:
                    controls.ask(self.db, job, request)
                if request == controls.STOP:
                    with self.assertRaises(queue.Stopped):
                        self.admit(job)
                    slot = None
                else:
                    slot, _ = self.admit(job)
                expected = {controls.START: queue.OVERRIDE, controls.STOP: None}.get(
                    request, None if paused or full else 0)
                self.assertEqual(slot, expected)
                started = self.db.execute("SELECT started FROM tickets WHERE id=?", (job,))
                self.assertEqual(started.fetchone()[0] is not None, expected is not None)

    def test_follower_still_gets_the_result_it_joined(self):
        leader, follower = self.new("leader"), self.new("follower")
        for ident in (leader, follower):
            queue.register_check(self.db, "same", ident)
        self.admit(leader)
        controls.pause(self.db, controls.UNTIL_RESUMED)
        self.assertEqual(self.admit(follower)[1], queue.JOINING)
        queue.complete(self.db, leader, 0)
        self.assertEqual(self.admit(follower)[0], queue.SHARED)

    def test_advice_names_the_pause_and_when_it_ends(self):
        job = self.new()
        controls.pause(self.db, queue.NOW() + 20 * MINUTE)
        situation = advice.Situation(self.db, job, self.policy)
        self.assertAlmostEqual(situation.start, 20 * MINUTE, delta=5)
        text = " ".join(situation.explain(controls.PAUSED) + situation.options(controls.PAUSED, 600))
        self.assertIn("in about 20 min", text)
        self.assertNotIn("smaller", text)
        controls.pause(self.db, controls.UNTIL_RESUMED)
        self.assertIsNone(advice.Situation(self.db, job, self.policy).start)

    def test_tasks_wait_out_a_pause_longer_than_their_queue_timeout(self):
        tasks = {"refresh": config.Task([sys.executable], self.root, "refresh", 64, "", 0, 0, [])}
        worker.enqueue(self.db, tasks, "refresh")
        with patch.object(queue, "available", return_value=0), queue.tx(self.db):
            self.assertIsNone(worker.claim(self.db, self.policy, tasks, 0)[0])
        self.assertTrue(queue.stat(self.db, "waiting:refresh"), "the task is already waiting")
        later = time.time() + 2 * self.policy.queue_timeout
        controls.pause(self.db, later - 1)
        with queue.tx(self.db):
            self.assertEqual(worker.claim(self.db, self.policy, tasks, 0)[2], controls.PAUSED)
        with patch.object(queue, "NOW", return_value=later), queue.tx(self.db):
            self.assertIsNotNone(worker.claim(self.db, self.policy, tasks, 0)[0])


class Requests(ControlCase):
    def test_next_job_overtakes_but_keeps_to_the_limits(self):
        self.occupy(2)
        first, second = self.new("first"), self.new("second")
        controls.ask(self.db, second, controls.NEXT)
        self.assertEqual(self.admit(second)[1], "all slots occupied")
        self.db.execute("DELETE FROM tickets WHERE slot=1")
        self.assertEqual(self.admit(first)[1], "earlier eligible job")
        self.assertEqual(self.admit(second)[0], 1)

    def test_next_job_ignores_room_held_for_a_larger_one(self):
        self.occupy(1)
        large = self.new("large")
        self.db.execute("UPDATE tickets SET mb=11000,claimed=1,bypassed=9 WHERE id=?", (large,))
        self.db.execute("UPDATE tickets SET used=4000 WHERE slot=0")
        small = self.new("small")
        self.assertEqual(self.admit(small)[1], "larger job that has waited its turn")
        controls.ask(self.db, small, controls.NEXT)
        self.assertEqual(self.admit(small)[0], 1)

    def test_manual_start_is_counted_apart_from_overrides(self):
        job = self.new()
        controls.ask(self.db, job, controls.START)
        self.admit(job)
        controls.ask(self.db, job, controls.STOP)
        queue.complete(self.db, job, 130)
        self.assertEqual(self.db.execute("SELECT mode,rc FROM history").fetchone()[:], ("manual", 130))

    def test_requests_that_cannot_work_are_refused(self):
        running, waiting, older = self.new(), self.new(), self.new()
        self.admit(running)
        self.db.execute("UPDATE tickets SET steerable=NULL WHERE id=?", (older,))
        for ident, request, error in (
            (running, controls.START, ValueError), (running, controls.NEXT, ValueError),
            (older, controls.STOP, ValueError), (waiting, "explode", ValueError),
            (987654, controls.STOP, LookupError),
        ):
            with self.subTest(request=request), self.assertRaises(error):
                controls.ask(self.db, ident, request)
        controls.ask(self.db, waiting, controls.STOP)
        with self.assertRaises(ValueError):
            controls.ask(self.db, waiting, controls.START)


class Forecasts(ControlCase):
    def test_a_stopped_run_does_not_shorten_the_forecast(self):
        for rc, duration in ((0, 600), (0, 600), (queue.INTERRUPTED, 5), (queue.INTERRUPTED, 5)):
            self.db.execute("INSERT INTO history(kind,duration,rc,ended,command,command_key) "
                            "VALUES('build',?,?,?,'tool','job')", (duration, rc, queue.NOW()))
        ident = self.new()
        row = self.db.execute("SELECT * FROM tickets WHERE id=?", (ident,)).fetchone()
        self.assertEqual(advice.expected_runtime(self.db, row), 600)


class Settings(ControlCase):
    def test_changed_settings_reach_every_launcher_and_can_be_reset(self):
        self.occupy(2)
        third = self.new()
        self.assertEqual(self.admit(third)[1], "all slots occupied")
        self.change("slots", 3)
        self.assertEqual(self.admit(third)[0], 2)
        self.change("slots", 7)
        self.assertEqual(controls.effective(self.db, self.policy).max_jobs, 7)
        self.change("slots", None)
        self.assertEqual(controls.effective(self.db, self.policy), self.policy)

    def test_other_settings_replace_the_configured_value(self):
        self.change("packing", "on")
        self.change("reserve_mib", 0)
        self.change("patience", 30)
        policy = controls.effective(self.db, self.policy)
        self.assertEqual((policy.packing, policy.reserve_mib, policy.patience), ("on", 0, 30))

    def test_invalid_settings_change_nothing(self):
        for name, value in (
            ("slots", 0), ("slots", 17), ("slots", True), ("slots", "2"), ("slots", 2.0),
            ("reserve_mib", -1), ("reserve_mib", 16385), ("patience", 3601),
            ("packing", "maybe"), ("packing", 1), ("paused_until", 5), ("command", "calc"),
        ):
            with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                self.change(name, value)
        self.assertEqual(controls.effective(self.db, self.policy), self.policy)

    def test_pinned_processors_ignore_settings_that_need_shared_ones(self):
        pinned = replace(self.policy, masks=[15, 240], workers=0)
        for name, value in (("slots", 3), ("packing", "on")):
            with self.assertRaises(ValueError):
                self.change(name, value, pinned)
            self.change(name, value)  # Set while the configuration still shared them.
        self.assertEqual(controls.effective(self.db, pinned), pinned)


class Launchers(unittest.TestCase):
    """Real launchers and child processes, steered through the shared database."""

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.home / "config.toml").write_text(
            "[limits]\nreserve_mib=0\nslots=1\nthreads=1\n", encoding="utf8")
        self.env = dict(os.environ, WORKBUDGET_HOME=str(self.home))
        self.env.pop("WORKBUDGET_ACTIVE", None)
        self.db = self.enterContext(closing(queue.connect(self.home)))

    def launch(self, *options, code="import time; time.sleep(60)"):
        process = subprocess.Popen(
            [sys.executable, "-m", "workbudget", "run", "--memory", "32", *options, "owner",
             sys.executable, "-c", code],
            env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(process.communicate)
        self.addCleanup(process.kill)
        return process

    def ticket(self, condition):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            row = self.db.execute(f"SELECT * FROM tickets WHERE {condition}").fetchone()
            if row:
                return row
            time.sleep(0.05)
        self.fail(f"No ticket where {condition}")

    def finish(self, process):
        _, stderr = process.communicate(timeout=20)
        return process.returncode, stderr

    def last_run(self):
        return self.db.execute("SELECT mode,rc FROM history ORDER BY id DESC").fetchone()[:]

    def test_stop_ends_a_running_command_and_records_it(self):
        marker = self.home / "finished"
        process = self.launch(
            code=f"import time; time.sleep(6); open({str(marker)!r}, 'w').close()")
        controls.ask(self.db, self.ticket("started IS NOT NULL")["id"], controls.STOP)
        rc, stderr = self.finish(process)
        self.assertEqual(rc, 130, stderr)
        self.assertIn("STOPPED by the user", stderr)
        self.assertEqual(self.last_run(), ("queued", 130))
        time.sleep(6)
        self.assertFalse(marker.exists())

    def test_waiting_command_can_be_stopped_or_started_during_a_pause(self):
        controls.pause(self.db, controls.UNTIL_RESUMED)
        marker = self.home / "ran"
        code = f"open({str(marker)!r}, 'w').close()"
        process = self.launch("--wait", code=code)
        controls.ask(self.db, self.ticket("started IS NULL")["id"], controls.STOP)
        rc, stderr = self.finish(process)
        self.assertEqual((rc, marker.exists()), (130, False), stderr)
        self.assertEqual(self.last_run(), ("stopped", 130))
        process = self.launch("--wait", code=code)
        controls.ask(self.db, self.ticket("started IS NULL")["id"], controls.START)
        rc, stderr = self.finish(process)
        self.assertEqual((rc, marker.exists()), (0, True), stderr)
        self.assertEqual(self.last_run(), ("manual", 0))

    def test_override_does_not_skip_a_pause(self):
        controls.pause(self.db, time.time() + 20 * MINUTE)
        marker = self.home / "ran"
        rc, stderr = self.finish(self.launch(
            "--override", code=f"open({str(marker)!r}, 'w').close()"))
        self.assertEqual((rc, marker.exists()), (75, False), stderr)
        self.assertIn("in about 20 min", stderr)

    def test_status_says_when_the_queue_is_paused(self):
        controls.pause(self.db, controls.UNTIL_RESUMED)
        result = subprocess.run([sys.executable, "-m", "workbudget", "status"], env=self.env,
                                capture_output=True, text=True, timeout=30)
        self.assertIn("PAUSED by the user.", result.stdout)


if __name__ == "__main__":
    unittest.main()
