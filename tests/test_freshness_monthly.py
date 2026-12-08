"""The monthly freshness gate (design api-first-automation section 6, item 14): before `report.build`, every required
source the workspace pulls must have an ok run record ending within its `fresh_days`. A stale one ends the job
`failed` with `stale_required` and `job_detail`, writes no report, alerts at once and fires again the next day. The
gate reads run records only: it makes no API call."""

import datetime as dt
import json
import socket

import pytest

from mseo import cli, sources, watchdog, workspace
from mseo.run import classes, outcome
from mseo.runner import cli as runner_cli
from mseo.runner import monthly
from tests.conftest import edit_config
from tests.fakes import FakeKeychain
from tests.test_report_monthly import _fill
from tests.test_runner_monthly import (DAY_15, METRIC_SOURCES, MONTH, Alerts, _only_metric_sources, _outcomes,
                                       fresh)


@pytest.fixture
def ws(root, tmp_path, monkeypatch):
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "state"))
    edit_config(root, "fx", _only_metric_sources)
    return workspace.open("fx", keychain=FakeKeychain())


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*a, **kw):
        raise AssertionError("the monthly freshness gate must not call an API")

    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)


def _report(ws):
    return ws.path("data", "reports", f"{MONTH}.md")


def test_every_required_source_fresh_writes_the_draft(ws):
    _fill(ws, MONTH)
    fresh(ws)
    out = monthly.run_monthly(ws, month=MONTH, now=DAY_15, alert=Alerts())
    assert out["status"] == "ok" and "job_detail" not in out
    assert _report(ws).is_file()


def test_a_stale_required_source_fails_the_job_and_writes_no_report(ws):
    _fill(ws, MONTH)
    fresh(ws, ("search_console", "ga4"))  # google_ads' newest ok record is October's last week, ending Nov 1
    alerts = Alerts()
    out = monthly.run_monthly(ws, month=MONTH, now=DAY_15, alert=alerts)
    assert out["status"] == "failed"
    assert out["sources"] == {classes.JOB_KEY: "stale_required"}
    assert out["job_detail"]["source"] == "google_ads"
    assert "2026-11-01" in out["job_detail"]["detail"] and "2026-11-07" in out["job_detail"]["detail"]
    assert "google_ads" in out["error"] and "no report was built" in out["error"]
    assert not _report(ws).exists()
    assert [a["status"] for a in alerts.calls] == ["failed"]  # ALERT_AT_ONCE: sent before the outcome is written
    assert outcome.load(ws.path("data", "outcomes", f"{out['job_id']}.json")) == out


def test_a_stale_job_fires_again_the_next_day_and_writes_once_fresh(ws):
    _fill(ws, MONTH)
    fresh(ws, ("search_console", "ga4"))
    assert monthly.run_monthly(ws, month=MONTH, now=DAY_15, alert=Alerts())["status"] == "failed"
    assert not monthly.already_written(ws, MONTH)  # failed is not in DONE
    fresh(ws, ("google_ads",), minute=600)
    out = monthly.run_monthly(ws, month=MONTH, now=DAY_15 + dt.timedelta(days=1), alert=Alerts())
    assert out["status"] == "ok" and _report(ws).is_file()
    assert len(_outcomes(ws)) == 2


def test_every_stale_source_is_named_in_the_error(ws):
    _fill(ws, MONTH)
    out = monthly.run_monthly(ws, month=MONTH, now=DAY_15, alert=Alerts())
    assert out["status"] == "failed" and out["job_detail"]["source"] == "google_ads"  # registry order: the first stale
    assert all(s in out["error"] for s in METRIC_SOURCES)


def test_a_required_source_never_pulled_is_stale(ws):
    fresh(ws, ("search_console", "ga4"))
    _fill(ws, MONTH, sources=("search_console", "ga4"))
    out = monthly.run_monthly(ws, month=MONTH, now=DAY_15, alert=Alerts())
    assert out["status"] == "failed" and out["job_detail"] == {"source": "google_ads",
                                                               "detail": "no ok run record (needs one ending on or "
                                                                         "after 2026-11-07)",
                                                               "newest": None}  # no ok record: the alert says none


def test_only_an_ok_record_counts_as_fresh(ws):
    _fill(ws, MONTH)
    fresh(ws, ("search_console", "ga4"))
    fresh(ws, ("google_ads",), status="auth_failed", minute=700)  # it ran this week but pulled nothing
    out = monthly.run_monthly(ws, month=MONTH, now=DAY_15, alert=Alerts())
    assert out["status"] == "failed" and out["job_detail"]["source"] == "google_ads"


def test_a_source_first_pulled_inside_the_window_is_exempt(root, tmp_path, monkeypatch):
    """As the watchdog does: a source whose every record ends inside the window is new and has not had a full cycle."""
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "state"))
    edit_config(root, "fx", _only_metric_sources)
    ws = workspace.open("fx", keychain=FakeKeychain())
    _fill(ws, MONTH, sources=("search_console", "ga4"))
    fresh(ws, ("search_console", "ga4"))
    fresh(ws, ("google_ads",), status="auth_failed", minute=700)  # google_ads' first record: inside the window
    out = monthly.run_monthly(ws, month=MONTH, now=DAY_15, alert=Alerts())
    assert out["status"] == "partial" and "job_detail" not in out
    assert "google_ads not available" in out["error"] and _report(ws).is_file()


def test_a_stale_optional_source_does_not_stop_the_draft(root, tmp_path, monkeypatch):
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "state"))
    edit_config(root, "fx", lambda c: c["accounts"]["open_seo"].update(enabled=False))
    ws = workspace.open("fx", keychain=FakeKeychain())  # business_profile (optional) is enabled and never pulled
    assert sources.REGISTRY["business_profile"].report == "optional"
    _fill(ws, MONTH)
    fresh(ws)
    out = monthly.run_monthly(ws, month=MONTH, now=DAY_15, alert=Alerts())
    assert out["status"] == "partial" and "business_profile not available" in out["error"]


def test_a_disabled_required_source_is_not_checked(root, tmp_path, monkeypatch):
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "state"))

    def no_ads(c):
        _only_metric_sources(c)
        c["accounts"]["google_ads"]["enabled"] = False

    edit_config(root, "fx", no_ads)
    ws = workspace.open("fx", keychain=FakeKeychain())
    _fill(ws, MONTH, sources=("search_console", "ga4"))
    fresh(ws, ("search_console", "ga4"))
    assert monthly.run_monthly(ws, month=MONTH, now=DAY_15, alert=Alerts())["status"] == "ok"


def test_stale_required_lists_each_stale_source_with_its_newest_end(ws):
    _fill(ws, MONTH)
    fresh(ws, ("search_console",))
    today = dt.date(2026, 11, 15)
    got = monthly.stale_required(ws, today)
    assert [s["source"] for s in got] == ["google_ads", "ga4"]  # registry order
    assert got[0]["newest"] == "2026-11-01" and got[0]["cutoff"] == "2026-11-07"


def test_a_report_already_there_is_not_gated(ws):
    """No report.build runs for it: the outcome stays partial, as before, and stops later firings."""
    _fill(ws, MONTH)
    _report(ws).parent.mkdir(parents=True, exist_ok=True)
    _report(ws).write_text("# October\n\nWritten by hand.\n")
    out = monthly.run_monthly(ws, month=MONTH, now=DAY_15, alert=Alerts())
    assert out["status"] == "partial" and out["error"] == monthly.ALREADY_THERE


def test_failed_is_retried_alerted_at_once_and_exits_3():
    assert "failed" not in monthly.DONE
    assert "failed" in monthly.ALERT_AT_ONCE
    assert runner_cli.MONTHLY_EXIT["failed"] == 3


def test_the_cli_exits_3_for_a_stale_required_source(ws, monkeypatch, capsys):
    _fill(ws, MONTH)
    monkeypatch.setenv("MSEO_NOW", DAY_15.isoformat())
    assert cli.main(["run", "monthly", "--workspace", "fx", "--month", MONTH, "--json"], keychain=FakeKeychain()) == 3
    got = json.loads(capsys.readouterr().out)
    assert got["status"] == "failed" and got["sources"] == {"_job": "stale_required"}


def test_job_detail_names_the_newest_ok_date(ws):
    """Review 2026-11-26 Medium 9: job_detail carries `newest` so the alert names the real date."""
    _fill(ws, MONTH)
    fresh(ws, ("search_console", "ga4"))
    out = monthly.run_monthly(ws, month=MONTH, now=DAY_15, alert=Alerts())
    assert out["job_detail"]["newest"] == "2026-11-01"
    assert "(newest 2026-11-01)" in watchdog.job_fix_text(ws, "stale_required", out["job_detail"])
