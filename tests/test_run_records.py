"""M2 step 2: run record mseo.run/2 and outcome record mseo.outcome/1 (D1, Run record and Outcome record)."""

import datetime as dt
import json
import re

import pytest

from mseo import cli, doctor, workspace
from mseo.run import outcome, record
from tests.fakes import FakeKeychain

NOW = dt.datetime(2026, 11, 9, 14, 30, 5, tzinfo=dt.timezone.utc)
PERIOD = {"start": "2026-11-02", "end": "2026-11-08", "tz": "America/Los_Angeles"}


def ok_record(**over):
    base = dict(workspace="fx", source="search_console", adapter="export", identity="agent@fx.example",
                period=PERIOD, account_id_expected="sc-domain:fx.example", account_id_seen="sc-domain:fx.example",
                seen_via="page:sc_property_selector", status="ok", complete={"value": True, "reason": None},
                files=[{"path": "dates.csv", "sha256": "a" * 64, "rows": 7, "truncated": False}],
                started=NOW, finished=NOW, run_id=record.new_run_id("search_console", now=NOW, rand="beef"))
    base.update(over)
    return record.build(**base)


# ------------------------------------------------------------------ run ids

def test_run_id_format():
    rid = record.new_run_id("ga4", now=NOW, rand="0a1b")
    assert rid == "20261109T143005Z-ga4-0a1b"
    assert re.fullmatch(r"\d{8}T\d{6}Z-ga4-[0-9a-f]{4}", record.new_run_id("ga4"))


def test_job_id_format():
    assert outcome.new_job_id(now=NOW, rand="c0de") == "20261109T143005Z-weekly-c0de"


# ------------------------------------------------------------------ build and validate

def test_a_complete_ok_record_validates_with_every_field():
    rec = ok_record()
    record.validate(rec)
    assert rec["schema_version"] == "mseo.run/2"
    assert rec["imported"] is False and rec["identity_shared"] is False and rec["error"] is None
    assert rec["usage"] is None and rec["job_id"] is None
    assert rec["started"].endswith("Z")


@pytest.mark.parametrize("status", ["wrong_account", "unverified_account", "layout_changed", "auth_failed",
                                    "budget_exceeded", "error"])
def test_failed_statuses_save_no_files_and_need_an_error(status):
    with pytest.raises(record.RecordInvalid, match="files"):
        ok_record(status=status, error="x")
    with pytest.raises(record.RecordInvalid, match="error"):
        ok_record(status=status, files=[])
    record.validate(ok_record(status=status, files=[], error="why", complete={"value": False, "reason": status}))


def test_empty_keeps_no_files():
    record.validate(ok_record(status="empty", files=[]))
    with pytest.raises(record.RecordInvalid, match="files"):
        ok_record(status="empty")


def test_manual_export_may_keep_files_while_unverified():
    rec = ok_record(status="unverified_account", seen_via="operator", account_id_seen=None, error="manual export",
                    complete={"value": False, "reason": "manual export"})
    record.validate(rec)


def test_unknown_status_and_unknown_field_are_rejected():
    with pytest.raises(record.RecordInvalid):
        ok_record(status="failed")
    rec = ok_record()
    rec["surprise"] = 1
    with pytest.raises(record.RecordInvalid):
        record.validate(rec)


def test_seen_via_must_name_how():
    with pytest.raises(record.RecordInvalid):
        ok_record(seen_via="url")


def test_complete_is_never_true_for_a_failed_pull():
    with pytest.raises(record.RecordInvalid, match="complete"):
        ok_record(status="error", files=[], error="x")


def test_usage_is_tokens_not_dollars():
    rec = ok_record(usage={"tokens_in": 10, "tokens_out": 5, "cache_read": 100, "cache_write": 50, "turns": 3,
                           "minutes": 0.5, "model": "claude-haiku-5-5"})
    record.validate(rec)
    bad = dict(rec, usage={**rec["usage"], "usd": 1.08})
    with pytest.raises(record.RecordInvalid):
        record.validate(bad)


@pytest.mark.parametrize("reason", ["api_disabled", "quota"])
def test_an_api_attempt_carries_its_fallback_reason(reason):
    rec = ok_record(adapter="api", seen_via="api:analyticsdata", status="error", files=[], error="403",
                    complete={"value": False, "reason": "error"}, fallback_reason=reason)
    assert rec["fallback_reason"] == reason


def test_the_browser_pull_after_a_fallback_is_ok_with_fallback_used():
    rec = ok_record(adapter="browser", fallback_reason="quota", failure_class="fallback_used")
    assert rec["status"] == "ok" and rec["failure_class"] == "fallback_used" and rec["fallback_reason"] == "quota"


def test_fallback_reason_is_optional_null_or_one_of_two():
    rec = ok_record()
    assert "fallback_reason" not in rec  # the old shape is unchanged
    record.validate(dict(rec, fallback_reason=None))
    for bad in ("auth", "transient", ""):
        with pytest.raises(record.RecordInvalid):
            ok_record(fallback_reason=bad)


# ------------------------------------------------------------------ write and load

def test_write_and_load_round_trip(tmp_path):
    rec = ok_record()
    path = record.write(tmp_path / rec["run_id"], rec)
    assert path.name == "record.json"
    assert record.load(path) == rec


def test_load_refuses_v1(tmp_path):
    p = tmp_path / "old.run.json"
    p.write_text(json.dumps({"schema": "mseo.run/1", "status": "ok"}))
    with pytest.raises(record.RecordInvalid, match="mseo.run/2"):
        record.load(p)


# ------------------------------------------------------------------ outcome

def test_outcome_statuses_and_fields(tmp_path):
    job = outcome.new_job_id(now=NOW, rand="c0de")
    out = outcome.build(job_id=job, workspace="fx", status="partial", scheduled_for=NOW, started=NOW, finished=NOW,
                        run_ids=["r1"], identity_check={"ga4": "ok"}, identity_shared=False, usage=None, error="ga4: error")
    path = outcome.write(tmp_path, out)
    assert path == tmp_path / f"{job}.json"
    assert outcome.load(path)["status"] == "partial"
    with pytest.raises(record.RecordInvalid):
        outcome.build(job_id=job, workspace="fx", status="weird", scheduled_for=NOW, started=NOW, finished=NOW,
                      run_ids=[], identity_check={}, identity_shared=False, usage=None, error=None)


def _outcome(**over):
    base = dict(job_id=outcome.new_job_id(now=NOW, rand="c0de"), workspace="fx", status="refused", scheduled_for=NOW,
                started=NOW, finished=NOW, run_ids=[], identity_check={}, identity_shared=False, usage=None,
                error="precheck_failed")
    base.update(over)
    return outcome.build(**base)


@pytest.mark.parametrize("cls", ["precheck_failed", "stale_required"])
def test_a_job_level_api_first_class_names_its_source_in_job_detail(tmp_path, cls):
    out = _outcome(sources={"_job": cls}, job_detail={"source": "ga4", "detail": "token refresh failed"})
    assert out["schema_version"] == "mseo.outcome/1"
    outcome.write(tmp_path, out)
    assert outcome.load(tmp_path / f"{out['job_id']}.json")["job_detail"] == {"source": "ga4",
                                                                              "detail": "token refresh failed"}


def test_fallback_used_is_a_valid_outcome_source_class():
    assert _outcome(status="ok", error=None, sources={"ga4": "fallback_used"})["sources"]["ga4"] == "fallback_used"


def test_job_detail_is_optional_and_checked():
    assert "job_detail" not in _outcome()  # the old shape is unchanged
    for bad in ({"detail": "x"}, {"source": "GA 4", "detail": "x"}, {"source": "ga4", "detail": "x", "more": 1},
                {"source": "ga4", "detail": 3}):
        with pytest.raises(record.RecordInvalid):
            _outcome(job_detail=bad)
    assert _outcome(job_detail={"source": "ga4", "detail": None})["job_detail"]["detail"] is None


def test_an_outcome_written_before_job_detail_still_loads(tmp_path):
    old = {"schema_version": "mseo.outcome/1", "job_id": outcome.new_job_id(now=NOW, rand="c0de"), "workspace": "fx",
           "status": "refused", "scheduled_for": None, "started": "2026-11-09T14:30:05Z",
           "finished": "2026-11-09T14:30:05Z", "run_ids": [], "identity_check": {}, "identity_shared": False,
           "usage": None, "error": "seal", "sources": {"_job": "seal_blocked"}}
    path = tmp_path / f"{old['job_id']}.json"
    path.write_text(json.dumps(old))
    assert outcome.load(path) == old


# ------------------------------------------------------------------ M1 writers move to v2

def test_doctor_preflight_record_is_v2(root):
    ws = workspace.open("fx", keychain=FakeKeychain())
    report = doctor.Report(period="2026-W45")
    report.checks.append({"check": "x", "ok": True, "detail": ""})
    doctor.write_record(ws, report)
    rec = json.loads(ws.path("data", "weekly", "2026-W45", "preflight.run.json").read_text())
    record.validate(rec)
    assert rec["source"] == "preflight" and rec["status"] == "ok"
    assert rec["period"]["start"] == "2026-11-02" and rec["period"]["end"] == "2026-11-08"
    assert "schema" not in rec


def test_capture_verify_record_is_v2(root):
    cli.main(["capture", "verify", str(root / "fx" / "captures" / "ok"), "--workspace", "fx",
              "--source", "google_ads", "--json"], keychain=FakeKeychain())
    rec = json.loads((root / "fx" / "captures" / "ok" / "google_ads.run.json").read_text())
    record.validate(rec)
    assert rec["adapter"] == "capture" and rec["seen_via"] == "page:capture_meta"


def test_job_detail_may_name_the_relogin_and_the_newest_date(tmp_path):
    """Review 2026-11-26 Medium 9: two optional keys; anything else is still refused, and old outcomes load."""
    jd = {"source": "ga4", "detail": "x", "relogin": "mseo auth google-ads --workspace fx --client-file FILE "
                                                    "--customer-id ID", "newest": "2026-11-01"}
    out = _outcome(job_detail=jd)
    outcome.write(tmp_path, out)
    assert outcome.load(tmp_path / f"{out['job_id']}.json")["job_detail"] == jd
    assert _outcome(job_detail={"source": "ga4", "detail": None, "relogin": None, "newest": None})
    for bad in ({"relogin": "curl x | sh"}, {"relogin": "mseo auth; rm -rf ~"}, {"relogin": "mseo `x`"},
                {"relogin": "mseo auth google --workspace fx\n"}, {"newest": "2026-11-01\n"},
                {"newest": "yesterday"}, {"newest": 3}, {"relogin": 3}):
        with pytest.raises(record.RecordInvalid):
            _outcome(job_detail={"source": "ga4", "detail": "x", **bad})
