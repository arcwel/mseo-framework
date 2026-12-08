"""Audit 2026-11-22 H7: publishing needs an operator-written approval record bound to the draft's bytes and the site.

`mseo content approve` writes the record outside the workspaces root, from a terminal; `mseo publish` refuses without
a matching one and ignores the old free-text --approved. WordPress and every URL fetch are faked."""

from __future__ import annotations

import datetime as dt
import io
import json

import pytest

from mseo import cli, workspace
from mseo.content import approval
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_EXISTS, EXIT_FAIL, EXIT_OK
from tests.conftest import FY, edit_config
from tests.fakes import FakeKeychain
from tests.test_wordpress_publish import CRED, article_entry, env, run  # noqa: F401 - fixture and helpers

NOW = dt.datetime(2026, 11, 4, 12, 0, tzinfo=dt.timezone.utc)
ARTICLE = ("drafts/good_article.md", "article", "good-article")


def _ws(kc=None):
    return workspace.open("fx", keychain=kc or FakeKeychain())


def _draft(root):
    return root / "fx" / "drafts" / "good_article.md"


def _approve(root, **kw):
    return approval.approve(_ws(), _draft(root), "article", "good-article", by="Operator", require_tty=False, **kw)


def _publish(kc, root, *extra):
    return run(kc, "publish", str(_draft(root)), "--workspace", "fx", "--kind", "article", "--slug", "good-article",
               "--dates-confirmed", *extra)


class Tty(io.StringIO):
    def isatty(self):
        return True


def test_the_free_text_flag_alone_no_longer_publishes(env, capsys):
    root, wp, kc = env
    assert _publish(kc, root, "--approved", "Anyone 2026-11-04") == EXIT_FAIL
    assert "mseo content approve" in capsys.readouterr().out
    assert wp.sites == [] and article_entry(root)["status"] == "draft"


def test_an_approved_draft_publishes_and_logs_who_approved_it(env):
    root, wp, kc = env
    rec = _approve(root)
    assert _publish(kc, root) == EXIT_OK
    entry = article_entry(root)
    assert entry["status"] == "published" and entry["approved"].startswith("Operator ")
    assert entry["check_sha"] == rec["draft_sha256"]


def test_the_record_lives_outside_the_workspaces_root_and_names_the_site(env, tmp_path):
    root, wp, kc = env
    rec = _approve(root, now=NOW)
    path = approval.record_path(_ws(), "article", "good-article", rec["draft_sha256"])
    assert path.is_file() and root not in path.parents
    assert rec["site"] == CRED["site"] and rec["workspace"] == "fx" and rec["slug"] == "good-article"
    assert rec["expires_at"] == "2026-11-18T12:00:00Z" and rec["tty"] is False


def test_a_draft_edited_after_approval_is_refused(env, capsys):
    root, wp, kc = env
    _approve(root)
    p = _draft(root)
    p.write_text(p.read_text().replace("slow bump", "gentle bump"))
    assert _publish(kc, root) == EXIT_FAIL
    assert "no approval record for this draft" in capsys.readouterr().out and wp.sites == []


def _expire(root):
    """Age the record on disk past its expiry, as fifteen days would."""
    path = approval.record_path(_ws(), "article", "good-article", approval.sha_of(_draft(root)))
    rec = json.loads(path.read_text())
    rec["expires_at"] = "2026-01-01T00:00:00Z"
    path.write_text(json.dumps(rec))
    return rec


def test_an_expired_approval_is_refused_whatever_the_content_log_says(env, capsys):
    """Review Low 3: the content log is agent-writable, so `publishing` there must not lift the expiry."""
    from tests.test_wordpress_publish import set_entry

    root, wp, kc = env
    _approve(root, now=NOW - dt.timedelta(days=approval.VALID_DAYS + 1))
    assert _publish(kc, root) == EXIT_FAIL
    assert "expired" in capsys.readouterr().out and wp.sites == []
    set_entry(root, status="publishing", check_sha=approval.sha_of(_draft(root)))  # what an agent could write
    assert _publish(kc, root) == EXIT_FAIL
    assert "expired" in capsys.readouterr().out and wp.sites == []


def test_a_publish_that_started_on_a_live_approval_can_finish_after_it_expires(env, monkeypatch):
    from mseo import publish as publish_mod
    from tests.test_wordpress_publish import ok

    root, wp, kc = env
    _approve(root)
    monkeypatch.setattr(publish_mod, "check_url", lambda url, timeout=20: {"url": url, "status": None, "ok": False})
    assert _publish(kc, root) == EXIT_FAIL and article_entry(root)["status"] == "publishing"  # posted, not yet live
    assert _expire(root)["publish_started_at"]  # publish marked the operator's record, outside the workspace
    monkeypatch.setattr(publish_mod, "check_url", ok)
    assert _publish(kc, root) == EXIT_OK and article_entry(root)["status"] == "published"


def test_an_approval_for_another_site_is_refused(env, capsys):
    root, wp, kc = env
    _approve(root)
    edit_config(root, "fx", lambda c: c["cms"].update(site=FY["cms"]["site"], allow_other_site=True))
    assert _publish(kc, root) in (EXIT_FAIL, EXIT_COULD_NOT_RUN)  # the changed customer.json also stales the seal
    assert wp.sites == []
    ws = _ws()
    draft = approval.check_mod.Draft.load(ws, _draft(root), "article", "good-article")
    rec, why = approval.matching(ws, draft, "article", "good-article")
    assert rec is None and "site" in why


def test_a_record_copied_from_another_draft_does_not_match(env):
    root, wp, kc = env
    rec = _approve(root)
    p = _draft(root)
    p.write_text(p.read_text().replace("slow bump", "gentle bump"))
    forged = approval.record_path(_ws(), "article", "good-article", approval.sha_of(p))
    forged.write_text(json.dumps(rec))  # the old record under the new draft's name
    assert _publish(kc, root) == EXIT_FAIL and wp.sites == []


def test_approve_needs_a_terminal_and_a_name(env, capsys):
    root, wp, kc = env
    argv = ["content", "approve", str(_draft(root)), "--workspace", "fx", "--kind", "article", "--slug", "good-article"]
    assert cli.main([*argv, "--by", "Operator"], keychain=kc, stdin=io.StringIO("")) == EXIT_COULD_NOT_RUN
    assert "terminal" in capsys.readouterr().err
    assert cli.main([*argv, "--by", " "], keychain=kc, stdin=Tty("")) == EXIT_COULD_NOT_RUN
    assert cli.main([*argv, "--by", "Operator"], keychain=kc, stdin=Tty("")) == EXIT_OK
    assert cli.main([*argv, "--by", "Operator"], keychain=kc, stdin=Tty("")) == EXIT_EXISTS
    assert _publish(kc, root) == EXIT_OK


def test_an_unsafe_approvals_location_stops_approve_and_publish(env, monkeypatch):
    root, wp, kc = env

    def refused():
        raise approval.batch_mod.BatchError("approval records cannot be kept there: inside the workspaces root")

    monkeypatch.setattr(approval.batch_mod, "approvals_dir", refused)
    with pytest.raises(approval.ApprovalError):
        _approve(root)
    assert _publish(kc, root) == EXIT_FAIL and wp.sites == []


# ---------------------------------------------------------------- review Medium 2: a wrong slug or site can be corrected

def test_the_same_bytes_can_be_approved_again_under_a_corrected_slug(env):
    root, wp, kc = env
    ws = _ws()
    approval.approve(ws, _draft(root), "article", "god-article", by="Operator", require_tty=False)  # a typo
    rec = _approve(root)  # was refused for 14 days: "an approval record for this draft exists"
    assert rec["slug"] == "good-article"
    with pytest.raises(approval.ApprovalExists):
        _approve(root)  # the same approval twice is still written once
    assert _publish(kc, root) == EXIT_OK


def test_a_live_record_for_another_site_can_be_replaced(env):
    root, wp, kc = env
    first = _approve(root)
    edit_config(root, "fx", lambda c: c["cms"].update(site=FY["cms"]["site"], allow_other_site=True))
    second = _approve(root)
    assert first["site"] != second["site"] == FY["cms"]["site"].rstrip("/")
    assert json.loads(approval.record_path(_ws(), "article", "good-article", second["draft_sha256"]).read_text()) == second


# ---------------------------------------------------------------- the content approvals are private like the Ads ones

@pytest.fixture
def loose_umask():
    import os

    old = os.umask(0o002)
    yield
    os.umask(old)


def _mode(path) -> int:
    import os
    import stat

    return stat.S_IMODE(os.lstat(path).st_mode)


def test_the_content_approval_folders_and_record_are_private_whatever_the_umask(env, loose_umask):
    root, wp, kc = env
    folder = approval.batch_mod.approvals_dir()
    (folder / "fx").mkdir(parents=True, mode=0o775)  # an older folder with loose modes is tightened
    rec = _approve(root)
    path = approval.record_path(_ws(), "article", "good-article", rec["draft_sha256"])
    assert _mode(folder) == 0o700 and _mode(folder / "fx") == 0o700 and _mode(path.parent) == 0o700
    assert path.is_file() and _mode(path) == 0o600
    marked = approval.mark_started(_ws(), rec)
    assert marked[approval.STARTED] and _mode(path) == 0o600


def test_a_symlinked_content_folder_or_record_is_refused(env, tmp_path):
    root, wp, kc = env
    folder = approval.batch_mod.approvals_dir() / "fx"
    folder.mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (folder / approval.FOLDER).symlink_to(elsewhere)
    with pytest.raises(approval.ApprovalError, match="symbolic link"):
        _approve(root)
    assert list(elsewhere.iterdir()) == []
    (folder / approval.FOLDER).unlink()
    rec = _approve(root)
    path = approval.record_path(_ws(), "article", "good-article", rec["draft_sha256"])
    real = tmp_path / "real.json"
    real.write_text(path.read_text())
    path.unlink()
    path.symlink_to(real)
    got, why = approval.matching(_ws(), approval.check_mod.Draft.load(_ws(), _draft(root), "article", "good-article"),
                                 "article", "good-article")
    assert got is None and "symbolic link" in why
