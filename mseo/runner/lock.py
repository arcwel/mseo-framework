"""Locks: one per workspace (never waited for), one machine-wide browser lock (waited for) and the alerts lock around
the watchdog's state file (waited for briefly).

Both are `fcntl.flock` on files under `$MSEO_STATE_DIR/locks/` (default `~/.local/state/mseo/locks/`); the file holds
the holder's pid. The kernel drops a flock when its holder dies, so a crash never leaves a stale lock.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import re
import time
from pathlib import Path

from mseo import private_files

DEFAULT_STATE = "~/.local/state/mseo"
BROWSER_WAIT_S = 2 * 60 * 60
POLL_S = 5.0


def state_dir() -> Path:
    return Path(os.environ.get("MSEO_STATE_DIR") or DEFAULT_STATE).expanduser()


def private_dir(folder: Path | None = None) -> Path:
    """Create `folder` (the state folder itself by default, or a folder inside it) for the operator only: it and
    every folder from the state folder down are 0o700 whatever the umask, and one an older release left 0o755 is
    tightened. The state folder holds job logs, alert state and schedules for every customer, and at umask 022
    another local account could read them (audit 2026-12-06, runner/lock.py:state-dir-default-modes).

    The state folder may be reached through a link (the seal denies both spellings), so the folders are made at its
    real path; a link or a non-folder inside it is refused. OSError when a folder cannot be made or tightened."""
    root = state_dir()
    folder = root if folder is None else Path(folder)
    real_root = Path(os.path.realpath(root))
    inside = Path(os.path.abspath(folder)).relative_to(os.path.abspath(root))  # ValueError: not in the state folder
    try:
        private_files.private_dir(real_root / inside, real_root, what="the state folder")
    except private_files.PrivateFileError as exc:
        raise OSError(str(exc)) from None  # callers of the locks and the state file handle OSError
    return folder


PAID_CHECKS = "open_seo-paid"  # the paid rank-check count shared by every workspace's job (adapters/open_seo.py)
# alerts: the watchdog's state file; schedule: the stored weekly slots (runner/slots.py); setup: one `setup apply` at a time;
# time: the operator's time entries (timelog.py); ship: one `mseo ship` at a time
NAME = re.compile(r"(browser|alerts|schedule|setup|ship|time|open_seo-paid|(ws|monthly|report-send)-[a-z0-9][a-z0-9-]*)")


def _path(name: str) -> Path:
    if not NAME.fullmatch(name):
        raise ValueError(f"not a lock name: {name!r}")
    return private_dir(state_dir() / "locks") / f"{name}.lock"


def holder(name: str) -> int | None:
    """The pid written by the current or last holder of a lock, if any."""
    try:
        text = _path(name).read_text().strip()
    except (OSError, ValueError):
        return None
    return int(text) if text.isdigit() else None


@contextlib.contextmanager
def _flock(name: str, wait_s: float, poll_s: float):
    path = _path(name)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    deadline = time.monotonic() + wait_s
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(min(poll_s, max(0.0, deadline - time.monotonic())) or poll_s)
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        os.fsync(fd)
        try:
            yield True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def workspace_lock(slug: str):
    """Yields True when held, False at once when another job holds it."""
    return _flock(f"ws-{slug}", 0, POLL_S)


def monthly_lock(slug: str):
    """The monthly job's own lock, apart from the weekly job's: yields True when held, False at once otherwise."""
    return _flock(f"monthly-{slug}", 0, POLL_S)


def report_send_lock(slug: str):
    """Held around one customer report send, never waited for: yields True when held, False at once when another send
    of this workspace runs."""
    return _flock(f"report-send-{slug}", 0, POLL_S)


def paid_checks_lock(*, wait_s: float, poll_s: float = 0.05):
    """Held around the read and write of the paid-check count. Yields True when held, False after waiting wait_s."""
    return _flock(PAID_CHECKS, wait_s, poll_s)


def schedule_lock(*, wait_s: float, poll_s: float = 0.05):
    """Held around `schedule generate`'s plan and store of a slot, so two runs never take the same one. Yields True
    when held, False after waiting wait_s."""
    return _flock("schedule", wait_s, poll_s)


def time_lock(*, wait_s: float, poll_s: float = 0.05):
    """Held around `time log`'s read and write of the time entries, so two logs never drop one. Yields True when
    held, False after waiting wait_s."""
    return _flock("time", wait_s, poll_s)


def setup_lock():
    """Held for a whole `setup apply`, never waited for: yields True when held, False at once when another apply runs.
    No child command takes it, so nothing deadlocks."""
    return _flock("setup", 0, POLL_S)


def ship_lock():
    """Held for a whole `mseo ship`, never waited for: yields True when held, False at once when another ship runs."""
    return _flock("ship", 0, POLL_S)


def browser_lock(*, wait_s: float = BROWSER_WAIT_S, poll_s: float = POLL_S):
    """Yields True when held, False after waiting wait_s."""
    return _flock("browser", wait_s, poll_s)
