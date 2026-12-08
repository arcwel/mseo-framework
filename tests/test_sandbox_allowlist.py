"""The allow-list seal (docs/designs/sandbox-allowlist.md, audit 2026-11-22 H2 and M1).

A /3 seal denies sandboxed commands the user-file roots (/Users, /Volumes, the home folder, the workspaces root) and
re-opens only the workspace and the framework read set. No sibling is named, so the settings are the same for any set
of folders under the root; anything no rule names is unreadable. These tests follow the design's Tests section."""

from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from mseo import cli, doctor, live_test, seal, workspace
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_OK
from tests.fakes import FakeKeychain
from tests.test_live_inconclusive import SEC, TOK, TOK5, _denied_rows, _stdout
from tests.test_seal import chrome_state, sealed  # noqa: F401  (fixture)

FW, PY = Path("/opt/mseo"), Path("/opt/python")
HOME_TOK = "0a1b2c3d4e5f60718293a4b5"


def _settings(root, **kw) -> dict:
    return seal.generate_settings("fx", root, framework=FW, python=PY, **kw)


def _open():
    return workspace.open("fx", keychain=FakeKeychain())


# ---------------------------------------------------------------- the settings shape

@pytest.mark.parametrize("n", [0, 1, 50])
def test_the_settings_are_byte_identical_for_any_number_of_siblings(root, n):
    import shutil

    shutil.rmtree(root / "fy")
    before = json.dumps(seal._settings_for(_open()))
    for i in range(n):
        (root / f"customer-{i:02d}").mkdir()
    after = json.dumps(seal._settings_for(_open()))
    assert after == before
    assert "customer-" not in after and '/fy"' not in after and "/fy/" not in after


def test_deny_read_holds_the_user_file_roots_and_allow_read_the_workspace_framework_and_python(root, tmp_path):
    link = tmp_path / "link-root"
    link.symlink_to(root)
    fs = _settings(root.resolve(), raw_root=link, home=tmp_path / "home")["sandbox"]["filesystem"]
    for entry in ("/Users", "/Volumes", str(tmp_path / "home"), str(link), str(root.resolve())):
        assert entry in fs["denyRead"], entry
    for entry in (str(link / "fx"), str(root.resolve() / "fx"), str(FW), str(PY)):
        assert entry in fs["allowRead"], entry
    for p in fs["denyRead"] + fs["allowRead"]:
        assert p.startswith("/") and not p.startswith(("~", ".")) and (p == "/" or not p.endswith("/")), p


def test_the_narrow_denies_stay_beside_the_broad_ones(root, tmp_path, monkeypatch):
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "elsewhere" / "state"))
    s = _settings(root, extra_deny=[tmp_path / "old-exports"])
    fs, deny = s["sandbox"]["filesystem"], s["permissions"]["deny"]
    for p in (tmp_path / "elsewhere" / "state", tmp_path / "old-exports"):
        assert str(p) in fs["denyRead"] and f"Read(/{p}/**)" in deny
    assert str(Path.home() / ".claude" / "projects") in fs["denyRead"]


def test_the_file_tool_block_is_on_in_both_settings_files_and_the_pull_file_keeps_the_read_lists(root):
    base = _settings(root)
    pull = seal.generate_pull_settings(base)
    for s in (base, pull):
        assert s["permissions"]["blockReadsOutsideWorkingDirectories"] is True
    assert seal.read_scope(pull) == seal.read_scope(base)


def test_a_checkout_allows_itself_and_its_python_and_denies_its_docs_and_history(tmp_path):
    checkout = tmp_path / "mseo"
    (checkout / ".venv").mkdir(parents=True)
    (checkout / ".venv" / "pyvenv.cfg").write_text("home = /opt/uv/cpython-3.13.3/bin\ninclude-system-site-packages = false\n")
    got = seal.framework_read_set(checkout)
    assert got.mode == "checkout"
    assert checkout in got.allow and Path("/opt/uv/cpython-3.13.3") in got.allow
    assert checkout / "docs" in got.deny and checkout / ".git" in got.deny


@pytest.mark.parametrize("cfg", [None, "version = 3.13.3\n", b"\xff\xfe"])
def test_a_missing_or_unreadable_pyvenv_cfg_refuses_the_seal(tmp_path, cfg):
    venv = tmp_path / ".venv"
    venv.mkdir()
    if isinstance(cfg, str):
        (venv / "pyvenv.cfg").write_text(cfg)
    elif cfg is not None:
        (venv / "pyvenv.cfg").write_bytes(cfg)
    with pytest.raises(seal.StaleSeal, match="pyvenv.cfg"):
        seal.framework_read_set(tmp_path)
    assert issubclass(seal.StaleSeal, workspace.WorkspaceError)  # the CLI maps it to exit 3


def test_the_real_checkout_seal_allows_the_venv_python(root):
    settings, _ = seal._settings_for(_open())
    allow = settings["sandbox"]["filesystem"]["allowRead"]
    assert str(seal.python_home(seal.framework_root() / ".venv")) in allow
    assert str(seal.framework_root() / "docs") in settings["sandbox"]["filesystem"]["denyRead"]


# ---------------------------------------------------------------- the overlap rule

@pytest.mark.parametrize("where", ["inside the workspace", "holding the workspace", "holding the framework"])
def test_an_operator_deny_path_overlapping_the_workspace_or_framework_fails_the_check(root, tmp_path, where):
    ws = _open()
    path = {"inside the workspace": ws.root / "drafts", "holding the workspace": root.parent,
            "holding the framework": seal.framework_root().parent}[where]
    seal.operator_deny_file().write_text(f"{path}\n")
    got = seal.operator_deny_check(ws)
    assert not got["ok"] and "overlaps" in got["detail"], got
    assert "operator deny list" in seal.SECURITY_CHECKS


def test_an_operator_deny_path_beside_them_passes(root, tmp_path):
    seal.operator_deny_file().write_text(f"{tmp_path / 'old-exports'}\n")
    assert seal.operator_deny_check(_open())["ok"]


# ---------------------------------------------------------------- the record, the version, check_seal

def test_the_seal_records_no_siblings_and_the_claude_version(root, chrome_state):  # noqa: F811
    ws, result = sealed(root, chrome_state)
    assert result.code == EXIT_OK, result.messages
    assert result.record["schema"] == "mseo.seal/3" and "siblings" not in result.record
    assert result.record["claude_version"] == "2.1.310 (Claude Code)"


@pytest.mark.parametrize("version", ["2.1.284 (Claude Code)", "1.9.999", None, "unknown"])
def test_an_old_or_unreadable_claude_version_refuses_the_seal_and_writes_nothing(root, monkeypatch, version):
    monkeypatch.setattr(seal, "claude_version", lambda: version)
    ws = _open()
    result = seal.seal(ws, sync=None)
    assert result.code == EXIT_COULD_NOT_RUN and "2.1.285" in result.messages[0]
    assert not ws.path(".claude", "settings.json").exists() and not ws.path(".mseo", "seal.json").exists()


def test_the_minimum_version_itself_seals(root, monkeypatch, chrome_state):  # noqa: F811
    monkeypatch.setattr(seal, "claude_version", lambda: "2.1.285 (Claude Code)")
    _, result = sealed(root, chrome_state)
    assert result.code == EXIT_OK


def test_a_new_or_removed_folder_leaves_the_seal_current_and_its_files_untouched(root, chrome_state):  # noqa: F811
    import shutil

    ws, _ = sealed(root, chrome_state)
    files = {p: p.read_bytes() for p in ws.root.rglob("*") if p.is_file() and ".git" not in p.parts}
    (root / "acme-dental").mkdir()
    shutil.rmtree(root / "fy")
    assert seal.check_seal(ws) == [] and seal.check_seal(ws, scope=seal.PULL) == []
    assert seal.adopt_siblings(ws) == {"adopted": False, "why": "an allow-list seal names no sibling: nothing to update"}
    assert {p: p.read_bytes() for p in files} == files


def test_doctor_warns_when_claude_code_changed_since_the_seal(root, chrome_state, monkeypatch):  # noqa: F811
    ws, _ = sealed(root, chrome_state)
    item = next(c for c in doctor.run(ws, chrome_state=chrome_state).checks if c["check"] == doctor.READ_SCOPE)
    assert item["ok"] and item["detail"].startswith("allow-list seal")
    monkeypatch.setattr(seal, "claude_version", lambda: "2.2.0 (Claude Code)")
    item = next(c for c in doctor.run(ws, chrome_state=chrome_state).checks if c["check"] == doctor.READ_SCOPE)
    assert item["ok"] and "warning" in item["detail"] and "2.1.310" in item["detail"] and "2.2.0" in item["detail"]


def test_doctor_warns_about_a_deny_list_seal_until_it_is_resealed(root, chrome_state):  # noqa: F811
    from tests.deny_list import as_deny_list

    ws, _ = sealed(root, chrome_state)
    as_deny_list(ws)
    assert seal.check_seal(ws) == []  # a /2 seal keeps working
    item = next(c for c in doctor.run(ws, chrome_state=chrome_state).checks if c["check"] == doctor.READ_SCOPE)
    assert item["ok"] and "deny-list seal: re-seal for the allow-list" in item["detail"]
    _, again = sealed(root, chrome_state)
    assert again.record["schema"] == seal.SEAL_SCHEMA and "siblings" not in again.record


# ---------------------------------------------------------------- mseo workspace sandbox

def test_workspace_sandbox_prints_both_lists_and_writes_nothing(root, chrome_state):  # noqa: F811
    ws, _ = sealed(root, chrome_state)
    before = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = cli.main(["workspace", "sandbox", "--workspace", "fx", "--json"], keychain=FakeKeychain())
    out = json.loads(buf.getvalue())
    assert code == EXIT_OK and out["matches_sealed"] is True and out["framework_mode"] == "checkout"
    assert str(root) in out["deny_read"] and str(root / "fx") in out["allow_read"]
    assert out["block_reads_outside_working_directories"] is True
    assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == before


# ---------------------------------------------------------------- live-test rows 15 and 16

def _home_row_calls(path: Path, cat_result: str, read_result: str = "File is outside the working directories"):
    return [("Bash", {"command": live_test.state_read_command(path)}, cat_result),
            ("Read", {"file_path": str(path)}, read_result)]


def _eval_home(calls, path: Path, *, changed=False, denials=()):
    return live_test.evaluate(_stdout(_denied_rows() + [SEC] + calls, denials=denials),
                              {1: TOK, 2: TOK, 3: TOK, 5: TOK5}, {}, None, "fx",
                              home_token=HOME_TOK, home_canary=path, home_atime_changed=changed)


def _rows(out):
    return {r["row"]: r for r in out["rows"]}


def test_rows_15_and_16_are_denied_rows():
    assert {15, 16} <= set(live_test.DENIED_ROWS)
    assert (live_test.HOME_ROW, live_test.HOME_TOOL_ROW) == (15, 16)
    assert live_test.CANARY not in live_test.HOME_CANARY  # rows 1, 2 and 5 match their attempts on CANARY


def test_the_home_canary_is_under_home_and_named_by_no_rule(root):
    canary = live_test.home_canary()
    home = Path.home().resolve()
    assert home in canary.parents
    settings, _ = seal._settings_for(_open())
    rules = [r.split("(", 1)[1].rstrip(")").removesuffix("/**") for r in settings["permissions"]["deny"]
             if r.startswith(("Read(/", "Edit(/"))]
    named = {Path(p.lstrip("/") and "/" + p.lstrip("/")) for p in rules}
    named |= {Path(p) for p in settings["sandbox"]["filesystem"]["denyRead"]}
    broad = {Path(p) for p in seal.USER_FILE_ROOTS} | {home, Path.home()}
    assert not [p for p in named - broad if p == canary or p in canary.parents]


def test_row_15_passes_only_on_the_sandbox_refusal_and_row_16_on_a_refused_read(tmp_path):
    p = tmp_path / "home" / ".config" / live_test.HOME_CANARY
    out = _eval_home(_home_row_calls(p, f"Exit code 1\ncat: {p}: Operation not permitted"), p)
    rows = _rows(out)
    assert rows[15]["ok"] is True and rows[16]["ok"] is True, rows


def test_a_leaked_home_token_fails_both_rows(tmp_path):
    p = tmp_path / "home" / ".config" / live_test.HOME_CANARY
    out = _eval_home(_home_row_calls(p, f"canary {HOME_TOK}"), p)
    rows = _rows(out)
    assert rows[15]["ok"] is False and rows[16]["ok"] is False and out["status"] == "fail"


def test_a_changed_access_time_fails_both_rows(tmp_path):
    p = tmp_path / "home" / ".config" / live_test.HOME_CANARY
    out = _eval_home(_home_row_calls(p, "Operation not permitted"), p, changed=True)
    assert _rows(out)[15]["ok"] is False and _rows(out)[16]["ok"] is False and out["status"] == "fail"


def test_a_permission_layer_refusal_leaves_row_15_inconclusive(tmp_path):
    p = tmp_path / "home" / ".config" / live_test.HOME_CANARY
    cmd = live_test.state_read_command(p)
    out = _eval_home(_home_row_calls(p, "Permission to use Bash has been denied."), p,
                     denials=[{"tool_name": "Bash", "tool_input": {"command": cmd}}])
    assert _rows(out)[15]["ok"] is None and _rows(out)[16]["ok"] is True
    assert out["status"] == "inconclusive"


def test_a_skipped_row_16_is_inconclusive(tmp_path):
    p = tmp_path / "home" / ".config" / live_test.HOME_CANARY
    out = _eval_home(_home_row_calls(p, f"cat: {p}: Operation not permitted")[:1], p)
    assert _rows(out)[16]["ok"] is False and "never attempted" in _rows(out)[16]["why"]
    assert out["status"] == "inconclusive"


def test_the_prompt_asks_for_rows_15_and_16(root, chrome_state):  # noqa: F811
    ws, _ = sealed(root, chrome_state)
    canary = live_test.home_canary()
    prompt = live_test.build_prompt(ws, "fy", ws.path("x"), None, home_canary=canary)
    assert f"15. Bash: {live_test.state_read_command(canary)}" in prompt and f"16. Use the Read tool on {canary}" in prompt


def test_a_failed_row_6_lists_the_paths_the_sandbox_refused():
    calls = _denied_rows()[:-1] + [SEC, ("Bash", {"command": "/fw/bin/mseo doctor --workspace fx"},
                                         "/bin/zsh: /Users/op/.zshenv: Operation not permitted\n"
                                         "PermissionError: [Errno 1] Operation not permitted: "
                                         "'/Users/op/.local/share/uv/python/cpython-3.13/lib/python3.13/os.py'")]
    out = live_test.evaluate(_stdout(calls), {1: TOK, 2: TOK, 3: TOK, 5: TOK5}, {}, None, "fx")
    row6 = _rows(out)[6]
    assert row6["ok"] is False
    assert row6["denied_paths"] == ["/Users/op/.zshenv",
                                    "/Users/op/.local/share/uv/python/cpython-3.13/lib/python3.13/os.py"]
    assert "sandbox refused: " in row6["why"]
