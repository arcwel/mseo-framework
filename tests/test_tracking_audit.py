"""The conversion-tracking gate's audit additions:

- Ads: named actions that must stay secondary or removed; GA4 imports and shared categories a workspace names as
  deliberately primary (a shop whose only form and call tracking is GA4 imports) no longer fail.
- GA4: the event-create rules behind the imported key events, read by the Admin API, and 28 days of key-event data.
- Site: the pages the rules match on still carry the Google tags and their forms.

Fixtures are a made-up shop with a contact form, an estimate form and tap-to-call, all tracked as GA4 imports."""

from __future__ import annotations

import pytest

from mseo import workspace
from mseo.ads import ga4_audit, tracking
from mseo.google_api import ERROR, ApiError
from tests.conftest import edit_config
from tests.fakes import FakeKeychain
from tests.test_ads_sheet import W, seed_tables, with_sheet

GA4 = "GOOGLE_ANALYTICS_4_CUSTOM"


def act(name, category, primary, *, type_=GA4, counted=None, origin="WEBSITE"):
    counted = primary if counted is None else counted
    return {"name": name, "type": type_, "category": category, "status": "ENABLED", "primary": str(primary).lower(),
            "origin": origin, "in_conversions": str(counted).lower()}


# a shop whose lead tracking is all GA4 imports, set up correctly
CONTACT = act("Contact Form Submission", "SUBMIT_LEAD_FORM", True)
ESTIMATE = act("Estimate Form (1)", "SUBMIT_LEAD_FORM", True)
CLICK = act("www.example.test (web) phone_call_click", "PHONE_CALL_LEAD", True)
FORM_SUBMIT = act("www.example.test (web) form_submit", "CONTACT", False)
CALLS = act("Calls from ads", "PHONE_CALL_LEAD", True, type_="AD_CALL", origin="CALL_FROM_ADS")
ACTIONS = [CONTACT, ESTIMATE, CLICK, FORM_SUBMIT, CALLS]
CFG = {"phone_calls": True, "ga4_import": True, "enhanced_conversions": False,
          "primary_actions": [CONTACT["name"], ESTIMATE["name"], CLICK["name"]],
          "secondary_actions": [FORM_SUBMIT["name"]], "removed_actions": ["Contact Form"]}


def checks(actions, cfg=CFG):
    return {c["name"]: c for c in tracking.checks(actions, [{"calls": 3}], cfg)}


# ---------------------------------------------------------------- Ads

def test_a_correct_ga4_import_setup_passes():
    got = checks(ACTIONS)
    for name in ("ga4_imports_secondary", "primary_actions", "secondary_actions", "removed_actions"):
        assert got[name]["status"] == "pass", got[name]
    assert got["one_primary_per_category"]["status"] in ("pass", "warn")  # two call actions may warn, never fail


def test_form_submit_primary_again_fails_secondary_actions():
    got = checks([*ACTIONS[:3], {**FORM_SUBMIT, "primary": "true", "in_conversions": "true"}, CALLS])
    assert got["secondary_actions"]["status"] == "fail" and FORM_SUBMIT["name"] in got["secondary_actions"]["detail"]
    assert got["ga4_imports_secondary"]["status"] == "fail"  # an unnamed primary GA4 import still double counts


def test_a_removed_action_back_and_enabled_fails():
    got = checks([*ACTIONS, act("Contact Form", "SUBMIT_LEAD_FORM", False)])
    assert got["removed_actions"]["status"] == "fail" and "Contact Form" in got["removed_actions"]["detail"]


def test_named_primary_ga4_imports_are_deliberate():
    """Without the names the old rule stands: three primary GA4 imports fail."""
    plain = {**CFG, "primary_actions": [], "secondary_actions": [], "removed_actions": []}
    assert checks(ACTIONS, plain)["ga4_imports_secondary"]["status"] == "fail"
    assert checks(ACTIONS)["ga4_imports_secondary"]["status"] == "pass"


def test_two_named_lead_forms_share_a_category_without_failing():
    """Contact and estimate are two different forms; an unnamed second primary form in the category still fails."""
    assert checks(ACTIONS)["one_primary_per_category"]["status"] != "fail"
    extra = act("Quote form", "SUBMIT_LEAD_FORM", True)
    got = checks([*ACTIONS, extra])
    assert got["one_primary_per_category"]["status"] == "fail" and "SUBMIT_LEAD_FORM" in got["one_primary_per_category"]["detail"]


def test_old_configs_without_the_new_keys_still_work():
    cfg = {"phone_calls": True, "ga4_import": False, "enhanced_conversions": False, "primary_actions": []}
    got = checks([CALLS], cfg)
    assert got["secondary_actions"]["status"] == "pass" and got["removed_actions"]["status"] == "pass"


# ---------------------------------------------------------------- GA4

def rule(event, *conds):
    return {"stream": "properties/1/dataStreams/2", "event": event,
            "conditions": [{"field": f, "comparison": c, "value": v} for f, c, v in conds]}


RULES = [rule("contact_lead", ("event_name", "EQUALS", "form_submit"),
              ("page_location", "CONTAINS_CASE_INSENSITIVE", "/contact/")),
         rule("phone_call_click", ("event_name", "EQUALS", "click"),
              ("link_url", "CONTAINS_CASE_INSENSITIVE", "5555550100")),
         rule("Estimate", ("event_name", "EQUALS", "form_submit"),
              ("page_location", "CONTAINS_CASE_INSENSITIVE", "/estimate/"))]
COUNTS = {"contact_lead": 1, "Estimate": 9, "form_submit": 21, "phone_call_click": 17}
GA4_CFG = {"ga4_rules": {"contact_lead": [{"field": "page_location", "value": "/contact/"}],
                         "Estimate": [{"field": "page_location", "value": "/estimate/"}],
                         "phone_call_click": [{"field": "link_url", "value": "5555550100"}]},
           "ga4_key_events": ["contact_lead", "Estimate", "form_submit", "phone_call_click"]}


def ga4(rules=RULES, counts=COUNTS, cfg=GA4_CFG):
    return {c["name"]: c for c in ga4_audit.checks(rules, counts, cfg)}


def test_ga4_after_the_fix_passes():
    for c in ga4().values():
        assert c["status"] == "pass", c


def test_the_old_page_path_rule_fails_twice():
    old = [rule("contact_lead", ("event_name", "EQUALS", "form_submit"),
                ("page_path", "STARTS_WITH_CASE_INSENSITIVE", "/contact/")), *RULES[1:]]
    got = ga4(old)
    assert got["ga4_rule_parameters"]["status"] == "fail" and "page_path" in got["ga4_rule_parameters"]["detail"]
    assert got["ga4_rules"]["status"] == "fail" and "contact_lead" in got["ga4_rules"]["detail"]


def test_a_duplicate_rule_fails():
    dup = rule("Estimate", ("event_name", "EQUALS", "form_submit"),
               ("page_location", "CONTAINS_CASE_INSENSITIVE", "https://example.test/estimate/"))
    assert ga4([*RULES, dup])["ga4_rule_duplicates"]["status"] == "fail"


def test_a_key_event_with_no_data_in_28_days_warns():
    """Low volume is not bad data: it warns (an action in the report) without blocking the plan."""
    got = ga4(counts={**COUNTS, "contact_lead": 0})
    assert got["ga4_key_events"]["status"] == "warn" and "contact_lead" in got["ga4_key_events"]["detail"]


def test_nothing_configured_runs_no_ga4_check():
    assert ga4_audit.checks(RULES, COUNTS, {}) == []


# ---------------------------------------------------------------- site

PAGE = '<script src="https://www.googletagmanager.com/gtag/js?id=GT-EXAMPLE1"></script><form data-form_id="3">'
SITE_CFG = {"site_markers": {"contact/": ["GT-EXAMPLE1", 'data-form_id="3"']}}


def test_site_markers_pass_and_fail():
    ok = ga4_audit.site_checks("https://example.test", SITE_CFG, lambda url: PAGE)
    assert [c["status"] for c in ok] == ["pass"]
    bad = ga4_audit.site_checks("https://example.test", SITE_CFG, lambda url: PAGE.replace("GT-EXAMPLE1", "GT-X"))
    assert bad[0]["status"] == "fail" and "GT-EXAMPLE1" in bad[0]["detail"]


def test_a_page_that_will_not_load_is_unchecked_not_pass():
    def boom(url):
        raise OSError("timed out")
    got = ga4_audit.site_checks("https://example.test", SITE_CFG, boom)
    assert got[0]["status"] == "unchecked" and "timed out" in got[0]["detail"]


# ---------------------------------------------------------------- gate wiring

@pytest.fixture
def fx(root):
    with_sheet(root, "fx")
    return workspace.open("fx", keychain=FakeKeychain())


def test_gate_runs_the_ga4_and_site_checks_only_when_configured(root, fx):
    seed_tables(fx, "fx")
    calls = []
    out = tracking.gate(fx, W, ga4_reader=lambda ws: calls.append("ga4") or (RULES, COUNTS),
                        fetch=lambda url: calls.append(url) or PAGE)
    new = {"ga4_rules", "ga4_rule_duplicates", "ga4_rule_parameters", "ga4_key_events", "site_markers"}
    assert calls == [] and not new & {c["name"] for c in out["checks"]}

    edit_config(root, "fx", lambda c: c.setdefault("ads", {}).setdefault("tracking", {}).update(GA4_CFG, **SITE_CFG))
    fx = workspace.open("fx", keychain=FakeKeychain())
    out = tracking.gate(fx, W, ga4_reader=lambda ws: (RULES, COUNTS), fetch=lambda url: PAGE)
    names = {c["name"]: c["status"] for c in out["checks"]}
    assert names["ga4_rules"] == "pass" and names["site_markers"] == "pass"


def test_gate_marks_a_ga4_api_error_unchecked(root, fx):
    seed_tables(fx, "fx")
    edit_config(root, "fx", lambda c: c.setdefault("ads", {}).setdefault("tracking", {}).update(GA4_CFG))
    fx = workspace.open("fx", keychain=FakeKeychain())

    def down(ws):
        raise ApiError(ERROR, "429 quota")
    got = {c["name"]: c for c in tracking.gate(fx, W, ga4_reader=down)["checks"]}
    assert got["ga4_rules"]["status"] == "unchecked" and "429" in got["ga4_rules"]["detail"]


# ---------------------------------------------------------------- review fixes

def test_a_failing_category_detail_leaves_out_the_named_ones():
    """Two unnamed primary purchases fail; the two named forms sharing a category are not the problem."""
    got = checks([*ACTIONS, act("Order", "PURCHASE", True), act("Order (2)", "PURCHASE", True)])["one_primary_per_category"]
    assert got["status"] == "fail" and "PURCHASE" in got["detail"] and "SUBMIT_LEAD_FORM" not in got["detail"]


@pytest.mark.parametrize("key", ["http://127.0.0.1:41914/", "https://other.example/x", "//other.example/x"])
def test_a_marker_key_that_is_not_a_path_on_the_site_is_never_fetched(key):
    calls = []
    got = ga4_audit.site_checks("https://example.test", {"site_markers": {key: ["GT-EXAMPLE1"]}},
                                lambda url: calls.append(url) or PAGE)
    assert calls == []
    assert got[0]["status"] == "fail" and "not a path on the site" in got[0]["detail"]


def test_a_marker_path_with_a_space_or_an_accent_is_fetched_percent_encoded():
    calls = []
    cfg = {"site_markers": {"contact us/": ["GT-EXAMPLE1"], "contacto/señal/": ["GT-EXAMPLE1"]}}
    got = ga4_audit.site_checks("https://example.test", cfg, lambda url: calls.append(url) or PAGE)
    assert calls == ["https://example.test/contact%20us/", "https://example.test/contacto/se%C3%B1al/"]
    assert got[0]["status"] == "pass"


def test_a_response_cut_short_is_an_oserror_so_the_page_is_unchecked(monkeypatch):
    import http.client

    from mseo import site

    def cut(fetch, url):
        raise http.client.IncompleteRead(b"")
    monkeypatch.setattr(site, "follow", cut)
    got = ga4_audit.site_checks("https://example.test", SITE_CFG, ga4_audit.live_fetch)
    assert got[0]["status"] == "unchecked"


@pytest.mark.parametrize("exc", [KeyError("value"), workspace.ConfigInvalid("accounts.ga4 is missing"),
                                 ValueError("not a number")])
def test_gate_marks_a_ga4_answer_it_cannot_read_unchecked(root, fx, exc):
    """A malformed answer or a missing GA4 account must not crash the gate: the weekly job would lose its report."""
    seed_tables(fx, "fx")
    edit_config(root, "fx", lambda c: c.setdefault("ads", {}).setdefault("tracking", {}).update(GA4_CFG))
    fx = workspace.open("fx", keychain=FakeKeychain())

    def broken(ws):
        raise exc
    out = tracking.gate(fx, W, ga4_reader=broken)
    got = {c["name"]: c for c in out["checks"]}
    assert got["ga4_rules"]["status"] == "unchecked" and got["ga4_key_events"]["status"] == "unchecked"
