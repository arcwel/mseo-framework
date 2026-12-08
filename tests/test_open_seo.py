"""M2 step 9: Open-SEO through its own free CLI (`openseo-client`), with the project checked before data (D1)."""

import datetime as dt
import json
import subprocess

import pytest

from mseo import workspace
from mseo.adapters import open_seo
from mseo.run import record
from tests.conftest import FX
from tests.fakes import FakeKeychain
from tests.test_export_pull import W44

PROJECT = FX["accounts"]["open_seo"]["id"]
FOREIGN = "9e9e9e9e-aaaa-4bbb-8ccc-ddddeeeeffff"
NAME = "Fx Synthetic Shop"
NOW = dt.datetime(2026, 11, 9, 14, 0, tzinfo=dt.timezone.utc)
ROWS = [{"keyword": "synthetic repair", "position": 4, "previousPosition": 6, "url": "https://fx.test/a",
         "hasLocalPack": True, "mapPackPosition": 2, "mapsPosition": 1},
        {"keyword": "synthetic paint", "position": None, "previousPosition": 12, "url": None, "hasLocalPack": False}]


def listing(*projects):
    return {"projects": [{"id": i, "name": n, "domain": None, "locationCode": 2840, "languageCode": "en"}
                         for i, n in projects]}


def status(name=NAME, checked="2026-11-03T04:15:02.608Z", error=None, rows=ROWS):
    return {"project": name, "runStatus": "completed", "checkedAt": checked, "runError": error, "rows": rows}


class FakeCli:
    def __init__(self, listed=None, stat=None, code=0, fresh=None, run_code=0):
        self.listed = listed if listed is not None else listing((PROJECT, NAME), (FOREIGN, "Other Co"))
        self.stat = stat if stat is not None else status()
        self.code, self.fresh, self.run_code = code, fresh, run_code
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        if "--run" in argv:  # a live check: afterwards `track status` shows the fresh one
            if self.run_code == 0 and self.fresh is not None:
                self.stat = self.fresh
            return subprocess.CompletedProcess(argv, self.run_code, "{}", "already running" if self.run_code else "")
        out = self.listed if argv[1] == "list" else self.stat
        return subprocess.CompletedProcess(argv, self.code, json.dumps(out), "boom" if self.code else "")


@pytest.fixture
def ws(root):
    return workspace.open("fx", keychain=FakeKeychain())


def _pull(ws, cli, **kw):
    return open_seo.pull(ws, W44, runner=cli, now=NOW, **kw)


def test_ok_pull_writes_rankings_and_checks_the_project(ws):
    cli = FakeCli()
    code, rec, _ = _pull(ws, cli)
    assert code == 0 and rec["status"] == "ok" and rec["adapter"] == "api"
    assert rec["seen_via"] == "api:project" and rec["account_id_seen"] == PROJECT
    assert rec["identity"] is None and rec["complete"] == {"value": True, "reason": None}
    assert [c[1:3] for c in cli.calls] == [["list", "--json"], ["track", "status"]]
    assert PROJECT in cli.calls[1]
    run = ws.path("data", "runs", rec["run_id"])
    assert [f["path"] for f in rec["files"]] == ["rankings.csv"]
    text = (run / "rankings.csv").read_text()
    assert text.splitlines()[0] == "keyword,position,previous,url,local_pack,map_pack,maps,as_of,maps_as_of"
    assert "synthetic repair,4,6" in text
    assert record.load(run / "record.json")["status"] == "ok"


def test_no_foreign_project_is_stored(ws):
    code, rec, _ = _pull(ws, FakeCli())
    run = ws.path("data", "runs", rec["run_id"])
    blob = json.dumps(rec) + "".join(p.read_text() for p in run.iterdir())
    assert FOREIGN not in blob and "Other Co" not in blob


def test_project_not_listed_is_wrong_account(ws):
    code, rec, _ = _pull(ws, FakeCli(listed=listing((FOREIGN, "Other Co"))))
    assert code == 1 and rec["status"] == "wrong_account" and rec["files"] == []
    assert rec["failure_class"] == "config_mismatch"
    assert FOREIGN not in json.dumps(rec)


def test_status_for_another_project_name_is_wrong_account(ws):
    code, rec, _ = _pull(ws, FakeCli(stat=status(name="Other Co")))
    assert rec["status"] == "wrong_account" and rec["files"] == [] and rec["failure_class"] == "config_mismatch"


def test_two_projects_with_the_same_name_is_a_config_mismatch(ws):
    code, rec, _ = _pull(ws, FakeCli(listed=listing((PROJECT, NAME), (FOREIGN, NAME))))
    assert rec["status"] == "wrong_account" and rec["files"] == [] and rec["failure_class"] == "config_mismatch"
    assert "share this project's name" in rec["error"]


def test_a_check_from_before_the_week_ended_runs_a_new_one_and_uses_it(ws):
    cli = FakeCli(stat=status(checked="2026-10-01T00:00:00Z"), fresh=status(checked="2026-11-02T06:00:00Z"))
    code, rec, _ = _pull(ws, cli)
    assert [c[1:4] for c in cli.calls] == [["list", "--json"], ["track", "status", PROJECT],
                                          ["track", PROJECT, "--run"], ["track", "status", PROJECT]]
    assert rec["status"] == "ok" and rec["complete"] == {"value": True, "reason": None}
    assert "2026-11-02" in ws.path("data", "runs", rec["run_id"], "rankings.csv").read_text()


def test_a_check_on_or_after_the_week_s_last_day_is_not_rerun(ws):
    cli = FakeCli(stat=status(checked="2026-11-01T23:00:00Z"))
    _pull(ws, cli)
    assert not any("--run" in c for c in cli.calls)


def test_a_new_check_that_cannot_run_leaves_the_old_one_incomplete_with_both_reasons(ws):
    code, rec, _ = _pull(ws, FakeCli(stat=status(checked="2026-10-01T00:00:00Z"), run_code=1))
    assert rec["status"] == "ok" and rec["complete"]["value"] is False
    reason = rec["complete"]["reason"]
    assert "2026-10-01" in reason and "before 2026-11-01" in reason and "already running" in reason


def test_partial_rank_check_is_ok_but_incomplete(ws):
    code, rec, _ = _pull(ws, FakeCli(stat=status(error="Checked 12 of 15 keyword(s): UPSTREAM_UNAVAILABLE")))
    assert rec["status"] == "ok" and rec["complete"] == {"value": False, "reason": "3 of 15 keywords not checked"}


def test_no_rows_is_empty(ws):
    code, rec, _ = _pull(ws, FakeCli(stat=status(rows=[])))
    assert code == 0 and rec["status"] == "empty" and "failure_class" not in rec


def test_cli_failure_is_an_error(ws):
    code, rec, _ = _pull(ws, FakeCli(code=2))
    assert code == 1 and rec["status"] == "error" and "boom" in rec["error"] and rec["failure_class"] == "agent_error"


def test_missing_cli_is_an_error(ws, monkeypatch):
    def gone(argv, **kw):
        raise FileNotFoundError(argv[0])

    code, rec, _ = _pull(ws, gone)
    assert rec["status"] == "error" and "openseo-client" in rec["error"]


def test_duplicate_period_exits_2_unless_forced(ws):
    _pull(ws, FakeCli())
    assert _pull(ws, FakeCli())[0] == 2
    assert _pull(ws, FakeCli(), force=True)[0] == 0


def test_cli_pull_runs_open_seo_without_a_file(ws, monkeypatch):
    from mseo import cli

    monkeypatch.setattr(open_seo, "DEFAULT_RUNNER", FakeCli())
    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    assert cli.main(["pull", "--workspace", "fx", "--source", "open_seo", "--week", "2026-W44"],
                    keychain=FakeKeychain()) == 0


def test_map_pack_and_maps_places_are_kept(ws):
    stat = dict(status(), mapsCheckedAt="2026-11-08T05:10:42.625Z")
    code, rec, _ = _pull(ws, FakeCli(stat=stat))
    lines = (ws.path("data", "runs", rec["run_id"]) / "rankings.csv").read_text().splitlines()
    assert lines[1].endswith(",True,2,1,2026-11-03,2026-11-08")
    assert lines[2].endswith(",False,,,2026-11-03,2026-11-08")


def test_a_live_check_that_leaves_the_old_date_is_still_incomplete(ws):
    old = status(checked="2026-10-28T00:00:00Z")  # 4 days before the week's end: inside the old 8-day window
    code, rec, _ = _pull(ws, FakeCli(stat=old, fresh=old))
    assert rec["complete"] == {"value": False, "reason": "the last rank check was 2026-10-28, before 2026-11-01"}


def test_a_retry_run_s_shortfall_is_counted_against_every_tracked_keyword(ws):
    # the latest run is the retry of the keywords the main check missed: its "2 of 4" is not the week's count
    rows = [{"keyword": f"kw {i}", "position": i} for i in range(21)]
    error = 'Checked 2 of 4 keyword(s). Not checked: "kw 3", "kw 7".'
    code, rec, _ = _pull(ws, FakeCli(stat=status(error=error, rows=rows)))
    assert rec["status"] == "ok" and rec["complete"] == {"value": False,
                                                         "reason": "2 of 21 keywords not checked: kw 3, kw 7"}


# ------------------------------------------------------------------ audit 2026-11-22 M4: mseo's own cap on paid checks

def _stale():
    """A client whose paid check never produces a fresh status: every pull would start another one."""
    return FakeCli(stat=status(checked="2026-10-01T00:00:00Z"))


def test_a_workspace_starts_at_most_two_paid_checks_a_week(ws, monkeypatch):
    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    runs = []
    for _ in range(4):
        cli = _stale()
        code, rec, _ = _pull(ws, cli, force=True)
        runs.append(sum("--run" in c for c in cli.calls))
    assert runs == [1, 1, 0, 0]
    assert "weekly cap" in rec["complete"]["reason"] and rec["complete"]["value"] is False
    monkeypatch.setenv("MSEO_TODAY", "2026-11-16")  # the next week starts a new count
    cli = _stale()
    _pull(ws, cli, force=True)
    assert sum("--run" in c for c in cli.calls) == 1


def test_the_cap_is_per_workspace_and_kept_outside_the_workspace(ws, root, monkeypatch):
    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    for _ in range(2):
        _pull(ws, _stale(), force=True)
    assert open_seo.paid_checks_this_week("fx") == 2 and open_seo.paid_checks_this_week("fy") == 0
    assert root not in open_seo.paid_checks_file().parents  # an agent in the workspace cannot reset the count


def test_a_count_that_cannot_be_read_stops_paid_checks(ws, monkeypatch):
    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    open_seo.paid_checks_file().parent.mkdir(parents=True, exist_ok=True)
    open_seo.paid_checks_file().write_text("{not json")
    cli = _stale()
    code, rec, _ = _pull(ws, cli)
    assert not any("--run" in c for c in cli.calls) and "could not be read" in rec["complete"]["reason"]


# ------------------------------------------------------------------ review: the count is read and written under a lock

def test_two_jobs_claiming_at_once_do_not_lose_a_count(ws, monkeypatch):
    """fx's job reads the count, fy's job claims and writes, then fx's job writes what it read: without a lock fy's
    claim is gone and fy may start a third paid check."""
    import threading

    from mseo import fsutil

    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    real, fx_is_writing, fy_done = fsutil.write_json_atomic, threading.Event(), threading.Event()

    def slow_first_write(path, data, **kw):
        if threading.current_thread().name == "fx-job":
            fx_is_writing.set()
            fy_done.wait(timeout=1.0)  # hold the read-modify-write open while fy's job tries to claim
        return real(path, data, **kw)

    monkeypatch.setattr(fsutil, "write_json_atomic", slow_first_write)

    def fy_job():
        fx_is_writing.wait(timeout=5.0)
        open_seo._claim_paid_check("fy")
        fy_done.set()

    jobs = [threading.Thread(target=open_seo._claim_paid_check, args=("fx",), name="fx-job"),
            threading.Thread(target=fy_job, name="fy-job")]
    for job in jobs:
        job.start()
    for job in jobs:
        job.join(timeout=10.0)
    assert (open_seo.paid_checks_this_week("fx"), open_seo.paid_checks_this_week("fy")) == (1, 1)


def test_a_count_that_stays_locked_stops_the_paid_check(ws, monkeypatch):
    from mseo.runner import lock

    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    monkeypatch.setattr(open_seo, "PAID_LOCK_WAIT_S", 0.2)
    with lock.paid_checks_lock(wait_s=0) as held:
        assert held
        cli = _stale()
        code, rec, _ = _pull(ws, cli)
    assert not any("--run" in c for c in cli.calls) and "locked" in rec["complete"]["reason"]


class Hangs(FakeCli):
    """A CLI whose first `times` calls matching `verb` time out (the 2026-12-07 06:00 job met one)."""

    def __init__(self, verb, times, **kw):
        super().__init__(**kw)
        self.verb, self.left, self.hung = verb, times, 0

    def __call__(self, argv, **kw):
        if self.verb in argv and self.left:
            self.left -= 1
            self.hung += 1
            raise subprocess.TimeoutExpired(argv, 180)
        return super().__call__(argv, **kw)


@pytest.mark.parametrize("verb", ["list", "status"])
def test_a_free_call_that_times_out_once_is_tried_again(ws, verb):
    cli = Hangs(verb, 1)
    code, rec, _ = _pull(ws, cli)
    assert (code, rec["status"], cli.hung) == (0, "ok", 1)


@pytest.mark.parametrize("verb", ["list", "status"])
def test_a_free_call_that_keeps_timing_out_is_an_error_not_a_crash(ws, verb):
    cli = Hangs(verb, 9)
    code, rec, _ = _pull(ws, cli)
    assert (rec["status"], cli.hung) == ("error", 2)
    assert "timed out after 180 s" in rec["error"]


def test_a_paid_check_that_times_out_is_never_started_twice(ws):
    cli = Hangs("--run", 9, stat=status(checked="2026-10-20T04:15:02.608Z"))
    _, rec, _ = _pull(ws, cli)
    assert (rec["status"], rec["complete"]["value"], cli.hung) == ("ok", False, 1)
    assert "timed out" in rec["complete"]["reason"]
