"""Routing Search Console and GA4 to the Google API adapters (the default; `set_api` keeps every other Google source on
the browser with `api: false` so each test names its API sources): the weekly job pulls them without the browser lock or the identity check, `mseo pull` uses them, and the week file reads them."""

import contextlib
import json

import pytest

from mseo import cli, doctor, week, workspace
from mseo.adapters import api_pull, browser_pull
from mseo.run import outcome
from mseo.runner import lock, weekly
from tests.conftest import browser_only, edit_config
from tests.fakes import FakeKeychain
from tests.test_google_api_pull import CRED, FakeGoogle
from tests.test_runner import NO_SEAL_CHECK, NOW, Pulls

GOOGLE_ITEM = ("mseo.fx.google_oauth", "fx")


def set_api(root, *sources, disable=()):
    def change(c):
        c["budget"] = {"weekly_tokens": 1000}
        browser_only(c)
        for s in sources:
            c["accounts"][s]["adapter"] = "api"
            c["accounts"][s].pop("api")
        for s in disable:
            c["accounts"][s]["enabled"] = False
    edit_config(root, "fx", change)


@pytest.fixture
def today(monkeypatch, tmp_path):
    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "state"))


def test_default_pulls_route_by_the_adapter(root, today, monkeypatch):
    called = []
    monkeypatch.setattr(api_pull, "pull", lambda ws, source, period, **kw: called.append(("api", source)) or (0, None, ""))
    monkeypatch.setattr(browser_pull, "pull", lambda ws, source, period, **kw: called.append(("browser", source))
                        or (0, None, ""))
    set_api(root, "search_console")
    ws = workspace.open("fx", keychain=FakeKeychain())
    pulls = weekly.default_pulls()
    pulls["search_console"](ws, {}, signed_in=True)
    pulls["ga4"](ws, {}, signed_in=True)
    assert called == [("api", "search_console"), ("browser", "ga4")]


def test_off_browser_sources_add_the_api_ones(root, today):
    every = {"open_seo", "ai_visibility", *api_pull.ADAPTERS}
    assert weekly.off_browser(workspace.open("fx", keychain=FakeKeychain())) == every  # API first by default
    set_api(root)
    assert weekly.off_browser(workspace.open("fx", keychain=FakeKeychain())) == {"open_seo", "ai_visibility"}
    set_api(root, "search_console", "ga4")
    assert weekly.off_browser(workspace.open("fx", keychain=FakeKeychain())) == {"open_seo", "ai_visibility", "search_console", "ga4"}


def test_a_job_with_only_api_sources_takes_no_browser_lock_and_no_identity_check(root, today, monkeypatch):
    set_api(root, "search_console", "ga4", disable=("google_ads", "business_profile"))
    ws = workspace.open("fx", keychain=FakeKeychain())

    def no_lock(**kw):
        raise AssertionError("an API-only job never waits for the browser")

    def no_identity(ws, **kw):
        raise AssertionError("an API-only job runs no sign-in check")
    monkeypatch.setattr(lock, "browser_lock", no_lock)
    p = Pulls(ws)
    out = weekly.run_job(ws, week="2026-W44", job_id=outcome.new_job_id(now=NOW), now=NOW,
                         pulls=p.table(["search_console", "ga4", "open_seo"]), identity_check=no_identity,
                         api_check=lambda ws: [], **NO_SEAL_CHECK)
    assert out["status"] == "ok" and [c[0] for c in p.calls] == ["search_console", "ga4", "open_seo"]


def test_api_sources_are_pulled_after_the_browser_lock_is_released(root, today, monkeypatch):
    set_api(root, "search_console")
    ws = workspace.open("fx", keychain=FakeKeychain())
    held = {"now": False}

    @contextlib.contextmanager
    def tracked(**kw):
        held["now"] = True
        yield True
        held["now"] = False
    monkeypatch.setattr(lock, "browser_lock", tracked)
    order = []

    def table(sources):
        def make(s):
            def pull(ws, period, **kw):
                order.append((s, held["now"]))
                return Pulls(ws)(s)(ws, period, **kw)
            return pull
        return {s: make(s) for s in sources}

    def ident(ws, **kw):
        return {"status": "ok", "run_id": None, "results": {s: "ok" for s in kw["sources"]}, "details": {}}
    out = weekly.run_job(ws, week="2026-W44", job_id=outcome.new_job_id(now=NOW), now=NOW,
                         pulls=table(["search_console", "ga4", "google_ads", "open_seo"]), identity_check=ident,
                         api_check=lambda ws: [], **NO_SEAL_CHECK)
    assert out["status"] == "ok"
    assert dict(order) == {"ga4": True, "google_ads": True, "search_console": False, "open_seo": False}


def test_mseo_pull_uses_the_api_adapter_when_configured(root, today, monkeypatch, capsys):
    set_api(root, "search_console")
    monkeypatch.setattr("mseo.seal.require_pull_ready", lambda ws: None)  # sealing is covered in test_google_api_pull
    kc = FakeKeychain({GOOGLE_ITEM: CRED})
    google = FakeGoogle()
    real = api_pull.pull
    monkeypatch.setattr(api_pull, "pull", lambda ws, source, period, **kw: real(ws, source, period, transport=google,
                                                                                 sleep=lambda s: None, **kw))
    code = cli.main(["pull", "--workspace", "fx", "--source", "search_console", "--week", "2026-W44", "--json"],
                    keychain=kc)
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["adapter"] == "api" and out["seen_via"] == "api:searchconsole.sites"


def test_the_week_file_reads_api_records(root, today):
    set_api(root, "search_console", "ga4")
    ws = workspace.open("fx", keychain=FakeKeychain({GOOGLE_ITEM: CRED}))
    from tests.test_export_pull import W44

    for source in ("search_console", "ga4"):
        code, rec, _ = api_pull.pull(ws, source, W44, transport=FakeGoogle(), sleep=lambda s: None)
        assert code == 0
    data = week.assemble(ws, "2026-W44")
    assert data["sources"]["search_console"]["metrics"]["clicks"] == sum(3 + i for i in range(7))
    assert data["sources"]["ga4"]["metrics"]["sessions"] == 11  # the period total, not the 14 of the summed days


def test_doctor_checks_the_google_credential_for_api_sources(root, today):
    set_api(root, "ga4")
    missing = doctor.run(workspace.open("fx", keychain=FakeKeychain()), chrome_state=root / "none")
    check = next(c for c in missing.checks if c["check"] == "Google API credential mseo.fx.google_oauth")
    assert not check["ok"] and "mseo auth google --workspace fx" in check["detail"] and "ga4" in check["detail"]
    present = doctor.run(workspace.open("fx", keychain=FakeKeychain({GOOGLE_ITEM: CRED})), chrome_state=root / "none")
    assert next(c for c in present.checks if c["check"] == "Google API credential mseo.fx.google_oauth")["ok"]


def test_the_readme_switch_command_sets_the_adapter(root, today):
    """The operator's switch, as the README gives it: workspace init --set ... --no-prompt."""
    kc = FakeKeychain({GOOGLE_ITEM: CRED})
    cli.main(["workspace", "init", "fx", "--set", "$.accounts.search_console.adapter=api",
              "--set", "$.accounts.ga4.adapter=api", "--no-prompt"], keychain=kc)
    ws = workspace.open("fx", keychain=kc)
    assert all(ws.config["accounts"][s]["adapter"] == "api" for s in ("search_console", "ga4"))
    assert {"search_console", "ga4"} <= api_pull.api_sources(ws)


def test_doctor_has_no_google_check_without_api_sources(root, today):
    set_api(root)
    report = doctor.run(workspace.open("fx", keychain=FakeKeychain()), chrome_state=root / "none")
    assert not [c for c in report.checks if "google_oauth" in c["check"]]


# ------------------------------------------------------------------ the declared fallback (design §5, item 13)

def api_rec(ws, source, status, reason=None, cls=None):
    """An API run record as api_pull.finish writes it: `reason` is the fallback_reason (api_disabled or quota)."""
    from mseo.run import record
    from tests.test_export_pull import W44

    run_id = record.new_run_id(source, now=NOW)
    r = record.build(run_id=run_id, workspace=ws.slug, source=source, adapter="api", identity=None, period=W44,
                     account_id_expected="x", account_id_seen="x" if status == "ok" else None, seen_via="none",
                     status=status, complete={"value": status == "ok", "reason": None if status == "ok" else status},
                     files=[], started=NOW, finished=NOW, error=None if status == "ok" else status,
                     failure_class=cls, fallback_reason=reason)
    record.write(ws.path("data", "runs", run_id), r)
    return (0 if status == "ok" else 1), r, status


class ApiThenBrowser:
    """search_console answers by API with `api` (status, reason, class); its browser pull ends ok. Records each call."""

    def __init__(self, api):
        self.api, self.calls = api, []

    def table(self, sources):
        def make(s):
            def pull(ws, period, **kw):
                via = "browser" if kw.get("browser") else "api"
                self.calls.append((s, via, kw.get("fallback_reason")))
                if s == "search_console" and via == "api":
                    return api_rec(ws, s, *self.api)
                return Pulls(ws)(s)(ws, period, **kw)
            return pull
        return {s: make(s) for s in sources}


def run_fallback(ws, fake):
    def ident(ws, **kw):
        return {"status": "ok", "run_id": None, "results": {s: "ok" for s in kw["sources"]}, "details": {}}
    return weekly.run_job(ws, week="2026-W44", job_id=outcome.new_job_id(now=NOW), now=NOW,
                          pulls=fake.table(["search_console", "ga4", "open_seo"]), identity_check=ident,
                          api_check=lambda ws: [], **NO_SEAL_CHECK)


@pytest.mark.parametrize("reason", ["api_disabled", "quota"])
def test_a_record_that_declares_a_fallback_never_reaches_the_browser(root, today, reason):
    """Sealed workspaces are API-only (2026-11-28): even a record carrying a fallback_reason stops at its own class."""
    set_api(root, "search_console", disable=("google_ads", "business_profile"))
    ws = workspace.open("fx", keychain=FakeKeychain())
    fake = ApiThenBrowser(("error", reason, "agent_error"))
    out = run_fallback(ws, fake)
    assert [via for s, via, _ in fake.calls if s == "search_console"] == ["api"]
    assert out["sources"]["search_console"] == "agent_error"


@pytest.mark.parametrize("status, cls", [("auth_failed", "api_auth_failed"), ("no_access", "api_no_access"),
                                         ("error", "agent_error")])
def test_an_api_failure_without_a_fallback_reason_stops_the_source(root, today, status, cls):
    set_api(root, "search_console", disable=("google_ads", "business_profile"))
    ws = workspace.open("fx", keychain=FakeKeychain())
    fake = ApiThenBrowser((status, None, cls))
    out = run_fallback(ws, fake)
    assert [via for s, via, _ in fake.calls if s == "search_console"] == ["api"]  # never the browser
    assert out["sources"]["search_console"] == cls


def _pull_cli(root, monkeypatch, capsys, api):
    set_api(root, "search_console")
    monkeypatch.setattr("mseo.seal.require_pull_ready", lambda ws: None)
    browser = []
    monkeypatch.setattr(api_pull, "pull", lambda ws, s, period, **kw: api_rec(ws, s, *api))
    monkeypatch.setattr(browser_pull, "pull", lambda ws, s, period, **kw: browser.append(kw.get("fallback_reason"))
                        or api_rec(ws, s, "ok"))
    code = cli.main(["pull", "--workspace", "fx", "--source", "search_console", "--week", "2026-W44", "--json"],
                    keychain=FakeKeychain())
    return code, json.loads(capsys.readouterr().out), browser


def test_mseo_pull_never_falls_back_even_with_a_reason(root, today, monkeypatch, capsys):
    code, out, browser = _pull_cli(root, monkeypatch, capsys, ("error", "quota", "agent_error"))
    assert browser == [] and code == 1 and "api_fallback" not in out


def test_mseo_pull_does_not_fall_back_without_a_reason(root, today, monkeypatch, capsys):
    code, out, browser = _pull_cli(root, monkeypatch, capsys, ("auth_failed", None, "api_auth_failed"))
    assert browser == [] and code == 1 and out["status"] == "auth_failed" and "api_fallback" not in out


def test_the_deprecated_fallback_list_is_gone():
    assert not hasattr(api_pull, "FALLBACK")
