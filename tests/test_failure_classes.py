"""Weekly resilience, Stage A: the failure classes, `classify`, their effects and fix text (design section 2)."""

import json

import pytest

from mseo import watchdog, workspace
from mseo.run import classes, record
from tests.conftest import FX
from tests.fakes import FakeKeychain

# (stage, status, adapter, allow_shared) -> class: one case per row of the section 2.1 table
TABLE = [
    ("sign_in", "agent_auth", "browser", False, "agent_login"),
    ("lister", "agent_auth", "browser", False, "agent_login"),
    ("pull", "agent_auth", "browser", False, "agent_login"),
    ("pull", "agent_auth", "api", False, "agent_login"),
    ("sign_in", "ok", "browser", False, None),
    ("sign_in", "wrong_account", "browser", False, "identity_mismatch"),
    ("sign_in", "auth_failed", "browser", False, "login_expired"),
    ("sign_in", "unverified_account", "browser", False, "identity_unconfirmed"),
    ("sign_in", "layout_changed", "browser", False, "identity_unconfirmed"),
    ("sign_in", "error", "browser", False, "identity_unconfirmed"),
    ("sign_in", "something_new", "browser", False, "identity_unconfirmed"),
    ("lister", "ok", "browser", False, None),
    ("lister", "manual", "browser", False, None),
    ("lister", "foreign", "browser", True, None),
    ("lister", "foreign", "browser", False, "identity_mismatch"),
    ("lister", "no_access", "browser", False, "no_access"),
    ("lister", "unverified_account", "browser", False, "identity_unconfirmed"),
    ("lister", "auth_failed", "browser", False, "login_expired"),
    ("lister", "layout_changed", "browser", False, "page_changed"),
    ("lister", "unchecked", "browser", False, "unchecked"),
    ("lister", "error", "browser", False, "agent_error"),
    ("lister", "something_new", "browser", False, "agent_error"),
    ("pull", "ok", "browser", False, None),
    ("pull", "empty", "browser", False, None),
    ("pull", "wrong_account", "browser", False, "identity_mismatch"),
    ("pull", "unverified_account", "browser", False, "account_unproven"),
    ("pull", "auth_failed", "browser", False, "login_expired"),
    ("pull", "layout_changed", "browser", False, "page_changed"),
    ("pull", "no_access", "browser", False, "no_access"),
    ("pull", "ok", "api", False, None),
    ("pull", "empty", "api", False, None),
    ("pull", "wrong_account", "api", False, "config_mismatch"),
    ("pull", "unverified_account", "api", False, "config_mismatch"),
    ("pull", "error", "browser", False, "agent_error"),
    ("pull", "error", "api", False, "agent_error"),
    ("pull", "something_new", "browser", False, "agent_error"),
]


@pytest.mark.parametrize("stage,status,adapter,shared,expected", TABLE)
def test_classify_follows_the_table(stage, status, adapter, shared, expected):
    assert classes.classify(stage, status, adapter=adapter, allow_shared=shared) == expected


def test_an_unknown_stage_raises():
    with pytest.raises(ValueError, match="stage"):
        classes.classify("preflight", "ok")


def test_every_class_has_an_effect_a_fixer_and_fix_text():
    for name, info in classes.CLASSES.items():
        assert info.effect in classes.EFFECTS, name
        assert info.fixed_by in ("person", "system"), name
        assert info.fix.strip(), name
    assert classes.JOB_CLASSES <= set(classes.CLASSES)
    assert set(classes.RECORD_STATUS) == set(classes.CLASSES) - classes.JOB_CLASSES - {"degraded", "fallback_used"}
    assert set(classes.RECORD_STATUS.values()) <= set(record.STATUSES)


def test_every_class_classify_returns_is_known():
    for stage, status, adapter, shared, _ in TABLE:
        got = classes.classify(stage, status, adapter=adapter, allow_shared=shared)
        assert got is None or got in classes.CLASSES


def test_the_run_schema_enum_is_the_per_source_classes():
    schema = json.loads((record.SCHEMA_DIR / "run.v2.json").read_text())
    assert set(schema["properties"]["failure_class"]["enum"]) == set(classes.CLASSES) - classes.JOB_CLASSES


def test_stop_class_prefers_stop_run_then_stop_identity():
    assert classes.stop_class([]) is None
    assert classes.stop_class([None, "no_access", "page_changed"]) is None
    assert classes.stop_class(["no_access", "login_expired", "identity_mismatch"]) == "identity_mismatch"
    assert classes.stop_class(["login_expired", "agent_login"]) == "login_expired"


@pytest.mark.parametrize("found,expected", [
    ([], "ok"),
    ([None, None], "ok"),
    (["no_access"], "partial"),
    (["degraded"], "partial"),
    (["after_step_failed"], "partial"),
    (["no_access", "login_expired"], "failed"),
    (["login_expired", "identity_mismatch", "no_access"], "refused"),
    (["seal_blocked"], "refused"),
    (["precheck_failed"], "refused"),
    (["stale_required", "no_access"], "refused"),
    (["fallback_used"], "ok"),
    (["fallback_used", "no_access"], "partial"),
])
def test_job_status_follows_the_section_3_order(found, expected):
    assert classes.job_status(found) == expected


def test_counts_against_success_is_the_system_side():
    assert classes.counts_against_success("identity_unconfirmed") is True
    assert classes.counts_against_success("login_expired") is False
    assert classes.counts_against_success("no_access") is False


def test_fix_text_fills_the_source_identity_and_slug(root):
    ws = workspace.open("fx", keychain=FakeKeychain())
    text = classes.fix_text("login_expired", source="ga4", ws=ws)
    assert FX["identity"]["email"] in text and FX["identity"]["chrome_profile"] in text and "--workspace fx" in text
    assert "{" not in text
    assert "the business_profile account" in classes.fix_text("no_access", source="business_profile", ws=ws)
    job = classes.fix_text("seal_blocked", source=None, ws=ws)
    assert "--workspace fx" in job and "{" not in job
    for name in classes.CLASSES:
        source = None if name in classes.JOB_CLASSES else "ga4"
        assert "{" not in classes.fix_text(name, source=source, ws=ws), name


def test_the_outcome_schema_enum_is_every_class():
    schema = json.loads((record.SCHEMA_DIR / "outcome.v1.json").read_text())
    assert set(schema["properties"]["sources"]["additionalProperties"]["enum"]) == set(classes.CLASSES)


def test_api_auth_and_access_failures_have_their_own_classes(root):
    """A Google API pull's 401/invalid_grant and 403: the fix is `mseo auth google`, not a Chrome sign-in."""
    ws = workspace.open("fx", keychain=FakeKeychain())
    auth = classes.classify("pull", "auth_failed", adapter="api")
    denied = classes.classify("pull", "no_access", adapter="api")
    assert (auth, denied) == ("api_auth_failed", "api_no_access")
    assert classes.record_status(auth, "auth_failed") == "auth_failed"
    assert classes.record_status(denied, "no_access") == "no_access"
    assert "mseo auth google --workspace fx" in classes.fix_text(auth, source="search_console", ws=ws)
    assert "Chrome" not in classes.fix_text(auth, source="search_console", ws=ws)
    assert "mseo auth google --workspace fx" in classes.fix_text(denied, source="ga4", ws=ws)
    assert classes.CLASSES[auth].fixed_by == classes.CLASSES[denied].fixed_by == "person"
    assert classes.CLASSES[auth].effect == classes.SKIP_SOURCE


# ------------------------------------------------------------------ API-first: three new classes (design section 3)

def test_the_three_api_first_classes_follow_the_section_3_table():
    pre, stale, fallback = (classes.CLASSES[n] for n in ("precheck_failed", "stale_required", "fallback_used"))
    assert (pre.effect, pre.fixed_by) == (classes.STOP_RUN, "person")
    assert (stale.effect, stale.fixed_by) == (classes.STOP_RUN, "system")
    assert (fallback.effect, fallback.fixed_by) == (classes.NONE, "system")
    assert {"precheck_failed", "stale_required"} <= classes.JOB_CLASSES
    assert "fallback_used" not in classes.JOB_CLASSES
    assert classes.record_status("fallback_used", "ok") == "ok"  # the browser pull that worked stays ok
    assert classes.counts_against_success("fallback_used") is True
    assert classes.counts_against_success("stale_required") is True
    assert classes.counts_against_success("precheck_failed") is False


def test_precheck_failed_fix_text_names_the_source_the_detail_and_the_relogin(root):
    ws = workspace.open("fx", keychain=FakeKeychain())
    text = classes.fix_text("precheck_failed", source="ga4", ws=ws, detail="consent_email is not recorded",
                            relogin="mseo auth google --workspace fx")
    assert text == ("The ga4 API check failed: consent_email is not recorded. "
                    "Run `mseo auth google --workspace fx`.")


def test_stale_required_fix_text_formats_the_newest_date(root):
    import datetime as dt

    ws = workspace.open("fx", keychain=FakeKeychain())
    text = classes.fix_text("stale_required", source="search_console", ws=ws, newest=dt.date(2026, 11, 1))
    assert text == ("Required source search_console has no fresh data (newest 2026-11-01); no report was built. "
                    "Retry with `mseo run weekly --workspace fx --unscheduled`.")


def test_fallback_used_fix_text_names_the_reason(root):
    ws = workspace.open("fx", keychain=FakeKeychain())
    text = classes.fix_text("fallback_used", source="ga4", ws=ws, reason="quota")
    assert text == "ga4 was pulled through the browser (quota). Fix the API cause named in the run record."


@pytest.mark.parametrize("name", ["precheck_failed", "stale_required", "fallback_used"])
def test_a_missing_value_never_raises_and_leaves_no_brace(root, name):
    """Callers that do not pass the new values yet (watchdog, doctor, week_report) still get a readable text."""
    ws = workspace.open("fx", keychain=FakeKeychain())
    for kwargs in ({}, {"detail": None, "relogin": None, "newest": None, "reason": None}):
        text = classes.fix_text(name, source="ga4", ws=ws, **kwargs)
        assert "{" not in text and "None" not in text and "()" not in text, text
        assert "  " not in text and " ." not in text, text
    assert "`mseo auth status --workspace fx`" in classes.fix_text("precheck_failed", source="ga4", ws=ws)
    assert "(newest none)" in classes.fix_text("stale_required", source="ga4", ws=ws)


def test_a_job_level_class_with_no_source_still_formats(root):
    ws = workspace.open("fx", keychain=FakeKeychain())
    text = classes.fix_text("stale_required", source=None, ws=ws)
    assert "{" not in text and "--workspace fx" in text


def test_extra_values_cannot_override_the_slug_or_the_identity(root):
    ws = workspace.open("fx", keychain=FakeKeychain())
    text = classes.fix_text("login_expired", source="ga4", ws=ws, slug="other", email="x@y", unknown="ignored")
    assert "--workspace fx" in text and FX["identity"]["email"] in text and "x@y" not in text


def test_unchecked_points_at_the_api_or_a_lister(root):
    ws = workspace.open("fx", keychain=FakeKeychain())
    assert classes.fix_text("unchecked", source="open_seo", ws=ws) == (
        "open_seo has no account check. Set `adapter: api` and run `mseo auth`, or add a lister.")


def test_job_fix_text_reads_the_outcome_s_job_detail(root):
    """Review 2026-11-26 Medium 9: the one helper the alert uses for a job-level class; a missing or malformed
    job_detail still gives a readable text."""
    ws = workspace.open("fx", keychain=FakeKeychain())
    jd = {"source": "ga4", "detail": "token revoked", "relogin": "mseo auth google --workspace fx"}
    assert watchdog.job_fix_text(ws, "precheck_failed", jd) == (
        "The ga4 API check failed: token revoked. Run `mseo auth google --workspace fx`.")
    assert "(newest 2026-11-01)" in watchdog.job_fix_text(ws, "stale_required", {"source": "ga4", "detail": "d",
                                                                              "newest": "2026-11-01"})
    for jd in (None, "junk", {}):
        text = watchdog.job_fix_text(ws, "stale_required", jd)
        assert "{" not in text and "(newest none)" in text
