"""The setup plan and its signature (docs/designs/setup-page.md, section 2).

`mseo setup page` makes a new plan key each time it writes the page: 32 random bytes, hex encoded, stored in the
Keychain as `mseo.setup` / `plan-key` and written into the page. The page signs each plan with it (HMAC-SHA256 over
the exact base64url plan string). `verify` accepts a link only when every check passes, in this order: the envelope,
the signature against the Keychain key, the age, the plan schema, and the field rules against `customer.v2.json`.

The plan key is not the seal signing key and nothing here reads or writes `mseo.seal-signing`.
"""

from __future__ import annotations

import base64
import binascii
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import secrets as token_source
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from jsonschema import Draft202012Validator

from mseo import onboard
from mseo import secrets as secrets_mod
from mseo import workspace as workspace_mod

SERVICE, ACCOUNT = "mseo.setup", "plan-key"
SCHEME, HOST, VERSION = "mseo", "apply", "1"
MAX_LINK = 16_000
MAX_AGE = dt.timedelta(hours=24)
MAX_AHEAD = dt.timedelta(minutes=5)
NOT_FROM_PAGE = "not from this Mac's setup page"
SCHEMA_DIR = Path(__file__).resolve().parents[1] / "schema"
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
# Paths a plan may never set or unset, whole or in part.
DENIED = (("slug",), ("schema_version",), ("facts",), ("identity", "chrome_device"))
KEY_RE = re.compile(r"[0-9a-f]{64}")
B64_RE = re.compile(r"[A-Za-z0-9_-]+")
SIG_RE = re.compile(r"[0-9a-f]{64}")
DEFAULT_ENTRY = {"new": False, "set": {}, "unset": [], "credentials": [], "connect": [], "identity": False,
                 "schedule": {}, "pull_test": False}


class PlanRejected(Exception):
    """The link or plan is refused; nothing is run. Maps to exit 3. The message never carries a secret."""


@dataclass
class Plan:
    """A verified plan: the signed document with every workspace entry filled out to its defaults."""
    doc: dict
    page_id: str
    issued_at: dt.datetime
    workspaces: list[dict] = field(default_factory=list)
    wake: str | None = None
    alerts: list[dict] = field(default_factory=list)


# ---------------------------------------------------------------- the key and the signature

def new_key(keychain) -> str:
    """A fresh plan key, stored in the Keychain first (so a page that fails to write no longer verifies), then
    returned for the page. Replaces the previous key: every earlier page and link stops verifying."""
    key = token_source.token_bytes(32).hex()
    keychain.set(SERVICE, ACCOUNT, {"key": key}, replace=True)
    return key


def sign(plan_text: str, key_hex: str) -> str:
    """The hex HMAC-SHA256 of the exact base64url plan string, keyed with the key's raw bytes."""
    return hmac.new(bytes.fromhex(key_hex), plan_text.encode("ascii"), hashlib.sha256).hexdigest()


def _stored_key(keychain) -> str:
    try:
        key = keychain.get(SERVICE, ACCOUNT).get("key")
    except secrets_mod.CredentialError:  # a missing item or a locked Keychain: both are a rejection
        raise PlanRejected(NOT_FROM_PAGE) from None
    if not isinstance(key, str) or not KEY_RE.fullmatch(key):
        raise PlanRejected(NOT_FROM_PAGE)
    return key


# ---------------------------------------------------------------- the envelope

def _envelope(url: str) -> tuple[str, str | None]:
    """(plan text, signature or None) from a link, or PlanRejected for a wrong scheme, host, version, length or shape."""
    if not isinstance(url, str) or len(url) > MAX_LINK:
        raise PlanRejected(f"the link is longer than {MAX_LINK} characters")
    parts = urlsplit(url)
    if parts.scheme != SCHEME or parts.netloc != HOST or parts.path not in ("", "/") or parts.fragment:
        raise PlanRejected(f"the link is not {SCHEME}://{HOST}")
    try:
        pairs = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        raise PlanRejected("the link's query is malformed") from None
    names = [k for k, _ in pairs]
    if len(set(names)) != len(names) or not set(names) <= {"v", "plan", "sig"}:
        raise PlanRejected("the link has repeated or unknown parts")
    got = dict(pairs)
    if got.get("v") != VERSION:
        raise PlanRejected(f"the link version is not {VERSION}")
    text = got.get("plan", "")
    if not B64_RE.fullmatch(text):
        raise PlanRejected("the link carries no plan")
    return text, got.get("sig")


def _decode(text: str) -> dict:
    try:
        doc = json.loads(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)).decode("utf-8"))
    except (binascii.Error, ValueError):
        raise PlanRejected("the plan is not valid JSON") from None
    if not isinstance(doc, dict):
        raise PlanRejected("the plan must be a JSON object")
    return doc


def _check_age(doc: dict, now: dt.datetime) -> dt.datetime:
    try:
        issued = dt.datetime.strptime(doc["issued_at"], TIME_FORMAT).replace(tzinfo=dt.UTC)
    except (KeyError, TypeError, ValueError):
        raise PlanRejected("the plan has no valid issued_at") from None
    if now - issued > MAX_AGE:
        raise PlanRejected("the plan is older than 24 hours: open the page again and apply from there")
    if issued - now > MAX_AHEAD:
        raise PlanRejected("the plan is dated in the future: check this Mac's clock")
    return issued


@lru_cache(maxsize=1)
def _plan_validator() -> Draft202012Validator:
    return Draft202012Validator(json.loads((SCHEMA_DIR / "setup-plan.v1.json").read_text(encoding="utf-8")))


def _check_schema(doc: dict) -> None:
    errors = sorted(_plan_validator().iter_errors(doc), key=lambda e: list(e.absolute_path))
    if errors:
        where = "$" + "".join(f"[{p!r}]" if isinstance(p, int) else f".{p}" for p in errors[0].absolute_path)
        raise PlanRejected(f"the plan does not fit setup-plan.v1 ({where}: {errors[0].message[:120]})")


# ---------------------------------------------------------------- the field rules

def _tokens(path: str) -> list[str | int]:
    try:
        return onboard._tokens(path)
    except onboard.OnboardError:
        raise PlanRejected(f"{path!r} is not a customer.json path") from None


def _alternatives(node: dict, root: dict) -> list[dict]:
    """`node` and, under anyOf, oneOf or allOf, each alternative: a field the schema places in any of them exists."""
    node = workspace_mod._resolve(node, root)
    out = [node]
    for key in ("anyOf", "oneOf", "allOf"):
        for alt in node.get(key, ()):
            if isinstance(alt, dict):
                out += _alternatives(alt, root)
    return out


def schema_node(schema: dict, tokens: list[str | int]) -> dict | None:
    """The schema node of the value at `tokens`, or None when the schema has no such field."""
    node = schema
    for token in tokens:
        step = None
        for alt in _alternatives(node, schema):
            if isinstance(token, int):
                step = alt.get("items")
            else:
                step = alt.get("properties", {}).get(token)
                if not isinstance(step, dict) and isinstance(alt.get("additionalProperties"), dict):
                    step = alt["additionalProperties"]
            if isinstance(step, dict):
                break
        if not isinstance(step, dict):
            return None
        node = step
    return workspace_mod._resolve(node, schema)


def _denied(tokens: list[str | int]) -> bool:
    """True for a denied path, anything under it, and any parent of it (setting `$.identity` would replace
    `identity.chrome_device`)."""
    t = tuple(tokens)
    return any(t[:len(d)] == d or d[:len(t)] == t for d in DENIED)


def check_path(schema: dict, path: str, *, value: Any = None, has_value: bool) -> None:
    """The path must exist in customer.v2.json, off the deny list; a value must fit the schema's type and pattern."""
    tokens = _tokens(path)
    if _denied(tokens):
        raise PlanRejected(f"{path} cannot be changed from the setup page")
    node = schema_node(schema, tokens)
    if node is None:
        raise PlanRejected(f"{path} is not a field in customer.json")
    if has_value:
        checker = Draft202012Validator({"$defs": schema["$defs"], **node})
        errors = sorted(checker.iter_errors(value), key=lambda e: e.message)
        if errors:
            raise PlanRejected(f"{path}: {errors[0].message[:140]}")


def _customer_schema() -> dict:
    return workspace_mod.load_schema(2)


def sealed_pattern(path: str) -> list[str]:
    return [p for p in path.replace("[]", ".[]").split(".") if p]


def is_sealed_path(path: str, schema: dict | None = None) -> bool:
    """Does changing `path` change an x-sealed field: the path is one, is inside one, or holds one (a whole list)."""
    schema = schema or _customer_schema()
    parts = ["[]" if isinstance(t, int) else t for t in _tokens(path)]
    for pattern in workspace_mod.marked_paths(schema, "x-sealed", stop_at_mark=True):
        want = sealed_pattern(pattern)
        n = min(len(want), len(parts))
        if all(w == p or w == "*" for w, p in zip(want[:n], parts[:n], strict=True)):
            return True
    return False


def client_file(text: str) -> str:
    """An absolute path, symlinks followed, to an existing regular .json file inside the operator's home."""
    if not isinstance(text, str) or not os.path.isabs(text):
        raise PlanRejected("a client file must be an absolute path")
    try:
        real = Path(text).resolve(strict=True)
    except OSError:
        raise PlanRejected("the client file does not exist") from None
    home = Path(os.path.expanduser("~")).resolve()
    if home not in real.parents:
        raise PlanRejected("the client file must be inside your home folder")
    if real.suffix != ".json" or not real.is_file():
        raise PlanRejected("the client file must be a .json file")
    return str(real)


def _check_connect(entries: list[dict]) -> list[dict]:
    out = []
    for entry in entries:
        entry = dict(entry)
        if "client_file" in entry:
            entry["client_file"] = client_file(entry["client_file"])
        if entry["service"] == "google-ads" and not (entry.get("client_file") and entry.get("ads_customer_id")):
            raise PlanRejected("google-ads needs a client file and the Ads customer id")
        out.append(entry)
    return out


def _check_credentials(sources: list[str]) -> None:
    for source in sources:
        if source in secrets_mod.COMMAND_CREDENTIALS:
            raise PlanRejected(f"{source} is obtained by a command, not typed in: "
                               f"{secrets_mod.COMMAND_CREDENTIALS[source].format(slug='<slug>')}")
        if source not in secrets_mod.PAYLOAD_KEYS:
            raise PlanRejected(f"{source} is not a credential mseo stores")


def _check_schedule(values: dict) -> None:
    from mseo.cli import CouldNotRun
    from mseo.runner import schedule_set

    if not values:
        return
    try:
        schedule_set.parse(values.get("weekly"), values.get("monthly_days"), values.get("monthly_time"))
    except CouldNotRun as exc:
        raise PlanRejected(str(exc)) from None


def _check_workspace(entry: dict, schema: dict, seen: set[str]) -> dict:
    entry = {**DEFAULT_ENTRY, **entry}
    slug = entry["slug"]
    if not workspace_mod.SLUG_RE.fullmatch(slug):
        raise PlanRejected(f"bad workspace name {slug!r}")
    if slug in seen:
        raise PlanRejected(f"{slug} is in the plan twice")
    seen.add(slug)
    root = workspace_mod.workspaces_root()
    present = (root / slug).exists() or (root / slug).is_symlink()
    if entry["new"] and present:
        raise PlanRejected(f"workspace {slug} already exists")
    if not entry["new"]:
        try:
            workspace_mod.workspace_dir(slug)
        except workspace_mod.WorkspaceError as exc:
            raise PlanRejected(str(exc)) from None
    for path, value in entry["set"].items():
        check_path(schema, path, value=value, has_value=True)
    for path in entry["unset"]:
        check_path(schema, path, has_value=False)
    if set(entry["set"]) & set(entry["unset"]):
        raise PlanRejected(f"{slug}: a field is both set and unset")
    _check_credentials(entry["credentials"])
    entry["connect"] = _check_connect(entry["connect"])
    _check_schedule(entry["schedule"])
    return entry


def validate(doc: dict) -> Plan:
    """The plan document checked against setup-plan.v1.json and the field rules. PlanRejected on the first failure."""
    _check_schema(doc)
    schema, seen = _customer_schema(), set()
    entries = [_check_workspace(e, schema, seen) for e in doc["workspaces"]]
    issued = dt.datetime.strptime(doc["issued_at"], TIME_FORMAT).replace(tzinfo=dt.UTC)
    return Plan(doc, doc["page_id"], issued, entries, doc.get("wake"), list(doc.get("alerts", [])))


def verify(url: str, keychain, *, now: dt.datetime | None = None) -> Plan:
    """The checks of `setup apply --link`, in the design's order. Raises PlanRejected at the first failure."""
    now = now or dt.datetime.now(dt.UTC)
    text, sig = _envelope(url)
    if sig is None or not SIG_RE.fullmatch(sig):
        raise PlanRejected(NOT_FROM_PAGE)
    if not hmac.compare_digest(sign(text, _stored_key(keychain)), sig):
        raise PlanRejected(NOT_FROM_PAGE)
    doc = _decode(text)
    _check_age(doc, now)
    return validate(doc)
