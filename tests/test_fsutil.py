"""fsutil.read_regular (pentest 2026-11-26 F2): an agent can plant a FIFO, a socket, a directory or a symbolic link
at any workspace path. The reader must refuse each at once and never block."""

import os
import signal
import socket
from contextlib import contextmanager

import pytest

from mseo import fsutil


class Hung(BaseException):
    """Raised by the alarm: a BaseException, so no `except Exception` in the code under test can swallow it."""


@contextmanager
def no_hang(seconds: int = 3):
    def fire(signum, frame):
        raise Hung(f"blocked for {seconds}s")

    old = signal.signal(signal.SIGALRM, fire)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def test_a_regular_file_is_read(tmp_path):
    path = tmp_path / "a.json"
    path.write_bytes(b'{"x": 1}')
    assert fsutil.read_regular(path) == b'{"x": 1}'
    assert fsutil.read_regular(path, limit=3) == b'{"x'


def test_a_fifo_is_refused_without_blocking(tmp_path):
    path = tmp_path / "record.json"
    os.mkfifo(path)
    with no_hang(), pytest.raises(fsutil.NotRegular):
        fsutil.read_regular(path)


def test_a_fifo_is_refused_by_the_hash_too(tmp_path):
    path = tmp_path / "customer.json"
    os.mkfifo(path)
    with no_hang():
        assert fsutil.sha256_file(path) is None


def test_a_directory_is_refused(tmp_path):
    with pytest.raises(fsutil.NotRegular):
        fsutil.read_regular(tmp_path)


def test_a_socket_is_refused(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # a relative name: the temp path is longer than AF_UNIX allows
    path = tmp_path / "s"
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.bind("s")
    except OSError as exc:  # some sandboxes forbid binding a unix socket
        pytest.skip(f"cannot bind a unix socket here: {exc}")
    try:
        with no_hang(), pytest.raises(fsutil.NotRegular):
            fsutil.read_regular(path)
    finally:
        sock.close()


def test_a_device_is_refused():
    with no_hang(), pytest.raises(fsutil.NotRegular):
        fsutil.read_regular("/dev/zero")


@pytest.mark.parametrize("target_kind", ["file", "fifo"])
def test_a_symbolic_link_is_refused_whatever_it_points_at(tmp_path, target_kind):
    target = tmp_path / "elsewhere"
    if target_kind == "file":
        target.write_text("other customer's data")
    else:
        os.mkfifo(target)
    link = tmp_path / "record.json"
    link.symlink_to(target)
    with no_hang(), pytest.raises(fsutil.NotRegular):
        fsutil.read_regular(link)


def test_a_missing_file_is_an_oserror(tmp_path):
    with pytest.raises(FileNotFoundError):
        fsutil.read_regular(tmp_path / "none.json")


def test_a_week_file_fifo_is_refused(tmp_path):
    """The week files (data/weeks/<W>.json) are read by other modules through this helper."""
    weeks = tmp_path / "data" / "weeks"
    weeks.mkdir(parents=True)
    os.mkfifo(weeks / "2026-W47.json")
    with no_hang(), pytest.raises(OSError):
        fsutil.read_regular(weeks / "2026-W47.json")


def test_the_hash_follows_a_link_to_a_regular_file_but_not_to_a_fifo(tmp_path):
    """sha256_file keeps following links (callers check containment); a link to a FIFO still never blocks it."""
    real = tmp_path / "real.tsv"
    real.write_bytes(b"a\tb\n")
    (tmp_path / "link.tsv").symlink_to(real)
    assert fsutil.sha256_file(tmp_path / "link.tsv") == fsutil.sha256_file(real) is not None
    os.mkfifo(tmp_path / "pipe")
    (tmp_path / "pipe-link").symlink_to(tmp_path / "pipe")
    with no_hang():
        assert fsutil.sha256_file(tmp_path / "pipe-link") is None


def test_a_file_over_the_cap_is_refused(tmp_path):
    """One safe reader: read_regular caps a file (32 MB by default) and raises TooLarge, an OSError, above it."""
    path = tmp_path / "big.json"
    path.write_bytes(b"x" * 11)
    assert fsutil.read_regular(path, cap=11) == b"x" * 11
    with pytest.raises(fsutil.TooLarge):
        fsutil.read_regular(path, cap=10)
    assert issubclass(fsutil.TooLarge, OSError)
    assert fsutil.FILE_LIMIT == 32 * 1024 * 1024


def test_the_default_cap_applies_and_none_lifts_it(tmp_path, monkeypatch):
    path = tmp_path / "big.json"
    path.write_bytes(b"x" * 5)
    monkeypatch.setattr(fsutil, "FILE_LIMIT", 4)
    with pytest.raises(fsutil.TooLarge):
        fsutil.read_regular(path)
    assert fsutil.read_regular(path, cap=None) == b"x" * 5


def test_report_read_file_is_read_regular(tmp_path, monkeypatch):
    """report.read_file is a thin wrapper: one implementation of the safe read."""
    from mseo import report

    calls = []
    real = fsutil.read_regular

    def spy(path, **kw):
        calls.append(kw)
        return real(path, **kw)

    monkeypatch.setattr(fsutil, "read_regular", spy)
    (tmp_path / "a.json").write_bytes(b"{}")
    assert report.read_file(tmp_path / "a.json") == b"{}"
    assert calls, "report.read_file must call fsutil.read_regular"
    with pytest.raises(OSError):
        report.read_file(tmp_path / "a.json", limit=1)
    os.mkfifo(tmp_path / "f")
    with no_hang(), pytest.raises(fsutil.NotRegular):
        report.read_file(tmp_path / "f")
