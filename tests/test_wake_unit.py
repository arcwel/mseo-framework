"""Unit coverage for mseo.runner.wake and mseo.runner.power beyond the acceptance file: the parser, the cover rule,
the uncovered list and the idle-sleep warning. Nothing real runs."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from mseo.runner import power, wake


def block(line: str) -> str:
    return f"Repeating power events:\n{line}\nScheduled power events:\n [0]  wake at 12/01/2026 09:00:00 by 'x'\n"


@pytest.mark.parametrize("line, expected", [
    ("  wakepoweron at 12:00PM every day", wake.Wake("MTWRFSU", "12:00")),
    ("  wake at 11:59PM weekends only", wake.Wake("SU", "23:59")),
    ("  poweron at 6:00AM MTWRF", wake.Wake("MTWRF", "06:00")),
])
def test_parse_twelve_hour_times_and_day_words(line, expected):
    assert wake.parse(block(line)) == expected


def test_a_line_that_is_not_understood_is_unknown():
    with pytest.raises(wake.WakeUnknown):
        wake.parse(block("  wakepoweron at never"))


def test_pmset_that_cannot_run_is_unknown(monkeypatch):
    def boom(*a, **kw):
        raise FileNotFoundError("pmset")

    monkeypatch.setattr(subprocess, "run", boom)
    with pytest.raises(wake.WakeUnknown):
        wake._read_sched()


def test_covers_with_nothing_expected_is_true():
    assert wake.covers(None, None)


def test_uncovered_needs_the_lead_and_every_day_for_a_monthly_job(root, monkeypatch):
    ws = SimpleNamespace(slug="fx")
    monkeypatch.setattr(wake, "scheduled", lambda opened=None: [ws])
    monkeypatch.setattr(wake.schedule, "fire_times", lambda w: {
        "weekly": __import__("datetime").datetime(2026, 11, 30, 6, 0), "signin": None, "monthly": (range(2, 16), (7, 0))})
    cur = wake.Wake("MTWRF", "05:50")
    left = {(u["job"]) for u in wake.uncovered(cur, [ws])}
    assert left == {"monthly"}  # weekly Monday is covered; a monthly job can fall on a weekend
    assert not wake.uncovered(wake.Wake("MTWRFSU", "05:50"), [ws])
    assert {u["job"] for u in wake.uncovered(wake.Wake("MTWRFSU", "05:51"), [ws])} == {"weekly"}


def test_idle_sleep_warning_in_wake_show(root, monkeypatch, capsys):
    from mseo import cli
    from tests.fakes import FakeKeychain

    monkeypatch.setattr(wake, "_read_sched", lambda: "Scheduled power events:\n")
    monkeypatch.setattr(wake, "_pmset", lambda *a: " sleep                5\n")
    assert cli.main(["wake", "show", "--json"], keychain=FakeKeychain()) == 0
    assert "idle-sleep timer is 5 min" in capsys.readouterr().out


def test_hold_awake_does_not_raise_on_an_os_error(monkeypatch, capsys):
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: (_ for _ in ()).throw(PermissionError("no")))
    power.hold_awake()
    assert capsys.readouterr().err.count("\n") == 1
