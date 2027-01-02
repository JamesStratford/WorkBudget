"""A rented-machine service that runs on a pretend clock and costs nothing."""

from dataclasses import dataclass, field, replace

from workbudget.cloud.service import Machine, Refused, RemoteJob, ServiceError, Unclear

START = 1_800_000_000


class Clock:
    def __init__(self):
        self.time = START

    def __call__(self):
        return self.time

    def sleep(self, seconds):
        self.time += seconds


@dataclass(frozen=True)
class Runs:
    """A job that gets a machine and then ends this way."""

    seconds: int = 90
    stage: str = "COMPLETED"
    message: str = ""
    answer_lost: bool = False


@dataclass(frozen=True)
class NoMachine:
    pass


@dataclass(frozen=True)
class TurnedAway:
    try_again: bool


@dataclass(frozen=True)
class NeverArrives:
    pass


@dataclass
class FakeService:
    clock: Clock
    plans: list = field(default_factory=list)
    launches: list = field(default_factory=list)
    jobs: dict = field(default_factory=dict)
    files: dict = field(default_factory=dict)
    cancelled: list = field(default_factory=list)
    unreachable: int = 0
    private: bool = True

    def machines(self):
        return {
            "cpu-upgrade": Machine(500, "8 vCPU", True),
            "l4x1": Machine(13_000, "1x L4", True),
            "a10g-large": Machine(25_000, "1x A10G", True),
        }

    def launch(self, launch):
        plan = self.plans[len(self.launches)] if len(self.launches) < len(self.plans) else Runs()
        self.launches.append(launch)
        if isinstance(plan, TurnedAway):
            raise Refused("not today", plan.try_again)
        if isinstance(plan, NeverArrives):
            raise Unclear("connection dropped")
        remote_id = f"job-{len(self.launches)}"
        self.jobs[remote_id] = (launch, plan, self.clock())
        if isinstance(plan, Runs) and plan.answer_lost:
            raise Unclear("connection dropped")
        return remote_id

    def start_elsewhere(self, remote_id, machine, started, seconds):
        self.jobs[remote_id] = (None, replace(Runs(), seconds=seconds), (machine, started))

    def _seen(self, remote_id):
        launch, plan, created = self.jobs[remote_id]
        if launch is None:
            machine, started = created
            ended = started + plan.seconds
            over = self.clock() >= ended
            return RemoteJob(remote_id, None, 0, machine, "COMPLETED" if over else "RUNNING", "",
                             started, started, ended if over else None)
        job = RemoteJob(remote_id, launch.token, launch.attempt, launch.machine, "SCHEDULING", "",
                        created, None, None)
        if isinstance(plan, NoMachine):
            if self.clock() < created + launch.wait_seconds:
                return job
            return replace(job, stage="ERROR", ended=created + launch.wait_seconds,
                           message="Job could not be scheduled: no machine became available")
        stopped = dict(self.cancelled).get(remote_id)
        ended = min(created + plan.seconds, stopped or float("inf"))
        if self.clock() < ended:
            return replace(job, stage="RUNNING", started=created)
        stage = "CANCELED" if stopped else plan.stage
        return replace(job, stage=stage, message=plan.message, started=created, ended=ended)

    def _answer(self):
        if self.unreachable:
            self.unreachable -= 1
            raise ServiceError("unreachable")

    def all_jobs(self):
        self._answer()
        return [self._seen(remote_id) for remote_id in self.jobs]

    def jobs_of(self, batch):
        return [job for job in self.all_jobs() if job.token and job.token.startswith(batch)]

    def cancel(self, remote_id):
        self.cancelled.append((remote_id, self.clock()))

    def log(self, remote_id):
        return f"log of {remote_id}"

    def upload(self, path, place):
        if not self.private:
            raise ServiceError("the bucket is public, so nothing was sent")
        self.files[place] = path.read_bytes()

    def download(self, folder, target):
        found = [place for place in self.files if place.startswith(folder + "/")]
        for place in found:
            (target / place.removeprefix(folder + "/")).write_bytes(self.files[place])
        return found

    def delete(self, folder):
        for place in [place for place in self.files if place.startswith(folder + "/")]:
            del self.files[place]
