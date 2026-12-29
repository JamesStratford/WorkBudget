"""Foreground jobs and named tasks run as the caller, under a Windows Job Object."""

import hashlib
import json
import os
import shutil
import subprocess as sp
import sys
from pathlib import Path

from . import worker
from .queue import SHARED, complete, register_check, stat, ticket, tx, wait
from .windows import birth, confine, usage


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


def run(command, threads, timeout, cwd=None, background=False):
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
        return sp.run(
            cmd, env=env, cwd=cwd, timeout=timeout, stdin=sp.DEVNULL if background else None
        ).returncode
    except sp.TimeoutExpired:
        print("[workbudget] job exceeded time limit", file=sys.stderr)
        return 124
    except FileNotFoundError as exc:
        print(f"[workbudget] {exc}: {cmd[0]}", file=sys.stderr)
        return 127


def classify(cmd):
    tool = Path(cmd[0]).stem.casefold()
    if tool == "blender":
        return "blender", 4096
    if tool in ("ffmpeg", "shadercompiler"):
        return "bulk", 2048
    if "test" in cmd[:4] or tool in ("pytest", "vstest.console"):
        return "tests", 1536
    return "build", 1536


def foreground(db, policy, args):
    owner, cmd, timeout = args.owner, args.command, args.timeout
    if os.environ.get("WORKBUDGET_ACTIVE"):
        confine()
        return run(cmd, int(os.environ["WORKBUDGET_ACTIVE"]), timeout)
    kind, mb = classify(cmd)
    key = join_key(cmd, timeout)
    with tx(db):
        ident = ticket(
            db, args.kind or kind, owner, 1 if args.blocking else 2, args.memory or mb, args.drives
        )
        if key:
            register_check(db, key, ident)
    job = None
    rc = 1
    try:
        slot = wait(db, ident, policy)
        if slot == SHARED:
            print("[workbudget] identical concurrent verification passed", file=sys.stderr)
            rc = 0
            return rc
        mask = policy.masks[slot]
        job = confine(mask, False)
        print(
            f"[workbudget] slot {slot}, {args.kind or kind}, {mask.bit_count()} threads",
            file=sys.stderr,
            flush=True,
        )
        rc = run(cmd, mask.bit_count(), timeout)
        return rc
    except KeyboardInterrupt:
        rc = 130
        raise
    finally:
        complete(db, ident, rc, usage(job) if job else (0, 0, 0, 0))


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
    job = None
    rc = 1
    try:
        task = tasks[name]
        mask = policy.masks[row["slot"]]
        job = confine(mask, True)
        rc = run(task.command, mask.bit_count(), 2700, cwd=task.cwd, background=True)
        return rc
    except KeyboardInterrupt:
        rc = 130
        raise
    finally:
        metrics = usage(job) if job else (0, 0, 0, 0)
        worker.finish(db, tasks, pending, rc, ident=ident, metrics=metrics)
