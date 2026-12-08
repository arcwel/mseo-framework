"""`mseo release export`: the public copy of the framework, built from a commit and refused while it names a customer.

A real git repo stands in for the private framework checkout and another for the public one; the workspaces root,
the deny file and both repos live under tmp_path. Nothing is pushed."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from mseo import cli, export
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_FAIL, EXIT_OK


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


def _commit(repo: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-qm", "c")


CLEAN = {
    "pyproject.toml": '[project]\nname = "mseo"\nversion = "9.9.9"\n',
    "README.md": "# mseo\n",
    "LICENSE": "MIT\n",
    "mseo/__init__.py": "",
    "mseo/x.py": "VALUE = 1  # fx, 2026-11-15\n",
    "tests/test_x.py": "def test_x():\n    assert True\n",
    "docs/runbook/operator-steps.md": "steps\n",
    "docs/history/audit.md": "Acme Body Shop ran first\n",
    "docs/security/m1.md": "acme\n",
    "docs/designs/d.md": "design for acme\n",
}


@pytest.fixture
def private(tmp_path):
    repo = tmp_path / "private"
    repo.mkdir()
    _git(repo, "init", "-q")
    _commit(repo, CLEAN)
    return repo


@pytest.fixture
def roots(tmp_path):
    root = tmp_path / "workspaces"
    (root / "acme").mkdir(parents=True)
    return [root]


@pytest.fixture
def deny(tmp_path):
    path = tmp_path / "export-deny.txt"
    path.write_text("# names that must never be public\nA&B\n/oper[a]tor\\s?name/\n", encoding="utf-8")
    return path


@pytest.fixture
def public(tmp_path):
    repo = tmp_path / "public"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "Public Maintainer")
    _git(repo, "config", "user.email", "maintainer@example.invalid")
    return repo


def _track(repo: Path, rel: str, text: str) -> None:
    (repo / rel).write_text(text, encoding="utf-8")
    _git(repo, "add", rel)
    _git(repo, "commit", "-qm", "x")


def _export(private, public, roots, deny, **kw):
    return export.export(private, "HEAD", public, roots=roots, deny_file=deny, **kw)


def _files(repo: Path) -> set[str]:
    return {str(p.relative_to(repo)) for p in repo.rglob("*") if p.is_file() and ".git" not in p.relative_to(repo).parts}


def test_only_the_allow_listed_paths_are_exported(private, public, roots, deny):
    out = _export(private, public, roots, deny)
    assert out["status"] == "exported" and out["version"] == "9.9.9"
    assert _files(public) == {"pyproject.toml", "README.md", "LICENSE", "mseo/__init__.py", "mseo/x.py",
                              "tests/test_x.py", "docs/runbook/operator-steps.md"}


def test_a_workspace_slug_blocks_the_export_and_leaves_the_target_untouched(private, public, roots, deny):
    _commit(private, {"mseo/x.py": "VALUE = 1  # acme, 2026-11-15\n"})
    _track(public, "keep.txt", "old")
    out = _export(private, public, roots, deny)
    assert out["status"] == "blocked"
    assert [(h["file"], h["line"], h["value"]) for h in out["hits"]] == [("mseo/x.py", 1, "acme")]
    assert _files(public) == {"keep.txt"}


def test_a_deny_file_term_or_pattern_blocks_the_export(private, public, roots, deny):
    _commit(private, {"tests/test_x.py": "# the A&B seal\n# Operator Name wrote this\n"})
    out = _export(private, public, roots, deny)
    assert out["status"] == "blocked"
    assert {(h["line"], h["field"]) for h in out["hits"]} == {(1, "deny-file"), (2, "deny-file")}


def test_a_slug_inside_a_longer_word_is_not_a_hit(private, public, roots, deny):
    _commit(private, {"mseo/x.py": "ACMEX = 'acmeish'\n"})
    assert _export(private, public, roots, deny)["status"] == "exported"


def test_the_deny_file_is_required(private, public, roots, tmp_path):
    with pytest.raises(export.ExportError, match="deny file"):
        _export(private, public, roots, tmp_path / "missing.txt")


def test_the_target_must_be_a_git_checkout(private, roots, deny, tmp_path):
    with pytest.raises(export.ExportError, match="git checkout"):
        _export(private, tmp_path / "nowhere", roots, deny)


def test_files_dropped_from_the_framework_are_removed_and_git_is_kept(private, public, roots, deny):
    _track(public, ".gitignore", ".venv/\n")
    _track(public, "stale.py", "old")
    (public / ".venv").mkdir()
    (public / ".venv" / "keep").write_text("ignored, so left alone", encoding="utf-8")
    _export(private, public, roots, deny)
    assert not (public / "stale.py").exists() and (public / ".git").is_dir() and (public / ".venv" / "keep").exists()


def test_commit_records_the_version_and_a_second_run_reports_unchanged(private, public, roots, deny):
    first = _export(private, public, roots, deny, commit=True)
    assert first["committed"] is True
    assert _git(public, "log", "-1", "--format=%s").strip() == "mseo 9.9.9"
    assert first["commit"][:12] in _git(public, "log", "-1", "--format=%b")
    again = _export(private, public, roots, deny, commit=True)
    assert again["committed"] is False and again["changed"] is False


def test_dry_run_scans_but_writes_nothing(private, public, roots, deny):
    out = _export(private, public, roots, deny, dry_run=True)
    assert out["status"] == "dry-run" and _files(public) == set()


def test_cli_exit_codes(private, public, roots, deny, monkeypatch, capsys):
    monkeypatch.setattr(export, "workspace_roots", lambda: roots)
    base = ["release", "export", "--source", str(private), "--to", str(public), "--deny-file", str(deny), "--commit", "--json"]
    assert cli.main(base) == EXIT_OK
    assert json.loads(capsys.readouterr().out)["status"] == "exported"
    _commit(private, {"mseo/x.py": "# acme\n"})
    assert cli.main(base) == EXIT_FAIL
    capsys.readouterr()
    assert cli.main([*base[:-4], "--deny-file", str(deny) + ".missing"]) == EXIT_COULD_NOT_RUN


def test_a_slug_inside_an_identifier_is_a_hit(private, public, roots, deny):
    _commit(private, {"mseo/x.py": "ACME_URL = get_acme2024()\n"})
    out = _export(private, public, roots, deny)
    assert out["status"] == "blocked" and {h["line"] for h in out["hits"]} == {1}


def test_a_name_in_a_file_path_or_link_target_is_a_hit(private, public, roots, deny):
    (private / "tests").mkdir(exist_ok=True)
    (private / "tests" / "link").symlink_to("../../workspaces/acme")
    _commit(private, {"tests/acme_case.json": "{}\n"})
    out = _export(private, public, roots, deny)
    assert out["status"] == "blocked"
    assert {h["file"] for h in out["hits"]} == {"tests/acme_case.json", "tests/link"}


def test_a_phrase_wrapped_across_lines_is_a_hit(private, public, roots, deny):
    _commit(private, {"docs/runbook/operator-steps.md": "written by the operator\nname of record\n"})
    out = _export(private, public, roots, deny)
    assert out["status"] == "blocked" and out["hits"][0]["field"] == "deny-file"


@pytest.mark.parametrize("text", ["written by the operator&nbsp;name", "written by the operator&#32;\nname of record"])
def test_an_encoded_phrase_is_a_hit_even_when_wrapped(private, public, roots, deny, text):
    _commit(private, {"docs/runbook/operator-steps.md": text})
    out = _export(private, public, roots, deny)
    assert out["status"] == "blocked" and out["hits"][0]["field"] == "deny-file"


def test_the_target_may_not_be_the_source_or_share_its_repo(private, roots, deny, tmp_path):
    with pytest.raises(export.ExportError, match="private"):
        _export(private, private, roots, deny)
    linked = tmp_path / "linked"
    _git(private, "worktree", "add", "-q", "--detach", str(linked))
    with pytest.raises(export.ExportError, match="private"):
        _export(private, linked, roots, deny)


def test_a_target_with_uncommitted_work_is_refused(private, public, roots, deny):
    _track(public, "draft.md", "mine")
    (public / "draft.md").write_text("edited", encoding="utf-8")
    with pytest.raises(export.ExportError, match="uncommitted"):
        _export(private, public, roots, deny)
    assert (public / "draft.md").read_text() == "edited"


def test_no_workspace_to_search_for_stops_the_export(private, public, deny, tmp_path):
    with pytest.raises(export.ExportError, match="no workspace"):
        _export(private, public, [tmp_path / "empty"], deny)


def test_a_commit_identity_that_names_a_customer_is_refused(private, public, roots, deny):
    _git(public, "config", "user.name", "Acme Owner")
    _git(public, "config", "user.email", "o@example.invalid")
    with pytest.raises(export.ExportError, match="identity"):
        _export(private, public, roots, deny, commit=True)
