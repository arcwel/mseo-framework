"""`mseo time log` and `mseo time summary`: operator minutes per customer per ISO week against the weekly target
(docs/egm/local-growth/concepts_brief.md: about 2 hours of the operator's time per client per week)."""

from __future__ import annotations

import json
import stat

import pytest

from mseo import cli
from tests.fakes import FakeKeychain


@pytest.fixture(autouse=True)
def _a_fixed_today(monkeypatch):
    monkeypatch.setenv("MSEO_TODAY", "2026-12-20")  # a day cannot be logged ahead of time


def run(*argv):
    return cli.main(list(argv), keychain=FakeKeychain())


def summary(capsys, *argv):
    capsys.readouterr()
    assert run("time", "summary", "--json", *argv) == 0
    return json.loads(capsys.readouterr().out)


def test_logged_minutes_show_up_in_that_customers_week(root, capsys):
    assert run("time", "log", "--workspace", "fx", "--minutes", "45", "--date", "2026-12-05") == 0
    weeks = summary(capsys)["weeks"]
    assert weeks == [{"workspace": "fx", "week": "2026-W49", "minutes": 45, "target_minutes": 120, "over_target": False}]


def test_a_week_sums_its_entries_and_a_monday_starts_the_next_week(root, capsys):
    for day, minutes in (("2026-11-30", "50"), ("2026-12-06", "80"), ("2026-12-07", "30")):  # Mon, Sun, next Mon
        assert run("time", "log", "--workspace", "fx", "--minutes", minutes, "--date", day) == 0
    weeks = {w["week"]: w for w in summary(capsys)["weeks"]}
    assert weeks["2026-W49"]["minutes"] == 130 and weeks["2026-W49"]["over_target"] is True
    assert weeks["2026-W50"]["minutes"] == 30 and weeks["2026-W50"]["over_target"] is False


def test_each_customer_has_its_own_weeks(root, capsys):
    assert run("time", "log", "--workspace", "fx", "--minutes", "20", "--date", "2026-12-05") == 0
    assert run("time", "log", "--workspace", "fy", "--minutes", "70", "--date", "2026-12-05") == 0
    assert [(w["workspace"], w["minutes"]) for w in summary(capsys)["weeks"]] == [("fx", 20), ("fy", 70)]


def test_the_text_summary_says_which_week_is_over_the_target(root, capsys):
    assert run("time", "log", "--workspace", "fx", "--minutes", "150", "--date", "2026-12-05") == 0
    capsys.readouterr()
    assert run("time", "summary") == 0
    assert "fx 2026-W49: 150 of 120 min, 30 over" in capsys.readouterr().out


def test_bad_minutes_date_or_note_are_refused_and_nothing_is_stored(root, capsys):
    for bad in (["--minutes", "0"], ["--minutes", "1441"], ["--minutes", "30", "--date", "2026-13-01"],
                ["--minutes", "30", "--note", "line one\nline two"], ["--minutes", "30", "--note", "x" * 201]):
        assert run("time", "log", "--workspace", "fx", *bad) == 3, bad
    assert summary(capsys)["weeks"] == []


def test_a_dry_run_shows_the_entry_and_stores_nothing(root, capsys):
    assert run("time", "log", "--workspace", "fx", "--minutes", "30", "--date", "2026-12-05", "--dry-run", "--json") == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["status"] == "dry-run" and shown["entry"]["minutes"] == 30
    assert summary(capsys)["weeks"] == []


def test_an_unknown_customer_cannot_be_logged(root, capsys):
    assert run("time", "log", "--workspace", "nosuch", "--minutes", "30") == 3
    assert summary(capsys)["weeks"] == []


def test_the_store_is_private_operator_state_outside_every_workspace(root, capsys):
    from mseo import timelog

    assert run("time", "log", "--workspace", "fx", "--minutes", "30", "--date", "2026-12-05") == 0
    store = timelog.path()
    assert root not in store.parents
    assert stat.S_IMODE(store.stat().st_mode) == 0o600 and stat.S_IMODE(store.parent.stat().st_mode) == 0o700


def test_a_damaged_store_stops_log_and_summary_and_is_left_as_it_was(root, capsys):
    from mseo import timelog

    assert run("time", "log", "--workspace", "fx", "--minutes", "30", "--date", "2026-12-05") == 0
    for damaged in ("not json", '{"schema": "mseo.time/1", "entries": [{"workspace": "fx", "date": "soon", "minutes": 5}]}'):
        timelog.path().write_text(damaged)
        assert run("time", "log", "--workspace", "fx", "--minutes", "10", "--date", "2026-12-05") == 3
        assert run("time", "summary") == 3
        assert timelog.path().read_text() == damaged


def test_weeks_limits_how_many_weeks_each_customer_shows_newest_first_kept(root, capsys):
    for day in ("2026-11-23", "2026-11-30", "2026-12-07"):  # W48, W49, W50
        assert run("time", "log", "--workspace", "fx", "--minutes", "10", "--date", day) == 0
    assert [w["week"] for w in summary(capsys, "--weeks", "2")["weeks"]] == ["2026-W49", "2026-W50"]
    assert run("time", "summary", "--weeks", "0") == 3


def test_a_day_must_be_written_in_full_and_cannot_be_after_today(root, capsys, monkeypatch):
    monkeypatch.setenv("MSEO_TODAY", "2026-12-05")
    for bad in ("20261205", "2026-W49", "2026-W49-6", "", "2026-12-06", "2062-12-05"):
        assert run("time", "log", "--workspace", "fx", "--minutes", "30", "--date", bad) == 3, bad
    assert summary(capsys)["weeks"] == []
    assert run("time", "log", "--workspace", "fx", "--minutes", "30") == 0  # no --date: MSEO_TODAY's day
    assert [w["week"] for w in summary(capsys)["weeks"]] == ["2026-W49"]


def test_a_stored_customer_name_that_is_not_a_slug_is_a_damaged_store(root, capsys):
    from mseo import timelog

    assert run("time", "log", "--workspace", "fx", "--minutes", "30", "--date", "2026-12-05") == 0
    damaged = json.dumps({"schema": "mseo.time/1", "entries": [
        {"workspace": "fx\u001b[31m\nsecond line", "date": "2026-12-05", "minutes": 5, "note": ""}]})
    timelog.path().write_text(damaged)
    capsys.readouterr()
    assert run("time", "summary") == 3
    assert "second line" not in capsys.readouterr().out


def test_the_store_is_the_time_log_in_the_state_folder_and_never_a_symbolic_link(root, capsys, tmp_path, monkeypatch):
    state = tmp_path / "operator-state"
    monkeypatch.setenv("MSEO_STATE_DIR", str(state))
    assert run("time", "log", "--workspace", "fx", "--minutes", "30", "--date", "2026-12-05") == 0
    store = state / "time" / "log.json"
    assert json.loads(store.read_text())["entries"][0]["minutes"] == 30
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_text(store.read_text())
    store.unlink()
    store.symlink_to(elsewhere)
    before = elsewhere.read_text()
    assert run("time", "log", "--workspace", "fx", "--minutes", "10", "--date", "2026-12-05") == 3
    assert run("time", "summary") == 3
    assert elsewhere.read_text() == before and store.is_symlink()


def test_weeks_limits_each_customer_on_its_own(root, capsys):
    for slug, days in (("fx", ("2026-11-23", "2026-11-30", "2026-12-07")), ("fy", ("2026-11-02",))):
        for day in days:
            assert run("time", "log", "--workspace", slug, "--minutes", "10", "--date", day) == 0
    shown = [(w["workspace"], w["week"]) for w in summary(capsys, "--weeks", "1")["weeks"]]
    assert shown == [("fx", "2026-W50"), ("fy", "2026-W45")]


def test_new_years_day_can_belong_to_the_last_week_of_the_year_before(root, capsys, monkeypatch):
    monkeypatch.setenv("MSEO_TODAY", "2027-01-10")
    assert run("time", "log", "--workspace", "fx", "--minutes", "25", "--date", "2027-01-01") == 0  # a Friday
    assert [w["week"] for w in summary(capsys)["weeks"]] == ["2026-W53"]


def test_a_second_log_waits_its_turn_and_gives_up_without_storing(root, capsys, monkeypatch):
    from mseo import timelog
    from mseo.runner import lock

    monkeypatch.setattr(timelog, "LOCK_WAIT_S", 0.0)
    with lock.time_lock(wait_s=0.0) as held:
        assert held
        assert run("time", "log", "--workspace", "fx", "--minutes", "30", "--date", "2026-12-05") == 3
    assert summary(capsys)["weeks"] == []
    assert run("time", "log", "--workspace", "fx", "--minutes", "30", "--date", "2026-12-05") == 0


def test_a_stored_note_that_could_not_have_been_logged_is_a_damaged_store(root, capsys):
    from mseo import timelog

    assert run("time", "log", "--workspace", "fx", "--minutes", "30", "--date", "2026-12-05", "--note", "weekly review") == 0
    for note in ("\u001b[2J\nlogged 9999 min for fy", "x" * 201, 7):
        damaged = json.dumps({"schema": "mseo.time/1", "entries": [
            {"workspace": "fx", "date": "2026-12-05", "minutes": 5, "note": note}]})
        timelog.path().write_text(damaged)
        assert run("time", "log", "--workspace", "fx", "--minutes", "10", "--date", "2026-12-05") == 3
        assert run("time", "summary") == 3
        assert timelog.path().read_text() == damaged


def test_a_state_folder_inside_a_workspace_is_refused_and_nothing_is_written_there(root, capsys, monkeypatch):
    for state in ("rel-state", str(root / "fx" / "state")):
        monkeypatch.setenv("MSEO_STATE_DIR", state)
        monkeypatch.chdir(root / "fx")
        assert run("time", "log", "--workspace", "fx", "--minutes", "5", "--date", "2026-12-05") == 3
        assert not (root / "fx" / "rel-state").exists() and not (root / "fx" / "state").exists()
