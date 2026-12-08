"""Stage D, `mseo runs summary` (section 9): scores the trial (4 test runs) and a calendar month (every weekly slot
plus the monthly draft) against the operator's success rule. Only failures the system could have fixed count."""

import datetime as dt
import json
from zoneinfo import ZoneInfo

import pytest

from mseo import cli, runs_cli, workspace
from mseo.run import outcome, record
from mseo.runner import schedule
from tests.conftest import FX
from tests.fakes import FakeKeychain
from tests.test_export_pull import W44

TZ = ZoneInfo(FX["timezone"])
SINCE = "2026-11-13"
TRIAL_DAYS = ["2026-11-13", "2026-11-14", "2026-11-15", "2026-11-17"]


@pytest.fixture
def ws(root):
    return workspace.open("fx", keychain=FakeKeychain())


def _out(ws, folder, *, kind, started, status="ok", sources=None, scheduled_for=None, run_ids=(), **extra):
    out = outcome.build(job_id=outcome.new_job_id(kind=kind, now=started), workspace=ws.slug, status=status,
                        scheduled_for=scheduled_for, started=started, finished=started, run_ids=list(run_ids),
                        identity_check={}, identity_shared=False, usage=None, error=None, sources=sources, **extra)
    outcome.write(folder, out, ws=ws)
    return out


def _test_out(ws, day, **kw):
    started = dt.datetime.combine(dt.date.fromisoformat(day), dt.time(6, 0), tzinfo=TZ)
    return _out(ws, ws.with_test(day).path("data", "outcomes"), kind="test", started=started, **kw)


def _summary(ws, capsys, *argv):
    code = cli.main(["runs", "summary", "--workspace", "fx", *argv, "--json"], keychain=FakeKeychain())
    return code, json.loads(capsys.readouterr().out)


def _trial(ws, capsys):
    return _summary(ws, capsys, "--phase", "trial", "--since", SINCE)


# ------------------------------------------------------------------ trial

def test_four_clean_test_runs_pass_the_trial(ws, capsys):
    for day in TRIAL_DAYS:
        _test_out(ws, day)
    code, got = _trial(ws, capsys)
    assert (code, got["verdict"]) == (0, "pass")
    assert len(got["jobs"]) == 4 and all(j["status"] == "ok" and j["problems"] == [] for j in got["jobs"])


def test_failures_a_person_must_fix_do_not_fail_the_trial(ws, capsys):
    for day in TRIAL_DAYS[:3]:
        _test_out(ws, day)
    _test_out(ws, TRIAL_DAYS[3], status="failed", sources={"business_profile": "login_expired"})
    code, got = _trial(ws, capsys)
    assert (code, got["verdict"]) == (0, "pass")
    assert got["jobs"][-1]["problems"] == [{"source": "business_profile", "class": "login_expired",
                                            "fixed_by": "person"}]


def test_a_failure_the_system_could_have_fixed_fails_the_trial(ws, capsys):
    for day in TRIAL_DAYS[:3]:
        _test_out(ws, day)
    _test_out(ws, TRIAL_DAYS[3], status="partial", sources={"ga4": "page_changed"})
    code, got = _trial(ws, capsys)
    assert (code, got["verdict"]) == (1, "fail")
    assert got["system_failures"] == 1


def test_fewer_than_four_test_runs_cannot_decide(ws, capsys):
    for day in TRIAL_DAYS[:3]:
        _test_out(ws, day)
    code, got = _trial(ws, capsys)
    assert (code, got["verdict"]) == (3, "undecided")


def test_the_trial_counts_only_test_runs_since_the_start_day(ws, capsys):
    _test_out(ws, "2026-11-12", status="partial", sources={"ga4": "page_changed"})  # before --since
    for day in TRIAL_DAYS[:3]:
        _test_out(ws, day)
    _out(ws, ws.path("data", "outcomes"), kind="weekly", started=dt.datetime(2026, 11, 16, 6, tzinfo=TZ))
    code, got = _trial(ws, capsys)
    assert code == 3 and len(got["jobs"]) == 3


# ------------------------------------------------------------------ month

def _slots(ws, month):
    first = dt.datetime.strptime(month, "%Y-%m").replace(tzinfo=TZ)
    nxt = (first + dt.timedelta(days=32)).replace(day=1)
    return schedule.slots_between(ws, first, nxt)


def _weekly(ws, slot, **kw):
    kw.setdefault("scheduled_for", slot)
    return _out(ws, ws.path("data", "outcomes"), kind="weekly", started=slot + dt.timedelta(minutes=1), **kw)


def _monthly(ws, month, status="ok", todo=0):
    started = dt.datetime.strptime(month, "%Y-%m").replace(tzinfo=TZ) + dt.timedelta(days=40)
    return _out(ws, ws.path("data", "outcomes"), kind="monthly", started=started, status=status, month=month,
                todo=todo)


def _month(ws, capsys, month):
    return _summary(ws, capsys, "--phase", "month", "--month", month)


def test_a_clean_month_passes(ws, capsys):
    for slot in _slots(ws, "2026-12"):
        _weekly(ws, slot)
    _monthly(ws, "2026-12")
    code, got = _month(ws, capsys, "2026-12")
    assert (code, got["verdict"]) == (0, "pass")
    assert [j["kind"] for j in got["jobs"]] == ["weekly"] * 4 + ["monthly"]


def test_a_month_whose_only_failures_are_person_fixed_passes(ws, capsys):
    slots = _slots(ws, "2026-12")
    _weekly(ws, slots[0], status="partial", sources={"business_profile": "no_access"})
    _weekly(ws, slots[1], status="failed", sources={"business_profile": "login_expired"})
    for slot in slots[2:]:
        _weekly(ws, slot)
    _monthly(ws, "2026-12", status="partial")
    code, got = _month(ws, capsys, "2026-12")
    assert (code, got["verdict"]) == (0, "pass")


def test_a_page_changed_fails_the_month(ws, capsys):
    slots = _slots(ws, "2026-12")
    _weekly(ws, slots[0], status="partial", sources={"ga4": "page_changed"})
    for slot in slots[1:]:
        _weekly(ws, slot)
    _monthly(ws, "2026-12")
    code, got = _month(ws, capsys, "2026-12")
    assert (code, got["verdict"]) == (1, "fail")


def test_a_five_slot_month_missing_one_weekly_outcome_fails_as_not_run(ws, capsys):
    slots = _slots(ws, "2026-11")
    assert len(slots) == 5
    for slot in slots[:4]:
        _weekly(ws, slot)
    _monthly(ws, "2026-11")
    code, got = _month(ws, capsys, "2026-11")
    assert (code, got["verdict"]) == (1, "fail")
    missing = got["jobs"][4]
    assert missing["job_id"] is None and missing["status"] == "not_run"
    assert missing["problems"] == [{"source": "_job", "class": "not_run", "fixed_by": "system"}]


def test_a_partial_monthly_outcome_with_open_todo_notes_passes(ws, capsys):
    for slot in _slots(ws, "2026-12"):
        _weekly(ws, slot)
    _monthly(ws, "2026-12", status="partial", todo=3)
    code, got = _month(ws, capsys, "2026-12")
    assert (code, got["verdict"]) == (0, "pass")
    assert got["jobs"][-1]["todo"] == 3


def test_a_failed_monthly_outcome_fails_the_month(ws, capsys):
    for slot in _slots(ws, "2026-12"):
        _weekly(ws, slot)
    _monthly(ws, "2026-12", status="failed")
    code, got = _month(ws, capsys, "2026-12")
    assert (code, got["verdict"]) == (1, "fail")
    assert got["jobs"][-1]["problems"][0]["fixed_by"] == "system"


def test_a_month_without_its_monthly_outcome_cannot_decide(ws, capsys):
    for slot in _slots(ws, "2026-12"):
        _weekly(ws, slot)
    _monthly(ws, "2026-11")  # another month's draft does not count
    code, got = _month(ws, capsys, "2026-12")
    assert (code, got["verdict"]) == (3, "undecided")


@pytest.mark.parametrize("after,code", [(dt.timedelta(hours=3), 0), (dt.timedelta(hours=13), 1)])
def test_a_hand_started_rerun_within_12_hours_stands_in_for_its_slot(ws, capsys, after, code):
    slots = _slots(ws, "2026-12")
    _out(ws, ws.path("data", "outcomes"), kind="weekly", started=slots[0] + after)  # scheduled_for None
    for slot in slots[1:]:
        _weekly(ws, slot)
    _monthly(ws, "2026-12")
    assert _month(ws, capsys, "2026-12")[0] == code


def _old_record(ws, source, status, cls=None):
    started = dt.datetime(2026, 12, 7, 14, tzinfo=dt.timezone.utc)
    run_id = record.new_run_id(source, now=started)
    rec = record.build(run_id=run_id, workspace=ws.slug, source=source, adapter="export", identity=None, period=W44,
                       account_id_expected="x", account_id_seen=None, seen_via="none", status=status,
                       complete={"value": status == "ok", "reason": None if status == "ok" else status}, files=[],
                       started=started, finished=started, error=None if status == "ok" else status,
                       **({"failure_class": cls} if cls else {}))
    record.write(ws.path("data", "runs", run_id), rec)
    return run_id


@pytest.mark.parametrize("status,cls,code", [("layout_changed", None, 1), ("no_access", "no_access", 0)])
def test_an_older_outcome_without_sources_is_scored_from_its_records(ws, capsys, status, cls, code):
    slots = _slots(ws, "2026-12")
    ok = _old_record(ws, "search_console", "ok")
    bad = _old_record(ws, "ga4", status, cls)
    _weekly(ws, slots[0], status="partial", run_ids=[ok, bad])
    for slot in slots[1:]:
        _weekly(ws, slot)
    _monthly(ws, "2026-12")
    got_code, got = _month(ws, capsys, "2026-12")
    assert got_code == code
    assert got["jobs"][0]["problems"] == [{"source": "ga4", "class": cls or "agent_error",
                                           "fixed_by": "person" if cls else "system"}]


def test_an_older_wrapper_outcome_is_scored_from_its_status(ws):
    started = dt.datetime(2026, 12, 7, 14, tzinfo=dt.timezone.utc)
    for status, cls in (("killed", "killed"), ("not_run", "not_run"), ("failed", "child_crashed")):
        out = _out(ws, ws.path("data", "outcomes"), kind="weekly", started=started, status=status)
        assert runs_cli.outcome_classes(ws, out) == {"_job": cls}


# ------------------------------------------------------------------ the command line

@pytest.mark.parametrize("argv", [["--phase", "trial"], ["--phase", "month"], ["--phase", "month", "--month", "Dec"],
                                  ["--phase", "trial", "--since", "13 Nov"], ["--since", SINCE]])
def test_incomplete_or_bad_arguments_are_usage_errors(ws, argv):
    assert cli.main(["runs", "summary", "--workspace", "fx", *argv], keychain=FakeKeychain()) == 3


def test_the_text_output_names_each_problem_and_the_verdict(ws, capsys):
    for day in TRIAL_DAYS[:3]:
        _test_out(ws, day)
    _test_out(ws, TRIAL_DAYS[3], status="partial", sources={"ga4": "page_changed"})
    assert cli.main(["runs", "summary", "--workspace", "fx", "--phase", "trial", "--since", SINCE],
                    keychain=FakeKeychain()) == 1
    text = capsys.readouterr().out
    assert "ga4: page_changed (fixed by the system)" in text
    assert text.strip().splitlines()[-1].startswith("fail:")


@pytest.mark.parametrize("cls,who", [("page_changed", "system"), ("login_expired", "person"),
                                     (runs_cli.MONTHLY_FAILED, "system"), ("not_a_known_class", "system")])
def test_who_fixes_a_class_and_unknown_classes_count_against(cls, who):
    assert runs_cli.fixed_by(cls) == who


def test_a_report_that_was_already_there_leaves_the_month_undecided(ws, capsys):
    """Pentest info 8: data/reports is agent-writable, so a planted report must not score as the system's draft."""
    from mseo.runner import monthly
    for slot in _slots(ws, "2026-12"):
        _weekly(ws, slot)
    started = dt.datetime(2027, 1, 5, 7, tzinfo=TZ)
    out = outcome.build(job_id=outcome.new_job_id(kind="monthly", now=started), workspace=ws.slug, status="partial",
                        scheduled_for=None, started=started, finished=started, run_ids=[], identity_check={},
                        identity_shared=False, usage=None, error=monthly.ALREADY_THERE, month="2026-12", todo=0)
    outcome.write(ws.path("data", "outcomes"), out)
    code, got = _month(ws, capsys, "2026-12")
    assert got["verdict"] == "undecided" and code == 3
    assert got["jobs"][-1]["problems"] == [{"source": "_job", "class": "draft_not_written", "fixed_by": "person"}]


def _already(ws, month, day):
    from mseo.runner import monthly
    started = dt.datetime(2027, 1, day, 7, tzinfo=TZ)
    out = outcome.build(job_id=outcome.new_job_id(kind="monthly", now=started), workspace=ws.slug, status="partial",
                        scheduled_for=None, started=started, finished=started, run_ids=[], identity_check={},
                        identity_shared=False, usage=None, error=monthly.ALREADY_THERE, month=month, todo=0)
    outcome.write(ws.path("data", "outcomes"), out)


def test_weekly_system_failures_still_fail_a_month_whose_report_was_already_there(ws, capsys):
    slots = _slots(ws, "2026-12")
    _weekly(ws, slots[0], status="partial", sources={"ga4": "page_changed"})
    for slot in slots[1:]:
        _weekly(ws, slot)
    _already(ws, "2026-12", 5)
    code, got = _month(ws, capsys, "2026-12")
    assert (code, got["verdict"]) == (1, "fail")


def test_a_rerun_that_finds_the_system_s_own_draft_keeps_the_month_passing(ws, capsys):
    for slot in _slots(ws, "2026-12"):
        _weekly(ws, slot)
    _monthly(ws, "2026-12")  # the system's draft (day 40 after the 1st = Jan 9)
    _already(ws, "2026-12", 12)  # a later manual rerun finds it in place
    code, got = _month(ws, capsys, "2026-12")
    assert (code, got["verdict"]) == (0, "pass")
