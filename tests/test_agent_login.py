"""Audit 2026-11-22 H3: the unattended agent runs on the operator's Claude login, which can expire.

Code side only: an expired login is classed `agent_login` (run `claude /login`), not a parser fault; `mseo doctor`
and the watchdog ask `claude auth status` (no agent run, no tokens) and fail or alert when it is signed out.
`claude` is always faked here."""

from __future__ import annotations

import datetime as dt
import json
import subprocess

import pytest

from mseo import agent_login, doctor, identity, seal, watchdog, workspace
from mseo.browser import run as browser_run
from mseo.run import record
from tests.fake_agent import FakeRunner
from tests.conftest import browser_only, edit_config
from tests.fakes import FakeKeychain
from tests.test_watchdog import FROM, TO

NOW = dt.datetime(2026, 11, 9, 14, 0, tzinfo=dt.UTC)
PERIOD = {"start": "2026-11-02", "end": "2026-11-08", "tz": "America/Los_Angeles"}
EXPIRED = "OAuth session expired and could not be refreshed. Please run /login"


@pytest.fixture
def ws(dormant_browser, root, tmp_path):
    state = tmp_path / "Local State"
    state.write_text(json.dumps({"profile": {"info_cache": {"Profile 3": {"name": "mseo-fx"}}}}))
    edit_config(root, "fx", browser_only)  # the agent login matters only while a source is on the browser
    w = workspace.open("fx", keychain=FakeKeychain())
    seal.seal(w, live_test=lambda *_: {"status": "pass", "rows": []},
              pull_test=lambda *_: {"status": "pass", "rows": []}, sync=None, chrome_state=state)
    return w


def expired_runner(argv, *, cwd, env, timeout):
    """`claude -p` as it ends with an expired subscription login: it starts on the subscription, then errors."""
    lines = [{"type": "system", "subtype": "init", "apiKeySource": "none", "model": "claude-haiku-5-5"},
             {"type": "result", "subtype": "error_during_execution", "is_error": True, "result": EXPIRED}]
    return subprocess.CompletedProcess(argv, 1, "\n".join(json.dumps(line) for line in lines), "")


# ---------------------------------------------------------------- the class

def test_an_expired_agent_login_is_agent_auth_not_a_plain_error(ws):
    res = browser_run.run_agent(ws, "x", runner=expired_runner)
    assert res.status == "agent_auth" and "expired" in res.error


def test_the_sign_in_check_classes_it_agent_login_with_the_login_fix(ws):
    out = identity.sign_in_check(ws, "search_console", period=PERIOD, runner=expired_runner, now=NOW)
    assert out["failure_class"] == "agent_login"  # was identity_unconfirmed: "the page parser needs a fix"
    rec = record.load(ws.path("data", "runs", out["run_id"], "record.json"))
    assert rec["status"] == "auth_failed" and rec["failure_class"] == "agent_login"
    from mseo.run import classes

    assert "claude /login" in classes.fix_text("agent_login", source="search_console", ws=ws)
    assert classes.CLASSES["agent_login"].fixed_by == classes.PERSON


def test_an_ordinary_failure_stays_an_error(ws):
    res = browser_run.run_agent(ws, "x", runner=FakeRunner(exit_code=1))
    assert res.status == "error"


@pytest.mark.parametrize("text", [EXPIRED, "OAuth token has expired", "Invalid API key · Please run /login",
                                  '{"type":"error","error":{"type":"authentication_error"}}', "Not logged in · Please run /login"])
def test_login_failures_are_recognised(text):
    assert agent_login.looks_signed_out(text)


@pytest.mark.parametrize("text", ["", "no export arrived", "the page asked me to log in to Google", "rate limit"])
def test_other_failures_are_not(text):
    assert not agent_login.looks_signed_out(text)


# ---------------------------------------------------------------- the probe

def cli(stdout="", code=0, raise_=None):
    def run(argv, *, env, timeout):
        run.calls.append({"argv": argv, "env": env})
        if raise_:
            raise raise_
        return subprocess.CompletedProcess(argv, code, stdout, "")
    run.calls = []
    return run


def test_probe_asks_claude_for_its_status_without_api_keys(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-not-real")
    run = cli(json.dumps({"loggedIn": True, "authMethod": "claude.ai", "email": "op@example.test"}))
    got = agent_login.probe(runner=run)
    assert run.calls[0]["argv"] == ["claude", "auth", "status", "--json"]
    assert "ANTHROPIC_API_KEY" not in run.calls[0]["env"]
    assert got["state"] == "ok" and "op@example.test" not in json.dumps(got)  # the address is never repeated


def test_probe_reports_signed_out_missing_and_unknown():
    assert agent_login.probe(runner=cli(json.dumps({"loggedIn": False}), code=1))["state"] == "signed_out"
    assert agent_login.probe(runner=cli(raise_=FileNotFoundError("claude")))["state"] == "missing"
    assert agent_login.probe(runner=cli("not json", code=2))["state"] == "unknown"
    assert agent_login.probe(runner=cli(raise_=subprocess.TimeoutExpired("claude", 30)))["state"] == "unknown"


# ---------------------------------------------------------------- doctor and the watchdog

def test_doctor_fails_when_the_agent_is_signed_out(ws, monkeypatch):
    monkeypatch.setattr(agent_login, "RUNNER", cli(json.dumps({"loggedIn": False}), code=1))
    item = next(c for c in doctor.run(ws).checks if c["check"] == doctor.AGENT_LOGIN)
    assert not item["ok"] and "claude /login" in item["detail"]
    monkeypatch.setattr(agent_login, "RUNNER", cli(json.dumps({"loggedIn": True})))
    assert next(c for c in doctor.run(ws).checks if c["check"] == doctor.AGENT_LOGIN)["ok"]
    monkeypatch.setattr(agent_login, "RUNNER", cli("???", code=3))  # cannot tell: say so, do not fail the doctor
    item = next(c for c in doctor.run(ws).checks if c["check"] == doctor.AGENT_LOGIN)
    assert item["ok"] and "could not be read" in item["detail"]


def _alerts_config(tmp_path, monkeypatch):
    cfg = tmp_path / "alerts.toml"
    cfg.write_text(f'to = "{TO}"\nfrom = "{FROM}"\nheartbeat_url = "https://hc.example/ping/t"\n')
    monkeypatch.setenv("MSEO_ALERTS_CONFIG", str(cfg))


def _schedule(tmp_path, monkeypatch, slug="fx"):
    from mseo.runner import schedule

    agents = tmp_path / "LaunchAgents"
    agents.mkdir(exist_ok=True)
    monkeypatch.setenv("MSEO_LAUNCH_AGENTS", str(agents))
    (agents / f"{schedule.label(slug)}.plist").write_text("<plist/>")


def test_the_watchdog_alerts_when_the_agent_is_signed_out(ws, tmp_path, monkeypatch):
    _alerts_config(tmp_path, monkeypatch)
    _schedule(tmp_path, monkeypatch)
    monkeypatch.setattr(agent_login, "RUNNER", cli(json.dumps({"loggedIn": False}), code=1))
    found = [f for f in watchdog.operator_findings() if f["condition"] == "agent_login"]
    assert len(found) == 1 and found[0]["alert"] and "claude /login" in found[0]["detail"]
    monkeypatch.setattr(agent_login, "RUNNER", cli(json.dumps({"loggedIn": True})))
    assert [f for f in watchdog.operator_findings() if f["condition"] == "agent_login"] == []


def test_the_watchdog_does_not_probe_when_no_scheduled_workspace_uses_the_agent(ws, tmp_path, monkeypatch):
    _alerts_config(tmp_path, monkeypatch)  # nothing scheduled: no plist written
    run = cli(json.dumps({"loggedIn": False}), code=1)
    monkeypatch.setattr(agent_login, "RUNNER", run)
    assert watchdog.operator_findings() == [] and run.calls == []
