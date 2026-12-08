"""`mseo runs summary --phase gate --since D` (design api-first-automation CUJ 5, item 18): scores the production
weekly and monthly outcomes started on or after D with the success rule (`fixed_by`). pass: at least 2 weekly and 1
monthly outcome and none has a problem the system could have fixed; fail: any has one (a browser fallback counts);
undecided otherwise. Exit 0 pass, 1 fail, 3 undecided."""

import datetime as dt
import json
from zoneinfo import ZoneInfo

import pytest

from mseo import cli, runs_cli, workspace
from mseo.run import classes, outcome, record
from mseo.runner import monthly
from tests.conftest import FX
from tests.fakes import FakeKeychain
from tests.test_export_pull import W44
from tests.test_runs_summary import _out, _summary, _test_out

TZ = ZoneInfo(FX["timezone"])
SINCE = "2026-11-16"
MONDAYS = [dt.datetime(2026, 11, 16, 6, 0, tzinfo=TZ), dt.datetime(2026, 11, 23, 6, 0, tzinfo=TZ)]
MONTHLY_AT = dt.datetime(2026, 12, 2, 7, 0, tzinfo=TZ)


NOW = dt.datetime(2026, 12, 10, tzinfo=dt.timezone.utc)  # after every outcome these tests write


@pytest.fixture
def ws(root):
    return workspace.open("fx", keychain=FakeKeychain())


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    """The gate refuses outcomes dated after now (pentest F6); these tests score outcomes up to 2026-12-03."""
    monkeypatch.setattr(runs_cli, "_now", lambda: NOW)


def _folder(ws):
    return ws.path("data", "outcomes")


def _weekly(ws, started, *, run_ids=None, status="ok", scheduled_for="same", **kw):
    """A weekly outcome. With no run_ids it names one clean API record written by its own job, as a real weekly
    job does: the gate counts only outcomes whose records exist and belong to the job (pentest F6)."""
    job_id = outcome.new_job_id(kind="weekly", now=started)
    if run_ids is None:
        run_ids = [_record(ws, "search_console", started=started, job_id=job_id)]
    out = outcome.build(job_id=job_id, workspace=ws.slug, status=status,
                        scheduled_for=started if scheduled_for == "same" else scheduled_for, started=started,
                        finished=started, run_ids=list(run_ids), identity_check={}, identity_shared=False, usage=None,
                        error=None, **kw)
    outcome.write(_folder(ws), out, ws=ws)
    return out


def _monthly(ws, started=MONTHLY_AT, status="ok", **kw):
    return _out(ws, _folder(ws), kind="monthly", started=started, status=status, month="2026-11", todo=0, **kw)


def _gate(ws, capsys, since=SINCE):
    return _summary(ws, capsys, "--phase", "gate", "--since", since)


def _record(ws, source, *, cls=None, fallback_reason=None, adapter="api", started=None, job_id=None, slug=None):
    started = started or dt.datetime(2026, 11, 16, 14, tzinfo=dt.timezone.utc)
    run_id = record.new_run_id(source, now=started)
    rec = record.build(run_id=run_id, job_id=job_id, workspace=slug or ws.slug, source=source, adapter=adapter,
                       identity=None, period=W44,
                       account_id_expected="x", account_id_seen="x", seen_via="api:searchconsole", status="ok",
                       complete={"value": True, "reason": None}, files=[], started=started, finished=started,
                       failure_class=cls, fallback_reason=fallback_reason)
    record.write(ws.path("data", "runs", run_id), rec, ws=ws)
    return run_id


def test_two_clean_weekly_runs_and_a_clean_monthly_pass(ws, capsys):
    for m in MONDAYS:
        _weekly(ws, m, sources={})
    _monthly(ws)
    code, got = _gate(ws, capsys)
    assert (code, got["verdict"], got["phase"]) == (0, "pass", "gate")
    assert [j["kind"] for j in got["jobs"]] == ["weekly", "weekly", "monthly"]
    assert got["system_failures"] == 0 and got["needed"] == {"weekly": 2, "monthly": 1}


def test_too_few_outcomes_are_undecided(ws, capsys):
    _weekly(ws, MONDAYS[0], sources={})
    _monthly(ws)
    code, got = _gate(ws, capsys)
    assert (code, got["verdict"]) == (3, "undecided")
    for m in MONDAYS:
        _weekly(ws, m + dt.timedelta(hours=1), sources={})
    assert _gate(ws, capsys)[1]["verdict"] == "pass"


def test_no_monthly_yet_is_undecided(ws, capsys):
    for m in MONDAYS:
        _weekly(ws, m, sources={})
    assert _gate(ws, capsys)[0] == 3


def test_a_system_fixed_problem_fails_the_gate_even_before_enough_runs(ws, capsys):
    _weekly(ws, MONDAYS[0], status="partial", sources={"ga4": "page_changed"})
    code, got = _gate(ws, capsys)
    assert (code, got["verdict"], got["system_failures"]) == (1, "fail", 1)


def test_a_browser_fallback_fails_the_gate(ws, capsys):
    _weekly(ws, MONDAYS[0], sources={"ga4": "fallback_used"})
    _weekly(ws, MONDAYS[1], sources={})
    _monthly(ws)
    code, got = _gate(ws, capsys)
    assert (code, got["verdict"]) == (1, "fail")
    assert got["jobs"][0]["problems"] == [{"source": "ga4", "class": "fallback_used", "fixed_by": classes.SYSTEM}]


@pytest.mark.parametrize("kw", [{"cls": "fallback_used", "fallback_reason": "quota", "adapter": "browser"},
                                {"fallback_reason": "api_disabled", "adapter": "browser"}])
def test_a_fallback_only_its_run_record_shows_still_fails_the_gate(ws, capsys, kw):
    rid = _record(ws, "search_console", **kw)
    _weekly(ws, MONDAYS[0], sources={}, run_ids=[rid])
    _weekly(ws, MONDAYS[1], sources={})
    _monthly(ws)
    code, got = _gate(ws, capsys)
    assert (code, got["verdict"]) == (1, "fail")
    assert {"source": "search_console", "class": "fallback_used", "fixed_by": classes.SYSTEM} in got["jobs"][0]["problems"]


def test_an_api_record_with_no_fallback_is_clean(ws, capsys):
    rid = _record(ws, "search_console")
    _weekly(ws, MONDAYS[0], sources={}, run_ids=[rid])
    _weekly(ws, MONDAYS[1], sources={})
    _monthly(ws)
    assert _gate(ws, capsys)[1]["verdict"] == "pass"


def test_a_person_fixed_problem_does_not_fail_the_gate(ws, capsys):
    _weekly(ws, MONDAYS[0], status="refused", sources={classes.JOB_KEY: "precheck_failed"},
            job_detail={"source": "ga4", "detail": "token revoked"})
    _weekly(ws, MONDAYS[1], sources={})
    _monthly(ws)
    code, got = _gate(ws, capsys)
    assert (code, got["verdict"]) == (0, "pass")


def test_a_stale_monthly_fails_the_gate_even_if_a_later_one_wrote_the_draft(ws, capsys):
    for m in MONDAYS:
        _weekly(ws, m, sources={})
    _monthly(ws, status="failed", sources={classes.JOB_KEY: "stale_required"},
             job_detail={"source": "ga4", "detail": "newest ok data ends 2026-11-01"})
    _monthly(ws, started=MONTHLY_AT + dt.timedelta(days=1))
    code, got = _gate(ws, capsys)
    assert (code, got["verdict"]) == (1, "fail")
    assert got["jobs"][2]["problems"][0]["class"] == "stale_required"


def test_a_failed_monthly_with_no_class_is_the_system_s(ws, capsys):
    for m in MONDAYS:
        _weekly(ws, m, sources={})
    _monthly(ws, status="failed")
    assert _gate(ws, capsys)[1]["jobs"][2]["problems"] == [
        {"source": classes.JOB_KEY, "class": runs_cli.MONTHLY_FAILED, "fixed_by": classes.SYSTEM}]


def test_a_report_already_there_is_a_person_s_step(ws, capsys):
    for m in MONDAYS:
        _weekly(ws, m, sources={})
    out = _monthly(ws, status="partial")
    path = _folder(ws) / f"{out['job_id']}.json"
    data = json.loads(path.read_text())
    data["error"] = monthly.ALREADY_THERE
    path.write_text(json.dumps(data))
    code, got = _gate(ws, capsys)
    assert got["jobs"][2]["problems"][0]["fixed_by"] == classes.PERSON and code == 0


def test_outcomes_before_since_and_test_outcomes_are_not_scored(ws, capsys):
    _weekly(ws, dt.datetime(2026, 11, 9, 6, 0, tzinfo=TZ), status="partial", sources={"ga4": "page_changed"})
    _weekly(ws, dt.datetime(2026, 11, 16, 7, 59, tzinfo=dt.timezone.utc), status="partial",
            sources={"ga4": "page_changed"})  # still Nov 15 in Los Angeles
    _test_out(ws, "2026-11-17", status="partial", sources={"ga4": "page_changed"})
    for m in MONDAYS:
        _weekly(ws, m, sources={})
    _monthly(ws)
    code, got = _gate(ws, capsys)
    assert (code, got["verdict"], len(got["jobs"])) == (0, "pass", 3)


def test_gate_needs_since(ws, capsys):
    assert cli.main(["runs", "summary", "--workspace", "fx", "--phase", "gate"], keychain=FakeKeychain()) == 3
    assert "--since" in capsys.readouterr().err


def test_the_text_output_names_the_verdict_and_what_is_needed(ws, capsys):
    _weekly(ws, MONDAYS[0], sources={})
    assert cli.main(["runs", "summary", "--workspace", "fx", "--phase", "gate", "--since", SINCE],
                    keychain=FakeKeychain()) == 3
    out = capsys.readouterr().out
    assert "undecided" in out and "2 weekly" in out and "1 monthly" in out


@pytest.mark.parametrize("damage", ["missing", "unreadable"])
def test_an_unreadable_run_record_is_a_data_problem_not_exit_2(ws, capsys, damage):
    """Review 2026-11-26 Low: the gate keeps scoring. The record cannot show whether the source fell back, so it is
    counted as a system-fixed data problem (`record_unreadable`) on its source, and the gate fails."""
    rid = _record(ws, "search_console")
    path = ws.path("data", "runs", rid, record.RECORD_FILE)
    if damage == "missing":
        path.unlink()
    else:
        path.write_text("{not json")
    _weekly(ws, MONDAYS[0], run_ids=[rid])  # no `sources`: scored from its records, as a clean weekly outcome is
    _weekly(ws, MONDAYS[1], sources={}, run_ids=[rid])
    _monthly(ws)
    code, got = _gate(ws, capsys)
    assert (code, got["verdict"]) == (1, "fail")
    for job in got["jobs"][:2]:
        assert {"source": "search_console", "class": runs_cli.RECORD_UNREADABLE,
                "fixed_by": classes.SYSTEM} in job["problems"]
    assert len(got["jobs"]) == 3


# ------------------------------------------------------------------ pentest 2026-11-26 F6: forged outcomes

def _classes(job):
    return {p["class"] for p in job["problems"] if p["fixed_by"] == classes.SYSTEM}


def test_a_weekly_outcome_that_names_no_run_record_fails_the_gate(ws, capsys):
    _weekly(ws, MONDAYS[0], sources={}, run_ids=[])
    _weekly(ws, MONDAYS[1], sources={})
    _monthly(ws)
    code, got = _gate(ws, capsys)
    assert (code, got["verdict"]) == (1, "fail")
    assert _classes(got["jobs"][0]) == {runs_cli.NO_RUN_RECORDS}
    assert got["jobs"][0]["problems"][0]["detail"]


@pytest.mark.parametrize("kind", ["weekly", "monthly"])
def test_an_outcome_dated_after_now_fails_the_gate(ws, capsys, monkeypatch, kind):
    monkeypatch.setattr(runs_cli, "_now", lambda: dt.datetime(2026, 11, 26, 12, tzinfo=dt.timezone.utc))
    later = dt.datetime(2026, 11, 26, 12, 30, tzinfo=dt.timezone.utc)
    _weekly(ws, MONDAYS[0], sources={})
    _weekly(ws, MONDAYS[1], sources={})
    _weekly(ws, later, sources={}) if kind == "weekly" else _monthly(ws, started=later)
    if kind == "weekly":
        _monthly(ws, started=dt.datetime(2026, 11, 25, 7, tzinfo=TZ))
    code, got = _gate(ws, capsys)
    assert (code, got["verdict"]) == (1, "fail")
    future = [j for j in got["jobs"] if runs_cli.IN_FUTURE in _classes(j)]
    assert [j["started"] for j in future] == ["2026-11-26T12:30:00Z"]


def test_a_few_minutes_of_clock_skew_is_allowed(ws, capsys, monkeypatch):
    now = dt.datetime(2026, 12, 2, 15, 0, tzinfo=dt.timezone.utc)  # MONTHLY_AT is 15:00 UTC
    monkeypatch.setattr(runs_cli, "_now", lambda: now - dt.timedelta(minutes=2))
    for m in MONDAYS:
        _weekly(ws, m, sources={})
    _monthly(ws)
    assert _gate(ws, capsys)[1]["verdict"] == "pass"


def test_the_pentest_forgery_fails_the_gate(ws, capsys, monkeypatch):
    """Three valid outcome files with run_ids [] (two weekly, one monthly, status ok), one dated after today, scored
    since 2026-11-01: exit 0 before the fix."""
    monkeypatch.setattr(runs_cli, "_now", lambda: dt.datetime(2026, 11, 26, 18, tzinfo=dt.timezone.utc))
    for day, kind in (("20", "weekly"), ("27", "weekly"), ("04", "monthly")):
        month = 12 if day == "04" else 11
        started = dt.datetime(2026, month, int(day), 17, tzinfo=dt.timezone.utc)
        out = outcome.build(job_id=outcome.new_job_id(kind=kind, now=started), workspace="fx", status="ok",
                            scheduled_for=None, started=started, finished=started, run_ids=[], identity_check={},
                            identity_shared=False, usage=None, error=None)
        outcome.write(_folder(ws), out)
    code, got = _gate(ws, capsys, since="2026-11-01")
    assert (code, got["verdict"]) == (1, "fail")
    assert got["system_failures"] >= 3
    assert runs_cli.NO_RUN_RECORDS in _classes(got["jobs"][0])
    assert {runs_cli.IN_FUTURE} <= _classes(got["jobs"][1]) and {runs_cli.IN_FUTURE} <= _classes(got["jobs"][2])


def test_a_record_of_another_job_and_day_fails_the_gate(ws, capsys):
    """A run id copied from an older job does not prove this job pulled anything."""
    old = _record(ws, "search_console", started=dt.datetime(2026, 11, 9, 14, tzinfo=dt.timezone.utc),
                  job_id="20261109T140000Z-weekly-0a0a")
    _weekly(ws, MONDAYS[0], sources={}, run_ids=[old])
    _weekly(ws, MONDAYS[1], sources={})
    _monthly(ws)
    code, got = _gate(ws, capsys)
    assert (code, got["verdict"]) == (1, "fail")
    assert _classes(got["jobs"][0]) == {runs_cli.NOT_THIS_JOB}


def test_a_hand_pull_earlier_the_same_day_belongs_to_the_job(ws, capsys):
    """weekly.run_job reuses a pull landed earlier on the job's local day (week.assemble's rule): that is the job's."""
    earlier = _record(ws, "search_console", started=dt.datetime(2026, 11, 16, 9, tzinfo=dt.timezone.utc))
    _weekly(ws, MONDAYS[0], sources={}, run_ids=[earlier])  # 01:00 in Los Angeles, the job's day
    _weekly(ws, MONDAYS[1], sources={})
    _monthly(ws)
    assert _gate(ws, capsys)[1]["verdict"] == "pass"


def test_a_record_of_another_workspace_fails_the_gate(ws, capsys):
    foreign = _record(ws, "search_console", started=MONDAYS[0], slug="fy")
    _weekly(ws, MONDAYS[0], sources={}, run_ids=[foreign])
    _weekly(ws, MONDAYS[1], sources={})
    _monthly(ws)
    code, got = _gate(ws, capsys)
    assert (code, got["verdict"]) == (1, "fail")
    assert _classes(got["jobs"][0]) == {runs_cli.RECORD_UNREADABLE}


@pytest.mark.parametrize("rid", ["../../customer", "20261116T140000Z-ga4-aaaa/../x", "20261116T140000Z-ga4-aaaa\n"])
def test_a_run_id_that_is_not_a_run_id_is_unreadable_not_a_crash(ws, capsys, rid):
    _weekly(ws, MONDAYS[0], sources={}, run_ids=[rid])
    _weekly(ws, MONDAYS[1], sources={})
    _monthly(ws)
    code, got = _gate(ws, capsys)
    assert (code, got["verdict"]) == (1, "fail")
    assert _classes(got["jobs"][0]) == {runs_cli.RECORD_UNREADABLE}


def test_the_text_output_gives_the_reason(ws, capsys):
    _weekly(ws, MONDAYS[0], sources={}, run_ids=[])
    assert cli.main(["runs", "summary", "--workspace", "fx", "--phase", "gate", "--since", SINCE],
                    keychain=FakeKeychain()) == 1
    out = capsys.readouterr().out
    assert runs_cli.NO_RUN_RECORDS in out and "names no run record" in out


def test_a_refused_job_that_pulled_nothing_keeps_the_person_fixed_rule(ws, capsys):
    """A run-start check that fails refuses the job before any pull, so its outcome names no run record; that is
    still a person's step, as before the evidence checks."""
    _weekly(ws, MONDAYS[0], status="refused", sources={classes.JOB_KEY: "precheck_failed"}, run_ids=[],
            job_detail={"source": "ga4", "detail": "token revoked"})
    _weekly(ws, MONDAYS[1], sources={})
    _monthly(ws)
    code, got = _gate(ws, capsys)
    assert (code, got["verdict"]) == (0, "pass")
