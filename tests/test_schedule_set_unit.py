"""`mseo schedule set` parsing and the monthly window; the end-to-end paths are in the acceptance file."""

from __future__ import annotations

import datetime as dt

import pytest

from mseo import workspace
from mseo.cli import CouldNotRun
from mseo.runner import monthly, schedule, schedule_set
from tests.conftest import edit_config
from tests.fakes import FakeKeychain


def test_parse_builds_only_the_given_paths():
    assert schedule_set.parse("Tue@06:30", None, None) == {
        "$.schedule.weekly.weekday": "Tue", "$.schedule.weekly.time": "06:30"}
    assert schedule_set.parse(None, None, "08:15") == {"$.schedule.monthly.time": "08:15"}
    assert schedule_set.parse(None, "3-10", None) == {
        "$.schedule.monthly.days.first": 3, "$.schedule.monthly.days.last": 10}


@pytest.mark.parametrize("args", [(None, None, None), ("Tue", None, None), (None, "5-5x", None),
                                  (None, "28-29", None), (None, None, "24:00")])
def test_parse_refuses_bad_values(args):
    with pytest.raises(CouldNotRun):
        schedule_set.parse(*args)


def test_the_monthly_window_defaults_and_follows_customer_json(root):
    ws = workspace.open("fx", keychain=FakeKeychain())
    assert schedule.monthly_window(ws) == (range(2, 16), (7, 0))
    edit_config(root, "fx", lambda c: c["schedule"].update(monthly={"days": {"first": 3, "last": 10}, "time": "08:30"}))
    ws = workspace.open("fx", keychain=FakeKeychain())
    assert schedule.monthly_window(ws) == (range(3, 11), (8, 30))
    assert monthly._deadline(ws, "2026-10") == dt.date(2026, 11, 10)


def test_a_reversed_window_by_hand_is_refused_by_the_monthly_job(root):
    edit_config(root, "fx", lambda c: c["schedule"].update(monthly={"days": {"first": 12, "last": 4}}))
    ws = workspace.open("fx", keychain=FakeKeychain())
    assert schedule.monthly_problem(ws)
    with pytest.raises(monthly.MonthlyWindowInvalid):
        monthly.run_monthly(ws, month="2026-10")
