"""Capacity (docs/designs/capacity.md, Recommendation steps 1-3 and the doctor line): a stored slot per workspace in
operator state (runner/slots.py), a capacity refusal in `schedule generate`, and two lanes (only a workspace with a
browser source takes a browser slot)."""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import stat
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from mseo import cli, doctor, watchdog, workspace
from mseo.runner import lock, schedule, slots
from tests.conftest import SYNTHETIC, browser_only, edit_config
from tests.fakes import FakeKeychain

NOW = dt.datetime(2026, 11, 10, 17, 0, tzinfo=dt.timezone.utc)  # a Tuesday
LA, NY = "America/Los_Angeles", "America/New_York"


@pytest.fixture
def agents(root, tmp_path, monkeypatch):
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "state"))
    folder = tmp_path / "LaunchAgents"
    monkeypatch.setenv("MSEO_LAUNCH_AGENTS", str(folder))
    calls = []
    monkeypatch.setattr(schedule, "launchctl", lambda *a: calls.append(a) or 0)  # never the real launchctl
    return SimpleNamespace(dir=folder, calls=calls, root=root, state=tmp_path / "state")


def _add(root, slug, *, browser=True, change=None):
    """A new synthetic workspace `slug`, a copy of fx; on the browser path unless browser=False (fx ships API-only)."""
    shutil.copytree(SYNTHETIC / "fx", root / slug)

    def edit(c):
        c["slug"] = slug
        if browser:
            browser_only(c)
        if change:
            change(c)
    edit_config(root, slug, edit)


def _open(slug):
    return workspace.open(slug, keychain=FakeKeychain())


def _gen(slug, *argv):
    return cli.main(["schedule", "generate", "--workspace", slug, *argv], keychain=FakeKeychain())


def _put(slug, slot, *, lane="browser", weekday="Mon"):
    slots.store(slug, {"weekday": weekday, "lane": lane, "slot": slot})


def _put_raw(data):
    slots.path().parent.mkdir(parents=True, exist_ok=True)
    slots.path().write_text(json.dumps(data) if not isinstance(data, str) else data)


def _stored(slug):
    return (slots._load()[0].get(slug) or {}).get("slot")


def _entry(slug):
    return slots._load()[0].get(slug)


def _plists(folder, slug):
    return {p.name: p.read_bytes() for p in sorted(folder.glob(f"com.mseo.{slug}.*.plist"))}


def _weekly(weekday=None, time=None, tz=None):
    def change(c):
        if weekday:
            c["schedule"]["weekly"]["weekday"] = weekday
        if time:
            c["schedule"]["weekly"]["time"] = time
        if tz:
            c["timezone"] = tz
    return change


def _base(ws):
    weekly = ws.config["schedule"]["weekly"]
    hh, mm = (int(x) for x in weekly["time"].split(":"))
    day = schedule.REFERENCE_MONDAY + dt.timedelta(days=schedule.WEEKDAYS.index(weekly["weekday"]))
    return dt.datetime.combine(day, dt.time(hh, mm), tzinfo=ZoneInfo(ws.config["timezone"]))


def _capacity():
    start, end = schedule.BROWSER_WINDOW
    return (end.hour * 60 + end.minute - start.hour * 60 - start.minute) // schedule.GAP_MIN


def _item(ws, check):
    return {c["check"]: c for c in doctor.run(ws, chrome_state=ws.root / "none").checks}[check]


# ------------------------------------------------------------------ the stored slot lives in operator state (B)

def test_customer_json_has_no_slot_field(root):
    edit_config(root, "fx", lambda c: c["schedule"].update(slot=0))
    with pytest.raises(workspace.ConfigInvalid):
        _open("fx")


def test_generate_stores_the_slot_privately_and_never_writes_customer_json(agents):
    _add(agents.root, "gb")
    before = (agents.root / "gb" / "customer.json").read_bytes()
    assert _gen("gb") == 0
    assert (agents.root / "gb" / "customer.json").read_bytes() == before
    assert _entry("gb") == {"weekday": "Mon", "lane": "browser", "slot": 0}
    assert stat.S_IMODE(os.stat(slots.path()).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(slots.root()).st_mode) == 0o700


def test_a_symlinked_store_is_refused_and_its_target_left_alone(agents, tmp_path):
    _add(agents.root, "gb")
    target = tmp_path / "elsewhere.json"
    target.write_text("{}")
    slots.root().mkdir(parents=True)
    slots.path().symlink_to(target)
    assert _gen("gb") == 3
    assert target.read_text() == "{}"


def test_a_stored_slot_places_a_browser_workspace_one_gap_per_slot(agents):
    edit_config(agents.root, "fx", browser_only)
    _put("fx", 2)
    ws = _open("fx")
    assert schedule.takes_browser(ws)
    assert schedule.slot(ws) - _base(ws) == dt.timedelta(minutes=2 * schedule.GAP_MIN)


def test_a_stored_slot_places_an_api_only_workspace_a_few_minutes_apart(agents):
    _put("fx", 2, lane="api")
    ws = _open("fx")
    assert not schedule.takes_browser(ws)
    assert schedule.API_GAP_MIN < schedule.GAP_MIN
    assert schedule.slot(ws) - _base(ws) == dt.timedelta(minutes=2 * schedule.API_GAP_MIN)


def test_a_workspace_with_no_stored_slot_keeps_todays_computed_slot(agents):
    ws = _open("fy")  # second in slug order
    assert schedule.slot(ws) - _base(ws) == dt.timedelta(minutes=schedule.GAP_MIN)


def test_generate_assigns_the_lowest_free_slot_and_leaves_the_others(agents):
    _add(agents.root, "ga")
    _add(agents.root, "gc")
    _add(agents.root, "gt", change=_weekly(weekday="Tue"))
    _add(agents.root, "gb")
    _put("ga", 0)
    _put("gc", 2)
    assert _gen("gb") == 0
    assert _stored("gb") == 1
    assert _gen("gt") == 0
    assert _stored("gt") == 0  # Tuesday 06:00 overlaps nothing on Monday
    assert (_stored("ga"), _stored("gc")) == (0, 2)


def test_generate_keeps_a_stored_slot_that_is_still_free(agents):
    _add(agents.root, "ga")
    _put("ga", 3)
    assert _gen("ga") == 0
    assert _stored("ga") == 3


def test_generate_moves_a_stored_slot_another_workspace_holds(agents):
    _add(agents.root, "ga")
    _add(agents.root, "gb")
    _put("ga", 0)
    _put("gb", 0)
    assert _gen("gb") == 0
    assert _stored("gb") == 1 and _stored("ga") == 0


def test_dry_run_stores_nothing_writes_no_plist_and_json_says_what_it_would_take(agents, capsys):
    _add(agents.root, "gb")
    assert _gen("gb", "--dry-run", "--json") == 0
    out = json.loads(capsys.readouterr().out)
    assert (out["slot"], out["lane"], out["slot_written"]) == (0, "browser", False)
    assert _entry("gb") is None
    assert not list(agents.dir.glob("*.plist"))


def test_adding_a_workspace_leaves_every_other_workspaces_plists_byte_for_byte_unchanged(agents):
    root = agents.root
    for slug in ("gm", "gp"):
        _add(root, slug)
    for slug in ("fx", "fy", "gm", "gp"):
        assert _gen(slug) == 0
    before = {slug: _plists(agents.dir, slug) for slug in ("fx", "fy", "gm", "gp")}
    _add(root, "fa")  # sorts first: under the computed order it would move every workspace by one gap
    _add(root, "gn")  # sorts between gm and gp
    for slug in ("fa", "gn", "fx", "fy", "gm", "gp"):
        assert _gen(slug) == 0
    assert {slug: _plists(agents.dir, slug) for slug in ("fx", "fy", "gm", "gp")} == before


def test_generate_says_nothing_about_the_seal(agents, capsys):
    _add(agents.root, "gb")
    assert _gen("gb") == 0
    assert "seal" not in capsys.readouterr().out


def test_unloading_every_job_frees_the_slot(agents):
    _add(agents.root, "gb")
    assert _gen("gb") == 0
    assert _gen("gb", "--unload") == 0
    assert _entry("gb") is None


# ------------------------------------------------------------------ H1: a stored slot is bounded

def test_an_overflow_sized_slot_is_ignored_and_cannot_crash_slot_or_run_weekly(agents, monkeypatch, capsys):
    _put_raw({"fx": {"weekday": "Mon", "lane": "api", "slot": 10 ** 300}})
    ws = _open("fx")
    assert schedule.slot(ws) - _base(ws) == dt.timedelta(minutes=0)  # fx is first: the computed slot
    schedule.last_slot(ws, NOW), schedule.next_slot(ws, NOW), schedule.weekly_plist(ws)
    assert schedule.slots_between(ws, NOW - dt.timedelta(days=30), NOW)
    monkeypatch.setenv("MSEO_NOW", NOW.isoformat())
    cli.main(["run", "weekly", "--workspace", "fx"], keychain=FakeKeychain())
    assert "Overflow" not in capsys.readouterr().err


@pytest.mark.parametrize("lane", ["browser", "api"])
def test_the_bound_keeps_the_offset_under_a_week(lane):
    top = slots.max_slot(lane)
    assert top * slots.UNIT_MIN[lane] < slots.WEEK_MIN <= (top + 1) * slots.UNIT_MIN[lane]
    assert slots.problem({"weekday": "Mon", "lane": lane, "slot": top}) is None
    assert slots.problem({"weekday": "Mon", "lane": lane, "slot": top + 1})


@pytest.mark.parametrize("bad", [-1, True, "2", 1.5, None])
def test_a_malformed_slot_is_ignored(agents, bad):
    _put_raw({"fy": {"weekday": "Mon", "lane": "api", "slot": bad}})
    ws = _open("fy")
    assert schedule.slot(ws) - _base(ws) == dt.timedelta(minutes=schedule.GAP_MIN)


def test_a_bad_entry_fails_its_own_doctor_line_without_naming_others(agents):
    _put_raw({"fx": {"weekday": "Mon", "lane": "api", "slot": 10 ** 30}, "fy": {"weekday": "Mon", "lane": "api",
                                                                               "slot": 0}})
    item = _item(_open("fx"), doctor.STORED_SLOT)
    assert not item["ok"] and "computed slot" in item["detail"] and "fy" not in item["detail"]
    assert _item(_open("fy"), doctor.STORED_SLOT)["ok"]


def test_a_bad_entry_is_an_operator_finding_in_the_watchdog(agents, tmp_path, monkeypatch):
    cfg = tmp_path / "alerts.toml"
    cfg.write_text('to = "operator@ops.example"\nfrom = "alerts@ops.example"\ntimezone = "America/Los_Angeles"\n')
    monkeypatch.setenv("MSEO_ALERTS_CONFIG", str(cfg))
    _put_raw({"fx": {"weekday": "Mon", "lane": "api", "slot": -4}})
    found = [f for f in watchdog.operator_findings() if f["condition"] == "schedule_slot"]
    assert len(found) == 1 and "fx" in found[0]["detail"]


def test_an_unreadable_store_is_ignored_reported_and_never_overwritten(agents):
    _put_raw("not json")
    ws = _open("fy")
    assert schedule.slot(ws) - _base(ws) == dt.timedelta(minutes=schedule.GAP_MIN)
    assert slots.problems() and "not JSON" in slots.problems()[0]
    assert _gen("fy") == 3
    assert slots.path().read_text() == "not json"


def test_an_api_slot_above_the_bound_is_placed_again(agents):
    _put_raw({"fx": {"weekday": "Mon", "lane": "api", "slot": slots.max_slot("api") + 1}})
    assert _gen("fx") == 0
    assert _stored("fx") == 0


# ------------------------------------------------------------------ M2: a lane change

def test_the_stored_lanes_unit_holds_until_generate_runs_again(agents):
    _put("fx", 2, lane="api")
    edit_config(agents.root, "fx", browser_only)  # fx now signs in through Chrome
    ws = _open("fx")
    assert schedule.slot(ws) - _base(ws) == dt.timedelta(minutes=2 * schedule.API_GAP_MIN)
    item = _item(ws, doctor.STORED_SLOT)
    assert not item["ok"] and "mseo schedule generate" in item["detail"]
    _add(agents.root, "ga")
    _put("ga", 0)
    assert _gen("fx") == 0
    assert _entry("fx") == {"weekday": "Mon", "lane": "browser", "slot": 1}
    assert _item(_open("fx"), doctor.STORED_SLOT)["ok"]


# ------------------------------------------------------------------ the capacity refusal (B)

def test_the_window_is_six_to_noon_and_holds_four_browser_slots():
    assert schedule.BROWSER_WINDOW == (dt.time(6, 0), dt.time(12, 0))
    assert _capacity() == 4


def test_generate_refuses_a_browser_slot_that_does_not_fit_the_window_and_names_it(agents, capsys):
    for n in range(_capacity()):
        _add(agents.root, f"g{n}")
        _put(f"g{n}", n)
    _add(agents.root, "gz")
    assert _gen("gz") == 1
    assert "gz" in capsys.readouterr().out
    assert _entry("gz") is None
    assert not list(agents.dir.glob("com.mseo.gz.*"))


def test_the_refusal_names_the_workspaces_outside_and_still_warns(agents, capsys):
    _add(agents.root, "gl")
    _put("gl", _capacity() + 1)  # already outside, e.g. after the window was narrowed
    for n in range(_capacity()):
        _add(agents.root, f"g{n}")
        _put(f"g{n}", n)
    _add(agents.root, "gz")
    (agents.root / "gq").mkdir()  # a workspace still being set up: no customer.json
    assert _gen("gz", "--json") == 1
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "refused" and out["outside_window"] == ["gl", "gz"]
    assert _gen("gz") == 1
    text = capsys.readouterr().out
    assert "no stored slot" in text and "gq" in text  # fx and fy are unplaced; gq did not open


def test_a_later_base_time_leaves_fewer_slots(agents):
    _add(agents.root, "ga", change=_weekly(time="10:30"))
    _add(agents.root, "gb", change=_weekly(time="10:30"))
    assert _gen("ga") == 0
    assert _gen("gb") == 1  # 12:00 ends the window: a second 90-minute slot from 10:30 does not fit


# ------------------------------------------------------------------ M3: collisions on machine time

def test_a_browser_slot_in_another_zone_that_overlaps_is_moved(agents):
    _add(agents.root, "ga", change=_weekly(time="06:00", tz=LA))  # 06:00 Los Angeles is 09:00 New York
    _add(agents.root, "gb", change=_weekly(time="09:00", tz=NY))
    _put("ga", 0)
    assert _gen("gb") == 0
    assert _stored("gb") == 1
    a, b = schedule.slot(_open("ga")), schedule.slot(_open("gb"))
    assert abs(a - b) >= dt.timedelta(minutes=schedule.GAP_MIN)


def test_the_same_slot_number_in_another_zone_that_does_not_overlap_is_kept(agents):
    _add(agents.root, "ga", change=_weekly(time="06:00", tz=LA))
    _add(agents.root, "gb", change=_weekly(time="06:00", tz=NY))  # three hours earlier on the machine clock
    _put("ga", 0)
    assert _gen("gb") == 0
    assert _stored("gb") == 0


def test_a_browser_slot_on_another_weekday_string_that_overlaps_is_moved(agents):
    """Tuesday 06:00 on Kiritimati (UTC+14) is Monday 16:00 UTC, inside a Los Angeles Monday 07:30 slot."""
    _add(agents.root, "ga", change=_weekly(weekday="Mon", time="06:00", tz=LA))
    _add(agents.root, "gb", change=_weekly(weekday="Tue", time="06:00", tz="Pacific/Kiritimati"))
    _put("ga", 1)  # Mon 07:30 PST: Mon 15:30-17:00 UTC
    assert _gen("gb") == 0
    assert _stored("gb") == 1  # Tue 07:30 there is Mon 17:30 UTC, clear of ga
    a, b = schedule.slot(_open("ga")), schedule.slot(_open("gb"))
    assert abs(a - b) >= dt.timedelta(minutes=schedule.GAP_MIN)


# ------------------------------------------------------------------ L4 and L5: store after apply, under a lock

def test_a_failed_apply_stores_no_slot(agents, monkeypatch):
    _add(agents.root, "gb")

    def boom(plist, *, mode):
        raise RuntimeError("launchctl bootstrap failed")
    monkeypatch.setattr(schedule, "apply", boom)
    assert _gen("gb", "--load") == 3
    assert _entry("gb") is None


def test_generate_waits_for_the_schedule_lock_and_gives_up_without_storing(agents, monkeypatch):
    _add(agents.root, "gb")
    monkeypatch.setattr(slots, "LOCK_WAIT_S", 0.1)
    with lock.schedule_lock(wait_s=0) as held:
        assert held
        assert _gen("gb") == 3
    assert _entry("gb") is None


# ------------------------------------------------------------------ two lanes (C)

def test_an_api_only_workspace_takes_no_browser_slot(agents):
    for n in range(_capacity()):
        _add(agents.root, f"g{n}")
        _put(f"g{n}", n)
    _add(agents.root, "gz", browser=False)
    assert _gen("gz") == 0  # the browser lane is full, but an API-only job never waits for Chrome
    assert _entry("gz") == {"weekday": "Mon", "lane": "api", "slot": 0}
    _add(agents.root, "gy", browser=False)
    assert _gen("gy") == 0
    assert _stored("gy") == 1
    assert schedule.slot(_open("gy")) - schedule.slot(_open("gz")) == dt.timedelta(minutes=schedule.API_GAP_MIN)


def test_browser_slots_are_numbered_without_the_api_only_workspaces(agents):
    _add(agents.root, "ga", browser=False)
    _add(agents.root, "gb", browser=False)
    _put("ga", 0, lane="api")
    _put("gb", 1, lane="api")
    _add(agents.root, "gc")
    assert _gen("gc") == 0
    assert _stored("gc") == 0


def test_the_lane_is_the_sign_in_job_test():
    """`takes_browser` is the test workspace_plists uses for the sign-in plist, not a second copy of it."""
    import inspect

    assert "takes_browser(ws)" in inspect.getsource(schedule.workspace_plists)


# ------------------------------------------------------------------ the watchdog follows the stored slot

@pytest.fixture
def wd(agents, tmp_path, monkeypatch):
    cfg = tmp_path / "alerts.toml"
    cfg.write_text('to = "operator@ops.example"\nfrom = "alerts@ops.example"\ntimezone = "America/Los_Angeles"\n')
    monkeypatch.setenv("MSEO_ALERTS_CONFIG", str(cfg))
    monkeypatch.setattr(doctor, "blocking_checks", lambda ws, **kw: [])
    monkeypatch.setattr(watchdog, "operator_findings", lambda: [])
    return agents


def _healthy(ws, now):
    from tests.test_watchdog import _outcome, _record

    slot = schedule.last_slot(ws, now)
    _outcome(ws, "ok", started=slot + dt.timedelta(minutes=2), scheduled_for=slot)
    for s in watchdog.scheduled_sources(ws):
        _record(ws, s, "ok", started=slot + dt.timedelta(minutes=5))


def test_a_new_workspace_raises_no_not_run_or_late_for_the_others(wd):
    _add(wd.root, "gm")
    _add(wd.root, "gp")
    names = ("fx", "fy", "gm", "gp")
    for slug in names:
        assert _gen(slug) == 0
    later = NOW + dt.timedelta(days=7)
    for slug in names:
        _healthy(_open(slug), later)
    _add(wd.root, "fa")  # sorts first
    assert _gen("fa") == 0
    bad = {(f["workspace"], f["condition"]) for f in watchdog.scan(later) if f["condition"] in ("not_run", "late")}
    assert not [b for b in bad if b[0] in names], bad


# ------------------------------------------------------------------ visibility (A, M1)

def test_doctor_counts_the_browser_lane_without_naming_any_workspace(root):
    _add(root, "ga")
    _add(root, "gb", change=_weekly(weekday="Tue"))
    item = _item(_open("fx"), doctor.BROWSER_LANE)
    assert item["ok"] and item["detail"].startswith("2 workspace(s)")
    for slug in ("ga", "gb", "fx", "fy"):
        assert slug not in item["detail"]


def test_doctor_says_so_when_no_workspace_takes_a_browser_slot(root):
    item = _item(_open("fx"), doctor.BROWSER_LANE)
    assert item["ok"] and item["detail"].startswith("0 workspace(s)")


def test_schedule_status_names_every_workspace_for_the_operator(agents, capsys):
    _add(agents.root, "ga")
    assert _gen("ga") == 0
    capsys.readouterr()
    assert cli.main(["schedule", "status", "--json"], keychain=FakeKeychain()) == 0
    out = json.loads(capsys.readouterr().out)
    rows = {r["workspace"]: r for r in out["workspaces"]}
    assert rows["ga"]["lane"] == "browser" and rows["ga"]["slot"] == 0 and rows["ga"]["stored"]
    assert rows["fx"]["lane"] == "api" and rows["fx"]["stored"] is False
    assert out["browser_lane"] == ["ga"]


def test_schedule_status_exits_1_on_a_bad_stored_slot(agents, capsys):
    _put_raw({"fx": {"weekday": "Mon", "lane": "api", "slot": -1}})
    assert cli.main(["schedule", "status"], keychain=FakeKeychain()) == 1
    assert "fx" in capsys.readouterr().out


# ------------------------------------------------------------------ validator round 2

def _nested(depth=100_000):
    return "[" * depth + "]" * depth


MALFORMED = {
    "list lane": {"fx": {"weekday": "Mon", "lane": ["browser"], "slot": 0}},
    "dict lane": {"fx": {"weekday": "Mon", "lane": {"a": 1}, "slot": 0}},
    "dict weekday": {"fx": {"weekday": {"a": 1}, "lane": "api", "slot": 0}},
    "nested JSON": _nested(),
    "list at the top": [{"weekday": "Mon", "lane": "api", "slot": 0}],
}


@pytest.fixture
def wd_full(agents, tmp_path, monkeypatch):
    """The watchdog with its real operator findings (the `wd` fixture stubs them)."""
    cfg = tmp_path / "alerts.toml"
    cfg.write_text('to = "operator@ops.example"\nfrom = "alerts@ops.example"\ntimezone = "America/Los_Angeles"\n')
    monkeypatch.setenv("MSEO_ALERTS_CONFIG", str(cfg))
    monkeypatch.setattr(doctor, "blocking_checks", lambda ws, **kw: [])
    return agents


@pytest.mark.parametrize("bad", list(MALFORMED.values()), ids=list(MALFORMED))
def test_a_malformed_store_crashes_nothing(wd_full, monkeypatch, capsys, bad):
    assert _gen("fx") == 0  # fx is scheduled, so the watchdog scans its slot
    _put_raw(bad)
    ws = _open("fx")
    assert schedule.slot(ws) - _base(ws) == dt.timedelta(0)  # the computed slot: fx sorts first
    schedule.last_slot(ws, NOW)
    assert slots.problems()
    monkeypatch.setenv("MSEO_NOW", NOW.isoformat())
    capsys.readouterr()
    cli.main(["run", "weekly", "--workspace", "fx"], keychain=FakeKeychain())
    err = capsys.readouterr().err
    assert "TypeError" not in err and "RecursionError" not in err
    result = watchdog.run(NOW, sender=lambda msg: None, dry_run=True)
    assert [f for f in result["findings"] if f["condition"] == "schedule_slot"]


def test_one_failing_operator_check_does_not_hide_the_others(wd_full, monkeypatch):
    _put_raw({"fx": {"weekday": "Mon", "lane": "api", "slot": -1}})

    def broken():
        raise RuntimeError("probe exploded")
    monkeypatch.setattr(watchdog, "agent_login_finding", broken)
    found = watchdog.operator_findings()
    assert "schedule_slot" in {f["condition"] for f in found}
    assert any("probe exploded" in f["detail"] for f in found)


def test_the_bound_counts_the_base_and_weekday(agents):
    """An API slot of 2015 on a Monday 06:00 base would start 10,435 minutes into the week: past its end."""
    _put("fx", slots.max_slot("api"), lane="api")
    ws = _open("fx")
    assert schedule.stored(ws) is None
    assert schedule.slot(ws) - _base(ws) == dt.timedelta(0)  # the computed slot instead
    assert schedule.last_slot(ws, NOW) <= NOW
    assert len(schedule.slots_between(ws, NOW - dt.timedelta(days=28), NOW)) == 4
    assert not _item(ws, doctor.STORED_SLOT)["ok"]
    assert [p for p in schedule.slot_problems() if p.startswith("fx")]


def test_generate_places_an_api_slot_inside_the_week(agents):
    sunday_late = _weekly(weekday="Sun", time="23:00")
    edit_config(agents.root, "fx", sunday_late)
    inside = (slots.WEEK_MIN - 6 * 24 * 60 - 23 * 60) // schedule.API_GAP_MIN  # slots that start before the week ends
    for n in range(inside):
        _add(agents.root, f"g{n:02d}", browser=False, change=sunday_late)
        _put(f"g{n:02d}", n, lane="api", weekday="Sun")
    assert _gen("fx") == 1  # every slot that starts inside the week is taken
    assert _entry("fx") is None


def test_a_zone_pair_that_overlaps_only_in_july_is_moved(agents, monkeypatch):
    """Los Angeles Monday 10:30 and Auckland Tuesday 06:00: 90 minutes apart in January, 30 in July. Slot 1
    (Tuesday 07:30 there) clears July but sits on the Los Angeles job in January, so the first slot clear in both
    seasons is 2."""
    monkeypatch.setenv("MSEO_NOW", "2026-07-08T12:00:00+00:00")
    _add(agents.root, "ga", change=_weekly(weekday="Mon", time="10:30", tz=LA))
    _add(agents.root, "gb", change=_weekly(weekday="Tue", time="06:00", tz="Pacific/Auckland"))
    _put("ga", 0)
    assert _gen("gb") == 0
    assert _stored("gb") == 2
    for monday in schedule.SEASON_MONDAYS:
        a = schedule._at(_open("ga"), 0, monday)
        b = schedule._at(_open("gb"), 2 * schedule.GAP_MIN, monday)
        assert abs(a - b) >= dt.timedelta(minutes=schedule.GAP_MIN)


def test_unload_with_a_malformed_store_removes_nothing_and_says_why(agents, capsys):
    _add(agents.root, "gb")
    assert _gen("gb") == 0
    before = sorted(p.name for p in agents.dir.iterdir())
    _put_raw("not json")
    assert _gen("gb", "--unload") == 3
    assert sorted(p.name for p in agents.dir.iterdir()) == before
    assert "nothing was removed" in capsys.readouterr().err
    assert slots.path().read_text() == "not json"
