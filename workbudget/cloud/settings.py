"""Where the sender keeps its record, and the monthly cap the owner sets."""

import tomllib
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .ledger import MICRO

# Not in %LOCALAPPDATA%: Windows gives a packaged app its own copy of new folders there, so two
# agents from different apps would each keep a record and could each spend the whole cap.
HOME = Path.home() / ".workbudget" / "cloud"

DEFAULT = """\
# The most that rented machines may cost in one calendar month (UTC), in US dollars.
# Only change this yourself. `workbudget cloud` has no command that raises it.
monthly_cap_dollars = 5.00
"""


class SettingsError(Exception):
    pass


def read_cap(home):
    """The monthly cap in millionths of a dollar. Writes the default file on first use."""
    path = Path(home) / "cloud.toml"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(DEFAULT, encoding="utf-8", newline="\n")
    try:
        settings = tomllib.loads(path.read_text(encoding="utf-8-sig"), parse_float=Decimal)
        cap = Decimal(settings["monthly_cap_dollars"]) * MICRO
    except (tomllib.TOMLDecodeError, KeyError, TypeError, InvalidOperation) as error:
        raise SettingsError(f"{path} needs a line like monthly_cap_dollars = 5.00") from error
    if not cap.is_finite() or cap < 0:
        raise SettingsError(f"{path}: monthly_cap_dollars must be zero or more")
    return int(cap)
