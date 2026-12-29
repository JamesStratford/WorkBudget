"""Exercise the CLI as a real Windows process, including when installed in a venv."""

import ctypes
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from workbudget import config, queue, windows, worker


class Commands(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="budget tests ")))
        self.env = dict(os.environ, WORKBUDGET_HOME=str(self.home))
        self.env.pop("WORKBUDGET_ACTIVE", None)
        self.settings = '[limits]\nreserve_mib=0\nslots=1\nthreads=1\ncpu="pinned"\n'
        self.config = self.home / "config.toml"
        self.config.write_text(self.settings, encoding="utf8")

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "workbudget", *args],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def history(self):
        with closing(sqlite3.connect(self.home / "queue.db")) as db:
            return db.execute("SELECT kind,rc,peak FROM history").fetchall()

    def test_return_code_output_and_accounting(self):
        result = self.cli(
            "run",
            "--memory",
            "32",
            "example",
            sys.executable,
            "-c",
            "import os,sys;print(os.environ['OMP_NUM_THREADS'],sys.argv[1]);sys.exit(7)",
            "two words",
        )
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertEqual(result.stdout.strip(), "1 two words")
        kind, rc, peak = self.history()[0]
        self.assertEqual((kind, rc), ("build", 7))
        self.assertGreater(peak, 0)
        self.assertIn("slots 1", self.cli("status").stdout)

    def test_missing_command_and_usage(self):
        self.assertEqual(self.cli("run", "owner").returncode, 2)
        self.assertEqual(
            self.cli("run", "--memory", "32", "owner", "no-such-binary-987.exe").returncode, 127
        )
        self.assertEqual(self.cli("enqueue", "unknown").returncode, 1)

    def test_native_environment_override_and_unicode_streams(self):
        # Windows native lookup reads the first spelling if the environment
        # contains two case variants, even if Python reports the last value.
        self.env["USESHAREDCOMPILATION"] = "true"
        self.env["WORKBUDGET_SAMPLE"] = "東京🚀"
        args = ["", 'a "quoted" value', "ends in \\", self.env["WORKBUDGET_SAMPLE"]]
        code = """
import ctypes, json, os, sys
value = ctypes.create_unicode_buffer(64)
ctypes.windll.kernel32.GetEnvironmentVariableW("UseSharedCompilation", value, 64)
print(json.dumps([value.value, os.getenv("WORKBUDGET_SAMPLE"), input(), sys.argv[1:]]))
"""
        result = subprocess.run(
            [sys.executable, "-m", "workbudget", "run", "--memory", "32", "env",
             sys.executable, "-c", code, *args],
            input="stdin\n", env=self.env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), ["false", "東京🚀", "stdin", args])

    def test_windows_exit_code_keeps_high_bit(self):
        result = self.cli(
            "run",
            "--memory",
            "32",
            "crash",
            sys.executable,
            "-c",
            "import ctypes; ctypes.windll.kernel32.ExitProcess(0xC0000005)",
        )
        self.assertEqual(result.returncode, 0xC0000005, result.stderr)
        self.assertEqual(self.history()[0][1], 0xC0000005)

    def test_status_escapes_unencodable_owner(self):
        with closing(queue.connect(self.home)) as db:
            queue.ticket(db, "build", "frontend-東京", 2, 32, "")
            self.env["PYTHONIOENCODING"] = "cp1252"
            result = self.cli("status")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(r"frontend-\u6771\u4eac", result.stdout)

    def test_handled_interrupt_matches_history(self):
        # Raise the same exception as Ctrl+C without signalling the test runner.
        code = """
from workbudget import cli, runner
def interrupt(*args, **kwargs):
    raise KeyboardInterrupt
runner.run = interrupt
raise SystemExit(cli.main())
"""
        result = subprocess.run(
            [sys.executable, "-c", code, "run", "--memory", "32", "test", sys.executable],
            env=self.env,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(self.history()[0][1], 130)

    def test_oversized_timeout_is_rejected_before_launch(self):
        result = self.cli(
            "run",
            "--timeout",
            "4294968",
            "--memory",
            "32",
            "long",
            sys.executable,
            "-c",
            "from pathlib import Path; import sys; Path(sys.argv[1]).touch()",
            str(self.home / "ran"),
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("4294967", result.stderr)
        self.assertFalse((self.home / "ran").exists())

    def test_oversized_request_and_explicit_solo(self):
        args = ["--memory", "99999999", "large", sys.executable, "-c", "print(123)"]
        result = self.cli("run", *args)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("physical RAM", result.stderr)
        self.assertIn("--solo", result.stderr)
        self.assertFalse(self.history())
        result = self.cli("run", "--solo", *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "123")

    def test_queue_deadline_is_independent_and_cleans_up(self):
        self.config.write_text(self.settings + "queue_timeout=60\n")
        with closing(queue.connect(self.home)) as db:
            blocker = queue.ticket(db, "tests", "active", 1, 1, "")
            db.execute("UPDATE tickets SET started=created,slot=0")
            result = self.cli("run", "--queue-timeout", "1", "--timeout", "30",
                              "blocked", sys.executable, "-c", "print(123)")
            self.assertEqual(result.returncode, 125, result.stderr)
            self.assertIn("Queue timeout", result.stderr)
            self.assertIn("all slots occupied", result.stderr)
            self.assertFalse(result.stdout)
            self.assertIn("Option 1", result.stderr)
            self.assertEqual(self.history(), [("build", 125, 0)])
            self.assertEqual([r[0] for r in db.execute("SELECT id FROM tickets")], [blocker])
        self.assertNotEqual(self.cli("run", "--queue-timeout", "0", "x", "bad").returncode, 0)

    def test_override_bypasses_admission_but_keeps_cpu_limits_and_accounting(self):
        code = """
import os
from workbudget import config, queue, windows
print('CPU limits', windows.affinity().bit_count(), os.environ['OMP_NUM_THREADS'])
root = config.home()
queue.status(queue.connect(root), config.load(root)[0])
raise SystemExit(7)
"""
        with closing(queue.connect(self.home)) as db:
            blocker = queue.ticket(db, "blender", "active", 2, 128, "D", solo=True)
            db.execute("UPDATE tickets SET started=created,slot=0")
            result = self.cli(
                "run", "--override", "--kind", "blender", "--drives", "D",
                "--memory", "99999999", "--queue-timeout", "1", "urgent", sys.executable, "-c", code,
            )
            self.assertEqual(result.returncode, 7, result.stderr)
            self.assertIn("WARNING", result.stderr)
            self.assertIn("other agents", result.stderr)
            self.assertIn("workstation capacity", result.stderr)
            self.assertIn("CPU limits 1 1", result.stdout)
            self.assertIn("override urgent blender", result.stdout)
            self.assertIn("slot 0 solo active", result.stdout)
            self.assertEqual([r[0] for r in db.execute("SELECT id FROM tickets")], [blocker])
            self.assertEqual(tuple(db.execute("SELECT wait,rc FROM history").fetchone()), (0, 7))

    def test_override_requires_explicit_choice_and_preserves_execution_timeout(self):
        for flags in (["--solo", "--override"], ["--over"]):
            result = self.cli("run", *flags, "urgent", sys.executable, "-c", "pass")
            self.assertEqual(result.returncode, 2, result.stderr)
        result = self.cli("run", "--override", "--timeout", "1", "urgent", sys.executable,
                          "-c", "import time; time.sleep(30)")
        self.assertEqual(result.returncode, 124, result.stderr)
        self.assertEqual(self.history()[0][1], 124)

    def test_child_is_confined_at_first_instruction_after_creation(self):
        # Inspect ownership at the first point Python could handle an interrupt.
        observations = []
        with windows.confine() as job:
            def trace(frame, event, arg):
                if frame.f_code is windows.execute.__code__ and event == "line" and not observations:
                    process = frame.f_locals.get("process")
                    handle = getattr(process, "hProcess", process)
                    if handle:
                        inside = ctypes.c_int()
                        self.assertTrue(windows.K.IsProcessInJob(
                            ctypes.c_void_p(handle), ctypes.c_void_p(job.handle), ctypes.byref(inside)
                        ))
                        observations.append(inside.value)
                return trace

            previous = sys.gettrace()
            try:
                sys.settrace(trace)
                cmd = [sys.executable, "-c", "import time; time.sleep(0.2)"]
                self.assertEqual(windows.execute(job, cmd, self.env, self.home, 5), 0)
            finally:
                sys.settrace(previous)
        self.assertEqual(observations, [1])

    def interrupt_during_command(self, *, named):
        launcher = """
import _thread, os, threading, time
from pathlib import Path
from workbudget import cli
def interrupt():
    while not (Path(os.environ['WORKBUDGET_HOME']) / 'ready').exists():
        time.sleep(0.02)
    _thread.interrupt_main()
threading.Thread(target=interrupt, daemon=True).start()
raise SystemExit(cli.main())
"""
        child = """
import os, signal, time
from pathlib import Path
signal.signal(signal.SIGINT, signal.SIG_IGN)
root = Path(os.environ['WORKBUDGET_HOME'])
(root / 'ready').touch()
time.sleep(1.5)
(root / 'late-write').touch()
"""
        if named:
            self.add_task("interrupt", child)
            self.assertEqual(self.cli("enqueue", "interrupt").returncode, 0)
            args = ["drain"]
        else:
            args = ["run", "--memory", "32", "interrupt", sys.executable, "-c", child]
        result = subprocess.run(
            [sys.executable, "-c", launcher, *args],
            env=self.env, capture_output=True, timeout=20,
        )
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertFalse((self.home / "late-write").exists())
        self.assertEqual(self.history()[0][1], 130)

    def test_launcher_interrupt_stops_unresponsive_command(self):
        self.interrupt_during_command(named=False)

    def test_dispatcher_interrupt_reaches_named_command(self):
        self.interrupt_during_command(named=True)
        with closing(sqlite3.connect(self.home / "queue.db")) as db:
            self.assertEqual(db.execute("SELECT failures FROM inbox").fetchall(), [(1,)])

    def test_nested_timeout_releases_descendants_before_outer_exit(self):
        inner = (
            "import subprocess,sys,time; "
            "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(15)'],"
            "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); "
            "print(p.pid,flush=True); time.sleep(20)"
        )
        outer = """
import subprocess, sys, time
from workbudget import windows
result = subprocess.run(
    [sys.executable, '-m', 'workbudget', 'run', '--timeout', '2', 'inner',
     sys.executable, '-c', sys.argv[1]], stdout=subprocess.PIPE, text=True
)
pid = int(result.stdout)
for _ in range(30):
    if not windows.birth(pid):
        break
    time.sleep(0.05)
print(result.returncode, windows.birth(pid))
"""
        result = self.cli("run", "--memory", "32", "outer", sys.executable, "-c", outer, inner)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "124 0")
        self.assertEqual(len(self.history()), 1)

    def test_timeout_releases_descendants(self):
        code = (
            "import subprocess,sys,time; "
            "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(8)'],"
            "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); "
            "print(p.pid,flush=True); time.sleep(10)"
        )
        result = self.cli(
            "run", "--memory", "32", "--timeout", "2", "clock", sys.executable, "-c", code
        )
        self.assertEqual(result.returncode, 124, result.stderr)
        pid = int(result.stdout)
        for _ in range(30):
            if not windows.birth(pid):
                break
            time.sleep(0.1)
        self.assertEqual(windows.birth(pid), 0)
        self.assertEqual(self.history()[0][1], 124)

    def test_timeout_stops_descendants_while_history_is_locked(self):
        descendant = (
            "import os,time,pathlib; root=pathlib.Path(os.environ['WORKBUDGET_HOME']); "
            "(root/'ready').touch(); time.sleep(3); (root/'late-write').touch()"
        )
        command = (
            "import subprocess,sys,time; "
            "subprocess.Popen([sys.executable,'-c',sys.argv[1]]); time.sleep(12)"
        )
        with subprocess.Popen(
            [sys.executable, "-m", "workbudget", "run", "--timeout", "2", "--memory", "32",
             "test", sys.executable, "-c", command, descendant],
            env=self.env,
        ) as process:
            deadline = time.monotonic() + 15
            while not (self.home / "ready").exists():
                self.assertIsNone(process.poll())
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)
            with closing(sqlite3.connect(self.home / "queue.db")) as writer:
                writer.execute("BEGIN IMMEDIATE")
                time.sleep(3.5)
                self.assertFalse((self.home / "late-write").exists())
            self.assertEqual(process.wait(timeout=15), 124)
        self.assertEqual(self.history()[0][1], 124)

    def test_database_lock_does_not_override_command_exit(self):
        code = """
import sqlite3
from workbudget import cli, config, queue, runner
connect = queue.connect
execute = runner.run
def short_wait(root):
    db = connect(root)
    db.execute('PRAGMA busy_timeout=50')
    return db
writer = sqlite3.connect(config.home() / 'queue.db')
def contend(*args, **kwargs):
    rc = execute(*args, **kwargs)
    writer.execute('BEGIN IMMEDIATE')
    return rc
queue.connect = short_wait
runner.run = contend
try:
    raise SystemExit(cli.main())
finally:
    writer.close()
"""
        result = subprocess.run(
            [sys.executable, "-c", code, "run", "--memory", "32", "test",
             sys.executable, "-c", "raise SystemExit(7)"],
            env=self.env, capture_output=True, text=True, timeout=20,
        )
        self.assertEqual(result.returncode, 7, result.stderr)
        self.assertIn("database is locked", result.stderr)
        self.assertIn("accounting", result.stderr)
        with closing(queue.connect(self.home)) as db, queue.tx(db):
            queue.reap(db)
            queue.reap(db)
        self.assertEqual([row[:2] for row in self.history()], [("build", 7)])
        self.assertGreater(self.history()[0][2], 0)

    def test_two_terminals_share_one_slot(self):
        code = "import time;time.sleep(.4)"
        args = [
            sys.executable,
            "-m",
            "workbudget",
            "run",
            "--memory",
            "32",
            "demo",
            sys.executable,
            "-c",
            code,
        ]
        processes = []
        try:
            for _ in range(2):
                processes.append(subprocess.Popen(args, env=self.env))
            for proc in processes:
                self.assertEqual(proc.wait(timeout=30), 0)
        finally:
            for proc in processes:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
        with closing(sqlite3.connect(self.home / "queue.db")) as db:
            first, second = db.execute("SELECT ended,duration FROM history ORDER BY ended")
            self.assertGreaterEqual(second[0] - second[1], first[0] - 0.01)
            self.assertEqual(db.execute("SELECT count(*) FROM tickets").fetchone()[0], 0)

    def add_task(self, name, code, memory=32):
        command = [sys.executable, "-I", "-c", code]
        with self.config.open("a", encoding="utf8") as f:
            f.write(f"\n[tasks.{name}]\ncommand={json.dumps(command)}\n")
            f.write(f"cwd={json.dumps(str(self.home))}\ndelay=0\nmemory_mib={memory}\n")

    def test_blocked_task_does_not_stall_smaller_task(self):
        self.add_task("large", "pass", memory=4096)
        self.add_task("small", "pass")
        policy, tasks = config.load(self.home)
        with closing(queue.connect(self.home)) as db, patch.dict(os.environ, self.env):
            worker.enqueue(db, tasks, "large")
            worker.enqueue(db, tasks, "small")
            # Only the smaller task fits in the first admission cycle.
            with patch.object(queue, "available", side_effect=[512, 16384, 16384]), patch.object(
                queue, "busy", return_value=0
            ):
                self.assertEqual(worker.serve(db, policy, tasks), 0)
            order = db.execute("SELECT owner FROM history ORDER BY id").fetchall()
            self.assertEqual([r[0] for r in order], ["small", "large"])

    def test_named_solo_and_rejection(self):
        self.add_task("huge", "pass", memory=99999999)
        self.assertIn("solo = true", self.cli("enqueue", "huge").stderr)
        with self.config.open("a") as f:
            f.write("solo=true\n")
        self.assertEqual(self.cli("enqueue", "huge").returncode, 0)
        self.assertEqual(self.cli("drain").returncode, 0)
        self.assertEqual(self.history()[0][:2], ("huge", 0))

    def test_drain_preserves_expired_task_and_runs_independent_work(self):
        self.config.write_text(self.settings + "queue_timeout=30\n")
        for name in ("first", "post", "other"):
            self.add_task(name, "pass")
            if name == "post":
                with self.config.open("a") as f:
                    f.write('after=["first"]\n')
            self.assertEqual(self.cli("enqueue", name).returncode, 0)
        with closing(queue.connect(self.home)) as db:
            queue.put(db, "waiting:first", time.time() - 31)
            result = self.cli("drain")
            self.assertEqual(result.returncode, 125, result.stderr)
            self.assertIn("first remains pending", result.stderr)
            self.assertEqual([r[0] for r in self.history()], ["other"])
            self.assertFalse(queue.stat(db, "waiting:first"))
            self.assertEqual(self.cli("drain").returncode, 0)
            self.assertEqual([r[0] for r in self.history()], ["other", "first", "post"])

    def test_unconfigured_task_does_not_block_valid_work(self):
        self.add_task("removed", "pass")
        self.assertEqual(self.cli("enqueue", "removed").returncode, 0)
        self.config.write_text(self.settings, encoding="utf8")
        self.add_task("current", "pass")
        self.assertEqual(self.cli("enqueue", "current").returncode, 0)
        result = self.cli("drain")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("removed", result.stderr)
        self.assertEqual([r[:2] for r in self.history()], [("current", 0)])
        with closing(sqlite3.connect(self.home / "queue.db")) as db:
            self.assertEqual(db.execute("SELECT name FROM inbox").fetchall(), [("removed",)])
        self.assertEqual(self.cli("forget", "removed").returncode, 0)

    def test_unconfigured_recovery_survives_drain_error_and_forget(self):
        self.add_task("removed", "pass")
        policy, tasks = config.load(self.home)
        with closing(queue.connect(self.home)) as db, patch.object(queue, "available", return_value=4096):
            worker.enqueue(db, tasks, "removed")
            with queue.tx(db):
                ident, _, _ = worker.claim(db, policy, tasks, 0)
            db.execute("UPDATE tickets SET born=born-1 WHERE id=?", (ident,))
            self.config.write_text(self.settings, encoding="utf8")
            self.assertEqual(self.cli("drain").returncode, 1)
            self.assertEqual(db.execute("SELECT count(*) FROM tickets").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT failures FROM inbox").fetchone()[0], 1)
            self.assertEqual(self.cli("forget", "removed").returncode, 0)
            self.assertEqual([r[:2] for r in self.history()], [("removed", 1)])

    def test_forget_records_abandoned_attempt_without_drain(self):
        self.add_task("removed", "pass")
        policy, tasks = config.load(self.home)
        with closing(queue.connect(self.home)) as db, patch.object(
            queue, "available", return_value=4096
        ):
            worker.enqueue(db, tasks, "removed")
            with queue.tx(db):
                ident, _, _ = worker.claim(db, policy, tasks, 0)
            db.execute("UPDATE tickets SET born=born-1 WHERE id=?", (ident,))
            self.config.write_text(self.settings, encoding="utf8")
            self.assertEqual(self.cli("forget", "removed").returncode, 0)
            self.assertEqual([r[:2] for r in self.history()], [("removed", 1)])

    def test_forget_and_resubmit_preserves_dependent_progress(self):
        self.add_task("first", "pass")
        self.add_task("post", "pass")
        with self.config.open("a", encoding="utf8") as f:
            f.write('after=["first"]\n')
        policy, tasks = config.load(self.home)
        with closing(queue.connect(self.home)) as db, patch.object(
            queue, "available", return_value=4096
        ):
            for name in ("first", "first", "post"):
                worker.enqueue(db, tasks, name)
            self.assertEqual(self.cli("forget", "first").returncode, 0)
            worker.enqueue(db, tasks, "first")
            with queue.tx(db):
                ident, row, _ = worker.claim(db, policy, tasks, 0)
            self.assertEqual(row["name"], "first")
            worker.enqueue(db, tasks, "first")
            worker.finish(db, tasks, row, 0, ident=ident)
            with queue.tx(db):
                self.assertEqual(worker.claim(db, policy, tasks, 0)[1]["name"], "post")

    def test_restart_does_not_repeat_live_task(self):
        self.config.write_text(self.settings.replace("slots=1", "slots=2"), encoding="utf8")
        self.add_task(
            "example",
            """
import os, time
from pathlib import Path
Path(f'{os.getpid()}.started').touch()
deadline = time.monotonic() + 30
while not Path('release').exists() and time.monotonic() < deadline:
    time.sleep(0.05)
""",
        )
        self.assertEqual(self.cli("enqueue", "example").returncode, 0)
        with closing(queue.connect(self.home)) as db:
            with subprocess.Popen([sys.executable, "-m", "workbudget", "drain"], env=self.env) as p:
                try:
                    deadline = time.monotonic() + 30
                    while not list(self.home.glob("*.started")):
                        self.assertIsNone(p.poll())
                        self.assertLess(time.monotonic(), deadline)
                        time.sleep(0.05)
                    # A venv may give Popen the redirector PID instead of the dispatcher PID.
                    pid = int(queue.stat(db, "worker"))
                    self.assertGreater(pid, 0)
                    self.assertEqual(windows.birth(pid), queue.stat(db, "born"))
                    os.kill(pid, signal.SIGTERM)
                    p.wait(timeout=5)
                    self.assertTrue(db.execute("SELECT 1 FROM tickets").fetchone())
                    self.assertEqual(self.cli("forget", "example").returncode, 1)
                finally:
                    (self.home / "release").touch()
                    if p.poll() is None:
                        p.kill()
            result = self.cli("drain")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(len(list(self.home.glob("*.started"))), 1)
            self.assertEqual(len(self.history()), 1)
            self.assertFalse(db.execute("SELECT 1 FROM inbox").fetchone())

    def test_named_task_only_runs_once(self):
        self.add_task("example", "from pathlib import Path;Path('ok').write_text('done')")
        for _ in range(3):
            result = self.cli("enqueue", "example")
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.home / "ok").exists())
        result = self.cli("drain")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.home / "ok").read_text(), "done")
        self.assertEqual(len(self.history()), 1)
        self.assertEqual(self.history()[0][:2], ("example", 0))
