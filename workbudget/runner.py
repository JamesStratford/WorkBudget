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
from functools import partial
from pathlib import Path

from . import advice, controls, results, worker
from .commands import fingerprint, label, tool_name
from .demand import Meter, volume_of
from .queue import (
    BACKGROUND_PRIORITY, INTERRUPTED, OVERRIDE, SHARED, Deferred, QueueTimeout,
    Stopped, admit_in_transaction, complete, keep_place,
    record_unstarted, register_check, report_usage, resume_place, similar_memory, stat, ticket, tx,
    wait,
)
from .windows import (
    birth, busy, cancellation, confine, drive_times, execute, system, timestamp, usage,
)

DEFERRED_EXIT = 75  # EX_TEMPFAIL: nothing ran, and trying again later can work.
TIMEOUT_EXIT = 125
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


def uses_gpu(cmd):
    tool = tool_name(cmd[0])
    if tool.startswith("unrealeditor"):
        return "-nullrhi" not in [arg.casefold() for arg in cmd]
    return tool == "blender" or (tool == "ffmpeg" and any("_nvenc" in arg for arg in cmd))


def explain_not_started(db, ident, policy, blocker, rc, *, queued=True):
    """Return the reason and the caller's options, and how long to keep its place if it queued."""
    situation = advice.Situation(db, ident, policy)
    kept = advice.place_kept(situation) if queued and rc == DEFERRED_EXIT else 0
    lines = [f"NOT STARTED (exit {rc}). Your command did not run and changed nothing."]
    lines += situation.explain(blocker) + situation.options(blocker, kept)
    return lines, kept


def report(lines):
    for line in lines:
        print("[workbudget] " + line, file=sys.stderr, flush=True)


def leave_queue(db, ident, policy, blocker, rc):
    """Tell the caller why its job did not start. Record-keeping cannot change that answer."""
    lines, kept = explain_not_started(db, ident, policy, blocker, rc)
    report(lines)
    try:
        if kept:
            row = db.execute("SELECT * FROM tickets WHERE id=?", (ident,)).fetchone()
            keep_place(db, row["command_key"], row["owner"], row["created"], kept, row["bypassed"])
        record_unstarted(db, ident, rc, "deferred" if rc == DEFERRED_EXIT else "timeout")
    except sqlite3.Error as exc:
        report([f"could not record this wait, so its place may be lost: {exc}"])


def queue_job(db, policy, args):
    """Add this command's ticket. An earlier deferral keeps its place and its full deadline."""
    kind, default = classify(args.command)
    default = getattr(args, "default_memory", None) or default
    solo, override = getattr(args, "solo", False), getattr(args, "override", False)
    queue_timeout = getattr(args, "queue_timeout", None) or policy.queue_timeout
    command_key, command = fingerprint(args.command, Path.cwd()), label(args.command)
    now = time.time()
    created, bypassed = (now, 0) if override else resume_place(db, command_key, args.owner)
    return ticket(
        db, args.kind or kind, args.owner, 1 if args.blocking else 2,
        args.memory or max(default, similar_memory(db, command)), args.drives,
        solo=solo, queue_timeout=queue_timeout + round(now - created), created=created,
        command=command, command_key=command_key,
        gpu=getattr(args, "gpu", False) or uses_gpu(args.command),
        claimed=args.memory is not None, bypassed=bypassed, volume=volume_of(Path.cwd()),
        steerable=True,
    )


class Preview(Exception):
    """Roll back a trial admission."""


def check(db, policy, args):
    """Say whether a command could start now, without queueing or starting it."""
    before = system()
    time.sleep(0.5)
    cpu = busy(before)
    rc = 0
    lines = ["CAN START NOW."]
    try:
        with tx(db):
            ident = queue_job(db, policy, args)
            slot, blocker = admit_in_transaction(db, ident, cpu, policy)
            if slot is None:
                rc = DEFERRED_EXIT
                lines, _ = explain_not_started(db, ident, policy, blocker, rc, queued=False)
            raise Preview
    except Preview:
        pass
    report(lines)  # Every launcher would wait on a blocked terminal inside the transaction.
    return rc


def refuse_override(seconds):
    """An override skips the queue's own rules, but not a pause that a person asked for."""
    ends = "when the user resumes the queue" if seconds == controls.UNTIL_RESUMED else (
        f"in about {advice.duration(seconds)}")
    report([
        f"NOT STARTED (exit {DEFERRED_EXIT}). Your command did not run and changed nothing.",
        f"Blocked by: {controls.PAUSED}. --override does not skip it.",
        f"Expected start: {ends}. Run the same command again then.",
    ])
    return DEFERRED_EXIT


def obey_stop(db, ident, meter):
    """Measure a running job as before, and end it once someone asks from the dashboard."""
    def sampled(sample):
        meter(sample)
        try:
            stopping = controls.asked_to_stop(db, ident)
        except sqlite3.Error:
            return  # The next sample asks again.
        if stopping:
            raise Stopped("Stopped from the dashboard while running.", ident)
    return sampled


def leave_stopped(db, ident, *, started):
    """Tell the caller that a person ended its job, so an agent does not simply start it again."""
    effect = "It may have left partial output." if started else (
        "Your command did not run and changed nothing.")
    report([f"STOPPED by the user from the dashboard (exit {INTERRUPTED}). {effect}",
            "Do not run it again unless the user asks."])
    if not started:
        try:
            record_unstarted(db, ident, INTERRUPTED, "stopped")
        except sqlite3.Error as error:
            report([f"could not record this wait: {error}"])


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
    cmd, timeout = args.command, args.timeout
    solo = getattr(args, "solo", False)
    override = getattr(args, "override", False)
    if os.environ.get("WORKBUDGET_ACTIVE"):
        if solo or override:
            raise ValueError("Use --solo or --override on the outer job. Nested jobs share its slot.")
        with confine() as job:
            return run(cmd, int(os.environ["WORKBUDGET_ACTIVE"]), timeout, job=job)
    pause_left = controls.pause_end(db) - time.time()
    if override and pause_left > 0:
        return refuse_override(pause_left)
    # Asking for a deadline or for exclusive use is already a decision to wait.
    patient = solo or getattr(args, "wait", False) or getattr(args, "queue_timeout", None)
    if override:
        print(f"[workbudget] WARNING --override: {OVERRIDE_WARNING}", file=sys.stderr, flush=True)
    key = None if override else join_key(cmd, timeout)
    with tx(db):
        ident = queue_job(db, policy, args)
        if override:
            # Publish the running ticket atomically. Other launchers still see
            # its resource use, and normal completion and crash recovery apply.
            db.execute("UPDATE tickets SET started=created,slot=? WHERE id=?", (OVERRIDE, ident))
        elif key:
            register_check(db, key, ident)
    metrics = (0, 0, 0, 0)
    finished = None
    slot = None
    rc = 1
    try:
        limit = controls.effective(db, policy).patience
        patience = None if patient else advice.Patience(db, ident, policy, limit)
        slot = OVERRIDE if override else wait(db, ident, policy, on_blocked=patience)
        if slot == SHARED:
            print("[workbudget] identical concurrent verification passed", file=sys.stderr)
            rc = 0
            return rc
        mask, threads = policy.mask(slot), policy.threads(slot)
        place = "override" if override else (
            "started from the dashboard" if slot == OVERRIDE else f"slot {slot}")
        if solo:
            print("[workbudget] solo: Windows manages memory. Paging may slow the PC.",
                  file=sys.stderr, flush=True)
        print(
            f"[workbudget] {place}, {args.kind or classify(cmd)[0]}, {threads} threads",
            file=sys.stderr,
            flush=True,
        )
        with confine(mask) as job:
            job.on_sample = obey_stop(db, ident, Meter(
                partial(report_usage, db, ident), volume_of(Path.cwd()), drive_times))
            try:
                rc = run(cmd, threads, timeout, job=job)
            finally:
                finished = job.finished or timestamp()
                metrics = usage(job.handle)
        return rc
    except Deferred as exc:
        rc = DEFERRED_EXIT
        leave_queue(db, ident, policy, exc, rc)
        return rc
    except QueueTimeout as exc:
        rc = TIMEOUT_EXIT
        leave_queue(db, ident, policy, exc, rc)
        raise
    except Stopped:
        rc = INTERRUPTED
        leave_stopped(db, ident, started=slot is not None)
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
            or row["priority"] != BACKGROUND_PRIORITY
        ):
            return 2
        db.execute(
            "UPDATE tickets SET pid=?,born=? WHERE id=?", (os.getpid(), birth(os.getpid()), ident)
        )
    metrics = (0, 0, 0, 0)
    rc = 1
    try:
        if name not in tasks:
            raise ValueError("Task configuration changed after admission")
        task = tasks[name]
        if task.solo != bool(row["solo"]):
            raise ValueError("Task solo setting changed after admission")
        mask = policy.mask(row["slot"])
        with cancellation(token) as event, confine(mask, True, cancel=event) as job:
            job.on_sample = Meter(partial(report_usage, db, ident), volume_of(task.cwd), drive_times)
            try:
                rc = run(task.command, policy.threads(row["slot"]), 2700, job=job, cwd=task.cwd)
            finally:
                metrics = usage(job.handle)
        return rc
    except KeyboardInterrupt:
        rc = 130
        raise
    finally:
        account(db, ident, rc, metrics, pending=pending, tasks=tasks, started=row["started"])
