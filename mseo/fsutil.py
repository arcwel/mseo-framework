"""File helpers shared by every module: one atomic writer (JSON or text) and one file hash.

Every derived file (records, sidecars, reports, logs) is written through `write_atomic`: the temp file is opened
with O_CREAT|O_EXCL|O_NOFOLLOW so a symlink planted at the temp or final path is never followed, and the final path
is refused when it is a symlink: a link planted inside a workspace must never redirect an operator-side write to
another customer's file.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import stat
from pathlib import Path


class UnsafePath(OSError):
    """The path to write is, or would be written through, a symbolic link."""


def write_atomic(path: Path, text: str | bytes, *, encoding: str = "utf-8", mode: int | None = None) -> None:
    """Write `text` (or bytes, unchanged) to a temp file next to `path` (never through a link), then os.replace it
    over `path`. With `mode` the file is exactly that mode whatever the umask (0o600 for a private file); without it
    the usual 0o644 minus the umask."""
    path = Path(path)
    if path.is_symlink():
        raise UnsafePath(f"{path} is a symbolic link; refusing to write through it")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    if tmp.is_symlink():
        raise UnsafePath(f"{tmp} is a symbolic link; refusing to write through it")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        tmp.unlink(missing_ok=True)
        fd = os.open(tmp, flags, 0o644 if mode is None else mode)
        if mode is not None:
            os.fchmod(fd, mode)
        if isinstance(text, bytes):
            with os.fdopen(fd, "wb") as fb:
                fb.write(text)
        else:
            with os.fdopen(fd, "w", encoding=encoding) as fh:
                fh.write(text)
        if path.is_symlink():  # raced in after the first check
            raise UnsafePath(f"{path} became a symbolic link; refusing to replace it")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


class NotRegular(OSError):
    """The path to read is not a regular file: a FIFO, socket, device, directory or symbolic link."""


class TooLarge(OSError):
    """The file to read is larger than the reader's cap."""


FILE_LIMIT = 32 * 1024 * 1024  # no file mseo writes into a workspace comes near this; a bigger one is refused
_DEFAULT_CAP = object()


def read_regular(path: Path, *, limit: int | None = None, cap: int | None | object = _DEFAULT_CAP,
                 follow_links: bool = False) -> bytes:
    """A regular file's bytes, never blocking and never through a link at the last component.

    `cap` (FILE_LIMIT, 32 MB, by default; None for no cap) raises TooLarge for a bigger file, so a planted giant
    cannot exhaust the reader's memory. `limit` instead returns at most that many leading bytes.

    An agent can plant anything at a workspace path, and the watchdog reads every workspace in turn, so a FIFO must
    fail at once instead of wedging the reader. The path is lstat-ed first (a link, FIFO, socket, device or directory
    raises NotRegular before any open), then opened O_NONBLOCK|O_NOFOLLOW|O_NOCTTY and fstat-ed: the opened file must
    still be a regular file and the same one lstat saw, so a swap between the two calls is refused too. Links in the
    folders above are the caller's to refuse (Workspace.path does). `follow_links` (sha256_file only) follows a link
    at the last component and still refuses anything that is not a regular file."""
    path = Path(path)
    if cap is _DEFAULT_CAP:
        cap = FILE_LIMIT
    with _open_regular(path, follow_links) as fh:
        if limit is not None:
            return fh.read(limit)
        data = fh.read() if cap is None else fh.read(cap + 1)
    if cap is not None and len(data) > cap:
        raise TooLarge(f"{path.name} is larger than {cap} bytes")
    return data


@contextlib.contextmanager
def _open_regular(path: Path, follow_links: bool = False):
    """The open half of read_regular: a binary file object for a regular file, checked as read_regular says."""
    before = os.stat(path) if follow_links else os.lstat(path)
    if not stat.S_ISREG(before.st_mode):
        raise NotRegular(f"{path} is not a regular file")
    nofollow = 0 if follow_links else getattr(os, "O_NOFOLLOW", 0)
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOCTTY", 0) | nofollow
    try:
        fd = os.open(path, flags)
    except OSError as exc:  # ELOOP: a link swapped in after the lstat
        raise NotRegular(f"{path} cannot be opened as a regular file: {exc.strerror}") from exc
    try:
        now = os.fstat(fd)
        if not stat.S_ISREG(now.st_mode) or (now.st_dev, now.st_ino) != (before.st_dev, before.st_ino):
            raise NotRegular(f"{path} changed while it was opened")
        fh = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    with fh:
        yield fh


def read_regular_text(path: Path, *, encoding: str = "utf-8", errors: str = "strict") -> str:
    """read_regular, decoded: the drop-in for Path.read_text on any workspace file an agent can write. NotRegular and
    TooLarge are OSErrors and a bad encoding is a ValueError, so a caller's existing handlers keep working; a FIFO
    planted at the path is refused at once (pentest 2026-11-26 N1) instead of blocking the operator's job."""
    return read_regular(Path(path)).decode(encoding, errors)


def read_regular_json(path: Path, *, encoding: str = "utf-8") -> object:
    """read_regular_text, then JSON: OSError for a file that is not regular, ValueError for one that is not JSON."""
    return json.loads(read_regular_text(path, encoding=encoding))


def json_text(data: object, *, indent: int | None = 2, ensure_ascii: bool = True) -> str:
    """The exact text write_json_atomic writes, so a caller can hash a file before writing it."""
    return json.dumps(data, indent=indent, ensure_ascii=ensure_ascii) + "\n"


def write_json_atomic(path: Path, data: object, *, indent: int | None = 2, ensure_ascii: bool = True) -> None:
    """Write JSON through write_atomic: a crash or a bad value leaves the previous file whole."""
    write_atomic(path, json_text(data, indent=indent, ensure_ascii=ensure_ascii))


HASH_CHUNK = 1024 * 1024


def sha256_file(path: Path, *, cap: int | None = None) -> str | None:
    """Hex SHA-256 of the file's bytes, or None when it cannot be read, is not a regular file (a FIFO never blocks
    it) or is larger than `cap` bytes. Read in chunks, so a huge file never sits in memory; a workspace caller passes
    cap=FILE_LIMIT so a planted sparse giant is refused from its size alone. A link is followed: callers check
    containment themselves (Workspace.path, Workspace.contains)."""
    digest = hashlib.sha256()
    try:
        with _open_regular(Path(path), follow_links=True) as fh:
            if cap is not None and os.fstat(fh.fileno()).st_size > cap:
                return None
            while chunk := fh.read(HASH_CHUNK):
                digest.update(chunk)
                if cap is not None and fh.tell() > cap:  # grew while it was read
                    return None
    except OSError:
        return None
    return digest.hexdigest()
