"""Sealed workspaces run API-only (docs/egm/sealed-agent-api-only/concepts_brief.md): one predicate for "would this
workspace use the browser", the config refusal, no API->browser fallback, PULL scope without a pull test, the no-tools
proof in place of the live test, one spawn point and the signing criterion.

Synthetic workspaces only (fx, fy); no test starts a real `claude` or touches the real Keychain."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from mseo import sources
from tests.test_seal import chrome_state  # noqa: F401  (a fixture)


def _ws(accounts: dict) -> SimpleNamespace:
    config = {"accounts": accounts}
    return SimpleNamespace(slug="fx", config=config, enabled_sources=lambda: sorted(
        k for k, v in accounts.items() if not k.startswith("_") and v.get("enabled", True)))


# ---------------------------------------------------------------- one predicate (M1)

def test_an_api_only_workspace_has_no_browser_sources():
    ws = _ws({"ga4": {"id": "1", "adapter": "api"}, "search_console": {"id": "s", "adapter": "api"},
              "open_seo": {"id": "o", "adapter": "api"}})
    assert sources.browser_sources(ws) == []


def test_api_false_and_a_browser_or_export_adapter_make_a_browser_source():
    ws = _ws({"ga4": {"id": "1", "adapter": "browser", "api": False}, "search_console": {"id": "s", "adapter": "browser"},
              "google_ads": {"id": "x", "adapter": "export"}, "business_profile": {"id": "b", "api": False}})
    assert sources.browser_sources(ws) == ["google_ads", "ga4", "search_console", "business_profile"]


def test_a_missing_adapter_is_the_schema_default_browser_and_a_disabled_source_does_not_count():
    """customer.v2.json defaults `adapter` to browser (workspace.open fills it), so a source with none is a browser
    source. A disabled account is never pulled."""
    ws = _ws({"ga4": {"id": "1"}, "search_console": {"id": "s", "adapter": "browser", "api": False, "enabled": False}})
    assert sources.browser_sources(ws) == ["ga4"]


def test_open_seo_and_its_companion_never_use_the_browser():
    ws = _ws({"open_seo": {"id": "o", "adapter": "browser"}})
    assert sources.browser_sources(ws) == []


@pytest.mark.parametrize("accounts, takes", [
    ({"ga4": {"id": "1", "adapter": "api"}}, False),
    ({"ga4": {"id": "1"}}, True),
    ({"ga4": {"id": "1", "adapter": "browser", "api": False}}, True),
])
def test_every_enforcement_point_agrees_with_the_predicate(accounts, takes, root):
    """seal's Chrome profile checks, doctor's sign-in items, identity.groups (the sign-in plist) all follow the one
    predicate, so they cannot disagree on an edited config."""
    from mseo import doctor, identity, seal, workspace
    from mseo.runner import schedule
    from tests.conftest import edit_config
    from tests.fakes import FakeKeychain

    def change(c):
        c["accounts"] = accounts

    edit_config(root, "fx", change)
    ws = workspace.open("fx", cwd=root, keychain=FakeKeychain())
    assert bool(sources.browser_sources(ws)) is takes
    assert bool(identity.groups(ws, ws.enabled_sources())) is takes
    assert schedule.takes_browser(ws) is takes
    assert bool(doctor._browser_profiles(ws)) is takes
    assert doctor.signs_in_by_browser(ws, "ga4") is takes
    assert bool(seal.chrome_checks(ws, root / "no-local-state")) is takes


# ---------------------------------------------------------------- the config refusal (install-wide: no Chrome class)

@pytest.mark.parametrize("acct, field, problem", [
    ({"id": "1", "adapter": "browser", "api": False}, "accounts.ga4.api", "api is false"),
    ({"id": "1", "adapter": "export", "api": False}, "accounts.ga4.adapter", "adapter is export"),
    ({"id": "1", "adapter": "browser"}, "accounts.ga4.adapter", "adapter is browser"),
    ({"id": "1", "api": False, "adapter": "api"}, "accounts.ga4.api", "api is false"),
])
def test_check_config_refuses_every_browser_path(acct, field, problem):
    ws = _ws({"ga4": acct})
    found = [p for p in sources.check_config(ws) if p.source == "ga4"]
    assert any(p.field == field and p.problem.startswith(problem) and "API-only" in p.problem for p in found), found
    assert all(p.fix for p in found)


def test_check_config_passes_an_api_only_workspace():
    ws = _ws({"ga4": {"id": "1", "adapter": "api"}, "open_seo": {"id": "o", "adapter": "browser"}})
    assert sources.check_config(ws) == []


def test_the_seal_refuses_a_browser_source_and_writes_nothing(root):
    from mseo import seal, workspace
    from tests.conftest import edit_config
    from tests.fakes import FakeKeychain

    def change(c):
        c["accounts"]["ga4"].update(adapter="browser", api=False)

    edit_config(root, "fx", change)
    ws = workspace.open("fx", cwd=root, keychain=FakeKeychain())
    res = seal.seal(ws, sync=None)
    assert res.code != 0 and res.record == {}
    assert any("accounts.ga4.api" in m and "API-only" in m for m in res.messages)
    assert not ws.path(".mseo", "seal.json").exists()


# ---------------------------------------------------------------- no fallback, loud failure (B2)

@pytest.fixture
def api_ws(root, tmp_path, monkeypatch):
    """fx sealed (no pull test faked) with its Google credential stored."""
    import datetime as dt

    from mseo import workspace
    from tests.fakes import FakeKeychain
    from tests.test_google_api_pull import CRED

    monkeypatch.setattr("mseo.doctor.today", lambda: dt.date(2026, 11, 9))
    return workspace.open("fx", keychain=FakeKeychain({("mseo.fx.google_oauth", "fx"): CRED}))


def _google_error(code, reason=None):
    err = {"code": code, "message": "no"}
    if reason:
        err["details"] = [{"reason": reason}]
    return code, {"error": err}


UNAVAILABLE = [("api disabled", _google_error(403, "SERVICE_DISABLED")),
               ("quota", _google_error(403, "rateLimitExceeded")), ("429", _google_error(429))]


@pytest.mark.parametrize("case, answer", UNAVAILABLE, ids=[u[0] for u in UNAVAILABLE])
def test_a_disabled_api_or_a_spent_quota_is_api_unavailable_and_never_falls_back(api_ws, case, answer):
    from mseo.adapters import api_pull
    from mseo.run import classes, record
    from tests.test_export_pull import W44
    from tests.test_google_api_pull import GA4_REPORT, FakeGoogle

    code, rec, _ = api_pull.pull(api_ws, "ga4", W44, transport=FakeGoogle(override={GA4_REPORT: answer}),
                                 sleep=lambda s: None)
    assert code != 0 and rec["status"] == "error" and rec["failure_class"] == "api_unavailable"
    assert rec.get("fallback_reason") is None and not api_pull.falls_back("ga4", rec)
    assert classes.CLASSES["api_unavailable"].effect == classes.STOP_RUN
    record.validate(rec)


def test_no_source_falls_back_to_the_browser():
    assert all(not src.fallback for src in sources.REGISTRY.values())


def test_a_weekly_job_stops_alerts_and_exits_non_zero_on_api_unavailable(api_ws, root, monkeypatch, tmp_path):
    """A mid-job quota: the source is api_unavailable, the job is refused, the operator is alerted before the outcome
    is written, the exit code is non-zero and no browser pull, browser lock or sign-in check ever runs."""
    from mseo.adapters import browser_pull
    from mseo.run import outcome
    from mseo.runner import cli as runner_cli
    from mseo.runner import lock, weekly
    from tests.test_runner import NO_SEAL_CHECK, NOW, rec

    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    edit = __import__("tests.conftest", fromlist=["edit_config"]).edit_config
    edit(root, "fx", lambda c: c.update(budget={"weekly_tokens": 100000}))
    from mseo import workspace
    ws = workspace.open("fx", keychain=api_ws.keychain)
    browser = []
    monkeypatch.setattr(browser_pull, "pull", lambda *a, **kw: browser.append(a) or (0, None, ""))
    monkeypatch.setattr(lock, "browser_lock", lambda **kw: (_ for _ in ()).throw(AssertionError("browser lock")))

    def pull(source):
        def go(ws, period, **kw):
            assert not kw.get("browser"), "the browser branch was entered"
            if source == "ga4":
                return rec(ws, source, "api_unavailable", 0, job_id=kw.get("job_id"))
            return rec(ws, source, "ok", 0, job_id=kw.get("job_id"))
        return go

    alerts = []
    out = weekly.run_job(ws, week="2026-W44", job_id=outcome.new_job_id(now=NOW), now=NOW,
                         pulls={s: pull(s) for s in ("search_console", "ga4", "google_ads", "open_seo")},
                         identity_check=lambda ws, **kw: (_ for _ in ()).throw(AssertionError("sign-in check")),
                         api_check=lambda ws: [], alert=lambda ws, o: alerts.append(o) or None, report=lambda *a, **k: "",
                         **NO_SEAL_CHECK)
    assert out["sources"]["ga4"] == "api_unavailable" and out["status"] == "refused"
    assert [a["status"] for a in alerts] == ["refused"]
    assert runner_cli.weekly_exit(out) != 0 and browser == []


def test_mseo_pull_exits_non_zero_and_never_runs_the_browser(api_ws, root, monkeypatch, capsys):
    import json

    from mseo import cli
    from mseo.adapters import api_pull, browser_pull
    from tests.test_runner import rec

    monkeypatch.setattr("mseo.seal.require_pull_ready", lambda ws: None)
    monkeypatch.setattr(api_pull, "pull", lambda ws, s, period, **kw: rec(ws, s, "api_unavailable", 0))
    monkeypatch.setattr(browser_pull, "pull", lambda *a, **kw: pytest.fail("the browser pull ran"))
    code = cli.main(["pull", "--workspace", "fx", "--source", "search_console", "--week", "2026-W44", "--json"],
                    keychain=api_ws.keychain)
    out = json.loads(capsys.readouterr().out)
    assert code != 0 and out["failure_class"] == "api_unavailable" and "api_fallback" not in out


def test_mseo_pull_refuses_a_browser_source(root, monkeypatch, capsys, dormant_browser):
    """A browser source (an edited or unsealed customer.json) is refused before any pull: no agent runs."""
    import json

    from mseo import cli
    from mseo.adapters import browser_pull
    from tests.conftest import edit_config
    from tests.fakes import FakeKeychain

    edit_config(root, "fx", lambda c: c["accounts"]["search_console"].update(adapter="browser", api=False))
    monkeypatch.setattr(browser_pull, "pull", lambda *a, **kw: pytest.fail("the browser pull ran"))
    code = cli.main(["pull", "--workspace", "fx", "--source", "search_console", "--week", "2026-W44", "--json"],
                    keychain=FakeKeychain())
    out = json.loads(capsys.readouterr().out)
    assert code != 0 and "API-only" in out["error"]


def test_doctor_reports_an_unavailable_api_as_failing_not_as_a_fallback(api_ws):
    from mseo import doctor, google_api

    item = doctor._proof_failure(api_ws, "ga4", google_api.ApiError("error", "quota hit", google_api.QUOTA))
    assert item["ok"] is False and item["cls"] == "api_unavailable"
    assert "fall back" not in item["detail"] and "fall back" not in (item.get("fix") or "")
    assert "fallback_reason" not in item


# ---------------------------------------------------------------- PULL scope without a pull test (B1)

PASS = {"status": "pass", "rows": []}


def _sealed_fx(root, chrome_state, **kw):
    from mseo import seal, workspace
    from tests.fakes import FakeKeychain
    from tests.test_seal import WP_ITEM

    ws = workspace.open("fx", keychain=FakeKeychain({WP_ITEM: {"site": "s", "user": "u", "app_password": "p"}}))
    kw.setdefault("live_test", lambda *_: dict(PASS))
    kw.setdefault("posture", lambda w: dict(POSTURE_PASS))
    return ws, seal.seal(ws, sync=None, chrome_state=chrome_state, **kw)


def test_an_api_only_seal_writes_no_pull_settings_runs_no_pull_test_and_is_pull_ready(root, chrome_state):
    from mseo import seal

    ran = []
    ws, res = _sealed_fx(root, chrome_state, pull_test=lambda *a: ran.append(a) or dict(PASS))
    assert ran == []  # a passed-in pull test (setup always asks for one) is not run: there is nothing to test
    assert res.record["pull_test"]["status"] == "not_applicable"
    assert res.record["pull_settings_sha256"] is None
    assert not ws.path(".claude", seal.PULL_SETTINGS).exists()
    assert seal.check_seal(ws, scope=seal.PULL) == []
    assert any(m.startswith("pull agent test: not_applicable") for m in res.messages)


def test_the_seal_removes_a_stale_pull_settings_file(root, chrome_state):
    from mseo import seal

    stale = root / "fx" / ".claude" / seal.PULL_SETTINGS
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text("{}")
    ws, _ = _sealed_fx(root, chrome_state)
    assert not stale.exists()


def test_a_pull_settings_file_planted_after_the_seal_makes_it_stale(root, chrome_state):
    from mseo import seal

    ws, _ = _sealed_fx(root, chrome_state)
    ws.path(".claude", seal.PULL_SETTINGS).write_text("{}")
    assert any(seal.PULL_SETTINGS in p for p in seal.check_seal(ws, scope=seal.PULL))


def test_not_applicable_is_accepted_only_while_the_workspace_has_no_browser_source(root, chrome_state, monkeypatch):
    from mseo import seal

    ws, res = _sealed_fx(root, chrome_state)
    assert seal._test_problems(ws, res.record, seal.PULL) == []
    monkeypatch.setattr(sources, "browser_sources", lambda w: ["ga4"])  # the same record, a browser source now
    assert any("pull test" in p for p in seal._test_problems(ws, res.record, seal.PULL))


def test_approve_carries_an_api_only_seal_forward(root, chrome_state):
    from mseo import seal
    from tests.conftest import edit_config

    ws, _ = _sealed_fx(root, chrome_state)
    edit_config(root, "fx", lambda c: c["accounts"]["ga4"].update(id="481516239"))
    from mseo import workspace
    ws = workspace.open("fx", keychain=ws.keychain)
    res = seal.seal(ws, approve=lambda text: True, chrome_state=chrome_state)
    assert res.approved, res.messages
    assert res.record["pull_test"]["status"] == "not_applicable"
    assert not ws.path(".claude", seal.PULL_SETTINGS).exists()
    assert seal.check_seal(ws, scope=seal.PULL) == []


def test_a_sibling_change_is_adopted_for_an_api_only_seal(root, chrome_state):
    import shutil

    from mseo import seal
    from tests.conftest import SYNTHETIC

    from tests.deny_list import as_deny_list

    ws, _ = _sealed_fx(root, chrome_state)
    as_deny_list(ws)
    shutil.copytree(SYNTHETIC / "fy", root / "fz")
    got = seal.adopt_siblings(ws)
    assert got["adopted"], got
    assert seal.check_seal(ws, scope=seal.PULL) == []


# ---------------------------------------------------------------- the no-tools proof replaces the live test (D1, D7)

POSTURE_PASS = {"status": "pass", "init_tools": [], "mcp_servers": []}


def _stream(tools=(), mcp=(), tool_use=False):
    import json

    events = [{"type": "system", "subtype": "init", "tools": list(tools), "mcp_servers": list(mcp),
               "apiKeySource": "none", "model": "m"}]
    if tool_use:
        events.append({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash"}]}})
    events.append({"type": "result", "result": "ok", "is_error": False})
    return "\n".join(json.dumps(e) for e in events)


def _runner(stdout, calls=None, code=0):
    def run(argv, *, cwd, env, timeout):
        if calls is not None:
            calls.append(argv)
        return SimpleNamespace(returncode=code, stdout=stdout, stderr="")
    return run


@pytest.fixture
def fx_ws(root):
    from mseo import workspace
    from tests.fakes import FakeKeychain

    return workspace.open("fx", keychain=FakeKeychain())


def test_the_draft_and_the_proof_run_the_same_argv(fx_ws):
    from mseo import posture
    from mseo.delivery import draft

    drafted, proved = [], []
    draft.run_sentences_agent(fx_ws, "write", runner=_runner(_stream(), drafted))
    posture.prove(fx_ws, runner=_runner(_stream(), proved))
    assert drafted == [posture.draft_argv(fx_ws, "write")]
    assert proved == [posture.draft_argv(fx_ws, posture.PROMPT)]
    assert drafted[0][0] == "claude" and drafted[0][drafted[0].index("--tools") + 1] == ""


def test_the_proof_passes_and_records_the_tool_flags_when_init_lists_no_tools_and_no_mcp_servers(fx_ws):
    from mseo import posture

    got = posture.prove(fx_ws, runner=_runner(_stream()))
    assert {k: got[k] for k in POSTURE_PASS} == POSTURE_PASS
    assert got["tool_flags"] == {"--setting-sources": "", "--strict-mcp-config": True, "--permission-mode": "dontAsk",
                                 "--tools": "", "--max-turns": "1"}


@pytest.mark.parametrize("stream, why", [
    (_stream(tools=["Bash"]), "Bash"),
    (_stream(mcp=[{"name": "claude-in-chrome", "status": "connected"}]), "claude-in-chrome"),
    (_stream(tool_use=True), "used a tool"),
])
def test_the_proof_fails_when_the_agent_had_a_tool_or_an_mcp_server(fx_ws, stream, why):
    from mseo import posture

    got = posture.prove(fx_ws, runner=_runner(stream))
    assert got["status"] == "fail" and why in got["why"]


def test_the_proof_is_an_error_when_the_agent_did_not_start(fx_ws):
    from mseo import posture

    got = posture.prove(fx_ws, runner=_runner("", code=1))
    assert got["status"] == "error" and got["why"]


def _init_stream(**init):
    import json

    events = [{"type": "system", "subtype": "init", "apiKeySource": "none", "model": "m", **init},
              {"type": "result", "result": "ok", "is_error": False}]
    return "\n".join(json.dumps(e) for e in events)


_MISSING = object()


@pytest.mark.parametrize("key", ["tools", "mcp_servers"])
@pytest.mark.parametrize("value", [_MISSING, None, "Bash", {"name": "Bash"}, 0])
def test_the_proof_is_an_error_when_init_does_not_list_tools_and_mcp_servers(fx_ws, key, value):
    """An init event of an unexpected shape proves nothing: it must not read as "no tools loaded"."""
    from mseo import posture

    init = {"tools": [], "mcp_servers": []}
    if value is _MISSING:
        init.pop(key)
    else:
        init[key] = value
    got = posture.prove(fx_ws, runner=_runner(_init_stream(**init)))
    assert got["status"] == "error" and key in got["why"], got


def test_an_api_only_seal_records_the_posture_in_place_of_the_live_test(root, chrome_state):
    from mseo import seal

    ran = []
    ws, res = _sealed_fx(root, chrome_state, live_test=lambda *a: ran.append(a) or dict(PASS),
                         posture=lambda w: dict(POSTURE_PASS))
    assert ran == []  # the 14-row Bash agent never starts for an API-only workspace
    assert res.code == 0, res.messages
    assert res.record["live_test"]["status"] == "not_applicable"
    assert res.record["agent_posture"] == POSTURE_PASS
    assert seal.check_seal(ws) == [] and seal.check_seal(ws, scope=seal.PULL) == []
    assert any(m.startswith("agent posture: pass") for m in res.messages)


@pytest.mark.parametrize("given, code", [(None, 1), ({"status": "fail", "why": "tools loaded: Bash"}, 3)])
def test_a_posture_that_did_not_pass_blocks_strict_and_pull(root, chrome_state, given, code):
    from mseo import seal

    ws, res = _sealed_fx(root, chrome_state, posture=None if given is None else (lambda w: dict(given)))
    assert res.code == code, res.messages
    for scope in seal.SCOPES:
        assert any("agent posture" in p for p in seal.check_seal(ws, scope=scope)), scope


POSTURE_ERROR = {"status": "error", "why": "the agent timed out after 120 s"}


def test_an_errored_posture_proof_keeps_the_previous_seal(root, chrome_state):
    """A proof that could not run (timeout, no init event, no CLI) proves nothing: the good seal on disk stays, still
    PULL-current, and the seal exits 3 asking to seal again."""
    from mseo import seal

    ws, first = _sealed_fx(root, chrome_state, posture=lambda w: dict(POSTURE_PASS))
    assert first.code == 0, first.messages
    before = ws.path(".mseo", "seal.json").read_bytes()
    _, again = _sealed_fx(root, chrome_state, posture=lambda w: dict(POSTURE_ERROR))
    assert again.code == 3 and any("seal again" in m for m in again.messages), again.messages
    assert ws.path(".mseo", "seal.json").read_bytes() == before
    assert seal.check_seal(ws, scope=seal.PULL) == [] and seal.check_seal(ws) == []


def test_an_errored_posture_proof_is_tried_once_more_before_it_gives_up(root, chrome_state):
    from mseo import seal

    answers = [dict(POSTURE_ERROR), dict(POSTURE_PASS)]
    ws, res = _sealed_fx(root, chrome_state, posture=lambda w: answers.pop(0))
    assert res.code == 0 and answers == [], res.messages
    assert res.record["agent_posture"]["status"] == "pass" and res.record["agent_posture"]["tries"] == 2
    assert seal.check_seal(ws, scope=seal.PULL) == []


def test_a_first_seal_whose_posture_proof_errored_writes_nothing(root, chrome_state):
    from mseo import seal

    ws, res = _sealed_fx(root, chrome_state, posture=lambda w: dict(POSTURE_ERROR))
    assert res.code == 3 and not ws.path(".mseo", "seal.json").exists()
    assert all("no seal" in p for p in seal.check_seal(ws, scope=seal.PULL))


def test_a_failed_posture_proof_still_replaces_a_good_seal(root, chrome_state):
    """A fail is a real negative result: it is written, and the workspace stops being current."""
    from mseo import seal

    ws, _ = _sealed_fx(root, chrome_state, posture=lambda w: dict(POSTURE_PASS))
    _, res = _sealed_fx(root, chrome_state, posture=lambda w: {"status": "fail", "why": "tools loaded: Bash"})
    assert res.code == 3
    assert seal._read_record(ws)["agent_posture"]["status"] == "fail"
    assert any("agent posture" in p for p in seal.check_seal(ws, scope=seal.PULL))


def test_a_live_test_pass_without_a_posture_record_is_not_current_for_an_api_only_workspace(root, chrome_state):
    from mseo import seal

    ws, res = _sealed_fx(root, chrome_state, posture=lambda w: dict(POSTURE_PASS))
    record = {**res.record, "live_test": dict(PASS)}
    record.pop("agent_posture")
    assert any("agent posture" in p for p in seal._test_problems(ws, record, seal.STRICT))


def test_cli_seal_runs_the_posture_proof_and_skip_live_test_records_it_skipped(root, monkeypatch):
    import json

    from mseo import cli, live_test, posture, seal
    from tests.fakes import FakeKeychain

    calls = []
    monkeypatch.setattr(posture, "prove", lambda ws: calls.append(ws.slug) or dict(POSTURE_PASS))
    monkeypatch.setattr(live_test, "run", lambda *a: pytest.fail("the live test must not run"))
    monkeypatch.setitem(seal.seal.__kwdefaults__, "sync", None)
    base = ["workspace", "seal", "--workspace", "fx", "--json"]
    cli.main(base + ["--skip-live-test"], keychain=FakeKeychain())
    rec = json.loads((root / "fx" / ".mseo" / "seal.json").read_text())
    assert calls == [] and rec["agent_posture"]["status"] == "skipped"
    cli.main(base, keychain=FakeKeychain())
    rec = json.loads((root / "fx" / ".mseo" / "seal.json").read_text())
    assert calls == ["fx"] and rec["agent_posture"]["status"] == "pass"


# ---------------------------------------------------------------- one spawn point and the lint (B3, M4)

def test_the_browser_agent_refuses_an_api_only_workspace_before_it_starts(fx_ws):
    from mseo.browser import run as browser_run

    started = []
    with pytest.raises(browser_run.NoBrowserSource, match="API-only"):
        browser_run.run_agent(fx_ws, "x", runner=lambda *a, **k: started.append(a), require_seal=False)
    assert started == []


@pytest.mark.parametrize("flag", ["--live", "--sign-in"])
def test_doctor_live_and_sign_in_refuse_an_api_only_workspace(root, monkeypatch, capsys, flag):
    import json

    from mseo import cli, doctor
    from tests.conftest import seal_for_tests
    from tests.fakes import FakeKeychain

    seal_for_tests(root)
    monkeypatch.setattr(doctor, "run_agent_checks", lambda *a: pytest.fail("no agent check may start"))
    code = cli.main(["doctor", "--workspace", "fx", flag, "--json"], keychain=FakeKeychain())
    out = json.loads(capsys.readouterr().out)
    assert code == 3 and out["status"] == "error" and "API-only" in out["error"]


APPROVED_CLAUDE_SITES = {"mseo/posture.py", "mseo/live_test.py", "mseo/browser/run.py", "mseo/agent_login.py"}


def claude_spawn_sites(package_root) -> list[str]:
    """Every place in the package that builds a `claude` command: a list or tuple whose first item is "claude", a
    `which("claude")` lookup, or a string that starts like a `claude` command line."""
    import ast
    import re

    found = []
    for path in sorted(package_root.rglob("*.py")):
        rel = path.relative_to(package_root.parent).as_posix()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            hit = False
            if isinstance(node, (ast.List, ast.Tuple)) and node.elts:
                first = node.elts[0]
                hit = isinstance(first, ast.Constant) and first.value == "claude"
            elif isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", "")) == "which":
                hit = any(isinstance(a, ast.Constant) and a.value == "claude" for a in node.args)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                hit = bool(re.match(r"claude\s+-", node.value))
            if hit:
                found.append(f"{rel}:{node.lineno}")
    return found


def test_no_claude_command_is_built_outside_the_approved_sites():
    from pathlib import Path

    import mseo

    sites = claude_spawn_sites(Path(mseo.__file__).parent)
    assert sites, "the lint found no site at all: it is not looking at the package"
    stray = [s for s in sites if s.split(":")[0] not in APPROVED_CLAUDE_SITES]
    assert stray == [], f"a `claude` command is built outside the approved spawn points: {stray}"


def test_the_spawn_lint_catches_a_new_site(tmp_path):
    pkg = tmp_path / "mseo"
    pkg.mkdir()
    (pkg / "rogue.py").write_text('import shutil\nARGV = ["claude", "-p", "x"]\nW = shutil.which("claude")\n'
                                  'S = "claude -p hi"\n')
    assert claude_spawn_sites(pkg) == ["mseo/rogue.py:2", "mseo/rogue.py:3", "mseo/rogue.py:4"]


@pytest.mark.parametrize("command", ["claude -p check", "/usr/local/bin/claude --print x"])
def test_the_ai_check_command_may_not_be_claude(fx_ws, command):
    from mseo import aivis

    ran = []
    with pytest.raises(aivis.AnswersInvalid, match="claude"):
        aivis.answers_from_command(fx_ws, command, runner=lambda argv, text: ran.append(argv) or "[]")
    assert ran == []


# ---------------------------------------------------------------- signing: the no-tools proof in place of row 13 (D7)

def _signed_fx(root, chrome_state, monkeypatch, mode="auto", **kw):
    from mseo import signing

    monkeypatch.setenv(signing.ENV, mode)
    return _sealed_fx(root, chrome_state, **kw)


def test_auto_signs_an_api_only_seal_whose_agent_posture_passed(root, chrome_state, monkeypatch):
    from mseo import seal, signing

    ws, res = _signed_fx(root, chrome_state, monkeypatch)
    assert res.code == 0, res.messages
    key = signing.get_key(ws.keychain)
    assert signing.verify(res.record, key)
    marker = signing.read_marker("fx")
    assert marker["signed"] is True and marker["probe"]["criterion"] == "agent_posture" and marker["probe"]["ok"]
    assert seal.check_seal(ws) == [] and seal.check_seal(ws, scope=seal.PULL) == []
    line = next(m for m in res.messages if m.startswith("seal signing:"))
    assert "agent posture passed" in line and "row 13" not in line


def test_auto_leaves_an_api_only_seal_unsigned_while_the_proof_did_not_run(root, chrome_state, monkeypatch):
    ws, res = _signed_fx(root, chrome_state, monkeypatch, posture=None)
    assert "signature" not in res.record
    assert res.signing["signed"] is False and "agent posture did not run" in res.signing["reason"]


def test_a_signed_api_only_workspace_is_never_unsigned_silently(root, chrome_state, monkeypatch):
    from mseo import signing

    ws, _ = _signed_fx(root, chrome_state, monkeypatch)
    _, res = _signed_fx(root, chrome_state, monkeypatch, posture=None)  # auto, proof skipped: stays signed, loudly
    assert res.signing["signed"] is True
    assert any(m.startswith("warning:") and "agent posture did not run" in m for m in res.messages), res.messages
    monkeypatch.setenv(signing.ENV, "off")
    _, res = _signed_fx(root, chrome_state, monkeypatch, mode="off")
    assert res.code == 3 and any(signing.UNSIGN_FLAG in m for m in res.messages)
    assert signing.is_signed(signing.read_marker("fx"))


def test_doctor_and_the_signing_command_name_the_agent_posture(root, chrome_state, monkeypatch):
    from mseo import signing

    ws, _ = _signed_fx(root, chrome_state, monkeypatch)
    line = signing.summary(signing.status(ws))
    assert "agent posture: passed" in line and "row 13" not in line


# ---------------------------------------------------------------- D2 at run time, not only at seal time

def _pre_release_browser_seal(root, chrome_state):
    """fx sealed while its GA4 source was on the browser (`api: false, adapter: browser`), the way a seal written
    before the API-only release looks: the live and pull tests passed. The API-only refusal is lifted only while the
    seal is written, so every later check runs as it does on the operator's machine."""
    from mseo import seal, workspace
    from tests.conftest import edit_config
    from tests.fakes import FakeKeychain

    edit_config(root, "fx", lambda c: c["accounts"]["ga4"].update(adapter="browser", api=False))
    ws = workspace.open("fx", keychain=FakeKeychain())
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(sources, "api_only_problems", lambda w: [])
        res = seal.seal(ws, live_test=lambda *_: dict(PASS), pull_test=lambda *_: dict(PASS), sync=None,
                        chrome_state=chrome_state)
    assert res.record["live_test"]["status"] == "pass" and res.record["pull_test"]["status"] == "pass"
    assert ws.path(".mseo", "seal.json").exists()
    return workspace.open("fx", keychain=FakeKeychain())


def test_a_pre_release_seal_on_a_browser_source_is_not_current(root, chrome_state):
    from mseo import seal

    ws = _pre_release_browser_seal(root, chrome_state)
    for scope in seal.SCOPES:
        problems = seal.check_seal(ws, scope=scope)
        assert any("accounts.ga4.adapter" in p and "adapter to api" in p and "API-only" in p for p in problems), scope


def test_the_weekly_job_is_seal_blocked_on_a_pre_release_browser_seal_and_starts_no_agent(root, chrome_state,
                                                                                             tmp_path, monkeypatch):
    from mseo.browser import run as browser_run
    from mseo.run import outcome
    from mseo.runner import weekly
    from tests.test_runner import NOW

    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    ws = _pre_release_browser_seal(root, chrome_state)
    started = []
    monkeypatch.setattr(browser_run, "run_agent", lambda *a, **kw: started.append(a) or pytest.fail("run_agent"))
    out = weekly.run_job(ws, week="2026-W44", job_id=outcome.new_job_id(now=NOW), now=NOW,
                         identity_check=lambda w, **kw: started.append("identity") or pytest.fail("identity check"),
                         api_check=lambda w: [], alert=lambda w, o: None, report=lambda *a, **k: "")
    assert out["status"] == "refused" and out["sources"] == {"_job": "seal_blocked"}, out.get("error")
    assert "accounts.ga4" in out["error"] and started == []
