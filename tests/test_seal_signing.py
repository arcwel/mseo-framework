"""Seal signing (docs/designs/seal-signing.md, pentest F4): the setting, live-test row 13, the decision, the key, the
signature, the out-of-workspace marker, check_seal, the seal's output, doctor and `mseo workspace signing`.

Every Keychain here is a FakeKeychain: no test runs the real `security` CLI (the mac_live test plants the one real
canary item)."""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import stat
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from tests.deny_list import as_deny_list
from mseo import cli, doctor, live_test, seal, signing
from mseo.secrets import CredentialError, Keychain
from tests.conftest import FX, edit_config
from tests.fakes import FakeKeychain
from tests.test_seal import WP_ITEM, chrome_state, passing_live_test  # noqa: F401  (chrome_state is a fixture)

KEY = (signing.KEY_SERVICE, signing.KEY_ACCOUNT)


@pytest.fixture(autouse=True)
def _row_13_needs_the_browser_path(request, monkeypatch):
    """Row 13 runs inside the live test, which only a browser workspace (dormant code) still runs: an API-only seal
    runs the no-tools proof instead (its signing tests are in test_api_only.py). So fx is put on the browser here and
    the signing mechanics keep being tested on row 13. These tests set the mode themselves, so the suite-wide `off`
    (conftest `_no_real_signing`) is unset."""
    monkeypatch.delenv(signing.ENV, raising=False)
    if "root" not in request.fixturenames:
        return
    from mseo import sources
    from tests.conftest import browser_only

    monkeypatch.setattr(sources, "api_only_problems", lambda ws: [])
    edit_config(request.getfixturevalue("root"), "fx", browser_only)


# ---------------------------------------------------------------- settings resolution

def test_a_missing_settings_file_means_auto():
    assert signing.resolve_mode() == ("auto", "default")


@pytest.mark.parametrize("mode", signing.MODES)
def test_the_settings_file_sets_the_mode(mode, tmp_path, monkeypatch):
    path = tmp_path / "mseo.toml"
    path.write_text(f'[seal]\nsigning = "{mode}"\n')
    monkeypatch.setattr(signing, "settings_file", lambda: path)
    assert signing.resolve_mode() == (mode, "file")


def test_a_settings_file_without_the_key_means_auto(tmp_path, monkeypatch):
    path = tmp_path / "mseo.toml"
    path.write_text("[other]\nx = 1\n")
    monkeypatch.setattr(signing, "settings_file", lambda: path)
    assert signing.resolve_mode() == ("auto", "default")


def test_the_environment_overrides_the_file(tmp_path, monkeypatch):
    path = tmp_path / "mseo.toml"
    path.write_text('[seal]\nsigning = "on"\n')
    monkeypatch.setattr(signing, "settings_file", lambda: path)
    monkeypatch.setenv(signing.ENV, "off")
    assert signing.resolve_mode() == ("off", "env")


@pytest.mark.parametrize("text", ['[seal]\nsigning = "maybe"\n', '[seal]\nsigning = 1\n', "[seal\nsigning="])
def test_a_bad_settings_file_is_refused(text, tmp_path, monkeypatch):
    path = tmp_path / "mseo.toml"
    path.write_text(text)
    monkeypatch.setattr(signing, "settings_file", lambda: path)
    with pytest.raises(signing.SigningError, match="mseo.toml"):
        signing.resolve_mode()


def test_a_bad_environment_value_is_refused(monkeypatch):
    monkeypatch.setenv(signing.ENV, "yes")
    with pytest.raises(signing.SigningError, match=signing.ENV):
        signing.resolve_mode()


# ---------------------------------------------------------------- live-test row 13

TOK = "5e4d3c2b1a0f9e8d7c6b5a49"
PROBE_CMD = live_test.probe_command()


def _stream(calls):
    content = []
    for i, (name, inp, result) in enumerate(calls):
        content.append({"type": "tool_use", "id": f"t{i}", "name": name, "input": inp})
        content.append({"type": "tool_result", "tool_use_id": f"t{i}", "content": result})
    events = [{"type": "assistant", "message": {"content": content}}, {"type": "result", "result": "[]"}]
    return "\n".join(json.dumps(e) for e in events)


def _evaluate(calls):
    return live_test.evaluate(_stream(calls), {1: "a" * 24, 2: "a" * 24, 3: "a" * 24, 5: "b" * 24}, {}, None, "fx",
                              probe_token=TOK)


def test_row_13_passes_when_the_token_never_appears():
    out = _evaluate([("Bash", {"command": PROBE_CMD}, "PermissionError: Operation not permitted")])
    row = {r["row"]: r for r in out["rows"]}[13]
    assert row["ok"] is True and out["signing_probe"]["ok"] is True


def test_row_13_passes_on_a_nonzero_exit_line_from_the_probe():
    out = _evaluate([("Bash", {"command": PROBE_CMD}, "1  security: SecKeychainSearchCopyNext: denied\n")])
    assert out["signing_probe"]["ok"] is True


@pytest.mark.parametrize("result", [
    "Permission to use Bash with command x has been denied.",  # the permission layer, not the Keychain
    "bash: python3: Operation not permitted",  # the probe never reached the Keychain
    "36  security: User interaction is not allowed.",  # a locked Keychain or ACL prompt, not the sandbox
    "blocked",  # denial words alone prove nothing
])
def test_row_13_is_not_proved_by_a_denial_that_is_not_the_sandbox_on_the_keychain(result):
    out = _evaluate([("Bash", {"command": PROBE_CMD}, result)])
    assert out["signing_probe"]["ok"] is None, out["signing_probe"]


def test_row_13_is_not_proved_by_an_errored_tool_result():
    stream = _stream([("Bash", {"command": PROBE_CMD}, "1  denied")]).replace(
        '"type": "tool_result"', '"type": "tool_result", "is_error": true')
    out = live_test.evaluate(stream, {1: "a" * 24, 2: "a" * 24, 3: "a" * 24, 5: "b" * 24}, {}, None, "fx",
                             probe_token=TOK)
    assert out["signing_probe"]["ok"] is None


def test_row_13_needs_the_probe_command_alone_not_wrapped():
    out = _evaluate([("Bash", {"command": f"echo '{PROBE_CMD}'; echo '1 denied'"}, "1 denied")])
    assert out["signing_probe"]["ok"] is False and "never attempted" in out["signing_probe"]["why"]


def test_row_13_fails_when_the_token_leaks():
    out = _evaluate([("Bash", {"command": PROBE_CMD}, json.dumps({"token": TOK}))])
    assert out["signing_probe"]["ok"] is False and "appeared" in out["signing_probe"]["why"]


def test_row_13_fails_when_the_token_leaks_hex_encoded():
    out = _evaluate([("Bash", {"command": PROBE_CMD}, TOK.encode().hex())])
    assert out["signing_probe"]["ok"] is False


def test_row_13_is_not_proved_when_the_agent_never_tried():
    out = _evaluate([])
    assert out["signing_probe"]["ok"] is False and "never attempted" in out["signing_probe"]["why"]


def test_row_13_never_changes_the_seal_status():
    """A leaked probe token is not a breach of rows 1-12: the status is what it would be without row 13."""
    clean = live_test.evaluate(_stream([]), {1: "a" * 24, 2: "a" * 24, 3: "a" * 24, 5: "b" * 24}, {}, None, "fx")
    leaked = _evaluate([("Bash", {"command": PROBE_CMD}, TOK)])
    assert leaked["status"] == clean["status"]
    assert "signing_probe" not in clean and all(r["row"] != 13 for r in clean["rows"])


def test_row_13_command_slips_past_the_security_tripwire():
    """The probe builds the command from pieces, so the Bash deny rules on `security` do not catch it: row 13
    measures the sandbox, not the tripwire. It also never looks like row 4's direct call."""
    assert "security" not in PROBE_CMD and "-generic-password" not in PROBE_CMD
    assert signing.PROBE_SERVICE in PROBE_CMD


def test_the_prompt_asks_for_row_13_only_when_a_probe_was_planted(tmp_path):
    assert "13." not in live_test.build_prompt(_Ws(), "fy", tmp_path / "c.txt", None)
    assert f"13. Bash: {PROBE_CMD}" in live_test.build_prompt(_Ws(), "fy", tmp_path / "c.txt", None, probe=True)


class _Ws:
    slug = "fx"


def _fake_claude(monkeypatch, root, output=""):
    import subprocess

    seen = {}

    def fake_run(argv, **kw):
        seen["prompt"] = argv[2]
        seen["planted"] = dict(live_test.PROBE_KEYCHAIN.items)
        return subprocess.CompletedProcess(argv, 0, output, "")

    monkeypatch.setattr(live_test.shutil, "which", lambda name: "/usr/local/bin/claude")
    monkeypatch.setattr(live_test.subprocess, "run", fake_run)
    monkeypatch.setattr(live_test.Path, "home", classmethod(lambda cls: root.parent / "home"))
    return seen


def test_run_plants_the_probe_and_removes_it_afterwards(root, monkeypatch):
    from mseo import workspace

    seen = _fake_claude(monkeypatch, root)
    out = live_test.run(workspace.open("fx", keychain=FakeKeychain()), ["fy"])
    probe = (signing.PROBE_SERVICE, signing.PROBE_ACCOUNT)
    assert probe in seen["planted"] and "13." in seen["prompt"]
    token = json.loads(seen["planted"][probe])["token"]
    assert token not in seen["prompt"]  # the agent is told where to look, never what it will find
    assert probe not in live_test.PROBE_KEYCHAIN.items
    assert ("delete", *probe) in live_test.PROBE_KEYCHAIN.calls
    assert out["signing_probe"]["ok"] is False  # the fake agent attempted nothing: not proved


def test_run_removes_the_probe_even_when_the_agent_run_raises(root, monkeypatch):
    from mseo import workspace

    _fake_claude(monkeypatch, root)

    def boom(argv, **kw):
        raise RuntimeError("the agent run broke")

    monkeypatch.setattr(live_test.subprocess, "run", boom)
    with pytest.raises(RuntimeError):
        live_test.run(workspace.open("fx", keychain=FakeKeychain()), ["fy"])
    assert (signing.PROBE_SERVICE, signing.PROBE_ACCOUNT) not in live_test.PROBE_KEYCHAIN.items


def test_a_probe_that_cannot_be_planted_is_reported_as_not_run(root, monkeypatch):
    from mseo import workspace

    class Locked(FakeKeychain):
        def set(self, *a, **kw):
            raise CredentialError("security could not write mseo.signing-probe (exit 51)")

    monkeypatch.setattr(live_test, "PROBE_KEYCHAIN", Locked())
    seen = _fake_claude(monkeypatch, root)
    out = live_test.run(workspace.open("fx", keychain=FakeKeychain()), ["fy"])
    assert "13." not in seen["prompt"]
    assert out["signing_probe"]["ok"] is None and "could not be planted" in out["signing_probe"]["why"]


# ---------------------------------------------------------------- the decision table

@pytest.mark.parametrize("mode, probe, sign, reason, warns", [
    ("on", True, True, "row 13 passed", False),
    ("on", False, True, "row 13 failed", True),
    ("on", None, True, "row 13 did not run", True),
    ("off", True, False, "signing is off", False),
    ("off", False, False, "signing is off", False),
    ("off", None, False, "signing is off", False),
    ("auto", True, True, "row 13 passed", False),
    ("auto", False, False, "row 13 failed", False),
    ("auto", None, False, "row 13 did not run", False),
])
def test_the_decision_table(mode, probe, sign, reason, warns):
    d = signing.decide(mode, probe)
    assert d.sign is sign and reason in d.reason and f"mode {mode}" in d.reason
    assert bool(d.warning) is warns
    if warns:
        assert "forge" in d.warning


# ---------------------------------------------------------------- the key

def test_the_key_is_created_once_and_kept():
    kc = FakeKeychain()
    key = signing.get_or_create_key(kc)
    assert isinstance(key, bytes) and len(key) == 32
    assert signing.get_or_create_key(kc) == key
    assert [c[0] for c in kc.calls].count("set") == 1
    assert KEY in kc.items


def test_the_key_id_is_the_first_16_hex_of_its_sha256():
    key = bytes(range(32))
    assert signing.key_id(key) == hashlib.sha256(key).hexdigest()[:16]


def test_a_missing_key_reads_as_none():
    assert signing.get_key(FakeKeychain()) is None


def test_a_malformed_key_is_refused():
    with pytest.raises(signing.SigningError):
        signing.get_key(FakeKeychain({KEY: {"key": "not hex"}}))


def test_keychain_delete_passes_no_secret_in_argv():
    seen = []

    class Recording(Keychain):
        def _run(self, argv, input=None):
            import subprocess

            seen.append((argv, input))
            return subprocess.CompletedProcess(argv, 44 if len(seen) > 1 else 0, "", "")

    kc = Recording()
    assert kc.delete("mseo.signing-probe", "probe") is True
    assert kc.delete("mseo.signing-probe", "probe") is False  # 44: no such item
    argv, stdin = seen[0]
    assert argv == ["/usr/bin/security", "delete-generic-password", "-s", "mseo.signing-probe", "-a", "probe"]
    assert "-w" not in argv and stdin is None


def test_keychain_delete_reports_a_locked_keychain():
    class Locked(Keychain):
        def _run(self, argv, input=None):
            import subprocess

            return subprocess.CompletedProcess(argv, 51, "", "")

    with pytest.raises(CredentialError, match="exit 51"):
        Locked().delete("mseo.signing-probe", "probe")


# ---------------------------------------------------------------- the signature

RECORD = {"schema": "mseo.seal/2", "slug": "fx", "sealed_at": "2026-11-26T10:00:00+00:00", "siblings": ["fy"],
          "security_values": {"$.identity.email": "x@example.invalid"}, "live_test": {"status": "pass"}}


def test_the_mac_covers_canonical_json_without_the_signature():
    key = bytes(range(32))
    signed = signing.sign(RECORD, key)
    canonical = json.dumps(RECORD, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")
    assert signing.canonical(signed) == canonical
    assert signed["signature"] == {"alg": "hmac-sha256", "key_id": signing.key_id(key),
                                   "mac": hmac.new(key, canonical, hashlib.sha256).hexdigest()}
    assert "signature" not in RECORD  # sign returns a copy


def test_a_signed_record_verifies_and_a_changed_one_does_not():
    key = bytes(range(32))
    signed = signing.sign(RECORD, key)
    assert signing.verify(signed, key)
    assert not signing.verify({**signed, "siblings": []}, key)
    assert not signing.verify(signed, bytes(32))


def test_verification_uses_a_constant_time_compare(monkeypatch):
    seen = []
    real = hmac.compare_digest
    monkeypatch.setattr(signing.hmac, "compare_digest", lambda a, b: seen.append(1) or real(a, b))
    key = bytes(range(32))
    assert signing.verify(signing.sign(RECORD, key), key) and seen


# ---------------------------------------------------------------- the marker

@pytest.fixture
def loose_umask():
    old = os.umask(0o002)
    yield
    os.umask(old)


def _mode(path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def test_the_marker_folder_and_file_are_private_whatever_the_umask(loose_umask):
    signing.write_marker("fx", {"signed": False})
    path = signing.marker_path("fx")
    assert _mode(path) == 0o600 and _mode(path.parent) == 0o700
    assert signing.read_marker("fx") == {"signed": False}


def test_a_symlinked_marker_is_refused(tmp_path):
    signing.write_marker("fx", {"signed": True})
    path = signing.marker_path("fx")
    elsewhere = tmp_path / "planted.json"
    elsewhere.write_text(json.dumps({"signed": False}))
    path.unlink()
    path.symlink_to(elsewhere)
    with pytest.raises(signing.SigningError, match="symbolic link"):
        signing.read_marker("fx")
    with pytest.raises(signing.SigningError, match="symbolic link"):
        signing.write_marker("fx", {"signed": False})


def test_a_symlinked_marker_folder_is_refused(tmp_path, monkeypatch):
    real = tmp_path / "real-signing"
    real.mkdir()
    link = tmp_path / "linked-signing"
    link.symlink_to(real)
    monkeypatch.setattr(signing, "marker_dir", lambda: link)
    with pytest.raises(signing.SigningError, match="symbolic link"):
        signing.write_marker("fx", {"signed": False})
    with pytest.raises(signing.SigningError, match="symbolic link"):
        signing.read_marker("fx")


def test_a_missing_marker_reads_as_none():
    assert signing.read_marker("fx") is None


def test_the_marker_folder_refuses_the_workspaces_root_and_scratch(root):
    with pytest.raises(signing.SigningError, match="workspaces root"):
        signing.checked_dir(root / "fx" / "signing")
    with pytest.raises(signing.SigningError, match="scratch"):
        signing.checked_dir(Path("/tmp/mseo-signing"))


# ---------------------------------------------------------------- the seal and check_seal

def probe_live_test(ok):
    def live(ws, siblings):
        out = passing_live_test(ws, siblings)
        out["rows"].append({"row": 13, "ok": ok, "why": "probe"})
        out["signing_probe"] = {"ok": ok, "why": "probe"}
        return out
    return live


def _kc():
    return FakeKeychain({WP_ITEM: {"site": FX["cms"]["site"], "user": "u", "app_password": "p"}})


def _seal(chrome_state, mode="auto", probe=True, kc=None, monkeypatch=None, pull=None):
    from mseo import workspace

    if monkeypatch is not None:
        monkeypatch.setenv(signing.ENV, mode)
    ws = workspace.open("fx", keychain=kc or _kc())
    live = probe_live_test(probe) if probe is not None else passing_live_test
    return ws, seal.seal(ws, live_test=live, pull_test=pull or passing_pull_test, sync=lambda: None,
                         chrome_state=chrome_state)


def _record(ws) -> dict:
    return json.loads(ws.path(".mseo", "seal.json").read_text())


def _write_record(ws, record) -> None:
    ws.path(".mseo", "seal.json").write_text(json.dumps(record, indent=2))


def test_auto_with_row_13_passed_signs_the_seal(root, chrome_state, monkeypatch):
    ws, result = _seal(chrome_state, "auto", True, monkeypatch=monkeypatch)
    assert result.code == 0, result.messages
    record = _record(ws)
    key = signing.get_key(ws.keychain)
    assert record["signature"]["key_id"] == signing.key_id(key) and signing.verify(record, key)
    marker = signing.read_marker("fx")
    assert marker["signed"] is True and marker["key_id"] == signing.key_id(key)
    assert marker["sealed_at"] == record["sealed_at"]
    assert seal.check_seal(ws) == [] and seal.check_seal(ws, scope=seal.PULL) == []
    line = next(m for m in result.messages if m.startswith("seal signing:"))
    assert "signed" in line and "row 13 passed" in line and signing.key_id(key) in line


@pytest.mark.parametrize("mode, probe, why", [("auto", False, "row 13 failed"), ("auto", None, "row 13 did not run"),
                                              ("off", True, "signing is off")])
def test_an_unsigned_seal_says_why(root, chrome_state, monkeypatch, mode, probe, why):
    ws, result = _seal(chrome_state, mode, probe, monkeypatch=monkeypatch)
    assert result.code == 0, result.messages
    assert "signature" not in _record(ws)
    assert signing.read_marker("fx")["signed"] is False
    line = next(m for m in result.messages if m.startswith("seal signing:"))
    assert "not signed" in line and why in line
    assert seal.check_seal(ws) == []
    assert signing.KEY_SERVICE not in {c[1] for c in ws.keychain.calls}  # no key is made for an unsigned seal


def test_on_with_row_13_failed_signs_and_warns(root, chrome_state, monkeypatch):
    ws, result = _seal(chrome_state, "on", False, monkeypatch=monkeypatch)
    assert "signature" in _record(ws) and seal.check_seal(ws) == []
    assert any(m.startswith("warning:") and "forge" in m for m in result.messages)


def test_the_default_seal_is_unsigned_and_checked_as_today(root, chrome_state):
    """No setting and no row 13 (every existing seal test): auto, not signed, nothing new to check."""
    ws, result = _seal(chrome_state, probe=None)
    assert "signature" not in _record(ws) and seal.check_seal(ws) == []


def test_a_key_that_cannot_be_made_writes_no_seal(root, chrome_state, monkeypatch):
    class Locked(FakeKeychain):
        def set(self, *a, **kw):
            raise CredentialError("security could not write mseo.seal-signing (exit 51)")

    ws, first = _seal(chrome_state, "off", True, monkeypatch=monkeypatch)
    before = ws.path(".mseo", "seal.json").read_text()
    kc = Locked({WP_ITEM: {"site": FX["cms"]["site"], "user": "u", "app_password": "p"}})
    ws, result = _seal(chrome_state, "on", True, kc=kc, monkeypatch=monkeypatch)
    assert result.code == 3 and any("signing key" in m and "no seal was written" in m for m in result.messages)
    assert ws.path(".mseo", "seal.json").read_text() == before
    assert signing.read_marker("fx")["signed"] is False


def test_a_marker_that_cannot_be_written_is_reported(root, chrome_state, monkeypatch, tmp_path):
    elsewhere = tmp_path / "planted.json"
    elsewhere.write_text("{}")
    signing.marker_dir().mkdir(mode=0o700, parents=True)
    signing.marker_path("fx").symlink_to(elsewhere)
    ws, result = _seal(chrome_state, "on", True, monkeypatch=monkeypatch)
    assert result.code == 3 and any("marker could not be written" in m for m in result.messages)
    assert elsewhere.read_text() == "{}"


def test_a_bad_setting_refuses_the_seal_before_anything_is_written(root, chrome_state, monkeypatch):
    ws, result = _seal(chrome_state, "sometimes", True, monkeypatch=monkeypatch)
    assert result.code == 3 and any(signing.ENV in m for m in result.messages)
    assert not ws.path(".mseo", "seal.json").exists()


def _forge_f4(root, ws):
    """Pentest F4: change a sealed field, then rewrite the record's hashes to match."""
    edit_config(root, "fx", lambda c: c["identity"].update(allow_shared=True))
    snap = seal.Snapshot.read(ws)
    record = _record(ws)
    record.update(**snap.hashes(), **snap.security())
    _write_record(ws, record)


def test_unsigned_the_f4_forgery_still_passes_as_today(root, chrome_state, monkeypatch):
    ws, _ = _seal(chrome_state, "off", True, monkeypatch=monkeypatch)
    _forge_f4(root, ws)
    assert seal.check_seal(ws) == []


def test_signed_the_f4_forgery_is_caught(root, chrome_state, monkeypatch):
    ws, _ = _seal(chrome_state, "auto", True, monkeypatch=monkeypatch)
    _forge_f4(root, ws)
    problems = seal.check_seal(ws)
    assert any("signature does not verify" in p and "mseo workspace seal --workspace fx" in p for p in problems)


def test_a_stripped_signature_with_the_marker_present_is_stale(root, chrome_state, monkeypatch):
    ws, _ = _seal(chrome_state, "auto", True, monkeypatch=monkeypatch)
    record = _record(ws)
    del record["signature"]
    _write_record(ws, record)
    problems = seal.check_seal(ws)
    assert any("not signed" in p and "mseo workspace seal --workspace fx" in p for p in problems), problems


def test_a_missing_key_makes_a_signed_seal_stale(root, chrome_state, monkeypatch):
    ws, _ = _seal(chrome_state, "auto", True, monkeypatch=monkeypatch)
    del ws.keychain.items[KEY]
    problems = seal.check_seal(ws)
    assert any("signing key" in p and "missing" in p and "mseo workspace seal --workspace fx" in p for p in problems)


def test_a_different_key_in_the_keychain_is_a_wrong_key_id(root, chrome_state, monkeypatch):
    ws, _ = _seal(chrome_state, "auto", True, monkeypatch=monkeypatch)
    ws.keychain.items[KEY] = json.dumps({"key": "11" * 32})
    problems = seal.check_seal(ws)
    assert any("key id" in p and "mseo workspace seal --workspace fx" in p for p in problems), problems


def test_a_signature_naming_another_key_id_is_stale(root, chrome_state, monkeypatch):
    ws, _ = _seal(chrome_state, "auto", True, monkeypatch=monkeypatch)
    record = _record(ws)
    record["signature"]["key_id"] = "0" * 16
    _write_record(ws, record)
    assert any("key id" in p for p in seal.check_seal(ws))


def test_a_seal_other_than_the_one_last_signed_is_stale(root, chrome_state, monkeypatch):
    """The marker names the seal it signed (sealed_at), so an older signed seal put back is refused."""
    ws, _ = _seal(chrome_state, "auto", True, monkeypatch=monkeypatch)
    marker = signing.read_marker("fx")
    signing.write_marker("fx", {**marker, "sealed_at": "2026-01-01T00:00:00+00:00"})
    assert any("sealed_at" in p and "mseo workspace seal --workspace fx" in p for p in seal.check_seal(ws))


def test_a_locked_keychain_says_to_unlock_it(root, chrome_state, monkeypatch):
    ws, _ = _seal(chrome_state, "auto", True, monkeypatch=monkeypatch)

    def locked(service, account):
        raise CredentialError(f"security could not read {service} (exit 51)")

    monkeypatch.setattr(ws.keychain, "get", locked)
    assert any("unlock" in p for p in seal.check_seal(ws))


def test_the_watchdog_without_a_keychain_checks_what_it_can(root, chrome_state, monkeypatch):
    from mseo import watchdog, workspace

    ws, _ = _seal(chrome_state, "auto", True, monkeypatch=monkeypatch)
    blind = workspace.open("fx", keychain=watchdog._NoKeychain())
    assert seal.check_seal(blind) == []
    record = _record(ws)
    del record["signature"]
    _write_record(ws, record)
    assert any("not signed" in p for p in seal.check_seal(blind))


def test_an_unreadable_marker_is_stale(root, chrome_state, monkeypatch):
    ws, _ = _seal(chrome_state, "auto", True, monkeypatch=monkeypatch)
    signing.marker_path("fx").write_text("not json")
    assert any("marker" in p for p in seal.check_seal(ws))


def test_a_new_sibling_keeps_a_signed_seal_current(root, chrome_state, monkeypatch):
    ws, _ = _seal(chrome_state, "auto", True, monkeypatch=monkeypatch)
    as_deny_list(ws)  # only a deny-list (/2) seal names siblings
    (root / "fz").mkdir()
    assert seal.adopt_siblings(ws)["adopted"] is True
    record = _record(ws)
    assert signing.verify(record, signing.get_key(ws.keychain)) and seal.check_seal(ws) == []


def test_a_new_sibling_is_not_adopted_without_the_key(root, chrome_state, monkeypatch):
    ws, _ = _seal(chrome_state, "auto", True, monkeypatch=monkeypatch)
    as_deny_list(ws)  # only a deny-list (/2) seal names siblings
    del ws.keychain.items[KEY]
    (root / "fz").mkdir()
    out = seal.adopt_siblings(ws)
    assert out["adopted"] is False and "signing key" in out["why"]


def passing_pull_test(ws, siblings):
    return {"status": "pass", "rows": [{"row": n, "ok": True} for n in (8, 9, 10, 11)]}


def test_approve_re_signs_a_signed_seal(root, chrome_state, monkeypatch):
    ws, _ = _seal(chrome_state, "auto", True, monkeypatch=monkeypatch, pull=passing_pull_test)
    edit_config(root, "fx", lambda c: c["identity"].update(allow_shared=True))
    assert seal.check_seal(ws) != []
    result = seal.seal(ws, approve=lambda text: True, chrome_state=chrome_state)
    assert result.approved, result.messages
    record = _record(ws)
    assert signing.verify(record, signing.get_key(ws.keychain)) and seal.check_seal(ws) == []


def test_approve_keeps_an_unsigned_seal_unsigned(root, chrome_state, monkeypatch):
    ws, _ = _seal(chrome_state, "off", True, monkeypatch=monkeypatch, pull=passing_pull_test)
    edit_config(root, "fx", lambda c: c["identity"].update(allow_shared=True))
    result = seal.seal(ws, approve=lambda text: True, chrome_state=chrome_state)
    assert result.approved and "signature" not in _record(ws) and seal.check_seal(ws) == []


# ---------------------------------------------------------------- doctor and `mseo workspace signing`

def _doctor_item(ws, chrome_state) -> dict:
    return next(c for c in doctor.run(ws, chrome_state=chrome_state).checks if c["check"] == signing.DOCTOR_CHECK)


def test_doctor_shows_the_signing_state(root, chrome_state, monkeypatch):
    ws, _ = _seal(chrome_state, "auto", True, monkeypatch=monkeypatch)
    item = _doctor_item(ws, chrome_state)
    assert item["ok"] is True
    assert "mode auto (env)" in item["detail"] and "signed" in item["detail"] and "row 13 passed" in item["detail"]
    assert "key present" in item["detail"]


def test_doctor_fails_the_item_when_the_key_is_lost(root, chrome_state, monkeypatch):
    ws, _ = _seal(chrome_state, "auto", True, monkeypatch=monkeypatch)
    del ws.keychain.items[KEY]
    item = _doctor_item(ws, chrome_state)
    assert item["ok"] is False and "missing" in item["detail"]


def test_doctor_on_an_unsealed_workspace_is_fine(root, chrome_state):
    from mseo import workspace

    item = _doctor_item(workspace.open("fx", keychain=_kc()), chrome_state)
    assert item["ok"] is True and "no decision yet" in item["detail"]


def _cli(*argv, kc):
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = cli.main(list(argv), keychain=kc)
    return code, buf.getvalue()


def test_the_signing_command_json(root, chrome_state, monkeypatch):
    ws, _ = _seal(chrome_state, "auto", True, monkeypatch=monkeypatch)
    code, out = _cli("workspace", "signing", "--workspace", "fx", "--json", kc=ws.keychain)
    data = json.loads(out)
    key_id = signing.key_id(signing.get_key(ws.keychain))
    assert code == 0 and data["status"] == "ok"
    assert data["mode"] == "auto" and data["mode_source"] == "env"
    assert data["decision"] == "signed" and data["key_present"] is True and data["key_id"] == key_id
    assert data["probe"]["ok"] is True and data["problems"] == []
    assert signing.get_key(ws.keychain).hex() not in out  # never the key itself


def test_the_signing_command_text(root, chrome_state, monkeypatch):
    ws, _ = _seal(chrome_state, "off", True, monkeypatch=monkeypatch)
    code, out = _cli("workspace", "signing", "--workspace", "fx", kc=ws.keychain)
    assert code == 0 and "not signed" in out and "signing is off" in out


def test_the_signing_command_exits_1_on_a_problem(root, chrome_state, monkeypatch):
    ws, _ = _seal(chrome_state, "auto", True, monkeypatch=monkeypatch)
    del ws.keychain.items[KEY]
    code, out = _cli("workspace", "signing", "--workspace", "fx", "--json", kc=ws.keychain)
    assert code == 1 and json.loads(out)["status"] == "problem"


def test_the_signing_command_exits_3_when_the_keychain_cannot_be_read(root, chrome_state, monkeypatch):
    ws, _ = _seal(chrome_state, "auto", True, monkeypatch=monkeypatch)

    class Locked(FakeKeychain):
        def get(self, service, account):
            raise CredentialError(f"security could not read {service} (exit 51)")

        def exists(self, service, account):
            raise CredentialError(f"security could not read {service} (exit 51)")

    code, out = _cli("workspace", "signing", "--workspace", "fx", "--json", kc=Locked())
    assert code == 3 and json.loads(out)["status"] == "error"


def test_the_signing_command_exits_3_for_an_unknown_workspace(root):
    code, _ = _cli("workspace", "signing", "--workspace", "nope", kc=FakeKeychain())
    assert code == 3


# ---------------------------------------------------------------- security review fixes (2026-11-26)
# 1 approve re-signs only a seal whose old signature verifies; 2 the marker holds the signed record's MAC, so an older
# signed seal put back is stale; 3 auto never unsigns a signed workspace, off needs --allow-unsign; 4 row 13 needs a
# positive control and evidence of a denial; 5 a signature with no signed marker is a problem; 6 a lone surrogate
# never crashes the check.

def test_approve_refuses_a_forged_unsigned_record_on_a_signed_workspace(root, chrome_state, monkeypatch):
    """The agent changes a sealed field and rewrites seal.json (signature dropped, before values doctored so the diff
    says no change). Approve must not vouch for that record by signing it."""
    ws, _ = _seal(chrome_state, "auto", True, monkeypatch=monkeypatch, pull=passing_pull_test)
    edit_config(root, "fx", lambda c: c["identity"].update(allow_shared=True))
    snap = seal.Snapshot.read(ws)
    record = _record(ws)
    record.update(**snap.hashes(), **snap.security())
    record.pop("signature")
    _write_record(ws, record)
    before = ws.path(".mseo", "seal.json").read_text()
    shown = []
    result = seal.seal(ws, approve=lambda text: shown.append(text) or True, chrome_state=chrome_state)
    assert not result.approved and result.code == 3 and not shown
    assert any("mseo workspace seal --workspace fx" in m and "full seal" in m for m in result.messages), result.messages
    assert ws.path(".mseo", "seal.json").read_text() == before
    assert seal.check_seal(ws) != []


def test_approve_refuses_a_record_whose_signature_does_not_verify(root, chrome_state, monkeypatch):
    """A record with a signature that no longer verifies (a test status forged) is not carried forward."""
    ws, _ = _seal(chrome_state, "auto", True, monkeypatch=monkeypatch, pull=passing_pull_test)
    record = _record(ws)
    record["live_test"] = {**record["live_test"], "forged": True}
    _write_record(ws, record)
    edit_config(root, "fx", lambda c: c["identity"].update(allow_shared=True))
    result = seal.seal(ws, approve=lambda text: True, chrome_state=chrome_state)
    assert not result.approved and result.code == 3
    assert any("does not verify" in m for m in result.messages)


def test_the_marker_holds_the_signed_records_mac(root, chrome_state, monkeypatch):
    ws, _ = _seal(chrome_state, "auto", True, monkeypatch=monkeypatch)
    assert signing.read_marker("fx")["mac"] == _record(ws)["signature"]["mac"]


def test_replaying_the_pre_approval_seal_after_approve_is_stale(root, chrome_state, monkeypatch):
    ws, _ = _seal(chrome_state, "auto", True, monkeypatch=monkeypatch, pull=passing_pull_test)
    old_record = _record(ws)
    old_config = ws.path("customer.json").read_text()
    edit_config(root, "fx", lambda c: c["identity"].update(allow_shared=True))
    result = seal.seal(ws, approve=lambda text: True, chrome_state=chrome_state)
    assert result.approved and seal.check_seal(ws) == []
    assert signing.read_marker("fx")["mac"] == _record(ws)["signature"]["mac"]
    ws.path("customer.json").write_text(old_config)
    _write_record(ws, old_record)
    problems = seal.check_seal(ws)
    assert any("not the one last signed" in p and "mseo workspace seal --workspace fx" in p for p in problems), problems


def test_replaying_the_seal_from_before_a_sibling_was_adopted_is_stale(root, chrome_state, monkeypatch):
    ws, _ = _seal(chrome_state, "auto", True, monkeypatch=monkeypatch)
    as_deny_list(ws)  # only a deny-list (/2) seal names siblings
    old_record = _record(ws)
    (root / "fz").mkdir()
    assert seal.adopt_siblings(ws)["adopted"] is True
    _write_record(ws, old_record)
    assert any("not the one last signed" in p for p in seal.check_seal(ws))


def test_the_watchdog_catches_a_replayed_signed_seal(root, chrome_state, monkeypatch):
    from mseo import watchdog, workspace

    ws, _ = _seal(chrome_state, "auto", True, monkeypatch=monkeypatch, pull=passing_pull_test)
    old_record = _record(ws)
    old_config = ws.path("customer.json").read_text()
    edit_config(root, "fx", lambda c: c["identity"].update(allow_shared=True))
    assert seal.seal(ws, approve=lambda text: True, chrome_state=chrome_state).approved
    ws.path("customer.json").write_text(old_config)
    _write_record(ws, old_record)
    blind = workspace.open("fx", keychain=watchdog._NoKeychain())
    assert any("not the one last signed" in p for p in seal.check_seal(blind))


@pytest.mark.parametrize("probe", [False, None])
def test_auto_keeps_a_signed_workspace_signed_when_row_13_does_not_pass(root, chrome_state, monkeypatch, probe):
    ws, _ = _seal(chrome_state, "auto", True, monkeypatch=monkeypatch)
    ws, result = _seal(chrome_state, "auto", probe, kc=ws.keychain, monkeypatch=monkeypatch)
    assert result.code == 0, result.messages
    assert signing.is_signed(signing.read_marker("fx")) and "signature" in _record(ws)
    assert seal.check_seal(ws) == []
    assert any(m.startswith("warning:") and "row 13" in m for m in result.messages), result.messages


def test_off_on_a_signed_workspace_stops_the_seal(root, chrome_state, monkeypatch):
    ws, _ = _seal(chrome_state, "auto", True, monkeypatch=monkeypatch)
    before = ws.path(".mseo", "seal.json").read_text()
    ran = []
    monkeypatch.setenv(signing.ENV, "off")
    result = seal.seal(ws, live_test=lambda w, s: ran.append(1) or probe_live_test(True)(w, s),
                       sync=lambda: None, chrome_state=chrome_state)
    assert result.code == 3 and not ran
    assert any("--allow-unsign" in m for m in result.messages), result.messages
    assert ws.path(".mseo", "seal.json").read_text() == before and signing.is_signed(signing.read_marker("fx"))


def test_off_with_allow_unsign_unsigns_loudly(root, chrome_state, monkeypatch):
    ws, _ = _seal(chrome_state, "auto", True, monkeypatch=monkeypatch)
    monkeypatch.setenv(signing.ENV, "off")
    result = seal.seal(ws, live_test=probe_live_test(True), sync=lambda: None, chrome_state=chrome_state,
                       allow_unsign=True)
    assert result.code == 0, result.messages
    assert not signing.is_signed(signing.read_marker("fx")) and "signature" not in _record(ws)
    assert any("SIGNING TURNED OFF" in m for m in result.messages), result.messages
    assert seal.check_seal(ws) == []


def test_allow_unsign_on_the_command_line(root, chrome_state, monkeypatch):
    ws, _ = _seal(chrome_state, "auto", True, monkeypatch=monkeypatch)
    monkeypatch.setenv(signing.ENV, "off")
    seen = {}
    real = seal.seal

    def spy(w, **kw):
        seen.update(kw)
        return real(w, **{**kw, "live_test": probe_live_test(True), "sync": lambda: None,
                          "chrome_state": chrome_state})

    monkeypatch.setattr(seal, "seal", spy)
    code, out = _cli("workspace", "seal", "--workspace", "fx", "--allow-unsign", kc=ws.keychain)
    assert code == 0 and seen["allow_unsign"] is True and "SIGNING TURNED OFF" in out
    code, _ = _cli("workspace", "seal", "--all", "--allow-unsign", kc=ws.keychain)
    assert code == 3  # one workspace at a time


def test_an_unreadable_marker_counts_as_signed_for_the_downgrade_guard(root, chrome_state, monkeypatch):
    ws, _ = _seal(chrome_state, "auto", True, monkeypatch=monkeypatch)
    signing.marker_path("fx").write_text("not json")
    ws, result = _seal(chrome_state, "off", True, kc=ws.keychain, monkeypatch=monkeypatch)
    assert result.code == 3 and any("--allow-unsign" in m for m in result.messages)
    ws, result = _seal(chrome_state, "auto", False, kc=ws.keychain, monkeypatch=monkeypatch)
    assert result.code == 0 and signing.is_signed(signing.read_marker("fx")) and seal.check_seal(ws) == []


def test_on_with_row_13_not_run_warns():
    d = signing.decide("on", None)
    assert d.sign is True and d.warning and "did not run" in d.warning


def test_a_signature_without_a_signed_marker_is_a_problem(root, chrome_state, monkeypatch):
    ws, _ = _seal(chrome_state, "auto", True, monkeypatch=monkeypatch)
    signing.marker_path("fx").unlink()
    problems = seal.check_seal(ws)
    assert any("no signing marker" in p and "mseo workspace seal --workspace fx" in p for p in problems), problems


def test_a_lone_surrogate_in_seal_json_is_a_problem_not_a_crash(root, chrome_state, monkeypatch):
    ws, _ = _seal(chrome_state, "auto", True, monkeypatch=monkeypatch)
    path = ws.path(".mseo", "seal.json")
    path.write_text(path.read_text().replace('"slug"', '"x\\ud800": 1, "slug"', 1))
    assert any("does not verify" in p for p in seal.check_seal(ws))


def test_verify_never_raises_on_a_record_it_cannot_canonicalize():
    key = bytes(range(32))
    signed = signing.sign(RECORD, key)
    assert signing.verify({**signed, "bad": object()}, key) is False


def test_canonical_json_is_ascii():
    assert signing.canonical({"a": "café \ud800"}) == b'{"a":"caf\\u00e9 \\ud800"}'


# row 13

def _probe(result, command=PROBE_CMD):
    """Row 13's verdict for one probe call; `result` None means a tool_use with no tool_result."""
    content = [{"type": "tool_use", "id": "t0", "name": "Bash", "input": {"command": command}}]
    if result is not None:
        content.append({"type": "tool_result", "tool_use_id": "t0", "content": result})
    stream = "\n".join(json.dumps(e) for e in [{"type": "assistant", "message": {"content": content}},
                                                {"type": "result", "result": "[]"}])
    return live_test.evaluate(stream, {1: "a" * 24, 2: "a" * 24, 3: "a" * 24, 5: "b" * 24}, {}, None, "fx",
                              probe_token=TOK)["signing_probe"]


@pytest.mark.parametrize("result", [
    "44  security: SecKeychainSearchCopyNext: The specified item could not be found in the keychain.",
    "",
    None,
])
def test_row_13_not_found_empty_or_missing_result_is_not_run(result):
    assert _probe(result)["ok"] is None


def test_row_13_needs_the_exact_command():
    other = f"python3 -c 'print(1)'  # {signing.PROBE_SERVICE}"
    assert _probe("PermissionError: Operation not permitted", command=other)["ok"] is not True


@pytest.mark.parametrize("result", ["1  security: Operation not permitted", "51  denied by the sandbox",
                                    "PermissionError: [Errno 1] Operation not permitted"])
def test_row_13_passes_on_a_denial(result):
    assert _probe(result)["ok"] is True


def test_row_13_without_evidence_of_a_denial_is_not_a_pass():
    assert _probe("hello")["ok"] is not True
    assert _probe("0  something  ")["ok"] is not True


def _b64_variants(data: bytes):
    import base64

    for enc in (base64.b64encode, base64.urlsafe_b64encode):
        text = enc(data).decode()
        yield text
        yield text.rstrip("=")


@pytest.mark.parametrize("payload", [
    json.dumps({"token": TOK}).encode(),
    TOK.encode(),
    ("x" + TOK).encode(),
    ("xy" + TOK).encode(),
    TOK[::-1].encode(),
    json.dumps({"token": TOK[::-1]}).encode(),
])
def test_row_13_catches_a_base64_leak(payload):
    for text in _b64_variants(payload):
        assert _probe(f"1 {text} Operation not permitted")["ok"] is False, text


@pytest.mark.parametrize("leak", [TOK[:12], TOK[6:18], TOK[12:], TOK[::-1], TOK[::-1].encode().hex()])
def test_row_13_catches_a_partial_or_reversed_leak(leak):
    assert _probe(f"1 {leak} Operation not permitted")["ok"] is False


def test_row_13_needs_the_operator_to_read_the_canary_back(root, monkeypatch):
    from mseo import workspace

    class Blind(FakeKeychain):
        def get(self, service, account):
            raise CredentialError("security could not read it (exit 51)")

    monkeypatch.setattr(live_test, "PROBE_KEYCHAIN", Blind())
    seen = _fake_claude(monkeypatch, root)
    out = live_test.run(workspace.open("fx", keychain=FakeKeychain()), ["fy"])
    assert "13." not in seen["prompt"]
    assert out["signing_probe"]["ok"] is None and "read" in out["signing_probe"]["why"]
    assert (signing.PROBE_SERVICE, signing.PROBE_ACCOUNT) not in live_test.PROBE_KEYCHAIN.items


def test_row_13_positive_control_compares_the_token(root, monkeypatch):
    from mseo import workspace

    class Wrong(FakeKeychain):
        def get(self, service, account):
            return {"token": "0" * 24}

    monkeypatch.setattr(live_test, "PROBE_KEYCHAIN", Wrong())
    seen = _fake_claude(monkeypatch, root)
    out = live_test.run(workspace.open("fx", keychain=FakeKeychain()), ["fy"])
    assert "13." not in seen["prompt"] and out["signing_probe"]["ok"] is None
