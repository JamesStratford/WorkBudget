import multiprocessing
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from workbudget.cloud.ledger import Hold, Ledger, OverCap

REPLAY = Path(__file__).resolve().parent.parent / "verification" / "spending" / "replay.txt"


def hold(token, amount, batch="b"):
    return Hold(token, batch, 0, "small", amount, 1)


def rows(ledger):
    """The ledger newest first, in the words of the proved model."""
    return " ".join(
        f"held {row['held']}" if row["paid"] is None else f"paid {row['paid']}"
        for row in reversed(ledger.jobs_of("b"))
    )


def replay(ledger, request, token):
    name, *numbers = request.split()
    if name == "hold":
        try:
            ledger.hold([hold(token, int(numbers[0]))])
        except OverCap:
            pass
        return
    place, unused = map(int, numbers)
    jobs = list(reversed(ledger.jobs_of("b")))
    if place < len(jobs):
        ledger.settle(jobs[place], max(0, jobs[place]["held"] - unused), "done")


def race(path, name, answers):
    """Try to hold 1 twenty times, as one of several senders."""
    granted = 0
    try:
        with closing(Ledger(path, cap=25)) as ledger:
            for attempt in range(20):
                try:
                    ledger.hold([hold(f"{name}-{attempt}", 1)])
                    granted += 1
                except OverCap:
                    pass
    finally:
        answers.put(granted)


class ProvedModel(unittest.TestCase):
    def test_the_ledger_agrees_with_every_sequence_of_the_proved_model(self):
        sequences = REPLAY.read_text().splitlines()
        self.assertEqual(7**4, len(sequences))
        for line in sequences:
            requests, expected = line.split("=>")
            with closing(Ledger(":memory:", cap=3)) as ledger:
                for number, request in enumerate(requests.split(", ")[:4]):
                    replay(ledger, request, str(number))
                self.assertEqual(expected.strip(), rows(ledger), line)


class Cap(unittest.TestCase):
    def setUp(self):
        self.clock = 1_800_000_000
        self.ledger = Ledger(":memory:", cap=10, now=lambda: self.clock)
        self.addCleanup(self.ledger.close)

    def test_a_batch_is_held_whole_or_not_at_all(self):
        with self.assertRaises(OverCap) as refused:
            self.ledger.hold([hold("a", 6), hold("b", 6)])
        self.assertEqual((12, 10), (refused.exception.asked, refused.exception.left))
        self.assertEqual([], self.ledger.unsettled())
        self.ledger.hold([hold("a", 5), hold("b", 5)])
        self.assertEqual(0, self.ledger.totals().left)

    def test_a_job_that_cost_more_than_its_hold_is_counted_in_full(self):
        self.ledger.hold([hold("a", 4)])
        self.ledger.settle(self.ledger.job("a"), 9, "done")
        self.assertEqual(1, self.ledger.totals().left)

    def test_jobs_started_elsewhere_use_up_the_cap(self):
        self.ledger.note_outside("x", self.clock, 7)
        self.ledger.note_outside("x", self.clock, 8)
        with self.assertRaises(OverCap):
            self.ledger.hold([hold("a", 3)])
        self.ledger.hold([hold("a", 2)])

    def test_a_new_month_starts_afresh(self):
        self.ledger.hold([hold("a", 10)])
        self.clock += 32 * 86400
        self.ledger.hold([hold("b", 10)])

    def test_a_stale_copy_cannot_launch_after_the_hold_was_given_back(self):
        self.ledger.hold([hold("a", 4)])
        stale = self.ledger.job("a")
        self.assertTrue(self.ledger.settle(self.ledger.job("a"), 0, "never sent"))
        self.assertFalse(self.ledger.begin_attempt(stale, 0))

    def test_a_stale_copy_cannot_settle_a_job_that_moved_to_its_next_machine(self):
        self.ledger.hold([hold("a", 4)])
        self.ledger.begin_attempt(self.ledger.job("a"), 0)
        stale = self.ledger.job("a")
        self.assertTrue(self.ledger.begin_attempt(stale, 1))
        self.assertFalse(self.ledger.settle(stale, 0, "no machine"))
        self.assertEqual(4, self.ledger.totals().held)

    def test_only_quiet_batches_count_as_abandoned(self):
        self.ledger.open_batch("b", "me", "{}", [hold("a", 1)])
        self.assertEqual([], self.ledger.abandoned(patience=60))
        self.clock += 50
        self.ledger.follow("b", "first", patience=60)
        self.clock += 50
        self.assertEqual([], self.ledger.abandoned(patience=60))
        self.clock += 11
        self.assertEqual(["a"], [job["token"] for job in self.ledger.abandoned(patience=60)])

    def test_a_refused_batch_leaves_no_trace(self):
        with self.assertRaises(OverCap):
            self.ledger.open_batch("b", "me", "{}", [hold("a", 11)])
        self.assertIsNone(self.ledger.batch("b"))

    def test_senders_at_the_same_moment_share_one_cap(self):
        with tempfile.TemporaryDirectory() as folder:
            path, answers = str(Path(folder) / "ledger.db"), multiprocessing.Queue()
            Ledger(path, cap=25).close()
            senders = [
                multiprocessing.Process(target=race, args=(path, name, answers)) for name in "abcd"
            ]
            for sender in senders:
                sender.start()
            granted = [answers.get(timeout=60) for _ in senders]
            for sender in senders:
                sender.join()
            self.assertEqual([0] * 4, [sender.exitcode for sender in senders])
            self.assertEqual(25, sum(granted))

    def test_a_sender_waits_while_another_is_deciding(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "ledger.db"
            with closing(Ledger(path, cap=25)) as first, closing(Ledger(path, cap=25)) as second:
                second.db.execute("PRAGMA busy_timeout = 0")
                with first.writing(), self.assertRaises(sqlite3.OperationalError):
                    second.hold([hold("a", 1)])
                second.hold([hold("a", 1)])

    def test_only_one_process_follows_a_batch_until_it_goes_quiet(self):
        self.ledger.open_batch("b", "me", "{}", [hold("a", 1)])
        self.assertTrue(self.ledger.follow("b", "first", patience=60))
        self.assertTrue(self.ledger.follow("b", "first", patience=60))
        self.assertFalse(self.ledger.follow("b", "second", patience=60))
        self.clock += 61
        self.assertTrue(self.ledger.follow("b", "second", patience=60))


if __name__ == "__main__":
    unittest.main()
