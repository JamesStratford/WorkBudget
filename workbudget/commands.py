"""Recognise repeated commands, so estimates come from the same work and not just the same tool."""

import hashlib
import json
import re
from pathlib import Path

DIRECTORY = re.compile(r"""[A-Za-z]:[\\/](?:[^\\/:*?"<>|;=\r\n]*[\\/])*""")
INLINE_SCRIPT = ("-c", "/c", "-command", "-encodedcommand", "-e", "--eval")
LABEL_LENGTH = 80


def tool_name(executable):
    return re.sub(r"\.(exe|cmd|bat|com)$", "", Path(executable).name.casefold())


def label(cmd):
    """Name a command for status and history. Option values can hold secrets, so omit them."""
    words = [tool_name(cmd[0])]
    for arg in cmd[1:]:
        if arg.casefold() in INLINE_SCRIPT:
            words.append(arg)
            break
        if arg == "-m" and len(words) == 1:
            continue  # python -m pytest
        if arg.startswith(("-", "/")):
            # The next word may be this option's value.
            break
        words.append(Path(arg).name or arg)
        if len(words) == 3:
            break
    return " ".join(words)[:LABEL_LENGTH]


def project(cwd):
    """Identify a repository and the folder within it, treating its worktrees as one project."""
    cwd = Path(cwd).resolve()
    for root in (cwd, *cwd.parents):
        marker = root / ".git"
        if marker.is_dir():
            return str(root).casefold(), str(cwd.relative_to(root)).casefold()
        if marker.is_file():
            return main_checkout(marker).casefold(), str(cwd.relative_to(root)).casefold()
    return str(cwd).casefold(), ""


def main_checkout(marker):
    try:
        target = marker.read_text(encoding="utf-8").removeprefix("gitdir:").strip()
    except (OSError, UnicodeDecodeError):
        return str(marker.parent)
    git = (marker.parent / target).resolve()
    if git.parent.name == "worktrees":
        return str(git.parent.parent.parent)
    return str(marker.parent)


def fingerprint(cmd, cwd):
    # Agents often write to a fresh output folder. Keep file names but ignore where they live.
    args = [DIRECTORY.sub("", arg) for arg in cmd[1:]]
    data = [project(cwd), tool_name(cmd[0]), args]
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()
