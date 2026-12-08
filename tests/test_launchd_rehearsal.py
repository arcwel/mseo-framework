"""Audit 2026-11-22 H5: the API-first weekly path had never run the way launchd starts it.

A rehearsal with no live call: the weekly plist's own ProgramArguments, EnvironmentVariables and WorkingDirectory
(nothing else from the operator's shell), through the CLI, the wrapper, the child's argv and environment, the real
default pulls and the real Google API adapters, down to the week file and the report. Google, the Keychain and
`claude` are faked at the edge. It proves the chain is wired, not that Google answers: the first live run is the
operator's (`mseo run weekly --workspace S --test`).
"""

from __future__ import annotations

import json
import os
import sys

import pytest

from mseo import cli, doctor, identity, seal, secrets, watchdog, workspace
from mseo import google_api
from mseo.adapters import ga4_api
from mseo.browser import run as browser_run
from mseo.exits import EXIT_FAIL, EXIT_OK
from mseo.run import record
from mseo.runner import child as child_mod
from mseo.runner import schedule, wrap
from tests.conftest import FX, edit_config
from tests.fakes import FakeKeychain
from tests.test_google_api_pull import CRED, GA4_REPORT, FakeGoogle

GOOGLE_ITEM = ("mseo.fx.google_oauth", "fx")
PASS = {"status": "pass", "rows": []}
WEEK = "2026-W44"  # the last complete week on the pinned day, and the week FakeGoogle's rows cover
GOOGLE_HOSTS = ("oauth2.googleapis.com", "www.googleapis.com", "analyticsdata.googleapis.com")


class Google(FakeGoogle):
    """FakeGoogle plus GA4's run-start proof (a one-row runReport, review 2026-11-26 M8). An override answers the
    proof too, as Google would; `data_only` keeps it to the pull's own calls, so the proof passes."""

    PROOF = {"metricHeaders": [{"name": "sessions", "type": "TYPE_INTEGER"}],
             "rows": [{"metricValues": [{"value": "1"}]}], "rowCount": 1}

    def __init__(self, *a, data_only=False, **kw):
        super().__init__(*a, **kw)
        self.data_only = data_only

    def __call__(self, method, url, headers, body, timeout):
        proof = url == GA4_REPORT and body and json.loads(body) == ga4_api.PROOF_BODY
        if proof and (self.data_only or not any(url.startswith(p) for p in self.override)):
            self.calls.append((method, url, ga4_api.PROOF_BODY))
            return 200, json.dumps(self.PROOF).encode()
        return super().__call__(method, url, headers, body, timeout)


def no_agent(argv, *, cwd, env, timeout):
    raise AssertionError(f"an agent was started: {argv[:2]}")


@pytest.fixture
def launchd(root, tmp_path, monkeypatch):
    """fx with Search Console and GA4 only, a stored Google credential, a current pull seal, and the three fakes. The
    fake Google answers both the run-start API check and the pulls."""
    def only_google(c):
        for source in ("google_ads", "open_seo", "business_profile"):
            c["accounts"][source]["enabled"] = False
    edit_config(root, "fx", only_google)
    # authorized as fx's identity, so the run-start API check (doctor.api_checks) passes its consent step
    kc = FakeKeychain({GOOGLE_ITEM: {**CRED, "consent_email": FX["identity"]["email"]}})
    for name in ("exists", "get", "set"):  # every workspace.open in the chain gets this Keychain, as on the Mac
        monkeypatch.setattr(secrets.Keychain, name, lambda self, *a, _n=name, **kw: getattr(kc, _n)(*a, **kw))
    state = tmp_path / "Local State"
    state.write_text(json.dumps({"profile": {"info_cache": {"Profile 3": {"name": "mseo-fx"}}}}))
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "state"))
    ws = workspace.open("fx", keychain=kc)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # the job's HOME (pinned below): the seal denies its folders
    # no pull test is faked: an API-only workspace has none to run (B1), and its PULL scope must accept that
    sealed = seal.seal(ws, live_test=lambda *_: PASS, sync=None, chrome_state=state)
    assert sealed.record["pull_test"]["status"] == seal.NOT_APPLICABLE
    monkeypatch.setattr(identity, "DEFAULT_RUNNER", no_agent)
    monkeypatch.setattr(browser_run, "subprocess_runner", no_agent)

    def in_process_child(argv, *, log, timeout_s, grace_s, env, sweeper=None, keep=()):
        """wrap.supervise without the fork: the child's real argv and the environment the wrapper would give it."""
        assert argv[:4] == [sys.executable, "-P", "-m", "mseo.runner.child"]
        child_env = wrap.child_env(env, keep=keep)
        with monkeypatch.context() as m:
            for name in list(os.environ):
                m.delenv(name)
            for name, value in child_env.items():
                m.setenv(name, value)
            return child_mod.main(argv[4:]), None, 0

    monkeypatch.setattr(wrap, "supervise", in_process_child)
    pins = {"MSEO_TODAY": "2026-11-08",  # the clock: a Sunday, so the last complete week is W44
            "MSEO_ALERTS_CONFIG": str(tmp_path / "no-alerts.toml"), "HOME": str(tmp_path / "home"),  # no alert email
            "MSEO_OPERATOR_DENY": os.environ["MSEO_OPERATOR_DENY"]}
    mails: list[str] = []  # the weeks whose report the job emailed (a report that does not send is loud, D6)
    monkeypatch.setattr(watchdog, "send_report", lambda ws, out, week, path=None, **kw: mails.append(week) or "sent")

    def run(google) -> tuple[int, dict]:
        monkeypatch.setattr(google_api, "urllib_transport", google)
        monkeypatch.setattr(doctor, "TRANSPORT", google)  # the run-start check's transport (conftest refuses Google)
        plist = schedule.weekly_plist(ws)
        argv = plist["ProgramArguments"]
        assert argv[1:4] == ["-P", "-m", "mseo"] and argv[4:] == ["run", "weekly", "--workspace", "fx"]
        with monkeypatch.context() as m:
            for name in list(os.environ):  # launchd gives the job its plist's variables, not the operator's shell
                m.delenv(name)
            for name, value in {**plist["EnvironmentVariables"], **pins}.items():
                m.setenv(name, value)
            os.makedirs(plist["WorkingDirectory"], exist_ok=True)
            m.chdir(plist["WorkingDirectory"])
            code = cli.main(argv[4:])
        outcomes = sorted(ws.path("data", "outcomes").glob("*.json"))
        return code, json.loads(outcomes[-1].read_text())

    run.mails = mails
    return ws, run, tmp_path


def _records(ws, out) -> dict:
    return {r["source"]: r for r in (record.load(ws.path("data", "runs", rid, "record.json")) for rid in out["run_ids"])}


def test_the_weekly_plist_pulls_google_by_api_and_builds_the_week_without_a_browser(launchd):
    ws, run, tmp = launchd
    google = Google()
    code, out = run(google)
    assert code == EXIT_OK and out["status"] == "ok", out.get("error")
    assert out["scheduled_for"] and out["workspace"] == "fx"
    recs = _records(ws, out)
    assert set(recs) == {"search_console", "ga4"}
    assert all(r["adapter"] == "api" and r["status"] == "ok" and r["job_id"] == out["job_id"] for r in recs.values())
    assert {url.split("/")[2] for _, url, _ in google.calls} <= set(GOOGLE_HOSTS)
    assert not (tmp / "state" / "locks" / "browser.lock").exists()  # API pulls never take the browser
    week = json.loads(ws.path("data", "weeks", f"{WEEK}.json").read_text())
    assert set(week["sources"]) >= {"search_console", "ga4"}
    assert ws.path("data", "weeks", f"{WEEK}.report.md").read_text().strip()
    assert run.mails == [WEEK]


def test_a_disabled_api_is_api_unavailable_and_never_starts_the_browser(launchd):
    """Sealed workspaces are API-only (2026-11-28): a 403 SERVICE_DISABLED on GA4's pull is the stop class
    api_unavailable, the job is refused and exits non-zero, and no sign-in check or browser pull starts (`no_agent`
    fails the run if either does)."""
    ws, run, tmp = launchd
    disabled = {"error": {"code": 403, "message": "the API is not enabled", "details": [{"reason": "SERVICE_DISABLED"}]}}
    code, out = run(Google(override={GA4_REPORT: (403, disabled)}, data_only=True))
    assert code == EXIT_FAIL and out["status"] == "refused", out
    assert out["sources"]["ga4"] == "api_unavailable"
    recs = _records(ws, out)
    assert recs["ga4"]["adapter"] == "api" and recs["ga4"].get("fallback_reason") is None
    assert recs["search_console"]["adapter"] == "api" and recs["search_console"]["status"] == "ok"
    assert "alert not sent" in (out.get("error") or "")  # the alert was tried at once (no alert config here)
    assert not (tmp / "state" / "locks" / "browser.lock").exists()


def test_an_api_without_access_keeps_its_class_and_never_starts_the_browser(launchd):
    """No declared fallback reason (403 PERMISSION_DENIED -> api_no_access): no sign-in check and no browser pull
    (`no_agent` would fail the run if either started an agent)."""
    ws, run, tmp = launchd
    denied = {"error": {"code": 403, "status": "PERMISSION_DENIED", "message": "no access to the property"}}
    code, out = run(Google(override={GA4_REPORT: (403, denied)}, data_only=True))
    assert code == EXIT_FAIL and out["sources"] == {"ga4": "api_no_access"}, out
    recs = _records(ws, out)
    assert recs["ga4"]["adapter"] == "api" and not recs["ga4"].get("fallback_reason")
    assert recs["search_console"]["adapter"] == "api" and recs["search_console"]["status"] == "ok"
    assert not (tmp / "state" / "locks" / "browser.lock").exists()


def test_a_disabled_api_at_the_run_start_proof_refuses_the_job(launchd):
    """The API disabled for the proof as well as the pull: GA4 is required, so the run-start check refuses the job
    (precheck_failed) and nothing is pulled; the CUJ 4 browser fallback is gone (2026-11-28)."""
    ws, run, tmp = launchd
    disabled = {"error": {"code": 403, "message": "the API is not enabled", "details": [{"reason": "SERVICE_DISABLED"}]}}
    code, out = run(Google(override={GA4_REPORT: (403, disabled)}))
    assert code == EXIT_FAIL and out["status"] == "refused" and out["sources"] == {"_job": "precheck_failed"}, out
    assert "fall back" not in json.dumps(out)
    assert not (tmp / "state" / "locks" / "browser.lock").exists()


def test_a_property_the_credential_cannot_read_is_caught_by_the_run_start_proof(launchd):
    """Review 2026-11-26 M8: GA4's proof is a real runReport, so a 403 PERMISSION_DENIED (no declared fallback)
    refuses the job at the run-start check of a required source; nothing is pulled and no browser starts."""
    ws, run, tmp = launchd
    denied = {"error": {"code": 403, "status": "PERMISSION_DENIED", "message": "no access to the property"}}
    google = Google(override={GA4_REPORT: (403, denied)})
    code, out = run(google)
    assert code == EXIT_FAIL and out["status"] == "refused" and out["sources"] == {"_job": "precheck_failed"}, out
    assert "ga4 API account proof" in json.dumps(out) and "no access to the property" in json.dumps(out)
    assert [p for _, u, p in google.calls if u == GA4_REPORT] == [ga4_api.PROOF_BODY]  # the proof, no data call
    assert not (tmp / "state" / "locks" / "browser.lock").exists()


def test_the_plist_environment_is_enough_for_the_job(launchd):
    """What the job needs from its environment is in the plist: the workspaces root and a PATH with no secrets."""
    ws, run, tmp = launchd
    env = schedule.weekly_plist(ws)["EnvironmentVariables"]
    assert env["MSEO_WORKSPACES"] == str(ws.root.parent) and env["PYTHONSAFEPATH"] == "1"
    assert not [name for name in env if name.upper().endswith(("KEY", "TOKEN", "SECRET", "PASSWORD"))]
    assert set(env) <= {"PATH", "PYTHONSAFEPATH", *schedule.PASS_ENV}
