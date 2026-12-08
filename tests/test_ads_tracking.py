"""Plan v2 3.3 item 1: `mseo ads tracking`, the conversion-tracking gate over the sheet's conversion_actions table."""

from __future__ import annotations

import json

import pytest

from mseo import cli, workspace
from mseo.ads import tracking
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_FAIL, EXIT_OK
from tests.conftest import FY, edit_config
from tests.fakes import FakeKeychain
from tests.test_ads_sheet import W, seed_tables, with_sheet


@pytest.fixture
def fx(root):
    with_sheet(root, "fx")
    return workspace.open("fx", keychain=FakeKeychain())


@pytest.fixture
def fy(root):
    with_sheet(root, "fy")
    return workspace.open("fy", keychain=FakeKeychain())


def by_name(out):
    return {c["name"]: c for c in out["checks"]}


def test_fx_passes_the_gate(fx):
    seed_tables(fx, "fx")
    out = tracking.gate(fx, W)
    checks = by_name(out)
    assert out["status"] == "pass", checks
    assert checks["phone_call_primary"]["status"] == "pass"
    assert checks["ga4_imports_secondary"]["status"] == "pass"
    assert checks["one_primary_per_category"]["status"] == "pass"
    assert checks["enhanced_conversions"]["status"] == "unchecked" and "Settings" in checks["enhanced_conversions"]["detail"]
    assert fx.path("data", "weeks", f"{W}.tracking.json").is_file()


def test_fy_fails_on_the_ga4_import_and_the_missing_call_action(fy):
    seed_tables(fy, "fy")
    out = tracking.gate(fy, W)
    checks = by_name(out)
    assert out["status"] == "fail"
    assert checks["phone_call_primary"]["status"] == "fail"
    assert checks["ga4_imports_secondary"]["status"] == "fail" and checks["ga4_imports_secondary"]["evidence"]
    assert checks["one_primary_per_category"]["status"] == "fail"  # two primary SUBMIT_LEAD_FORM actions count twice


def test_two_primary_call_actions_warn_other_shared_categories_fail():
    """A call asset and a website call both primary count calls twice at worst: warn. Two primary lead forms fail."""
    calls = [{"name": "Calls from ads", "type": "AD_CALL", "category": "PHONE_CALL_LEAD", "status": "ENABLED", "primary": "true",
              "origin": "GOOGLE_ADS"},
             {"name": "Website calls", "type": "WEBSITE_CALL", "category": "PHONE_CALL_LEAD", "status": "ENABLED", "primary": "true",
              "origin": "GOOGLE_ADS"}]
    cfg = {"phone_calls": True, "ga4_import": False, "enhanced_conversions": False, "primary_actions": []}
    check = {c["name"]: c for c in tracking.checks(calls, [{"calls": 3}], cfg)}["one_primary_per_category"]
    assert check["status"] == "warn" and "phone-call" in check["detail"] and len(check["evidence"]) == 2
    forms = [{**a, "type": "WEBPAGE", "category": "SUBMIT_LEAD_FORM"} for a in calls]
    check = {c["name"]: c for c in tracking.checks(calls + forms, [], cfg)}["one_primary_per_category"]
    assert check["status"] == "fail" and "SUBMIT_LEAD_FORM" in check["detail"] and "PHONE_CALL_LEAD" in check["detail"]


def test_configured_primary_actions_must_be_primary(root, fx):
    seed_tables(fx, "fx")
    edit_config(root, "fx", lambda c: c.setdefault("ads", {}).setdefault("tracking", {})
                .__setitem__("primary_actions", ["GA4 form_submit", "Not configured"]))
    out = tracking.gate(workspace.open("fx", keychain=FakeKeychain()), W)
    checks = by_name(out)
    assert checks["primary_actions"]["status"] == "fail"
    detail = checks["primary_actions"]["detail"]
    assert "GA4 form_submit" in detail and "Not configured" in detail


def test_phone_calls_not_required_skips_the_call_checks(root, fy):
    seed_tables(fy, "fy")
    edit_config(root, "fy", lambda c: c.setdefault("ads", {}).setdefault("tracking", {})
                .update(phone_calls=False, ga4_import=False))
    out = tracking.gate(workspace.open("fy", keychain=FakeKeychain()), W)
    checks = by_name(out)
    assert checks["phone_call_primary"]["status"] == "pass" and checks["ga4_imports_secondary"]["status"] == "pass"
    assert checks["call_volume"]["status"] == "pass"


def test_cli_exit_codes_and_json(root, fx, fy, capsys):
    seed_tables(fx, "fx")
    seed_tables(fy, "fy")
    assert cli.main(["ads", "tracking", "--workspace", "fx", "--week", W], keychain=FakeKeychain()) == EXIT_OK
    text_out = capsys.readouterr().out
    assert "phone_call_primary" in text_out
    assert cli.main(["ads", "tracking", "--workspace", "fy", "--week", W, "--json"], keychain=FakeKeychain()) == EXIT_FAIL
    printed = json.loads(capsys.readouterr().out)
    assert printed["status"] == "fail" and "messages" not in printed
    data = json.loads(fy.path("data", "weeks", f"{W}.tracking.json").read_text())
    assert data["status"] == "fail" and data["workspace"] == "fy" and data["account"] == FY["accounts"]["google_ads"]["id"]


def test_no_tables_for_the_week_is_could_not_run(fx, capsys):
    assert cli.main(["ads", "tracking", "--workspace", "fx", "--week", W], keychain=FakeKeychain()) == EXIT_COULD_NOT_RUN
    assert "pull" in capsys.readouterr().err


CFG_ALL = {"phone_calls": True, "ga4_import": True, "enhanced_conversions": False, "primary_actions": []}
CALL = {"name": "Calls from ads", "type": "AD_CALL", "category": "PHONE_CALL_LEAD", "status": "ENABLED", "primary": "true",
        "origin": "CALL_FROM_ADS"}


def test_a_ga4_import_is_found_by_its_type_when_the_api_reports_origin_website():
    """The Ads API gives GA4 imports origin WEBSITE; only conversion_action.type (GOOGLE_ANALYTICS_4_*) marks them."""
    ga4 = {"name": "Contact Form", "type": "GOOGLE_ANALYTICS_4_CUSTOM", "category": "SUBMIT_LEAD_FORM",
           "status": "ENABLED", "primary": "false", "origin": "WEBSITE"}
    check = {c["name"]: c for c in tracking.checks([CALL, ga4], [{"calls": 1}], CFG_ALL)}["ga4_imports_secondary"]
    assert check["status"] == "pass" and check["evidence"] == [ga4]


SMART = {"name": "Calls from Smart Campaign Ads", "type": "SMART_CAMPAIGN_TRACKED_CALLS", "category": "PHONE_CALL_LEAD",
         "status": "ENABLED", "primary": "true", "origin": "CALL_FROM_ADS"}


def test_a_universal_analytics_goal_type_is_not_a_ga4_import():
    ua = {"name": "UA goal", "type": "GOOGLE_ANALYTICS_GOAL", "category": "SUBMIT_LEAD_FORM", "status": "ENABLED",
          "primary": "false", "origin": "WEBSITE"}
    check = {c["name"]: c for c in tracking.checks([CALL, ua], [{"calls": 1}], CFG_ALL)}["ga4_imports_secondary"]
    assert check["status"] == "fail"


def test_no_campaign_rows_with_smart_campaign_actions_leaves_call_volume_unchecked():
    """The script's campaign report does not cover Smart campaigns: no rows is no evidence of zero calls."""
    check = {c["name"]: c for c in tracking.checks([CALL, SMART], [], CFG_ALL)}["call_volume"]
    assert check["status"] == "unchecked" and "Smart campaign" in check["detail"]


def test_no_campaign_rows_without_smart_campaign_actions_still_warns():
    """A paused or idle standard account also returns no rows; that stays a warning."""
    check = {c["name"]: c for c in tracking.checks([CALL], [], CFG_ALL)}["call_volume"]
    assert check["status"] == "warn"


def test_primary_actions_left_out_of_the_conversions_column_do_not_double_count():
    """Google-hosted local actions are primary but not included in the Conversions metric, so two of them in one
    category count nothing twice. Only actions the Conversions column counts can double count."""
    def action(name, counted):
        return {"name": name, "type": "GOOGLE_HOSTED", "category": "PAGE_VIEW", "status": "ENABLED", "primary": "true",
                "origin": "GOOGLE_HOSTED", "in_conversions": counted}
    cfg = {**CFG_ALL, "ga4_import": False}
    left_out = [action("Local actions - Website visits", "false"), action("Local actions - Menu views", "false")]
    check = {c["name"]: c for c in tracking.checks([CALL, *left_out], [{"calls": 1}], cfg)}["one_primary_per_category"]
    assert check["status"] == "pass", check
    one_counted = [action("Local actions - Website visits", "true"), action("Local actions - Menu views", "false")]
    check = {c["name"]: c for c in tracking.checks([CALL, *one_counted], [{"calls": 1}], cfg)}["one_primary_per_category"]
    assert check["status"] == "pass", check
    both = [action("Local actions - Website visits", "true"), action("Local actions - Menu views", "true")]
    check = {c["name"]: c for c in tracking.checks([CALL, *both], [{"calls": 1}], cfg)}["one_primary_per_category"]
    assert check["status"] == "fail" and "PAGE_VIEW" in check["detail"]
    no_column = [{k: v for k, v in a.items() if k != "in_conversions"} for a in both]
    check = {c["name"]: c for c in tracking.checks([CALL, *no_column], [{"calls": 1}], cfg)}["one_primary_per_category"]
    assert check["status"] == "fail"  # a row without the column still counts, as before


# ---------------------------------------------------------------- enhanced conversions from the Google Ads API

CFG_EC = {**CFG_ALL, "ga4_import": False, "enhanced_conversions": True}


def _enhanced(setting):
    return {c["name"]: c for c in tracking.checks([CALL], [{"calls": 1}], CFG_EC, setting)}["enhanced_conversions"]


def test_enhanced_conversions_pass_or_fail_with_api_data_and_stay_unchecked_without():
    assert _enhanced({"enhanced_conversions": "ON"})["status"] == "pass"
    off = _enhanced({"enhanced_conversions": "OFF"})
    assert off["status"] == "fail" and "OFF" in off["detail"] and off["evidence"] == [{"enhanced_conversions": "OFF"}]
    assert _enhanced({"enhanced_conversions": ""})["status"] == "fail"
    assert _enhanced(None)["status"] == "unchecked"  # the Sheet fallback: no API setting
    not_expected = {c["name"]: c for c in tracking.checks([CALL], [{"calls": 1}], CFG_ALL,
                                                          {"enhanced_conversions": "OFF"})}["enhanced_conversions"]
    assert not_expected["status"] == "pass"


def _api_ws(root, monkeypatch, tracking_rows):
    from tests.test_google_ads_api import ADS_ITEM, CRED, ROWS, FakeAds, pull

    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    edit_config(root, "fx", lambda c: (c["accounts"]["google_ads"].update(adapter="api"),
                                       c.setdefault("ads", {}).setdefault("tracking", {}).update(enhanced_conversions=True)))
    ws = workspace.open("fx", keychain=FakeKeychain({ADS_ITEM: CRED}))
    code, rec, line = pull(ws, FakeAds(rows={**ROWS, "tracking_setting": tracking_rows}))
    assert code == 0, line
    return ws, rec


def _setting(value):
    return [{"customer": {"conversionTrackingSetting": {"effectiveEnablementSetting": value}}}]


def test_the_gate_reads_enhanced_conversions_from_an_api_run(root, monkeypatch):
    ws, _ = _api_ws(root, monkeypatch, _setting("ON"))
    assert by_name(tracking.gate(ws, "2026-W44"))["enhanced_conversions"]["status"] == "pass"


def test_the_gate_fails_enhanced_conversions_off_in_an_api_run(root, monkeypatch):
    ws, _ = _api_ws(root, monkeypatch, _setting("OFF"))
    out = tracking.gate(ws, "2026-W44")
    assert by_name(out)["enhanced_conversions"]["status"] == "fail" and out["status"] == "fail"


def test_an_api_run_with_an_empty_setting_is_unchecked(root, monkeypatch):
    ws, rec = _api_ws(root, monkeypatch, [])
    assert by_name(tracking.gate(ws, "2026-W44"))["enhanced_conversions"]["status"] == "unchecked"
    assert tracking.tracking_setting(ws, rec["run_id"]) is None


def test_a_tracking_setting_file_edited_after_the_pull_is_not_read(root, monkeypatch):
    from mseo.adapters import google_ads_api

    ws, rec = _api_ws(root, monkeypatch, _setting("OFF"))
    path = ws.path("data", "runs", rec["run_id"], google_ads_api.TRACKING_FILE)
    path.write_text(path.read_text().replace("OFF", "ON"))
    assert tracking.tracking_setting(ws, rec["run_id"]) is None
