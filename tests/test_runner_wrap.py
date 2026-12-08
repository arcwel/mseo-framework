"""M2 step 11 (build plan A3): the wrapper (12-hour kill, workspace lock, one outcome whatever happens),
`mseo lock run --browser` and `mseo schedule generate` (D1, Runner, locks and kill switch)."""

import datetime as dt
import json
import os
import plistlib
import subprocess
import sys
import time
from zoneinfo import ZoneInfo

import pytest

from mseo import cli, workspace
from mseo.run import outcome
from mseo.runner import lock, schedule, wrap
from tests.conftest import FX, browser_only, edit_config
from tests.fakes import FakeKeychain

PY = sys.executable


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "state"))
    return tmp_path / "state"


@pytest.fixture
def ws(root, state):
    return workspace.open("fx", keychain=FakeKeychain())


def _child(code: str) -> list[str]:
    return [PY, "-c", code]


def _write_outcome_code(ws, job_id: str, status: str = "ok") -> str:
    from mseo import ledger

    # the child is another process: point its record ledger at this test's, never ~/.config/mseo/ledger
    return (f"import mseo.ledger, pathlib\nmseo.ledger.root = lambda: pathlib.Path({str(ledger.root())!r})\n"
            "import datetime as dt\nfrom mseo.run import outcome\nfrom pathlib import Path\n"
            "now = dt.datetime.now(dt.timezone.utc)\n"
            f"out = outcome.build(job_id={job_id!r}, workspace='fx', status={status!r}, scheduled_for=None, "
            "started=now, finished=now, run_ids=[], identity_check={}, identity_shared=False, usage=None, "
            f"error=None)\noutcome.write(Path({str(ws.path('data', 'outcomes'))!r}), out)\n")


# ------------------------------------------------------------------ the child's outcome is the job's outcome

def test_a_child_that_writes_its_outcome_is_returned_as_is(ws):
    job = "20261109T140000Z-weekly-aaaa"
    out = wrap.run_wrapped(ws, job_id=job, argv=_child(_write_outcome_code(ws, job)), timeout_s=30)
    assert out["status"] == "ok" and out["job_id"] == job and "sources" not in out
    assert outcome.load(ws.path("data", "outcomes", f"{job}.json"))["status"] == "ok"


def test_a_child_that_dies_without_an_outcome_gets_failed(ws):
    job = "20261109T140000Z-weekly-bbbb"
    out = wrap.run_wrapped(ws, job_id=job, argv=_child("import sys; print('boom', file=sys.stderr); sys.exit(4)"),
                           timeout_s=30)
    assert out["status"] == "failed" and out["sources"] == {"_job": "child_crashed"}
    assert "exited with code 4" in out["error"] and "boom" in out["error"]
    assert ws.path("data", "outcomes", f"{job}.json").is_file()


def test_the_child_log_lands_in_the_workspace(ws):
    job = "20261109T140000Z-weekly-cccc"
    wrap.run_wrapped(ws, job_id=job, argv=_child("print('hello from the job')"), timeout_s=30)
    assert "hello from the job" in ws.path("data", "logs", f"{job}.log").read_text()


# ------------------------------------------------------------------ kill switch

def test_a_hung_job_is_killed_and_gets_a_killed_outcome(ws):
    job = "20261109T140000Z-weekly-dddd"
    t = time.monotonic()
    out = wrap.run_wrapped(ws, job_id=job, argv=_child("import time; time.sleep(60)"), timeout_s=0.5, grace_s=0.5)
    assert time.monotonic() - t < 10
    assert out["status"] == "killed" and out["sources"] == {"_job": "killed"}
    assert "SIGTERM" in out["error"]


def test_a_job_that_ignores_sigterm_gets_sigkill(ws, tmp_path):
    job = "20261109T140000Z-weekly-eeee"
    code = ("import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\nprint('ready', flush=True)\n"
            "time.sleep(60)")
    out = wrap.run_wrapped(ws, job_id=job, argv=_child(code), timeout_s=1, grace_s=0.5)
    assert out["status"] == "killed" and "SIGKILL" in out["error"]


def test_the_kill_reaches_grandchildren(ws, tmp_path):
    """The whole process group goes: a claude -p started by the job must not outlive it."""
    job = "20261109T140000Z-weekly-ffff"
    pidfile = tmp_path / "grandchild.pid"
    code = (f"import subprocess, sys, time\np = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            f"open({str(pidfile)!r}, 'w').write(str(p.pid))\ntime.sleep(60)")
    wrap.run_wrapped(ws, job_id=job, argv=_child(code), timeout_s=1.5, grace_s=0.5)
    pid = int(pidfile.read_text())
    for _ in range(20):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        pytest.fail("the grandchild outlived the kill")


def test_a_killed_outcome_lists_the_job_s_run_records(ws):
    from mseo.run import record

    job = "20261109T140000Z-weekly-abab"
    now = dt.datetime(2026, 11, 9, 14, 0, tzinfo=dt.timezone.utc)
    run_id = record.new_run_id("search_console", now=now)
    rec = record.build(run_id=run_id, job_id=job, workspace="fx", source="search_console", adapter="export",
                       identity=FX["identity"]["email"], identity_shared=False,
                       period=record.week_period("2026-W45", FX["timezone"]),
                       account_id_expected=FX["accounts"]["search_console"]["id"], account_id_seen=None,
                       seen_via="none", status="error", complete={"value": False, "reason": "error"}, files=[],
                       started=now, finished=now, error="interrupted")
    record.write(ws.path("data", "runs", run_id), rec)
    out = wrap.run_wrapped(ws, job_id=job, argv=_child("import time; time.sleep(60)"), timeout_s=0.3, grace_s=0.3)
    assert out["run_ids"] == [run_id]


# ------------------------------------------------------------------ workspace lock and environment

def test_a_second_job_on_the_same_workspace_is_not_run(ws, state):
    job = "20261109T140000Z-weekly-1111"
    with lock.workspace_lock("fx") as held:
        assert held
        out = wrap.run_wrapped(ws, job_id=job, argv=_child("raise SystemExit(0)"), timeout_s=30)
    assert out["status"] == "not_run" and out["sources"] == {"_job": "not_run"}
    assert f"pid {os.getpid()}" in out["error"]


def test_api_keys_never_reach_the_job(ws, monkeypatch, tmp_path):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-not-real")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "tok-test-not-real")
    dump = tmp_path / "env.json"
    code = f"import json, os; json.dump(dict(os.environ), open({str(dump)!r}, 'w'))"
    wrap.run_wrapped(ws, job_id="20261109T140000Z-weekly-2222", argv=_child(code), timeout_s=30)
    env = json.loads(dump.read_text())
    assert "ANTHROPIC_API_KEY" not in env and "ANTHROPIC_AUTH_TOKEN" not in env
    assert env.get("MSEO_STATE_DIR") == os.environ["MSEO_STATE_DIR"]


def test_the_default_child_runs_the_weekly_job_module(ws):
    argv = wrap.child_argv(ws, job_id="J", week="2026-W45", scheduled_for=None)
    assert argv[:4] == [PY, "-P", "-m", "mseo.runner.child"]
    assert argv[argv.index("--workspace") + 1] == "fx" and argv[argv.index("--week") + 1] == "2026-W45"


# ------------------------------------------------------------------ CLI: run weekly

def test_cli_run_weekly_exit_codes(root, state, monkeypatch):
    seen = {}

    def fake(ws, *, job_id, argv, scheduled_for=None, **kw):
        seen["argv"], seen["scheduled_for"] = argv, scheduled_for
        return {"status": "partial", "job_id": job_id, "error": "1 source(s) not ok"}

    monkeypatch.setattr(wrap, "run_wrapped", fake)
    monkeypatch.setenv("MSEO_NOW", "2026-11-09T14:30:00+00:00")
    code = cli.main(["run", "weekly", "--workspace", "fx", "--json"], keychain=FakeKeychain())
    assert code == 1
    assert "mseo.runner.child" in seen["argv"]
    assert seen["scheduled_for"] == schedule.last_slot(workspace.open("fx", keychain=FakeKeychain()),
                                                       dt.datetime(2026, 11, 9, 14, 30, tzinfo=dt.timezone.utc))


# ------------------------------------------------------------------ lock run --browser

def test_lock_run_holds_the_browser_lock_for_the_command(state, tmp_path):
    probe = tmp_path / "probe.txt"
    code = ("from mseo.runner import lock\n"
            f"with lock.browser_lock(wait_s=0) as h: open({str(probe)!r}, 'w').write('held' if h else 'busy')")
    rc = cli.main(["lock", "run", "--browser", "--", PY, "-c", code], keychain=FakeKeychain())
    assert rc == 0 and probe.read_text() == "busy"
    with lock.browser_lock(wait_s=0) as again:
        assert again


def test_lock_run_passes_the_command_s_exit_code(state):
    assert cli.main(["lock", "run", "--browser", "--", PY, "-c", "raise SystemExit(7)"], keychain=FakeKeychain()) == 7


def test_lock_run_gives_up_when_the_lock_stays_held(state):
    with lock.browser_lock(wait_s=0):
        code = subprocess.run([PY, "-m", "mseo", "lock", "run", "--browser", "--wait-s", "0.2", "--", PY, "-c", "pass"],
                              env=os.environ, capture_output=True, text=True)
    assert code.returncode == 1 and "browser lock" in code.stderr + code.stdout


# ------------------------------------------------------------------ schedule generate

def test_slot_staggers_by_slug_order(root):
    fx = workspace.open("fx", keychain=FakeKeychain())
    fy = workspace.open("fy", keychain=FakeKeychain())
    a, b = schedule.slot(fx), schedule.slot(fy)
    assert (b - a) == dt.timedelta(minutes=schedule.GAP_MIN)  # fx sorts first, fy one gap later


def test_last_slot_is_the_latest_occurrence_not_after_now(root):
    fx = workspace.open("fx", keychain=FakeKeychain())
    tz = ZoneInfo(FX["timezone"])
    now = dt.datetime(2026, 11, 10, 12, 0, tzinfo=tz)  # a Tuesday
    got = schedule.last_slot(fx, now)
    assert got.astimezone(tz).strftime("%a") == FX["schedule"]["weekly"]["weekday"]
    assert got <= now and now - got < dt.timedelta(days=7)
    assert got.astimezone(tz).strftime("%H:%M") == FX["schedule"]["weekly"]["time"]


def test_plist_runs_mseo_run_weekly_at_the_slot(root, state):
    fx = workspace.open("fx", keychain=FakeKeychain())
    plist = schedule.weekly_plist(fx, local_tz=ZoneInfo(FX["timezone"]))
    assert plist["Label"] == "com.mseo.fx.weekly"
    assert plist["ProgramArguments"][-4:] == ["run", "weekly", "--workspace", "fx"]
    hh, mm = map(int, FX["schedule"]["weekly"]["time"].split(":"))
    weekday = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"].index(FX["schedule"]["weekly"]["weekday"])
    assert plist["StartCalendarInterval"] == {"Weekday": weekday, "Hour": hh, "Minute": mm}
    assert "ANTHROPIC_API_KEY" not in plist.get("EnvironmentVariables", {})
    assert plist["EnvironmentVariables"]["MSEO_WORKSPACES"] == str(root)


def test_plist_converts_the_customer_zone_to_the_machine_zone(root):
    fx = workspace.open("fx", keychain=FakeKeychain())
    customer = ZoneInfo(FX["timezone"])
    other = ZoneInfo("America/New_York") if FX["timezone"] != "America/New_York" else ZoneInfo("Europe/London")
    plist = schedule.weekly_plist(fx, local_tz=other)
    nxt = schedule.next_slot(fx, dt.datetime.now(customer)).astimezone(other)
    assert (plist["StartCalendarInterval"]["Hour"], plist["StartCalendarInterval"]["Minute"]) == (nxt.hour, nxt.minute)


def test_generate_dry_run_writes_nothing(root, state, tmp_path, monkeypatch, capsys):
    agents = tmp_path / "LaunchAgents"
    monkeypatch.setenv("MSEO_LAUNCH_AGENTS", str(agents))
    assert cli.main(["schedule", "generate", "--workspace", "fx", "--dry-run"], keychain=FakeKeychain()) == 0
    assert not agents.exists()
    assert "com.mseo.fx.weekly" in capsys.readouterr().out


def test_generate_load_writes_and_bootstraps(root, state, tmp_path, monkeypatch):
    agents = tmp_path / "LaunchAgents"
    monkeypatch.setenv("MSEO_LAUNCH_AGENTS", str(agents))
    calls = []
    monkeypatch.setattr(schedule, "launchctl", lambda *a: calls.append(a) or 0)
    edit_config(root, "fx", browser_only)  # the sign-in plist is made only while a source is on a browser adapter
    assert cli.main(["schedule", "generate", "--workspace", "fx", "--load"], keychain=FakeKeychain()) == 0
    path = agents / "com.mseo.fx.weekly.plist"
    assert plistlib.loads(path.read_bytes())["Label"] == "com.mseo.fx.weekly"
    sign_in, monthly = agents / "com.mseo.fx.signin.plist", agents / "com.mseo.fx.monthly.plist"
    assert [c[-1] for c in calls if c[0] == "bootstrap"] == [str(path), str(monthly), str(sign_in)]
    assert plistlib.loads(sign_in.read_bytes())["Label"] == "com.mseo.fx.signin"  # a source is on a browser adapter
    calls.clear()
    assert cli.main(["schedule", "generate", "--workspace", "fx", "--unload"], keychain=FakeKeychain()) == 0
    assert calls[0][0] == "bootout" and not path.exists() and not sign_in.exists() and not monthly.exists()
    assert {c[-1] for c in calls if c[0] == "bootout"} >= {f"gui/{os.getuid()}/{schedule.label('fx', k)}"
                                                           for k in schedule.KINDS}


def test_watchdog_plist_runs_three_times_a_day(state):
    plist = schedule.watchdog_plist()
    assert plist["Label"] == "com.mseo.watchdog"
    assert plist["ProgramArguments"][-1] == "watchdog"
    assert {"Hour": 3, "Minute": 0} in plist["StartCalendarInterval"]
    assert plist["StartCalendarInterval"] == [{"Hour": h, "Minute": m} for h, m in schedule.WATCHDOG_TIMES]
    assert (3, 0) in schedule.WATCHDOG_TIMES and len(schedule.WATCHDOG_TIMES) == 3


# ------------------------------------------------------------------ the sign-in plist (Stage C, section 12)

LAUNCHD_DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]


def test_each_kind_has_its_own_label_and_logs(root, state):
    fx = workspace.open("fx", keychain=FakeKeychain())
    weekly, sign_in = schedule.weekly_plist(fx), schedule.sign_in_plist(fx)
    assert (weekly["Label"], sign_in["Label"]) == ("com.mseo.fx.weekly", "com.mseo.fx.signin")
    assert schedule.label("fx") == schedule.label("fx", kind="weekly")
    assert weekly["StandardOutPath"].endswith("fx.weekly.out.log")
    assert sign_in["StandardErrorPath"].endswith("fx.signin.err.log")
    with pytest.raises(ValueError):
        schedule.label("fx", kind="nightly")


def test_sign_in_fires_the_day_before_the_weekly_slot_at_the_same_clock_time(root, state):
    fx = workspace.open("fx", keychain=FakeKeychain())
    tz = ZoneInfo(FX["timezone"])
    weekly = schedule.weekly_plist(fx, local_tz=tz)["StartCalendarInterval"]
    plist = schedule.sign_in_plist(fx, local_tz=tz)
    got = plist["StartCalendarInterval"]
    assert (got["Hour"], got["Minute"]) == (weekly["Hour"], weekly["Minute"])
    assert got["Weekday"] == (weekly["Weekday"] - 1) % 7
    assert LAUNCHD_DAYS[got["Weekday"]] == "Sun"  # the fixture's slot is Monday
    assert plist["ProgramArguments"][-4:] == ["doctor", "--workspace", "fx", "--sign-in"]


def test_schedule_without_a_weekly_entry_uses_monday_6(root):
    edit_config(root, "fx", lambda c: c.pop("schedule", None))
    fx = workspace.open("fx", keychain=FakeKeychain())
    s = schedule.slot(fx)
    assert (s.strftime("%a"), s.strftime("%H:%M")) == ("Mon", "06:00")


# ------------------------------------------------------------------ the exit code of `mseo run weekly` (Stage B)

@pytest.mark.parametrize("status,sources,code", [
    ("ok", None, 0),
    ("partial", {"ga4": "layout_changed"}, 1),
    ("refused", {"google_ads": "identity_mismatch"}, 1),
    ("refused", {"_job": "seal_blocked"}, 3),
])
def test_run_weekly_exits_3_only_for_a_blocked_seal(root, state, monkeypatch, status, sources, code):
    def fake(ws, *, job_id, **kw):
        return {"job_id": job_id, "status": status, "error": None, **({"sources": sources} if sources else {})}

    monkeypatch.setattr(wrap, "run_wrapped", fake)
    assert cli.main(["run", "weekly", "--workspace", "fx", "--unscheduled"], keychain=FakeKeychain()) == code


# ------------------------------------------------------------------ alerts from the wrapper (Stage C, section 10)

class Alerts:
    def __init__(self, error=None):
        self.error, self.calls = error, []

    def __call__(self, ws, out):
        self.calls.append((out["status"], out["sources"], ws.path("data", "outcomes", f"{out['job_id']}.json").exists()))
        return self.error


def test_a_crashed_child_alerts_before_the_failed_outcome_is_written(ws):
    job, alerts = "20261109T140000Z-weekly-a1a1", Alerts("alert not sent: test")
    out = wrap.run_wrapped(ws, job_id=job, argv=_child("import sys; sys.exit(4)"), timeout_s=30, alert=alerts)
    assert alerts.calls == [("failed", {"_job": "child_crashed"}, False)]
    assert out["error"].endswith("alert not sent: test")
    assert outcome.load(ws.path("data", "outcomes", f"{job}.json"))["error"] == out["error"]


def test_a_killed_job_alerts(ws):
    job, alerts = "20261109T140000Z-weekly-a2a2", Alerts()
    out = wrap.run_wrapped(ws, job_id=job, argv=_child("import time; time.sleep(60)"), timeout_s=0.5, grace_s=0.5,
                           alert=alerts)
    assert out["status"] == "killed" and alerts.calls == [("killed", {"_job": "killed"}, False)]


def test_the_wrapper_does_not_alert_for_a_child_outcome_or_not_run(ws):
    job, alerts = "20261109T140000Z-weekly-a3a3", Alerts()
    wrap.run_wrapped(ws, job_id=job, argv=_child(_write_outcome_code(ws, job, "failed")), timeout_s=30, alert=alerts)
    with lock.workspace_lock(ws.slug):
        wrap.run_wrapped(ws, job_id="20261109T140000Z-weekly-a4a4", argv=_child("pass"), timeout_s=30, alert=alerts)
    assert alerts.calls == []  # the child alerted for its own outcome; not_run is the watchdog's


def test_no_sign_in_plist_when_every_source_is_pulled_by_api(root, state, tmp_path, monkeypatch):
    def api_only(c):
        for acct in c["accounts"].values():
            if acct.get("adapter", "browser") != "api":
                acct["enabled"] = False
    edit_config(root, "fx", api_only)
    agents = tmp_path / "LaunchAgents"
    monkeypatch.setenv("MSEO_LAUNCH_AGENTS", str(agents))
    monkeypatch.setattr(schedule, "launchctl", lambda *a: 0)
    assert cli.main(["schedule", "generate", "--workspace", "fx"], keychain=FakeKeychain()) == 0
    assert sorted(p.name for p in agents.iterdir()) == ["com.mseo.fx.monthly.plist", "com.mseo.fx.weekly.plist"]


# ------------------------------------------------------------------ the monthly plist, slots (Stage D)

def test_the_monthly_plist_fires_at_07_00_on_days_2_to_15(root, state):
    fx = workspace.open("fx", keychain=FakeKeychain())
    plist = schedule.monthly_plist(fx)
    assert plist["Label"] == "com.mseo.fx.monthly"
    assert plist["ProgramArguments"][-4:] == ["run", "monthly", "--workspace", "fx"]
    assert plist["StartCalendarInterval"] == [{"Day": d, "Hour": 7, "Minute": 0} for d in range(2, 16)]
    assert plist["StandardOutPath"].endswith("fx.monthly.out.log")


def test_slots_between_lists_every_weekly_slot_in_the_range(root):
    fx = workspace.open("fx", keychain=FakeKeychain())
    tz = ZoneInfo(FX["timezone"])
    nov = schedule.slots_between(fx, dt.datetime(2026, 11, 1, tzinfo=tz), dt.datetime(2026, 12, 1, tzinfo=tz))
    assert [s.day for s in nov] == [2, 9, 16, 23, 30]
    assert all(s.astimezone(tz).strftime("%a %H:%M") == "Mon 06:00" for s in nov)
    dec = schedule.slots_between(fx, dt.datetime(2026, 12, 1, tzinfo=tz), dt.datetime(2027, 1, 1, tzinfo=tz))
    assert [s.day for s in dec] == [7, 14, 21, 28]
    fy = workspace.open("fy", keychain=FakeKeychain())
    staggered = schedule.slots_between(fy, dt.datetime(2026, 12, 1, tzinfo=tz), dt.datetime(2027, 1, 1, tzinfo=tz))
    assert staggered == [s + dt.timedelta(minutes=schedule.GAP_MIN) for s in dec]  # today's folder order


def test_generate_monthly_writes_only_the_monthly_plist(root, state, tmp_path, monkeypatch):
    agents = tmp_path / "LaunchAgents"
    monkeypatch.setenv("MSEO_LAUNCH_AGENTS", str(agents))
    assert cli.main(["schedule", "generate", "--workspace", "fx", "--monthly"], keychain=FakeKeychain()) == 0
    assert sorted(p.name for p in agents.iterdir()) == ["com.mseo.fx.monthly.plist"]
    assert cli.main(["schedule", "generate", "--workspace", "fx", "--test"], keychain=FakeKeychain()) == 3
    assert {"monthly", "test"} <= set(schedule.KINDS)


def test_unload_with_test_or_monthly_removes_only_that_job(root, state, tmp_path, monkeypatch):
    agents = tmp_path / "LaunchAgents"
    monkeypatch.setenv("MSEO_LAUNCH_AGENTS", str(agents))
    monkeypatch.setattr(schedule, "launchctl", lambda *a: 0)
    agents.mkdir()
    for kind in schedule.KINDS:
        (agents / f"{schedule.label('fx', kind)}.plist").write_text("<plist/>")
    assert cli.main(["schedule", "generate", "--workspace", "fx", "--test", "--unload"], keychain=FakeKeychain()) == 0
    assert sorted(p.name for p in agents.iterdir()) == sorted(
        f"{schedule.label('fx', k)}.plist" for k in schedule.KINDS if k != "test")
    assert cli.main(["schedule", "generate", "--workspace", "fx", "--monthly", "--unload"],
                    keychain=FakeKeychain()) == 0
    assert sorted(p.name for p in agents.iterdir()) == sorted(
        f"{schedule.label('fx', k)}.plist" for k in ("weekly", "signin"))


# ------------------------------------------------------------------ the PageSpeed key from the Keychain (section 8)

PSI_ENV = "MSEO_PSI_KEY"
PSI_ITEM = ("mseo.fx.pagespeed", "fx")
PLACEHOLDER = "psi-placeholder"


@pytest.fixture
def psi_ws(root, state):
    edit_config(root, "fx", lambda c: c.setdefault("site_audit", {}).update(psi_key_env=PSI_ENV))
    return lambda items=None: workspace.open("fx", keychain=FakeKeychain(items))


def test_the_pagespeed_key_is_read_from_the_keychain_when_its_variable_is_unset(psi_ws):
    ws = psi_ws({PSI_ITEM: {"key": PLACEHOLDER}})
    assert wrap.pagespeed_env(ws, {}) == {PSI_ENV: PLACEHOLDER}
    assert ("get", *PSI_ITEM) in ws.keychain.calls


def test_a_variable_already_set_is_kept_and_the_keychain_is_not_read(psi_ws):
    ws = psi_ws({PSI_ITEM: {"key": PLACEHOLDER}})
    assert wrap.pagespeed_env(ws, {PSI_ENV: "from-the-operator"}) == {}
    assert ws.keychain.calls == []


def test_a_missing_item_leaves_the_variable_unset(psi_ws):
    ws = psi_ws()
    assert wrap.pagespeed_env(ws, {}) == {}


@pytest.mark.parametrize("payload", [{"key": ""}, {"key": 7}, {"other": "x"}])
def test_an_unusable_item_leaves_the_variable_unset(psi_ws, payload):
    assert wrap.pagespeed_env(psi_ws({PSI_ITEM: payload}), {}) == {}


def test_the_schema_default_name_is_used_when_customer_json_names_none(root, state):
    edit_config(root, "fx", lambda c: c.get("site_audit", {}).pop("psi_key_env", None))
    ws = workspace.open("fx", keychain=FakeKeychain({PSI_ITEM: {"key": PLACEHOLDER}}))
    assert wrap.pagespeed_env(ws, {}) == {"MSEO_PSI_KEY": PLACEHOLDER}


def test_the_child_gets_the_pagespeed_key_in_its_environment(psi_ws, monkeypatch):
    monkeypatch.delenv(PSI_ENV, raising=False)
    ws = psi_ws({PSI_ITEM: {"key": PLACEHOLDER}})
    job = "20261109T140000Z-weekly-a5a5"
    code = f"import os; print('PSI=' + os.environ.get({PSI_ENV!r}, 'unset'))\n" + _write_outcome_code(ws, job)
    assert wrap.run_wrapped(ws, job_id=job, argv=_child(code), timeout_s=30)["status"] == "ok"
    assert f"PSI={PLACEHOLDER}" in ws.path("data", "logs", f"{job}.log").read_text()


def test_the_child_runs_without_the_key_when_there_is_no_item(psi_ws, monkeypatch):
    monkeypatch.delenv(PSI_ENV, raising=False)
    ws = psi_ws()
    job = "20261109T140000Z-weekly-a6a6"
    code = f"import os; print('PSI=' + os.environ.get({PSI_ENV!r}, 'unset'))\n" + _write_outcome_code(ws, job)
    assert wrap.run_wrapped(ws, job_id=job, argv=_child(code), timeout_s=30)["status"] == "ok"
    assert "PSI=unset" in ws.path("data", "logs", f"{job}.log").read_text()
