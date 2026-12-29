"""Load settings from one explicitly selected, trusted per-user directory."""

import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from . import demand
from .queue import BACKGROUND, OVERRIDE
from .windows import affinity, command_line, partitions, physical_mib, shared_pool


@dataclass(frozen=True)
class Policy:
    masks: list[int]
    reserve_mib: int
    exclusive: tuple[str, ...]
    spare_mask: int = 0
    queue_timeout: int = 900
    patience: int = 120  # Longest predicted wait before a launcher reports back instead.
    max_bypass: int = 2
    background_mask: int = 0
    workers: int = 0  # Threads a job is told to use when slots share processors.
    packing: str = demand.OFF
    max_jobs: int = 6  # Foreground jobs that packing may run together.
    disk_mib_s: int = 400  # Combined rate at which jobs may share one drive.

    @property
    def cpu_budget(self):
        return self.masks[0].bit_count()

    def mask(self, slot):
        if slot == BACKGROUND:
            return self.background_mask or self.masks[-1]
        if slot == OVERRIDE:
            return self.spare_mask or self.masks[-1]
        if slot >= len(self.masks):
            return self.spare_mask or self.masks[0]
        return self.masks[slot]

    def threads(self, slot):
        usable = self.mask(slot).bit_count()
        return min(self.workers, usable) if self.workers else usable


@dataclass(frozen=True)
class Task:
    command: list[str]
    cwd: Path
    kind: str
    memory_mib: int
    drives: str
    cooldown: int
    delay: int
    after: list[str]
    solo: bool = False


def home():
    override = os.getenv("WORKBUDGET_HOME")
    local = os.getenv("LOCALAPPDATA")
    if not override and not local:
        raise ValueError("LOCALAPPDATA is missing. Set WORKBUDGET_HOME to an absolute path")
    path = Path(override) if override else Path(local) / "WorkBudgetCLI"
    if not path.is_absolute():
        raise ValueError("WORKBUDGET_HOME must be absolute")
    return path.resolve()


def number(value, name, low=1, high=2**31 - 1):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{name} must be an integer from {low} to {high}")
    return value


def label(value):
    if not isinstance(value, str) or not re.fullmatch("[a-z0-9][a-z0-9_-]{0,63}", value):
        raise ValueError("Expected a lowercase name of up to 64 letters, digits, '-' or '_'")
    return value


def drives(value):
    if not isinstance(value, str) or not re.fullmatch("[A-Za-z]*", value):
        raise ValueError("Use drive letters without punctuation, e.g. CD")
    return value.upper()


def names(values):
    if not isinstance(values, list):
        raise ValueError("Expected an array of names")
    return [label(v) for v in values]


def table(data, allowed):
    if not isinstance(data, dict) or set(data) - set(allowed.split()):
        raise ValueError(f"Expected a table with only these keys: {allowed}")


def load(root):
    path = root / "config.toml"
    raw = tomllib.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
    table(raw, "limits tasks")
    limits = raw.get("limits", {})
    table(limits, "slots threads spare_threads reserve_mib exclusive queue_timeout patience "
          "max_bypass cpu desktop_threads packing max_jobs disk_mib_s")
    allowed = affinity()
    slots = number(limits.get("slots", 2), "slots", 1, 64)
    sharing = limits.get("cpu", "shared")
    if sharing not in ("shared", "pinned"):
        raise ValueError('cpu must be "shared" or "pinned"')
    # Packing needs shared processors, because a pinned slot cannot lend its idle ones.
    packing = limits.get("packing", demand.SHADOW if sharing == "shared" else demand.OFF)
    if packing not in (demand.OFF, demand.SHADOW, demand.ON):
        raise ValueError('packing must be "off", "shadow" or "on"')
    if packing != demand.OFF and sharing == "pinned":
        raise ValueError('packing needs cpu = "shared"')
    workers = 0
    if sharing == "shared":
        desktop = number(limits.get("desktop_threads", 2), "desktop_threads", 0, 64)
        masks = [shared_pool(allowed, desktop)] * slots
        default = max(1, allowed.bit_count() // 2)
        workers = number(limits.get("threads", default), "threads", 1, 64)
    else:
        masks = partitions(allowed, slots, number(limits.get("threads", 4), "threads", 1, 64))
    reserve = number(limits.get("reserve_mib", min(6144, physical_mib() // 4)), "reserve_mib", 0)
    extra = number(limits.get("spare_threads", 0), "spare_threads", 0, 2)
    unused = allowed & ~sum(masks) if sharing == "pinned" else masks[0]
    spare = partitions(unused, 1, extra)[0] if extra and unused else 0
    if spare and sharing == "shared":
        spare = masks[0]
    exclusive = tuple(names(limits.get("exclusive", ["blender", "index"])))
    timeout = number(limits.get("queue_timeout", Policy.queue_timeout), "queue_timeout")
    policy = Policy(
        masks, reserve, exclusive, spare, timeout,
        patience=number(limits.get("patience", Policy.patience), "patience", 0),
        max_bypass=number(limits.get("max_bypass", Policy.max_bypass), "max_bypass", 0),
        background_mask=allowed,  # Idle priority already yields to everything else.
        workers=workers,
        packing=packing,
        max_jobs=number(limits.get("max_jobs", max(Policy.max_jobs, slots)), "max_jobs", slots, 64),
        disk_mib_s=number(limits.get("disk_mib_s", Policy.disk_mib_s), "disk_mib_s"),
    )
    tasks = {}
    entries = raw.get("tasks", {})
    if not isinstance(entries, dict):
        raise ValueError("Expected a tasks table")
    for name, item in entries.items():
        label(name)
        table(item, "command cwd kind memory_mib drives cooldown delay after solo")
        solo = item.get("solo", False)
        if not isinstance(solo, bool):
            raise ValueError(f"{name} needs a boolean solo setting")
        cmd = item.get("command")
        cwd = item.get("cwd")
        if not isinstance(cmd, list) or not cmd or not all(isinstance(x, str) for x in cmd):
            raise ValueError(f"{name} needs a command array")
        command_line(cmd)
        exe = Path(cmd[0])
        if not exe.is_absolute() or exe.suffix.lower() != ".exe":
            raise ValueError(f"{name} needs an absolute .exe path")
        if not isinstance(cwd, str) or "\0" in cwd or not Path(cwd).is_absolute():
            raise ValueError(f"{name} needs an absolute cwd")
        tasks[name] = Task(
            cmd,
            Path(cwd),
            label(item.get("kind", name)),
            number(item.get("memory_mib", 768), "memory_mib"),
            drives(item.get("drives", "")),
            number(item.get("cooldown", 0), "cooldown", 0),
            number(item.get("delay", 10), "delay", 0),
            names(item.get("after", [])),
            solo,
        )
    remaining = set(tasks)
    while remaining:
        ready = {
            n for n in remaining if all(p in tasks and p not in remaining for p in tasks[n].after)
        }
        if not ready:
            raise ValueError("Unknown or cyclic task dependency: " + ", ".join(sorted(remaining)))
        remaining -= ready
    return policy, tasks
