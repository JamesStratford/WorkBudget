"""Send jobs to rented machines, move them along until they end, and bring the results back.

Every decision is worked out again from the ledger and the service's own list of jobs. Any
process can therefore pick up a batch whose sender was closed.
"""

import json
import secrets
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import asdict
from pathlib import Path

from . import packing
from .batch import Ended, Order, folder_names, found_no_machine, outcome_of, slug
from .ledger import Hold, OverCap, dollars, month_of
from .machines import charge, dearest
from .service import Launch, Refused, ServiceError, Unclear

POLL = 10
# A batch whose sender has been silent for this long may be taken over.
PATIENCE = 60
# How long to wait for a machine before trying the next kind, and for the last kind.
SWITCH_AFTER = 180
LAST_WAIT = 1800
# How long a launch whose answer was lost may take to show up in the service's list.
LOOKUP = 120
NEVER_ARRIVED = 900
# How often in a row the service may fail to answer before the sender gives up watching.
FAILURES = 30
# The service needs some seconds to stop a job at its time limit, which starts another minute.
OVERRUN_MINUTES = 1
LOG = "machine-log.txt"
LATE_ARRIVAL = "its launch never arrived"


class AlreadyFollowed(Exception):
    pass


class UnknownBatch(Exception):
    pass


class Sender:
    def __init__(self, ledger, service, say=print, sleep=time.sleep):
        self.ledger, self.service, self.say, self.sleep = ledger, service, say, sleep
        self.name = secrets.token_hex(8)
        self.prices = service.machines()

    # Sending

    def send(self, order, parcel):
        """Hold the worst case, upload the files, and record the batch. Launches nothing yet."""
        self.reconcile()
        batch = f"{slug(order.owner)}-{secrets.token_hex(3)}"
        self.ledger.open_batch(
            batch, order.owner, json.dumps(asdict(order)),
            [self._hold(order, batch, part) for part in range(order.parts)],
        )
        try:
            if parcel.files:
                self._while_following(batch, lambda: self._upload(batch, parcel))
        except BaseException:
            self._release(batch)
            raise
        return batch

    def _hold(self, order, batch, part):
        machine = dearest(order.machines, self.prices)
        return Hold(
            f"{batch}-{part}-{secrets.token_hex(2)}", batch, part, machine,
            self.prices[machine].rate, order.minutes + OVERRUN_MINUTES,
        )

    def _upload(self, batch, parcel):
        with tempfile.TemporaryDirectory() as folder:
            archive = Path(folder) / "files.tar"
            packing.write_archive(parcel, archive)
            self.service.upload(archive, f"{batch}/sent/files.tar")

    def _release(self, batch):
        for job in self.ledger.jobs_of(batch):
            self.ledger.settle(job, 0, "its files could not be uploaded")
        self.ledger.finish_batch(batch)
        try:
            self.service.delete(batch)
        except ServiceError as error:
            self.say(f"part of the upload may be left in {batch}: {error}")

    def _while_following(self, batch, task):
        """Run a slow transfer while telling other processes that this batch has a sender."""
        with ThreadPoolExecutor(1) as pool:
            transfer = pool.submit(task)
            while not transfer.done():
                self.ledger.follow(batch, self.name, PATIENCE)
                wait([transfer], timeout=POLL)
            return transfer.result()

    # Following

    def follow(self, batch):
        """Move a batch along until every part has ended, then bring its results back."""
        order, told, failures = self.order(batch), {}, 0
        while True:
            if not self.ledger.follow(batch, self.name, PATIENCE):
                raise AlreadyFollowed(f"{batch} is already being followed by another process")
            try:
                remote, failures = self.service.jobs_of(batch), 0
            except ServiceError:
                failures += 1
                if failures > FAILURES:
                    raise
                self.sleep(POLL)
                continue
            self._advance(batch, order, remote)
            self._tell(batch, order, remote, told)
            tries = self._tries(batch)
            if all(jobs[-1]["paid"] is not None for jobs in tries.values()):
                return self._collect(batch, order, remote, tries)
            self.sleep(POLL)

    def take_over(self, batch):
        """Follow a batch whose sender may have been closed only moments ago."""
        self.order(batch)
        for _ in range(PATIENCE // POLL + 1):
            if self.ledger.follow(batch, self.name, PATIENCE):
                break
            self.sleep(POLL)
        return self.follow(batch)

    def order(self, batch):
        row = self.ledger.batch(batch)
        if row is None:
            raise UnknownBatch(f"no batch called {batch}. `workbudget cloud status` lists them")
        order = json.loads(row["order_json"])
        for name in ("command", "values", "machines"):
            order[name] = tuple(order[name])
        return Order(**order)

    def _advance(self, batch, order, remote):
        launches = []
        stopped = self.ledger.batch(batch)["stopped"]
        for tries in self._tries(batch).values():
            for earlier in tries[:-1]:
                self._end_duplicate(earlier, remote)
            launch = self._next_launch(order, tries[-1], remote, stopped)
            if launch:
                launches.append(launch)
        if launches:
            self._launch_all(batch, order, launches)

    def _tries(self, batch):
        tries = {}
        for job in self.ledger.jobs_of(batch):
            tries.setdefault(job["part"], []).append(job)
        return tries

    def _next_launch(self, order, job, remote, stopped):
        """Settle a job that ended. Otherwise say which of its machines to launch on, if any."""
        if job["paid"] is not None:
            return None
        listed = [item for item in remote if item.token == job["token"]]
        current = next((item for item in listed if item.attempt == job["attempt"]), None)
        if current is None:
            return self._unlisted(order, job, stopped)
        if current.active:
            if stopped:
                self._cancel(current)
            return None
        if found_no_machine(current) and not stopped and job["attempt"] + 1 < len(order.machines):
            return job, job["attempt"] + 1
        self.ledger.settle(job, self._cost(listed), outcome_of(current))
        return None

    def _unlisted(self, order, job, stopped):
        if job["launched"] is None:
            if stopped:
                self.ledger.settle(job, 0, "stopped")
                return None
            return job, job["attempt"]
        waited = self.ledger.now() - job["launched"]
        if job["remote_id"] is None and waited > LOOKUP:
            # The lost launch may still turn up, so it keeps its hold and the new try needs one.
            if not stopped:
                self._try_again_under_a_new_hold(order, job)
            elif waited > NEVER_ARRIVED:
                self.ledger.settle(job, 0, LATE_ARRIVAL)
        elif job["remote_id"] is not None and waited > self._longest_life(job):
            self.ledger.settle(job, job["held"], "the service no longer lists this job")
        return None

    def _try_again_under_a_new_hold(self, order, job):
        try:
            self.ledger.hold([self._hold(order, job["batch"], job["part"])])
        except OverCap as refusal:
            self.ledger.settle(job, job["held"], f"its launch was lost, and {refusal}")

    def _end_duplicate(self, job, remote):
        """A launch that was given up on, and may have gone through after all."""
        if job["paid"] is not None:
            return
        listed = [item for item in remote if item.token == job["token"]]
        for item in listed:
            if item.active:
                self._cancel(item)
        if listed and not any(item.active for item in listed):
            self.ledger.settle(job, self._cost(listed), "a second copy, stopped")
        elif not listed and self.ledger.now() - job["launched"] > NEVER_ARRIVED:
            self.ledger.settle(job, 0, LATE_ARRIVAL)

    def _launch_all(self, batch, order, launches):
        """Every launch is recorded before any is asked for, so a crash cannot hide one."""
        begun = []
        for job, attempt in launches:
            if self.ledger.begin_attempt(job, attempt):
                begun.append(self.ledger.job(job["token"]))
        with ThreadPoolExecutor(8) as pool:
            answers = list(pool.map(lambda job: self._launch(batch, order, job), begun))
        for job, answer in zip(begun, answers):
            if isinstance(answer, str):
                self.ledger.confirm_launch(job, answer)
            elif isinstance(answer, Refused) and answer.try_again:
                self.ledger.take_back_launch(job)
            elif isinstance(answer, Refused):
                self.ledger.settle(job, 0, f"turned away: {answer}")

    def _launch(self, batch, order, job):
        part, attempt = job["part"], job["attempt"]
        value = order.values[part] if order.values else ""
        last = attempt + 1 == len(order.machines)
        try:
            return self.service.launch(Launch(
                batch=batch, token=job["token"], attempt=attempt,
                machine=order.machines[attempt], image=order.image,
                command=tuple(word.replace("{each}", value) for word in order.command),
                environment={"EACH": value, "RESULTS": "/results", "PYTHONUNBUFFERED": "1"},
                minutes=order.minutes,
                wait_seconds=LAST_WAIT if last else SWITCH_AFTER,
                results=self._remote_results(batch, part),
            ))
        except (Refused, Unclear) as answer:
            return answer

    def _longest_life(self, job):
        """After this many seconds a launched job has ended, whatever the service lists."""
        return LAST_WAIT + job["held"] // job["rate"] * 60 + NEVER_ARRIVED

    def _rate(self, machine):
        """A machine that is no longer offered is counted at the dearest price there is."""
        if machine in self.prices:
            return self.prices[machine].rate
        return max(offer.rate for offer in self.prices.values())

    def _cost(self, jobs):
        now = self.ledger.now()
        return sum(
            charge(self._rate(job.machine), job.started, job.ended or now) for job in jobs
        )

    def _tell(self, batch, order, remote, told):
        """Say what changed, and nothing while nothing changes."""
        names = self._names(order)
        for part, tries in self._tries(batch).items():
            job = tries[-1]
            current = next((item for item in remote if item.token == job["token"]
                            and item.attempt == job["attempt"]), None)
            if job["paid"] is not None:
                state = f"{job['outcome']}, {dollars(job['paid'])}"
            elif current is None:
                state = f"asking for {order.machines[job['attempt']]}"
            elif current.started is None:
                state = f"waiting for {current.machine}"
            else:
                state = f"running on {current.machine}"
            if told.get(part) != state:
                told[part] = state
                self.say(f"{names[part]}: {state}")

    # Results

    def _names(self, order):
        return folder_names(order.values) if order.values else ["job"]

    def _remote_results(self, batch, part):
        return f"{batch}/results/{part}"

    def _collect(self, batch, order, remote, tries):
        target = Path(order.results) / batch
        ended = self._while_following(
            batch, lambda: self._fetch(batch, order, remote, tries, target)
        )
        self.ledger.finish_batch(batch)
        return ended

    def _fetch(self, batch, order, remote, tries, target):
        names, ended = self._names(order), []
        target.mkdir(parents=True, exist_ok=True)
        (target / ".gitignore").write_text("*\n", encoding="utf-8", newline="\n")
        for part, jobs in tries.items():
            folder = target / names[part] if order.values else target
            folder.mkdir(parents=True, exist_ok=True)
            files = self.service.download(self._remote_results(batch, part), folder)
            self._save_log(jobs[-1], remote, folder)
            cost = sum(job["paid"] or 0 for job in jobs)
            ended.append(Ended(names[part], jobs[-1]["outcome"], cost, folder, len(files)))
        # Only after everything is here, so an interrupted download can be tried again.
        self.service.delete(batch)
        return ended

    def _save_log(self, job, remote, folder):
        ran = [item for item in remote if item.token == job["token"] and item.started]
        if ran:
            log = self.service.log(ran[-1].id)
            (folder / LOG).write_text(log, encoding="utf-8", newline="\n")

    # Looking after the account

    def _cancel(self, job):
        """A failed attempt is tried again at the next look, because the job is still listed."""
        try:
            self.service.cancel(job.id)
        except ServiceError as error:
            self.say(f"could not stop {job.id} yet: {error}")

    def stop(self, batch):
        """Stop a batch's machines. Whoever follows it then launches no more of them."""
        self.order(batch)
        self.ledger.stop_batch(batch)
        active = [job for job in self.service.jobs_of(batch) if job.active]
        for job in active:
            self._cancel(job)
        return len(active)

    def reconcile(self):
        """Settle what closed senders left behind, and count jobs that were started elsewhere."""
        abandoned = self.ledger.abandoned(PATIENCE)
        jobs, now = self.service.all_jobs(), self.ledger.now()
        for job in abandoned:
            self._settle_abandoned(job, [item for item in jobs if item.token == job["token"]])
        for job in jobs:
            this_month = job.started and month_of(job.started) == month_of(now)
            if this_month and not self._is_recorded(job):
                self.ledger.note_outside(job.id, job.started, self._cost([job]))
        return [job for job in jobs if job.active]

    def _is_recorded(self, job):
        """False too for a launch that was written off and then turned up after all."""
        row = self.ledger.job(job.token) if job.token else None
        return row is not None and row["outcome"] != LATE_ARRIVAL

    def _settle_abandoned(self, job, listed):
        now = self.ledger.now()
        if listed:
            if not any(item.active for item in listed):
                last = max(listed, key=lambda item: item.attempt)
                self.ledger.settle(job, self._cost(listed), outcome_of(last))
        elif job["launched"] is None:
            self.ledger.settle(job, 0, "never sent, because its sender was closed")
        elif job["remote_id"] is None:
            if now - job["launched"] > NEVER_ARRIVED:
                self.ledger.settle(job, 0, LATE_ARRIVAL)
        elif now - job["launched"] > self._longest_life(job):
            self.ledger.settle(job, job["held"], "the service no longer lists this job")
