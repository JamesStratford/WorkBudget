"""Which rented machines a job may use, and what they cost."""

import math

# Cheapest first. A job moves to the next when none of the first is free.
CLASSES = {
    "cpu": ("cpu-upgrade",),
    "gpu24": ("l4x1", "a10g-large"),
    "gpu48": ("l40sx1", "a100-large"),
    "gpu80": ("a100-large", "rtx-pro-6000"),
}


class UnknownMachine(Exception):
    pass


def candidates(name, prices):
    """The machines to try for a class, or the one machine with that exact name.

    Those with none free right now go last, so a job does not start by waiting for them.
    """
    wanted = CLASSES.get(name, (name,))
    offered = [machine for machine in wanted if machine in prices]
    if not offered:
        raise UnknownMachine(
            f"no machine called {name}. Use {', '.join(CLASSES)}, or a name from "
            "`workbudget cloud prices`"
        )
    return sorted(offered, key=lambda machine: not prices[machine].available)


def dearest(machines, prices):
    return max(machines, key=lambda machine: prices[machine].rate)


def charge(rate, started, ended):
    """Every started minute is billed. A job that never got a machine is free."""
    if started is None:
        return 0
    return rate * max(1, math.ceil((ended - started) / 60))
