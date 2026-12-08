"""Acceptance tests for DoD criterion 2 (docs/dod/product.md): a weekday and time picked for a workspace becomes its
launchd weekly job at that time, the Mac's repeating wake is set before it, and the job holds a power assertion while
it runs. Source of truth: docs/designs/schedule-wake.md (Technical Plan sections 3 to 7, CUJs 1, 1b, 2, 3 and 4).

Frozen and written test-first: every test fails today because `mseo schedule set`, `mseo wake show|set`,
`mseo.runner.wake`, `mseo.runner.power` and the doctor/watchdog wake checks do not exist yet. Modules that are not
built are imported inside each test, so collection works and each test fails on its own.

Nothing real runs: launchctl is `schedule.launchctl` stubbed (as tests/test_schedule.py and tests/test_capacity.py
do), the pmset read is `wake._read_sched` replaced with verbatim `pmset -g sched` text, and every subprocess whose
program is pmset, sudo, caffeinate or launchctl is caught by the `no_real_power_tools` guard below and never started.
The Mac's zone is set with TZ (CUJ 1: the Mac is in the customer's zone unless a test says otherwise).
"""

from __future__ import annotations

import io
import json
import os
import plistlib
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from mseo import cli
from mseo.runner import lock, schedule, slots
from tests.conftest import SYNTHETIC, browser_only, edit_config
from tests.fakes import FakeKeychain

LA, NY = "America/Los_Angeles", "America/New_York"
SUDO_PMSET = ["/usr/bin/sudo", "/usr/bin/pmset", "repeat", "wakeorpoweron"]
LAUNCHD_WEEKDAY = {"Sun": 0, "Mon": 1, "Tue": 2, "Wed": 3, "Thu": 4, "Fri": 5, "Sat": 6}
WINDOW_REFUSAL = "refused: no browser slot is free inside the 06:00-12:00 window"


# ------------------------------------------------------------------ pmset -g sched text (design section 5 fixtures)

def sched(repeating: str | None) -> str:
    """`pmset -g sched` output: a `Repeating power events:` block holding `repeating` (None: no such block), then a
    one-time `Scheduled power events:` block, which the parser must ignore."""
    head = f"Repeating power events:\n{repeating}\n" if repeating is not None else ""
    return head + "Scheduled power events:\n [0]  wake at 12/01/2026 09:00:00 by 'com.example.alarm'\n"


EVERY_DAY_0550 = sched("  wakepoweron at 5:50AM every day")
NO_REPEATING = sched(None)


# ------------------------------------------------------------------ fakes and fixtures

class FakeProc:
    """A finished process: what subprocess.run/call/check_output see when Popen is faked."""

    def __init__(self, argv, returncode=0, out="", text=True):
        self.args, self.returncode, self.pid = argv, returncode, 4242
        self._out = out if text else out.encode()
        self._err = "" if text else b""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def communicate(self, input=None, timeout=None):  # noqa: A002 - the subprocess signature
        return self._out, self._err

    def wait(self, timeout=None):
        return self.returncode

    def poll(self):
        return self.returncode

    def kill(self):
        pass

    def terminate(self):
        pass


@pytest.fixture(autouse=True)
def no_real_power_tools(monkeypatch):
    """No pmset, sudo, caffeinate or launchctl is ever started: each call is recorded and answered by a fake.
    `sudo_rc` is what the fake sudo exits with; `caffeinate_missing` makes caffeinate raise FileNotFoundError, as a
    missing binary does; `sleep_min` is the idle-sleep value a `pmset -g` read sees."""
    real = subprocess.Popen
    guard = SimpleNamespace(calls=[], sudo_rc=0, caffeinate_missing=False, sleep_min=0)
    watched = {"pmset", "sudo", "caffeinate", "launchctl"}

    def popen(args, *a, **kw):
        argv = [str(x) for x in (args if isinstance(args, (list, tuple)) else str(args).split())]
        program = Path(argv[0]).name if argv else ""
        if program not in watched:
            return real(args, *a, **kw)
        guard.calls.append({"argv": argv, "kwargs": kw})
        text = bool(kw.get("text") or kw.get("universal_newlines") or kw.get("encoding"))
        if program == "caffeinate" and guard.caffeinate_missing:
            raise FileNotFoundError(2, "No such file or directory", argv[0])
        if program == "sudo":
            return FakeProc(argv, guard.sudo_rc, text=text)
        if program == "pmset":
            return FakeProc(argv, 0, out=f" sleep                {guard.sleep_min}\n", text=text)
        return FakeProc(argv, 0, text=text)

    monkeypatch.setattr(subprocess, "Popen", popen)
    return guard


@pytest.fixture(autouse=True)
def mac_zone():
    """The Mac's zone (launchd fires in it), America/Los_Angeles unless a test calls the returned setter."""
    before = os.environ.get("TZ")

    def set_zone(name: str) -> None:
        os.environ["TZ"] = name
        time.tzset()

    set_zone(LA)
    yield set_zone
    if before is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = before
    time.tzset()


@pytest.fixture
def agents(root, tmp_path, monkeypatch):
    """A temp LaunchAgents folder and state folder; launchctl stubbed (bootstrap exits `bootstrap_rc`)."""
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "state"))
    folder = tmp_path / "LaunchAgents"
    monkeypatch.setenv("MSEO_LAUNCH_AGENTS", str(folder))
    box = SimpleNamespace(dir=folder, calls=[], root=root, bootstrap_rc=0)

    def launchctl(*a):
        box.calls.append(a)
        return box.bootstrap_rc if a and a[0] == "bootstrap" else 0

    monkeypatch.setattr(schedule, "launchctl", launchctl)
    return box


def _weekly(weekday=None, at=None, tz=None):
    def change(c):
        if weekday:
            c["schedule"]["weekly"]["weekday"] = weekday
        if at:
            c["schedule"]["weekly"]["time"] = at
        if tz:
            c["timezone"] = tz
    return change


def _browser(root, slug="fx", change=None):
    """Put `slug` on the browser path (the lane CUJ 1 uses), with an optional further change."""
    def edit(c):
        browser_only(c)
        if change:
            change(c)
    edit_config(root, slug, edit)


def _add(root, slug, change=None):
    """A further browser-lane workspace `slug`, a copy of the synthetic fx."""
    shutil.copytree(SYNTHETIC / "fx", root / slug)

    def edit(c):
        c["slug"] = slug
        browser_only(c)
        if change:
            change(c)
    edit_config(root, slug, edit)


def _mseo(*argv, stdin=None) -> int:
    return cli.main(list(argv), keychain=FakeKeychain(), stdin=stdin)


def _gen(slug="fx"):
    assert _mseo("schedule", "generate", "--workspace", slug, "--load") == 0


def _require(command: str) -> None:
    """The command must exist: an unknown command is a usage error that also exits 3, which would let a refusal test
    pass for the wrong reason."""
    assert command in cli.command_ids(), f"`mseo {command}` is not built yet (docs/designs/schedule-wake.md)"


def _interval(agents, slug, kind):
    return plistlib.loads((agents.dir / f"com.mseo.{slug}.{kind}.plist").read_bytes())["StartCalendarInterval"]


def _snapshot(agents, slug="fx"):
    """customer.json, every plist of the workspace and the slot store, byte for byte."""
    store = slots.path()
    return ((agents.root / slug / "customer.json").read_bytes(),
            {p.name: p.read_bytes() for p in sorted(agents.dir.glob(f"com.mseo.{slug}.*.plist"))},
            store.read_bytes() if store.exists() else None)


def _config(agents, slug="fx"):
    return json.loads((agents.root / slug / "customer.json").read_text())


def _wake(days_time):
    return None if days_time is None else (days_time.days, days_time.time)


def _sudo_calls(guard):
    return [c["argv"] for c in guard.calls if Path(c["argv"][0]).name == "sudo"]


class _Terminal(io.StringIO):
    def isatty(self):
        return True


def _on_a_terminal(monkeypatch):
    term = _Terminal("")
    monkeypatch.setattr("sys.stdin", term)
    monkeypatch.setattr(os, "isatty", lambda fd: True)
    return term


def _pmset(monkeypatch, before: str, after: str | None = None, guard=None):
    """wake._read_sched answers `before`, and `after` once the fake sudo has run (the re-read in wake set step 5)."""
    from mseo.runner import wake

    def read():
        if after is not None and guard is not None and _sudo_calls(guard):
            return after
        return before

    monkeypatch.setattr(wake, "_read_sched", read)
    return wake


# ------------------------------------------------------------------ CUJ 1: move a weekly pull, then set the wake

def test_cuj1_schedule_set_moves_the_weekly_job_to_the_picked_day_and_time(agents, monkeypatch, capsys):
    _browser(agents.root)
    _gen()
    _pmset(monkeypatch, EVERY_DAY_0550)
    capsys.readouterr()
    assert _mseo("schedule", "set", "--workspace", "fx", "--weekly", "Tue@06:30") == 0
    out = capsys.readouterr().out
    assert _config(agents)["schedule"]["weekly"] == {"weekday": "Tue", "time": "06:30"}
    assert slots.entry("fx") == {"weekday": "Tue", "lane": "browser", "slot": 0}
    assert _interval(agents, "fx", "weekly") == {"Weekday": LAUNCHD_WEEKDAY["Tue"], "Hour": 6, "Minute": 30}
    assert _interval(agents, "fx", "signin") == {"Weekday": LAUNCHD_WEEKDAY["Mon"], "Hour": 6, "Minute": 30}
    assert any(c[0] == "bootstrap" and c[-1].endswith("com.mseo.fx.weekly.plist") for c in agents.calls)
    assert "wake now stale: run mseo wake set" in out


def test_cuj1_wake_set_runs_sudo_pmset_ten_minutes_before_the_earliest_job_and_then_covers(
        agents, monkeypatch, capsys, no_real_power_tools):
    _browser(agents.root, change=_weekly("Tue", "06:30"))
    _gen()
    _pmset(monkeypatch, EVERY_DAY_0550, sched("  wakepoweron at 6:20AM every day"), no_real_power_tools)
    term = _on_a_terminal(monkeypatch)
    assert _mseo("wake", "set", stdin=term) == 0
    assert _sudo_calls(no_real_power_tools) == [SUDO_PMSET + ["MTWRFSU", "06:20:00"]]
    capsys.readouterr()
    assert _mseo("wake", "show", "--json") == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["expected"] == {"days": "MTWRFSU", "time": "06:20"}
    assert shown["current"] == {"days": "MTWRFSU", "time": "06:20"}
    assert shown["covers"] is True and shown["uncovered"] == []


def test_schedule_set_json_reports_slot_lane_and_a_stale_wake(agents, monkeypatch, capsys):
    _browser(agents.root)
    _gen()
    _pmset(monkeypatch, EVERY_DAY_0550)
    capsys.readouterr()
    assert _mseo("schedule", "set", "--workspace", "fx", "--weekly", "Tue@06:30", "--json") == 0
    got = json.loads(capsys.readouterr().out)
    assert {"slug", "written", "old", "new", "slot", "lane", "weekday", "slot_written", "outside_window",
            "wake_stale", "dry_run"} <= set(got)
    assert (got["slug"], got["slot"], got["lane"], got["weekday"]) == ("fx", 0, "browser", "Tue")
    assert got["slot_written"] is True and got["wake_stale"] is True and got["dry_run"] is False
    assert got["written"]
    assert "06:30" in str(got["new"]["weekly"]) and "06:00" in str(got["old"]["weekly"])


def test_customer_zone_time_fires_at_the_converted_mac_time(agents, monkeypatch):
    """The picked time is on the customer's clock; launchd fires in the Mac's zone (Terms, CUJ 1)."""
    _browser(agents.root, change=_weekly(tz=NY))
    _gen()
    wake = _pmset(monkeypatch, EVERY_DAY_0550)
    assert _mseo("schedule", "set", "--workspace", "fx", "--weekly", "Tue@06:30") == 0
    assert _config(agents)["schedule"]["weekly"] == {"weekday": "Tue", "time": "06:30"}  # stored as picked
    assert _interval(agents, "fx", "weekly") == {"Weekday": LAUNCHD_WEEKDAY["Tue"], "Hour": 3, "Minute": 30}
    assert _interval(agents, "fx", "signin") == {"Weekday": LAUNCHD_WEEKDAY["Mon"], "Hour": 3, "Minute": 30}
    assert _wake(wake.expected_wake()) == ("MTWRFSU", "03:20")


def test_a_taken_slot_moves_the_job_one_gap_later_and_says_so(agents, monkeypatch, capsys):
    _add(agents.root, "sibling-shop", _weekly("Tue", "06:30"))
    _gen("sibling-shop")
    _browser(agents.root)
    _gen()
    _pmset(monkeypatch, EVERY_DAY_0550)
    capsys.readouterr()
    assert _mseo("schedule", "set", "--workspace", "fx", "--weekly", "Tue@06:30") == 0
    out = capsys.readouterr().out
    assert slots.entry("fx") == {"weekday": "Tue", "lane": "browser", "slot": 1}
    assert _interval(agents, "fx", "weekly") == {"Weekday": LAUNCHD_WEEKDAY["Tue"], "Hour": 8, "Minute": 0}
    assert str(schedule.GAP_MIN) in out  # "fires 90 minutes after the requested time"
    assert slots.entry("sibling-shop") == {"weekday": "Tue", "lane": "browser", "slot": 0}  # never moved


# ------------------------------------------------------------------ CUJ 1b and refusals: nothing written

def test_cuj1b_a_time_outside_the_browser_window_is_refused_and_nothing_written(agents, monkeypatch, capsys):
    _browser(agents.root)
    _gen()
    _pmset(monkeypatch, EVERY_DAY_0550)
    before, calls = _snapshot(agents), len(agents.calls)
    capsys.readouterr()
    assert _mseo("schedule", "set", "--workspace", "fx", "--weekly", "Tue@05:30") == 1
    assert WINDOW_REFUSAL in capsys.readouterr().out
    assert _snapshot(agents) == before
    assert not [c for c in agents.calls[calls:] if c[0] == "bootstrap"]


def test_a_full_window_on_that_day_is_refused_and_nothing_written(agents, monkeypatch, capsys):
    _add(agents.root, "sibling-shop", _weekly("Tue", "10:30"))
    _gen("sibling-shop")
    _browser(agents.root)
    _gen()
    _pmset(monkeypatch, EVERY_DAY_0550)
    before = _snapshot(agents)
    capsys.readouterr()
    assert _mseo("schedule", "set", "--workspace", "fx", "--weekly", "Tue@10:30") == 1
    assert WINDOW_REFUSAL in capsys.readouterr().out
    assert _snapshot(agents) == before


@pytest.mark.parametrize("flags", [
    [],
    ["--weekly", "Funday@06:00"],
    ["--weekly", "Tue@24:00"],
    ["--weekly", "Tue0630"],
    ["--monthly-days", "10-3"],
    ["--monthly-days", "0-5"],
    ["--monthly-days", "3-29"],
    ["--monthly-time", "7am"],
], ids=["no-option", "bad-weekday", "bad-hour", "no-at", "days-reversed", "day-zero", "day-29", "bad-monthly-time"])
def test_invalid_schedule_values_exit_3_and_write_nothing(agents, flags):
    _require("schedule set")
    _browser(agents.root)
    _gen()
    before, calls = _snapshot(agents), len(agents.calls)
    assert _mseo("schedule", "set", "--workspace", "fx", *flags) == 3
    assert _snapshot(agents) == before
    assert agents.calls[calls:] == []


def test_dry_run_shows_the_new_times_and_writes_nothing(agents, monkeypatch, capsys):
    _browser(agents.root)
    _gen()
    _pmset(monkeypatch, EVERY_DAY_0550)
    before, calls = _snapshot(agents), len(agents.calls)
    capsys.readouterr()
    assert _mseo("schedule", "set", "--workspace", "fx", "--weekly", "Tue@06:30", "--dry-run", "--json") == 0
    got = json.loads(capsys.readouterr().out)
    assert got["dry_run"] is True and got["slot_written"] is False
    assert "06:30" in str(got["new"]["weekly"])
    assert _snapshot(agents) == before
    assert agents.calls[calls:] == []


def test_a_held_schedule_lock_refuses_with_exit_3_and_nothing_written(agents, monkeypatch):
    _require("schedule set")
    _browser(agents.root)
    _gen()
    monkeypatch.setattr(slots, "LOCK_WAIT_S", 0.1)
    before = _snapshot(agents)
    with lock.schedule_lock(wait_s=0) as held:
        assert held
        assert _mseo("schedule", "set", "--workspace", "fx", "--weekly", "Tue@06:30") == 3
    assert _snapshot(agents) == before


def test_a_failed_reload_keeps_the_setting_stores_no_slot_and_prints_the_reload_command(agents, monkeypatch, capsys):
    _require("schedule set")
    _browser(agents.root)
    _gen()
    _pmset(monkeypatch, EVERY_DAY_0550)
    agents.bootstrap_rc = 5
    capsys.readouterr()
    assert _mseo("schedule", "set", "--workspace", "fx", "--weekly", "Tue@06:30") == 3
    printed = capsys.readouterr()
    assert _config(agents)["schedule"]["weekly"] == {"weekday": "Tue", "time": "06:30"}
    assert slots.entry("fx") == {"weekday": "Mon", "lane": "browser", "slot": 0}
    assert "mseo schedule generate --workspace fx --load" in printed.out + printed.err


# ------------------------------------------------------------------ CUJ 2: the monthly window

def test_cuj2_monthly_window_is_written_and_the_monthly_job_fires_on_those_days(agents, monkeypatch):
    _browser(agents.root)
    _gen()
    _pmset(monkeypatch, EVERY_DAY_0550)
    sibling = (agents.root / "fy" / "customer.json").read_bytes()
    assert _mseo("schedule", "set", "--workspace", "fx", "--monthly-days", "3-10", "--monthly-time", "08:00") == 0
    config = _config(agents)
    assert config["schedule"]["monthly"] == {"days": {"first": 3, "last": 10}, "time": "08:00"}
    assert config["schedule"]["weekly"] == {"weekday": "Mon", "time": "06:00"}
    assert _interval(agents, "fx", "monthly") == [{"Day": d, "Hour": 8, "Minute": 0} for d in range(3, 11)]
    assert slots.entry("fx") == {"weekday": "Mon", "lane": "browser", "slot": 0}
    assert (agents.root / "fy" / "customer.json").read_bytes() == sibling


# ------------------------------------------------------------------ section 5: reading and computing the wake

@pytest.mark.parametrize("line, expected", [
    ("  wakepoweron at 5:50AM every day", ("MTWRFSU", "05:50")),
    ("  wakepoweron at 5:50AM weekdays only", ("MTWRF", "05:50")),
    ("  wake at 6:00AM MTWRF", ("MTWRF", "06:00")),
    ("  poweron at 12:05AM SU", ("SU", "00:05")),
    (None, None),
    ("  shutdown at 11:00PM every day", None),
], ids=["every-day", "weekdays-only", "letters", "poweron-midnight", "no-repeating-block", "shutdown-only"])
def test_current_wake_reads_the_repeating_block_of_pmset_sched(monkeypatch, line, expected):
    wake = _pmset(monkeypatch, sched(line))
    assert _wake(wake.current_wake()) == expected


def test_an_unrecognised_pmset_line_is_unknown_and_wake_show_exits_3(root, monkeypatch, capsys):
    wake = _pmset(monkeypatch, sched("  wakepoweron at sometime never"))
    with pytest.raises(wake.WakeUnknown):
        wake.current_wake()
    capsys.readouterr()
    assert _mseo("wake", "show") == 3
    assert "wake: unknown" in capsys.readouterr().out


def test_cover_rule_needs_every_expected_day_at_or_before_the_expected_time(monkeypatch):
    wake = _pmset(monkeypatch, EVERY_DAY_0550)
    want = wake.Wake(days="MTWRFSU", time="06:20")
    assert wake.covers(wake.Wake(days="MTWRFSU", time="05:50"), want)
    assert wake.covers(wake.Wake(days="MTWRFSU", time="06:20"), want)
    assert not wake.covers(wake.Wake(days="MTWRFSU", time="06:21"), want)
    assert not wake.covers(wake.Wake(days="MTWRF", time="05:50"), want)
    assert not wake.covers(None, want)


def test_expected_wake_is_ten_minutes_before_the_earliest_job_across_zones(agents, monkeypatch):
    _browser(agents.root)  # Mon 06:00 LA: weekly Mon 06:00, sign-in Sun 06:00
    _gen()
    _add(agents.root, "sibling-shop", _weekly("Tue", "06:00", tz=NY))  # Tue 03:00 on the Mac, sign-in Mon 03:00
    _gen("sibling-shop")
    wake = _pmset(monkeypatch, EVERY_DAY_0550)
    assert wake.WAKE_LEAD_MIN == 10
    assert _wake(wake.expected_wake()) == ("MTWRFSU", "02:50")


def test_expected_wake_that_crosses_midnight_is_midnight(agents, monkeypatch):
    edit_config(agents.root, "fx", _weekly("Mon", "00:05"))  # fx ships API-only: no browser window
    _gen()
    wake = _pmset(monkeypatch, EVERY_DAY_0550)
    assert _wake(wake.expected_wake()) == ("MTWRFSU", "00:00")


def test_no_scheduled_workspace_means_no_expected_wake_and_wake_set_needs_a_time(root, monkeypatch, capsys,
                                                                               no_real_power_tools):
    wake = _pmset(monkeypatch, NO_REPEATING)
    assert wake.expected_wake() is None  # fx and fy exist but have no weekly plist
    term = _on_a_terminal(monkeypatch)
    capsys.readouterr()
    assert _mseo("wake", "set", stdin=term) == 3
    printed = capsys.readouterr()
    assert "no jobs scheduled" in printed.out + printed.err
    assert _sudo_calls(no_real_power_tools) == []


# ------------------------------------------------------------------ section 5: wake set privilege handling

def test_wake_set_dry_run_prints_the_argv_without_a_terminal_and_runs_no_sudo(agents, monkeypatch, capsys,
                                                                          no_real_power_tools):
    _browser(agents.root)
    _gen()
    _pmset(monkeypatch, NO_REPEATING)
    capsys.readouterr()
    assert _mseo("wake", "set", "--time", "05:50", "--days", "UM", "--dry-run", "--json", stdin=io.StringIO("")) == 0
    got = json.loads(capsys.readouterr().out)
    assert got["argv"] == SUDO_PMSET + ["MU", "05:50:00"]  # days normalised to MTWRFSU order
    assert got["dry_run"] is True and got["before"] is None
    assert _sudo_calls(no_real_power_tools) == []


def test_wake_set_without_a_terminal_exits_3_and_never_runs_sudo(agents, monkeypatch, no_real_power_tools):
    _require("wake set")
    _browser(agents.root)
    _gen()
    _pmset(monkeypatch, NO_REPEATING)
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    monkeypatch.setattr(os, "isatty", lambda fd: False)
    assert _mseo("wake", "set", "--time", "05:50", stdin=io.StringIO("")) == 3
    assert _sudo_calls(no_real_power_tools) == []


@pytest.mark.parametrize("days", ["", "MMT", "MX", "mon"], ids=["empty", "repeated", "unknown-letter", "lowercase"])
def test_wake_set_refuses_bad_days_with_exit_3(agents, monkeypatch, no_real_power_tools, days):
    _require("wake set")
    _pmset(monkeypatch, NO_REPEATING)
    term = _on_a_terminal(monkeypatch)
    assert _mseo("wake", "set", "--time", "05:50", "--days", days, "--dry-run", stdin=term) == 3
    assert _sudo_calls(no_real_power_tools) == []


@pytest.mark.parametrize("sudo_rc, after", [
    (1, NO_REPEATING),
    (0, sched("  wakepoweron at 7:00AM every day")),
], ids=["sudo-refused", "re-read-differs"])
def test_wake_set_exits_1_when_sudo_fails_or_the_wake_does_not_take(agents, monkeypatch, no_real_power_tools,
                                                                    sudo_rc, after):
    _require("wake set")
    _browser(agents.root)
    _gen()
    _pmset(monkeypatch, NO_REPEATING, after, no_real_power_tools)
    no_real_power_tools.sudo_rc = sudo_rc
    term = _on_a_terminal(monkeypatch)
    assert _mseo("wake", "set", stdin=term) == 1
    assert _sudo_calls(no_real_power_tools) == [SUDO_PMSET + ["MTWRFSU", "05:50:00"]]


# ------------------------------------------------------------------ section 4: schedule status shows the wake

def test_schedule_status_lists_uncovered_jobs_without_changing_its_exit_code(agents, monkeypatch, capsys):
    _browser(agents.root)
    _gen()
    _pmset(monkeypatch, NO_REPEATING)
    capsys.readouterr()
    assert _mseo("schedule", "status", "--json") == 0
    got = json.loads(capsys.readouterr().out)
    assert got["current_wake"] is None and got["expected_wake"]
    assert {(u["slug"], u["job"]) for u in got["uncovered"]} == {("fx", "weekly"), ("fx", "signin"), ("fx", "monthly")}
    assert "watchdog_times" in got


# ------------------------------------------------------------------ CUJ 3 and section 7: doctor and the watchdog

def _doctor_item(slug, check="Mac wake scheduled"):
    from mseo import doctor, workspace

    ws = workspace.open(slug, keychain=FakeKeychain())
    return {c["check"]: c for c in doctor.run(ws, chrome_state=ws.root / "none").checks}[check]


def test_cuj3_doctor_fails_a_missing_wake_with_the_fix_and_names_no_other_workspace(agents, monkeypatch):
    _browser(agents.root)
    _gen()
    _add(agents.root, "sibling-shop", _weekly("Tue", "06:00"))
    _gen("sibling-shop")
    _pmset(monkeypatch, NO_REPEATING)
    item = _doctor_item("fx")
    assert item["ok"] is False
    said = f"{item['detail']} {item.get('fix') or ''}"
    assert "mseo wake set --time 05:50" in said
    assert "sibling-shop" not in said


def test_doctor_passes_a_covering_wake_and_a_mac_with_no_jobs(agents, monkeypatch):
    _pmset(monkeypatch, NO_REPEATING)
    nothing = _doctor_item("fx")
    assert nothing["ok"] is True and "no jobs scheduled" in nothing["detail"]
    _browser(agents.root)
    _gen()
    _pmset(monkeypatch, EVERY_DAY_0550)
    assert _doctor_item("fx")["ok"] is True


def test_cuj3_watchdog_raises_wake_missing_even_without_alerts_and_fails_soft(agents, monkeypatch):
    from mseo import watchdog

    _browser(agents.root)
    _gen()
    wake = _pmset(monkeypatch, NO_REPEATING)
    found = [f for f in watchdog.operator_findings() if f["condition"] == "wake_missing"]
    assert len(found) == 1 and found[0]["alert"] and "mseo wake set" in found[0]["detail"]

    def broken():
        raise RuntimeError("pmset went away")

    monkeypatch.setattr(wake, "current_wake", broken)
    found = [f for f in watchdog.operator_findings() if f["condition"] == "wake_missing"]
    assert len(found) == 1 and "RuntimeError" in found[0]["detail"]


# ------------------------------------------------------------------ CUJ 4 and section 6: the power assertion

def test_hold_awake_starts_caffeinate_on_this_process_in_its_own_session(no_real_power_tools):
    from mseo.runner import power

    power.hold_awake()
    started = [c for c in no_real_power_tools.calls if Path(c["argv"][0]).name == "caffeinate"]
    assert [c["argv"] for c in started] == [["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())]]
    kw = started[0]["kwargs"]
    assert kw.get("start_new_session") is True
    assert kw.get("stdout") == subprocess.DEVNULL and kw.get("stderr") == subprocess.DEVNULL


def test_a_missing_caffeinate_prints_one_line_and_the_job_goes_on(no_real_power_tools, capsys):
    from mseo.runner import power

    no_real_power_tools.caffeinate_missing = True
    power.hold_awake()  # does not raise
    err = [line for line in capsys.readouterr().err.splitlines() if line.strip()]
    assert len(err) == 1


def test_every_scheduled_job_takes_the_power_assertion_before_its_work(agents, monkeypatch):
    from mseo import doctor, watchdog
    from mseo.runner import monthly, power, wrap

    events = []
    monkeypatch.setattr(power, "hold_awake", lambda: events.append("awake"))
    monkeypatch.setattr(wrap, "child_argv", lambda *a, **kw: [])
    monkeypatch.setattr(wrap, "run_wrapped", lambda *a, **kw: events.append("job") or
                        {"job_id": "weekly-test", "status": "ok", "sources": {}})
    monkeypatch.setattr(monthly, "run_monthly", lambda *a, **kw: events.append("job"))
    monkeypatch.setattr(doctor, "run_agent_checks", lambda *a, **kw: events.append("job") or (0, {}, []))
    monkeypatch.setattr(watchdog, "run", lambda *a, **kw: events.append("job") or {"findings": []})
    from mseo import sources  # the sign-in job exists only for a browser source (dormant code): give it one

    monkeypatch.setattr(sources, "browser_sources", lambda ws: ["search_console"])
    jobs = {
        "weekly": ["run", "weekly", "--workspace", "fx", "--unscheduled"],
        "monthly": ["run", "monthly", "--workspace", "fx", "--month", "2026-10"],
        "sign-in": ["doctor", "--workspace", "fx", "--sign-in"],
        "watchdog": ["watchdog", "--dry-run"],
    }
    for name, argv in jobs.items():
        events.clear()
        _mseo(*argv)
        assert events[:2] == ["awake", "job"], f"{name}: {events}"
