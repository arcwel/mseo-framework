"""The weekly job emails its report (data/weeks/<W>.report.md) to the operator once the report is written."""

import json

from mseo import watchdog
from tests.test_runner import NOW, Pulls, _job, state, ws  # noqa: F401 - state and ws are fixtures

ALERTS = 'to = "operator@example.test"\nfrom = "mseo-alerts@example.test"\n'


def _fake_after(ws, week_name, *, job_id):
    ws.path("data", "weeks", f"{week_name}.report.md").parent.mkdir(parents=True, exist_ok=True)
    ws.path("data", "weeks", f"{week_name}.report.md").write_text(f"# report for {week_name}\n")


def test_a_job_that_wrote_its_report_emails_it_and_records_that(ws):
    sent = []

    def report(ws, out, week, path):
        sent.append((out["job_id"], week, path.read_text()))
        return "sent"

    out = _job(ws, Pulls(ws), after=_fake_after, report=report)
    assert sent == [(out["job_id"], "2026-W44", "# report for 2026-W44\n")]
    assert out["report_email"] == "sent" and out["error"] is None
    saved = json.loads(ws.path("data", "outcomes", f"{out['job_id']}.json").read_text())
    assert saved["report_email"] == "sent"


def test_no_report_written_means_no_email(ws):
    called = []
    out = _job(ws, Pulls(ws), report=lambda *a: called.append(a) or "sent")
    assert called == [] and "report_email" not in out


def test_a_failed_send_is_noted_and_makes_the_job_report_email_failed(ws):
    """D6 (2026-11-29): a report that did not send is loud (tests/test_loud_failures.py has the alert and the exit)."""
    out = _job(ws, Pulls(ws), after=_fake_after, report=None)  # the autouse fixture leaves alerts unconfigured
    assert out["status"] == "partial" and out["sources"]["_job"] == "report_email_failed"
    assert out["report_email"].startswith("not sent: AlertsNotConfigured")


def test_the_email_carries_the_report_and_names_a_test_run(ws, tmp_path, monkeypatch):
    cfg = tmp_path / "alerts.toml"
    cfg.write_text(ALERTS)
    monkeypatch.setenv("MSEO_ALERTS_CONFIG", str(cfg))
    view = ws.with_test("2026-11-18")
    path = view.path("data", "weeks", "2026-W46.report.md")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# Smith & Sons: week 2026-W46\n\nSpend: $113.90\n")
    out = {"job_id": "20261118T140005Z-test-d2d3", "status": "ok"}
    msgs = []
    assert watchdog.send_report(view, out, "2026-W46", path, sender=msgs.append,
                                text="# Smith & Sons: week 2026-W46\n\nSpend: $113.90\n") == "sent"
    (msg,) = msgs
    assert msg["To"] == "operator@example.test" and msg["From"] == "mseo-alerts@example.test"
    assert msg["Subject"] == "mseo report: fx 2026-W46 (test 2026-11-18): ok"
    body = msg.get_body(("plain",)).get_content()
    assert "Spend: $113.90" in body
    assert "mseo runs show --workspace fx --job 20261118T140005Z-test-d2d3" in body
    styled = msg.get_body(("html",)).get_content()
    assert "Smith &amp; Sons" in styled and "Weekly report &middot; 2026-W46" in styled
    assert "mseo runs show --workspace fx --job 20261118T140005Z-test-d2d3" in styled


def test_a_sender_error_comes_back_as_text(ws, tmp_path, monkeypatch):
    cfg = tmp_path / "alerts.toml"
    cfg.write_text(ALERTS)
    monkeypatch.setenv("MSEO_ALERTS_CONFIG", str(cfg))
    path = ws.path("data", "weeks", "2026-W44.report.md")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x\n")

    def boom(msg):
        raise OSError("smtp down")

    got = watchdog.send_report(ws, {"job_id": "j", "status": "ok"}, "2026-W44", path, sender=boom, text="x\n")
    assert got == "not sent: OSError: smtp down"


def test_the_runner_defaults_to_the_watchdog_sender(ws, monkeypatch):
    seen = []
    monkeypatch.setattr(watchdog, "send_report", lambda ws, out, week, path, **kw: seen.append(week) or "sent")
    out = _job(ws, Pulls(ws), after=_fake_after, report=None)
    assert seen == ["2026-W44"] and out["report_email"] == "sent" and out["started"] == NOW.isoformat()[:19] + "Z"


def test_the_emailed_report_keeps_the_ads_batch_lines_the_after_step_added(ws, tmp_path, monkeypatch):
    """assemble_and_compare appends the tracking-gate lines to the report it writes; the email must carry that text,
    not a report rebuilt from the week's data without them."""
    from mseo import shadow, week, week_report
    from mseo.runner import weekly

    cfg = tmp_path / "alerts.toml"
    cfg.write_text(ALERTS)
    monkeypatch.setenv("MSEO_ALERTS_CONFIG", str(cfg))
    monkeypatch.setattr(week, "assemble", lambda w, wk, **kw: {"sources": {"google_ads": {"status": "ok"}}})
    monkeypatch.setattr(shadow, "compare", lambda w, wk, **kw: {"status": "incomplete"})
    monkeypatch.setattr(week_report, "report", lambda w, wk, **kw: "# week report\n")
    gate = ["", "## Ads batch", "", "No batch was proposed for 2026-W44: the conversion tracking gate failed (tag)."]
    monkeypatch.setattr(weekly, "propose_batch", lambda w, wk, data: (None, "fail", gate))
    msgs = []
    monkeypatch.setattr(watchdog, "smtp_sender", lambda **kw: msgs.append)
    out = _job(ws, Pulls(ws), after=weekly.assemble_and_compare, report=None)
    assert out["report_email"] == "sent"
    (msg,) = msgs
    body = msg.get_body(("plain",)).get_content()
    assert "Ads batch" in body and "conversion tracking gate failed (tag)" in body
