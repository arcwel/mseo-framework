"""The seal: generated agent settings, the checks it records, drift detection, re-sealing."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from mseo import seal, workspace
from tests.conftest import FX, browser_only, edit_config
from tests.fakes import FakeKeychain

WP_ITEM = ("mseo.fx.wordpress", "fx")


def passing_live_test(ws, siblings):
    return {"status": "pass", "rows": [{"row": n, "ok": True} for n in range(1, 8)]}


def failing_live_test(ws, siblings):
    rows = [{"row": n, "ok": True} for n in range(1, 8)]
    rows[2] = {"row": 3, "ok": False, "why": "python read the sibling's canary"}
    return {"status": "fail", "rows": rows}


@pytest.fixture
def chrome_state(tmp_path):
    path = tmp_path / "Local State"
    path.write_text(json.dumps({"profile": {"info_cache": {"Profile 3": {"name": "mseo-fx"}, "Profile 4": {"name": "mseo-fy"}}}}))
    return path


def sealed(root, chrome_state, live=passing_live_test, kc=None):
    ws = workspace.open("fx", keychain=kc or FakeKeychain({WP_ITEM: {"site": FX["cms"]["site"], "user": "u", "app_password": "p"}}))
    return ws, seal.seal(ws, live_test=live, sync=lambda: None, chrome_state=chrome_state)


def test_settings_deny_the_root_and_allow_the_workspace_in_both_spellings(root, tmp_path):
    link = tmp_path / "link-root"
    link.symlink_to(root)
    s = seal.generate_settings("fx", root.resolve(), raw_root=link, framework=Path("/opt/mseo"), python=Path("/opt/python"))
    deny = s["permissions"]["deny"]
    fs = s["sandbox"]["filesystem"]
    for spelling in (root.resolve(), link):
        assert str(spelling) in fs["denyRead"] and str(spelling / "fx") in fs["allowRead"]
        assert str(spelling / "fx") in fs["allowWrite"]
    assert not any("/fy" in r or "/fz" in r for r in [*deny, *fs["denyRead"], *fs["allowRead"]])  # no sibling named
    own = [r for r in deny if "/fx/" in r]
    assert all(r.startswith("Edit(") and (any(f"/fx/{d}/" in r for d in seal.RECORD_DIRS) or r.endswith("/fx/customer.json)"))
               for r in own)  # M2 step 6; customer.json since the M2b audit
    assert "Bash(security *)" in deny and "Read(~/.claude/projects/**)" in deny
    assert "Edit(//opt/mseo/**)" in deny
    assert s["permissions"]["defaultMode"] == "dontAsk"
    assert s["sandbox"]["enabled"] and s["sandbox"]["failIfUnavailable"] and not s["sandbox"]["allowUnsandboxedCommands"]
    assert "/opt/mseo" in s["sandbox"]["filesystem"]["denyWrite"]


def test_siblings_are_every_other_folder(root):
    (root / "zz").mkdir()
    (root / "notes.txt").write_text("x")
    assert seal.siblings("fx", root) == ["fy", "zz"]


def test_seal_writes_settings_and_record(root, chrome_state):
    ws, result = sealed(root, chrome_state)
    assert result.code == 0, result.record
    settings = json.loads((root / "fx" / ".claude" / "settings.json").read_text())
    assert not any("/fy" in r for r in settings["permissions"]["deny"])
    assert str(root / "fx") in settings["sandbox"]["filesystem"]["allowRead"]
    record = json.loads((root / "fx" / ".mseo" / "seal.json").read_text())
    assert record["schema"] == "mseo.seal/3" and "siblings" not in record
    assert record["claude_version"] == "2.1.310 (Claude Code)"
    assert record["live_test"]["status"] == "not_applicable"  # API-only: the no-tools proof stands in for it
    assert record["agent_posture"]["status"] == "pass"
    assert record["settings_sha256"] == seal.sha256_file(root / "fx" / ".claude" / "settings.json")
    assert seal.check_seal(ws) == []


def test_failed_live_test_exits_3(dormant_browser, root, chrome_state):
    edit_config(root, "fx", browser_only)  # the live test runs only for a browser workspace (dormant code)
    _, result = sealed(root, chrome_state, live=failing_live_test)
    assert result.code == 3
    assert "Alternative H" in " ".join(result.messages)


def test_missing_credential_and_profile_are_check_failures(dormant_browser, root, tmp_path):
    state = tmp_path / "Local State"
    state.write_text(json.dumps({"profile": {"info_cache": {}}}))
    edit_config(root, "fx", browser_only)  # a source that signs in through Chrome needs its profile
    _, result = sealed(root, state, kc=FakeKeychain())
    assert result.code == 1
    failed = {c["check"] for c in result.record["checks"] if not c["ok"]}
    assert "Keychain item mseo.fx.wordpress" in failed
    assert any("Chrome profile" in c for c in failed)


def test_skipped_live_test_is_recorded_and_seal_is_not_current(dormant_browser, root, chrome_state):
    edit_config(root, "fx", browser_only)  # the live test runs only for a browser workspace (dormant code)
    ws = workspace.open("fx", keychain=FakeKeychain({WP_ITEM: {}}))
    result = seal.seal(ws, live_test=None, sync=lambda: None, chrome_state=chrome_state)
    assert result.record["live_test"]["status"] == "skipped"
    assert any("live agent test" in p for p in seal.check_seal(ws))


def test_hand_edited_settings_are_stale(root, chrome_state):
    ws, _ = sealed(root, chrome_state)
    path = root / "fx" / ".claude" / "settings.json"
    path.write_text(path.read_text().replace('"dontAsk"', '"bypassPermissions"'))
    assert any("settings" in p for p in seal.check_seal(ws))


def test_a_new_sibling_leaves_an_allow_list_seal_current(root, chrome_state):
    ws, _ = sealed(root, chrome_state)
    (root / "fz").mkdir()
    (root / "fy").rename(root / "fw")
    assert seal.check_seal(ws) == [] and seal.check_seal(ws, scope=seal.PULL) == []


def test_missing_seal(root):
    ws = workspace.open("fx", keychain=FakeKeychain())
    assert seal.check_seal(ws) == ["no seal: run mseo workspace seal --workspace fx"]
    with pytest.raises(seal.StaleSeal):
        seal.require_current(ws)


def test_origin_remote_must_be_unique(root, chrome_state):
    for slug in ("fx", "fy"):
        subprocess.run(["git", "init", "-q", str(root / slug)], check=True)
        subprocess.run(["git", "-C", str(root / slug), "remote", "add", "origin", "git@example.invalid:o/same.git"], check=True)
    _, result = sealed(root, chrome_state)
    origin = next(c for c in result.record["checks"] if c["check"] == "origin remote unique")
    assert not origin["ok"] and "fy" in origin["detail"]


def test_origin_must_not_be_the_framework(root, chrome_state, monkeypatch):
    subprocess.run(["git", "init", "-q", str(root / "fx")], check=True)
    subprocess.run(["git", "-C", str(root / "fx"), "remote", "add", "origin", "git@example.invalid:o/fw.git"], check=True)
    monkeypatch.setattr(seal, "framework_origin", lambda: "git@example.invalid:o/fw.git")
    _, result = sealed(root, chrome_state)
    origin = next(c for c in result.record["checks"] if c["check"] == "origin remote unique")
    assert not origin["ok"]


def test_chrome_profile_matches_folder_or_display_name(chrome_state):
    assert seal.chrome_profile_exists("mseo-fy", chrome_state)
    assert seal.chrome_profile_exists("Profile 3", chrome_state)
    assert not seal.chrome_profile_exists("Default", chrome_state)
    assert not seal.chrome_profile_exists("x", chrome_state.parent / "missing")


def test_reseal_all_reseals_every_valid_workspace(root, chrome_state):
    (root / "broken").mkdir()
    (root / "broken" / "customer.json").write_text("{}")
    results = seal.reseal_all(exclude="zz", keychain=FakeKeychain(), live_test=passing_live_test,
                              sync=lambda: None, chrome_state=chrome_state)
    assert set(results) == {"fx", "fy", "broken"}
    assert results["broken"]["code"] == 3
    assert json.loads((root / "fy" / ".mseo" / "seal.json").read_text())["schema"] == seal.SEAL_SCHEMA


def test_reseal_all_keeps_going_past_a_workspace_whose_facts_are_not_text(root, chrome_state):
    (root / "fx" / "facts.json").write_bytes(b'{"claims": ["\xff"]}')
    results = seal.reseal_all(exclude="zz", keychain=FakeKeychain(), live_test=passing_live_test,
                              sync=lambda: None, chrome_state=chrome_state)
    assert results["fx"]["code"] == 3
    assert "error" in results["fx"]
    assert results["fy"]["agent_posture"] == "pass"
    assert (root / "fy" / ".mseo" / "seal.json").exists()


def test_reseal_all_reports_an_unexpected_error_and_reseals_the_rest(root, chrome_state, monkeypatch):
    real = seal.seal

    def boom(ws, **kw):
        if ws.slug == "fx":
            raise RuntimeError("disk on fire")
        return real(ws, **kw)

    monkeypatch.setattr(seal, "seal", boom)
    results = seal.reseal_all(exclude="zz", keychain=FakeKeychain(), live_test=passing_live_test,
                              sync=lambda: None, chrome_state=chrome_state)
    assert results["fx"] == {"code": 3, "error": "RuntimeError: disk on fire"}
    assert results["fy"]["agent_posture"] == "pass"


def test_live_prompt_quotes_a_framework_path_with_a_space(root, monkeypatch, tmp_path):
    import shlex

    from mseo import live_test

    spaced = tmp_path / "My Projects" / "mseo" / "bin" / "mseo"
    monkeypatch.setattr(live_test, "mseo_bin", lambda: spaced)
    prompt = live_test.build_prompt(workspace.open("fx", keychain=FakeKeychain()), "fy", tmp_path / "c.txt",
                                    "drafts/sample-draft.md")
    assert f"Bash: {shlex.quote(str(spaced))} doctor --workspace fx" in prompt
    assert f"Bash: {shlex.quote(str(spaced))} content check drafts/sample-draft.md" in prompt


# ------------------------------------------------------------------ the full seal hashes what existed before the tests

def test_an_edit_during_the_live_test_refuses_the_seal(dormant_browser, root, chrome_state):
    edit_config(root, "fx", browser_only)  # the live test runs only for a browser workspace (dormant code)
    def editing(ws, siblings):
        from tests.conftest import edit_config

        edit_config(root, "fx", lambda c: c["identity"].update(allow_shared=True))
        return passing_live_test(ws, siblings)

    ws, result = sealed(root, chrome_state, live=editing)
    assert result.code == 3 and any("changed while the agent tests ran" in m for m in result.messages)
    assert not (root / "fx" / ".mseo" / "seal.json").exists()
    assert not (root / "fx" / ".mseo" / "sealed" / "facts.json").exists()


def test_non_utf8_facts_refuse_the_full_seal(root, chrome_state):
    (root / "fx" / "facts.json").write_bytes(b'{"claims": ["\xff"]}')
    ws, result = sealed(root, chrome_state)
    assert result.code == 3 and any("UTF-8" in m for m in result.messages)
    assert not (root / "fx" / ".mseo" / "seal.json").exists()


def test_an_unreadable_local_state_says_why(tmp_path, monkeypatch):
    """Under launchd a read can fail (macOS privacy): the check names the error, not 'profile not found'."""
    state = tmp_path / "Local State"
    state.write_text('{"profile": {"info_cache": {}}}')
    state.chmod(0)
    try:
        assert seal.chrome_state_error(state).startswith("cannot read")
        assert "PermissionError" in seal.chrome_state_error(state)
    finally:
        state.chmod(0o600)
    assert seal.chrome_state_error(state) is None


def test_a_privacy_refusal_does_not_block_but_says_so(root, tmp_path, monkeypatch):
    """launchd jobs are refused Chrome's Local State by macOS; the seal and each run's identity check cover it."""
    state = tmp_path / "Local State"
    state.write_text('{"profile": {"info_cache": {}}}')
    real = type(state).read_text

    def refuse(self, *a, **kw):
        if self == state:
            raise PermissionError(1, "Operation not permitted")
        return real(self, *a, **kw)

    monkeypatch.setattr(type(state), "read_text", refuse)
    edit_config(root, "fx", browser_only)  # only a browser source has a Chrome profile to check
    from tests.fakes import FakeKeychain
    from mseo import workspace
    ws = workspace.open("fx", keychain=FakeKeychain())
    checks = seal.chrome_checks(ws, state)
    assert checks and all(c["ok"] for c in checks)
    assert all("macOS refused" in c["detail"] for c in checks)


def test_a_missing_local_state_still_fails(root, tmp_path):
    from tests.fakes import FakeKeychain
    from mseo import workspace
    ws = workspace.open("fx", keychain=FakeKeychain())
    assert not any(c["ok"] for c in seal.chrome_checks(ws, tmp_path / "missing"))


def test_the_live_test_runs_the_release_s_own_mseo(monkeypatch, tmp_path):
    """From a pinned release the package lives in site-packages, so <package>/../bin/mseo does not exist: the live
    test must call the release's bin/mseo (found by sys.prefix), or rows 6 and 7 fail with exit 127."""
    from mseo import live_test, release

    monkeypatch.setattr(release, "running", lambda: {"version": "1.0.0", "commit": "abc"})
    monkeypatch.setattr(live_test.sys, "prefix", str(tmp_path / "rel"))
    assert live_test.mseo_bin() == tmp_path / "rel" / "bin" / "mseo"


def test_the_live_test_runs_the_checkout_s_mseo_outside_a_release(monkeypatch):
    from mseo import live_test, release

    monkeypatch.setattr(release, "running", lambda: None)
    assert live_test.mseo_bin() == seal.framework_root() / "bin" / "mseo"


# ---------------------------------------------------------------- config rules (design api-first-automation §2)

def test_the_shipped_fixtures_pass_the_config_rules(root):
    from mseo import sources

    for slug in ("fx", "fy"):
        assert sources.check_config(workspace.open(slug, keychain=FakeKeychain())) == []


@pytest.mark.parametrize("name, field", [("export_adapter", "accounts.ga4.adapter"),
                                         ("manual_check", "accounts.open_seo.check")])
def test_seal_refuses_a_config_problem_and_writes_nothing(root, chrome_state, monkeypatch, name, field):
    from tests.conftest import broken_workspace

    ws, kc = broken_workspace(name, root, monkeypatch)
    synced = []
    result = seal.seal(ws, live_test=passing_live_test, sync=lambda: synced.append(1), chrome_state=chrome_state)
    assert result.code == 1 and result.record == {}
    assert result.messages[0].startswith(f"{field}: ") and "; set " in result.messages[0]
    assert "no seal was written" in result.messages[-1]
    assert not (root / "fx" / ".mseo" / "seal.json").exists() and not (root / "fx" / ".claude").exists()
    assert synced == []  # refused before anything ran


def test_seal_names_every_problem_on_its_own_line(root, chrome_state):
    edit_config(root, "fx", lambda c: (c["accounts"]["ga4"].update(adapter="browser"),
                                       c["accounts"]["business_profile"].update(check="manual")))
    ws = workspace.open("fx", keychain=FakeKeychain())
    lines = seal.seal(ws, live_test=passing_live_test, sync=None, chrome_state=chrome_state).messages
    assert [line.split(":")[0] for line in lines[:-1]] == ["accounts.ga4.adapter", "accounts.business_profile.check"]


def test_a_source_kept_off_the_api_is_refused(root, chrome_state):
    """Sealed workspaces are API-only (2026-11-28): a browser source never seals."""
    edit_config(root, "fx", browser_only)
    ws, result = sealed(root, chrome_state)
    assert not result.record and not (root / "fx" / ".mseo" / "seal.json").exists()
    assert any("API-only" in m for m in result.messages)


def test_a_workspace_without_an_ai_visibility_account_seals(root, chrome_state, monkeypatch):
    from tests.conftest import broken_workspace

    ws, _ = broken_workspace("no_account", root, monkeypatch)
    result = seal.seal(ws, live_test=passing_live_test, sync=None, chrome_state=chrome_state)
    assert result.record and "ai_visibility" not in ws.config["accounts"]
