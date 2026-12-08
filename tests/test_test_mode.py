"""Stage D, test mode (section 8): `ws.with_test(day)` maps data/<d>/... under data/<d>/_test/<day>/, except the
Chrome inbox and the shared files.* paths, and production readers never see what a test run wrote."""

import datetime as dt
import json

import pytest

from mseo import cli, report, watchdog, week, workspace
from mseo.adapters import export
from mseo.run import outcome
from mseo.runner import weekly, wrap
from mseo.workspace import OutsideWorkspace
from tests.conftest import FRAMEWORK, browser_only, edit_config
from tests.fakes import FakeKeychain
from tests.test_export_pull import W44
from tests.test_runner import NO_SEAL_CHECK, NOW, SOURCES, Pulls, ident, rec
from tests.test_runner_wrap import _child, _write_outcome_code

DAY = "2026-11-13"


@pytest.fixture
def ws(root):
    return workspace.open("fx", keychain=FakeKeychain())


# ------------------------------------------------------------------ the workspace view

def test_data_paths_map_under_the_test_day_whichever_way_they_are_joined(ws):
    tws = ws.with_test(DAY)
    want = ws.root / "data" / "runs" / "_test" / DAY
    assert tws.path("data", "runs") == want
    assert tws.path("data/runs") == want
    assert tws.path("data", "runs", "abc", "record.json") == want / "abc" / "record.json"
    assert tws.path("data/outcomes", "x.json") == ws.root / "data" / "outcomes" / "_test" / DAY / "x.json"


def test_the_inbox_and_configured_files_are_not_mapped(ws):
    tws = ws.with_test(DAY)
    assert tws.path("data", "inbox") == ws.path("data", "inbox")
    assert tws.path("data/inbox", "a.csv") == ws.path("data", "inbox", "a.csv")
    assert tws.file("content_log") == ws.file("content_log") == ws.root / "data" / "content_log.json"
    assert tws.path("data") == ws.path("data")
    assert tws.path("RULES.md") == ws.path("RULES.md")


def test_production_paths_are_unchanged_and_the_view_is_a_copy(ws):
    tws = ws.with_test(DAY)
    assert ws.test_day is None and tws.test_day == DAY
    assert ws.path("data", "runs") == ws.root / "data" / "runs"
    assert tws.slug == ws.slug and tws.root == ws.root and tws.config is ws.config and tws.keychain is ws.keychain


@pytest.mark.parametrize("day", ["2026-13-01", "../x", "2026-11-1", "", "2026-11-13/.."])
def test_a_bad_test_day_is_refused(ws, day):
    with pytest.raises(ValueError):
        ws.with_test(day)


def test_the_escape_check_still_applies(ws):
    with pytest.raises(OutsideWorkspace):
        ws.with_test(DAY).path("data", "runs", "..", "..", "..", "..", "..", "etc")


def test_the_template_ignores_test_folders():
    lines = (FRAMEWORK / "workspace-template" / ".gitignore").read_text().splitlines()
    assert "data/**/_test/" in lines


# ------------------------------------------------------------------ the job in test mode

def _test_job(ws, day, **kw):
    pulls = Pulls(ws)
    out = weekly.run_job(ws, week="2026-W44", job_id=outcome.new_job_id(kind="test", now=NOW), now=NOW,
                         pulls=pulls.table(SOURCES), identity_check=ident(), test_day=day,
                         **{**NO_SEAL_CHECK, **kw})
    return out, pulls


@pytest.fixture
def jws(root, tmp_path, monkeypatch):
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    path = root / "fx" / "customer.json"
    cfg = json.loads(path.read_text())
    cfg["budget"] = {"weekly_tokens": 100000}
    path.write_text(json.dumps(browser_only(cfg)))
    return workspace.open("fx", keychain=FakeKeychain())


def test_a_test_job_writes_its_records_and_outcome_under_the_test_day(jws):
    out, _ = _test_job(jws, DAY)
    assert out["status"] == "ok" and "-test-" in out["job_id"] and out["scheduled_for"] is None
    test_out = jws.path("data", "outcomes", "_test", DAY, f"{out['job_id']}.json")
    assert test_out.is_file()
    assert sorted(p.name for p in jws.path("data", "outcomes").iterdir()) == ["_test"]
    for rid in out["run_ids"]:
        assert jws.path("data", "runs", "_test", DAY, rid, "record.json").is_file()
    assert sorted(p.name for p in jws.path("data", "runs").iterdir()) == ["_test"]


def test_two_test_days_do_not_trip_the_duplicate_guard(jws):
    seen = []

    def guarded(day):
        def pull(ws, period, **kw):
            seen.append((day, export.existing(ws, "ga4", W44)))
            return rec(ws, "ga4")
        return pull

    for day in (DAY, "2026-11-14"):
        out = weekly.run_job(jws, week="2026-W44", job_id=outcome.new_job_id(kind="test", now=NOW), now=NOW,
                             pulls={"ga4": guarded(day)}, identity_check=ident(), test_day=day, **NO_SEAL_CHECK)
        assert out["status"] == "ok"
    assert seen == [(DAY, []), ("2026-11-14", [])]


def test_production_readers_never_see_a_test_run(jws):
    out, _ = _test_job(jws, DAY, after=weekly.assemble_and_compare)
    assert jws.with_test(DAY).path("data", "weeks", "2026-W44.json").is_file()
    assert jws.with_test(DAY).path("data", "weeks", "2026-W44.report.md").is_file()
    assert sorted(p.name for p in jws.path("data", "weeks").iterdir()) == ["_test"]
    with pytest.raises(report.ReportError):
        report.build(jws, "2026-11")
    assert week.assemble(jws, "2026-W44")["sources"]["ga4"]["status"] == "not available"
    now = dt.datetime(2026, 11, 13, 16, 0, tzinfo=dt.timezone.utc)
    found = watchdog.scan_workspace(jws, now, scheduled=True)
    assert all(out["job_id"] not in f["detail"] for f in found)


# ------------------------------------------------------------------ the wrapper and the child

def test_the_child_argv_passes_the_test_day(jws):
    argv = wrap.child_argv(jws, job_id="J", week=None, scheduled_for=None, test_day=DAY)
    assert argv[argv.index("--test-day") + 1] == DAY
    assert "--test-day" not in wrap.child_argv(jws, job_id="J", week=None, scheduled_for=None)


def test_the_wrapper_finds_a_test_child_s_outcome_and_writes_no_production_outcome(jws):
    tws = jws.with_test(DAY)
    job = "20261113T140000Z-test-aaaa"
    out = wrap.run_wrapped(tws, job_id=job, argv=_child(_write_outcome_code(tws, job)), timeout_s=30)
    assert out["status"] == "ok" and out["job_id"] == job
    assert not list(jws.path("data", "outcomes").glob("*.json"))
    assert tws.path("data", "outcomes", f"{job}.json").is_file()


def test_the_child_runs_the_job_on_the_test_view(jws, monkeypatch):
    from mseo.runner import child

    seen = {}

    def fake(ws, **kw):
        seen.update(kw)
        return {"job_id": kw["job_id"], "status": "ok"}

    monkeypatch.setattr(weekly, "run_job", fake)
    monkeypatch.chdir(jws.root.parent)
    assert child.main(["--workspace", "fx", "--job-id", "20261113T140000Z-test-aaaa", "--test-day", DAY]) == 0
    assert seen["test_day"] == DAY and seen["scheduled_for"] is None


# ------------------------------------------------------------------ the CLI

def _fake_wrapped(seen):
    def fake(ws, *, job_id, argv, scheduled_for=None, **kw):
        seen.update(ws=ws, job_id=job_id, argv=argv, scheduled_for=scheduled_for)
        return {"status": "ok", "job_id": job_id, "error": None}
    return fake


def test_run_weekly_test_uses_a_test_id_no_slot_and_today_in_the_customer_zone(jws, monkeypatch):
    seen = {}
    monkeypatch.setattr(wrap, "run_wrapped", _fake_wrapped(seen))
    monkeypatch.setenv("MSEO_NOW", "2026-11-14T03:00:00+00:00")  # still Nov 13 in the customer's zone
    assert cli.main(["run", "weekly", "--workspace", "fx", "--test"], keychain=FakeKeychain()) == 0
    assert "-test-" in seen["job_id"] and seen["scheduled_for"] is None
    assert seen["ws"].test_day == DAY
    assert seen["argv"][seen["argv"].index("--test-day") + 1] == DAY


def test_run_weekly_test_after_until_exits_0_and_runs_nothing(jws, monkeypatch, capsys):
    seen = {}
    monkeypatch.setattr(wrap, "run_wrapped", _fake_wrapped(seen))
    monkeypatch.setenv("MSEO_NOW", "2026-11-20T18:00:00+00:00")
    assert cli.main(["run", "weekly", "--workspace", "fx", "--test", "--until", "2026-11-19"],
                    keychain=FakeKeychain()) == 0
    assert seen == {}
    assert "trial is over" in capsys.readouterr().out


def test_run_weekly_test_on_the_until_day_still_runs(jws, monkeypatch):
    seen = {}
    monkeypatch.setattr(wrap, "run_wrapped", _fake_wrapped(seen))
    monkeypatch.setenv("MSEO_NOW", "2026-11-19T18:00:00+00:00")
    assert cli.main(["run", "weekly", "--workspace", "fx", "--test", "--until", "2026-11-19"],
                    keychain=FakeKeychain()) == 0
    assert seen["ws"].test_day == "2026-11-19"


def test_until_needs_test(jws):
    assert cli.main(["run", "weekly", "--workspace", "fx", "--until", "2026-11-19"], keychain=FakeKeychain()) == 3


# ------------------------------------------------------------------ real adapters on the test view (review item 1)

def test_an_already_mapped_path_is_not_mapped_again(ws):
    tws = ws.with_test(DAY)
    mapped = tws.path("data", "runs", "abc")
    assert tws.path(mapped.relative_to(ws.root)) == mapped
    assert tws.path("data", "runs", "_test", DAY, "abc") == mapped
    assert tws.path("data", "runs", "_test", "2026-11-14", "abc") != mapped  # another day's folder is not this view's


def test_ingest_under_a_test_view_lands_in_the_test_run_folder(ws):
    tws = ws.with_test(DAY)
    src = tws.path("data", "inbox", "report.csv")
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text("a,b\n1,2\n")
    run_dir = tws.path("data", "runs", "r1")
    entry = export.ingest(tws, src, run_dir, name="export.csv")
    assert entry["path"] == "export.csv"
    assert (ws.root / "data" / "runs" / "_test" / DAY / "r1" / "export.csv").is_file()
    assert not (ws.root / "data" / "runs" / "_test" / DAY / "data").exists()


def test_ingest_refuses_an_absolute_run_folder_outside_the_workspace(ws, tmp_path):
    src = ws.path("data", "inbox", "report.csv")
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_text("a\n")
    with pytest.raises(OutsideWorkspace):
        export.ingest(ws, src, tmp_path / "elsewhere")


@pytest.fixture
def sealed(root, tmp_path, monkeypatch):
    from mseo import seal

    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "state"))
    edit_config(root, "fx", lambda c: browser_only(c).update(budget={"weekly_tokens": 10_000_000}))
    state = tmp_path / "Local State"
    state.write_text(json.dumps({"profile": {"info_cache": {"Profile 3": {"name": "mseo-fx"}}}}))
    w = workspace.open("fx", keychain=FakeKeychain())
    seal.seal(w, live_test=lambda *_: {"status": "pass", "rows": []},
              pull_test=lambda *_: {"status": "pass", "rows": []}, sync=None, chrome_state=state)
    monkeypatch.setattr("mseo.doctor.today", lambda: dt.date(2026, 11, 9))
    return w


def test_a_test_job_runs_a_real_browser_pull_into_the_test_folders(dormant_browser, sealed, tmp_path):
    from tests.test_browser_pull import SC, Seq, _zip_bytes, sc_snapshot

    runner = Seq({"snapshot-search_console.txt": sc_snapshot(SC), "Performance-search.zip": _zip_bytes(tmp_path)})
    out = weekly.run_job(sealed, week="2026-W44", job_id=outcome.new_job_id(kind="test", now=NOW), now=NOW,
                         runner=runner, pulls={"search_console": weekly.default_pulls()["search_console"]},
                         identity_check=ident(), test_day=DAY, after=weekly.assemble_and_compare,
                         report=lambda *a, **kw: "sent", **NO_SEAL_CHECK)
    assert out["status"] == "ok", out
    tws = sealed.with_test(DAY)
    rid = next(r for r in out["run_ids"])
    names = {p.name for p in tws.path("data", "runs", rid).iterdir()}
    assert {"record.json", "export.zip", "dates.csv"} <= names
    assert tws.path("data", "weeks", "2026-W44.json").is_file()
    assert sorted(p.name for p in sealed.path("data", "runs").iterdir()) == ["_test"]
    assert not list(sealed.root.rglob(f"_test/{DAY}/data"))


def test_a_finished_trial_removes_its_own_launch_agent(jws, monkeypatch, tmp_path):
    from mseo.runner import schedule
    agents = tmp_path / "agents"
    agents.mkdir()
    monkeypatch.setenv("MSEO_LAUNCH_AGENTS", str(agents))
    plist = agents / f"{schedule.label('fx', 'test')}.plist"
    plist.write_text("<plist/>")
    calls = []
    monkeypatch.setattr(schedule, "launchctl", lambda *a: calls.append(a) or 0)
    monkeypatch.setattr(wrap, "run_wrapped", _fake_wrapped({}))
    monkeypatch.setenv("MSEO_NOW", "2026-11-20T18:00:00+00:00")
    assert cli.main(["run", "weekly", "--workspace", "fx", "--test", "--until", "2026-11-19"],
                    keychain=FakeKeychain()) == 0
    assert not plist.exists() and calls and calls[0][0] == "bootout"
