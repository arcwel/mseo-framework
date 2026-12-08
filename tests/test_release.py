"""Audit 2026-11-22 H6: scheduled jobs run a pinned release, not the working checkout's venv.

`mseo release install` builds a venv from a commit and points `current` at it; plists and the Chrome guard then name
`<releases>/current/bin/python3`; `mseo doctor` fails while a plist or the guard still runs from anywhere else.
git, tar and uv are faked: nothing is built and nothing leaves the machine."""

from __future__ import annotations

import json
import plistlib
import subprocess
import sys
from pathlib import Path

import pytest

from mseo import cli, doctor, release, seal, workspace
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_FAIL, EXIT_OK
from mseo.runner import schedule
from tests.conftest import seal_for_tests
from tests.fakes import FakeKeychain

SHA_A = "a" * 40
SHA_B = "b" * 40


class FakeTools:
    """Stands in for git, tar and uv. `commit` is what HEAD resolves to; `uv_fails` makes the build fail."""

    def __init__(self, commit=SHA_A, dirty=False, uv_fails=False, imports_from=None):
        self.commit, self.dirty, self.uv_fails, self.imports_from = commit, dirty, uv_fails, imports_from
        self.calls: list[tuple[list[str], dict | None]] = []

    def __call__(self, argv, *, env=None):
        self.calls.append((list(argv), env))
        out, code = "", 0
        if argv[0] == "git" and "rev-parse" in argv:
            out = self.commit + "\n"
        elif argv[0] == "git" and "show" in argv:
            out = '[project]\nname = "mseo"\nversion = "9.9.9"\n'
        elif argv[0] == "git" and "status" in argv:
            out = " M mseo/x.py\n" if self.dirty else ""
        elif argv[0] == "uv":
            target = Path(env["UV_PROJECT_ENVIRONMENT"])
            if self.uv_fails:
                (target / "bin").mkdir(parents=True)  # a partial venv, as a failed sync leaves
                return subprocess.CompletedProcess(argv, 2, "", "error: lockfile out of date")
            (target / "bin").mkdir(parents=True)
            (target / "bin" / "python3").write_text("#!/bin/sh\n")
        elif argv[0].endswith("python3"):
            out = str(self.imports_from or Path(argv[0]).parents[1] / "lib" / "site-packages" / "mseo" / "__init__.py")
        return subprocess.CompletedProcess(argv, code, out, "")

    def ran(self, tool: str) -> list[list[str]]:
        return [argv for argv, _ in self.calls if argv[0] == tool]


@pytest.fixture
def releases(tmp_path, monkeypatch):
    home = tmp_path / "releases"
    monkeypatch.setenv("MSEO_RELEASES", str(home))
    return home


@pytest.fixture
def checkout(tmp_path):
    src = tmp_path / "checkout"
    (src / ".git").mkdir(parents=True)
    return src


def _install(checkout, tools=None, **kw):
    tools = tools or FakeTools()
    return release.install(checkout, run=tools, **kw), tools


# ---------------------------------------------------------------- install

def test_install_builds_the_commit_not_the_working_tree_and_points_current_at_it(releases, checkout):
    out, tools = _install(checkout, FakeTools(dirty=True))
    name = f"9.9.9-{SHA_A[:12]}"
    assert out["name"] == name and out["uncommitted_changes_left_out"]
    archive = next(a for a in tools.ran("git") if "archive" in a)
    assert archive[-1] == SHA_A  # the resolved commit, never the files on disk
    sync, env = next((a, e) for a, e in tools.calls if a[0] == "uv")
    assert {"--locked", "--no-editable", "--no-dev"} <= set(sync) and env["UV_PROJECT_ENVIRONMENT"] == str(releases / name)
    assert (releases / "current").is_symlink() and (releases / "current").resolve() == (releases / name).resolve()
    assert release.current()["commit"] == SHA_A
    assert release.job_python() == releases / "current" / "bin" / "python3"
    assert not list(releases.glob(".build-*"))  # the exported source is gone: the venv holds a copy


def test_a_second_install_moves_current_and_keeps_the_first_for_rollback(releases, checkout):
    _install(checkout)
    _install(checkout, FakeTools(commit=SHA_B))
    assert release.current()["commit"] == SHA_B
    assert (releases / f"9.9.9-{SHA_A[:12]}" / release.MARKER).is_file()
    out, tools = _install(checkout)  # back to the first: nothing is rebuilt
    assert out["already_built"] and tools.ran("uv") == [] and release.current()["commit"] == SHA_A


def test_a_failed_build_leaves_current_alone_and_no_partial_release(releases, checkout):
    _install(checkout)
    with pytest.raises(release.ReleaseError, match="lockfile out of date"):
        _install(checkout, FakeTools(commit=SHA_B, uv_fails=True))
    assert release.current()["commit"] == SHA_A
    assert not (releases / f"9.9.9-{SHA_B[:12]}").exists()


def test_a_release_that_imports_the_checkout_is_refused(releases, checkout):
    with pytest.raises(release.ReleaseError, match="not a pinned copy"):
        _install(checkout, FakeTools(imports_from=checkout / "mseo" / "__init__.py"))
    assert release.current() is None


def test_dry_run_writes_nothing(releases, checkout):
    out, tools = _install(checkout, dry_run=True)
    assert out["status"] == "dry-run" and not releases.exists() and tools.ran("uv") == []


def test_install_needs_a_git_checkout(releases, tmp_path, capsys):
    assert cli.main(["release", "install", "--source", str(tmp_path / "nowhere")]) == EXIT_COULD_NOT_RUN
    assert "not a git checkout" in capsys.readouterr().err


def test_status_says_no_release_with_exit_1(releases, capsys):
    assert cli.main(["release", "status"]) == EXIT_FAIL
    assert "mseo release install" in capsys.readouterr().out


# ---------------------------------------------------------------- plists and the guard

@pytest.fixture
def ws(root, monkeypatch, tmp_path):
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("MSEO_LAUNCH_AGENTS", str(tmp_path / "LaunchAgents"))
    return workspace.open("fx", keychain=FakeKeychain())


def test_plists_run_the_pinned_release_once_one_is_installed(ws, releases, checkout):
    assert schedule.weekly_plist(ws)["ProgramArguments"][0] == sys.executable  # no release yet: as before
    _install(checkout)
    pinned = str(releases / "current" / "bin" / "python3")
    for plist in (schedule.weekly_plist(ws), schedule.sign_in_plist(ws), schedule.monthly_plist(ws),
                  schedule.watchdog_plist()):
        assert plist["ProgramArguments"][:3] == [pinned, "-P", "-m"]


def test_schedule_generate_warns_while_jobs_would_run_from_a_checkout(ws, releases, checkout, capsys):
    assert cli.main(["schedule", "generate", "--workspace", "fx", "--dry-run"], keychain=FakeKeychain()) == EXIT_OK
    assert "mseo release install" in capsys.readouterr().out
    _install(checkout)
    assert cli.main(["schedule", "generate", "--workspace", "fx", "--dry-run"], keychain=FakeKeychain()) == EXIT_OK
    assert "mseo release install" not in capsys.readouterr().out


RELEASE_PYTHON = Path("/opt/uv-python/cpython-3.13.3-macos-aarch64-none")


def _running_from_current(monkeypatch, releases):
    (releases / "current" / "pyvenv.cfg").write_text(f"home = {RELEASE_PYTHON / 'bin'}\nversion_info = 3.13.3\n")
    monkeypatch.setattr(sys, "prefix", str(releases / "current"))
    monkeypatch.setattr(sys, "executable", str((releases / "current").resolve() / "bin" / "python3"))


def test_a_seal_made_from_the_release_names_current_not_a_version(ws, releases, checkout, monkeypatch):
    _install(checkout)
    _running_from_current(monkeypatch, releases)
    assert seal.guard_command().startswith(str(releases / "current" / "bin" / "python3") + " ")
    seal.uv_sync()  # nothing to build: the release venv was built locked at install (no pyproject.toml to sync)
    fs = seal.generate_settings("fx", ws.root.parent)["sandbox"]["filesystem"]
    assert str(releases) in fs["denyWrite"]
    # the release read set: the releases folder and the interpreter its venv names, never a checkout's docs or .git
    assert str(releases) in fs["allowRead"] and str(RELEASE_PYTHON) in fs["allowRead"]
    assert not any(p.endswith(("/docs", "/.git")) for p in fs["denyRead"])


# ---------------------------------------------------------------- doctor

def _write_plist(ws, kind: str, python: str) -> None:
    folder = schedule.agents_dir()
    folder.mkdir(parents=True, exist_ok=True)
    label = schedule.label(ws.slug, kind)
    (folder / f"{label}.plist").write_bytes(plistlib.dumps({"Label": label, "ProgramArguments": [python, "-P", "-m", "mseo"]}))


def _release_checks(ws) -> dict:
    return {c["check"]: c for c in doctor.run(ws, chrome_state=Path("/nonexistent")).checks
            if c["check"] in (doctor.JOBS_PINNED, doctor.GUARD_PINNED)}


def test_doctor_fails_while_a_plist_runs_from_the_checkout(ws, releases, checkout, root):
    seal_for_tests(root)
    _write_plist(ws, "weekly", "/Users/op/checkout/.venv/bin/python3")
    jobs = _release_checks(ws)[doctor.JOBS_PINNED]
    assert not jobs["ok"] and "mseo release install" in jobs["detail"]  # no release at all
    _install(checkout)
    jobs = _release_checks(ws)[doctor.JOBS_PINNED]
    assert not jobs["ok"] and "com.mseo.fx.weekly" in jobs["detail"] and "schedule generate" in jobs["detail"]
    _write_plist(ws, "weekly", str(releases / "current" / "bin" / "python3"))
    assert _release_checks(ws)[doctor.JOBS_PINNED]["ok"]


def test_an_api_only_workspace_has_no_chrome_guard_to_pin(ws, releases, checkout, root):
    seal_for_tests(root)
    _install(checkout)
    _write_plist(ws, "weekly", str(releases / "current" / "bin" / "python3"))
    assert doctor.GUARD_PINNED not in _release_checks(ws)


def test_doctor_fails_while_the_guard_runs_from_the_checkout(dormant_browser, ws, releases, checkout, root,
                                                             monkeypatch):
    """The Chrome guard lives in the pull settings, which only a browser workspace has (dormant code)."""
    from tests.conftest import browser_only, edit_config

    edit_config(root, "fx", browser_only)
    seal_for_tests(root)  # sealed by this (checkout) interpreter
    _install(checkout)
    _write_plist(ws, "weekly", str(releases / "current" / "bin" / "python3"))
    guard =_release_checks(ws)[doctor.GUARD_PINNED]
    assert not guard["ok"] and "workspace seal" in guard["detail"]
    _running_from_current(monkeypatch, releases)
    monkeypatch.setattr(seal.os, "access", lambda path, mode: True)  # the fake release python is not executable
    seal_for_tests(root)
    assert _release_checks(ws)[doctor.GUARD_PINNED]["ok"]


def test_doctor_has_nothing_to_say_about_releases_before_any_job_is_scheduled(ws, releases, root):
    seal_for_tests(root)
    checks = _release_checks(ws)
    assert checks[doctor.JOBS_PINNED]["ok"] and doctor.GUARD_PINNED not in checks
    assert json.dumps(checks)  # plain data


# ---------------------------------------------------------------- review of the fixes: Low 4 and Low 6

@pytest.mark.parametrize("boom", [KeyboardInterrupt(), OSError("disk full"), RuntimeError("unexpected")])
def test_an_interrupted_or_crashed_build_leaves_no_marker_less_folder(releases, checkout, boom):
    class Crashing(FakeTools):
        def __call__(self, argv, *, env=None):
            if argv[0] == "uv":
                (Path(env["UV_PROJECT_ENVIRONMENT"]) / "bin").mkdir(parents=True)  # a half-built venv
                raise boom
            return super().__call__(argv, env=env)

    with pytest.raises((type(boom), release.ReleaseError)):
        _install(checkout, Crashing())
    assert not (releases / f"9.9.9-{SHA_A[:12]}").exists() and release.current() is None
    out, _ = _install(checkout)  # and the next install is not blocked by a leftover
    assert out["status"] == "installed"


def test_a_marker_that_cannot_be_written_leaves_no_folder(releases, checkout, monkeypatch):
    def refuse(path, data, **kw):
        raise OSError("read-only file system")

    monkeypatch.setattr(release, "write_json_atomic", refuse)
    with pytest.raises(OSError):
        _install(checkout)
    assert not (releases / f"9.9.9-{SHA_A[:12]}").exists()


def test_a_custom_releases_folder_reaches_the_job(ws, releases, checkout):
    """A job must look for `current` where the operator installed it, not in the default folder."""
    _install(checkout)
    for plist in (schedule.weekly_plist(ws), schedule.watchdog_plist()):
        assert plist["EnvironmentVariables"]["MSEO_RELEASES"] == str(releases)
