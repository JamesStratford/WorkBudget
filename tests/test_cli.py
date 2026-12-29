"""Exercise the CLI as a real Windows process, including when installed in a venv."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

from workbudget import windows


class Commands(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="budget tests ")))
        self.env = dict(os.environ, WORKBUDGET_HOME=str(self.home))
        self.env.pop("WORKBUDGET_ACTIVE", None)
        self.settings = "[limits]\nreserve_mib=0\nslots=1\nthreads=1\n"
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

    def test_named_task_only_runs_once(self):
        command = [
            sys.executable,
            "-I",
            "-c",
            "from pathlib import Path;Path('ok').write_text('done')",
        ]
        self.config.write_text(
            self.settings
            + "\n[tasks.example]\ncommand="
            + json.dumps(command)
            + "\ncwd="
            + json.dumps(str(self.home))
            + "\ndelay=0\nmemory_mib=32\n",
            encoding="utf8",
        )
        for _ in range(3):
            result = self.cli("enqueue", "example")
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.home / "ok").exists())
        result = self.cli("drain")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.home / "ok").read_text(), "done")
        self.assertEqual(len(self.history()), 1)
        self.assertEqual(self.history()[0][:2], ("example", 0))
