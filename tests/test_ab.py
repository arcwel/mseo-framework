"""mseo/browser/ab.py: the deterministic agent-browser driver (no LLM in the loop)."""

from __future__ import annotations

import json
import subprocess

import pytest

from mseo.browser import ab


class FakeAB:
    """Answers agent-browser argv with canned JSON envelopes and keeps every argv it saw."""

    def __init__(self, answers=None, *, missing=False):
        self.seen: list[list[str]] = []
        self.answers = answers or {}
        self.missing = missing

    def __call__(self, argv, *, timeout):
        if self.missing:
            raise FileNotFoundError(argv[0])
        self.seen.append(argv)
        cmd = ab.command_of(argv)
        out = next((v for k, v in self.answers.items() if tuple(cmd[:len(k)]) == k), {"success": True, "data": {}})
        if callable(out):
            out = out(argv)
        return subprocess.CompletedProcess(argv, 0 if out.get("success") else 1, json.dumps(out), "")


def test_every_call_names_the_session_attaches_and_asks_for_json():
    fake = FakeAB()
    ab.Driver("mseo-fx-ads", runner=fake).call("get", "url")
    argv = fake.seen[0]
    assert argv[0] == ab.BIN and "--json" in argv and "--auto-connect" in argv
    assert argv[argv.index("--session") + 1] == "mseo-fx-ads"
    assert ab.command_of(argv) == ["get", "url"]


def test_a_local_guard_that_refuses_the_attach_is_unavailable_so_the_agent_tier_runs():
    """Live 2026-11-24: a wrapper on PATH refused --auto-connect with exit 3, its envelope on stderr only. That is
    the attach tier saying no, not a page step failing: the caller must hand the pull to the agent."""
    refusal = ('{"success":false,"error":"blocked: attaching to the real Chrome (--auto-connect) makes Chrome show an '
               'Allow prompt. Use the default persistent profile (plain agent-browser) or Claude in Chrome."}')

    def guard(argv, *, timeout):
        return subprocess.CompletedProcess(argv, 3, "", refusal)

    with pytest.raises(ab.Unavailable, match="blocked: attaching"):
        ab.Driver("s", runner=guard).call("tab", "new", "--label", ab.TAB, "https://myaccount.google.com/")


def test_a_chrome_that_is_not_reachable_is_unavailable_not_a_failure():
    fake = FakeAB({("tab", "list"): {"success": False, "error": "Auto-launch failed: Chrome is waiting for "
                                     "remote-debugging approval on port 9222."}})
    with pytest.raises(ab.Unavailable, match="remote-debugging approval"):
        ab.Driver("s", runner=fake).call("tab", "list")


def test_no_agent_browser_on_the_machine_is_unavailable():
    with pytest.raises(ab.Unavailable, match="not installed"):
        ab.Driver("s", runner=FakeAB(missing=True)).call("get", "url")


def test_a_failed_step_after_attaching_is_a_step_error_with_the_command():
    fake = FakeAB({("wait",): {"success": False, "error": "Timeout 30000ms waiting for text"}})
    with pytest.raises(ab.StepFailed, match="wait.*Timeout"):
        ab.Driver("s", runner=fake).call("wait", "--text", "Total")


def test_page_opens_its_own_tab_reads_url_and_text_and_closes_the_tab():
    fake = FakeAB({("get", "url"): {"success": True, "data": {"url": "https://myaccount.google.com/"}},
                   ("read",): {"success": True, "data": {"content": "Welcome, Ops\nops@example.com"}}})
    d = ab.Driver("s", runner=fake)
    page = d.page("https://myaccount.google.com/", wait_url="https://myaccount.google.com/**")
    assert page == {"url": "https://myaccount.google.com/", "text": "Welcome, Ops\nops@example.com"}
    cmds = [ab.command_of(a)[:2] for a in fake.seen]
    assert cmds[1] == ["tab", "new"] and cmds[-1] == ["tab", "close"]
    assert ["wait", "--url"] in cmds
    assert ab.command_of(fake.seen[1])[-1] == "https://myaccount.google.com/"


def test_the_tab_is_closed_even_when_a_step_fails():
    fake = FakeAB({("wait",): {"success": False, "error": "Timeout"}})
    with pytest.raises(ab.StepFailed):
        ab.Driver("s", runner=fake).page("https://x.test/", wait_text="Total")
    assert ab.command_of(fake.seen[-1])[:2] == ["tab", "close"]


def test_the_trail_records_each_command_and_its_result_for_the_run_record():
    fake = FakeAB({("wait",): {"success": False, "error": "Timeout"}})
    d = ab.Driver("s", runner=fake)
    d.call("get", "url")
    with pytest.raises(ab.StepFailed):
        d.call("wait", "--text", "x")
    assert d.trail[0] == {"command": ["get", "url"], "ok": True, "error": None}
    assert d.trail[1]["ok"] is False and "Timeout" in d.trail[1]["error"]


def test_snapshot_text_is_what_the_extractors_read():
    assert ab.snapshot_text({"url": "https://myaccount.google.com/", "text": "a@b.co"}) == \
        "URL: https://myaccount.google.com/\n---\na@b.co"


def test_a_leftover_run_tab_is_closed_before_a_new_one_opens():
    fake = FakeAB()
    ab.Driver("s", runner=fake).page("https://x.test/")
    cmds = [ab.command_of(a)[:2] for a in fake.seen]
    assert cmds[0] == ["tab", "close"] and cmds[1] == ["tab", "new"]
