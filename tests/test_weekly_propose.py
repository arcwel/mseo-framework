"""Design api-first-automation §7 and item 25: the weekly after step proposes the Ads batch after the analysis and
before the week report, when google_ads ended ok in this job, so the report lists the batch. A tracking-gate failure
writes no batch and the report says which check failed; any other error raises (the job's after_step_failed)."""

import json

import pytest

from mseo import shadow, week, week_report, workspace
from mseo.ads import batch
from mseo.runner import weekly
from tests.fakes import FakeKeychain

WEEK = "2026-W44"


@pytest.fixture
def ws(root, monkeypatch, tmp_path):
    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "state"))
    return workspace.open("fx", keychain=FakeKeychain())


@pytest.fixture
def steps(monkeypatch):
    """Fake assemble, shadow, analysis and report; records the order the after step runs them in."""
    order, state = [], {"ads": "ok"}
    monkeypatch.setattr(week, "assemble", lambda ws, w, job_id=None: order.append("assemble") or {
        "sources": {"google_ads": {"status": state["ads"]}, "ga4": {"status": "ok"}}})
    monkeypatch.setattr(shadow, "compare", lambda ws, w: order.append("shadow") or {"status": "match"})
    monkeypatch.setattr(weekly, "_analyze", lambda ws, w: order.append("analyze") or "ok")

    def report(ws, w):
        order.append("report")
        return "# Week report\n"
    monkeypatch.setattr(week_report, "report", report)
    return order, state


def report_text(ws):
    return ws.path("data", "weeks", f"{WEEK}.report.md").read_text()


def test_the_batch_is_proposed_after_the_analysis_and_before_the_report(ws, steps, monkeypatch):
    order, _ = steps
    monkeypatch.setattr(batch, "propose", lambda ws, w, **kw: order.append(("propose", w)) or {"batch_id": "b1"})
    out = weekly.assemble_and_compare(ws, WEEK, job_id="20261109T140000Z-weekly-0001")
    assert order == ["assemble", "shadow", "analyze", ("propose", WEEK), "report"]
    assert out["batch"] == "b1"


@pytest.mark.parametrize("ads", ["not_available", None])
def test_no_batch_when_google_ads_did_not_end_ok(ws, steps, monkeypatch, ads):
    order, state = steps
    state["ads"] = ads
    monkeypatch.setattr(batch, "propose", lambda ws, w, **kw: pytest.fail("no Ads data, no proposal"))
    out = weekly.assemble_and_compare(ws, WEEK)
    assert order == ["assemble", "shadow", "analyze", "report"] and "batch" not in out


def test_a_tracking_gate_failure_writes_no_batch_and_the_report_names_the_check(ws, steps, monkeypatch):
    def gate_fails(ws, w, **kw):  # as batch.propose does: the gate writes its verdict, then refuses
        ws.path("data", "weeks").mkdir(parents=True, exist_ok=True)
        ws.path("data", "weeks", f"{w}.tracking.json").write_text(json.dumps({"status": "fail", "checks": [
            {"name": "primary_conversion", "status": "fail", "detail": "no primary conversion action"},
            {"name": "enhanced_conversions", "status": "pass", "detail": "on"}]}))
        raise batch.BatchError(f"the tracking gate fails for {w} (primary_conversion); fix it")
    monkeypatch.setattr(batch, "propose", gate_fails)
    out = weekly.assemble_and_compare(ws, WEEK)
    text = report_text(ws)
    assert text.startswith("# Week report")
    assert "tracking gate" in text and "primary_conversion" in text and "enhanced_conversions" not in text
    assert "batch" not in out and out["tracking"] == "fail"
    assert not ws.path("data", "batches").exists() or not list(ws.path("data", "batches").iterdir())


def test_a_stale_tracking_verdict_does_not_hide_another_batch_error(ws, steps, monkeypatch):
    ws.path("data", "weeks").mkdir(parents=True, exist_ok=True)
    ws.path("data", "weeks", f"{WEEK}.tracking.json").write_text(json.dumps({"status": "fail", "checks": []}))

    def other(ws, w, **kw):
        raise batch.BatchError("no negative seed list 'x'")
    monkeypatch.setattr(batch, "propose", other)
    with pytest.raises(batch.BatchError, match="seed list"):
        weekly.assemble_and_compare(ws, WEEK)


def test_any_other_propose_error_raises(ws, steps, monkeypatch):
    def broken(ws, w, **kw):
        raise KeyError("campaigns")
    monkeypatch.setattr(batch, "propose", broken)
    with pytest.raises(KeyError):
        weekly.assemble_and_compare(ws, WEEK)
    assert not ws.path("data", "weeks", f"{WEEK}.report.md").exists()


def test_a_repair_batch_is_reported_with_the_tracking_failure(ws, steps, monkeypatch):
    """The gate fails but mseo can repair the conversion settings: the batch is written and the report says so."""
    def fake(w, week_name, **kw):
        return {"batch_id": "20261109T150000Z-fx-ab12", "tracking_repair": True, "items": [{"n": 1}, {"n": 2}]}
    monkeypatch.setattr(batch, "propose", fake)
    from mseo.runner import weekly
    batch_id, tracking, lines = weekly.propose_batch(ws, WEEK, {"sources": {"google_ads": {"status": "ok"}}})
    assert (batch_id, tracking) == ("20261109T150000Z-fx-ab12", "fail")
    text = "\n".join(lines)
    assert "2 conversion setting repair(s)" in text and "This week's actions" in text
