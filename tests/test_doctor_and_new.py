"""mseo doctor and mseo workspace new."""

from __future__ import annotations

import json
import plistlib
import subprocess
from pathlib import Path

import pytest

from mseo import cli, doctor, identity, seal, sources, workspace
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_EXISTS, EXIT_FAIL, EXIT_OK
from tests.conftest import FX, broken_workspace, browser_only, edit_config
from tests.fakes import FakeKeychain
from tests.test_seal import passing_live_test


@pytest.fixture(autouse=True)
def _mac_wake_covers_the_schedule(monkeypatch):
    """Doctor's `Mac wake scheduled` item reads the Mac's repeating wake: here it is a daily wake at 00:00, which
    covers any schedule, so these tests never read this Mac's real pmset."""
    from mseo.runner import wake

    monkeypatch.setattr(wake, "_read_sched", lambda: "Repeating power events:\n  wakepoweron at 12:00AM every day\n")

WP = {"site": FX["cms"]["site"], "user": "u", "app_password": "p"}
PROFILE_FOLDER = "Profile 3"
SHEET_ID = "S" * 30
PASS = {"status": "pass", "rows": []}


@pytest.fixture
def chrome_state(tmp_path):
    path = tmp_path / "chrome" / "Local State"
    path.parent.mkdir()
    path.write_text(json.dumps({"profile": {"info_cache": {PROFILE_FOLDER: {"name": FX["identity"]["chrome_profile"]}}}}))
    return path


WS_DOWNLOADS = f"Chrome downloads go to data/inbox ({FX['identity']['chrome_profile']})"
OVERRIDE_PROFILE, OVERRIDE_FOLDER = "mseo-fx-override", "Profile 9"


def set_downloads(chrome_state, folder, profile_folder=PROFILE_FOLDER) -> None:
    prefs = chrome_state.parent / profile_folder / "Preferences"
    prefs.parent.mkdir(exist_ok=True)
    prefs.write_text(json.dumps({"download": {"default_directory": str(folder)}}))


PSI_ITEM = ("mseo.fx.pagespeed", "fx")


def install_jobs(ws, monkeypatch, kinds=("weekly", "monthly")) -> Path:
    """Write the workspace's plists for `kinds`, each running the pinned release's Python (which the sealed guard
    runs too) with this process's state folder, so the release, plist and state-folder checks pass. Returns the
    LaunchAgents folder."""
    from mseo import release
    from mseo.runner import lock, schedule

    python = seal.guard_interpreter(ws) or "/usr/bin/python3"
    monkeypatch.setattr(release, "job_python", lambda: Path(python))
    folder = schedule.agents_dir()
    folder.mkdir(parents=True, exist_ok=True)
    for kind in kinds:
        name = schedule.label(ws.slug, kind)
        (folder / f"{name}.plist").write_bytes(plistlib.dumps({"Label": name, "ProgramArguments": [python, "-m", "mseo"],
                                                                  "EnvironmentVariables": {
                                                                      "MSEO_STATE_DIR": str(lock.state_dir())}}))
    return folder


def configure_alerts(root, monkeypatch) -> None:
    """A healthy operator has alerts and a heartbeat configured (audit H4)."""
    alerts = root.parent / "alerts.toml"
    alerts.write_text('to = "ops@example.test"\nfrom = "mseo@example.test"\nheartbeat_url = "https://hc.example/ping/t"\n')
    monkeypatch.setenv("MSEO_ALERTS_CONFIG", str(alerts))


@pytest.fixture
def healthy(dormant_browser, root, chrome_state, monkeypatch):
    """fx with every Google source signing in through the browser (the Chrome checks below need one), sealed, with
    its PageSpeed key, its weekly and monthly jobs and the heartbeat in place."""
    kc = FakeKeychain({("mseo.fx.wordpress", "fx"): WP, PSI_ITEM: {"key": "k"}})
    edit_config(root, "fx", lambda c: browser_only(c)["accounts"]["google_ads"].update(scripts_sheet_id=SHEET_ID))
    ws = workspace.open("fx", keychain=kc)
    configure_alerts(root, monkeypatch)  # before the seal: an override set after it stales the seal
    seal.seal(ws, live_test=passing_live_test, pull_test=lambda *_: PASS, sync=lambda: None, chrome_state=chrome_state)
    set_downloads(chrome_state, ws.path("data", "inbox"))
    monkeypatch.setattr(doctor, "tool_path", lambda name: f"/usr/local/bin/{name}")
    monkeypatch.setenv("MSEO_TODAY", "2026-11-04")
    install_jobs(ws, monkeypatch)
    return ws, kc


def _failed(report) -> dict:
    return {c["check"]: c["detail"] for c in report.checks if not c["ok"]}


# ---------------------------------------------------------------- blocking checks (Stage C, section 6)

def test_blocking_checks_are_empty_on_a_healthy_workspace(healthy, chrome_state):
    ws, _ = healthy
    assert doctor.blocking_checks(ws, chrome_state=chrome_state) == []


def test_blocking_checks_need_no_keychain(healthy, chrome_state):
    from mseo.watchdog import _NoKeychain

    ws = workspace.open("fx", keychain=_NoKeychain())
    assert doctor.blocking_checks(ws, chrome_state=chrome_state) == []


def _browser_first(root):
    """Every Google source pulled by the browser first (api: false), where the download folder decides the skip."""
    edit_config(root, "fx", browser_only)
    return workspace.open("fx", keychain=FakeKeychain())


def test_a_wrong_download_folder_is_a_failed_check(healthy, root, chrome_state, tmp_path):
    _browser_first(root)
    ws = workspace.open("fx", keychain=healthy[1])
    set_downloads(chrome_state, tmp_path / "Downloads")
    got = {c["check"]: c for c in doctor.blocking_checks(ws, chrome_state=chrome_state)}
    item = got[WS_DOWNLOADS]
    assert item["ok"] is False and str(tmp_path / "Downloads") in item["detail"]


def test_a_wrong_download_folder_does_not_skip_sources_that_pull_by_api_first(healthy, root, chrome_state,
                                                                            tmp_path):
    """Search Console, GA4, Google Ads and Business Profile go by API first: the download folder matters only to
    their browser fallback, so a wrong one is a note, not a skipped source."""
    edit_config(root, "fx", lambda c: [c["accounts"][s].pop("api", None) for s in c["accounts"]])
    ws = workspace.open("fx", keychain=FakeKeychain())
    set_downloads(chrome_state, tmp_path / "Downloads")
    item = {c["check"]: c for c in doctor._blocking_items(ws, chrome_state)}[WS_DOWNLOADS]
    assert item["ok"] is True and "fallback" in item["detail"] and str(tmp_path / "Downloads") in item["detail"]
    assert WS_DOWNLOADS not in {c["check"] for c in doctor.blocking_checks(ws, chrome_state=chrome_state)}
    edit_config(root, "fx", lambda c: c["accounts"]["search_console"].update(api=False))
    ws = workspace.open("fx", keychain=FakeKeychain())
    got = {c["check"]: c for c in doctor.blocking_checks(ws, chrome_state=chrome_state)}
    assert got[WS_DOWNLOADS]["skips"] == ["search_console"]


def test_a_missing_profile_is_one_failed_check_not_two(healthy, tmp_path):
    ws, _ = healthy
    missing = tmp_path / "no-chrome" / "Local State"
    failed = {c["check"] for c in doctor.blocking_checks(ws, chrome_state=missing)}
    assert failed == {f"Chrome profile {FX['identity']['chrome_profile']}"}


def test_unreadable_preferences_are_a_failed_download_check_not_an_exception(healthy, chrome_state):
    ws, _ = healthy
    (chrome_state.parent / PROFILE_FOLDER / "Preferences").write_text("{not json")
    assert WS_DOWNLOADS in {c["check"] for c in doctor.blocking_checks(ws, chrome_state=chrome_state)}


def _with_override(root, chrome_state):
    """business_profile runs under a temporary override identity with its own Chrome profile."""
    cache = json.loads(chrome_state.read_text())
    cache["profile"]["info_cache"][OVERRIDE_FOLDER] = {"name": OVERRIDE_PROFILE}
    chrome_state.write_text(json.dumps(cache))
    edit_config(root, "fx", lambda c: c["accounts"]["business_profile"].update(identity_override={
        "email": "operator@agency.example", "chrome_profile": OVERRIDE_PROFILE, "allow_shared": True,
        "temporary": True, "until": "grant lands"}))
    return workspace.open("fx", keychain=FakeKeychain())


def test_every_browser_profile_has_its_download_folder_checked(healthy, root, chrome_state, tmp_path):
    _browser_first(root)
    ws = _with_override(root, chrome_state)
    set_downloads(chrome_state, tmp_path / "Downloads", OVERRIDE_FOLDER)
    got = {c["check"]: c for c in doctor.blocking_checks(ws, chrome_state=chrome_state)}
    item = got[f"Chrome downloads go to data/inbox ({OVERRIDE_PROFILE})"]
    assert item["skips"] == ["business_profile"]
    assert WS_DOWNLOADS not in got
    set_downloads(chrome_state, ws.path("data", "inbox"), OVERRIDE_FOLDER)
    assert f"Chrome downloads go to data/inbox ({OVERRIDE_PROFILE})" not in {
        c["check"] for c in doctor.blocking_checks(ws, chrome_state=chrome_state)}


def test_source_level_checks_name_the_sources_they_skip(healthy, root, chrome_state, tmp_path):
    def change(c):
        c["accounts"]["google_ads"].pop("scripts_sheet_id")
        c.pop("budget")
    edit_config(root, "fx", change)
    set_downloads(chrome_state, tmp_path / "Downloads")
    ws = _browser_first(root)
    got = {c["check"]: c.get("skips") for c in doctor.blocking_checks(ws, chrome_state=chrome_state)}
    assert got["Google Ads Sheet ID set"] == ["google_ads"]
    assert "open_seo identity check" not in got  # OpenSEO has no browser identity
    assert got[WS_DOWNLOADS] == sources.browser_sources(ws)  # the one predicate, in registry order
    assert got["weekly token budget"] is None and got["seal current"] is None


def test_profile_download_dir_reads_the_preference(healthy, chrome_state):
    ws, _ = healthy
    assert identity.profile_download_dir(ws, chrome_state.parent) == str(ws.path("data", "inbox"))
    (chrome_state.parent / PROFILE_FOLDER / "Preferences").unlink()
    assert identity.profile_download_dir(ws, chrome_state.parent) is None
    with pytest.raises(identity.ProfileMissing):
        identity.profile_download_dir(ws, chrome_state.parent / "nowhere")


def test_the_sheet_id_is_needed_when_google_ads_is_enabled(healthy, root, chrome_state):
    edit_config(root, "fx", lambda c: c["accounts"]["google_ads"].pop("scripts_sheet_id"))
    ws = workspace.open("fx", keychain=FakeKeychain())
    assert "Google Ads Sheet ID set" in {c["check"] for c in doctor.blocking_checks(ws, chrome_state=chrome_state)}
    edit_config(root, "fx", lambda c: c["accounts"]["google_ads"].update(enabled=False))
    ws = workspace.open("fx", keychain=FakeKeychain())
    assert "Google Ads Sheet ID set" not in {c["check"] for c in doctor.blocking_checks(ws, chrome_state=chrome_state)}


def test_an_unsealed_edit_leaves_the_pull_seal_and_warns_about_publishing(healthy, root, chrome_state):
    _, kc = healthy
    edit_config(root, "fx", lambda c: c["schedule"]["weekly"].update(time="07:00"))
    ws = workspace.open("fx", keychain=kc)
    report = doctor.run(ws, chrome_state=chrome_state)
    checks = {c["check"]: c for c in report.checks}
    assert checks["seal current"]["ok"] is True
    assert checks["publishing seal"]["ok"] is True and "publishing is blocked" in checks["publishing seal"]["detail"]
    assert report.code == EXIT_OK


def test_a_sealed_edit_stops_the_pull_seal(healthy, root, chrome_state):
    edit_config(root, "fx", lambda c: c["accounts"]["ga4"].update(id="999999999"))
    ws = workspace.open("fx", keychain=FakeKeychain())
    assert "seal current" in {c["check"] for c in doctor.blocking_checks(ws, chrome_state=chrome_state)}


def test_doctor_passes_on_a_healthy_sealed_workspace(healthy, chrome_state):
    ws, _ = healthy
    report = doctor.run(ws, chrome_state=chrome_state)
    assert report.code == EXIT_OK, _failed(report)
    doctor.write_record(ws, report)
    record = json.loads(ws.path("data", "weekly", "2026-W45", "preflight.run.json").read_text())
    assert record["status"] == "ok" and record["source"] == "preflight"


def test_doctor_lists_each_failed_check(healthy, chrome_state):
    ws, kc = healthy
    kc.items.clear()
    (ws.root / "zz").mkdir()  # not a sibling: inside fx
    (ws.root.parent / "fz").mkdir()  # a new sibling leaves an allow-list seal current
    settings = ws.path(".claude", "settings.json")
    settings.write_text(settings.read_text().replace('"dontAsk"', '"default"'))  # a hand edit stales it
    report = doctor.run(ws, chrome_state=chrome_state)
    assert report.code == EXIT_COULD_NOT_RUN  # a stale seal is exit 3, not 1
    failed = {c["check"] for c in report.checks if not c["ok"]}
    assert "WordPress credential mseo.fx.wordpress" in failed
    assert "seal current" in failed


def test_doctor_without_a_seal(root, chrome_state, monkeypatch):
    monkeypatch.setattr(doctor, "tool_path", lambda name: None)
    ws = workspace.open("fx", keychain=FakeKeychain())
    failed = {c["check"] for c in doctor.run(ws, chrome_state=chrome_state).checks if not c["ok"]}
    assert {"seal current", "deslop installed"} <= failed


def test_doctor_needs_an_account_id_per_enabled_source(healthy, chrome_state):
    ws, _ = healthy
    names = {c["check"] for c in doctor.run(ws, chrome_state=chrome_state).checks}
    assert {"google_ads ID set", "ga4 ID set", "search_console ID set"} <= names


def test_doctor_cli_bad_config_is_3(root):
    (root / "fx" / "customer.json").write_text("{}")
    assert cli.main(["doctor", "--workspace", "fx"], keychain=FakeKeychain()) == EXIT_COULD_NOT_RUN


def test_doctor_cli_json(healthy, capsys, monkeypatch, chrome_state):
    _, kc = healthy
    monkeypatch.setattr(doctor, "CHROME_LOCAL_STATE", chrome_state)
    assert cli.main(["doctor", "--workspace", "fx", "--json"], keychain=kc) == EXIT_OK
    assert json.loads(capsys.readouterr().out)["status"] == "ok"


# ---------------------------------------------------------------- doctor --sign-in and --live (section 6)

@pytest.fixture
def agent_env(healthy, tmp_path, monkeypatch, chrome_state):
    # the state folder stays the one `healthy` sealed with (conftest isolates it): the seal records it
    monkeypatch.setattr(doctor, "CHROME_LOCAL_STATE", chrome_state)
    monkeypatch.setattr(doctor, "BROWSER_WAIT_S", 0)
    return healthy


def _runs(ws) -> list[str]:
    folder = ws.path("data", "runs")
    return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []


def _messages(capsys) -> list[str]:
    return capsys.readouterr().out.splitlines()


def test_sign_in_with_a_signed_out_profile_prints_login_expired(agent_env, capsys, monkeypatch):
    from tests.fake_agent import SIGNED_OUT_PAGE, FakeRunner

    ws, kc = agent_env
    monkeypatch.setattr(doctor, "AGENT_RUNNER", FakeRunner({"snapshot-account.txt": SIGNED_OUT_PAGE}))
    assert cli.main(["doctor", "--workspace", "fx", "--sign-in"], keychain=kc) == EXIT_FAIL
    msgs = _messages(capsys)
    assert any(FX["identity"]["email"] in m and "login_expired" in m for m in msgs), msgs
    records = [json.loads((ws.path("data", "runs", r, "record.json")).read_text()) for r in _runs(ws)]
    assert [r["source"] for r in records] == ["sign_in"]
    assert records[0]["period"] == {"start": "2026-11-02", "end": "2026-11-08", "tz": FX["timezone"]}


def test_sign_in_signs_in_once_per_identity(agent_env, capsys, monkeypatch):
    from tests.fake_agent import ACCOUNT_PAGE, FakeRunner

    ws, kc = agent_env
    page = ACCOUNT_PAGE.format(name="Agent", email=FX["identity"]["email"])
    monkeypatch.setattr(doctor, "AGENT_RUNNER", FakeRunner({"snapshot-account.txt": page}))
    assert cli.main(["doctor", "--workspace", "fx", "--sign-in", "--json"], keychain=kc) == EXIT_OK
    assert json.loads(capsys.readouterr().out)["classes"] == {FX["identity"]["email"]: None}
    assert len(_runs(ws)) == 1


def test_sign_in_with_the_browser_lock_held_exits_3_and_writes_no_record(agent_env, monkeypatch):
    from mseo.runner import lock

    ws, kc = agent_env
    monkeypatch.setattr(doctor, "AGENT_RUNNER", lambda *a, **kw: pytest.fail("no agent may run"))
    with lock.browser_lock(wait_s=0) as held:
        assert held
        assert cli.main(["doctor", "--workspace", "fx", "--sign-in"], keychain=kc) == EXIT_COULD_NOT_RUN
    assert _runs(ws) == []


@pytest.mark.parametrize("flag", ["--sign-in", "--live"])
def test_a_stale_pull_seal_exits_3_and_writes_no_record(agent_env, root, monkeypatch, flag):
    _, kc = agent_env
    edit_config(root, "fx", lambda c: c["accounts"]["ga4"].update(id="999999999"))
    monkeypatch.setattr(doctor, "AGENT_RUNNER", lambda *a, **kw: pytest.fail("no agent may run"))
    assert cli.main(["doctor", "--workspace", "fx", flag], keychain=kc) == EXIT_COULD_NOT_RUN
    assert _runs(workspace.open("fx", keychain=kc)) == []


def test_live_prints_one_line_per_source(agent_env, capsys, monkeypatch):
    ws, kc = agent_env
    classes = {"google_ads": None, "ga4": "no_access", "search_console": None, "open_seo": None,
               "business_profile": None}
    seen = {}

    def fake_check(w, **kw):
        seen.update(kw)
        return {"status": "ok", "run_id": None, "results": {}, "details": {}, "classes": classes,
                "not_pulled": ["ga4"], "sign_in": "ok"}

    monkeypatch.setattr(doctor, "_identity_check", fake_check)
    assert cli.main(["doctor", "--workspace", "fx", "--live"], keychain=kc) == EXIT_FAIL
    lines = [m for m in _messages(capsys) if m.split(":")[0] in classes]
    assert len(lines) == len(classes)
    ga4 = next(m for m in lines if m.startswith("ga4:"))
    assert "no_access" in ga4 and "Grant it access" in ga4
    assert seen["period"]["start"] == "2026-11-02"


# ---------------------------------------------------------------- workspace new

@pytest.fixture
def no_reseal(monkeypatch):
    calls = []
    monkeypatch.setattr(seal, "reseal_all", lambda **kw: calls.append(kw) or {})
    return calls


def test_new_creates_a_repo_from_the_template(root, no_reseal):
    assert cli.main(["workspace", "new", "acme-dental"]) == EXIT_OK
    new = root / "acme-dental"
    assert (new / ".git").is_dir() and (new / "customer.json").is_file() and (new / "data" / "content_log.json").is_file()
    assert json.loads((new / "customer.json").read_text())["slug"] == "acme-dental"
    assert subprocess.run(["git", "-C", str(new), "status", "--porcelain"], capture_output=True, text=True).stdout
    assert no_reseal and no_reseal[0]["exclude"] == "acme-dental"


def test_an_unfilled_template_cannot_run(root, no_reseal):
    cli.main(["workspace", "new", "acme-dental"])
    with pytest.raises(workspace.ConfigInvalid):
        workspace.open("acme-dental")


def test_new_refuses_an_existing_slug(root, no_reseal):
    assert cli.main(["workspace", "new", "fx"]) == EXIT_EXISTS
    assert not no_reseal


@pytest.mark.parametrize("slug", ["Bad", "../x", "a"])
def test_new_refuses_bad_slugs(root, no_reseal, slug):
    assert cli.main(["workspace", "new", slug]) == EXIT_COULD_NOT_RUN


def test_new_inside_a_workspace_is_refused(root, no_reseal, monkeypatch):
    monkeypatch.chdir(root / "fx")
    assert cli.main(["workspace", "new", "acme-dental"]) == EXIT_COULD_NOT_RUN
    assert not (root / "acme-dental").exists()


# ---------------------------------------------------------------- workspace seal --all

def _fake_reseal(monkeypatch, result):
    calls = []
    monkeypatch.setattr(seal, "reseal_all", lambda **kw: calls.append(kw) or result)
    return calls


def test_seal_all_reseals_every_workspace_with_the_pull_test(root, monkeypatch, capsys):
    calls = _fake_reseal(monkeypatch, {"fx": {"code": 0, "live_test": "pass"}, "fy": {"code": 0, "live_test": "pass"}})
    assert cli.main(["workspace", "seal", "--all", "--pull-test"]) == EXIT_OK
    assert calls and calls[0].get("exclude") is None and calls[0]["pull_test"] is not None
    out = capsys.readouterr().out
    assert "fx" in out and "fy" in out


def test_seal_all_exits_3_when_any_workspace_could_not_be_sealed(root, monkeypatch):
    _fake_reseal(monkeypatch, {"fx": {"code": 0, "live_test": "pass"}, "fy": {"code": 3, "error": "boom"}})
    assert cli.main(["workspace", "seal", "--all"]) == 3


def test_seal_all_exits_1_when_a_check_failed_but_none_crashed(root, monkeypatch):
    _fake_reseal(monkeypatch, {"fx": {"code": 1, "live_test": "fail"}})
    assert cli.main(["workspace", "seal", "--all"]) == 1


@pytest.mark.parametrize("argv", [["workspace", "seal", "--all", "--workspace", "fx"],
                                  ["workspace", "seal", "--all", "--approve"], ["workspace", "seal"]])
def test_seal_all_refuses_a_workspace_or_approve_alongside_it(root, monkeypatch, argv):
    _fake_reseal(monkeypatch, {})
    assert cli.main(argv) == 3


def test_a_macos_refusal_of_chrome_preferences_does_not_skip_sources(root, monkeypatch, tmp_path):
    from mseo import doctor, identity
    from mseo import workspace as workspace_mod
    from tests.fakes import FakeKeychain

    def refuse(*a, **kw):
        raise identity.ChromeDataRefused("macOS refused the read of Preferences")

    monkeypatch.setattr(identity, "profile_download_dir", refuse)
    ws = workspace_mod.open("fx", keychain=FakeKeychain())
    item = doctor._downloads_item(ws, tmp_path / "Local State", ws.config["identity"]["chrome_profile"], ["ga4"])
    assert item["ok"] and "not checked here" in item["detail"]


# ---------------------------------------------------------------- setup checks (design api-first-automation §2)

def _setup(ws) -> dict:
    return {c["check"]: c for c in doctor._setup_items(ws)}


def test_setup_items_pass_on_a_healthy_machine(healthy):
    ws, _ = healthy
    items = doctor._setup_items(ws)
    assert all(c["ok"] for c in items), [c for c in items if not c["ok"]]
    names = {c["check"] for c in items}
    assert {doctor.SEAL_RULES, doctor.HEARTBEAT, f"{doctor.PAGESPEED} mseo.fx.pagespeed", doctor.NO_TEST_PLIST,
            "weekly launchd job installed", "monthly launchd job installed"} == names


def test_setup_items_are_in_the_doctor_but_not_the_blocking_checks(root, chrome_state, monkeypatch):
    ws, _ = broken_workspace("missing_plist", root, monkeypatch)
    assert "monthly launchd job installed" in {c["check"] for c in doctor.run(ws, chrome_state=chrome_state).checks}
    assert not ({c["check"] for c in doctor._setup_items(ws)}
                & {c["check"] for c in doctor._blocking_items(ws, chrome_state)})


def test_each_config_problem_is_one_failed_line_naming_the_field(root, monkeypatch):
    ws, _ = broken_workspace("export_adapter", root, monkeypatch)
    item = _setup(ws)["seal rule accounts.ga4.adapter"]
    assert item["ok"] is False and "adapter is export" in item["detail"] and "set accounts.ga4.adapter to api" in \
        item["detail"]
    assert doctor.SEAL_RULES not in _setup(ws)


def test_no_heartbeat_fails_the_doctor_naming_heartbeat_url(root, monkeypatch):
    ws, _ = broken_workspace("no_heartbeat", root, monkeypatch)
    item = _setup(ws)[doctor.HEARTBEAT]
    assert item["ok"] is False and "heartbeat_url" in item["detail"]


def test_a_test_plist_fails_the_doctor(root, monkeypatch):
    ws, _ = broken_workspace("test_schedule", root, monkeypatch)
    item = _setup(ws)[doctor.NO_TEST_PLIST]
    assert item["ok"] is False and "com.mseo.fx.test.plist" in item["detail"] and "--test --unload" in item["detail"]


def test_a_missing_pagespeed_key_fails_the_doctor_naming_the_item(root, monkeypatch):
    ws, _ = broken_workspace("no_psi_key", root, monkeypatch)
    item = _setup(ws)[f"{doctor.PAGESPEED} mseo.fx.pagespeed"]
    assert item["ok"] is False and "mseo.fx.pagespeed" in item["detail"] and "--source pagespeed" in item["detail"]


def test_no_pagespeed_check_without_a_site_audit(root, monkeypatch):
    ws, _ = broken_workspace("no_psi_key", root, monkeypatch)
    monkeypatch.setattr(doctor, "site_audit_on", lambda w: False)
    assert not any(name.startswith(doctor.PAGESPEED) for name in _setup(ws))


def test_a_missing_monthly_plist_fails_the_doctor(root, monkeypatch):
    ws, _ = broken_workspace("missing_plist", root, monkeypatch)
    got = _setup(ws)
    assert got["weekly launchd job installed"]["ok"] is True
    item = got["monthly launchd job installed"]
    assert item["ok"] is False and "com.mseo.fx.monthly.plist" in item["detail"] and "--monthly --load" in item["detail"]


@pytest.mark.parametrize("name", ["_baseline", "no_account"])
def test_the_healthy_machine_passes_every_setup_check(root, monkeypatch, name):
    ws, _ = broken_workspace(name, root, monkeypatch)
    assert all(c["ok"] for c in doctor._setup_items(ws)), [c for c in doctor._setup_items(ws) if not c["ok"]]


# ---------------------------------------------------------------- identity rows: browser sign-in only

def test_api_sources_open_seo_and_companions_have_no_browser_identity(root):
    ws = workspace.open("fx", keychain=FakeKeychain())
    rows = {c["check"]: c for c in doctor._source_items(ws) if c["check"].endswith("identity check")}
    assert set(rows) == {f"{s} identity check" for s in ws.enabled_sources()}
    assert all(c["ok"] and c["detail"] == doctor.NO_BROWSER_IDENTITY for c in rows.values())
    assert not doctor.signs_in_by_browser(ws, "ai_visibility")


def test_a_browser_source_without_a_lister_is_unchecked(root, monkeypatch):
    edit_config(root, "fx", browser_only)
    ws = workspace.open("fx", keychain=FakeKeychain())
    monkeypatch.setattr(identity, "LISTERS", {k: v for k, v in identity.LISTERS.items() if k != "business_profile"})
    item = {c["check"]: c for c in doctor._source_items(ws)}["business_profile identity check"]
    assert item["ok"] is False and item["detail"] == doctor.UNCHECKED and item["skips"] == ["business_profile"]
    assert "set adapter: api and run mseo auth, or add a lister" in item["detail"]
    edit_config(root, "fx", lambda c: c["accounts"]["business_profile"].update(check="manual"))
    ws = workspace.open("fx", keychain=FakeKeychain())
    assert {c["check"]: c for c in doctor._source_items(ws)}["business_profile identity check"]["ok"] is True


# ---------------------------------------------------------------- the Google API credential items (review 2026-11-26)

@pytest.mark.parametrize("adapter", [None, "browser"])
def test_a_missing_credential_fails_for_a_source_that_goes_by_api_by_default(root, adapter):
    """API first is the default (api_pull.uses_api): without `api: false`, a missing credential is a failed check
    with the re-auth fix, whatever `adapter` says, never "pull by browser"."""
    def setup(c):
        for source in ("ga4", "search_console"):
            c["accounts"][source].pop("adapter", None)
            if adapter:
                c["accounts"][source]["adapter"] = adapter
    edit_config(root, "fx", setup)
    ws = workspace.open("fx", keychain=FakeKeychain())
    item = next(c for c in doctor.run(ws, chrome_state=root / "none").checks
                if c["check"] == "Google API credential mseo.fx.google_oauth")
    assert item["ok"] is False and "run mseo auth google --workspace fx" in item["detail"]
    assert "pull by browser" not in item["detail"]
    blocking = {c["check"] for c in doctor.blocking_checks(ws, chrome_state=root / "none")}
    assert not any(n.startswith("Google API credential") for n in blocking)  # a setup check, never a watchdog blocker


def test_a_browser_only_source_needs_no_api_credential(root):
    edit_config(root, "fx", lambda c: [c["accounts"][s].update(api=False, adapter="browser")
                                       for s in ("ga4", "search_console")])
    ws = workspace.open("fx", keychain=FakeKeychain())
    assert not any(c["check"] == "Google API credential mseo.fx.google_oauth"
                   for c in doctor.run(ws, chrome_state=root / "none").checks)
