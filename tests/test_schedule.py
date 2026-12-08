"""`mseo schedule generate` writes every plist a workspace needs (design api-first-automation section 8, item 16):
the weekly and monthly plists, plus the sign-in plist only while a source is on a browser adapter. `--monthly` writes
only the monthly one; the test plist is no longer written, but `--test --unload` still removes an installed one."""

import os
import plistlib
from types import SimpleNamespace

import pytest

from mseo import cli, workspace
from mseo.runner import schedule
from tests.conftest import browser_only, edit_config
from tests.fakes import FakeKeychain


@pytest.fixture
def agents(root, tmp_path, monkeypatch):
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "state"))
    folder = tmp_path / "LaunchAgents"
    monkeypatch.setenv("MSEO_LAUNCH_AGENTS", str(folder))
    calls = []
    monkeypatch.setattr(schedule, "launchctl", lambda *a: calls.append(a) or 0)  # never the real launchctl
    return SimpleNamespace(dir=folder, calls=calls)


def _api_only(c):
    for name, acct in c["accounts"].items():
        if name.startswith("_"):
            continue
        if acct.get("adapter") != "api":
            acct["enabled"] = False


def _gen(*argv):
    return cli.main(["schedule", "generate", "--workspace", "fx", *argv], keychain=FakeKeychain())


def _names(folder):
    return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


def _kinds(plists):
    return [p["Label"].rsplit(".", 1)[-1] for p in plists]


def test_workspace_plists_are_weekly_monthly_and_sign_in_while_a_source_is_on_a_browser_adapter(root, agents):
    edit_config(root, "fx", browser_only)
    ws = workspace.open("fx", keychain=FakeKeychain())
    assert any(ws.config["accounts"][s].get("adapter") != "api" for s in ws.enabled_sources())
    assert _kinds(schedule.workspace_plists(ws)) == ["weekly", "monthly", "signin"]


def test_an_api_only_workspace_gets_no_sign_in_plist(root, agents):
    edit_config(root, "fx", _api_only)
    ws = workspace.open("fx", keychain=FakeKeychain())
    assert _kinds(schedule.workspace_plists(ws)) == ["weekly", "monthly"]


def test_generate_with_no_kind_flag_writes_every_plist(root, agents):
    edit_config(root, "fx", browser_only)
    assert _gen() == 0
    assert _names(agents.dir) == ["com.mseo.fx.monthly.plist", "com.mseo.fx.signin.plist", "com.mseo.fx.weekly.plist"]
    monthly = plistlib.loads((agents.dir / "com.mseo.fx.monthly.plist").read_bytes())
    assert monthly["ProgramArguments"][-4:] == ["run", "monthly", "--workspace", "fx"]


def test_generate_load_bootstraps_every_plist(root, agents):
    edit_config(root, "fx", browser_only)
    assert _gen("--load") == 0
    assert [c[-1] for c in agents.calls if c[0] == "bootstrap"] == [
        str(agents.dir / f"com.mseo.fx.{k}.plist") for k in ("weekly", "monthly", "signin")]


def test_generate_as_shipped_writes_no_sign_in_plist(agents):
    """fx ships every Google source on `adapter: api`: there is no identity to check, so no sign-in plist."""
    assert _gen("--load") == 0
    assert _names(agents.dir) == ["com.mseo.fx.monthly.plist", "com.mseo.fx.weekly.plist"]
    assert [c[-1] for c in agents.calls if c[0] == "bootstrap"] == [
        str(agents.dir / f"com.mseo.fx.{k}.plist") for k in ("weekly", "monthly")]


def test_generate_monthly_writes_only_the_monthly_plist(agents):
    assert _gen("--monthly") == 0
    assert _names(agents.dir) == ["com.mseo.fx.monthly.plist"]


def test_generate_test_without_unload_is_refused_and_writes_nothing(agents, capsys):
    assert _gen("--test") == 3
    assert _gen("--test", "--dry-run") == 3
    assert _gen("--test", "--load") == 3
    assert _names(agents.dir) == [] and agents.calls == []
    assert "--unload" in capsys.readouterr().err


def test_generate_test_unload_removes_an_installed_test_plist(agents):
    agents.dir.mkdir()
    for kind in schedule.KINDS:
        (agents.dir / f"{schedule.label('fx', kind)}.plist").write_text("<plist/>")
    assert _gen("--test", "--unload") == 0
    assert "com.mseo.fx.test.plist" not in _names(agents.dir)
    assert len(_names(agents.dir)) == len(schedule.KINDS) - 1
    assert ("bootout", f"gui/{os.getuid()}/com.mseo.fx.test") in agents.calls


def test_days_is_gone(agents):
    assert _gen("--test", "--days", "4", "--unload") == 3  # an unknown flag is a usage error
    assert _gen("--days", "4") == 3
    assert _names(agents.dir) == []


def test_the_test_kind_stays_but_its_plist_builder_is_gone():
    assert "test" in schedule.KINDS
    assert schedule.label("fx", "test") == "com.mseo.fx.test"
    assert not hasattr(schedule, "test_plist") and not hasattr(schedule, "trial_until")


def test_unload_with_no_kind_flag_removes_every_kind(agents):
    agents.dir.mkdir()
    for kind in schedule.KINDS:
        (agents.dir / f"{schedule.label('fx', kind)}.plist").write_text("<plist/>")
    assert _gen("--unload") == 0
    assert _names(agents.dir) == []


def _stale_sign_in(agents):
    agents.dir.mkdir(exist_ok=True)
    path = agents.dir / "com.mseo.fx.signin.plist"
    path.write_text("<plist/>")
    return path


@pytest.mark.parametrize("flag", ["--load", None])
def test_generate_removes_a_sign_in_plist_the_workspace_no_longer_needs(agents, flag):
    """A workspace that went API-only keeps no day-before sign-in job: generate boots it out and removes its file."""
    stale = _stale_sign_in(agents)
    assert _gen(*([flag] if flag else [])) == 0
    assert not stale.exists()
    assert ("bootout", f"gui/{os.getuid()}/com.mseo.fx.signin") in agents.calls
    assert _names(agents.dir) == ["com.mseo.fx.monthly.plist", "com.mseo.fx.weekly.plist"]


def test_generate_dry_run_leaves_a_stale_sign_in_plist_and_says_it_would_go(agents, capsys):
    stale = _stale_sign_in(agents)
    assert _gen("--dry-run") == 0
    assert stale.exists() and agents.calls == []
    assert "com.mseo.fx.signin" in capsys.readouterr().out


def test_generate_without_a_stale_sign_in_plist_boots_nothing_out_for_it(agents):
    assert _gen("--load") == 0
    assert ("bootout", f"gui/{os.getuid()}/com.mseo.fx.signin") not in agents.calls


def test_generate_keeps_the_sign_in_plist_while_a_source_is_on_a_browser_adapter(root, agents):
    edit_config(root, "fx", browser_only)
    _stale_sign_in(agents)
    assert _gen("--load") == 0
    assert "com.mseo.fx.signin.plist" in _names(agents.dir)
