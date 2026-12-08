"""Stage D, the monthly job (section 7): `run_monthly` writes the previous month's draft once, without a person
starting it, and its own outcome; a do-nothing firing writes nothing."""

import datetime as dt
import json

import pytest

from mseo import cli, report, workspace
from mseo.run import outcome, record
from mseo.runner import monthly
from tests.conftest import FX, edit_config
from tests.fakes import FakeKeychain
from tests.test_report_monthly import _fill, _log
from tests.test_week import ADS, GA4, SC_DATES
from tests.test_week import _run as _record

MONTH = "2026-10"
SITE = FX["business"]["site"]
EARLY = dt.datetime(2026, 11, 5, 15, 0, tzinfo=dt.timezone.utc)  # Nov 5 in the customer's zone
DAY_15 = dt.datetime(2026, 11, 15, 15, 0, tzinfo=dt.timezone.utc)  # 07:00 on Nov 15 in Los Angeles
METRIC_SOURCES = ("search_console", "ga4", "google_ads")


def _only_metric_sources(c):
    for source in ("business_profile", "open_seo"):
        c["accounts"][source]["enabled"] = False


@pytest.fixture
def ws(root, tmp_path, monkeypatch):
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "state"))
    edit_config(root, "fx", _only_metric_sources)
    return workspace.open("fx", keychain=FakeKeychain())


class Alerts:
    def __init__(self, error=None):
        self.error, self.calls = error, []

    def __call__(self, ws, out):
        self.calls.append(out)
        return self.error


FILES = {"search_console": {"dates.csv": (list(SC_DATES[0]), SC_DATES)}, "ga4": {"traffic.csv": (list(GA4[0]), GA4)},
         "google_ads": {"campaigns.csv": (list(ADS[0]), ADS)}}
W45 = "2026-W45"  # Nov 2-8: fresh on Nov 15 (cutoff Nov 7); October's last week (W44) ends Nov 1, stale by then


def fresh(ws, srcs=METRIC_SOURCES, *, week=W45, status="ok", minute=500):
    """A record per source for `week`, as the weekly job lands after the month ends, so the freshness gate passes on
    day 15 (section 6)."""
    period = record.week_period(week, FX["timezone"])
    for i, s in enumerate(srcs):
        _record(ws, s, status, FILES[s] if status == "ok" else {}, period=period, minute=minute + i)


def _one_gap(root):
    """The metric sources plus business_profile (optional, never pulled): every draft is partial, never stale."""
    edit_config(root, "fx", lambda c: c["accounts"]["business_profile"].update(enabled=True))
    return workspace.open("fx", keychain=FakeKeychain())


def _run(ws, now=EARLY, month=MONTH, alert=None):
    return monthly.run_monthly(ws, month=month, now=now, alert=alert or Alerts())


def _outcomes(ws):
    folder = ws.path("data", "outcomes")
    return sorted(folder.glob("*.json")) if folder.is_dir() else []


def _todo_lines(ws):
    text = ws.path("data", "reports", f"{MONTH}.md").read_text()
    return sum(1 for line in text.splitlines() if report.TODO in line)


def test_every_week_present_writes_the_draft_and_an_ok_outcome(ws):
    _fill(ws, MONTH)
    alerts = Alerts()
    out = _run(ws, alert=alerts)
    assert out["status"] == "ok" and outcome.job_of(out) == "monthly" and out["error"] is None
    assert (out["month"], out["run_ids"], out["identity_check"], out["identity_shared"], out["usage"]) == (
        MONTH, [], {}, False, None)
    assert out["scheduled_for"] is None
    assert ws.path("data", "reports", f"{MONTH}.md").is_file()
    assert out["todo"] == _todo_lines(ws) > 0  # a skeleton draft: the TODO: notes are a person's step
    assert outcome.load(ws.path("data", "outcomes", f"{out['job_id']}.json")) == out
    assert alerts.calls == []


def test_a_source_not_available_in_one_week_is_partial(root, tmp_path, monkeypatch):
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "state"))
    ws = workspace.open("fx", keychain=FakeKeychain())  # business_profile and open_seo enabled, never pulled
    _fill(ws, MONTH)
    out = _run(ws)
    assert out["status"] == "partial"
    assert "business_profile not available in 2026-W40" in out["error"]
    assert ws.path("data", "reports", f"{MONTH}.md").is_file()


def test_wording_problems_still_write_the_draft_and_make_it_partial(ws, root):
    _fill(ws, MONTH)
    edit_config(root, "fx", lambda c: c["content"]["wording"]["never"].append(r"\bbargain repairs\b"))
    ws = workspace.open("fx", keychain=FakeKeychain())
    _log(ws, articles=[{"type": "article", "slug": "bargain", "title": "Bargain repairs this autumn",
                        "date": "2026-10-20", "status": "published", "url": f"{SITE}/bargain/"}])
    out = _run(ws)
    assert out["status"] == "partial" and "'Bargain repairs' is banned wording" in out["error"]
    assert "Bargain repairs" in ws.path("data", "reports", f"{MONTH}.md").read_text()


def test_a_missing_week_before_day_15_does_nothing(ws):
    weeks = report.weeks_of_month(MONTH)
    _fill(ws, MONTH, skip={weeks[-1]})
    assert _run(ws) is None
    late_14th = dt.datetime(2026, 11, 15, 7, 30, tzinfo=dt.timezone.utc)  # still Nov 14 in Los Angeles
    assert _run(ws, now=late_14th) is None
    assert _outcomes(ws) == [] and not ws.path("data", "reports", f"{MONTH}.md").exists()


def test_a_missing_week_on_day_15_writes_the_draft_as_partial(ws):
    weeks = report.weeks_of_month(MONTH)
    _fill(ws, MONTH, skip={weeks[-1]})
    fresh(ws)
    out = _run(ws, now=DAY_15)
    assert out["status"] == "partial" and f"no week file for {weeks[-1]}" in out["error"]
    assert ws.path("data", "reports", f"{MONTH}.md").is_file()


def test_no_week_file_on_day_15_is_failed_and_writes_no_report(ws):
    fresh(ws)
    alerts = Alerts()
    out = _run(ws, now=DAY_15, alert=alerts)
    assert out["status"] == "failed" and out["todo"] == 0 and "no week file touches" in out["error"]
    assert not ws.path("data", "reports", f"{MONTH}.md").exists()
    assert [a["status"] for a in alerts.calls] == ["failed"]
    assert len(_outcomes(ws)) == 1


def test_a_failed_month_is_tried_again_the_next_day(ws):
    fresh(ws)
    assert _run(ws, now=DAY_15)["status"] == "failed"
    _fill(ws, MONTH)
    assert _run(ws, now=DAY_15 + dt.timedelta(days=1))["status"] == "ok"


@pytest.mark.parametrize("status", ["ok", "partial"])
def test_a_second_run_for_the_same_month_does_nothing(ws, root, status):
    ws = ws if status == "ok" else _one_gap(root)
    _fill(ws, MONTH)
    assert _run(ws)["status"] == status
    assert _run(ws, now=EARLY + dt.timedelta(days=1)) is None
    assert len(_outcomes(ws)) == 1


def test_another_month_s_outcome_does_not_count(ws):
    _fill(ws, "2026-09")  # September's weeks too: a month before the first week file is never drafted
    _fill(ws, MONTH, minute=100)
    fresh(ws)
    first = _run(ws)
    assert _run(ws, month="2026-09", now=DAY_15)["month"] == "2026-09"
    assert first["month"] == MONTH and len(_outcomes(ws)) == 2


def test_send_now_gets_the_outcome_before_it_is_written_and_its_error_is_kept(ws, root):
    ws = _one_gap(root)
    _fill(ws, MONTH)
    seen = []

    def alert(ws_, out):
        seen.append((out["status"], ws.path("data", "outcomes", f"{out['job_id']}.json").exists()))
        return "alert not sent: AlertsNotConfigured"

    out = monthly.run_monthly(ws, month=MONTH, now=EARLY, alert=alert)
    assert seen == [("partial", False)]
    assert out["error"].endswith("; alert not sent: AlertsNotConfigured")
    assert outcome.load(ws.path("data", "outcomes", f"{out['job_id']}.json"))["error"] == out["error"]


def test_the_default_month_is_the_previous_one_in_the_customer_zone(ws):
    _fill(ws, "2026-09")
    halloween_night = dt.datetime(2026, 11, 1, 5, 0, tzinfo=dt.timezone.utc)  # still Oct 31 in Los Angeles
    out = monthly.run_monthly(ws, month=None, now=halloween_night + dt.timedelta(days=15), alert=Alerts())
    assert out["month"] == "2026-10"
    assert monthly.default_month(ws, halloween_night) == "2026-09"


def test_a_malformed_month_raises_before_anything_is_written(ws):
    with pytest.raises(report.ReportError):
        _run(ws, month="2026-13")
    assert _outcomes(ws) == []


# ------------------------------------------------------------------ the CLI

@pytest.mark.parametrize("setup,now,code,status", [
    ("all", EARLY, 0, "ok"),
    ("one_source", EARLY, 1, "partial"),
    ("none", DAY_15, 3, "failed"),
    ("none", EARLY, 0, "nothing_to_do"),
])
def test_run_monthly_exit_codes(ws, root, monkeypatch, capsys, setup, now, code, status):
    if setup == "all":
        _fill(ws, MONTH)
    elif setup == "one_source":
        _fill(_one_gap(root), MONTH)
    monkeypatch.setenv("MSEO_NOW", now.isoformat())
    assert cli.main(["run", "monthly", "--workspace", "fx", "--month", MONTH, "--json"], keychain=FakeKeychain()) == code
    assert json.loads(capsys.readouterr().out)["status"] == status


def test_run_monthly_without_month_uses_the_previous_month(ws, monkeypatch, capsys):
    _fill(ws, MONTH)
    monkeypatch.setenv("MSEO_NOW", EARLY.isoformat())
    assert cli.main(["run", "monthly", "--workspace", "fx"], keychain=FakeKeychain()) == 0
    assert f"{MONTH}" in capsys.readouterr().out
    assert ws.path("data", "reports", f"{MONTH}.md").is_file()


def test_run_monthly_with_a_bad_month_is_a_usage_error(ws):
    assert cli.main(["run", "monthly", "--workspace", "fx", "--month", "October"], keychain=FakeKeychain()) == 3


# ------------------------------------------------------------------ review fixes: a report already there, bad files

def test_a_report_someone_already_wrote_is_not_overwritten(ws):
    _fill(ws, MONTH)
    path = ws.path("data", "reports", f"{MONTH}.md")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# October\n\nWritten by hand.\nTODO: one sentence left\n")
    alerts = Alerts()
    out = _run(ws, alert=alerts)
    assert out["status"] == "partial" and out["error"] == "draft already exists, not overwritten"
    assert out["todo"] == 1
    assert path.read_text() == "# October\n\nWritten by hand.\nTODO: one sentence left\n"
    assert [a["status"] for a in alerts.calls] == ["partial"]
    assert _run(ws, now=EARLY + dt.timedelta(days=1)) is None  # the outcome stops later firings


def test_an_unreadable_outcome_file_is_skipped_and_named(ws, capsys):
    _fill(ws, MONTH)
    folder = ws.path("data", "outcomes")
    folder.mkdir(parents=True)
    (folder / "20261102T150000Z-monthly-dead.json").write_text("{not json")
    out = _run(ws)
    assert out["status"] == "ok"
    assert "20261102T150000Z-monthly-dead.json" in capsys.readouterr().err


def test_a_report_that_cannot_be_written_is_a_failed_outcome_with_an_alert(ws, monkeypatch):
    _fill(ws, MONTH)

    def broken(ws_, month, text):
        raise PermissionError(13, "Permission denied", f"data/reports/{month}.md")

    monkeypatch.setattr(report, "write", broken)
    alerts = Alerts()
    out = _run(ws, alert=alerts)
    assert out["status"] == "failed" and "could not be written" in out["error"] and "Permission denied" in out["error"]
    assert [a["status"] for a in alerts.calls] == ["failed"]
    assert outcome.load(ws.path("data", "outcomes", f"{out['job_id']}.json"))["status"] == "failed"


# ---------------------------------------------------- first customer, 2026-11-15: October was drafted though the pipeline began in W44

def test_a_month_that_began_before_the_first_week_file_is_not_drafted(ws):
    weeks = report.weeks_of_month(MONTH)
    _fill(ws, MONTH, skip=set(weeks[:-1]))  # only the month's last week was ever pulled
    alerts = Alerts()
    assert _run(ws, now=DAY_15, alert=alerts) is None
    assert _outcomes(ws) == [] and alerts.calls == [] and not ws.path("data", "reports", f"{MONTH}.md").exists()


def test_before_start_compares_the_month_s_first_week_with_the_first_week_file(ws):
    weeks = report.weeks_of_month(MONTH)
    assert not report.before_start(ws, MONTH)  # no week file at all: not a start, the job reports it as failed
    _fill(ws, MONTH, skip=set(weeks[:-1]))
    assert report.before_start(ws, MONTH)
    _fill(ws, MONTH, skip=set(weeks[1:]))
    assert not report.before_start(ws, MONTH)


def test_an_unreadable_weeks_folder_skips_nothing(ws, monkeypatch):
    _fill(ws, MONTH, skip=set(report.weeks_of_month(MONTH)[:-1]))

    def refuse(self):
        raise PermissionError("refused")

    monkeypatch.setattr(type(ws.path("data", "weeks")), "iterdir", refuse)
    assert report.first_week(ws) is None and not report.before_start(ws, MONTH)


def test_weeks_before_a_source_was_first_pulled_are_not_gaps(root, tmp_path, monkeypatch):
    """A source added later (its first ok week comes after these) cannot be missing from weeks before it started:
    only the weeks from its start on count. A source never pulled at all is still a gap (the test above)."""
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "state"))
    edit_config(root, "fx", lambda c: c["accounts"]["open_seo"].update(enabled=False))
    ws = workspace.open("fx", keychain=FakeKeychain())
    _fill(ws, MONTH)
    weeks = report.load_weeks(ws, MONTH)
    assert any("business_profile not available" in g for g in monthly.gaps(ws, weeks))  # never pulled: a gap
    later = ws.path("data", "weeks", "2026-W46.json")
    later.write_text(json.dumps({"schema_version": "mseo.week/1", "workspace": "fx", "week": "2026-W46",
                                 "period": {"start": "2026-11-09", "end": "2026-11-15", "tz": FX["timezone"]},
                                 "assembled": "x", "sources": {"business_profile": {"status": "ok", "metrics": {}}}}))
    assert monthly.gaps(ws, weeks) == []
