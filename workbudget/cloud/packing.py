"""Put the files a job needs into one archive, without secrets or Windows line endings."""

import fnmatch
import io
import os
import subprocess
import tarfile
from dataclasses import dataclass, field
from pathlib import Path

LIMIT = 5 * 1024**3
SECRET_NAMES = (
    ".env", ".env.*", "*.pem", "*.key", "*.pfx", "*.p12", "*.kdbx", "id_rsa*", "id_ed25519*",
    "id_ecdsa*", "credentials", "credentials.*", "secrets.*", ".netrc", "_netrc", ".npmrc",
    ".pypirc", ".git-credentials",
)
SECRET_EXCEPTIONS = (".env.example", ".env.sample", ".env.template", "*.pub")


class PackingError(Exception):
    pass


@dataclass
class Parcel:
    """Files on this computer by the path they get on the rented machine."""

    files: dict = field(default_factory=dict)
    left_out: list = field(default_factory=list)

    @property
    def size(self):
        return sum(path.stat().st_size for path in self.files.values())


def looks_secret(name):
    name = name.lower()
    if any(fnmatch.fnmatch(name, pattern) for pattern in SECRET_EXCEPTIONS):
        return False
    return any(fnmatch.fnmatch(name, pattern) for pattern in SECRET_NAMES)


def gather(named, root):
    """Collect named files and folders. A path outside `root` lands under its own last name."""
    root, parcel = Path(root).resolve(), Parcel()
    for name in named:
        path = (root / name).resolve()
        if path.is_file():
            if looks_secret(path.name):
                raise PackingError(f"{name} looks like it holds secrets, so it was not sent")
            _add(parcel, _place(path, root), path)
        elif path.is_dir():
            _add_folder(parcel, path, root)
        else:
            raise PackingError(f"{name} does not exist")
    if parcel.size > LIMIT:
        raise PackingError(f"the files come to {parcel.size / 1024**3:.1f} GB; the most is 5 GB")
    return parcel


def _add_folder(parcel, folder, root):
    for path in _wanted_files(folder):
        place = f"{_place(folder, root)}/{path.relative_to(folder).as_posix()}"
        if looks_secret(path.name):
            parcel.left_out.append(place)
        else:
            _add(parcel, place.removeprefix("./"), path)


def _add(parcel, place, path):
    if parcel.files.setdefault(place, path) != path:
        raise PackingError(f"{parcel.files[place]} and {path} would both be sent as {place}")


def _place(path, root):
    if path.is_relative_to(root):
        return path.relative_to(root).as_posix()
    return path.name


def _wanted_files(folder):
    """What Git would keep. A folder that Git ignores was named on purpose, so send it whole."""
    listed = subprocess.run(
        ["git", "-C", str(folder), "ls-files", "-co", "--exclude-standard", "-z", "."],
        capture_output=True, check=False,
    )
    if listed.returncode == 0 and listed.stdout:
        paths = [folder / name for name in os.fsdecode(listed.stdout).split("\0") if name]
    else:
        paths = [path for path in folder.rglob("*")
                 if ".git" not in path.relative_to(folder).parts]
    return sorted({path for path in paths if path.is_file()})


def write_archive(parcel, target):
    """Uncompressed, so a second upload of nearly the same files only sends what changed."""
    with tarfile.open(target, "w") as archive:
        for place, path in sorted(parcel.files.items()):
            entry = tarfile.TarInfo(place)
            entry.mtime = int(path.stat().st_mtime)
            if path.suffix == ".sh":
                content = path.read_bytes().replace(b"\r\n", b"\n")
                entry.size, entry.mode = len(content), 0o755
                archive.addfile(entry, io.BytesIO(content))
                continue
            with path.open("rb") as content:
                entry.mode = 0o755 if content.read(2) == b"#!" else 0o644
                entry.size = content.seek(0, os.SEEK_END)
                content.seek(0)
                archive.addfile(entry, content)
