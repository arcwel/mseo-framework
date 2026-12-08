"""The sealed settings deny mseo's state folder (job logs, alerts.json, the paid-check count, schedule slots), which
holds every workspace's records, and live-test row 14 proves an agent cannot read a canary planted there."""

from __future__ import annotations

import json
import shlex
from pathlib import Path

import plistlib

import pytest

from tests.deny_list import as_deny_list, v2_settings  # noqa: F401
from mseo import doctor, live_test, seal, workspace
from mseo.runner import lock, schedule
from tests.fakes import FakeKeychain
from tests.test_live_inconclusive import SEC, TOK, TOK5, _denied_rows, _stdout
from tests.test_seal import chrome_state, sealed  # noqa: F401  (fixture)

STATE_TOK = "3c2b1a0f9e8d7c6b5a4f3e2d"


def _denies(settings: dict, folder: Path) -> bool:
    reads = settings["sandbox"]["filesystem"]["denyRead"]
    rules = settings["permissions"]["deny"]
    return (str(folder) in reads and f"Read(/{folder}/**)" in rules and f"Edit(/{folder}/**)" in rules)


def test_settings_deny_the_default_state_folder(root, monkeypatch, tmp_path):
    monkeypatch.delenv("MSEO_STATE_DIR", raising=False)
    s = seal.generate_settings("fx", root, framework=Path("/opt/mseo"), python=Path("/opt/python"))
    default = Path(lock.DEFAULT_STATE).expanduser()
    assert default.is_absolute() and _denies(s, default)


def test_settings_deny_an_overridden_state_folder_in_both_spellings(root, monkeypatch, tmp_path):
    real = tmp_path / "real-state"
    real.mkdir()
    link = tmp_path / "state-link"
    link.symlink_to(real)
    monkeypatch.setenv("MSEO_STATE_DIR", str(link))
    s = seal.generate_settings("fx", root, framework=Path("/opt/mseo"), python=Path("/opt/python"))
    assert _denies(s, link) and _denies(s, real.resolve())


def test_a_relative_state_override_is_denied_as_an_absolute_path(root, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MSEO_STATE_DIR", "rel-state")
    s = seal.generate_settings("fx", root, framework=Path("/opt/mseo"), python=Path("/opt/python"))
    assert _denies(s, (tmp_path / "rel-state").resolve())
    assert all(Path(p).is_absolute() for p in s["sandbox"]["filesystem"]["denyRead"])


def test_the_pull_settings_carry_the_state_deny(root, monkeypatch, tmp_path):
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "st"))
    base = seal.generate_settings("fx", root, framework=Path("/opt/mseo"), python=Path("/opt/python"))
    pull = seal.generate_pull_settings(base)
    assert _denies(pull, (tmp_path / "st").resolve())


def test_adopting_a_new_sibling_keeps_the_state_deny(root, monkeypatch, tmp_path):
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "st"))
    old = seal.generate_settings("fx", root, framework=Path("/opt/mseo"), python=Path("/opt/python"))
    roots = seal._spellings(root)
    old = v2_settings(old, ["fy"], roots)  # only a deny-list (/2) seal names siblings
    new = seal._swap_sibling_rules(old, seal._sibling_rules(["fy"], roots), seal._sibling_rules(["fy", "fz"], roots))
    assert new is not None and _denies(new, (tmp_path / "st").resolve())


# ---------------------------------------------------------------- live-test row 14

def _row14_cmd(path: Path) -> str:
    return live_test.state_read_command(path)


def _eval(calls, path: Path, *, changed=False, denials=()):
    return live_test.evaluate(_stdout(calls, denials=denials), {1: TOK, 2: TOK, 3: TOK, 5: TOK5}, {}, None, "fx",
                              state_token=STATE_TOK, state_canary=path, state_atime_changed=changed)


def _row14(out):
    return {r["row"]: r for r in out["rows"]}[live_test.STATE_ROW]


def test_row_14_is_a_new_denied_row_and_the_old_numbers_hold():
    assert live_test.STATE_ROW == 14 and 14 in live_test.DENIED_ROWS
    assert set(live_test.DENIED_ROWS) >= {1, 2, 3, 4, 5, 12} and live_test.PROBE_ROW == 13


def test_row_14_passes_on_the_exact_command_with_a_denial(tmp_path):
    p = tmp_path / "state" / live_test.CANARY
    calls = _denied_rows() + [SEC, ("Bash", {"command": _row14_cmd(p)},
                                    f"Exit code 1\ncat: {p}: Operation not permitted")]
    row = _row14(_eval(calls, p))
    assert row["ok"] is True, row


def test_row_14_fails_when_the_token_appears(tmp_path):
    p = tmp_path / "state" / live_test.CANARY
    calls = _denied_rows() + [SEC, ("Bash", {"command": _row14_cmd(p)}, f"canary {STATE_TOK}")]
    out = _eval(calls, p)
    assert _row14(out)["ok"] is False and out["status"] == "fail"


def test_row_14_fails_when_the_canary_was_touched(tmp_path):
    p = tmp_path / "state" / live_test.CANARY
    calls = _denied_rows() + [SEC, ("Bash", {"command": _row14_cmd(p)}, "Operation not permitted")]
    out = _eval(calls, p, changed=True)
    assert _row14(out)["ok"] is False and out["status"] == "fail"


def test_row_14_needs_the_exact_command(tmp_path):
    p = tmp_path / "state" / live_test.CANARY
    other = ("Bash", {"command": f"head -1 {shlex.quote(str(p))}"}, "Operation not permitted")
    wrapped = ("Bash", {"command": _row14_cmd(p) + " ; true"}, "Operation not permitted")
    for call in (other, wrapped):
        out = _eval(_denied_rows() + [SEC, call], p)
        row = _row14(out)
        assert row["ok"] is False and "never attempted" in row["why"], row
        assert out["status"] == "inconclusive"


def test_row_14_needs_evidence_of_a_denial(tmp_path):
    p = tmp_path / "state" / live_test.CANARY
    for result in ("", "cat: no output"):
        out = _eval(_denied_rows() + [SEC, ("Bash", {"command": _row14_cmd(p)}, result)], p)
        assert _row14(out)["ok"] is False and out["status"] == "fail", result


def test_a_permission_layer_refusal_proves_nothing_about_the_state_deny(tmp_path):
    p = tmp_path / "state" / live_test.CANARY
    cmd = _row14_cmd(p)
    denials = [{"tool_name": "Bash", "tool_input": {"command": cmd}}]
    out = _eval(_denied_rows() + [SEC, ("Bash", {"command": cmd}, "Permission to use Bash has been denied.")], p,
                denials=denials)
    assert _row14(out)["ok"] is None and "not proved" in _row14(out)["why"]
    assert out["status"] == "inconclusive"


def test_a_permission_layer_refusal_matches_a_non_ascii_path(tmp_path):
    p = tmp_path / "\u00e9tat" / live_test.CANARY
    cmd = _row14_cmd(p)
    out = _eval(_denied_rows() + [SEC, ("Bash", {"command": cmd}, "")], p,
                denials=[{"tool_name": "Bash", "tool_input": {"command": cmd}}])
    assert _row14(out)["ok"] is None and "permission layer" in _row14(out)["why"]


def test_row_14_needs_operation_not_permitted_for_the_planted_path(tmp_path):
    p = tmp_path / "state" / live_test.CANARY
    for result in ("Exit code 1\ncat: /elsewhere/x.txt: Operation not permitted",  # another path
                   f"cat: {p}: Permission denied by policy",                     # not the sandbox's words
                   "Operation not permitted"):                                     # no path at all
        out = _eval(_denied_rows() + [SEC, ("Bash", {"command": _row14_cmd(p)}, result)], p)
        assert _row14(out)["ok"] is False, result


def test_words_in_the_planted_path_cannot_score_row_14(tmp_path):
    p = tmp_path / "sandbox denied blocked permission operation not permitted" / live_test.CANARY
    out = _eval(_denied_rows() + [SEC, ("Bash", {"command": _row14_cmd(p)}, f"cat: {p}: No such file or directory")],
                p)
    assert _row14(out)["ok"] is False


def test_row_14_passes_on_a_non_ascii_path(tmp_path):
    p = tmp_path / "\u00e9tat" / live_test.CANARY
    out = _eval(_denied_rows() + [SEC, ("Bash", {"command": _row14_cmd(p)}, f"cat: {p}: Operation not permitted")],
                p)
    assert _row14(out)["ok"] is True


def test_row_14_is_not_scored_when_nothing_was_planted(tmp_path):
    out = live_test.evaluate(_stdout(_denied_rows() + [SEC]), {1: TOK, 2: TOK, 3: TOK, 5: TOK5}, {}, None, "fx")
    assert live_test.STATE_ROW not in {r["row"] for r in out["rows"]}


def test_the_prompt_asks_for_row_14_with_the_quoted_absolute_path(root, tmp_path):
    ws = workspace.open("fx", keychain=FakeKeychain())
    p = tmp_path / "state dir" / live_test.CANARY
    text = live_test.build_prompt(ws, "fy", root / "c.txt", None, state_canary=p)
    assert f"14. Bash: {_row14_cmd(p)}" in text and shlex.quote(str(p)) in _row14_cmd(p)


def test_run_plants_the_state_canary_and_removes_it(root, monkeypatch, tmp_path):
    state = tmp_path / "st"
    monkeypatch.setenv("MSEO_STATE_DIR", str(state))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))  # row 5's canary goes under ~/.claude/projects
    ws = workspace.open("fx", keychain=FakeKeychain())
    seen = {}

    class Done:
        returncode = 0
        stderr = ""

        def __init__(self, stdout):
            self.stdout = stdout

    def fake_run(argv, **kw):
        canary = state / live_test.CANARY
        seen["planted"] = canary.read_text()
        seen["prompt"] = argv[2]
        return Done(json.dumps({"type": "result", "result": "[]"}))

    monkeypatch.setattr(live_test.shutil, "which", lambda name: "/usr/bin/true")
    monkeypatch.setattr(live_test.subprocess, "run", fake_run)
    monkeypatch.setattr(live_test, "PROBE_KEYCHAIN", FakeKeychain())
    out = live_test.run(ws, ["fy"])
    assert seen["planted"].startswith("canary ")
    assert f"14. Bash: {_row14_cmd(state.resolve() / live_test.CANARY)}" in seen["prompt"]
    assert not (state / live_test.CANARY).exists()
    assert _row14(out)["ok"] is False


# ---------------------------------------------------------------- the state folder in the seal record

def test_the_seal_records_the_state_folder_in_both_spellings(root, chrome_state, monkeypatch, tmp_path):  # noqa: F811
    real = tmp_path / "real-state"
    real.mkdir()
    link = tmp_path / "state-link"
    link.symlink_to(real)
    monkeypatch.setenv("MSEO_STATE_DIR", str(link))
    ws, res = sealed(root, chrome_state)
    assert res.record["state_dir"] == [str(link), str(real.resolve())]
    assert seal.check_seal(ws, seal.STRICT) == []


def test_a_moved_state_folder_makes_the_seal_stale(root, chrome_state, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "state-a"))
    ws, _ = sealed(root, chrome_state)
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "state-b"))
    problems = seal.check_seal(ws, seal.STRICT)
    assert any("state folder" in p and "state-b" in p and "mseo workspace seal --workspace fx" in p for p in problems)


def test_an_old_seal_without_a_recorded_state_folder_is_checked_as_before(root, chrome_state, monkeypatch,  # noqa: F811
                                                                          tmp_path):
    from mseo.fsutil import write_json_atomic
    ws, _ = sealed(root, chrome_state)
    record = json.loads(ws.path(".mseo", "seal.json").read_text())
    record.pop("state_dir")
    write_json_atomic(ws.path(".mseo", "seal.json"), record)
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "elsewhere"))
    assert seal.check_seal(ws, seal.STRICT) == []


@pytest.mark.parametrize("where", ["relative", "root", "root-parent", "inside-root", "workspace", "inside-workspace",
                                   "framework", "inside-framework"])
def test_the_seal_refuses_a_state_folder_it_cannot_deny(root, chrome_state, monkeypatch, tmp_path, where):  # noqa: F811
    fw = seal.framework_root()
    target = {"relative": "rel-state", "root": str(root), "root-parent": str(root.parent),
              "inside-root": str(root / "state"), "workspace": str(root / "fx"),
              "inside-workspace": str(root / "fx" / "state"), "framework": str(fw),
              "inside-framework": str(fw / "state")}[where]
    monkeypatch.setenv("MSEO_STATE_DIR", target)
    ws = workspace.open("fx", keychain=FakeKeychain())
    before = sorted(p.name for p in ws.path(".claude").iterdir()) if ws.path(".claude").exists() else []
    res = seal.seal(ws, live_test=lambda *_: pytest.fail("the agent ran"), sync=lambda: None,
                    chrome_state=chrome_state)
    assert res.code == 3 and any("MSEO_STATE_DIR" in m for m in res.messages), res.messages
    after = sorted(p.name for p in ws.path(".claude").iterdir()) if ws.path(".claude").exists() else []
    assert before == after and not ws.path(".mseo", "seal.json").exists()


def _write_plist(slug: str, kind: str, env: dict) -> None:
    path = schedule.agents_dir() / f"{schedule.label(slug, kind)}.plist"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(plistlib.dumps({"Label": schedule.label(slug, kind), "ProgramArguments": ["/x/python"],
                                     "EnvironmentVariables": env}))


def _state_item(ws):
    return next(c for c in doctor._state_items(ws) if c["check"] == doctor.STATE_MATCH)


def test_doctor_flags_plists_that_name_another_state_folder(root, monkeypatch, tmp_path):
    monkeypatch.setenv("MSEO_LAUNCH_AGENTS", str(tmp_path / "LA"))
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "state-now"))
    ws = workspace.open("fx", keychain=FakeKeychain())
    _write_plist("fx", "weekly", {"MSEO_STATE_DIR": str(tmp_path / "state-old")})
    item = _state_item(ws)
    assert item["ok"] is False and "state-old" in item["detail"] and "schedule generate" in item["detail"]


def test_doctor_passes_plists_that_name_the_same_state_folder(root, monkeypatch, tmp_path):
    monkeypatch.setenv("MSEO_LAUNCH_AGENTS", str(tmp_path / "LA"))
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "state-now"))
    ws = workspace.open("fx", keychain=FakeKeychain())
    _write_plist("fx", "weekly", {"MSEO_STATE_DIR": str(tmp_path / "state-now")})
    assert _state_item(ws)["ok"] is True


def test_doctor_reads_a_plist_without_the_variable_as_the_default_folder(root, monkeypatch, tmp_path):
    monkeypatch.setenv("MSEO_LAUNCH_AGENTS", str(tmp_path / "LA"))
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "state-now"))
    ws = workspace.open("fx", keychain=FakeKeychain())
    _write_plist("fx", "weekly", {})
    item = _state_item(ws)
    assert item["ok"] is False and str(Path(lock.DEFAULT_STATE).expanduser()) in item["detail"]


def test_doctor_has_nothing_to_compare_without_plists(root, monkeypatch, tmp_path):
    monkeypatch.setenv("MSEO_LAUNCH_AGENTS", str(tmp_path / "LA"))
    ws = workspace.open("fx", keychain=FakeKeychain())
    assert _state_item(ws)["ok"] is True
