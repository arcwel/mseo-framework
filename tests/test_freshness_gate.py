"""Design api-first-automation §6 (weekly job) and item 13: before the after step, every required source must have an
ok or empty record among this job's run_ids (a record an earlier run that day landed, and this job reused, counts).
If one does not, the job ends refused with stale_required and no week is written. A required source first pulled
inside its freshness window is exempt, as in the watchdog and the monthly job: it has not had a full cycle yet."""

import datetime as dt

import pytest

from mseo import watchdog, workspace
from mseo.run import outcome, record
from mseo.runner import weekly
from tests.conftest import browser_only, edit_config
from tests.fakes import FakeKeychain
from tests.test_runner import NO_SEAL_CHECK, NOW, Pulls, ident, rec

SOURCES = ["search_console", "ga4", "google_ads", "business_profile", "open_seo"]
W42 = {"start": "2026-10-12", "end": "2026-10-18", "tz": "America/Los_Angeles"}  # ends before 2026-11-09 - 8 days


@pytest.fixture
def ws(root, monkeypatch, tmp_path):
    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "state"))
    edit_config(root, "fx", lambda c: browser_only(c).update(budget={"weekly_tokens": 10_000}))
    return workspace.open("fx", keychain=FakeKeychain())


def old_ok(ws, source):
    """An ok record for an old week, pulled weeks ago: the source is not new, so it is not exempt."""
    started = dt.datetime(2026, 10, 20, 14, 0, tzinfo=dt.timezone.utc)
    run_id = record.new_run_id(source, now=started)
    r = record.build(run_id=run_id, workspace=ws.slug, source=source, adapter="export", identity=None, period=W42,
                     account_id_expected="x", account_id_seen="x", seen_via="none", status="ok",
                     complete={"value": True, "reason": None}, files=[], started=started, finished=started)
    record.write(ws.path("data", "runs", run_id), r)


class After:
    def __init__(self):
        self.calls = []

    def __call__(self, ws, week, *, job_id):
        self.calls.append(week)


def job(ws, pulls, after):
    return weekly.run_job(ws, week="2026-W44", job_id=outcome.new_job_id(now=NOW), now=NOW,
                          pulls=pulls.table(SOURCES), identity_check=ident(), after=after,
                          api_check=lambda ws: [], **NO_SEAL_CHECK)


def test_a_required_source_without_an_ok_record_refuses_the_job_and_writes_no_week(ws):
    old_ok(ws, "ga4")
    after = After()
    out = job(ws, Pulls(ws, {"ga4": "page_changed"}), after)
    assert out["status"] == "refused"
    assert out["sources"]["_job"] == "stale_required" and out["sources"]["ga4"] == "page_changed"
    assert out["job_detail"]["source"] == "ga4" and "2026-10-18" in out["job_detail"]["detail"]
    assert "ga4" in out["error"] and "no week" in out["error"]
    assert after.calls == []


def test_every_required_source_ok_runs_the_after_step(ws):
    for s in ("search_console", "ga4", "google_ads"):
        old_ok(ws, s)
    after = After()
    out = job(ws, Pulls(ws), after)
    assert out["status"] == "ok" and after.calls == ["2026-W44"]


def test_an_empty_record_counts_as_pulled(ws):
    old_ok(ws, "search_console")
    after = After()
    out = job(ws, Pulls(ws, {"search_console": "empty"}), after)
    assert out["status"] == "ok" and after.calls == ["2026-W44"]


def test_a_record_an_earlier_run_that_day_landed_counts(ws, monkeypatch):
    from mseo import week

    old_ok(ws, "google_ads")
    _, earlier, _ = rec(ws, "google_ads")  # pulled earlier today, ok and complete: this job reuses it
    monkeypatch.setattr(week, "pulled_today", lambda ws, s, period, day: earlier["run_id"] if s == "google_ads" else None)
    p, after = Pulls(ws), After()
    out = job(ws, p, after)
    assert "google_ads" not in [c[0] for c in p.calls]
    assert out["status"] == "ok" and after.calls == ["2026-W44"]


def test_a_required_source_first_pulled_inside_its_window_is_exempt(ws):
    after = After()
    out = job(ws, Pulls(ws, {"search_console": "page_changed"}), after)  # no earlier record: a new source
    assert out["status"] == "partial" and "_job" not in out["sources"]
    assert after.calls == ["2026-W44"]


def test_an_optional_source_that_fails_never_trips_the_gate(ws):
    old_ok(ws, "business_profile")
    after = After()
    out = job(ws, Pulls(ws, {"business_profile": "page_changed"}), after)
    assert out["status"] == "partial" and out["sources"] == {"business_profile": "page_changed"}
    assert after.calls == ["2026-W44"]


def test_a_disabled_required_source_is_not_gated(root, ws):
    edit_config(root, "fx", lambda c: c["accounts"]["ga4"].update(enabled=False))
    ws = workspace.open("fx", keychain=FakeKeychain())
    after = After()
    out = job(ws, Pulls(ws), after)
    assert out["status"] == "ok" and after.calls == ["2026-W44"]


def test_job_detail_names_the_newest_ok_date(ws):
    """Review 2026-11-26 Medium 9: the alert reads `newest 2026-10-18`, not `newest none`."""

    old_ok(ws, "ga4")
    out = job(ws, Pulls(ws, {"ga4": "page_changed"}), After())
    assert out["job_detail"]["newest"] == "2026-10-18" and "relogin" not in out["job_detail"]
    assert "(newest 2026-10-18)" in watchdog.job_fix_text(ws, "stale_required", out["job_detail"])
