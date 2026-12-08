"""Review of the audit fixes, High 1: an agent must not be able to steer where approval records are read from.

The location used to come from MSEO_APPROVALS_DIR, which a sealed agent could set inside a Python script (the Bash
deny rule only sees the literal name in a command) to a folder it can write, forge a record there and publish or
apply. Production code now takes no location from the environment: it is ~/.config/mseo/approvals under the home
directory in the account database. Tests replace `batch.approvals_dir` itself (tests/conftest.py)."""

from __future__ import annotations

import os
import pwd
import tempfile
from pathlib import Path

import pytest

from mseo import workspace
from mseo.ads import batch as batch_mod
from mseo.content import approval
from tests.fakes import FakeKeychain
from tests.test_wordpress_publish import env, run  # noqa: F401 - fixture and helper

REAL_APPROVALS_DIR = batch_mod.approvals_dir  # before the autouse fixture replaces it
OPERATOR = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".config" / "mseo" / "approvals"


def test_the_environment_cannot_move_the_approvals(monkeypatch, tmp_path):
    monkeypatch.setenv("MSEO_APPROVALS_DIR", str(tmp_path / "forged"))
    monkeypatch.setenv("HOME", str(tmp_path / "fake-home"))  # Path.home() would follow this; the account database does not
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert REAL_APPROVALS_DIR() == OPERATOR


def test_a_record_forged_where_the_agent_can_write_does_not_publish(env, monkeypatch, tmp_path):
    """The reviewer's attack: point the variable at a writable folder, approve without a terminal, publish."""
    root, wp, kc = env
    forged = tmp_path / "forged"
    draft = root / "fx" / "drafts" / "good_article.md"
    with monkeypatch.context() as m:  # the agent's own script: any location it likes, no terminal
        m.setattr(batch_mod, "approvals_dir", lambda: forged)
        approval.approve(workspace.open("fx", keychain=FakeKeychain()), draft, "article", "good-article", by="agent",
                         require_tty=False)
    assert list(forged.rglob("*.json"))
    monkeypatch.setenv("MSEO_APPROVALS_DIR", str(forged))  # then the publish, pointed at the forgery
    assert run(kc, "publish", str(draft), "--workspace", "fx", "--kind", "article", "--slug", "good-article",
               "--dates-confirmed") == 1
    assert wp.sites == []


@pytest.mark.parametrize("where", ["root", "workspace", "tmpdir", "gettempdir", "/tmp/x", "/private/tmp/x"])
def test_locations_an_agent_can_write_are_refused(root, monkeypatch, tmp_path, where):
    monkeypatch.setenv("TMPDIR", str(tmp_path / "t"))
    folder = {"root": root / "approvals", "workspace": root / "fx" / ".a", "tmpdir": tmp_path / "t" / "a",
              "gettempdir": Path(tempfile.gettempdir()) / "a"}.get(where) or Path(where)
    assert batch_mod.unsafe_location(folder)
    monkeypatch.setattr(batch_mod, "approvals_home", lambda: folder)
    with pytest.raises(batch_mod.BatchError):
        REAL_APPROVALS_DIR()
    with pytest.raises(approval.ApprovalError):
        monkeypatch.setattr(batch_mod, "approvals_dir", REAL_APPROVALS_DIR)
        approval.record_path(workspace.open("fx", keychain=FakeKeychain()), "article", "s", "0" * 64)


def test_the_operator_location_is_accepted(root):
    assert batch_mod.unsafe_location(OPERATOR) is None
