"""Command line for the local, per-user queue."""

import argparse
import ctypes
import os
import sqlite3
import sys
import time
from contextlib import closing

from . import config, queue, runner, worker

DASHBOARD_PORT = 8765


def parser():
    cli = argparse.ArgumentParser(prog="workbudget", description=__doc__)
    commands = cli.add_subparsers(required=True, dest="action")
    run = commands.add_parser(
        "run", help="run a command, or exit 75 with advice if it would wait too long",
        allow_abbrev=False,
    )
    add_job_options(run)
    mode = run.add_mutually_exclusive_group()
    mode.add_argument("--solo", action="store_true",
                      help="run alone and let Windows manage memory, including paging")
    mode.add_argument("--override", action="store_true", help=runner.OVERRIDE_WARNING)
    run.add_argument("--wait", action="store_true",
                     help="stay in the queue until the job starts or its queue timeout passes")
    run.add_argument("--queue-timeout", type=int,
                     help="maximum admission wait in seconds, implies --wait")
    run.add_argument("--timeout", type=int, default=2700, help="execution limit in seconds")
    check = commands.add_parser(
        "check", help="say whether a command could start now, and what to do if not",
        allow_abbrev=False,
    )
    add_job_options(check)
    for command in (run, check):
        command.add_argument("owner", help="label shown in status")
        command.add_argument("command", nargs=argparse.REMAINDER, help="executable and arguments")
    commands.add_parser("cloud", help="run scripts on rented machines within a spending cap")
    status = commands.add_parser("status", help="show capacity, queue and recent work")
    status.add_argument("--watch", action="store_true", help="refresh every five seconds")
    dashboard = commands.add_parser(
        "dashboard", help="open analytics and manual controls in a browser")
    dashboard.add_argument("--port", type=int, default=DASHBOARD_PORT)
    dashboard.add_argument("--no-browser", action="store_true", help="only print the address")
    enqueue = commands.add_parser("enqueue", help="queue a named task from config.toml")
    enqueue.add_argument("name")
    commands.add_parser("drain", help="process named tasks until the inbox is empty")
    cancel = commands.add_parser(
        "forget", help="remove a pending named task while the worker is idle"
    )
    cancel.add_argument("name")
    return cli


def add_job_options(command):
    command.add_argument("--kind", help="workload name for exclusivity")
    command.add_argument("--memory", type=int, help="estimated peak memory in MiB")
    command.add_argument("--drives", default="", help="drive letters to reserve, e.g. CD")
    command.add_argument("--gpu", action="store_true", help="take turns with other GPU jobs")
    command.add_argument("--blocking", action="store_true", help="prioritise an urgent job")


def main():
    # sys.exit expects a signed C int. Keep the original DWORD in history.
    return ctypes.c_int32(_main()).value


def _main():
    try:
        if sys.argv[1:2] == ["cloud"]:
            # Rented machines need none of the local queue, so nothing of it is opened.
            from .cloud.command import main as cloud

            return cloud(sys.argv[2:])
        if len(sys.argv) in (5, 6) and sys.argv[1] == "_task":
            root = config.home()
            policy, tasks = config.load(root)
            name = sys.argv[2]
            with closing(queue.connect(root)) as db:
                token = sys.argv[5] if len(sys.argv) == 6 else None
                return runner.named(
                    db, policy, name, tasks, int(sys.argv[3]), int(sys.argv[4]), token
                )
        cli = parser()
        args = cli.parse_args()
        if args.action in ("run", "check"):
            if not args.command:
                cli.error(f"{args.action} requires a command after the owner")
            if args.kind is not None:
                config.label(args.kind)
            if args.memory is not None:
                config.number(args.memory, "memory")
            if args.action == "run":
                if args.queue_timeout is not None:
                    config.number(args.queue_timeout, "queue-timeout")
                # Windows waits take a DWORD in milliseconds. 0xFFFFFFFF means infinite.
                config.number(args.timeout, "timeout", high=0xFFFFFFFE // 1000)
            args.drives = config.drives(args.drives)
        if args.action == "dashboard":
            config.number(args.port, "port", 1, 65535)
        root = config.home()
        policy, tasks = config.load(root)
        with closing(queue.connect(root)) as db:
            if args.action == "run":
                return runner.foreground(db, policy, args)
            if args.action == "check":
                return runner.check(db, policy, args)
            if args.action == "status":
                if hasattr(sys.stdout, "reconfigure"):
                    sys.stdout.reconfigure(errors="backslashreplace")
                print(f"Queue: {root}")
                while True:
                    queue.status(db, policy)
                    if not args.watch:
                        return 0
                    time.sleep(5)
            if args.action == "dashboard":
                from . import web  # Loading a server would slow every other command.
                return web.serve(
                    lambda: queue.connect(root), lambda: config.load(root)[0], args.port,
                    browser=not args.no_browser,
                )
            if args.action == "enqueue":
                task = tasks.get(args.name)
                if task and not task.solo:
                    estimate = max(task.memory_mib, queue.peak_estimate(db, task.kind))
                    queue.check_memory(estimate, policy, background=True)
                worker.enqueue(db, tasks, args.name)
                print(f"Queued {args.name}. Run 'workbudget drain' to process pending tasks.")
                return 0
            if os.getenv("WORKBUDGET_ACTIVE"):
                raise ValueError("Cannot manage the worker from inside a scheduled job")
            if args.action == "forget":
                with queue.tx(db):
                    pid = int(queue.stat(db, "worker"))
                    if pid and queue.birth(pid) in (-1, queue.stat(db, "born")):
                        raise ValueError("Stop the worker before removing tasks")
                    if not db.execute("SELECT 1 FROM inbox WHERE name=?", (args.name,)).fetchone():
                        raise ValueError("No pending task with that name")
                    # Recovery itself can successfully complete the requested generation.
                    worker.recover(db)
                    if db.execute(
                        "SELECT 1 FROM tickets WHERE priority=3 AND owner=?", (args.name,)
                    ).fetchone():
                        raise ValueError("Wait for the running task before removing it")
                    db.execute("DELETE FROM inbox WHERE name=?", (args.name,))
                    db.execute("DELETE FROM dependencies WHERE task=?", (args.name,))
                    # A resubmitted prerequisite starts counting from one again.
                    db.execute(
                        "UPDATE dependencies SET required=1 WHERE prerequisite=? AND required>0",
                        (args.name,),
                    )
                    db.execute("DELETE FROM stats WHERE k=?", ("waiting:" + args.name,))
                return 0
            return worker.serve(db, policy, tasks)
    except KeyboardInterrupt:
        return 130
    except queue.QueueTimeout as exc:
        print(f"workbudget: {exc}", file=sys.stderr)
        return 125
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        print(f"workbudget: {exc}", file=sys.stderr)
        return 1
