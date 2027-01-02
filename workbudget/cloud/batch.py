"""What was asked for, and how each part of it ended."""

import re
from dataclasses import dataclass
from pathlib import Path

NO_MACHINE = "no machine was free"


@dataclass(frozen=True)
class Order:
    owner: str
    command: tuple
    values: tuple
    machines: tuple
    image: str
    minutes: int
    results: str

    @property
    def parts(self):
        return max(1, len(self.values))


@dataclass(frozen=True)
class Ended:
    """How one part of a batch ended, and where its results are."""

    name: str
    outcome: str
    cost: int
    folder: Path
    files: int

    @property
    def succeeded(self):
        return self.outcome == "done"


def slug(text, length=40):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:length].strip("-") or "job"


def folder_names(values):
    """One folder per value. Values that only differ in odd characters get a number."""
    names = []
    for value in values:
        name, number = slug(value), 2
        while name in names:
            name, number = f"{slug(value)}-{number}", number + 1
        names.append(name)
    return names


def outcome_of(job):
    if found_no_machine(job):
        return NO_MACHINE
    if job.stage == "COMPLETED":
        return "done"
    if job.stage in ("CANCELED", "DELETED"):
        return "stopped"
    if "timeout" in job.message.lower():
        return "ran out of time"
    code = re.search(r"exit code: (-?\d+)", job.message)
    return f"failed with exit code {code[1]}" if code else f"failed: {job.message or job.stage}"


def found_no_machine(job):
    return job.stage == "ERROR" and job.started is None and "scheduled" in job.message
