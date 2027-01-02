"""The dashboard server as a browser, and as a hostile page in that browser, would use it."""

import http.client
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path

from workbudget import config, controls, queue, web

JOB_FIELDS = {"id", "owner", "label", "place", "started", "solo", "waited", "ran", "left",
              "blocker", "reserved_mib", "used_mib", "threads", "disk", "steerable", "request"}


class Served(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.enterContext(closing(queue.connect(self.root)))
        self.policy = config.Policy([255, 255], 1024, (), workers=4)
        self.serve(lambda: queue.connect(self.root))

    def serve(self, connect):
        self.server = self.enterContext(web.create(connect, lambda: self.policy, port=0))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.token = self.server.RequestHandlerClass.token

    def request(self, method, path, data=None, **headers):
        connection = http.client.HTTPConnection(*self.server.server_address, timeout=10)
        with closing(connection):
            body = None if data is None else json.dumps(data)
            connection.request(method, path, body, headers)
            response = connection.getresponse()
            return response, response.read()

    def get(self, path):
        response, content = self.request("GET", path)
        self.assertEqual(response.status, 200, content)
        return json.loads(content)

    def post(self, path, data=None):
        response, content = self.request(
            "POST", path, {} if data is None else data, **{web.TOKEN_HEADER: self.token})
        return response.status, json.loads(content)

    def waiting_job(self):
        return queue.ticket(self.db, "build", "<b>owner</b>", 2, 64, "", command="tool",
                            command_key="secret hash", steerable=True)


class Pages(Served):
    def test_page_and_its_files_are_served_without_outside_resources(self):
        response, page = self.request("GET", "/")
        self.assertEqual(response.status, 200)
        self.assertIn(self.token.encode(), page)
        self.assertIn("default-src 'none'", response.headers["Content-Security-Policy"])
        for path in ("/dashboard.js", "/dashboard.css"):
            response, content = self.request("GET", path)
            self.assertEqual(response.status, 200)
            self.assertNotIn(b"https://", content)
        for path in ("/../web.py", "/static/index.html", "/queue.db"):
            self.assertEqual(self.request("GET", path)[0].status, 404)

    def test_live_queue_hides_process_and_command_identity(self):
        ident = self.waiting_job()
        live = self.get("/api/live")
        job, = live["jobs"]
        self.assertEqual(set(job), JOB_FIELDS)
        self.assertEqual((job["id"], job["place"], job["steerable"]), (ident, "waiting", True))
        self.assertEqual(live["settings"]["slots"]["current"], 2)
        self.assertFalse(live["paused"])

    def test_every_period_of_history(self):
        queue.admit(self.db, self.waiting_job(), 0, self.policy)
        queue.complete(self.db, 1, 0, (1, 2, 3, 4))
        for hours in web.PERIODS:
            self.assertEqual(len(self.get(f"/api/history?hours={hours}")["owners"]), 1)
        for hours in ("5", "x", "-1", "1e9"):
            self.assertEqual(self.request("GET", f"/api/history?hours={hours}")[0].status, 400)


class Steering(Served):
    def test_pause_and_resume(self):
        self.assertEqual(self.post("/api/pause", {"minutes": 15})[0], 200)
        live = self.get("/api/live")
        self.assertAlmostEqual(live["pause_end"] - live["now"], 900, delta=5)
        self.post("/api/pause", {"minutes": None})
        live = self.get("/api/live")
        self.assertEqual((live["paused"], live["pause_end"]), (True, None))
        self.post("/api/resume")
        self.assertFalse(self.get("/api/live")["paused"])
        for minutes in (0, -5, 1441, 1.5, "15", True):
            self.assertEqual(self.post("/api/pause", {"minutes": minutes})[0], 400)
        self.assertEqual(controls.pause_end(self.db), 0)

    def test_settings_and_jobs(self):
        ident = self.waiting_job()
        self.assertEqual(self.post("/api/setting", {"name": "slots", "value": 3})[0], 200)
        slots = self.get("/api/live")["settings"]["slots"]
        self.assertEqual((slots["configured"], slots["current"], slots["changed"]), (2, 3, True))
        self.assertEqual(self.post("/api/setting", {"name": "slots", "value": 99})[0], 400)
        self.assertEqual(self.post("/api/job", {"id": ident, "request": "next"})[0], 200)
        self.assertEqual(self.get("/api/live")["jobs"][0]["request"], "next")
        self.assertEqual(self.post("/api/job", {"id": 999, "request": "stop"})[0], 404)
        self.assertEqual(self.post("/api/job", {"id": "1 OR 1", "request": "stop"})[0], 400)

    def test_other_sites_cannot_steer_or_read_the_queue(self):
        pause = ("POST", "/api/pause", {"minutes": None})
        self.assertEqual(self.request(*pause)[0].status, 403)
        self.assertEqual(self.request(*pause, **{web.TOKEN_HEADER: "guess"})[0].status, 403)
        rebound = {web.TOKEN_HEADER: self.token, "Host": "evil.example"}
        self.assertEqual(self.request(*pause, **rebound)[0].status, 403)
        for path in ("/", "/api/live"):
            response, content = self.request("GET", path, Host="evil.example")
            self.assertEqual(response.status, 403)
            self.assertNotIn(self.token.encode(), content)
        self.assertEqual(controls.pause_end(self.db), 0)
        self.assertEqual(self.request("GET", "/api/pause")[0].status, 404)

    def test_malformed_bodies_are_refused(self):
        for body in ("", "[]", "{", "x" * 5000):
            connection = http.client.HTTPConnection(*self.server.server_address, timeout=10)
            with closing(connection):
                connection.request("POST", "/api/pause", body, {web.TOKEN_HEADER: self.token})
                self.assertEqual(connection.getresponse().status, 400)
        self.assertEqual(controls.pause_end(self.db), 0)

    def test_two_dashboards_cannot_share_a_port(self):
        with self.assertRaises(OSError):
            web.create(None, None, self.server.server_port)


class OlderQueue(Served):
    """A queue whose launchers predate the controls. It must stay readable and unchanged."""

    def setUp(self):
        super().setUp()
        for column in ("steerable", "request", "by_hand"):
            self.db.execute(f"ALTER TABLE tickets DROP COLUMN {column}")
        self.db.execute("DROP TABLE controls")
        path = (self.root / "queue.db").as_posix()

        def read_only():
            db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, isolation_level=None)
            db.row_factory = sqlite3.Row
            return db
        self.serve(read_only)

    def test_analytics_work_and_controls_say_why_they_do_not(self):
        self.db.execute("INSERT INTO tickets(pid,born,owner,kind,priority,mb,created) "
                        "VALUES(?,?,'old','build',2,64,?)",
                        (os.getpid(), queue.birth(os.getpid()), queue.NOW()))
        live = self.get("/api/live")
        self.assertFalse(live["controllable"])
        self.assertEqual([j["steerable"] for j in live["jobs"]], [False])
        self.get("/api/history?hours=24")
        status, answer = self.post("/api/pause", {"minutes": 15})
        self.assertEqual(status, 409)
        self.assertIn("older version", answer["error"])


class Command(unittest.TestCase):
    def test_other_commands_do_not_load_the_server(self):
        code = "import sys, workbudget.cli; sys.exit('http.server' in sys.modules)"
        self.assertEqual(subprocess.run([sys.executable, "-c", code]).returncode, 0)

    def test_dashboard_command_prints_its_address_and_serves(self):
        with tempfile.TemporaryDirectory() as home:
            with closing(http.client.HTTPConnection("127.0.0.1")) as probe:
                with socket.socket() as free:
                    free.bind(("127.0.0.1", 0))
                    probe.port = free.getsockname()[1]
                process = subprocess.Popen(
                    [sys.executable, "-m", "workbudget", "dashboard", "--no-browser",
                     "--port", str(probe.port)],
                    env=dict(os.environ, WORKBUDGET_HOME=home), stdout=subprocess.PIPE, text=True)
                try:
                    self.assertIn(f"http://127.0.0.1:{probe.port}", process.stdout.readline())
                    probe.request("GET", "/api/live")
                    self.assertEqual(probe.getresponse().status, 200)
                finally:
                    process.kill()
                    process.communicate()


if __name__ == "__main__":
    unittest.main()
