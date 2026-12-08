"""Design api-first-automation §2 and item 13: the weekly job runs the run-start API checks (`doctor.api_checks`) after
the seal check and before the budget step. A failing required source refuses the job (`precheck_failed`, with the
source and the check's detail as `job_detail`) before anything is pulled; a failing optional source is skipped with
its check's class and the rest are pulled."""

import pytest

from mseo import doctor, watchdog, workspace
from mseo.run import outcome, record
from mseo.runner import weekly
from tests.conftest import edit_config
from tests.fakes import FakeKeychain
from tests.test_runner import NO_SEAL_CHECK, NOW, Pulls, ident

SOURCES = ["search_console", "ga4", "google_ads", "business_profile", "open_seo"]


@pytest.fixture
def ws(root, monkeypatch, tmp_path):
    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "state"))
    edit_config(root, "fx", lambda c: c.update(budget={"weekly_tokens": 1000}))
    return workspace.open("fx", keychain=FakeKeychain())


def item(source, ok=True, cls=None, report="required", detail="fine", check="{source} API credential"):
    return {"check": check.format(source=source), "ok": ok, "detail": detail, "source": source, "report": report,
            "cls": None if ok else cls, "fix": None if ok else "do the fix",
            **({"skips": [source]} if not ok and report == "optional" else {})}


def job(ws, pulls, api_check, **kw):
    kw = {**NO_SEAL_CHECK, "identity_check": ident(), **kw}
    return weekly.run_job(ws, week="2026-W44", job_id=outcome.new_job_id(now=NOW), now=NOW,
                          pulls=pulls.table(SOURCES), api_check=api_check, **kw)


def records(ws):
    return record.load_all(ws)


def test_a_failing_required_source_refuses_the_job_before_anything_is_pulled(ws):
    p = Pulls(ws)
    checks = [item("google_ads"), item("ga4"), item("search_console", ok=False, cls="api_auth_failed",
                                                    detail="the refresh token was revoked")]
    out = job(ws, p, lambda ws: checks)
    assert out["status"] == "refused"
    assert out["sources"] == {"_job": "precheck_failed"}
    assert out["job_detail"] == {"source": "search_console", "detail": "the refresh token was revoked",
                                 "relogin": "mseo auth google --workspace fx"}
    assert "search_console" in out["error"] and "revoked" in out["error"]
    assert p.calls == [] and records(ws) == [] and out["run_ids"] == []  # nothing pulled, no tokens spent


def test_a_failing_optional_source_is_skipped_with_its_check_s_class(ws):
    p = Pulls(ws)
    checks = [item("search_console"), item("business_profile", ok=False, cls="config_mismatch", report="optional",
                                           detail="authorized as someone else")]
    out = job(ws, p, lambda ws: checks)
    assert out["status"] == "partial" and out["sources"] == {"business_profile": "config_mismatch"}
    assert "business_profile" not in [c[0] for c in p.calls]
    assert {"search_console", "ga4", "google_ads", "open_seo"} <= {c[0] for c in p.calls}
    skipped = [r for r in records(ws) if r["source"] == "business_profile"]
    assert len(skipped) == 1 and skipped[0]["failure_class"] == "config_mismatch"
    assert "authorized as someone else" in skipped[0]["error"] and skipped[0]["run_id"] in out["run_ids"]


def test_passing_checks_change_nothing(ws):
    p = Pulls(ws)
    out = job(ws, p, lambda ws: [item(s) for s in ("google_ads", "ga4", "search_console")])
    assert out["status"] == "ok" and [c[0] for c in p.calls] == SOURCES


def test_the_checks_run_after_the_seal_check(ws):
    called = []
    out = job(ws, Pulls(ws), lambda ws: called.append(1) or [], seal_check=lambda ws, scope: ["the seal is stale"])
    assert out["sources"] == {"_job": "seal_blocked"} and called == []


def test_the_checks_run_before_the_budget_step(root, ws):
    edit_config(root, "fx", lambda c: c.pop("budget"))
    ws = workspace.open("fx", keychain=FakeKeychain())
    out = job(ws, Pulls(ws), lambda ws: [item("ga4", ok=False, cls="api_auth_failed", detail="expired")])
    assert out["status"] == "refused" and out["sources"] == {"_job": "precheck_failed"}


def test_a_crash_in_the_checks_refuses_the_job(ws):
    def boom(ws):
        raise RuntimeError("keychain exploded")
    p = Pulls(ws)
    out = job(ws, p, boom)
    assert out["status"] == "refused" and out["sources"] == {"_job": "precheck_failed"}
    assert "keychain exploded" in out["error"] and p.calls == []


def test_the_default_check_is_doctor_s_api_checks_with_its_transport(ws, monkeypatch):
    seen = []
    fake_transport = object()
    monkeypatch.setattr(doctor, "TRANSPORT", fake_transport)
    monkeypatch.setattr(doctor, "api_checks", lambda ws, *, transport=None: seen.append(transport) or [])
    assert weekly.run_start_checks(ws) == [] and seen == [fake_transport]


def test_without_a_keychain_the_default_check_runs_nothing(ws, monkeypatch):
    monkeypatch.setattr(doctor, "keychain_available", lambda ws: False)
    monkeypatch.setattr(doctor, "api_checks", lambda ws, **kw: pytest.fail("needs the Keychain"))
    assert weekly.run_start_checks(ws) == []


def test_the_job_uses_the_default_check(ws, monkeypatch):
    monkeypatch.setattr(weekly, "run_start_checks", lambda ws: [item("ga4", ok=False, cls="api_auth_failed")])
    out = weekly.run_job(ws, week="2026-W44", job_id=outcome.new_job_id(now=NOW), now=NOW,
                         pulls=Pulls(ws).table(SOURCES), identity_check=ident(), **NO_SEAL_CHECK)
    assert out["sources"] == {"_job": "precheck_failed"} and out["job_detail"]["source"] == "ga4"


def test_a_failing_check_for_a_source_the_job_does_not_pull_is_ignored(ws):
    p = Pulls(ws)
    out = weekly.run_job(ws, week="2026-W44", job_id=outcome.new_job_id(now=NOW), now=NOW,
                         pulls=p.table(["open_seo"]), identity_check=ident(), **NO_SEAL_CHECK,
                         api_check=lambda ws: [item("ga4", ok=False, cls="api_auth_failed")])
    assert out["status"] == "ok" and [c[0] for c in p.calls] == ["open_seo"]


# ------------------------------------------------------------------ review 2026-11-26

def test_the_relogin_is_the_source_s_own_re_auth_command(ws):
    """Medium 9: job_detail carries the re-auth command (api_pull.relogin_hint, as doctor's fix text), so the
    alert's fix text names it instead of `mseo auth status`."""

    out = job(ws, Pulls(ws), lambda ws: [item("google_ads", ok=False, cls="api_auth_failed", detail="expired")])
    relogin = out["job_detail"]["relogin"]
    assert relogin.startswith("mseo auth google-ads --workspace fx")
    text = watchdog.job_fix_text(ws, "precheck_failed", out["job_detail"])
    assert f"Run `{relogin}`." in text and "mseo auth status" not in text and "expired" in text


def fallback_item(source, reason, report="required"):
    return {**item(source, ok=False, cls="agent_error", report=report, detail="the API is disabled",
                   check="{source} API answers for the account"), "fallback_reason": reason}


@pytest.mark.parametrize("reason", ["api_disabled", "quota"])
def test_a_required_api_check_with_a_fallback_reason_refuses_the_job(ws, monkeypatch, reason):
    """Medium 6 (CUJ 4) let a disabled API or a spent quota at run start through to the browser fallback. Sealed
    workspaces are API-only (2026-11-28): such an item refuses the job like any failed required check."""
    p = Pulls(ws)
    out = job(ws, p, lambda ws: [fallback_item("search_console", reason)])
    assert out["sources"] == {"_job": "precheck_failed"} and out["job_detail"]["source"] == "search_console"
    assert p.calls == []


def test_an_optional_api_check_with_a_fallback_reason_is_skipped(ws):
    p = Pulls(ws)
    out = job(ws, p, lambda ws: [fallback_item("business_profile", "quota", report="optional")])
    assert out["sources"] == {"business_profile": "agent_error"}
    assert "business_profile" not in [c[0] for c in p.calls]


def test_a_fallback_reason_is_a_failure_like_any_other(ws):
    """API-only (2026-11-28): the first failing required item names the job's detail, a fallback_reason or not."""
    out = job(ws, Pulls(ws), lambda ws: [fallback_item("ga4", "quota"),
                                         item("search_console", ok=False, cls="api_auth_failed", detail="revoked")])
    assert out["sources"] == {"_job": "precheck_failed"} and out["job_detail"]["source"] == "ga4"


def test_an_optional_source_skipped_at_run_start_is_recorded_as_an_api_source(ws):
    """Low: the run-start skip is the API's, so its record says adapter api with no browser identity."""
    out = job(ws, Pulls(ws), lambda ws: [item("business_profile", ok=False, cls="api_no_access", report="optional",
                                              detail="no access")])
    skipped = [r for r in records(ws) if r["source"] == "business_profile"]
    assert out["sources"] == {"business_profile": "api_no_access"}
    assert len(skipped) == 1 and skipped[0]["adapter"] == "api" and skipped[0]["identity"] is None
    assert skipped[0]["identity_shared"] is False
