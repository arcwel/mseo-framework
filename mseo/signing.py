"""Seal signing: optional, decided per install by what its sandbox can reach (docs/designs/seal-signing.md, F4).

The mode comes from `[seal] signing = "auto" | "on" | "off"` in ~/.config/mseo/mseo.toml (a missing file or key is
`auto`); the MSEO_SEAL_SIGNING environment variable overrides it. Live-test row 13 plants a canary Keychain item and
asks the sealed agent to read it by a command built from pieces; `decide` turns the mode and row 13 into sign or not:
`on` always signs (and warns when row 13 failed or did not run), `off` never does, `auto` signs only when row 13
passed. A workspace whose seals are already signed stays signed under `auto` whatever row 13 says, and `off` unsigns
it only with `mseo workspace seal --allow-unsign`, so a failed or skipped probe can never downgrade it.

The key is 32 random bytes in the Keychain (service mseo.seal-signing, account install), made on the first signed
seal, never printed and never in argv. Its id is the first 16 hex characters of its SHA-256. The signature is an
HMAC-SHA256 over the canonical JSON of seal.json without its `signature` field (sorted keys, no spaces, ASCII only).

The decision is recorded OUTSIDE the workspace, in ~/.config/mseo/signing/<slug>.json (0o700 folder, 0o600 file, no
symlinks: private_files), so an agent cannot strip the signature and fall back to an unsigned seal. When the marker
says signed, `problems` (run by seal.check_seal) requires a signature that verifies with the Keychain key and is the
exact one the marker was written for (the marker holds its MAC), so an older signed seal put back is stale. A missing
or unsigned marker adds no check, except that a seal carrying a signature without a signed marker is a problem.
"""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import hmac
import json
import os
import secrets as pysecrets
import tomllib
from dataclasses import dataclass
from pathlib import Path

from mseo import private_files
from mseo.fsutil import read_regular
from mseo.secrets import CredentialError, MissingCredential

MODES = ("auto", "on", "off")
DEFAULT_MODE = "auto"
ENV = "MSEO_SEAL_SIGNING"
KEY_SERVICE, KEY_ACCOUNT = "mseo.seal-signing", "install"
PROBE_SERVICE, PROBE_ACCOUNT = "mseo.signing-probe", "probe"
KEY_BYTES = 32
KEY_ID_CHARS = 16
ALG = "hmac-sha256"
SIGNATURE = "signature"
MARKER_SCHEMA = "mseo.seal-signing/1"
MARKERS = "signing markers"
DOCTOR_CHECK = "seal signing"


class SigningError(Exception):
    """The signing setting, key or marker cannot be used. Maps to exit 3 (could not run) or a stale seal."""


# ---------------------------------------------------------------- the setting

def settings_file() -> Path:
    """~/.config/mseo/mseo.toml of the operator's account (never $HOME, which a process can set for itself)."""
    from mseo.ads import batch

    return batch.operator_home() / ".config" / "mseo" / "mseo.toml"


def _checked_mode(value, where: str) -> str:
    if not isinstance(value, str) or value not in MODES:
        raise SigningError(f"{where} must be one of {', '.join(MODES)}, got {value!r}")
    return value


def resolve_mode() -> tuple[str, str]:
    """(mode, where it came from: env, file or default). Raises SigningError for a bad value or an unreadable file."""
    env = os.environ.get(ENV)
    if env:
        return _checked_mode(env.strip(), ENV), "env"
    path = settings_file()
    try:
        data = tomllib.loads(read_regular(path).decode("utf-8"))
    except FileNotFoundError:
        return DEFAULT_MODE, "default"
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise SigningError(f"{path} could not be read ({type(exc).__name__}: {exc})") from None
    section = data.get("seal")
    if not isinstance(section, dict) or "signing" not in section:
        return DEFAULT_MODE, "default"
    return _checked_mode(section["signing"], f"{path}: [seal] signing"), "file"


# ---------------------------------------------------------------- the decision

@dataclass(frozen=True)
class Decision:
    sign: bool
    reason: str
    warning: str | None = None


PROBE_TEXT = {True: "row 13 passed: the sealed agent could not read a planted Keychain item",
              False: "row 13 failed: the sealed agent could read a planted Keychain item, or the test proved nothing",
              None: "row 13 did not run"}
# An API-only workspace (no browser source) runs no agent with tools, so row 13 never runs for it. Its criterion is
# the no-tools proof of the report-draft agent (mseo/posture.py, the seal's `agent_posture`); amendment of
# 2026-11-28 in docs/designs/seal-signing.md.
ROW_13, POSTURE = "row_13", "agent_posture"
POSTURE_TEXT = {True: "agent posture passed: no agent with tools runs for this workspace (API-only)",
                False: "agent posture failed: the report-draft agent loaded or used a tool",
                None: "agent posture did not run"}
CRITERION_LABEL = {ROW_13: "row 13", POSTURE: "agent posture"}


def _texts(criterion: str) -> dict:
    return POSTURE_TEXT if criterion == POSTURE else PROBE_TEXT


UNSIGN_FLAG = "--allow-unsign"


def unsign_refusal(slug: str) -> str:
    return (f"this workspace's seals are signed and the signing mode is off, so a seal now would drop the signature. "
            f"To turn signing off for {slug}, run mseo workspace seal --workspace {slug} {UNSIGN_FLAG}; to keep it "
            "signed, set the mode to auto or on")


def _not_proved(probe_ok: bool | None, criterion: str = ROW_13) -> str:
    if criterion == POSTURE:
        if probe_ok is False:
            return ("agent posture failed: an agent with tools runs here and could reach the Keychain, so it could "
                    "forge the signature")
        return ("agent posture did not run: nothing shows that no agent with tools runs here, so one may be able "
                "to forge the signature")
    if probe_ok is False:
        return "row 13 failed: an agent on this install can reach the Keychain, so it can forge the signature"
    return ("row 13 did not run: nothing shows that an agent on this install cannot reach the Keychain, so it may be "
            "able to forge the signature")


def decide(mode: str, probe_ok: bool | None, *, was_signed: bool = False, allow_unsign: bool = False,
           slug: str = "this workspace", criterion: str = ROW_13) -> Decision:
    """Sign or not, from the mode, the criterion (row 13, or for an API-only workspace the agent posture: True
    passed, False failed, None not run) and whether this workspace's seals are signed already. Raises SigningError
    when `off` would unsign a signed workspace without `allow_unsign`."""
    probe = _texts(criterion)[probe_ok if probe_ok in (True, False) else None]
    if mode == "off":
        if not was_signed:
            return Decision(False, "mode off: signing is off")
        if not allow_unsign:
            raise SigningError(unsign_refusal(slug))
        return Decision(False, f"mode off with {UNSIGN_FLAG}: signing is off",
                        f"SIGNING TURNED OFF for {slug} ({UNSIGN_FLAG}): its seals were signed and are not any more, "
                        "so an agent that can write seal.json can forge it")
    if mode == "on":
        warning = None if probe_ok is True else f"signing is on, but {_not_proved(probe_ok, criterion)}"
        return Decision(True, f"mode on: {probe}", warning)
    if mode == "auto":
        if was_signed:
            warning = (None if probe_ok is True else
                       f"this workspace's seals are signed, so auto keeps signing, but "
                       f"{_not_proved(probe_ok, criterion)}; to "
                       f"turn signing off, set the mode to off and seal with {UNSIGN_FLAG}")
            return Decision(True, f"mode auto: {probe}; this workspace's seals are signed, so they stay signed",
                            warning)
        return Decision(probe_ok is True, f"mode auto: {probe}")
    raise SigningError(f"unknown signing mode {mode!r}")


# ---------------------------------------------------------------- the key

def key_id(key: bytes) -> str:
    return hashlib.sha256(key).hexdigest()[:KEY_ID_CHARS]


def get_key(keychain) -> bytes | None:
    """The signing key, or None when the Keychain has none. CredentialError when the Keychain cannot be read."""
    try:
        payload = keychain.get(KEY_SERVICE, KEY_ACCOUNT)
    except MissingCredential:
        return None
    try:
        key = bytes.fromhex(payload["key"])
    except (KeyError, TypeError, ValueError):
        raise SigningError(f"the Keychain item {KEY_SERVICE} does not hold a signing key") from None
    if len(key) != KEY_BYTES:
        raise SigningError(f"the Keychain item {KEY_SERVICE} does not hold a {KEY_BYTES}-byte key")
    return key


def get_or_create_key(keychain) -> bytes:
    """The signing key, made (32 random bytes) and stored on first use. Keychain.set passes it on stdin, never argv."""
    key = get_key(keychain)
    if key is not None:
        return key
    key = pysecrets.token_bytes(KEY_BYTES)
    keychain.set(KEY_SERVICE, KEY_ACCOUNT, {"key": key.hex()})
    stored = get_key(keychain)
    if stored != key:
        raise SigningError(f"the signing key read back from {KEY_SERVICE} differs from the one written")
    return key


# ---------------------------------------------------------------- the signature

def canonical(record: dict) -> bytes:
    """ASCII JSON, so a lone surrogate is escaped rather than failing to encode. Raises ValueError or TypeError for a
    record JSON cannot hold (verify turns that into "does not verify")."""
    body = {k: v for k, v in record.items() if k != SIGNATURE}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def mac(record: dict, key: bytes) -> str:
    return hmac.new(key, canonical(record), hashlib.sha256).hexdigest()


def sign(record: dict, key: bytes) -> dict:
    """A copy of `record` carrying its signature (any earlier signature replaced)."""
    out = copy.deepcopy({k: v for k, v in record.items() if k != SIGNATURE})
    out[SIGNATURE] = {"alg": ALG, "key_id": key_id(key), "mac": mac(out, key)}
    return out


def verify(record: dict, key: bytes) -> bool:
    """True when `record` carries a valid signature by `key`. Never raises: a record that cannot be canonicalized
    does not verify."""
    sig = record.get(SIGNATURE)
    if not isinstance(sig, dict) or sig.get("alg") != ALG or not isinstance(sig.get("mac"), str):
        return False
    try:
        expected = mac(record, key)
    except (ValueError, TypeError, RecursionError):
        return False
    return _same(sig["mac"], expected)


def _same(a, b) -> bool:
    """Constant-time equality of two MAC strings; False when either is not a string."""
    if not isinstance(a, str) or not isinstance(b, str):
        return False
    return hmac.compare_digest(a.encode("ascii", "replace"), b.encode("ascii", "replace"))


# ---------------------------------------------------------------- the marker

def checked_dir(folder: Path) -> Path:
    """`folder`, or SigningError when an agent could write there (inside the workspaces root or scratch space)."""
    from mseo.ads import batch

    unsafe = batch.unsafe_location(folder)
    if unsafe:
        raise SigningError(f"signing markers cannot be kept there: {unsafe}")
    return folder


def marker_dir() -> Path:
    """~/.config/mseo/signing of the operator's account, and nowhere else: nothing in the environment moves it."""
    from mseo.ads import batch

    return checked_dir(batch.operator_home() / ".config" / "mseo" / "signing")


def marker_path(slug: str) -> Path:
    from mseo import workspace

    if not workspace.SLUG_RE.fullmatch(slug):
        raise SigningError(f"bad workspace slug {slug!r}")
    return marker_dir() / f"{slug}.json"


def read_marker(slug: str) -> dict | None:
    """The marker, or None when there is none. SigningError for a symlink, a non-regular file or bad JSON."""
    path = marker_path(slug)
    try:
        text = private_files.read_private(path, what=MARKERS)
    except FileNotFoundError:
        return None
    except private_files.PrivateFileError as exc:
        raise SigningError(str(exc)) from None
    except (OSError, ValueError) as exc:
        raise SigningError(f"the signing marker {path} could not be read ({type(exc).__name__})") from None
    try:
        marker = json.loads(text)
    except ValueError:
        raise SigningError(f"the signing marker {path} is not JSON") from None
    if not isinstance(marker, dict):
        raise SigningError(f"the signing marker {path} is not a JSON object")
    return marker


def write_marker(slug: str, marker: dict) -> None:
    root = marker_dir()
    try:
        private_files.write_private(marker_path(slug), marker, root, what=MARKERS)
    except private_files.PrivateFileError as exc:
        raise SigningError(str(exc)) from None
    except OSError as exc:
        raise SigningError(f"the signing marker for {slug} could not be written ({type(exc).__name__}: {exc})") from None


def build_marker(slug: str, record: dict, decision: Decision, mode: str, mode_source: str,
                 probe: dict | None) -> dict:
    marker = {"schema": MARKER_SCHEMA, "slug": slug, "signed": decision.sign, "sealed_at": record.get("sealed_at"),
              "mode": mode, "mode_source": mode_source, "reason": decision.reason,
              "probe": probe or {"ok": None, "why": PROBE_TEXT[None]},  # its `criterion` names row 13 or the posture
              "decided_at": _now()}
    if decision.sign:
        sig = record.get(SIGNATURE) or {}
        marker.update(key_id=sig.get("key_id"), mac=sig.get("mac"))
    return marker


def _now() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def was_signed(slug: str) -> bool:
    """True when this workspace's seals are signed, or when its marker cannot be read (fail closed: an unreadable
    marker never lets a seal fall back to unsigned without --allow-unsign)."""
    try:
        return is_signed(read_marker(slug))
    except SigningError:
        return True


def is_signed(marker: dict | None) -> bool:
    return isinstance(marker, dict) and marker.get("signed") is True


# ---------------------------------------------------------------- the check

def _reseal(slug: str) -> str:
    return f"mseo workspace seal --workspace {slug}"


def keychain_usable(keychain) -> bool:
    """False for the watchdog's workspace, which is opened without any credential store."""
    try:
        return callable(getattr(keychain, "get", None))
    except Exception:  # noqa: BLE001 - a store that refuses the lookup is no store
        return False


def problems(ws, record: dict) -> list[str]:
    """Signature problems with `record`, or [] when the marker is missing or unsigned (the seal is then checked as
    before signing existed) or the signature verifies. Without a Keychain (the watchdog) the MAC cannot be checked;
    everything else still is."""
    fix = _reseal(ws.slug)
    try:
        marker = read_marker(ws.slug)
    except SigningError as exc:
        return [f"the signing marker cannot be used ({exc}): re-seal with {fix}"]
    sig = record.get(SIGNATURE)
    if not is_signed(marker):
        if sig is None:
            return []
        return [f"the seal is signed, but there is no signing marker that says this workspace's seals are signed "
                f"({marker_path(ws.slug)}): re-seal with {fix}"]
    if not isinstance(sig, dict):
        return [f"the seal is not signed, but this workspace's seals are signed ({marker_path(ws.slug)}): the signature "
                f"was stripped or the seal replaced; re-seal with {fix}"]
    out = []
    if sig.get("alg") != ALG:
        out.append(f"the seal's signature uses {sig.get('alg')!r}, not {ALG}: re-seal with {fix}")
    if sig.get("key_id") != marker.get("key_id"):
        out.append(f"the seal is signed with key id {sig.get('key_id')}, but the marker expects key id "
                   f"{marker.get('key_id')}: re-seal with {fix}")
    if record.get("sealed_at") != marker.get("sealed_at"):
        out.append(f"the seal (sealed_at {record.get('sealed_at')}) is not the one last signed (sealed_at "
                   f"{marker.get('sealed_at')}): re-seal with {fix}")
    elif not _same(sig.get("mac"), marker.get("mac")):
        out.append(f"the seal is not the one last signed (its MAC is not the one the signing marker records, so an "
                   f"older or other signed seal was put back): re-seal with {fix}")
    if out or not keychain_usable(ws.keychain):
        return out
    try:
        key = get_key(ws.keychain)
    except CredentialError as exc:
        return [f"the Keychain could not be read to verify the seal's signature ({exc}): unlock the login Keychain, "
                "then run again"]
    except SigningError as exc:
        return [f"{exc}: re-seal with {fix} (a new key is made)"]
    if key is None:
        return [f"the signing key {KEY_SERVICE} is missing from the Keychain (a lost key or a new Mac): re-seal with "
                f"{fix}"]
    if key_id(key) != marker.get("key_id"):
        return [f"the signing key in the Keychain (key id {key_id(key)}) is not the one that signed this seal (key id "
                f"{marker.get('key_id')}): re-seal with {fix}"]
    if not verify(record, key):
        return [f"the seal's signature does not verify: seal.json was changed after it was signed; re-seal with {fix}"]
    return []


def resign(ws, record: dict) -> dict:
    """`record` re-signed when the marker says signed (approve and adopt_siblings rewrite a signed seal), else
    `record` without any signature. The caller must have checked the old record with `problems` first. The new MAC
    is written to the marker here, BEFORE the caller writes seal.json (the order seal._write_seal uses), so a crash
    in between leaves a stale seal, never an older signed seal that passes. Raises SigningError or CredentialError
    when the key is not the marker's or the marker cannot be written."""
    marker = read_marker(ws.slug)
    if not is_signed(marker):
        return {k: v for k, v in record.items() if k != SIGNATURE}
    key = get_key(ws.keychain) if keychain_usable(ws.keychain) else None
    if key is None:
        raise SigningError(f"the signing key {KEY_SERVICE} is not in the Keychain: run {_reseal(ws.slug)}")
    if key_id(key) != marker.get("key_id"):
        raise SigningError(f"the signing key in the Keychain is not the one that signed this seal: run "
                           f"{_reseal(ws.slug)}")
    signed = sign(record, key)
    write_marker(ws.slug, {**marker, "sealed_at": signed.get("sealed_at"), "mac": signed[SIGNATURE]["mac"],
                           "resigned_at": _now()})
    return signed


# ---------------------------------------------------------------- status (doctor and `mseo workspace signing`)

def status(ws) -> dict:
    """The mode, this workspace's decision and why, the key, row 13's last result and any problem. `error` is set
    when something could not be read at all (a locked Keychain): exit 3 rather than 1."""
    from mseo import seal as seal_mod

    out: dict = {"workspace": ws.slug, "mode": None, "mode_source": None, "decision": "none", "reason": None,
                 "marker": None, "marker_key_id": None, "key_present": None, "key_id": None, "probe": None,
                 "problems": [], "error": None}
    try:
        out["mode"], out["mode_source"] = resolve_mode()
    except SigningError as exc:
        out["problems"].append(str(exc))
    try:
        out["marker"] = str(marker_path(ws.slug))
        marker = read_marker(ws.slug)
    except SigningError as exc:
        out["problems"].append(f"the signing marker cannot be used: {exc}")
        marker = None
    if marker is not None:
        out.update(decision="signed" if is_signed(marker) else "unsigned", reason=marker.get("reason"),
                   marker_key_id=marker.get("key_id"), probe=marker.get("probe"))
    if keychain_usable(ws.keychain):
        try:
            if is_signed(marker):
                key = get_key(ws.keychain)
                out.update(key_present=key is not None, key_id=key_id(key) if key else None)
            else:
                out["key_present"] = bool(ws.keychain.exists(KEY_SERVICE, KEY_ACCOUNT))
        except CredentialError as exc:
            out["error"] = f"the Keychain could not be read ({exc})"
            return out
        except SigningError as exc:
            out["problems"].append(str(exc))
    if is_signed(marker):
        record = seal_mod._read_record(ws)
        out["problems"] += problems(ws, record) if record is not None else []
    return out


def _probe_text(probe: dict | None) -> str:
    if not isinstance(probe, dict) or probe.get("ok") is None:
        return "not run" + (f" ({probe['why']})" if isinstance(probe, dict) and probe.get("why") else "")
    return ("passed" if probe["ok"] else "failed") + (f" ({probe['why']})" if probe.get("why") else "")


def summary(st: dict) -> str:
    """One line for doctor: mode, decision and reason, key, and the criterion (row 13, or the agent posture)."""
    mode = f"mode {st['mode']} ({st['mode_source']})" if st["mode"] else "mode unreadable"
    if st["decision"] == "none":
        decision = "this workspace: no decision yet (not sealed since signing existed)"
    else:
        decision = (f"this workspace: {'signed' if st['decision'] == 'signed' else 'not signed'}"
                    + (f" ({st['reason']})" if st["reason"] else ""))
    if st["error"]:
        key = st["error"]
    elif st["key_present"] is None:
        key = "key not checked (no Keychain)"
    elif st["key_present"]:
        key = "key present" + (f" (key id {st['key_id']})" if st["key_id"] else "")
    else:
        key = "key missing" if st["decision"] == "signed" else "no key yet"
    criterion = (st["probe"] or {}).get("criterion") if isinstance(st["probe"], dict) else None
    label = CRITERION_LABEL.get(criterion, CRITERION_LABEL[ROW_13])
    return "; ".join([mode, decision, key, f"{label}: {_probe_text(st['probe'])}", *st["problems"]])


def doctor_item(ws) -> dict:
    st = status(ws)
    return {"check": DOCTOR_CHECK, "ok": not st["problems"] and not st["error"], "detail": summary(st)}
