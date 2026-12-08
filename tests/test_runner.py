"""M2 step 11 (build plan A3): locks, the weekly job, the budget and the outcome record (D1, Runner)."""

import datetime as dt
import json
import os
import subprocess
import sys
import time

import pytest

from mseo import workspace
from mseo.run import classes, outcome, record
from mseo.runner import lock, weekly
from tests.conftest import browser_only
from tests.fake_agent import FakeRunner
from tests.fakes import FakeKeychain
from tests.test_export_pull import W44

NOW = dt.datetime(2026, 11, 9, 14, 0, tzinfo=dt.timezone.utc)


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "state"))
    return tmp_path / "state"


@pytest.fixture
def ws(root, state, monkeypatch):
    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    path = root / "fx" / "customer.json"
    cfg = json.loads(path.read_text())
    cfg["budget"] = {"weekly_tokens": 1000}
    path.write_text(json.dumps(browser_only(cfg)))
    return workspace.open("fx", keychain=FakeKeychain())


# ------------------------------------------------------------------ locks

def test_workspace_lock_is_exclusive_and_names_the_holder(state):
    with lock.workspace_lock("fx") as held:
        assert held
        assert (state / "locks" / "ws-fx.lock").read_text().strip() == str(os.getpid())
        holder = subprocess.run([sys.executable, "-c", "from mseo.runner import lock\n"
                                 "import sys\nwith lock.workspace_lock('fx') as h: sys.exit(0 if h else 9)"],
                                env=os.environ, capture_output=True)
        assert holder.returncode == 9
    with lock.workspace_lock("fx") as again:
        assert again


def test_browser_lock_waits_then_gives_up(state):
    code = ("from mseo.runner import lock\nimport time\n"
            "with lock.browser_lock(wait_s=0) as h:\n    print('held', flush=True)\n    time.sleep(3)")
    child = subprocess.Popen([sys.executable, "-c", code], env=os.environ, stdout=subprocess.PIPE, text=True)
    assert child.stdout.readline().strip() == "held"
    t = time.monotonic()
    with lock.browser_lock(wait_s=0.5, poll_s=0.1) as h:
        assert not h and time.monotonic() - t >= 0.5
        assert lock.holder("browser") == child.pid
    child.wait()
    with lock.browser_lock(wait_s=0.5) as h:
        assert h


# ------------------------------------------------------------------ the weekly job

def rec(ws, source, status="ok", tokens=100, cls=None, job_id=None):
    """A record as an adapter writes it: `status` may be a class name, written with its record status."""
    if status in classes.CLASSES:
        cls, status = status, classes.RECORD_STATUS[status]
    cls = cls or classes.classify("pull", status)
    run_id = record.new_run_id(source, now=NOW)
    r = record.build(run_id=run_id, job_id=job_id, workspace=ws.slug, source=source, adapter="export", identity=None,
                     period=W44,
                     account_id_expected="x", account_id_seen="x" if status == "ok" else None, seen_via="none",
                     status=status, complete={"value": status == "ok", "reason": None if status == "ok" else status},
                     files=[], started=NOW, finished=NOW, error=None if status in ("ok", "empty") else status,
                     usage={"tokens_in": tokens, "tokens_out": 0, "cache_read": 0, "cache_write": 0, "turns": 1,
                            "minutes": 0.1, "model": "test"}, failure_class=cls)
    record.write(ws.path("data", "runs", run_id), r)
    return 0 if status in ("ok", "empty") else 1, r, status


class Pulls:
    def __init__(self, ws, statuses=None, tokens=100):
        self.ws, self.statuses, self.tokens, self.calls = ws, statuses or {}, tokens, []

    def __call__(self, source):
        def pull(ws, period, **kw):
            self.calls.append((source, kw.get("signed_in"), kw.get("job_id")))
            self.forced = getattr(self, "forced", []) + [kw.get("force")]
            return rec(ws, source, self.statuses.get(source, "ok"), self.tokens, job_id=kw.get("job_id"))
        return pull

    def table(self, sources):
        return {s: self(s) for s in sources}


def ident(status="ok", results=None):
    def check(ws, **kw):
        res = results or {s: "ok" for s in kw["sources"]}
        return {"status": status, "run_id": None, "results": res, "details": {}, "sign_in": "ok"}
    return check


SOURCES = ["search_console", "ga4", "google_ads", "open_seo"]


# The jobs below run on an unsealed fixture with a fake identity check, so the seal pre-check is a no-op here; the
# tests under "the seal pre-check" use the real one.
NO_SEAL_CHECK = {"seal_check": lambda ws, scope: [], "migrate": lambda ws: False}


def _job(ws, pulls, **kw):
    kw.setdefault("identity_check", ident())
    kw.setdefault("api_check", lambda ws: [])  # the run-start API checks pass (tests/test_weekly_precheck.py has them)
    # the report email goes (a failed one is report_email_failed: tests/test_loud_failures.py); report=None for the
    # watchdog's real sender
    kw.setdefault("report", lambda *a, **k: "sent")
    kw = {**NO_SEAL_CHECK, **kw}
    return weekly.run_job(ws, week="2026-W44", job_id=outcome.new_job_id(now=NOW), now=NOW,
                          pulls=pulls.table(SOURCES), **kw)


def test_all_ok_writes_an_ok_outcome_in_the_fixed_order(ws):
    p = Pulls(ws)
    out = _job(ws, p)
    assert out["status"] == "ok" and len(out["run_ids"]) == 4
    assert [c[0] for c in p.calls] == ["search_console", "ga4", "google_ads", "open_seo"]
    assert all(c[2] == out["job_id"] for c in p.calls)
    assert out["usage"]["tokens_in"] == 400
    saved = outcome.load(ws.path("data", "outcomes", f"{out['job_id']}.json"))
    assert saved == out


def test_one_failure_is_partial_and_the_rest_still_run(ws):
    p = Pulls(ws, statuses={"ga4": "layout_changed"})
    out = _job(ws, p)
    assert out["status"] == "partial" and len(p.calls) == 4


def test_refused_identity_check_runs_no_pulls(ws):
    p = Pulls(ws)
    out = _job(ws, p, identity_check=ident("refused", {"search_console": "foreign"}))
    assert out["status"] == "refused" and p.calls == []
    assert out["identity_check"] == {"search_console": "foreign"}
    assert out["sources"] == {s: "identity_mismatch" for s in SOURCES}  # a fake without classes still refuses


def test_budget_spent_marks_the_rest_budget_exceeded(ws):
    p = Pulls(ws, tokens=600)
    out = _job(ws, p)
    assert [c[0] for c in p.calls] == ["search_console", "ga4"]
    assert out["status"] == "partial"
    recs = [record.load(ws.path("data", "runs", r, "record.json")) for r in out["run_ids"]]
    assert [r["status"] for r in recs] == ["ok", "ok", "budget_exceeded", "budget_exceeded"]
    assert [r.get("failure_class") for r in recs] == [None, None, "budget_exceeded", "budget_exceeded"]
    assert recs[-1]["identity"] is None and recs[-2]["identity"] == ws.config["identity"]["email"]  # open_seo is API
    assert out["sources"] == {"google_ads": "budget_exceeded", "open_seo": "budget_exceeded"}


def test_missing_budget_fails_the_job(ws):
    path = ws.path("customer.json")
    cfg = json.loads(path.read_text())
    cfg.pop("budget")
    path.write_text(json.dumps(cfg))
    w = workspace.open("fx", keychain=FakeKeychain())
    p = Pulls(w)
    out = _job(w, p)
    assert out["status"] == "failed" and "budget" in out["error"] and p.calls == []


def test_sources_checked_by_hand_sign_in_themselves(ws):
    p = Pulls(ws)
    _job(ws, p, identity_check=ident(results={"search_console": "ok", "ga4": "ok", "google_ads": "ok",
                                              "open_seo": "manual"}))
    assert {c[0]: c[1] for c in p.calls} == {"search_console": True, "ga4": True, "google_ads": True,
                                             "open_seo": False}


def test_browser_lock_held_is_not_run(ws, state):
    code = ("from mseo.runner import lock\nimport time\n"
            "with lock.browser_lock(wait_s=0) as h:\n    print('held', flush=True)\n    time.sleep(3)")
    child = subprocess.Popen([sys.executable, "-c", code], env=os.environ, stdout=subprocess.PIPE, text=True)
    child.stdout.readline()
    p = Pulls(ws)
    out = _job(ws, p, browser_wait_s=0.3)
    child.wait()
    assert out["status"] == "not_run" and str(child.pid) in out["error"] and p.calls == []


def test_every_job_pulls_every_source_fresh(ws):
    p = Pulls(ws)
    _job(ws, p)
    assert p.forced == [True] * 4


def test_a_rerun_the_same_day_pulls_only_the_sources_still_missing(ws, monkeypatch):
    """Asked 2026-11-16: a re-run that day keeps the sources an earlier run already landed and pulls the rest."""
    from mseo import week

    landed = {"search_console": "20261109T130000Z-search_console-aaaa", "google_ads": "20261109T130500Z-google_ads-bbbb"}
    monkeypatch.setattr(week, "pulled_today", lambda ws, source, period, day: landed.get(source))
    monkeypatch.setattr(weekly, "_landed", lambda ws, run_id: True)
    p = Pulls(ws)
    out = _job(ws, p)
    assert [c[0] for c in p.calls] == ["ga4", "open_seo"]
    assert out["status"] == "ok" and set(landed.values()) <= set(out["run_ids"])


def test_a_rerun_after_every_source_landed_pulls_nothing_and_is_ok(ws, monkeypatch):
    from mseo import week

    monkeypatch.setattr(week, "pulled_today", lambda ws, source, period, day: f"20261109T130000Z-{source}-aaaa")
    monkeypatch.setattr(weekly, "_landed", lambda ws, run_id: True)

    def no_browser_check(ws, **kw):  # review 2026-11-16: an empty list must not sign in for every source
        raise AssertionError("the identity check ran with nothing to pull")

    p = Pulls(ws)
    out = _job(ws, p, identity_check=no_browser_check)
    assert p.calls == [] and out["status"] == "ok" and len(out["run_ids"]) == 4


@pytest.mark.parametrize("complete,cls,kept", [({"value": True, "reason": None}, None, True),
                                               ({"value": False, "reason": "within reporting lag"}, None, True),
                                               ({"value": False, "reason": "2 of 21 keywords not checked"}, None, False),
                                               ({"value": True, "reason": None}, "degraded", False)])
def test_only_a_good_pull_of_the_day_is_kept_by_a_rerun(ws, complete, cls, kept):
    """Review 2026-11-16: an incomplete or degraded pull that day is pulled again, not kept."""
    _, r, _ = rec(ws, "ga4")
    r = {**{k: v for k, v in r.items() if k != "failure_class"}, "complete": complete,
         **({"failure_class": cls} if cls else {})}
    record.write(ws.path("data", "runs", r["run_id"]), r)
    assert weekly._landed(ws, r["run_id"]) is kept


def test_a_pull_that_returns_no_record_is_not_ok(ws):
    p = Pulls(ws)

    def nothing(ws, period, **kw):
        return 2, None, "already recorded"

    pulls = p.table(SOURCES)
    pulls["ga4"] = nothing
    out = weekly.run_job(ws, week="2026-W44", job_id=outcome.new_job_id(now=NOW), now=NOW, pulls=pulls,
                         identity_check=ident(), **NO_SEAL_CHECK)
    assert out["status"] == "partial" and out["sources"] == {"ga4": "agent_error"}


def test_the_report_never_shows_an_earlier_job_s_pull(ws):
    rec(ws, "ga4", "ok", job_id="20261101T000000Z-weekly-0a10")  # last week's job got ga4
    out = _job(ws, Pulls(ws, statuses={"ga4": "layout_changed"}), after=weekly.assemble_and_compare)
    data = json.loads(ws.path("data", "weeks", "2026-W44.json").read_text())
    assert data["job_id"] == out["job_id"]
    assert data["sources"]["ga4"]["status"] == "not available"
    assert data["sources"]["open_seo"]["status"] == "ok"  # a plain source: the fake record has no metric files


def test_doctor_fails_without_a_budget(root, state):
    path = root / "fx" / "customer.json"
    cfg = json.loads(path.read_text())
    cfg.pop("budget")
    path.write_text(json.dumps(cfg))
    from mseo import doctor

    w = workspace.open("fx", keychain=FakeKeychain())
    rows = {c["check"]: c for c in doctor.run(w).checks}
    assert rows["weekly token budget"]["ok"] is False


def test_a_pull_that_made_two_records_lists_both_and_counts_both_usages(ws):
    """The Ads pull runs the Report Editor after a sheet run that cannot see a Smart campaign; both are this job's."""
    p = Pulls(ws, tokens=100)
    plain = p("google_ads")

    def two(ws, period, **kw):
        _, sheet, _ = rec(ws, "google_ads", "ok", 100)
        code, ui, line = plain(ws, period, **kw)
        return code, {**ui, "preceded_by": sheet}, line

    pulls = p.table(SOURCES) | {"google_ads": two}
    out = weekly.run_job(ws, week="2026-W44", job_id=outcome.new_job_id(now=NOW), now=NOW, pulls=pulls,
                         identity_check=ident(), **NO_SEAL_CHECK)
    assert out["status"] == "ok" and len(out["run_ids"]) == 5


# ------------------------------------------------------------------ failure classes per source (weekly resilience, Stage A)

ALL = list(weekly.ORDER)


def _records(ws, out) -> dict[str, dict]:
    recs = [record.load(ws.path("data", "runs", r, "record.json")) for r in out["run_ids"]]
    return {r["source"]: r for r in recs}


def _full(ws, pulls, **kw):
    kw.setdefault("identity_check", ident())
    kw.setdefault("report", lambda *a, **k: "sent")  # as in _job
    kw = {**NO_SEAL_CHECK, **kw}
    return weekly.run_job(ws, week="2026-W44", job_id=outcome.new_job_id(now=NOW), now=NOW, pulls=pulls, **kw)


def test_a_mid_run_wrong_account_stops_the_loop_and_keeps_earlier_records(ws):
    p = Pulls(ws, statuses={"google_ads": "identity_mismatch"})
    seen = []
    out = _job(ws, p, after=lambda w, week, **kw: seen.append(week))
    assert [c[0] for c in p.calls] == ["search_console", "ga4", "google_ads"]
    recs = _records(ws, out)
    assert recs["search_console"]["status"] == "ok" and recs["ga4"]["status"] == "ok"
    assert recs["open_seo"]["failure_class"] == "identity_mismatch" and recs["open_seo"]["seen_via"] == "none"
    assert out["status"] == "refused" and seen == ["2026-W44"]  # the week is still assembled (D5)
    assert out["sources"] == {"google_ads": "identity_mismatch", "open_seo": "identity_mismatch"}


def test_a_self_sign_in_that_cannot_be_read_blocks_that_identity_only(ws):
    p = Pulls(ws, statuses={"search_console": "identity_unconfirmed"})
    out = _job(ws, p)
    assert [c[0] for c in p.calls] == ["search_console", "open_seo"]
    recs = _records(ws, out)
    for s in ("ga4", "google_ads"):
        assert recs[s]["failure_class"] == "identity_unconfirmed" and recs[s]["status"] == "unverified_account"
        assert recs[s]["files"] == [] and recs[s]["complete"]["value"] is False
    assert out["status"] == "failed"


def test_a_stale_seal_mid_run_is_refused_not_a_crash(ws):
    from mseo import seal

    p = Pulls(ws)

    def stale(ws, period, **kw):
        raise seal.StaleSeal("the seal no longer matches the disk")

    out = _full(ws, p.table(SOURCES) | {"ga4": stale})
    assert out["status"] == "refused" and out["sources"]["_job"] == "seal_blocked"
    assert [c[0] for c in p.calls] == ["search_console"] and "seal" in out["error"]
    recs = _records(ws, out)
    for s in ("ga4", "google_ads", "open_seo"):  # the source that raised and every one after it
        assert recs[s]["failure_class"] == "agent_error" and "seal" in recs[s]["error"]
        assert out["sources"][s] == "agent_error"


def test_a_stale_seal_in_the_identity_check_is_refused(ws):
    from mseo import seal

    def stale(ws, **kw):
        raise seal.StaleSeal("no seal")

    p = Pulls(ws)
    out = _job(ws, p, identity_check=stale)
    assert out["status"] == "refused" and out["sources"] == {"_job": "seal_blocked"} and p.calls == []
    assert not ws.path("data", "runs").exists() or not any(ws.path("data", "runs").iterdir())  # no skip records


def test_a_pull_that_raises_is_a_crash_skip_record(ws):
    p = Pulls(ws)

    def boom(ws, period, **kw):
        raise RuntimeError("parser broke")

    out = _full(ws, p.table(SOURCES) | {"ga4": boom})
    assert out["status"] == "partial" and out["sources"] == {"ga4": "crash"}
    rec = _records(ws, out)["ga4"]
    assert rec["status"] == "error" and rec["failure_class"] == "crash" and "parser broke" in rec["error"]
    assert [c[0] for c in p.calls] == ["search_console", "google_ads", "open_seo"]


def test_incomplete_ads_totals_after_the_sheet_are_degraded(ws):
    p = Pulls(ws)
    plain = p("google_ads")

    def two(ws, period, **kw):
        _, sheet, _ = rec(ws, "google_ads", "ok", 100)
        code, ui, line = plain(ws, period, **kw)
        return code, {**ui, "complete": {"value": False, "reason": "within reporting lag"}, "preceded_by": sheet}, line

    out = _full(ws, p.table(SOURCES) | {"google_ads": two})
    assert out["status"] == "partial" and out["sources"] == {"google_ads": "degraded"}


def test_a_failed_after_step_is_partial(ws):
    def broken(ws, week, **kw):
        raise OSError("disk full")

    out = _job(ws, Pulls(ws), after=broken)
    assert out["status"] == "partial" and out["sources"] == {"_job": "after_step_failed"} and "disk full" in out["error"]


def test_the_after_step_writes_the_weekly_report(ws):
    out = _job(ws, Pulls(ws), after=weekly.assemble_and_compare)
    assert out["status"] == "ok", out
    assert ws.path("data", "weeks", "2026-W44.report.md").is_file()


# --------------------------------------------- with the real identity check and a fake agent (CUJs 1, 2, 6)

@pytest.fixture
def chrome_state(tmp_path):
    state = tmp_path / "Local State"
    state.write_text(json.dumps({"profile": {"info_cache": {"Profile 3": {"name": "mseo-fx"},
                                                               "Default": {"name": "Person 1"}}}}))
    return state


def _sealed(root, chrome_state, change=None):
    from mseo import seal
    from tests.conftest import edit_config

    def edit(cfg):
        cfg["budget"] = {"weekly_tokens": 1000}
        browser_only(cfg)
        if change:
            change(cfg)

    edit_config(root, "fx", edit)
    w = workspace.open("fx", keychain=FakeKeychain())
    seal.seal(w, live_test=lambda *_: {"status": "pass", "rows": []},
              pull_test=lambda *_: {"status": "pass", "rows": []}, sync=None, chrome_state=chrome_state)
    return w


class Script:
    """One fake agent run per call, in order; the last run repeats."""

    def __init__(self, *runs, **fake):
        self.runs, self.fake, self.calls = list(runs), fake, 0

    def __call__(self, argv, **kw):
        files = self.runs[min(self.calls, len(self.runs) - 1)]
        self.calls += 1
        return FakeRunner(files, **self.fake)(argv, **kw)


def _real(ws, runner, pulls):
    from mseo import identity

    return weekly.run_job(ws, week="2026-W44", job_id=outcome.new_job_id(now=NOW), now=NOW, pulls=pulls,
                          runner=runner, identity_check=identity.identity_check)


def _identity_record(ws, out):
    return next(r for r in _records(ws, out).values() if r["source"] == "identity_check")


def test_cuj1_missing_business_profile_access_is_partial(dormant_browser, root, state, chrome_state, monkeypatch):
    from tests.test_business_profile import THEIRS, locations_page
    from tests.test_identity_check import pages

    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    ws = _sealed(root, chrome_state, lambda c: c["accounts"]["business_profile"].pop("check"))
    p = Pulls(ws)
    files = pages() | {"snapshot-business_profile-list.txt": locations_page(THEIRS)}
    out = _real(ws, Script(files), p.table(ALL))
    assert [c[0] for c in p.calls] == ["search_console", "ga4", "google_ads", "open_seo", "ai_visibility"]
    assert out["status"] == "partial" and out["sources"] == {"business_profile": "no_access"}
    bp = _records(ws, out)["business_profile"]
    assert bp["status"] == "no_access" and bp["failure_class"] == "no_access" and bp["seen_via"] == "none"
    assert bp["identity"] == ws.config["identity"]["email"]
    assert _identity_record(ws, out)["status"] == "ok"


def test_cuj2_a_wrong_sign_in_refuses_with_a_skip_record_per_source(dormant_browser, root, state, chrome_state, monkeypatch):
    from tests.test_identity_check import pages

    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    ws = _sealed(root, chrome_state)
    p = Pulls(ws)
    out = _real(ws, Script(pages(email="operator@agency.example")), p.table(ALL))
    assert out["status"] == "refused" and p.calls == []
    assert out["sources"] == {s: "identity_mismatch" for s in ALL}
    recs = _records(ws, out)
    assert all(recs[s]["failure_class"] == "identity_mismatch" and recs[s]["status"] == "wrong_account" for s in ALL)
    assert recs["open_seo"]["identity"] is None


def test_cuj6_an_expired_override_login_blocks_only_its_sources(dormant_browser, root, state, chrome_state, monkeypatch):
    from tests.fake_agent import SIGNED_OUT_PAGE
    from tests.test_business_profile import MINE, locations_page
    from tests.test_identity_check import pages

    def override(cfg):
        bp = cfg["accounts"]["business_profile"]
        bp.pop("check")
        bp["identity_override"] = {"email": "operator@agency.example", "chrome_profile": "Default",
                                   "allow_shared": True, "temporary": True, "until": "grant lands"}

    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    ws = _sealed(root, chrome_state, override)
    p = Pulls(ws)
    good = pages() | {"snapshot-business_profile-list.txt": locations_page(MINE)}
    # sign-in and three listers for the workspace identity, then the override's sign-in: signed out
    out = _real(ws, Script(good, good, good, good, {"snapshot-account.txt": SIGNED_OUT_PAGE}), p.table(ALL))
    assert [c[0] for c in p.calls] == ["search_console", "ga4", "google_ads", "open_seo", "ai_visibility"]
    assert out["status"] == "failed" and out["sources"] == {"business_profile": "login_expired"}
    bp = _records(ws, out)["business_profile"]
    assert bp["status"] == "auth_failed" and bp["identity"] == "operator@agency.example"
    ident_rec = _identity_record(ws, out)
    assert ident_rec["status"] == "auth_failed" and ident_rec["failure_class"] == "login_expired"


def test_an_agent_off_the_subscription_blocks_every_identity(dormant_browser, root, state, chrome_state, monkeypatch):
    from tests.test_identity_check import pages

    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    ws = _sealed(root, chrome_state)
    p = Pulls(ws)
    out = _real(ws, Script(pages(), api_key_source="ANTHROPIC_API_KEY"), p.table(ALL))
    assert [c[0] for c in p.calls] == ["open_seo", "ai_visibility"]
    assert out["status"] == "failed"
    assert out["sources"] == {s: "agent_login" for s in ALL if s not in ("open_seo", "ai_visibility")}
    runs = ws.path("data", "runs")
    sign = [record.load(f) for f in runs.glob("*/record.json") if record.load(f)["source"] == "sign_in"]
    assert sign and all(r["status"] == "auth_failed" and r["failure_class"] == "agent_login" for r in sign)


def test_a_refused_identity_check_still_runs_the_after_step(ws):
    seen = []
    out = _job(ws, Pulls(ws), identity_check=ident("refused", {"search_console": "foreign"}),
               after=lambda w, week, **kw: seen.append(week))
    assert out["status"] == "refused" and seen == ["2026-W44"]


def test_a_seal_blocked_identity_check_skips_the_after_step(ws):
    from mseo import seal

    def stale(ws, **kw):
        raise seal.StaleSeal("no seal")

    seen = []
    out = _job(ws, Pulls(ws), identity_check=stale, after=lambda w, week, **kw: seen.append(week))
    assert out["sources"] == {"_job": "seal_blocked"} and seen == []


def test_a_mid_run_stop_keeps_the_identity_check_classes_of_blocked_sources(ws):
    def check(ws, **kw):
        res = {s: "ok" for s in kw["sources"]} | {"business_profile": "no_access"}
        return {"status": "ok", "run_id": None, "results": res, "details": {"business_profile": "no grant"},
                "classes": {"business_profile": "no_access"}, "not_pulled": ["business_profile"], "sign_in": "ok"}

    p = Pulls(ws, statuses={"google_ads": "identity_mismatch"})
    out = _full(ws, p.table(ALL), identity_check=check)
    recs = _records(ws, out)
    assert recs["business_profile"]["failure_class"] == "no_access" and "no grant" in recs["business_profile"]["error"]
    assert recs["open_seo"]["failure_class"] == "identity_mismatch"
    assert out["sources"]["business_profile"] == "no_access" and out["status"] == "refused"


# ------------------------------------------------------------------ the seal pre-check (weekly resilience, Stage B)

def test_seal_problems_refuse_before_the_identity_check_with_no_skip_records(ws):
    order = []

    def check(w, scope):
        order.append(("check", scope))
        return ["security fields of customer.json changed since the seal (accounts.ga4.id)"]

    def identity_check(w, **kw):
        order.append(("identity",))
        return ident()(w, **kw)

    p, seen = Pulls(ws), []
    out = weekly.run_job(ws, week="2026-W44", job_id=outcome.new_job_id(now=NOW), now=NOW, pulls=p.table(ALL),
                         identity_check=identity_check, seal_check=check,
                         migrate=lambda w: order.append(("migrate",)) or False, after=lambda w, wk, **kw: seen.append(wk))
    assert order == [("migrate",), ("check", "pull")]
    assert out["status"] == "refused" and out["sources"] == {"_job": "seal_blocked"}
    assert "accounts.ga4.id" in out["error"] and out["run_ids"] == [] and p.calls == [] and seen == []
    assert not ws.path("data", "runs").exists() or not any(ws.path("data", "runs").iterdir())
    assert outcome.load(ws.path("data", "outcomes", f"{out['job_id']}.json")) == out


def test_a_migration_that_cannot_write_is_seal_blocked(ws):
    def broken(w):
        raise PermissionError("seal.json is read-only")

    out = weekly.run_job(ws, week="2026-W44", job_id=outcome.new_job_id(now=NOW), now=NOW, pulls=Pulls(ws).table(ALL),
                         identity_check=ident(), seal_check=lambda w, scope: [], migrate=broken)
    assert out["status"] == "refused" and out["sources"] == {"_job": "seal_blocked"}
    assert "PermissionError" in out["error"]


def _real_seal_job(ws):
    return weekly.run_job(ws, week="2026-W44", job_id=outcome.new_job_id(now=NOW), now=NOW, pulls=Pulls(ws).table(ALL),
                          identity_check=ident())


def test_cuj3_an_unsealed_edit_runs_the_job_with_no_re_seal(dormant_browser, root, state, chrome_state):
    from tests.conftest import edit_config

    _sealed(root, chrome_state)
    edit_config(root, "fx", lambda c: c["schedule"]["weekly"].update(time="07:30"))
    out = _real_seal_job(workspace.open("fx", keychain=FakeKeychain()))
    assert out["status"] == "ok", out.get("error")


def test_cuj4_a_new_account_id_is_seal_blocked(dormant_browser, root, state, chrome_state):
    from tests.conftest import FY, edit_config

    _sealed(root, chrome_state)
    new_id = FY["accounts"]["google_ads"]["id"]  # any other ID; only the stored seal checks are read here
    edit_config(root, "fx", lambda c: c["accounts"]["google_ads"].update(id=new_id))
    out = _real_seal_job(workspace.open("fx", keychain=FakeKeychain()))
    assert out["status"] == "refused" and out["sources"] == {"_job": "seal_blocked"}
    assert "accounts.google_ads.id" in out["error"] and "--approve" in out["error"]
    assert new_id not in out["error"]


def test_the_job_migrates_a_matching_v1_seal(dormant_browser, root, state, chrome_state):
    from mseo import seal
    from tests.test_seal_scope import as_v1

    w = _sealed(root, chrome_state)
    as_v1(w)
    out = _real_seal_job(workspace.open("fx", keychain=FakeKeychain()))
    assert out["status"] == "ok", out.get("error")
    assert json.loads(w.path(".mseo", "seal.json").read_text())["schema"] == seal.SEAL_SCHEMA


@pytest.mark.parametrize("where", ["migrate", "seal_check"])
def test_an_exception_in_the_seal_pre_check_is_seal_blocked_with_its_text(ws, where):
    def boom(*a, **kw):
        raise RuntimeError("facts.json resolves outside the workspace")

    seams = {"seal_check": lambda w, scope: [], "migrate": lambda w: False, where: boom}
    out = weekly.run_job(ws, week="2026-W44", job_id=outcome.new_job_id(now=NOW), now=NOW, pulls=Pulls(ws).table(ALL),
                         identity_check=ident(), **seams)
    assert out["status"] == "refused" and out["sources"] == {"_job": "seal_blocked"}
    assert "RuntimeError" in out["error"] and "outside the workspace" in out["error"]


def test_a_symlinked_facts_file_blocks_the_job_instead_of_crashing(root, state, chrome_state, tmp_path):
    w = _sealed(root, chrome_state)
    outside = tmp_path / "outside-facts.json"
    outside.write_bytes(w.file("facts").read_bytes())
    w.file("facts").unlink()
    (root / "fx" / "facts.json").symlink_to(outside)
    out = _real_seal_job(workspace.open("fx", keychain=FakeKeychain()))
    assert out["status"] == "refused" and out["sources"] == {"_job": "seal_blocked"}


# ------------------------------------------------------------------ alerts from the job (Stage C, section 10, D4)

class Alerts:
    """A fake `watchdog.send_now`: records what it got and whether the outcome was on disk yet."""

    def __init__(self, error=None):
        self.error, self.calls = error, []

    def __call__(self, ws, out):
        written = ws.path("data", "outcomes", f"{out['job_id']}.json").exists()
        self.calls.append((out["status"], written))
        return self.error


@pytest.mark.parametrize("statuses,ident_status,status", [
    ({"ga4": "login_expired"}, "ok", "failed"),
    ({}, "refused", "refused"),
])
def test_a_failed_or_refused_job_alerts_before_it_writes_its_outcome(ws, statuses, ident_status, status):
    alerts = Alerts()
    out = _job(ws, Pulls(ws, statuses=statuses), identity_check=ident(ident_status, {"ga4": "foreign"}
                                                                       if ident_status == "refused" else None),
               alert=alerts)
    assert out["status"] == status and alerts.calls == [(status, False)]
    assert outcome.load(ws.path("data", "outcomes", f"{out['job_id']}.json")) == out


@pytest.mark.parametrize("statuses", [{}, {"ga4": "layout_changed"}])
def test_an_ok_or_partial_job_leaves_alerts_to_the_watchdog(ws, statuses):
    alerts = Alerts()
    _job(ws, Pulls(ws, statuses=statuses), alert=alerts)
    assert alerts.calls == []


def test_a_send_failure_is_added_to_the_error_and_changes_nothing_else(ws):
    out = _job(ws, Pulls(ws, statuses={"ga4": "login_expired"}), alert=Alerts("alert not sent: no SMTP"))
    assert out["status"] == "failed" and out["error"].endswith("alert not sent: no SMTP")
    assert outcome.load(ws.path("data", "outcomes", f"{out['job_id']}.json"))["error"] == out["error"]


def test_a_seal_blocked_job_alerts_with_the_problem_list(ws):
    alerts = Alerts()
    out = weekly.run_job(ws, week="2026-W44", job_id=outcome.new_job_id(now=NOW), now=NOW, pulls={},
                         identity_check=ident(), seal_check=lambda ws, scope: ["the seal is old"],
                         migrate=lambda ws: False, alert=alerts)
    assert out["status"] == "refused" and "the seal is old" in out["error"] and alerts.calls == [("refused", False)]


class LockCheckingAlerts(Alerts):
    """Also records whether the browser lock was free when the alert went out."""

    def __call__(self, ws, out):
        with lock.browser_lock(wait_s=0) as free:
            self.calls.append(("browser lock free", bool(free)))
        return super().__call__(ws, out)


def _stale(ws, **kw):
    from mseo import seal
    raise seal.StaleSeal("the seal changed")


@pytest.mark.parametrize("check", [ident("refused", {"ga4": "foreign"}), _stale])
def test_the_alert_goes_out_after_the_browser_lock_is_released(ws, state, check):
    alerts = LockCheckingAlerts()
    out = _job(ws, Pulls(ws), identity_check=check, alert=alerts)
    assert out["status"] == "refused"
    assert alerts.calls == [("browser lock free", True), ("refused", False)]


def test_a_failed_rebuild_leaves_no_earlier_job_s_week_files(ws, monkeypatch):
    from mseo import week as week_mod

    weeks = ws.path("data", "weeks")
    weeks.mkdir(parents=True, exist_ok=True)
    for suffix in ("json", "shadow.json", "report.md"):
        (weeks / f"2026-W44.{suffix}").write_text("{}")

    def broken(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(week_mod, "assemble", broken)
    out = _job(ws, Pulls(ws), after=weekly.assemble_and_compare)
    assert out["sources"] == {"_job": "after_step_failed"}
    assert not any((weeks / f"2026-W44.{s}").exists() for s in ("json", "shadow.json", "report.md"))


def test_open_seo_is_pulled_after_the_browser_lock_is_released(ws):
    from mseo.runner import lock

    def lock_free() -> bool:  # another job could take the browser right now
        with lock.browser_lock(wait_s=0) as got:
            return got

    p, free = Pulls(ws), {}
    pulls = p.table(SOURCES)

    def watching(source, inner):
        def pull(ws, period, **kw):
            free[source] = lock_free()
            return inner(ws, period, **kw)
        return pull

    pulls = {s: watching(s, f) for s, f in pulls.items()}
    weekly.run_job(ws, week="2026-W44", job_id=outcome.new_job_id(now=NOW), now=NOW, pulls=pulls,
                   identity_check=ident(), **NO_SEAL_CHECK)
    assert free["open_seo"] is True  # a long paid rank check never holds the browser
    assert free["ga4"] is False


def test_a_stop_before_open_seo_does_not_pull_it_after_the_lock(ws):
    p = Pulls(ws, statuses={"search_console": "wrong_account"})
    out = _job(ws, p)
    assert "open_seo" not in [c[0] for c in p.calls]
    assert out["sources"]["search_console"] == "identity_mismatch"
    assert out["sources"]["open_seo"] == "identity_mismatch"  # skipped by the stop, with a record of its own


def test_a_retried_search_console_pull_that_recovers_keeps_the_job_ok(ws):
    p = Pulls(ws)
    pulls = p.table(SOURCES)

    def retried(ws, period, **kw):
        first = rec(ws, "search_console", "layout_changed", job_id=kw["job_id"])[1]
        code, again, line = pulls["search_console"](ws, period, **kw)
        again = {**again, "complete": {"value": False, "reason": "within reporting lag"}, "retry_of": first}
        return code, again, line

    out = weekly.run_job(ws, week="2026-W44", job_id=outcome.new_job_id(now=NOW), now=NOW,
                         pulls={**pulls, "search_console": retried}, identity_check=ident(), **NO_SEAL_CHECK)
    assert out["status"] == "ok" and "search_console" not in out.get("sources", {})
    assert len(out["run_ids"]) == 5  # both attempts are listed


def test_the_after_step_runs_the_analysis_before_the_report(ws, monkeypatch):
    from mseo import analyze

    order = []
    monkeypatch.setattr(analyze, "run", lambda ws, week, now=None, steps=None: order.append("analyze") or {"steps": {}})
    from mseo import week_report
    monkeypatch.setattr(week_report, "report", lambda ws, week: order.append("report") or "# r\n")
    out = _job(ws, Pulls(ws), after=weekly.assemble_and_compare)
    assert out["status"] == "ok", out
    assert order == ["analyze", "report"]


def test_an_analysis_crash_still_writes_the_report(ws, monkeypatch):
    from mseo import analyze

    def boom(ws, week, now=None, steps=None):
        raise RuntimeError("analysis broke")

    monkeypatch.setattr(analyze, "run", boom)
    out = _job(ws, Pulls(ws), after=weekly.assemble_and_compare)
    assert out["status"] == "ok", out
    assert ws.path("data", "weeks", "2026-W44.report.md").is_file()


def test_a_refused_identity_check_builds_the_week_with_its_companion_source(ws):
    """Live 2026-11-23: a refused sign-in check wrote skip records for every source, and the real after step then
    stopped on `no account for 'ai_visibility'` (OpenSEO's companion has no account of its own)."""
    check = ident("refused", {"search_console": "wrong_account", "ga4": "wrong_account"})
    out = _full(ws, Pulls(ws).table(ALL), identity_check=check, after=weekly.assemble_and_compare)
    assert out["status"] == "refused"
    assert "_job" not in out["sources"], out.get("error")


def test_a_source_that_stops_its_identity_before_the_companion_does_not_crash_the_job(ws):
    """Live 2026-11-25: Business Profile's sign-in ended `browser_not_connected` (stop_identity), and blocking that
    identity's remaining sources raised KeyError 'ai_visibility': OpenSEO's companion has no account of its own."""
    p = Pulls(ws, statuses={"search_console": "identity_unconfirmed"})
    out = _full(ws, p.table(ALL))
    assert "_job" not in out["sources"], out.get("error")
    assert "ai_visibility" in [c[0] for c in p.calls]


def test_an_ok_fallback_with_incomplete_ads_totals_is_still_degraded(ws):
    """Review 2026-11-26 Low: degraded wins over fallback_used in the outcome (the job stays partial); the record
    keeps its fallback_reason, which is what `runs summary --phase gate` counts as the fallback."""
    p = Pulls(ws)
    plain = p("google_ads")

    def two(ws, period, **kw):
        _, sheet, _ = rec(ws, "google_ads", "ok", 100)
        code, ui, line = plain(ws, period, **kw)
        return code, {**ui, "failure_class": "fallback_used", "fallback_reason": "quota",
                      "complete": {"value": False, "reason": "within reporting lag"}, "preceded_by": sheet}, line

    out = _full(ws, p.table(SOURCES) | {"google_ads": two})
    assert out["status"] == "partial" and out["sources"] == {"google_ads": "degraded"}
    assert weekly._pull_class({"failure_class": "fallback_used", "status": "ok", "preceded_by": None,
                               "complete": {"value": True, "reason": None}}) == "fallback_used"
