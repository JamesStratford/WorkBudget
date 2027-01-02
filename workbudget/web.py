"""A dashboard for one queue, served to browsers on this computer only."""

import hmac
import json
import os
import secrets
import sqlite3
import sys
import threading
import time
import webbrowser
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import advice, analytics, controls, demand, queue
from .windows import available, birth, busy, physical_mib, system

ADDRESS = "127.0.0.1"
STATIC = Path(__file__).with_name("static")
FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/dashboard.css": ("dashboard.css", "text/css; charset=utf-8"),
    "/dashboard.js": ("dashboard.js", "text/javascript; charset=utf-8"),
}
TOKEN_HEADER = "X-WorkBudget-Token"
TOKEN_PLACE = b"{{token}}"
PERIODS = (6, 24, 72, 168, 720)  # Hours.
LONGEST_PAUSE = 24 * 60  # Minutes.
LARGEST_BODY = 4096
PENDING_TASKS = 20
POLICY = "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src data:"


class Unsupported(RuntimeError):
    """The queue belongs to launchers that do not know about these controls."""


class LoadSampler:
    """CPU use since the previous request, shared by every open page."""

    SHORTEST = 0.5

    def __init__(self):
        self.lock = threading.Lock()
        self.before, self.taken, self.percent = system(), time.monotonic(), None

    def read(self):
        with self.lock:
            elapsed = time.monotonic() - self.taken
            if self.percent is None and elapsed < self.SHORTEST:
                time.sleep(self.SHORTEST - elapsed)
            if self.percent is None or elapsed >= self.SHORTEST:
                self.percent = busy(self.before)
                self.before, self.taken = system(), time.monotonic()
            return self.percent


class Dashboard:
    """What the page can read and change. Request threads share it."""

    def __init__(self, connect, load_policy):
        self.connect, self.load_policy = connect, load_policy
        self.load = LoadSampler()
        self.actions = {
            "/api/pause": self.pause, "/api/resume": self.resume,
            "/api/setting": self.setting, "/api/job": self.job,
        }

    def live(self):
        """The queue as it is now."""
        cpu, now = self.load.read(), queue.NOW()
        policy = self.load_policy()
        with closing(self.connect()) as db:
            db.execute("BEGIN")  # One consistent view, which closing the connection ends.
            supported = controls.supported(db)
            pause_end = controls.pause_end(db) if supported else 0
            rows, running_keys = queue.ticket_snapshot(db)
            alive = [r for r in rows if birth(r["pid"]) in (-1, r["born"])]
            jobs = [describe(db, r, running_keys, now) for r in alive]
            tasks = [dict(r) for r in db.execute(
                "SELECT name,seq,due,failures FROM inbox ORDER BY first LIMIT ?", (PENDING_TASKS,))]
            return {
                "now": now,
                "cpu": cpu, "processors": os.cpu_count(),
                "free_mib": available(), "total_mib": physical_mib(),
                "controllable": supported,
                "paused": pause_end > now,
                "pause_end": None if pause_end == controls.UNTIL_RESUMED else pause_end,
                "settings": settings(db, policy, supported),
                "jobs": jobs, "tasks": tasks, "merged": int(queue.stat(db, "merged")),
            }

    def history(self, hours):
        if hours not in PERIODS:
            raise ValueError("Unknown period")
        now = queue.NOW()
        with closing(self.connect()) as db:
            rows, _ = queue.ticket_snapshot(db)
            active = analytics.active_jobs(
                rows, now, background_priority=queue.BACKGROUND_PRIORITY)
            return analytics.summary(analytics.finished_jobs(db), active, hours, now)

    def act(self, path, data):
        with closing(self.connect()) as db:
            if not controls.supported(db):
                raise Unsupported("This queue runs an older version that has no manual controls.")
            with queue.tx(db):
                self.actions[path](db, data)

    def pause(self, db, data):
        minutes = data.get("minutes")
        if minutes is None:
            controls.pause(db, controls.UNTIL_RESUMED)
        elif type(minutes) is int and 1 <= minutes <= LONGEST_PAUSE:
            controls.pause(db, queue.NOW() + 60 * minutes)
        else:
            raise ValueError(f"Pause for 1 to {LONGEST_PAUSE} minutes")

    def resume(self, db, _):
        controls.resume(db)

    def setting(self, db, data):
        controls.change(db, self.load_policy(), data.get("name"), data.get("value"))

    def job(self, db, data):
        ident = data.get("id")
        if type(ident) is not int:
            raise ValueError("Expected a job number")
        controls.ask(db, ident, data.get("request"))


def describe(db, row, running_keys, now):
    """One queued or running job, without its process identity or command hash."""
    known = row.keys()
    started = row["started"]
    if row["priority"] >= queue.BACKGROUND_PRIORITY:
        place = "background"
    elif started is None:
        joining = row["passed"] or row["check_key"] in running_keys
        place = "joining" if joining else "waiting"
    else:
        place = "override" if row["slot"] == queue.OVERRIDE else "running"
    return {
        "id": row["id"], "owner": row["owner"], "label": row["command"] or row["kind"],
        "place": place, "started": started is not None, "solo": bool(row["solo"]),
        "waited": (now if started is None else started) - row["created"],
        "ran": 0 if started is None else now - started,
        "left": None if started is None else advice.remaining(db, row, now),
        "blocker": row["blocker"] if started is None else None,
        "reserved_mib": row["mb"], "used_mib": row["used"],
        "threads": row["busy_threads"], "disk": row["busy_disk"],
        "steerable": bool("steerable" in known and row["steerable"]),
        "request": row["request"] if "request" in known else None,
    }


def settings(db, policy, supported):
    """Each setting's configured and current value, and the range it accepts."""
    current = controls.effective(db, policy) if supported else policy
    changed = controls.chosen(db) if supported else {}
    return {
        name: {
            "configured": value(policy, name), "current": value(current, name),
            "changed": name in changed and value(policy, name) != value(current, name),
            "available": bool(policy.workers) or name not in controls.SHARED_CPU_SETTINGS,
            "options": [demand.OFF, demand.SHADOW, demand.ON] if name == "packing" else None,
            "highest": None if name == "packing" else controls.highest(name),
        }
        for name in controls.SETTINGS
    }


def value(policy, name):
    return len(policy.masks) if name == "slots" else getattr(policy, name)


class Handler(BaseHTTPRequestHandler):
    dashboard: Dashboard
    token: str
    hosts: frozenset[str]

    def do_GET(self):
        if not self.trusted():
            return
        url = urlsplit(self.path)
        if url.path in FILES:
            name, kind = FILES[url.path]
            content = (STATIC / name).read_bytes()
            self.reply(200, content.replace(TOKEN_PLACE, self.token.encode()), kind)
        elif url.path == "/api/live":
            self.answer(self.dashboard.live)
        elif url.path == "/api/history":
            self.answer(lambda: self.dashboard.history(
                int(parse_qs(url.query).get("hours", ["24"])[0])))
        else:
            self.fail(404, "Not found")

    def do_POST(self):
        if not self.trusted():
            return
        # Only a page this server sent knows the token, so other sites cannot steer the queue.
        given = self.headers.get(TOKEN_HEADER, "")
        if not hmac.compare_digest(given.encode(), self.token.encode()):
            self.fail(403, "Reload the page. The dashboard has restarted.")
        elif self.path not in self.dashboard.actions:
            self.fail(404, "Not found")
        else:
            self.answer(lambda: self.dashboard.act(self.path, self.body()))

    def trusted(self):
        """Refuse a site whose name was pointed at this computer to get past the browser."""
        if self.headers.get("Host") in self.hosts:
            return True
        self.fail(403, "Open the dashboard at its own address.")
        return False

    def body(self):
        size = int(self.headers.get("Content-Length", 0))
        if not 0 < size <= LARGEST_BODY:
            raise ValueError("Expected a small JSON body")
        data = json.loads(self.rfile.read(size))
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object")
        return data

    def answer(self, produce):
        try:
            result = produce()
        except LookupError as exc:
            self.fail(404, exc.args[0])
        except ValueError as exc:
            self.fail(400, str(exc))
        except Unsupported as exc:
            self.fail(409, str(exc))
        except (sqlite3.Error, OSError) as exc:
            self.fail(503, f"The queue did not answer: {exc}")
        else:
            self.send_json(200, {"ok": True} if result is None else result)

    def fail(self, status, message):
        self.send_json(status, {"error": message})

    def send_json(self, status, data):
        self.reply(status, json.dumps(data, allow_nan=False).encode(), "application/json")

    def reply(self, status, content, kind):
        self.send_response(status)
        for name, text in (
            ("Content-Type", kind), ("Content-Length", str(len(content))),
            ("Cache-Control", "no-store"), ("Content-Security-Policy", POLICY),
            ("X-Content-Type-Options", "nosniff"), ("X-Frame-Options", "DENY"),
            ("Referrer-Policy", "no-referrer"),
        ):
            self.send_header(name, text)
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *_):
        pass  # A page that polls would fill the terminal.


class Server(ThreadingHTTPServer):
    # On Windows, address reuse would let a second server silently share the port.
    allow_reuse_address = False
    daemon_threads = True

    def handle_error(self, request, client_address):
        if not isinstance(sys.exception(), ConnectionError):  # A closed tab is not an error.
            super().handle_error(request, client_address)


def create(connect, load_policy, port):
    """Bind a server. Port 0 picks a free one."""
    handler = type("QueueHandler", (Handler,), {
        "dashboard": Dashboard(connect, load_policy), "token": secrets.token_urlsafe(32)})
    server = Server((ADDRESS, port), handler)
    handler.hosts = frozenset(f"{name}:{server.server_port}" for name in (ADDRESS, "localhost"))
    return server


def serve(connect, load_policy, port, *, browser=True):
    try:
        server = create(connect, load_policy, port)
    except OSError as exc:
        raise OSError(f"Port {port} is not available. A dashboard may already be open at "
                      f"http://{ADDRESS}:{port}, or pass --port. ({exc})") from exc
    address = f"http://{ADDRESS}:{server.server_port}"
    print(f"Dashboard: {address}\nPress Ctrl+C to close it. The queue keeps working without it.",
          flush=True)
    if browser:
        webbrowser.open(address)
    with server:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0
