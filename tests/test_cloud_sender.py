import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from cloud_fakes import Clock, FakeService, NeverArrives, NoMachine, Runs, TurnedAway

from workbudget.cloud import command
from workbudget.cloud.batch import Order
from workbudget.cloud.ledger import Ledger, OverCap
from workbudget.cloud.packing import Parcel
from workbudget.cloud.sender import PATIENCE, AlreadyFollowed, Sender
from workbudget.cloud.service import ServiceError

DOLLAR = 1_000_000


class SenderCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder, self.clock, self.said = Path(folder.name), Clock(), []
        self.service = FakeService(self.clock)
        self.ledger = Ledger(self.folder / "ledger.db", 5 * DOLLAR, self.clock)
        self.addCleanup(self.ledger.close)
        self.sender = self.another_sender()

    def another_sender(self):
        return Sender(self.ledger, self.service, self.said.append, self.clock.sleep)

    def order(self, values=(), machines=("cpu-upgrade",), minutes=9):
        return Order("my branch", ("build", "{each}"), tuple(values), tuple(machines), "image",
                     minutes, str(self.folder / "results"))

    def run_batch(self, **wishes):
        return self.sender.follow(self.sender.send(self.order(**wishes), Parcel()))

    def outcomes(self, ended):
        return [part.outcome for part in ended]


class Sending(SenderCase):
    def test_each_value_runs_at_the_same_time_and_its_results_come_back_apart(self):
        batch = self.sender.send(self.order(values=["Stone Jug", "stone-jug"]), Parcel())
        self.service.files |= {f"{batch}/results/0/a.txt": b"one", f"{batch}/results/1/a.txt": b"two"}
        ended = self.sender.follow(batch)
        self.assertEqual(["done", "done"], self.outcomes(ended))
        self.assertEqual(["stone-jug", "stone-jug-2"], [part.name for part in ended])
        self.assertEqual([b"one", b"two"], [(p.folder / "a.txt").read_bytes() for p in ended])
        self.assertEqual("log of job-1", (ended[0].folder / "machine-log.txt").read_text())
        self.assertEqual([("build", "Stone Jug"), ("build", "stone-jug")],
                         [launch.command for launch in self.service.launches])
        self.assertEqual({}, self.service.files)
        self.assertLess(self.clock() - self.service.jobs["job-1"][2], 120)

    def test_the_hold_is_replaced_by_what_was_used(self):
        batch = self.sender.send(self.order(), Parcel())
        self.assertEqual(10 * 500, self.ledger.totals().held)
        self.sender.follow(batch)
        totals = self.ledger.totals()
        self.assertEqual((0, 2 * 500), (totals.held, totals.paid))

    def test_nothing_is_sent_when_it_could_pass_the_cap(self):
        with self.assertRaises(OverCap):
            self.sender.send(self.order(values="abcdefgh", machines=["a10g-large"], minutes=30),
                             Parcel())
        self.assertEqual(([], {}), (self.service.launches, self.service.files))

    def test_a_failed_upload_gives_the_money_back(self):
        self.service.private = False
        with self.assertRaises(ServiceError):
            self.sender.send(self.order(), Parcel({"a": Path(__file__)}))
        self.assertEqual(0, self.ledger.totals().held)
        self.assertEqual([], self.ledger.open_batches())

    def test_how_a_job_ended_is_told_apart(self):
        self.service.plans = [
            Runs(stage="ERROR", message="Job failed with exit code: 3. Reason: Error"),
            Runs(stage="ERROR", message="Job timeout"), Runs(stage="CANCELED"), Runs(),
        ]
        self.assertEqual(["failed with exit code 3", "ran out of time", "stopped", "done"],
                         self.outcomes(self.run_batch(values="abcd")))


class Machines(SenderCase):
    def test_a_job_moves_on_when_no_machine_is_free_and_pays_for_the_one_it_got(self):
        self.service.plans = [NoMachine(), Runs(60)]
        ended = self.run_batch(machines=["l4x1", "a10g-large"])
        self.assertEqual(["done"], self.outcomes(ended))
        self.assertEqual(["l4x1", "a10g-large"], [item.machine for item in self.service.launches])
        self.assertEqual(25_000, self.ledger.totals().paid)

    def test_the_hold_covers_the_dearest_machine(self):
        self.sender.send(self.order(machines=["l4x1", "a10g-large"]), Parcel())
        self.assertEqual(10 * 25_000, self.ledger.totals().held)

    def test_no_machine_at_all_costs_nothing(self):
        self.service.plans = [NoMachine(), NoMachine()]
        ended = self.run_batch(machines=["l4x1", "a10g-large"])
        self.assertEqual(["no machine was free"], self.outcomes(ended))
        self.assertEqual(5 * DOLLAR, self.ledger.totals().left)

    def test_a_script_that_fails_is_not_tried_on_a_dearer_machine(self):
        self.service.plans = [Runs(stage="ERROR", message="Job failed with exit code: 1.")]
        self.run_batch(machines=["l4x1", "a10g-large"])
        self.assertEqual(1, len(self.service.launches))


class Trouble(SenderCase):
    def test_a_launch_whose_answer_was_lost_is_found_and_not_sent_twice(self):
        self.service.plans = [Runs(answer_lost=True)]
        self.assertEqual(["done"], self.outcomes(self.run_batch()))
        self.assertEqual(1, len(self.service.launches))

    def test_a_launch_that_never_arrived_is_sent_again_under_a_second_hold(self):
        self.service.plans = [NeverArrives()]
        self.assertEqual(["done"], self.outcomes(self.run_batch()))
        self.assertEqual(2, len(self.service.launches))
        self.assertEqual(10 * 500, self.ledger.totals().held)
        self.clock.sleep(1000)
        self.another_sender().reconcile()
        self.assertEqual(0, self.ledger.totals().held)

    def test_a_lost_launch_that_turns_up_later_is_stopped_and_paid_for(self):
        self.service.plans = [NeverArrives(), Runs(300)]
        batch = self.sender.send(self.order(), Parcel())
        lost = self.ledger.jobs_of(batch)[0]["token"]
        sleep = self.clock.sleep

        def turn_up(seconds):
            sleep(seconds)
            if len(self.service.launches) == 2 and "late" not in self.service.jobs:
                self.service.jobs["late"] = (self.service.launches[0], Runs(5000), self.clock())

        self.sender.sleep = turn_up
        self.assertEqual(["done"], self.outcomes(self.sender.follow(batch)))
        self.assertEqual(["late"], [remote_id for remote_id, _ in self.service.cancelled])
        self.assertEqual(500, self.ledger.job(lost)["paid"])

    def test_being_turned_away_for_now_is_tried_again(self):
        self.service.plans = [TurnedAway(try_again=True), TurnedAway(try_again=True)]
        self.assertEqual(["done"], self.outcomes(self.run_batch()))
        self.assertEqual(3, len(self.service.launches))

    def test_being_turned_away_for_good_costs_nothing(self):
        self.service.plans = [TurnedAway(try_again=False)]
        self.assertEqual(["turned away: not today"], self.outcomes(self.run_batch()))
        self.assertEqual(5 * DOLLAR, self.ledger.totals().left)

    def test_a_short_outage_does_not_end_the_wait(self):
        batch = self.sender.send(self.order(), Parcel())
        self.service.unreachable = 5
        self.assertEqual(["done"], self.outcomes(self.sender.follow(batch)))

    def test_a_long_outage_keeps_the_hold(self):
        batch = self.sender.send(self.order(), Parcel())
        self.service.unreachable = 1000
        with self.assertRaises(ServiceError):
            self.sender.follow(batch)
        self.assertEqual(10 * 500, self.ledger.totals().held)


class ClosedSenders(SenderCase):
    def crash_after_launch(self, **wishes):
        batch = self.sender.send(self.order(**wishes), Parcel())

        def crash(seconds):
            raise KeyboardInterrupt

        self.sender.sleep = crash
        with self.assertRaises(KeyboardInterrupt):
            self.sender.follow(batch)
        return batch

    def test_another_process_can_finish_the_batch_once_the_first_is_quiet(self):
        batch, second = self.crash_after_launch(), self.another_sender()
        with self.assertRaises(AlreadyFollowed):
            second.follow(batch)
        self.assertEqual(["done"], self.outcomes(second.take_over(batch)))
        self.assertEqual(1, len(self.service.launches))

    def test_a_batch_is_not_taken_from_a_sender_that_is_still_there(self):
        batch, second = self.sender.send(self.order(), Parcel()), self.another_sender()
        sleep = self.clock.sleep

        def while_the_first_goes_on(seconds):
            sleep(seconds)
            self.ledger.follow(batch, self.sender.name, PATIENCE)

        self.ledger.follow(batch, self.sender.name, PATIENCE)
        second.sleep = while_the_first_goes_on
        with self.assertRaises(AlreadyFollowed):
            second.take_over(batch)

    def test_the_next_sender_settles_what_a_closed_one_left(self):
        self.crash_after_launch()
        self.clock.sleep(600)
        self.another_sender().reconcile()
        self.assertEqual((0, 1000), (self.ledger.totals().held, self.ledger.totals().paid))

    def test_a_running_job_keeps_its_hold_when_its_sender_is_closed(self):
        self.service.plans = [Runs(5000)]
        self.crash_after_launch()
        self.clock.sleep(600)
        self.another_sender().reconcile()
        self.assertEqual(10 * 500, self.ledger.totals().held)

    def test_a_batch_that_was_never_launched_is_given_back_and_cannot_launch_later(self):
        batch = self.sender.send(self.order(), Parcel())
        self.clock.sleep(PATIENCE + 1)
        self.another_sender().reconcile()
        self.assertEqual(0, self.ledger.totals().held)
        self.sender.follow(batch)
        self.assertEqual([], self.service.launches)


    def test_a_job_whose_hold_was_given_back_at_the_last_moment_is_not_launched(self):
        batch, begin = self.sender.send(self.order(), Parcel()), self.ledger.begin_attempt

        def begin_too_late(job, attempt):
            self.ledger.settle(job, 0, "never sent")
            return begin(job, attempt)

        self.ledger.begin_attempt = begin_too_late
        self.sender.follow(batch)
        self.assertEqual([], self.service.launches)

    def test_a_launch_that_turns_up_after_it_was_written_off_still_counts(self):
        self.service.plans = [NeverArrives()]
        self.crash_after_launch()
        self.clock.sleep(1000)
        self.another_sender().reconcile()
        self.assertEqual(5 * DOLLAR, self.ledger.totals().left)
        self.service.jobs["late"] = (self.service.launches[0], Runs(120), self.clock())
        self.clock.sleep(600)
        self.another_sender().reconcile()
        self.assertEqual(2 * 500, self.ledger.totals().outside)


class Stopping(SenderCase):
    def test_a_machine_that_started_just_as_the_batch_was_stopped_is_stopped_too(self):
        self.service.plans = [Runs(5000)]
        batch = self.sender.send(self.order(), Parcel())
        sleep = self.clock.sleep

        def stop_without_seeing_the_machine(seconds):
            sleep(seconds)
            self.ledger.stop_batch(batch)

        self.sender.sleep = stop_without_seeing_the_machine
        self.assertEqual(["stopped"], self.outcomes(self.sender.follow(batch)))
        self.assertEqual(500, self.ledger.totals().paid)

    def test_stopping_ends_the_running_jobs_and_keeps_what_they_made(self):
        self.service.plans = [Runs(5000)]
        batch = self.sender.send(self.order(), Parcel())
        self.service.files[f"{batch}/results/0/half.txt"] = b"half"
        sleep = self.clock.sleep

        def stop_later(seconds):
            sleep(seconds)
            if not self.service.cancelled:
                self.another_sender().stop(batch)

        self.sender.sleep = stop_later
        ended = self.sender.follow(batch)
        self.assertEqual(["stopped"], self.outcomes(ended))
        self.assertEqual(1, ended[0].files)
        self.assertEqual(500, self.ledger.totals().paid)

    def test_a_stopped_batch_launches_nothing_more(self):
        batch = self.sender.send(self.order(), Parcel())
        self.sender.stop(batch)
        self.assertEqual(["stopped"], self.outcomes(self.sender.follow(batch)))
        self.assertEqual([], self.service.launches)


class StartedElsewhere(SenderCase):
    def test_jobs_started_elsewhere_count_and_keep_counting_while_they_run(self):
        self.service.start_elsewhere("x", "a10g-large", self.clock(), 3600)
        self.clock.sleep(600)
        self.sender.reconcile()
        self.assertEqual(10 * 25_000, self.ledger.totals().outside)
        self.clock.sleep(600)
        self.sender.reconcile()
        self.assertEqual(20 * 25_000, self.ledger.totals().outside)

    def test_last_months_jobs_do_not_count(self):
        self.service.start_elsewhere("x", "a10g-large", self.clock() - 40 * 86400, 3600)
        self.sender.reconcile()
        self.assertEqual(0, self.ledger.totals().outside)


class Command(SenderCase):
    def call(self, *words):
        printed = StringIO()
        with redirect_stdout(printed):
            code = command.main(
                list(words), home=self.folder, connect=lambda: self.service, now=self.clock
            )
        return code, printed.getvalue()

    def test_a_refusal_has_its_own_exit_code_and_says_what_to_do(self):
        (self.folder / "cloud.toml").write_text("monthly_cap_dollars = 0.01")
        code, printed = self.call("run", "me", "--minutes", "60", "--", "build")
        self.assertEqual(75, code)
        self.assertIn("Only the owner may raise the cap", printed)

    def test_the_first_use_writes_a_cap_of_five_dollars(self):
        code, printed = self.call("prices")
        self.assertEqual(0, code)
        self.assertIn("monthly_cap_dollars = 5.00", (self.folder / "cloud.toml").read_text())
        self.assertIn("gpu24  l4x1", printed)

    def test_prices_take_jobs_started_elsewhere_into_account(self):
        self.service.start_elsewhere("x", "a10g-large", self.clock(), 6000)
        self.clock.sleep(6000)
        printed = self.call("prices")[1]
        self.assertIn("99 minutes left under the cap", printed.split("a10g-large")[1])

    def test_status_shows_what_is_left_and_who_is_waiting(self):
        self.sender.send(self.order(), Parcel())
        code, printed = self.call("status")
        self.assertEqual(0, code)
        self.assertIn("$5.00", printed)
        self.assertIn("(my branch): 1 of 1 jobs not ended", printed)


if __name__ == "__main__":
    unittest.main()
