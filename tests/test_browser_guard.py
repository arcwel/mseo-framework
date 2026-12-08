"""The Chrome guard: a PreToolUse hook in the sealed pull settings that stops a pull agent from opening a page off the
Google hosts it needs, before the request leaves (the attest check only finds it after the run)."""

import io
import json

import pytest

from mseo import seal
from mseo.browser import guard

NAV = "mcp__claude-in-chrome__navigate"
COMPUTER = "mcp__claude-in-chrome__computer"


def decide(tool, inp):
    out = io.StringIO()
    code = guard.main(io.StringIO(json.dumps({"tool_name": tool, "tool_input": inp})), out)
    text = out.getvalue()
    return code, (json.loads(text)["hookSpecificOutput"]["permissionDecision"] if text else "pass")


@pytest.mark.parametrize("url", ["https://ads.google.com/aw/overview", "ads.google.com/aw", "back", "forward",
                                 "https://accounts.google.com/", "about:blank"])
def test_navigate_to_a_needed_google_host_passes(url):
    assert decide(NAV, {"url": url, "tabId": 1}) == (0, "pass")


@pytest.mark.parametrize("url", ["https://evil.example/?q=secret", "evil.example", "http://ads.google.com/",
                                 "https://sites.google.com/x", "https://ads.google.com@evil.example/",
                                 "javascript:alert(1)", "data:text/html,hi", "", None, 5])
def test_navigate_anywhere_else_is_denied(url):
    assert decide(NAV, {"url": url, "tabId": 1}) == (0, "deny")


@pytest.mark.parametrize("text", ["https://evil.example/x", "evil.example", "go to http://x.test now",
                                  "evil.example/path?q=1"])
def test_typing_an_off_site_address_is_denied(text):
    assert decide(COMPUTER, {"action": "type", "text": text}) == (0, "deny")


@pytest.mark.parametrize("inp", [{"action": "type", "text": "October 2026 report"},
                                 {"action": "type", "text": "agent.fx@gmail.com"},
                                 {"action": "type", "text": "https://ads.google.com/aw/reporting"},
                                 {"action": "left_click", "coordinate": [10, 10]},
                                 {"action": "screenshot"}])
def test_ordinary_page_actions_pass(inp):
    assert decide(COMPUTER, inp) == (0, "pass")


def test_other_tools_pass():
    assert decide("mcp__claude-in-chrome__read_page", {"tabId": 1}) == (0, "pass")


@pytest.mark.parametrize("raw", ["", "not json", "[]", '{"tool_name": "mcp__claude-in-chrome__navigate"}'])
def test_a_malformed_hook_input_is_denied(raw):
    out = io.StringIO()
    assert guard.main(io.StringIO(raw), out) == 0
    assert json.loads(out.getvalue())["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_the_pull_settings_run_the_guard_before_navigate_and_computer(root):
    base = seal.generate_settings("fx", root)
    pull = seal.generate_pull_settings(base)
    (entry,) = pull["hooks"]["PreToolUse"]
    assert NAV in entry["matcher"] and COMPUTER in entry["matcher"]
    cmd = entry["hooks"][0]["command"]
    assert "-P" in cmd and "mseo.browser.guard" in cmd
    assert "hooks" not in base  # interactive workspace sessions are not affected


def test_a_seal_whose_pull_settings_predate_the_guard_is_stale(root):
    from tests.fakes import FakeKeychain
    from mseo import workspace
    ws = workspace.open("fx", keychain=FakeKeychain())
    pull = ws.path(".claude", seal.PULL_SETTINGS)
    pull.parent.mkdir(parents=True, exist_ok=True)
    pull.write_text(json.dumps({"permissions": {}}))
    assert any("Chrome guard" in p for p in seal._guard_problems(ws))
    pull.write_text(json.dumps(seal._settings_for(ws)[1]))
    assert seal._guard_problems(ws) == []


# ---------------------------------------------------------------- review follow-up

def decide_with(tool, inp, argv):
    out = io.StringIO()
    code = guard.main(io.StringIO(json.dumps({"tool_name": tool, "tool_input": inp})), out, argv=argv)
    text = out.getvalue()
    return code, (json.loads(text)["hookSpecificOutput"]["permissionDecision"] if text else "pass")


@pytest.mark.parametrize("text", ["cmd+l", "ctrl+l", "alt+d", "F6", "cmd+t", "ctrl+t", "cmd+n", "ctrl+k",
                                  "cmd+shift+n", "ctrl+L"])
def test_a_key_that_focuses_the_address_bar_or_opens_a_window_is_denied(text):
    assert decide(COMPUTER, {"action": "key", "text": text}) == (0, "deny")


@pytest.mark.parametrize("text", ["Enter", "Escape", "Tab", "cmd+a", "ctrl+c", "Down"])
def test_ordinary_keys_pass(text):
    assert decide(COMPUTER, {"action": "key", "text": text}) == (0, "pass")


@pytest.mark.parametrize("text", ["https://www.acme-roofing.com/services", "acme-roofing.com",
                                  "www.acme-roofing.com/contact"])
def test_typing_the_customer_s_own_site_passes(text):
    argv = ["--typed-host", "acme-roofing.com"]
    assert decide_with(COMPUTER, {"action": "type", "text": text}, argv) == (0, "pass")
    assert decide_with(NAV, {"url": "https://acme-roofing.com/"}, argv) == (0, "deny")  # typing only, never navigate


def test_a_navigate_that_carries_an_off_site_continue_url_is_denied():
    url = "https://accounts.google.com/ServiceLogin?continue=https%3A%2F%2Fevil.example%2Fx"
    assert decide(NAV, {"url": url}) == (0, "deny")
    ok = "https://accounts.google.com/ServiceLogin?continue=https%3A%2F%2Fads.google.com%2Faw"
    assert decide(NAV, {"url": ok}) == (0, "pass")


def test_a_crash_inside_the_guard_blocks_with_exit_2(monkeypatch):
    def boom(_):
        raise RuntimeError("x")
    monkeypatch.setattr(guard, "decide", boom)
    out = io.StringIO()
    assert guard.main(io.StringIO("{}"), out) == 2


def test_the_hook_command_blocks_when_the_guard_process_itself_fails(root):
    pull = seal.generate_pull_settings(seal.generate_settings("fx", root), typed_hosts=["acme-roofing.com"])
    cmd = pull["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert cmd.endswith("|| exit 2") and "--typed-host acme-roofing.com" in cmd


def test_a_guard_whose_interpreter_is_gone_is_stale(root):
    from mseo import workspace
    from tests.fakes import FakeKeychain
    ws = workspace.open("fx", keychain=FakeKeychain())
    pull = seal.generate_pull_settings(seal.generate_settings("fx", root))
    entry = pull["hooks"]["PreToolUse"][0]["hooks"][0]
    entry["command"] = entry["command"].replace(entry["command"].split(" -P ")[0], "/nonexistent/python")
    path = ws.path(".claude", seal.PULL_SETTINGS)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(pull))
    assert any("interpreter" in p for p in seal._guard_problems(ws))


# ---------------------------------------------------------------- end-to-end test follow-up (2026-11-14)

SITE = ["--typed-host", "acme-roofing.com"]
SHEET_ID = "1FixtureSheetIdForTests-00000000000000000000"
SHEET = ["--sheet", SHEET_ID]


@pytest.mark.parametrize("url", [
    "https://search.google.com/search-console/performance/search-analytics?resource_id=https%3A%2F%2Facme-roofing.com"
    "%2F&start_date=20261102&end_date=20261108",
    "https://search.google.com/search-console?resource_id=https://www.acme-roofing.com/",
    "https://search.google.com/search-console?resource_id=sc-domain:acme-roofing.com",
])
def test_search_console_may_carry_the_customer_s_own_site_in_its_query(url):
    assert decide_with(NAV, {"url": url}, SITE) == (0, "pass")
    assert decide(NAV, {"url": url.replace("acme-roofing.com", "evil.example")}) == (0, "deny") \
        or "sc-domain" in url  # a bare domain is not a URL: nothing to redirect to


def test_the_customer_s_site_in_a_query_does_not_unlock_other_off_site_urls():
    url = "https://search.google.com/search-console?resource_id=https%3A%2F%2Facme-roofing.com%2F&next=https%3A%2F%2Fevil.example"
    assert decide_with(NAV, {"url": url}, SITE) == (0, "deny")


@pytest.mark.parametrize("path", [f"/spreadsheets/d/{SHEET_ID}/edit",
                                  f"/spreadsheets/d/{SHEET_ID}/export?format=csv&gid=0"])
def test_the_configured_ads_sheet_may_be_opened(path):
    assert decide_with(NAV, {"url": "https://docs.google.com" + path}, SHEET) == (0, "pass")
    assert decide(NAV, {"url": "https://docs.google.com" + path}) == (0, "deny")  # no sheet configured


@pytest.mark.parametrize("url", ["https://docs.google.com/spreadsheets/d/OTHERSHEET/edit",
                                 f"https://docs.google.com/spreadsheets/d/{SHEET_ID}x/edit",
                                 "https://docs.google.com/document/d/abc/edit",
                                 f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/edit?continue=https%3A%2F%2Fevil.example",
                                 f"http://docs.google.com/spreadsheets/d/{SHEET_ID}/edit",
                                 f"https://docs.google.com.evil.example/spreadsheets/d/{SHEET_ID}/edit"])
def test_any_other_docs_page_is_denied(url):
    assert decide_with(NAV, {"url": url}, SHEET) == (0, "deny")


def test_the_seal_passes_the_site_and_the_sheet_to_the_guard(root):
    pull = seal.generate_pull_settings(seal.generate_settings("fx", root), typed_hosts=["acme-roofing.com"],
                                       sheets=[SHEET_ID])
    cmd = pull["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert "--typed-host acme-roofing.com" in cmd and f"--sheet {SHEET_ID}" in cmd


def test_a_guard_sealed_with_other_arguments_is_stale(root):
    from tests.fakes import FakeKeychain
    from mseo import workspace
    ws = workspace.open("fx", keychain=FakeKeychain())
    pull = ws.path(".claude", seal.PULL_SETTINGS)
    pull.parent.mkdir(parents=True, exist_ok=True)
    _, current = seal._settings_for(ws)
    pull.write_text(json.dumps(current))
    assert seal._guard_problems(ws) == []
    old = json.loads(json.dumps(current))
    old["hooks"]["PreToolUse"][0]["hooks"][0]["command"] += " --typed-host other.example"
    pull.write_text(json.dumps(old))
    assert any("re-seal" in p for p in seal._guard_problems(ws))


# ---------------------------------------------------------------- security review follow-up

@pytest.mark.parametrize("tail", ["/../../../document/d/EVIL", "/%2e%2e/%2e%2e/%2e%2e/document/d/EVIL",
                                  "/..%2f..%2f..%2fdocument/d/EVIL", "/./../x", "/;/x", "/edit;x=1", "/a//b"])
def test_a_sheet_url_cannot_walk_out_of_the_sheet(tail):
    url = f"https://docs.google.com/spreadsheets/d/{SHEET_ID}{tail}"
    assert decide_with(NAV, {"url": url}, SHEET) == (0, "deny")


def test_four_levels_of_encoding_cannot_hide_an_off_site_url():
    url = "https://ads.google.com/aw?u=https%2525253A%2525252F%2525252Fevil.example"
    assert decide(NAV, {"url": url}) == (0, "deny")


@pytest.mark.parametrize("inner", ["https://acme-roofing.com:8080/", "https://acme-roofing.com/leak/data",
                                   "http://acme-roofing.com/"])
def test_the_site_in_a_query_must_be_its_bare_https_root(inner):
    url = "https://search.google.com/search-console?resource_id=" + inner
    assert decide_with(NAV, {"url": url}, SITE) == (0, "deny")


def test_a_non_string_site_does_not_crash_the_seal_check(root):
    from types import SimpleNamespace
    assert seal._site_hosts(SimpleNamespace(config={"business": {"site": 123}})) == []


def test_a_guard_sealed_by_another_interpreter_is_still_current(root, monkeypatch):
    """The installed tool's watchdog runs another Python than the checkout that sealed: only the arguments count."""
    from tests.fakes import FakeKeychain
    from mseo import workspace
    ws = workspace.open("fx", keychain=FakeKeychain())
    pull = ws.path(".claude", seal.PULL_SETTINGS)
    pull.parent.mkdir(parents=True, exist_ok=True)
    pull.write_text(json.dumps(seal._settings_for(ws)[1]))
    monkeypatch.setattr("sys.executable", "/usr/bin/true")
    assert seal._guard_problems(ws) == []
