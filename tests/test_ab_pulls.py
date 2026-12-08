"""The agent-browser paths of the sign-in check and the Ads Sheet pull: Python drives Chrome, no LLM."""

from __future__ import annotations

import datetime as dt

import pytest

from mseo import identity, seal, workspace
from mseo.browser import ab
from mseo.run import record
from tests.conftest import FX
from tests.fake_agent import FakeRunner
from tests.fakes import FakeKeychain
from tests.test_ab import FakeAB

NOW = dt.datetime(2026, 11, 9, 14, 0, tzinfo=dt.UTC)
PERIOD = {"start": "2026-11-02", "end": "2026-11-08", "tz": "America/Los_Angeles"}
EMAIL = FX["identity"]["email"]


@pytest.fixture(autouse=True)
def attach_on(monkeypatch):
    monkeypatch.setenv(ab.ATTACH_ENV, "1")


@pytest.fixture
def ws(root):
    return workspace.open("fx", keychain=FakeKeychain())


def test_attaching_to_chrome_is_off_by_default(ws, monkeypatch):
    monkeypatch.delenv(ab.ATTACH_ENV)
    with pytest.raises(ab.Unavailable, match="Allow"):
        ab.for_run(ws, "search_console")


def _account(url, text):
    return FakeAB({("get", "url"): {"success": True, "data": {"url": url}},
                   ("read",): {"success": True, "data": {"content": text}}})


class NoAgent:
    def __call__(self, *a, **k):
        raise AssertionError("the LLM agent must not run when agent-browser answers")


def _sign_in(ws, monkeypatch, fake, runner=None):
    monkeypatch.setattr(ab, "subprocess_runner", fake)
    return identity.sign_in_check(ws, "search_console", period=PERIOD, runner=runner or NoAgent(), now=NOW,
                                  require_seal=False)


def test_sign_in_by_agent_browser_reads_the_account_page_without_an_agent(ws, monkeypatch):
    out = _sign_in(ws, monkeypatch, _account("https://myaccount.google.com/", f"Welcome, Agent Fx\n{EMAIL.upper()}"))
    assert out["status"] == "ok", out
    rec = record.load(ws.path("data", "runs", out["run_id"], "record.json"))
    assert rec["seen_via"] == "page:google_account" and rec["account_id_seen"] == EMAIL and rec["usage"] is None
    assert [f["path"] for f in rec["files"]] == [identity.SIGN_IN_SNAPSHOT]


def test_a_signed_out_profile_is_auth_failed(ws, monkeypatch):
    out = _sign_in(ws, monkeypatch, _account("https://accounts.google.com/v3/signin/identifier", "Sign in"))
    assert out["status"] == "auth_failed"


def test_another_account_is_wrong_account_and_its_page_is_not_kept(ws, monkeypatch):
    out = _sign_in(ws, monkeypatch, _account("https://myaccount.google.com/", "Welcome\nsomeone@else.example"))
    assert out["status"] == "wrong_account"
    rec = record.load(ws.path("data", "runs", out["run_id"], "record.json"))
    assert rec["files"] == [] and not ws.path("data", "runs", out["run_id"], identity.SIGN_IN_SNAPSHOT).exists()


def test_a_chrome_that_cannot_be_reached_falls_back_to_the_agent(browser_agent, ws, monkeypatch):
    from tests.fake_agent import ACCOUNT_PAGE

    fake = FakeAB({("tab",): {"success": False, "error": "No running Chrome instance found"}})
    page = ACCOUNT_PAGE.format(name="Agent Fx", email=EMAIL)
    out = _sign_in(ws, monkeypatch, fake, runner=FakeRunner({"snapshot-account.txt": page}))
    assert out["status"] == "ok", out


def test_a_step_that_fails_after_attaching_is_an_error_with_the_step(ws, monkeypatch):
    fake = FakeAB({("read",): {"success": False, "error": "Target closed"}})
    out = _sign_in(ws, monkeypatch, fake)
    assert out["status"] == "error" and "Target closed" in out["error"]


# ------------------------------------------------------------------ the Ads Sheet pull

def _sheet_chrome(ws, *, slug="fx", account_email=EMAIL, drop=()):
    """A fake agent-browser whose `tab new <export url>` saves that tab's CSV in the inbox, as Chrome does."""
    from mseo.adapters import google_ads_sheet as sheet
    from tests import test_ads_sheet as t

    by_gid = {sheet.MANIFEST_GID: t.tab_bytes(slug, sheet.MANIFEST)}
    by_gid |= {g: t.tab_bytes(slug, name) for name, g in t.gids(slug).items()}
    state = {"url": "https://myaccount.google.com/"}

    def tab_new(argv):
        url = [a for a in argv if a.startswith("https://")][0]
        state["url"] = url
        if "/export?" in url:
            gid = int(url.rsplit("gid=", 1)[1])
            if gid not in drop:
                (ws.path("data", "inbox") / f"mseo report - {gid}.csv").write_bytes(by_gid[gid])
        return {"success": True, "data": {"label": "mseo-run"}}

    return FakeAB({("tab", "new"): tab_new,
                   ("get", "url"): lambda argv: {"success": True, "data": {"url": state["url"]}},
                   ("read",): {"success": True, "data": {"content": f"Welcome\n{account_email}"}}})


@pytest.fixture
def sheet_ws(root, tmp_path, monkeypatch):
    import json

    from mseo import seal
    from tests import test_ads_sheet as t

    t.with_sheet(root)
    state = tmp_path / "Local State"
    state.write_text(json.dumps({"profile": {"info_cache": {"Profile 3": {"name": FX["identity"]["chrome_profile"]}}}}))
    w = workspace.open("fx", keychain=FakeKeychain())
    seal.seal(w, live_test=lambda *_: {"status": "pass", "rows": []},
              pull_test=lambda *_: {"status": "pass", "rows": []}, sync=None, chrome_state=state)
    monkeypatch.setattr("mseo.doctor.today", lambda: dt.date(2026, 11, 9))
    return w


def test_the_sheet_pull_by_agent_browser_needs_no_agent(sheet_ws, monkeypatch):
    from mseo.adapters import browser_pull
    from tests import test_ads_sheet as t

    fake = _sheet_chrome(sheet_ws)
    monkeypatch.setattr(ab, "subprocess_runner", fake)
    code, rec, _ = browser_pull.pull(sheet_ws, "google_ads", t.W44, runner=NoAgent(), now=t.NOW)
    assert code == 0 and rec["status"] == "ok", rec["error"]
    assert rec["seen_via"] == f"sheet:{t.SHEET_ID}" and rec["account_id_seen"] == t.ADS and rec["usage"] is None
    opened = [a for a in fake.seen if ab.command_of(a)[:2] == ["tab", "new"]]
    assert len(opened) == 1 + 1 + len(t.gids("fx"))  # the account page, the manifest, every table
    assert not any(sheet_ws.path("data", "inbox").iterdir())


def test_a_tab_that_never_downloads_is_an_error_naming_it(sheet_ws, monkeypatch):
    from mseo.adapters import browser_pull
    from mseo.adapters import google_ads_sheet as sheet
    from tests import test_ads_sheet as t

    lost = next(iter(t.gids("fx").values()))
    monkeypatch.setattr(sheet, "DOWNLOAD_WAIT_S", 0.2)
    monkeypatch.setattr(ab, "subprocess_runner", _sheet_chrome(sheet_ws, drop=(lost,)))
    code, rec, _ = browser_pull.pull(sheet_ws, "google_ads", t.W44, runner=NoAgent(), now=t.NOW)
    assert rec["status"] == "error" and f"gid={lost}" in rec["error"]
    assert not any(sheet_ws.path("data", "inbox").iterdir())


def test_the_sheet_pull_still_refuses_another_customer(sheet_ws, monkeypatch):
    from mseo.adapters import browser_pull
    from tests import test_ads_sheet as t

    monkeypatch.setattr(ab, "subprocess_runner", _sheet_chrome(sheet_ws, slug="fy"))
    code, rec, _ = browser_pull.pull(sheet_ws, "google_ads", t.W44, runner=NoAgent(), now=t.NOW)
    assert rec["status"] == "wrong_account" and rec["files"] == []
    assert not any(sheet_ws.path("data", "inbox").iterdir())


def test_an_unsealed_workspace_never_reaches_chrome_by_agent_browser(ws, monkeypatch):
    fake = _account("https://myaccount.google.com/", EMAIL)
    monkeypatch.setattr(ab, "subprocess_runner", fake)
    with pytest.raises(seal.StaleSeal):
        identity.sign_in_check(ws, "search_console", period=PERIOD, runner=NoAgent(), now=NOW, require_seal=True)
    assert fake.seen == []


def test_chrome_lost_mid_download_discards_what_arrived_before_the_agent_runs(sheet_ws, monkeypatch):
    from mseo.adapters import google_ads_sheet as sheet

    inner = _sheet_chrome(sheet_ws)
    opened = []

    def flaky(argv, *, timeout):
        if ab.command_of(argv)[:2] == ["tab", "new"] and "/export?" in " ".join(argv):
            opened.append(1)
            if len(opened) > 1:
                raise FileNotFoundError("agent-browser")
        return inner(argv, timeout=timeout)

    monkeypatch.setattr(ab, "subprocess_runner", flaky)
    from tests import test_ads_sheet as t

    urls = sheet.phase_urls(sheet.configured(sheet_ws), t.gids("fx"))
    sheet_ws.path("data", "inbox").mkdir(parents=True, exist_ok=True)
    import time
    with pytest.raises(ab.Unavailable):
        sheet._download_by_driver(sheet_ws, urls, time.time() - 1)
    assert not any(sheet_ws.path("data", "inbox").iterdir())
