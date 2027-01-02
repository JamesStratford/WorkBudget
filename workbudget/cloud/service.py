"""Hugging Face Jobs, reduced to what the sender needs. Only this file knows their library."""

from dataclasses import dataclass
from pathlib import Path, PurePosixPath

BUCKET = "workbudget-cloud"
TOKEN, ATTEMPT, BATCH = "workbudget-token", "workbudget-attempt", "workbudget-batch"
ENDED = {"COMPLETED", "ERROR", "CANCELED", "DELETED"}

# The files are unpacked onto the machine's own disk, because builds are slow on a mounted
# bucket. Results are written straight to the bucket, so they survive a job that is cut off.
START = (
    "set -e; mkdir -p /work; cd /work; "
    "if [ -f /sent/files.tar ]; then tar -xf /sent/files.tar; fi; "
    'exec "$@"'
)


class ServiceError(Exception):
    """The service could not be reached, or answered with something unusable."""


class Refused(Exception):
    """The service turned a launch away, so no job exists."""

    def __init__(self, reason, try_again):
        super().__init__(reason)
        self.try_again = try_again


class Unclear(Exception):
    """The answer to a launch was lost, so a job may or may not exist."""


@dataclass(frozen=True)
class Machine:
    rate: int
    description: str
    available: bool


@dataclass(frozen=True)
class RemoteJob:
    id: str
    token: str | None
    attempt: int
    machine: str
    stage: str
    message: str
    created: float
    started: float | None
    ended: float | None

    @property
    def active(self):
        return self.stage not in ENDED


@dataclass(frozen=True)
class Launch:
    batch: str
    token: str
    attempt: int
    machine: str
    image: str
    command: tuple
    environment: dict
    minutes: int
    wait_seconds: int
    results: str


def _reached(action):
    """Report every failure to reach the service the same way."""
    def wrapped(self, *args):
        try:
            return action(self, *args)
        except (OSError, self.failed_on_the_way) as error:
            raise ServiceError(f"Hugging Face: {error}") from error
    return wrapped


class HuggingFace:
    def __init__(self):
        try:
            import huggingface_hub
            from huggingface_hub.errors import HfHubHTTPError
            from huggingface_hub.utils import disable_progress_bars
        except ImportError as error:
            raise ServiceError(
                'renting machines needs one more package: pip install "workbudget[cloud]"'
            ) from error
        # An agent pays for every line it reads, and a progress bar is hundreds of them.
        disable_progress_bars()
        self.hub = huggingface_hub
        self.answered_badly = HfHubHTTPError
        # The HTTP library's own base error, which also covers timeouts and dropped connections.
        # Its package has changed name before, so it is taken from here and not imported.
        self.failed_on_the_way = HfHubHTTPError.__bases__[0]
        self.api = huggingface_hub.HfApi(library_name="workbudget")
        self._bucket = None

    @property
    def bucket(self):
        if self._bucket is None:
            self._bucket = f"{self.api.whoami()['name']}/{BUCKET}"
        return self._bucket

    @_reached
    def machines(self):
        return {
            item.name: Machine(
                item.unit_cost_micro_usd,
                ", ".join(filter(None, (
                    f"{item.accelerator.quantity}x {item.accelerator.model} "
                    f"{item.accelerator.vram}" if item.accelerator else None,
                    item.cpu, f"{item.ram} memory",
                ))),
                item.availability == "available",
            )
            for item in self.api.list_jobs_hardware() if item.unit_label == "minute"
        }

    def launch(self, launch):
        volume = self.hub.Volume
        try:
            job = self.api.run_job(
                image=launch.image,
                command=["sh", "-c", START, "workbudget", *launch.command],
                env=launch.environment,
                flavor=launch.machine,
                timeout=launch.minutes * 60,
                scheduling_timeout=launch.wait_seconds,
                name=launch.token,
                labels={TOKEN: launch.token, ATTEMPT: str(launch.attempt), BATCH: launch.batch},
                volumes=[
                    volume(type="bucket", source=self.bucket, path=f"{launch.batch}/sent",
                           mount_path="/sent", read_only=True),
                    volume(type="bucket", source=self.bucket, path=launch.results,
                           mount_path="/results"),
                ],
            )
        except self.answered_badly as error:
            status = error.response.status_code if error.response is not None else 500
            if 400 <= status < 500 and status != 408:
                raise Refused(str(error).strip(), try_again=status == 429) from error
            raise Unclear(str(error)) from error
        except (OSError, self.failed_on_the_way) as error:
            raise Unclear(str(error)) from error
        return job.id

    @_reached
    def jobs_of(self, batch):
        return [_plain(job) for job in self.api.list_jobs(labels={BATCH: batch})]

    @_reached
    def all_jobs(self):
        return [_plain(job) for job in self.api.list_jobs()]

    @_reached
    def cancel(self, remote_id):
        self.api.cancel_job(job_id=remote_id)

    @_reached
    def log(self, remote_id):
        return "\n".join(self.api.fetch_job_logs(job_id=remote_id))

    @_reached
    def upload(self, path, place):
        """Create the bucket if needed, and send nothing unless it is private."""
        self.api.create_bucket(self.bucket, private=True, exist_ok=True)
        if not self.api.bucket_info(self.bucket).private:
            raise ServiceError(f"{self.bucket} is public, so nothing was sent")
        self.api.batch_bucket_files(self.bucket, add=[(str(path), place)])

    @_reached
    def download(self, folder, target):
        """Bring a folder back. Returns the files' paths inside `target`."""
        target, files = Path(target).resolve(), []
        for item in self._files(folder):
            inside = PurePosixPath(item.path).relative_to(folder)
            path = (target / inside).resolve()
            if not path.is_relative_to(target):
                raise ServiceError(f"{item.path} would be written outside {target}")
            path.parent.mkdir(parents=True, exist_ok=True)
            files.append((item, path))
        if files:
            self.api.download_bucket_files(self.bucket, files, raise_on_missing_files=True)
        return [path for _, path in files]

    @_reached
    def delete(self, folder):
        paths = [item.path for item in self._files(folder)]
        if paths:
            self.api.batch_bucket_files(self.bucket, delete=paths)

    def _files(self, folder):
        tree = self.api.list_bucket_tree(self.bucket, prefix=folder, recursive=True)
        return [item for item in tree
                if item.type == "file" and item.path.startswith(folder + "/")]


def _plain(job):
    labels = job.labels or {}
    return RemoteJob(
        id=job.id,
        token=labels.get(TOKEN),
        attempt=int(labels.get(ATTEMPT, 0)),
        machine=job.flavor,
        stage=job.status.stage,
        message=job.status.message or "",
        created=job.created_at.timestamp(),
        started=job.started_at.timestamp() if job.started_at else None,
        ended=job.finished_at.timestamp() if job.finished_at else None,
    )
