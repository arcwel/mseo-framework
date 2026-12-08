"""The Verification Plan's coverage rule (design api-first-automation): every failure in The Problem has a test that
goes red without its fix.

Each row was checked by reverting its fix in production for one run (a one-line edit, restored with `git checkout`)
and running the named tests. "red" means at least one named test failed with the fix reverted. Rows the existing
suite already covered keep their tests where they are; this file adds an end-to-end check where a row had none.

| Problem row | fix reverted (file: what) | test id(s) | red without fix |
|---|---|---|---|
| 1 GA4/Search Console pulled with the wrong account | sources.py: export/browser adapter rule | test_seal.py::test_seal_refuses_a_config_problem_and_writes_nothing[export_adapter-...]; test_doctor_and_new.py::test_each_config_problem_is_one_failed_line_naming_the_field | yes |
| | auth_cli.py: consent email compared with the expected one | test_auth_identity.py::test_a_consent_by_another_account_is_refused_and_names_both_emails | yes |
| | google_api.py: consent_email stored with the credential | test_auth_identity.py::test_authorize_asks_for_openid_email_and_returns_the_consent_email_and_scopes | yes |
| | doctor.py: run-start consent comparison | test_api_checks.py::test_a_consent_by_another_account_is_config_mismatch; here: test_row1_wrong_email_refuses_the_weekly_job_before_any_pull | yes (both) |
| | runner/weekly.py: precheck refusal | test_weekly_precheck.py::test_a_failing_required_source_refuses_the_job_before_anything_is_pulled; here: test_row1_wrong_email_refuses_the_weekly_job_before_any_pull | yes (both) |
| 2 identity_unconfirmed for API sources | doctor.py: signs_in_by_browser | test_doctor_and_new.py::test_api_sources_open_seo_and_companions_have_no_browser_identity | yes |
| | identity.py: API sources get result `api` | test_identity_check.py::test_all_ok | yes |
| | runner/weekly.py: identity check given browser sources only | test_api_first.py::test_an_api_with_a_fallback_reason_falls_back_to_the_browser_in_the_same_job | yes |
| 3 "no account for 'ai_visibility'", child_crashed | workspace.py: _account_entry reads a companion's parent | here: test_row3_workspace_lookups_resolve_a_companion_through_its_parent (the existing suite stayed green: its call sites pass the parent themselves) | yes (new test only) |
| | sources.py: account_for reads the parent | test_sources.py::test_account_for_companion_goes_through_parent | yes |
| | adapters/ai_visibility.py: reads the open_seo account | here: test_row3_weekly_job_without_an_ai_visibility_account_pulls_it_through_open_seo | yes |
| | runner/weekly.py: _adapter treats a companion as api | test_runner.py::test_cuj2_a_wrong_sign_in_refuses_with_a_skip_record_per_source | yes |
| 4 Ads changes need a pasted CSV | ads/mutate.py: validate_only refusal | test_mutate.py::test_a_validate_only_refusal_makes_the_item_invalid_and_sends_none_of_its_operations | yes |
| | ads/mutate.py: re-read check | test_mutate.py::test_a_reread_mismatch_ends_unconfirmed | yes |
| | ads/mutate.py: undo stored | test_mutate.py::test_every_type_applies_with_a_change_record_per_operation | yes |
| | ads/mutate.py: drift check | test_mutate.py::test_a_drifted_item_sends_nothing | yes |
| 5 check: manual on OpenSEO and Business Profile | sources.py: check: manual rule | test_seal.py::test_seal_refuses_a_config_problem_and_writes_nothing[manual_check-...]; here: test_row5_manual_check_fails_the_doctor_naming_the_field | yes (both) |
| | adapters/api_pull.py: business_profile API adapter | test_business_profile_api.py::test_business_profile_routes_to_the_api_with_its_own_credential | yes |
| 6 Business Profile went a week stale | watchdog.py: per-source fresh_days | test_watchdog.py::test_staleness_uses_each_sources_registry_fresh_days | yes |
| | runner/monthly.py: stale required source refuses the report | test_freshness_monthly.py::test_a_stale_required_source_fails_the_job_and_writes_no_report | yes |
| | runner/weekly.py: freshness gate | test_freshness_gate.py::test_a_required_source_without_an_ok_record_refuses_the_job_and_writes_no_week | yes |
| 7 heartbeat unset, monthly not installed, test job installed | doctor.py: heartbeat item | test_doctor_and_new.py::test_no_heartbeat_fails_the_doctor_naming_heartbeat_url | yes |
| | watchdog.py: heartbeat_missing | test_heartbeat.py::test_the_watchdog_alerts_when_no_heartbeat_is_configured | yes |
| | runner/schedule.py: monthly plist written with the weekly | test_schedule.py::test_workspace_plists_are_weekly_monthly_and_sign_in_while_a_source_is_on_a_browser_adapter | yes |
| | doctor.py: monthly plist item | test_doctor_and_new.py::test_setup_items_pass_on_a_healthy_machine | yes |
| | runner/cli.py: generate --test refused | test_schedule.py::test_generate_test_without_unload_is_refused_and_writes_nothing | yes |
| | doctor.py: no test plist item | test_doctor_and_new.py::test_a_test_plist_fails_the_doctor | yes |
| 8 PageSpeed 429 every week | runner/wrap.py: key from Keychain into the child env | test_runner_wrap.py::test_the_child_gets_the_pagespeed_key_in_its_environment | yes |
| | doctor.py: PageSpeed Keychain item | test_doctor_and_new.py::test_a_missing_pagespeed_key_fails_the_doctor_naming_the_item | yes |
| 9 the validation customer's goldens never run | `customer_validation` marker in pyproject.toml, tests/test_validation_goldens.py | test_validation_goldens (unmarked: marker excluded by default, skips without MSEO_VALIDATION_WORKSPACE, golden drift caught on a synthetic fx copy) | yes on the synthetic copy; the real run needs the Mac |

Row 6 note: the registry keeps business_profile optional (design section 1), so a stale Business Profile is flagged
by the watchdog at its own fresh_days but never refuses a report; only required sources (Ads, GA4, Search Console) do.
"""

from __future__ import annotations

import functools

from mseo import doctor, workspace
from mseo.adapters import ai_visibility
from mseo.run import outcome, record
from mseo.runner import weekly
from tests.conftest import broken_workspace, edit_config
from tests.fakes import FakeGoogleApi
from tests.test_ai_visibility_pull import FakeOpenSeo
from tests.test_runner import NO_SEAL_CHECK, NOW, Pulls, ident

GOOGLE = ["search_console", "ga4", "google_ads", "business_profile"]


def _budgeted(name, root, monkeypatch, tmp_path):
    """Broken fixture `name` with a weekly budget, so the weekly job can run, reopened with the fixture's keychain."""
    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "state"))
    _, kc = broken_workspace(name, root, monkeypatch)
    edit_config(root, "fx", lambda c: c.update(budget={"weekly_tokens": 1000}))
    return workspace.open("fx", cwd=root, keychain=kc)


def _job(ws, pulls: dict, api_check):
    return weekly.run_job(ws, week="2026-W44", job_id=outcome.new_job_id(now=NOW), now=NOW, pulls=pulls,
                          identity_check=ident(), api_check=api_check, **NO_SEAL_CHECK)


# ---------------------------------------------------------------- row 1: the wrong Google account

def test_row1_wrong_email_refuses_the_weekly_job_before_any_pull(root, monkeypatch, tmp_path):
    """The GA4/Search Console credential consented by another account: the real run-start checks (doctor.api_checks
    over a fake Google) refuse the job with precheck_failed, and no source is pulled."""
    ws = _budgeted("wrong_email", root, monkeypatch, tmp_path)
    p = Pulls(ws)
    out = _job(ws, p.table([*GOOGLE, "open_seo"]),
               lambda w: doctor.api_checks(w, transport=FakeGoogleApi(w.config)))
    assert out["status"] == "refused" and out["sources"] == {"_job": "precheck_failed"}
    assert out["job_detail"]["source"] in ("ga4", "search_console")
    assert "authorized as" in out["job_detail"]["detail"]
    assert p.calls == [] and record.load_all(ws) == []


# ---------------------------------------------------------------- row 3: a companion with no account entry

def test_row3_workspace_lookups_resolve_a_companion_through_its_parent(root, monkeypatch):
    """Workspace.account() and identity_for() were the two lookups that raised for ai_visibility."""
    ws, _ = broken_workspace("no_account", root, monkeypatch)
    assert "ai_visibility" not in ws.config["accounts"]
    assert ws.account("ai_visibility") == ws.account("open_seo")
    assert ws.identity_for("ai_visibility") == ws.identity_for("open_seo")


def test_row3_weekly_job_without_an_ai_visibility_account_pulls_it_through_open_seo(root, monkeypatch, tmp_path):
    """The no_account fixture runs a whole weekly job: ai_visibility is pulled by the real adapter against the
    OpenSEO project, with no crash and no config error."""
    ws = _budgeted("no_account", root, monkeypatch, tmp_path)
    project = ws.account("open_seo")
    pulls = Pulls(ws).table([*GOOGLE, "open_seo"])
    pulls["ai_visibility"] = functools.partial(ai_visibility.pull, call=FakeOpenSeo(project=project))
    out = _job(ws, pulls, lambda w: [])
    assert out["status"] == "ok", out
    rec = next(r for r in record.load_all(ws) if r["source"] == "ai_visibility")
    assert rec["status"] == "ok" and rec["account_id_expected"] == project and rec["account_id_seen"] == project


# ---------------------------------------------------------------- row 5: check: manual

def test_row5_manual_check_fails_the_doctor_naming_the_field(root, monkeypatch):
    """The seal refuses check: manual (tests/test_seal.py); the doctor fails on the same fixture, naming the field."""
    ws, _ = broken_workspace("manual_check", root, monkeypatch)
    items = {c["check"]: c for c in doctor._setup_items(ws)}
    item = items["seal rule accounts.open_seo.check"]
    assert item["ok"] is False and "check is manual" in item["detail"]
    assert "set accounts.open_seo.check to auto" in item["detail"]
    assert doctor.SEAL_RULES not in items
