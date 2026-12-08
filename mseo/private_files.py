"""Private operator records outside the workspaces root: folders 0o700, files 0o600 whatever the umask, and never a
symbolic link on the way.

Used by the Ads approvals (ads/batch.py), the content approvals (content/approval.py, through batch) and the seal
signing markers (signing.py). Each caller passes its own root folder: a folder outside it is refused, and every
folder from the root down to the record is created or tightened to 0o700. Records are written to a temp file opened
O_EXCL|O_NOFOLLOW, then os.replace; they are read with O_NOFOLLOW|O_NONBLOCK and must be regular files.
"""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path

from mseo.fsutil import json_text

DIR_MODE, FILE_MODE = 0o700, 0o600
NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


class PrivateFileError(Exception):
    """A private record or its folder cannot be used: a symbolic link, a non-folder, a non-regular file, or a path
    outside its root."""


def linked(path: Path, what: str = "private records") -> PrivateFileError:
    return PrivateFileError(f"{path} is a symbolic link; refused ({what} are never read or written through one)")


def private_dir(folder: Path, root: Path, *, what: str = "private records") -> None:
    """Create `folder` (the root or one inside it) and every folder between, mode 0o700; tighten one that exists
    with looser bits. A symbolic link or a non-folder on the way is refused."""
    root, folder = Path(root), Path(folder)
    if folder != root and root not in folder.parents:
        raise PrivateFileError(f"{folder} is not inside the {what} folder {root}")
    root.parent.mkdir(parents=True, exist_ok=True)
    chain = [folder, *[p for p in folder.parents if p == root or root in p.parents]][::-1]
    for d in chain:
        try:
            os.mkdir(d, DIR_MODE)
        except FileExistsError:
            pass
        st = os.lstat(d)
        if stat.S_ISLNK(st.st_mode):
            raise PrivateFileError(f"{d} is a symbolic link; {what} are not kept through one")
        if not stat.S_ISDIR(st.st_mode):
            raise PrivateFileError(f"{d} is not a folder")
        if stat.S_IMODE(st.st_mode) != DIR_MODE:
            os.chmod(d, DIR_MODE)


def write_private(path: Path, data: object, root: Path, *, what: str = "private records") -> None:
    """Write JSON to `path` under `root`, mode 0o600 whatever the umask: a temp file opened with O_EXCL and
    O_NOFOLLOW, then os.replace. A symlink at the path or the temp path is refused (PrivateFileError); other failures
    raise OSError."""
    write_private_text(path, json_text(data), root, what=what)


def write_private_text(path: Path, text: str, root: Path, *, what: str = "private records") -> None:
    """Write `text` to `path` under `root` by the rules of write_private (any text, not only JSON)."""
    write_private_bytes(path, text.encode("utf-8"), root, what=what)


def write_private_bytes(path: Path, data: bytes, root: Path, *, what: str = "private records") -> None:
    """Write `data` to `path` under `root` by the rules of write_private (any bytes: the approved PDF)."""
    path = Path(path)
    private_dir(path.parent, root, what=what)
    tmp = path.with_name(path.name + ".tmp")
    for p in (path, tmp):
        if p.is_symlink():
            raise linked(p, what)
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW, FILE_MODE)
    try:
        os.fchmod(fd, FILE_MODE)
        with os.fdopen(fd, "wb") as fh:
            fd = -1
            fh.write(data)
        if path.is_symlink():  # raced in after the first check
            raise linked(path, what)
        os.replace(tmp, path)
    finally:
        if fd >= 0:
            os.close(fd)
        tmp.unlink(missing_ok=True)


def read_private(path: Path, *, what: str = "private records") -> str:
    """The text of a private record, opened without following a symbolic link (a symlinked record or folder is
    refused with PrivateFileError, a dangling one too: it is never read as missing). FileNotFoundError when there is
    no record; other OSError when it cannot be read."""
    return read_private_bytes(path, what=what).decode("utf-8")


def read_private_bytes(path: Path, *, what: str = "private records") -> bytes:
    """The bytes of a private record by the rules of read_private: no symbolic link, a regular file."""
    path = Path(path)
    if path.parent.is_symlink():
        raise linked(path.parent, what)
    try:
        fd = os.open(path, os.O_RDONLY | NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        if exc.errno == errno.ELOOP or path.is_symlink():
            raise linked(path, what) from None
        raise
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise PrivateFileError(f"{path} is not a regular file; refused")
        return fh.read()
