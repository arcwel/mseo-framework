"""Audit 2026-11-22 H2: a new customer folder must not block every other customer's run until each is re-sealed.

An allow-list (/3) seal names no sibling, so a new folder changes nothing for it. A deny-list (/2) seal still on disk
during the migration is updated by `seal.adopt_siblings`, which swaps the sibling deny rules for the current folder
list, carrying the live and pull tests forward, and only when the sealed settings are otherwise untouched. The weekly
job and `workspace new` call it. The `ws` fixture here is fx with a /2 seal; fy keeps its /3 seal."""

from __future__ import annotations

import datetime as dt
import json
import shutil
import sys

import pytest

from mseo import cli, seal, workspace
from mseo.exits import EXIT_OK
from mseo.run import outcome
from mseo.runner import weekly
from tests.conftest import SYNTHETIC, seal_for_tests
from tests.deny_list import as_deny_list, v2_settings
from tests.fakes import FakeKeychain

NOW = dt.datetime(2026, 11, 9, 14, 0, tzinfo=dt.timezone.utc)


@pytest.fixture
def ws(root, monkeypatch):
    monkeypatch.setenv("MSEO_STATE_DIR", str(root.parent / "state"))
    seal_for_tests(root)
    w = workspace.open("fx", keychain=FakeKeychain())
    as_deny_list(w)
    return w


def _settings(ws, name="settings.json") -> dict:
    return json.loads(ws.path(".claude", name).read_text())


def _record(ws) -> dict:
    return json.loads(ws.path(".mseo", "seal.json").read_text())


def _add_customer(root, slug="acme-dental"):
    (root / slug).mkdir()
    return slug


def test_a_new_sibling_is_denied_without_a_new_live_test(ws, root):
    before = _record(ws)
    new = _add_customer(root)
    assert any("sibling set changed" in p for p in seal.check_seal(ws))  # still a block until the deny is written
    got = seal.adopt_siblings(ws)
    assert got["adopted"], got
    assert seal.check_seal(ws) == []
    after = _record(ws)
    assert new in after["siblings"] and after["live_test"] == before["live_test"]
    assert after["sealed_at"] == before["sealed_at"] and after["siblings_adopted_at"]
    assert not ws.path(".claude", seal.PULL_SETTINGS).exists()  # API-only: no pull settings file to rewrite
    for name in ("settings.json",):
        s = _settings(ws, name)
        assert f"Read(/{root / new}/**)" in s["permissions"]["deny"]
        assert str(root / new) in s["sandbox"]["filesystem"]["denyRead"]


def test_the_adopted_settings_are_what_a_full_seal_would_write(ws, root):
    _add_customer(root)
    seal.adopt_siblings(ws)
    settings, _ = seal._settings_for(ws)
    assert _settings(ws) == v2_settings(settings, seal.siblings("fx", root), seal._spellings(root))


def test_a_removed_sibling_is_adopted_too(ws, root):
    shutil.rmtree(root / "fy")
    assert seal.adopt_siblings(ws)["adopted"] and seal.check_seal(ws) == []
    assert not any("/fy/" in r for r in _settings(ws)["permissions"]["deny"])


def test_edited_settings_are_never_adopted(ws, root):
    _add_customer(root)
    path = ws.path(".claude", "settings.json")
    s = json.loads(path.read_text())
    s["permissions"]["deny"].remove("mcp__*")
    path.write_text(json.dumps(s))
    record = ws.path(".mseo", "seal.json").read_bytes()
    got = seal.adopt_siblings(ws)
    assert not got["adopted"] and "changed since the seal" in got["why"]
    assert ws.path(".mseo", "seal.json").read_bytes() == record
    assert any("sibling set changed" in p for p in seal.check_seal(ws))


def test_a_new_sibling_sharing_an_identifier_is_not_adopted(ws, root):
    shutil.copytree(SYNTHETIC / "fx", root / "fx-copy")  # the same account IDs and site as fx
    got = seal.adopt_siblings(ws)
    assert not got["adopted"] and "fx-copy" in got["why"]
    assert any("sibling set changed" in p for p in seal.check_seal(ws))


def test_adoption_does_not_depend_on_the_interpreter_that_sealed(dormant_browser, root, monkeypatch):
    """The pull settings carry the Chrome guard, so this needs a browser workspace (dormant code: no seal reaches it)."""
    from tests.conftest import browser_only, edit_config

    monkeypatch.setenv("MSEO_STATE_DIR", str(root.parent / "state"))
    edit_config(root, "fx", browser_only)
    w = workspace.open("fx", keychain=FakeKeychain())
    seal.seal(w, live_test=lambda *_: {"status": "pass", "rows": []}, pull_test=lambda *_: {"status": "pass"},
              sync=None, chrome_state=root.parent / "no-local-state")
    ws = workspace.open("fx", keychain=FakeKeychain())
    as_deny_list(ws)
    guard = _settings(ws, seal.PULL_SETTINGS)["hooks"]
    _add_customer(root)
    monkeypatch.setattr(sys, "executable", "/opt/another/python3")  # the launchd job's Python, not the sealing one
    assert seal.adopt_siblings(ws)["adopted"]
    assert _settings(ws, seal.PULL_SETTINGS)["hooks"] == guard


def test_nothing_to_adopt_writes_nothing(ws):
    record = ws.path(".mseo", "seal.json").read_bytes()
    assert not seal.adopt_siblings(ws)["adopted"]
    assert ws.path(".mseo", "seal.json").read_bytes() == record


def test_the_weekly_job_is_not_seal_blocked_by_a_new_customer(ws, root, monkeypatch):
    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    _add_customer(root)
    out = weekly.run_job(ws, week="2026-W44", job_id=outcome.new_job_id(now=NOW), now=NOW, pulls={},
                         identity_check=lambda w, **kw: {"status": "ok", "run_id": None, "results": {}, "details": {}},
                         seal_check=lambda w, scope: seal.check_seal(w, scope=seal.STRICT))
    assert (out.get("sources") or {}).get("_job") != "seal_blocked", out.get("error")
    assert seal.check_seal(ws) == []


def test_workspace_new_adopts_for_sealed_siblings_instead_of_a_live_test_each(ws, root, monkeypatch):
    def no_live_test(args):
        def live(ws, sibs):
            raise AssertionError(f"a live agent test ran for {ws.slug}")
        return live

    from mseo import workspace_cli

    monkeypatch.setattr(workspace_cli, "_live_test", no_live_test)
    fy_files = {p: p.read_bytes() for p in (root / "fy" / ".claude").iterdir()}
    fy_files.update({p: p.read_bytes() for p in (root / "fy" / ".mseo").rglob("*") if p.is_file()})
    assert cli.main(["workspace", "new", "acme-dental"], keychain=FakeKeychain()) == EXIT_OK
    for slug in ("fx", "fy"):
        assert seal.check_seal(workspace.open(slug, keychain=FakeKeychain())) == []
    assert "acme-dental" in _record(ws)["siblings"]  # the /2 seal was adopted
    assert {p: p.read_bytes() for p in fy_files} == fy_files  # the /3 seal was not touched
