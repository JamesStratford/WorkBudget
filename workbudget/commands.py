"""Recognise repeated commands, so estimates come from the same work and not just the same tool."""

import hashlib
import json
import re
from pathlib import Path

DIRECTORY = re.compile(r"""[A-Za-z]:[\\/](?:[^\\/:*?"<>|;=\r\n]*[\\/])*""")
INLINE_SCRIPT = ("-c", "/c", "-command", "-encodedcommand", "-e", "--eval")
SCRIPT_RUNNERS = ("npm", "pnpm", "yarn", "bun")
SUBCOMMAND_TOOLS = (*SCRIPT_RUNNERS, "dotnet", "cargo", "go", "deno", "mvn", "gradle", "gradlew",
                    "make", "uv", "git")
TARGET_VERBS = ("build", "test", "publish", "pack", "check", "bench")
PLAIN_WORD = re.compile(r"[\w.-]+")
FILE_NAME = re.compile(r"[\w. -]+\.[A-Za-z][A-Za-z0-9]{0,8}")
LABEL_LENGTH = 80


def tool_name(executable):
    return re.sub(r"\.(exe|cmd|bat|com)$", "", Path(executable).name.casefold())


def label(cmd):
    """Name a command for status and history. Any argument can be a secret, so keep only
    words whose role is known: a subcommand, a module, a script or a build target."""
    tool, args = tool_name(cmd[0]), cmd[1:]
    first = args[0] if args else ""
    if first.casefold() in INLINE_SCRIPT:
        words = [tool, first]
    elif first == "-m" and len(args) > 1 and PLAIN_WORD.fullmatch(args[1]):
        words = [tool, args[1]]
    elif tool in SUBCOMMAND_TOOLS and PLAIN_WORD.fullmatch(first) and first[0] != "-":
        words = [tool, first, *target(tool, first, args[1:2])]
    else:
        words = [tool, *file_name(first)]
    return " ".join(words)[:LABEL_LENGTH]


def target(tool, verb, following):
    for word in following:
        if tool in SCRIPT_RUNNERS and verb in ("run", "run-script"):
            return [word] if re.fullmatch(r"[\w:-]+", word) else []
        if verb in TARGET_VERBS:
            return file_name(word)
    return []


def file_name(arg):
    name = Path(arg).name
    return [name] if arg[:1] != "-" and "://" not in arg and FILE_NAME.fullmatch(name) else []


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
