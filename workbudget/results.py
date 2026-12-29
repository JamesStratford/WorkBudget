"""Preserve completed work when the queue writer remains unavailable."""

import json
import math
import sys
from typing import NamedTuple


class Result(NamedTuple):
    rc: int
    metrics: tuple
    ended: float
    delay: int


def save(db, ident, started, seq, result):
    # A ticket id is unique within the profile. Also bind to admission time
    # and generation so a leftover file cannot complete a recreated queue.
    path = db.root / f".workbudget-{ident}.json"
    data = json.dumps([ident, started, seq, result], allow_nan=False)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(data, encoding="ascii")
    temporary.replace(path)


def read(db, row, seq=0):
    """Only called once the launcher has exited. Consume after SQLite commits."""
    path = db.root / f".workbudget-{row['id']}.json"
    try:
        with path.open("rb") as stream:
            data = stream.read(1024)
    except FileNotFoundError:
        return None
    db.consumed.add(path)
    try:
        if len(data) == 1024:
            raise ValueError("oversized result")
        ident, started, generation, payload = json.loads(data.decode("ascii"))
        rc, metrics, ended, delay = payload
        peak, cpu, reads, writes = metrics
        if (
            type(ident) is not int or type(generation) is not int or type(started) is not float
            or (ident, started, generation) != (row["id"], row["started"], seq)
            or type(rc) is not int or not 0 <= rc <= 0xFFFFFFFF
            or any(type(n) is not int or not 0 <= n < 2**63 for n in (peak, reads, writes, delay))
            or any(type(n) not in (float, int) or not math.isfinite(n) or not 0 <= n < 2**63
                   for n in (cpu, ended))
        ):
            raise ValueError("invalid result")
        return Result(rc, tuple(metrics), ended, delay)
    except (ValueError, TypeError, OverflowError, RecursionError):
        print(f"[workbudget] ignoring invalid result for ticket {row['id']}", file=sys.stderr)
        return None
