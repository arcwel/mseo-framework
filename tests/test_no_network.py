"""Audit 2026-11-22 L2: no test reaches the network, and one that tries fails instead of passing on a swallowed error.

The guard is the autouse `_no_real_network` fixture in tests/conftest.py; the isolation suite has its own in
tests/isolation/sitecustomize.py and asserts on it per command (`Tree.network`)."""

from __future__ import annotations

import socket

import pytest

pytest_plugins = ["pytester"]

INNER = """
import socket, urllib.error, urllib.request

def test_swallows_a_lookup():
    try:
        urllib.request.urlopen("https://example.invalid/", timeout=1)
    except urllib.error.URLError:
        pass

def test_swallows_a_connect_to_an_address():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.connect(("192.0.2.1", 443))  # an IP literal: no name lookup ever happens
    except OSError:
        pass
    finally:
        s.close()

def test_stays_local():
    assert 1 + 1 == 2
"""


def test_a_test_that_swallows_a_network_error_still_fails(pytester):
    pytester.makeconftest("from tests.conftest import _no_real_network  # noqa: F401\n")
    pytester.makepyfile(INNER)
    result = pytester.runpytest_inprocess("-p", "no:cacheprovider")
    result.assert_outcomes(passed=3, errors=2)  # the bodies passed; the guard failed two of them afterwards
    out = result.stdout.str()
    assert "fake the transport instead" in out and "example.invalid" in out and "192.0.2.1" in out


def test_loopback_lookups_and_connections_still_work():
    assert socket.getaddrinfo("127.0.0.1", 9)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(2)
        with pytest.raises(OSError):  # nothing listens there: the point is that the guard let the attempt through
            s.connect(("127.0.0.1", 9))
        assert s.connect_ex(("127.0.0.1", 9)) != 0


@pytest.mark.parametrize("host", [None, "", "0.0.0.0", "::"])
def test_a_passive_bind_address_is_not_a_network_call(host):
    """The guard passes these through to the real lookup. Whether the C library then accepts the address is its
    own business (glibc refuses "", macOS does not), so only the guard's own refusal counts as a failure."""
    try:
        socket.getaddrinfo(host, 0, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE)
    except socket.gaierror as exc:
        assert "tests make no network calls" not in str(exc)
