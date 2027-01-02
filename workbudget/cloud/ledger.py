"""The spending record that every sender on this computer shares.

A job's worst case is held before it is rented, and replaced by its real cost afterwards.
verification/spending proves that the cap then survives any sequence of jobs. Amounts are
whole millionths of a dollar.
"""

import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime

MICRO = 1_000_000

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    number INTEGER PRIMARY KEY,
    token TEXT NOT NULL UNIQUE,
    month TEXT NOT NULL,
    batch TEXT NOT NULL,
    part INTEGER NOT NULL,
    machine TEXT NOT NULL,
    rate INTEGER NOT NULL,
    held INTEGER NOT NULL,
    paid INTEGER,
    outcome TEXT,
    attempt INTEGER NOT NULL DEFAULT 0,
    launched REAL,
    remote_id TEXT,
    created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS outside (
    remote_id TEXT PRIMARY KEY,
    month TEXT NOT NULL,
    cost INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS batches (
    batch TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    order_json TEXT NOT NULL,
    created REAL NOT NULL,
    followed REAL NOT NULL DEFAULT 0,
    follower TEXT,
    stopped INTEGER NOT NULL DEFAULT 0,
    done INTEGER NOT NULL DEFAULT 0
);
"""


class OverCap(Exception):
    """The jobs asked for could cost more than what is left."""

    def __init__(self, asked, left, cap):
        super().__init__(
            f"these jobs could cost up to {dollars(asked)}, and {dollars(left)} is left of the "
            f"{dollars(cap)} monthly cap"
        )
        self.asked, self.left, self.cap = asked, left, cap


@dataclass(frozen=True)
class Hold:
    """The most one job may cost: its machine's rate for every minute it could run."""

    token: str
    batch: str
    part: int
    machine: str
    rate: int
    minutes: int

    @property
    def amount(self):
        return self.rate * self.minutes


@dataclass(frozen=True)
class Totals:
    cap: int
    paid: int
    held: int
    outside: int

    @property
    def left(self):
        return max(0, self.cap - self.paid - self.held - self.outside)


def dollars(amount):
    if 0 < amount < MICRO // 100:
        return "under 1 cent"
    return f"${amount / MICRO:.2f}"


def allows(cap, committed, amount):
    return amount + committed <= cap


def month_of(moment):
    return datetime.fromtimestamp(moment, UTC).strftime("%Y-%m")


class Ledger:
    def __init__(self, path, cap, now=time.time):
        self.cap, self.now = cap, now
        self.db = sqlite3.connect(path, timeout=30, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    @contextmanager
    def writing(self):
        """Take the write lock first, so no other sender can hold between our read and write."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    def totals(self):
        month = month_of(self.now())
        paid, held = self.db.execute(
            "SELECT COALESCE(SUM(paid), 0), COALESCE(SUM(held) FILTER (WHERE paid IS NULL), 0) "
            "FROM jobs WHERE month = ?", (month,)
        ).fetchone()
        (outside,) = self.db.execute(
            "SELECT COALESCE(SUM(cost), 0) FROM outside WHERE month = ?", (month,)
        ).fetchone()
        return Totals(self.cap, paid, held, outside)

    def open_batch(self, batch, owner, order_json, holds):
        """Record a batch with the worst case of every job held, or nothing at all."""
        with self.writing():
            self._hold(holds)
            self.db.execute(
                "INSERT INTO batches (batch, owner, order_json, created) VALUES (?, ?, ?, ?)",
                (batch, owner, order_json, self.now()),
            )

    def hold(self, holds):
        """Hold the worst case of every job, or of none of them."""
        with self.writing():
            self._hold(holds)

    def _hold(self, holds):
        totals, asked = self.totals(), sum(hold.amount for hold in holds)
        if not allows(self.cap, totals.paid + totals.held + totals.outside, asked):
            raise OverCap(asked, totals.left, self.cap)
        moment = self.now()
        self.db.executemany(
            "INSERT INTO jobs (token, month, batch, part, machine, rate, held, created) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [(h.token, month_of(moment), h.batch, h.part, h.machine, h.rate, h.amount, moment)
             for h in holds],
        )

    def begin_attempt(self, job, attempt):
        """Record a launch before asking for it. False means the hold is gone, so do not launch."""
        return self._change(job, "attempt = ?, launched = ?, remote_id = NULL",
                            (attempt, self.now()))

    def take_back_launch(self, job):
        """The service turned the launch away for now, so nothing is running."""
        return self._change(job, "launched = NULL", ())

    def confirm_launch(self, job, remote_id):
        return self._change(job, "remote_id = ?", (remote_id,))

    def settle(self, job, cost, outcome):
        """Replace a hold by the real cost. A job that is already paid stays as it is."""
        return self._change(job, "paid = ?, outcome = ?", (cost, outcome))

    def _change(self, job, assignments, values):
        """Change an unpaid job, unless another process moved it on since `job` was read.

        A computer that wakes from sleep may hold a stale copy: its hold may have been given
        back, or the job may already be trying its next machine.
        """
        changed = self.db.execute(
            f"UPDATE jobs SET {assignments} "
            "WHERE token = ? AND paid IS NULL AND attempt = ? AND launched IS ?",
            (*values, job["token"], job["attempt"], job["launched"]),
        )
        return changed.rowcount == 1

    def note_outside(self, remote_id, started, cost):
        """Count a job that was started without this ledger, such as from the website."""
        self.db.execute(
            "INSERT INTO outside VALUES (?, ?, ?) "
            "ON CONFLICT (remote_id) DO UPDATE SET cost = excluded.cost",
            (remote_id, month_of(started), cost),
        )

    def job(self, token):
        return self.db.execute("SELECT * FROM jobs WHERE token = ?", (token,)).fetchone()

    def unsettled(self):
        return self.db.execute("SELECT * FROM jobs WHERE paid IS NULL ORDER BY number").fetchall()

    def abandoned(self, patience):
        """Unpaid jobs of batches that no process has been moving along lately."""
        return self.db.execute(
            "SELECT jobs.* FROM jobs LEFT JOIN batches USING (batch) "
            "WHERE paid IS NULL AND COALESCE(MAX(followed, batches.created), 0) < ? "
            "ORDER BY number", (self.now() - patience,)
        ).fetchall()

    def jobs_of(self, batch):
        return self.db.execute(
            "SELECT * FROM jobs WHERE batch = ? ORDER BY number", (batch,)
        ).fetchall()

    def batch(self, batch):
        return self.db.execute("SELECT * FROM batches WHERE batch = ?", (batch,)).fetchone()

    def open_batches(self):
        return self.db.execute("SELECT * FROM batches WHERE done = 0 ORDER BY created").fetchall()

    def follow(self, batch, follower, patience):
        """Claim a batch, or keep the claim. Only one process may move its jobs along."""
        changed = self.db.execute(
            "UPDATE batches SET follower = ?, followed = ? "
            "WHERE batch = ? AND (follower IS NULL OR follower = ? OR followed < ?)",
            (follower, self.now(), batch, follower, self.now() - patience),
        )
        return changed.rowcount == 1

    def stop_batch(self, batch):
        self.db.execute("UPDATE batches SET stopped = 1 WHERE batch = ?", (batch,))

    def finish_batch(self, batch):
        self.db.execute("UPDATE batches SET done = 1, follower = NULL WHERE batch = ?", (batch,))
