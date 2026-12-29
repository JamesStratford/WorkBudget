"""Foreground jobs and named tasks run as the caller, under a Windows Job Object."""

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess as sp
import sys
import time
from pathlib import Path

from . import results, worker
from .queue import OVERRIDE, SHARED, complete, register_check, stat, ticket, tx, wait
from .windows import birth, cancellation, confine, execute, timestamp, usage

OVERRIDE_WARNING = (
    "Start immediately alongside other jobs, even solo jobs. "
    "This may disrupt other agents' work and reduce workstation capacity."
)


def join_key(cmd, timeout):
    # Only read-only verification with an explicit fingerprint can share a successful result.
    supplied = os.getenv("WORKBUDGET_CHECK_KEY", "")
    if not supplied or len(supplied) != 64 or any(c not in "0123456789abcdef" for c in supplied):
        return ""
    if Path(cmd[0]).name.casefold() not in ("dotnet", "dotnet.exe") or cmd[1:2] != ["test"]:
        return ""
    executable = shutil.which(cmd[0])
    if executable and Path(executable).suffix.casefold() != ".exe":
        return ""
    data = [
        timeout,
        supplied,
        str(Path.cwd()),
        sys.executable,
        executable,
        cmd,
        sorted(os.environ.items()),
    ]
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def run(command, threads, timeout, *, job, cwd=None):
    env = dict(
        os.environ,
        WORKBUDGET_ACTIVE=str(threads),
        USESHAREDCOMPILATION="false",
        MSBUILDDISABLENODEREUSE="1",
        DOTNET_PROCESSOR_COUNT=str(threads),
        OMP_NUM_THREADS=str(threads),
    )
    cmd = [shutil.which(command[0]) or command[0], *command[1:]]
    try:
        # The dispatcher already launches named tasks with stdin closed.
        return execute(job, cmd, env, cwd, timeout)
    except sp.TimeoutExpired:
        print("[workbudget] job exceeded time limit", file=sys.stderr)
        return 124
    except FileNotFoundError as exc:
        print(f"[workbudget] {exc}: {cmd[0]}", file=sys.stderr)
        return 127


def tool_name(executable):
    return re.sub(r"\.(exe|cmd|bat|com)$", "", Path(executable).name.casefold())


def python_test(args):
    options = iter(args)
    for arg in options:
        if arg in ("-X", "-W", "--check-hash-based-pycs"):
            next(options, None)
        elif arg.startswith("-m"):
            return (arg[2:] or next(options, None)) in ("pytest", "unittest")
        elif arg.startswith("-c") or arg in ("--", "-") or not arg.startswith("-"):
            break
    return False


def unwrap_uv(args):
    options = iter(args)
    for arg in options:
        if arg == "--":
            return list(options)
        if arg in ("--python", "-p", "--project", "--directory", "--with", "--group", "--extra"):
            next(options, None)
        elif not arg.startswith("-"):
            return [arg, *options]
        elif arg in ("-m", "--module"):
            return ["python", "-m", *options]
    return []


def classify(cmd):
    tool, args = tool_name(cmd[0]), cmd[1:]
    if tool == "uv" and args[:1] == ["run"]:
        inner = unwrap_uv(args[1:])
        if inner:
            tool, args = tool_name(inner[0]), inner[1:]
    if tool == "blender":
        return "blender", 4096
    if tool in ("ffmpeg", "shadercompiler"):
        return "bulk", 2048
    if tool in ("pytest", "py.test", "vstest.console"):
        return "tests", 1536
    if re.fullmatch(r"py(?:thonw?)?(?:\d+(?:\.\d+)*)?", tool) and python_test(args):
        return "tests", 1536
    if tool in ("npm", "pnpm", "yarn", "bun") and args and args[0] in ("run", "run-script"):
        args = args[1:]
    if args[:1] == ["test"] and tool in (
        "cargo", "go", "dotnet", "npm", "pnpm", "yarn", "bun", "deno", "mvn", "gradle",
        "gradlew", "make",
    ):
        return "tests", 1536
    return "build", 1536


def account(db, ident, rc, metrics, *, finished=None, pending=None, tasks=None, started=None):
    """Retry transient writer contention without changing a finished command's result."""
    ended = time.time()
    try:
        original = db.execute("PRAGMA busy_timeout").fetchone()[0]
        try:
            db.execute(f"PRAGMA busy_timeout={min(original, 1000)}")
            for attempt in range(3):
                try:
                    if pending is None:
                        complete(db, ident, rc, metrics, finished=finished, ended=ended)
                    else:
                        worker.finish(
                            db, tasks, pending, rc, ident=ident, metrics=metrics, ended=ended
                        )
                    return
                except sqlite3.OperationalError as exc:
                    if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY or attempt == 2:
                        raise
                    time.sleep(0.05 * (attempt + 1))
        finally:
            db.execute(f"PRAGMA busy_timeout={original}")
    except sqlite3.Error as exc:
        print(f"[workbudget] accounting failed: {exc}", file=sys.stderr)
    try:
        seq = delay = 0
        if pending is None:
            row = db.execute("SELECT started FROM tickets WHERE id=?", (ident,)).fetchone()
            if not row or row["started"] is None:
                return  # A cancelled waiter or a follower never ran a command.
            started = row["started"]
        else:
            seq = pending["seq"]
            task = tasks.get(pending["name"])
            if task:
                delay = max(task.cooldown, task.delay)
        results.save(db, ident, started, seq, results.Result(rc, metrics, ended, delay))
    except (sqlite3.Error, OSError, ValueError) as exc:
        print(f"[workbudget] could not save pending result: {exc}", file=sys.stderr)


def foreground(db, policy, args):
    owner, cmd, timeout = args.owner, args.command, args.timeout
    solo = getattr(args, "solo", False)
    override = getattr(args, "override", False)
    queue_timeout = getattr(args, "queue_timeout", None) or policy.queue_timeout
    if os.environ.get("WORKBUDGET_ACTIVE"):
        if solo or override:
            raise ValueError("Use --solo or --override on the outer job. Nested jobs share its slot.")
        with confine() as job:
            return run(cmd, int(os.environ["WORKBUDGET_ACTIVE"]), timeout, job=job)
    kind, mb = classify(cmd)
    if override:
        print(f"[workbudget] WARNING --override: {OVERRIDE_WARNING}", file=sys.stderr, flush=True)
    key = None if override else join_key(cmd, timeout)
    with tx(db):
        ident = ticket(
            db, args.kind or kind, owner, 1 if args.blocking else 2, args.memory or mb, args.drives,
            solo=solo, queue_timeout=queue_timeout,
        )
        if override:
            # Publish the running ticket atomically. Other launchers still see
            # its resource use, and normal completion and crash recovery apply.
            db.execute("UPDATE tickets SET started=created,slot=? WHERE id=?", (OVERRIDE, ident))
        elif key:
            register_check(db, key, ident)
    metrics = (0, 0, 0, 0)
    finished = None
    rc = 1
    try:
        slot = OVERRIDE if override else wait(db, ident, policy)
        if slot == SHARED:
            print("[workbudget] identical concurrent verification passed", file=sys.stderr)
            rc = 0
            return rc
        if override:
            mask = policy.spare_mask or policy.masks[-1]
            label = "override"
        else:
            mask = policy.mask(slot)
            label = f"slot {slot}"
        if solo:
            print("[workbudget] solo: Windows manages memory. Paging may slow the PC.",
                  file=sys.stderr, flush=True)
        print(
            f"[workbudget] {label}, {args.kind or kind}, {mask.bit_count()} threads",
            file=sys.stderr,
            flush=True,
        )
        with confine(mask) as job:
            try:
                rc = run(cmd, mask.bit_count(), timeout, job=job)
            finally:
                finished = job.finished or timestamp()
                metrics = usage(job.handle)
        return rc
    except KeyboardInterrupt:
        rc = 130
        raise
    finally:
        account(db, ident, rc, metrics, finished=finished)


def named(db, policy, name, tasks, ident, seq, token=None):
    # A Windows venv can insert a redirector between the worker and this interpreter.
    # Check the registered process and creation time, then claim the ticket atomically.
    with tx(db):
        row = db.execute("SELECT * FROM tickets WHERE id=?", (ident,)).fetchone()
        pending = db.execute(
            """SELECT i.name,a.seq,i.failures FROM attempts a JOIN inbox i ON i.name=a.owner
               WHERE a.id=? AND a.owner=? AND a.seq=? AND i.seq>=a.seq""",
            (ident, name, seq),
        ).fetchone()
        if (
            not row
            or not pending
            or row["pid"] != stat(db, "worker")
            or row["born"] != birth(row["pid"])
            or row["owner"] != name
            or row["started"] is None
            or row["priority"] != 3
        ):
            return 2
        db.execute(
            "UPDATE tickets SET pid=?,born=? WHERE id=?", (os.getpid(), birth(os.getpid()), ident)
        )
    metrics = (0, 0, 0, 0)
    rc = 1
    try:
        if name not in tasks or row["slot"] >= len(policy.masks):
            raise ValueError("Task or slot configuration changed after admission")
        task = tasks[name]
        if task.solo != bool(row["solo"]):
            raise ValueError("Task solo setting changed after admission")
        mask = policy.masks[row["slot"]]
        with cancellation(token) as event, confine(mask, True, cancel=event) as job:
            try:
                rc = run(task.command, mask.bit_count(), 2700, job=job, cwd=task.cwd)
            finally:
                metrics = usage(job.handle)
        return rc
    except KeyboardInterrupt:
        rc = 130
        raise
    finally:
        account(db, ident, rc, metrics, pending=pending, tasks=tasks, started=row["started"])
