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

from . import worker
from .queue import SHARED, complete, register_check, stat, ticket, tx, wait
from .windows import birth, confine, execute, timestamp, usage


def join_key(cmd, timeout):
    # Only read-only verification with an explicit fingerprint can share a successful result.
    supplied = os.getenv("WORKBUDGET_CHECK_KEY", "")
    if not supplied or len(supplied) != 64 or any(c not in "0123456789abcdef" for c in supplied):
        return ""
    if [Path(cmd[0]).stem.lower(), *cmd[1:2]] != ["dotnet", "test"]:
        return ""
    data = [
        timeout,
        supplied,
        str(Path.cwd()),
        sys.executable,
        shutil.which(cmd[0]),
        cmd,
        sorted(os.environ.items()),
    ]
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def run(command, threads, timeout, *, job, cwd=None):
    env = dict(
        os.environ,
        WORKBUDGET_ACTIVE=str(threads),
        UseSharedCompilation="false",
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


def classify(cmd):
    tool = re.sub(r"\.(exe|cmd|bat|com)$", "", Path(cmd[0]).name.casefold())
    if tool == "blender":
        return "blender", 4096
    if tool in ("ffmpeg", "shadercompiler"):
        return "bulk", 2048
    if tool in ("pytest", "py.test", "vstest.console"):
        return "tests", 1536
    if re.fullmatch(r"py(?:thonw?)?(?:\d+(?:\.\d+)*)?", tool):
        for index, arg in enumerate(cmd[1:], 1):
            if arg == "-m":
                if index + 1 < len(cmd) and cmd[index + 1] in ("pytest", "unittest"):
                    return "tests", 1536
                break
            if arg in ("-c", "--", "-") or not arg.startswith("-"):
                break
    elif "test" in cmd[1:4]:
        return "tests", 1536
    return "build", 1536


def account(db, record, *args, **kwargs):
    """Retry transient writer contention without changing a finished command's result."""
    ended = time.time()
    try:
        original = db.execute("PRAGMA busy_timeout").fetchone()[0]
        try:
            db.execute(f"PRAGMA busy_timeout={min(original, 1000)}")
            for attempt in range(3):
                try:
                    record(db, *args, ended=ended, **kwargs)
                    return
                except sqlite3.OperationalError as exc:
                    if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY or attempt == 2:
                        raise
                    time.sleep(0.05 * (attempt + 1))
        finally:
            db.execute(f"PRAGMA busy_timeout={original}")
    except sqlite3.Error as exc:
        print(f"[workbudget] accounting failed: {exc}", file=sys.stderr)


def foreground(db, policy, args):
    owner, cmd, timeout = args.owner, args.command, args.timeout
    if os.environ.get("WORKBUDGET_ACTIVE"):
        with confine() as job:
            return run(cmd, int(os.environ["WORKBUDGET_ACTIVE"]), timeout, job=job)
    kind, mb = classify(cmd)
    key = join_key(cmd, timeout)
    with tx(db):
        ident = ticket(
            db, args.kind or kind, owner, 1 if args.blocking else 2, args.memory or mb, args.drives
        )
        if key:
            register_check(db, key, ident)
    metrics = (0, 0, 0, 0)
    finished = None
    rc = 1
    try:
        slot = wait(db, ident, policy)
        if slot == SHARED:
            print("[workbudget] identical concurrent verification passed", file=sys.stderr)
            rc = 0
            return rc
        mask = policy.masks[slot]
        print(
            f"[workbudget] slot {slot}, {args.kind or kind}, {mask.bit_count()} threads",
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
        account(db, complete, ident, rc, metrics, finished=finished)


def named(db, policy, name, tasks, ident, seq):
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
        task = tasks[name]
        mask = policy.masks[row["slot"]]
        with confine(mask, True) as job:
            try:
                rc = run(task.command, mask.bit_count(), 2700, job=job, cwd=task.cwd)
            finally:
                metrics = usage(job.handle)
        return rc
    except KeyboardInterrupt:
        rc = 130
        raise
    finally:
        account(db, worker.finish, tasks, pending, rc, ident=ident, metrics=metrics)
