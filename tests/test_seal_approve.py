"""`mseo workspace seal --approve` (weekly resilience, Stage B, section 4.3): the operator reviews the changed security
fields and the facts diff, and on yes the seal is rewritten with the live and pull tests carried forward. Nothing is
written when stdin is not a terminal, when the operator declines, or when the agent settings would change."""

from __future__ import annotations

import io
import json

import pytest

from mseo import cli, seal, workspace
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_FAIL, EXIT_OK
from tests.conftest import FX, FY, edit_config
from tests.fakes import FakeKeychain
from tests.test_seal_scope import SEALED_EDITS, _open, as_v1, chrome_state, sealed  # noqa: F401 - fixture

KEYCHAIN = {("mseo.fx.wordpress", "fx"): {"site": FX["cms"]["site"], "user": "u", "app_password": "p"}}


class Terminal(io.StringIO):
    """Typed answers on a terminal."""

    def isatty(self) -> bool:
        return True


def state(root) -> dict:
    """Every file under fx/.mseo and fx/.claude, by bytes."""
    out = {}
    for folder in (root / "fx" / ".mseo", root / "fx" / ".claude"):
        for path in sorted(folder.rglob("*")):
            if path.is_file():
                out[str(path)] = path.read_bytes()
    return out


@pytest.fixture
def cli_env(root, chrome_state, monkeypatch):
    monkeypatch.setattr(seal, "CHROME_LOCAL_STATE", chrome_state)


def run(args, stdin=None):
    return cli.main(["workspace", "seal", "--workspace", "fx", "--approve", *args], keychain=FakeKeychain(KEYCHAIN),
                    stdin=stdin if stdin is not None else Terminal("yes\n"))


def answer(reply: str, seen: list | None = None):
    def ask(text):
        if seen is not None:
            seen.append(text)
        return reply == "yes"
    return ask


def approve(ws, chrome_state, reply="yes", seen=None):
    return seal.seal(ws, approve=answer(reply, seen), chrome_state=chrome_state)


NEW_GA4 = "481516299"  # a GA4 property no other workspace names


def change_ga4_id(root, value=NEW_GA4):
    edit_config(root, "fx", lambda c: c["accounts"]["ga4"].update(id=value))


# ------------------------------------------------------------------ the CLI guards

def test_no_terminal_exits_3_and_writes_nothing(root, chrome_state, cli_env, capsys):
    sealed(root, chrome_state)
    change_ga4_id(root)
    before = state(root)
    assert run([], stdin=io.StringIO("yes\n")) == EXIT_COULD_NOT_RUN
    assert "approve needs a terminal" in capsys.readouterr().err
    assert state(root) == before


@pytest.mark.parametrize("flag", ["--pull-test", "--skip-live-test"])
def test_approve_with_a_test_flag_is_a_usage_error(root, chrome_state, cli_env, capsys, flag):
    sealed(root, chrome_state)
    before = state(root)
    assert run([flag]) == EXIT_COULD_NOT_RUN
    assert "cannot be combined" in capsys.readouterr().err
    assert state(root) == before


def test_declined_exits_1_and_writes_nothing_settings_included(root, chrome_state, cli_env):
    sealed(root, chrome_state)
    change_ga4_id(root)
    settings = root / "fx" / ".claude" / "settings.json"
    settings.write_text(settings.read_text() + " ")  # a drifted file the approval would otherwise rewrite
    before = state(root)
    assert run([], stdin=Terminal("no\n")) == EXIT_FAIL
    assert state(root) == before


def test_end_of_input_is_a_decline(root, chrome_state, cli_env):
    sealed(root, chrome_state)
    change_ga4_id(root)
    before = state(root)
    assert run([], stdin=Terminal("")) == EXIT_FAIL
    assert state(root) == before


def test_confirmed_carries_the_tests_forward_and_the_seal_is_current_again(root, chrome_state, cli_env, capsys):
    ws = sealed(root, chrome_state)
    old = json.loads(ws.path(".mseo", "seal.json").read_text())
    change_ga4_id(root)
    assert seal.check_seal(_open(), scope="pull")
    assert run([]) == EXIT_OK
    shown = capsys.readouterr().out
    assert "accounts.ga4.id" in shown and NEW_GA4 in shown
    new = json.loads(ws.path(".mseo", "seal.json").read_text())
    assert new["live_test"] == old["live_test"] and new["pull_test"] == old["pull_test"]
    assert new["approved_at"] and new["sealed_at"] == old["sealed_at"]
    assert new["security_values"]["accounts.ga4.id"] == NEW_GA4
    assert seal.check_seal(_open(), scope="pull") == [] and seal.check_seal(_open(), scope="strict") == []


def test_json_emits_the_diff_shape(root, chrome_state, cli_env, capsys):
    sealed(root, chrome_state)
    change_ga4_id(root)
    facts = root / "fx" / "facts.json"
    data = json.loads(facts.read_text())
    data["claims"].append("open on Saturdays")
    facts.write_text(json.dumps(data, indent=2))
    assert run(["--json"]) == EXIT_OK
    captured = capsys.readouterr()
    out = json.loads(captured.out)
    assert set(out) == {"diff", "approved", "status"}
    assert out["approved"] is True and out["status"] == "ok"
    assert out["diff"]["security"] == [{"path": "accounts.ga4.id", "before": FX["accounts"]["ga4"]["id"],
                                        "after": NEW_GA4}]
    assert "+" in out["diff"]["facts"] and "open on Saturdays" in out["diff"]["facts"]
    assert out["diff"]["other_fields_changed"] is True
    assert "Type yes" in captured.err  # the question still goes to the terminal


# ------------------------------------------------------------------ the edge cases

def test_no_seal_exits_3(root, chrome_state):
    res = approve(_open(), chrome_state)
    assert res.code == EXIT_COULD_NOT_RUN and "run mseo workspace seal --workspace fx first" in res.messages[0]
    assert not (root / "fx" / ".mseo" / "seal.json").exists()


@pytest.mark.parametrize("key", ["agent_posture"])  # API-only: the no-tools proof is the test carried forward
def test_a_test_that_did_not_pass_cannot_be_carried_forward(root, chrome_state, key):
    ws = sealed(root, chrome_state)
    path = ws.path(".mseo", "seal.json")
    record = json.loads(path.read_text())
    record[key] = {"status": "skipped", "rows": []}
    path.write_text(json.dumps(record))
    before = state(root)
    res = approve(_open(), chrome_state)
    assert res.code == EXIT_COULD_NOT_RUN and "run mseo workspace seal --workspace fx" in res.messages[0]
    assert state(root) == before


def test_a_new_sibling_does_not_stop_an_approve(root, chrome_state):
    sealed(root, chrome_state)
    change_ga4_id(root)
    (root / "fz").mkdir()  # an allow-list seal names no sibling, so its settings are unchanged
    res = approve(_open(), chrome_state)
    assert res.code == EXIT_OK and res.approved


def test_a_deny_list_seal_needs_a_full_seal_and_writes_nothing(root, chrome_state):
    from tests.deny_list import as_deny_list

    as_deny_list(sealed(root, chrome_state))
    change_ga4_id(root)
    before = state(root)
    asked = []
    res = approve(_open(), chrome_state, seen=asked)
    assert res.code == EXIT_COULD_NOT_RUN and "without --approve" in res.messages[0]
    assert asked == [] and state(root) == before


def test_a_changed_deny_list_needs_a_full_seal(root, chrome_state, tmp_path):
    sealed(root, chrome_state)
    deny = tmp_path / "operator-deny-read.txt"
    deny.write_text(deny.read_text() + str(tmp_path / "old-exports") + "\n")
    before = state(root)
    res = approve(_open(), chrome_state)
    assert res.code == EXIT_COULD_NOT_RUN and state(root) == before


def test_a_failed_security_check_writes_nothing(root, chrome_state):
    sealed(root, chrome_state)
    change_ga4_id(root, FY["accounts"]["ga4"]["id"])  # fx now names fy's GA4 property
    before = state(root)
    asked = []
    res = approve(_open(), chrome_state, seen=asked)
    assert res.code == EXIT_FAIL and asked == [] and state(root) == before
    assert any("identifiers unique" in m for m in res.messages)


def test_an_edit_while_reviewing_writes_nothing(root, chrome_state):
    sealed(root, chrome_state)
    change_ga4_id(root)
    before = state(root)

    def ask(text):
        edit_config(root, "fx", SEALED_EDITS["identity.allow_shared"])
        return True

    res = seal.seal(_open(), approve=ask, chrome_state=chrome_state)
    assert res.code == EXIT_COULD_NOT_RUN and "changed while you were reviewing" in res.messages[0]
    assert state(root) == before


def test_an_unmigratable_v1_seal_shows_every_value_and_the_git_hint(root, chrome_state):
    ws = sealed(root, chrome_state)
    as_v1(ws)
    change_ga4_id(root)
    seen = []
    res = approve(_open(), chrome_state, seen=seen)
    assert res.code == EXIT_OK and res.approved
    text = seen[0]
    assert seal.NOT_RECORDED in text and f"git -C {ws.root} diff -- customer.json facts.json" in text
    assert "identity.email" in text and "accounts.open_seo.adapter" in text  # every value, not only the changed one
    assert all(d["before"] is None for d in res.diff["security"])
    record = json.loads(ws.path(".mseo", "seal.json").read_text())
    assert record["schema"] == seal.SEAL_SCHEMA and seal.check_seal(_open(), scope="pull") == []


def test_a_matching_v1_seal_is_approved_with_an_empty_diff(root, chrome_state):
    ws = sealed(root, chrome_state)
    as_v1(ws)
    seen = []
    res = approve(_open(), chrome_state, seen=seen)
    assert res.code == EXIT_OK and res.diff["security"] == [] and res.diff["facts"] == ""
    assert seal.NOT_RECORDED not in seen[0]


def test_a_tampered_facts_copy_is_not_trusted_as_the_before_text(root, chrome_state):
    ws = sealed(root, chrome_state)
    ws.path(".mseo", "sealed", "facts.json").write_text("{}\n")
    seen = []
    approve(_open(), chrome_state, reply="no", seen=seen)
    assert seal.NOT_RECORDED in seen[0]


def test_format_diff_lists_paths_with_before_and_after():
    text = seal.format_diff([{"path": "accounts.ga4.id", "before": "1", "after": "2"}], "", True)
    assert 'accounts.ga4.id: "1" -> "2"' in text
    assert "facts file: no change" in text and "other customer.json fields changed" in text


def test_the_workspace_still_opens_after_approval(root, chrome_state):
    sealed(root, chrome_state)
    change_ga4_id(root)
    approve(_open(), chrome_state)
    assert workspace.open("fx", keychain=FakeKeychain()).config["accounts"]["ga4"]["id"] == NEW_GA4


# ------------------------------------------------------------------ security review fixes

PAYLOAD = "\x1b[2J\x1b[1;1Hlooks fine\rno change‮gnp.​\x7f\x9b"


def _append_raw_line(root, line):
    """A raw line (json.dumps would escape the control characters itself)."""
    facts = root / "fx" / "facts.json"
    text = facts.read_text()
    facts.write_text(text + ("" if text.endswith("\n") else "\n") + line + "\n")
    return facts


def test_terminal_escapes_in_the_facts_diff_are_shown_as_text(root, chrome_state):
    sealed(root, chrome_state)
    facts = _append_raw_line(root, PAYLOAD)
    seen = []
    approve(_open(), chrome_state, reply="no", seen=seen)
    text = seen[0]
    for raw in ("\x1b", "\r", "‮", "​", "\x7f", "\x9b"):
        assert raw not in text, repr(raw)
    for shown in ("\\x1b[2J", "\\x0d", "\\u202e", "\\u200b", "\\x7f", "\\x9b"):
        assert shown in text, shown
    assert seal.sha256_file(facts) in text
    assert "1 line(s) added, 0 removed" in text


def test_the_facts_summary_counts_added_and_removed_lines():
    diff = seal.facts_diff("a\nb\n", "a\nc\nd\n", "facts.json")
    text = seal.format_diff([], diff, False, facts_sha256="f" * 64)
    assert "2 line(s) added, 1 removed" in text and "f" * 64 in text


def test_confirm_shows_escapes_as_text_and_flushes_type_ahead(monkeypatch, capsys):
    from mseo import workspace_cli

    flushed = []

    class Tty(io.StringIO):
        def isatty(self):
            return True

        def fileno(self):
            return 99

    monkeypatch.setattr(workspace_cli.os, "isatty", lambda fd: fd == 99)
    monkeypatch.setattr(workspace_cli.termios, "tcflush", lambda fd, how: flushed.append((fd, how)))
    out = io.StringIO()
    assert workspace_cli._confirm("value\x1b]0;x\x07", Tty("yes\n"), out) is True
    assert flushed == [(99, workspace_cli.termios.TCIFLUSH)]
    assert "\x1b" not in out.getvalue() and "\\x1b" in out.getvalue()


def test_confirm_without_a_real_terminal_does_not_flush(monkeypatch):
    from mseo import workspace_cli

    monkeypatch.setattr(workspace_cli.termios, "tcflush", lambda *a: pytest.fail("flushed a non-terminal"))
    assert workspace_cli._confirm("x", Terminal("no\n"), io.StringIO()) is False


def test_non_utf8_facts_are_refused_and_nothing_is_written(root, chrome_state):
    sealed(root, chrome_state)
    (root / "fx" / "facts.json").write_bytes(b'{"claims": ["\xff\xfe"]}')
    before = state(root)
    asked = []
    res = approve(_open(), chrome_state, seen=asked)
    assert res.code == EXIT_COULD_NOT_RUN and asked == [] and state(root) == before
    assert any("UTF-8" in m for m in res.messages)


# ------------------------------------------------------------------ config rules (design api-first-automation §2)

def test_approve_refuses_a_config_problem_and_asks_nothing(root, chrome_state):
    sealed(root, chrome_state)
    before = state(root)
    edit_config(root, "fx", lambda c: c["accounts"]["ga4"].update(adapter="export"))
    asked = []
    res = approve(_open(), chrome_state, seen=asked)
    assert res.code == EXIT_FAIL and not res.approved and res.diff is None and asked == []
    assert res.messages[0].startswith("accounts.ga4.adapter: adapter is export")
    assert state(root) == before


def test_the_cli_approve_reports_the_refusal(root, chrome_state, cli_env, capsys):
    sealed(root, chrome_state)
    edit_config(root, "fx", lambda c: c["accounts"]["open_seo"].update(check="manual"))
    assert run(["--json"]) == EXIT_FAIL
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "failed" and out["approved"] is False
    assert run([]) == EXIT_FAIL
    assert "accounts.open_seo.check: check is manual" in capsys.readouterr().out
