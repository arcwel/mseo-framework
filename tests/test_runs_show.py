"""`mseo runs show --job ID`: one job's outcome and, per source, what failed and where (test runs included)."""

import datetime as dt
import json

import pytest

from mseo import cli, workspace
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_FAIL, EXIT_OK
from mseo.run import outcome, record
from tests.conftest import FX
from tests.fakes import FakeKeychain

STARTED = dt.datetime(2026, 11, 14, 17, 42, tzinfo=dt.timezone.utc)


@pytest.fixture
def ws(root):
    return workspace.open("fx", keychain=FakeKeychain())


def _rec(view, source, status, *, job, cls=None, error=None, checks=None, adapter="browser"):
    run_id = record.new_run_id(source, now=STARTED)
    period = {"start": "2026-11-02", "end": "2026-11-08", "tz": FX["timezone"]}
    rec = record.build(run_id=run_id, job_id=job, workspace=view.slug, source=source, adapter=adapter,
                       identity=FX["identity"]["email"], period=period, account_id_expected=None,
                       account_id_seen=None, seen_via="none", status=status,
                       complete={"value": status == "ok", "reason": None if status == "ok" else status}, files=[],
                       started=STARTED, finished=STARTED, error=error or (None if status == "ok" else "for the test"),
                       failure_class=cls, checks=checks)
    record.write(view.path("data", "runs", run_id), rec)
    return run_id


def _job(view, status, *, kind, recs):
    job = outcome.new_job_id(kind=kind, now=STARTED)
    run_ids = [_rec(view, *r[:2], job=job, **r[2]) for r in recs]
    out = outcome.build(job_id=job, workspace=view.slug, status=status, scheduled_for=None, started=STARTED,
                        finished=STARTED, run_ids=run_ids, identity_check={}, identity_shared=False, usage=None,
                        error=None if status == "ok" else "1 source(s) not ok", sources=None)
    outcome.write(view.path("data", "outcomes"), out)
    return job


def _show(capsys, *argv):
    code = cli.main(["runs", "show", "--workspace", "fx", *argv, "--json"], keychain=FakeKeychain())
    return code, json.loads(capsys.readouterr().out)


def test_a_test_job_shows_each_source_and_where_it_failed(ws, capsys):
    job = _job(ws.with_test("2026-11-14"), "failed", kind="test", recs=[
        ("ga4", "ok", {}),
        ("search_console", "error", {"cls": "agent_error", "error": "the page\nwould not load"}),
        ("google_ads", "error", {"cls": "agent_error", "checks": [
            {"table": "campaigns", "status": "error", "detail": "no export", "usage": None}]}),
    ])
    code, got = _show(capsys, "--job", job)
    assert code == EXIT_FAIL
    assert got["job_id"] == job and got["status"] == "failed" and got["test_day"] == "2026-11-14"
    by = {s["source"]: s for s in got["sources"]}
    assert by["ga4"]["status"] == "ok" and by["ga4"]["failure"] is None
    assert by["search_console"]["failure"] == ("search_console agent_error at the pull (the agent driving Chrome): "
                                               "the page would not load")
    assert by["google_ads"]["failure"] == "google_ads agent_error at exporting the report table campaigns: no export"


def test_each_source_names_the_adapter_that_pulled_it(ws, capsys):
    job = _job(ws, "ok", kind="weekly", recs=[("google_ads", "ok", {"adapter": "api"}), ("ga4", "ok", {})])
    code, got = _show(capsys, "--job", job)
    by = {s["source"]: s for s in got["sources"]}
    assert by["google_ads"]["adapter"] == "api" and by["ga4"]["adapter"] == "browser"
    cli.main(["runs", "show", "--workspace", "fx", "--job", job], keychain=FakeKeychain())
    text = capsys.readouterr().out.splitlines()
    assert "  google_ads ok (api)" in text and "  ga4 ok (browser)" in text


def test_a_clean_weekly_job_exits_ok(ws, capsys):
    job = _job(ws, "ok", kind="weekly", recs=[("ga4", "ok", {})])
    code, got = _show(capsys, "--job", job)
    assert code == EXIT_OK and got["test_day"] is None


def test_latest_picks_the_newest_job_test_or_not(ws, capsys):
    _job(ws, "ok", kind="weekly", recs=[("ga4", "ok", {})])
    later = _job(ws.with_test("2026-11-15"), "partial", kind="test", recs=[("ga4", "error", {"cls": "agent_error"})])
    out = json.loads(next((ws.with_test("2026-11-15").path("data", "outcomes")).glob("*.json")).read_text())
    out["started"] = "2026-11-15T14:00:00Z"
    outcome.write(ws.with_test("2026-11-15").path("data", "outcomes"), out)
    code, got = _show(capsys, "--job", "latest")
    assert got["job_id"] == later


def test_an_unknown_job_could_not_run(ws, capsys):
    code = cli.main(["runs", "show", "--workspace", "fx", "--job", "20261114T000000Z-test-ffff"],
                    keychain=FakeKeychain())
    assert code == EXIT_COULD_NOT_RUN


def test_a_job_id_is_never_a_path(ws, capsys):
    code = cli.main(["runs", "show", "--workspace", "fx", "--job", "../../etc"], keychain=FakeKeychain())
    assert code == EXIT_COULD_NOT_RUN
