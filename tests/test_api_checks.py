"""doctor.api_checks: the run-start API checks (design api-first-automation §2 and §4, implementation item 11).

For each enabled API source, in order: the credential is present and refreshes, its consent_email is the expected
identity, and the adapter's prove() answers for the configured account. No network: a fake Google transport."""

from __future__ import annotations

import pytest

from mseo import doctor, google_api, workspace
from mseo.adapters import business_profile_api, google_ads_api, search_console_api
from mseo.watchdog import _NoKeychain
from tests.conftest import FX, broken_workspace, edit_config
from tests.fakes import FakeGoogleApi, FakeKeychain

EMAIL = FX["identity"]["email"]
CRED = {"client_id": "cid", "client_secret": "cs", "refresh_token": "rt", "consent_email": EMAIL,
        "scopes": "openid email"}
ADS_ID = "".join(ch for ch in FX["accounts"]["google_ads"]["id"] if ch.isdigit())
API_SOURCES = ["google_ads", "ga4", "search_console", "business_profile"]  # registry order; open_seo has no API


def _keychain(**changed) -> FakeKeychain:
    """fx's three Google credentials, each authorized as fx's identity; `changed` replaces (None removes) one."""
    items = {"google_oauth": dict(CRED), "google_ads_api": {**CRED, "customer_id": ADS_ID},
             "google_business_api": dict(CRED)}
    for name, payload in changed.items():
        items[name] = payload
    return FakeKeychain({(f"mseo.fx.{name}", "fx"): p for name, p in items.items() if p is not None})


def _open(root, kc=None):
    return workspace.open("fx", cwd=root, keychain=kc or _keychain())


def _checks(ws, google=None) -> list[dict]:
    return doctor.api_checks(ws, transport=google or FakeGoogleApi(ws.config))


def _failed(items) -> dict:
    return {i["check"]: i for i in items if not i["ok"]}


def test_every_api_source_passes_all_three_checks(root):
    ws = _open(root)
    items = _checks(ws)
    assert [i["source"] for i in items] == [s for s in API_SOURCES for _ in range(3)]
    assert all(i["ok"] and i["cls"] is None and i["fix"] is None for i in items), _failed(items)
    assert {i["check"] for i in items if i["source"] == "ga4"} == {
        "ga4 API credential", "ga4 API consent email", "ga4 API account proof"}


def test_open_seo_and_browser_sources_get_no_api_checks(root):
    edit_config(root, "fx", lambda c: c["accounts"]["business_profile"].update(api=False, adapter="browser"))
    items = _checks(_open(root))
    assert {i["source"] for i in items} == {"google_ads", "ga4", "search_console"}


def test_a_shared_credential_refreshes_once(root):
    ws = _open(root)
    google = FakeGoogleApi(ws.config)
    _checks(ws, google)
    tokens = [c for c in google.calls if c[1] == google_api.TOKEN_URI]
    assert len(tokens) == 3  # google_oauth (GA4 and Search Console), google_ads_api, google_business_api


def test_a_missing_credential_is_api_auth_failed_and_stops_that_source(root):
    ws = _open(root, _keychain(google_oauth=None))
    items = _checks(ws)
    failed = _failed(items)
    assert set(failed) == {"ga4 API credential", "search_console API credential"}
    item = failed["ga4 API credential"]
    assert item["cls"] == "api_auth_failed" and item["report"] == "required" and "skips" not in item
    assert "mseo auth google --workspace fx" in item["fix"]
    assert not any(i["source"] == "ga4" and i["check"] != "ga4 API credential" for i in items)


def test_a_revoked_refresh_token_is_api_auth_failed(root):
    ws = _open(root)
    google = FakeGoogleApi(ws.config, override={google_api.TOKEN_URI: (400, {"error": "invalid_grant"})})
    failed = _failed(_checks(ws, google))
    assert {i["cls"] for i in failed.values()} == {"api_auth_failed"}
    assert len(failed) == len(API_SOURCES)


def test_a_token_endpoint_network_error_is_not_an_auth_failure(root):
    ws = _open(root)
    google = FakeGoogleApi(ws.config, refused=(google_api.TOKEN_URI,))
    failed = _failed(_checks(ws, google))
    assert {i["cls"] for i in failed.values()} == {"agent_error"}


def test_a_legacy_credential_without_a_consent_email_is_config_mismatch(root):
    legacy = {k: v for k, v in CRED.items() if k not in ("consent_email", "scopes")}
    ws = _open(root, _keychain(google_oauth=legacy))
    failed = _failed(_checks(ws))
    assert set(failed) == {"ga4 API consent email", "search_console API consent email"}
    item = failed["ga4 API consent email"]
    assert item["cls"] == "config_mismatch" and "no consent email recorded" in item["detail"]
    assert "Run `mseo auth google --workspace fx`" in item["fix"]


def test_a_consent_by_another_account_is_config_mismatch(root):
    ws = _open(root, _keychain(google_ads_api={**CRED, "customer_id": ADS_ID,
                                              "consent_email": "someone-else@agency.example"}))
    failed = _failed(_checks(ws))
    item = failed["google_ads API consent email"]
    assert item["cls"] == "config_mismatch" and "someone-else@agency.example" in item["detail"]
    assert EMAIL in item["detail"] and "identity.email" in item["detail"]
    assert "mseo auth google-ads" in item["fix"]


def test_the_consent_email_is_compared_without_case(root):
    ws = _open(root, _keychain(google_business_api={**CRED, "consent_email": EMAIL.upper()}))
    assert not _failed(_checks(ws))


def test_an_override_is_the_expected_email(root):
    other = "operator@agency.example"
    edit_config(root, "fx", lambda c: c["accounts"]["business_profile"].update(identity_override={
        "email": other, "chrome_profile": "Default", "allow_shared": True, "temporary": True, "until": "grant"}))
    ws = _open(root)
    item = _failed(_checks(ws))["business_profile API consent email"]
    assert other in item["detail"] and "identity_override.email" in item["detail"]
    ws = _open(root, _keychain(google_business_api={**CRED, "consent_email": other}))
    assert not _failed(_checks(ws))


def test_a_site_the_credential_cannot_see_is_api_no_access(root):
    ws = _open(root)
    google = FakeGoogleApi(ws.config, override={f"{search_console_api.BASE}/sites": (200, {"siteEntry": []})})
    item = _failed(_checks(ws, google))["search_console API account proof"]
    assert item["cls"] == "api_no_access" and item["report"] == "required"
    assert "Grant it access" in item["fix"]


def test_a_ga4_property_the_credential_cannot_read_fails_the_proof_as_api_no_access(root):
    """Review 2026-11-26 M8: the GA4 proof calls runReport, so doctor no longer says "answers for <id>" blind."""
    from mseo.adapters import ga4_api

    ws = _open(root)
    denied = {"error": {"code": 403, "status": "PERMISSION_DENIED", "message": "no access to the property"}}
    google = FakeGoogleApi(ws.config, override={f"{ga4_api.BASE}/properties/": (403, denied)})
    item = _failed(_checks(ws, google))["ga4 API account proof"]
    assert item["cls"] == "api_no_access" and item["report"] == "required" and "fallback_reason" not in item
    assert "Grant it access" in item["fix"]
    assert ("POST", f"{ga4_api.BASE}/properties/{ws.account('ga4')}:runReport") in google.calls


def test_an_answer_for_another_ads_account_is_config_mismatch(root):
    ws = _open(root)
    item = _failed(_checks(ws, FakeGoogleApi(ws.config, ads_seen="9" * 10)))["google_ads API account proof"]
    assert item["cls"] == "config_mismatch" and "9" * 10 in item["detail"]


def test_an_optional_source_failure_skips_it(root):
    ws = _open(root)
    google = FakeGoogleApi(ws.config, override={business_profile_api.INFO_BASE: (403, {"error": {"message": "no"}})})
    item = _failed(_checks(ws, google))["business_profile API account proof"]
    assert item["cls"] == "api_no_access" and item["report"] == "optional" and item["skips"] == ["business_profile"]


def test_a_disabled_api_is_classed_like_its_pull(root):
    ws = _open(root)
    body = {"error": {"message": "disabled", "details": [{"reason": "SERVICE_DISABLED"}]}}
    google = FakeGoogleApi(ws.config, override={f"{google_ads_api.BASE}/customers": (403, body)})
    assert _failed(_checks(ws, google))["google_ads API account proof"]["cls"] == "api_unavailable"


DISABLED = {"error": {"code": 403, "message": "disabled", "details": [{"reason": "SERVICE_DISABLED"}]}}
QUOTA = {"error": {"code": 403, "message": "quota", "details": [{"reason": "quotaExceeded"}]}}


@pytest.mark.parametrize("body, reason", [(DISABLED, "api_disabled"), (QUOTA, "quota")])
def test_a_proof_failure_with_a_disabled_api_or_a_quota_fails_with_no_fallback(root, body, reason):
    """Sealed workspaces are API-only (2026-11-28): a disabled API or a quota at the proof is api_unavailable, a
    failing source, never the browser fallback of review 2026-11-26 M6."""
    ws = _open(root)
    google = FakeGoogleApi(ws.config, override={f"{google_ads_api.BASE}/customers": (403, body)})
    item = _failed(_checks(ws, google))["google_ads API account proof"]
    assert item["ok"] is False and item["cls"] == "api_unavailable" and "fallback_reason" not in item
    assert "fall back" not in item["detail"]


def test_a_proof_failure_without_a_fallback_reason_carries_none(root):
    ws = _open(root)
    google = FakeGoogleApi(ws.config, override={business_profile_api.INFO_BASE: (403, {"error": {"message": "no"}})})
    items = _checks(ws, google)
    assert not any("fallback_reason" in i for i in items)


def test_credential_and_consent_failures_never_carry_a_fallback_reason(root):
    ws = _open(root, _keychain(google_oauth=None, google_ads_api={**CRED, "customer_id": ADS_ID,
                                                                  "consent_email": "someone-else@agency.example"}))
    google = FakeGoogleApi(ws.config, override={f"{google_ads_api.BASE}/customers": (403, DISABLED)})
    failed = _failed(_checks(ws, google))
    assert {"ga4 API credential", "google_ads API consent email"} <= set(failed)
    assert not any("fallback_reason" in i for i in failed.values())
    disabled_token = FakeGoogleApi(ws.config, override={google_api.TOKEN_URI: (403, DISABLED)})
    assert not any("fallback_reason" in i for i in _checks(_open(root), disabled_token))


def test_a_non_ascii_consent_email_is_refused(root):
    """Review 2026-11-26 Low: casefold() let a look-alike such as the Kelvin sign (U+212A) match an ASCII k."""
    kate = "kate@agency.example"
    edit_config(root, "fx", lambda c: c["accounts"]["business_profile"].update(identity_override={
        "email": kate, "chrome_profile": "Default", "allow_shared": True, "temporary": True, "until": "grant"}))
    assert "\u212aate@agency.example".casefold() == kate  # what the old comparison accepted
    ws = _open(root, _keychain(google_business_api={**CRED, "consent_email": "\u212aate@agency.example"}))
    assert _failed(_checks(ws))["business_profile API consent email"]["cls"] == "config_mismatch"
    ws = _open(root, _keychain(google_business_api={**CRED, "consent_email": " KATE@agency.example "}))
    assert not _failed(_checks(ws))


# ---------------------------------------------------------------- doctor.run and the watchdog

def test_doctor_runs_the_api_checks_when_a_keychain_is_in_reach(root, monkeypatch):
    ws = _open(root)
    monkeypatch.setattr(doctor, "TRANSPORT", FakeGoogleApi(ws.config))
    checks = {c["check"]: c for c in doctor.run(ws).checks}
    assert checks["ga4 API account proof"]["ok"] is True


def test_doctor_prints_the_fix_of_a_failed_api_check(root, monkeypatch, capsys):
    from mseo import cli

    monkeypatch.setattr(doctor, "TRANSPORT", FakeGoogleApi(FX))
    kc = _keychain(google_oauth={k: v for k, v in CRED.items() if k != "consent_email"})
    cli.main(["doctor", "--workspace", "fx"], keychain=kc)
    line = next(m for m in capsys.readouterr().out.splitlines() if "ga4 API consent email" in m)
    assert line.startswith("NO ") and "fix: The ga4 API check failed" in line


def test_no_api_checks_without_a_keychain(root):
    ws = workspace.open("fx", cwd=root, keychain=_NoKeychain())
    assert doctor.keychain_available(ws) is False
    assert doctor.keychain_available(_open(root)) is True


def test_the_api_checks_are_not_blocking_checks(root, monkeypatch):
    """The watchdog runs blocking_checks without the Keychain: an API check never shows up as would_block."""
    ws = _open(root, _keychain(google_oauth=None))
    names = {c["check"] for c in doctor.blocking_checks(ws)}
    assert not any("API credential" in n or "API consent" in n or "API account proof" in n for n in names)


# ---------------------------------------------------------------- broken fixtures

def test_wrong_email_stops_at_the_api_checks(root, monkeypatch):
    ws, _ = broken_workspace("wrong_email", root, monkeypatch)
    failed = _failed(_checks(ws))
    assert set(failed) == {"ga4 API consent email", "search_console API consent email"}
    assert all(i["cls"] == "config_mismatch" and i["report"] == "required" and "skips" not in i
               for i in failed.values())  # a required source: the weekly job refuses (precheck_failed)


@pytest.mark.parametrize("name", ["_baseline", "no_account"])
def test_the_healthy_machine_passes_the_api_checks(root, monkeypatch, name):
    ws, _ = broken_workspace(name, root, monkeypatch)
    assert not _failed(_checks(ws))
