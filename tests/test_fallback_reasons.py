"""API error reasons decide the browser fallback (design api-first-automation section 3): one case per row of the
reasons table. Only a reason in the source's registry `fallback` set (api_disabled, quota) is written to the API run
record as `fallback_reason`, and only such a record falls back; credential and access failures stop the source with
their own class. A fallback is two pulls, so two run records, both carrying the reason.

Since 2026-11-28 sealed workspaces are API-only: every registry `fallback` set is empty, so no API record carries a
`fallback_reason` and a disabled API or a quota is the stop class api_unavailable. The browser-side tests below keep
the dormant fallback code (browser_pull's `fallback_reason`) covered."""

import dataclasses
import datetime as dt
import json

import pytest

from mseo import seal, sources, workspace
from mseo.adapters import api_pull, browser_pull, ga4_api
from mseo.run import record
from tests.fakes import FakeKeychain
from tests.test_browser_pull import NOW, SIGN_IN, Seq, _ga4_bytes, ga4_snapshot
from tests.test_export_pull import W44
from tests.test_google_api_pull import CRED, GA4_REPORT, FakeGoogle

GOOGLE_ITEM = ("mseo.fx.google_oauth", "fx")


@pytest.fixture
def ws(root, tmp_path, monkeypatch):
    """A sealed workspace with the Google credential stored: the API pull and the browser fallback both may run."""
    state = tmp_path / "Local State"
    state.write_text(json.dumps({"profile": {"info_cache": {"Profile 3": {"name": "mseo-fx"}}}}))
    w = workspace.open("fx", keychain=FakeKeychain({GOOGLE_ITEM: CRED}))
    seal.seal(w, live_test=lambda *_: {"status": "pass", "rows": []},
              pull_test=lambda *_: {"status": "pass", "rows": []}, sync=None, chrome_state=state)
    monkeypatch.setattr("mseo.doctor.today", lambda: dt.date(2026, 11, 9))
    return w


def error(code, message="no", reason=None):
    err = {"code": code, "message": message}
    if reason:
        err["details"] = [{"reason": reason}]
    return code, {"error": err}


def api(ws, answer=None, source="ga4"):
    google = FakeGoogle(override={GA4_REPORT: answer} if answer else None)
    return api_pull.pull(ws, source, W44, transport=google, sleep=lambda s: None)


ROWS = [  # (case, GA4 report answer, run status, failure class, fallback_reason)
    # sealed workspaces are API-only (2026-11-28): a disabled API or a quota is api_unavailable and never falls back
    ("api disabled", error(403, "disabled", "SERVICE_DISABLED"), "error", "api_unavailable", None),
    ("access not configured", error(403, "off", "accessNotConfigured"), "error", "api_unavailable", None),
    ("403 quota", error(403, "quota", "rateLimitExceeded"), "error", "api_unavailable", None),
    ("429 after the retries", error(429, "slow down"), "error", "api_unavailable", None),
    ("5xx after the retries", error(503, "backend"), "error", "agent_error", None),
    ("401", error(401, "expired"), "auth_failed", "api_auth_failed", None),
    ("missing scope", error(403, "scope", "ACCESS_TOKEN_SCOPE_INSUFFICIENT"), "auth_failed", "api_auth_failed", None),
    ("other 403", error(403, "no permission"), "no_access", "api_no_access", None),
    ("other 4xx", error(400, "bad request"), "error", "agent_error", None),
]


@pytest.mark.parametrize("case,answer,status,cls,reason", ROWS, ids=[r[0] for r in ROWS])
def test_each_google_answer_records_its_fallback_reason(ws, case, answer, status, cls, reason):
    code, rec, _ = api(ws, answer)
    assert code == 1 and rec["status"] == status and rec["failure_class"] == cls
    assert rec.get("fallback_reason") == reason
    assert api_pull.falls_back("ga4", rec) is (reason is not None)
    record.validate(rec)


def test_a_network_error_is_transient_and_does_not_fall_back(ws):
    def down(method, url, headers, body, timeout):
        raise OSError("connection refused")

    code, rec, _ = api_pull.pull(ws, "ga4", W44, transport=down, sleep=lambda s: None)
    assert rec["status"] == "error" and rec["failure_class"] == "agent_error"
    assert rec.get("fallback_reason") is None and not api_pull.falls_back("ga4", rec)


def test_an_answer_for_another_account_is_wrong_account_and_does_not_fall_back(ws, monkeypatch):
    monkeypatch.setattr(ga4_api, "prove", lambda session, expected: "999000999")
    code, rec, _ = api(ws)
    assert rec["status"] == "wrong_account" and rec["failure_class"] == "config_mismatch"
    assert rec.get("fallback_reason") is None and not api_pull.falls_back("ga4", rec)


def test_a_missing_credential_is_auth_and_does_not_fall_back(root, monkeypatch):
    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    bare = workspace.open("fx", keychain=FakeKeychain())
    code, rec, _ = api_pull.pull(bare, "ga4", W44, transport=FakeGoogle(), sleep=lambda s: None)
    assert rec["status"] == "auth_failed" and rec["failure_class"] == "api_auth_failed"
    assert not api_pull.falls_back("ga4", rec)


def test_a_reason_outside_the_sources_fallback_set_is_not_recorded(ws, monkeypatch):
    no_fallback = dataclasses.replace(sources.REGISTRY["ga4"], fallback=frozenset())
    monkeypatch.setitem(sources.REGISTRY, "ga4", no_fallback)
    code, rec, _ = api(ws, error(429, "slow down"))
    assert rec["status"] == "error" and rec.get("fallback_reason") is None
    assert not api_pull.falls_back("ga4", rec)


def test_an_ok_pull_does_not_fall_back(ws):
    code, rec, _ = api(ws)
    assert code == 0 and rec["status"] == "ok" and not api_pull.falls_back("ga4", rec)
    assert not api_pull.falls_back("ga4", None)


def test_a_spent_quota_is_one_record_and_no_fallback(ws):
    """Before 2026-11-28 a quota was two records (the API's and the browser fallback's). Now it is one, api_unavailable."""
    _, first, _ = api(ws, error(429, "slow down"))
    assert not api_pull.falls_back("ga4", first)
    on_disk = [record.load(p) for p in ws.path("data", "runs").glob("*/record.json")]
    assert [(r["adapter"], r.get("fallback_reason"), r.get("failure_class")) for r in on_disk] == [
        ("api", None, "api_unavailable")]


def test_a_failed_fallback_keeps_its_own_class_and_the_reason(browser_agent, ws):
    runner = Seq(SIGN_IN, {"snapshot-ga4.txt": ga4_snapshot("555666777"), "traffic.csv": _ga4_bytes()})
    code, rec, _ = browser_pull.pull(ws, "ga4", W44, runner=runner, now=NOW, fallback_reason="api_disabled")
    assert rec["status"] == "wrong_account" and rec["failure_class"] == "identity_mismatch"
    assert rec["fallback_reason"] == "api_disabled"
