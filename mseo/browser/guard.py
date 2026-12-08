"""The Chrome guard: a PreToolUse hook the sealed pull settings run before every `navigate` and `computer` call.

The attest check (attest.py) proves after the run which hosts a pull reached; by then a request to another host has
already left, carrying whatever the page or the agent put in its URL. This hook refuses that request before it is
made:

* a navigate to a URL outside attest.HOSTS, or one whose query carries an off-site URL (a `continue=` redirect);
* typed text that is an off-site address: a scheme URL anywhere in the text, or the whole text a bare host or
  host/path, the way an address bar takes it;
* a key that focuses the address bar or opens a tab or window (cmd+L, F6, cmd+T, ...), so an address cannot be typed
  into the address bar in pieces.

An email address is not an address-bar entry and passes. So does the customer's own site (`--typed-host`, from the
sealed `business.site`), which a pull may type into a Search Console or Ads field, and which may appear inside a
Google URL's query (Search Console's `resource_id`), but never be navigated to. The configured Google Ads Sheet
(`--sheet ID`, from `accounts.google_ads.scripts_sheet_id`) may be opened on docs.google.com, and no other Docs page.
Other tools pass to the normal permission rules.

Run as `python -P -m mseo.browser.guard [--typed-host HOST]... [--sheet ID]... || exit 2`: Claude Code writes the call as JSON on
stdin and reads the decision from stdout. A pass prints nothing, so the sealed permission rules still decide. A crash
exits 2, and the `|| exit 2` in the command makes a failure to start (a missing interpreter, an import error) exit 2
too. Claude Code blocks the call on exit 2, so the guard fails closed.
"""

from __future__ import annotations

import json
import re
import sys
import urllib.parse
from typing import TextIO

from mseo.browser.attest import NEUTRAL, SAFE, URL_IN_TEXT, allowed_url
from mseo.browser.run import CHROME

NAVIGATE = CHROME + "navigate"
COMPUTER = CHROME + "computer"
GUARDED = (NAVIGATE, COMPUTER)
HISTORY = {"back", "forward"}
# Keys that put the cursor in the address bar or open a tab or window (whose address bar takes focus).
FOCUS_KEYS = frozenset({"cmd+l", "ctrl+l", "alt+d", "f6", "cmd+t", "ctrl+t", "cmd+n", "ctrl+n", "cmd+k", "ctrl+k",
                        "cmd+shift+n", "ctrl+shift+n", "cmd+shift+t", "ctrl+shift+t", "cmd+e", "ctrl+e"})
KEY_NAMES = {"command": "cmd", "meta": "cmd", "super": "cmd", "win": "cmd", "control": "ctrl", "option": "alt"}
SHEET_HOST = "docs.google.com"
SCHEME = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://")
SHEET_ID = re.compile(r"[A-Za-z0-9_-]{20,}")
SHEET_PATH = re.compile(r"/spreadsheets/d/[A-Za-z0-9_-]{20,}(?:/[A-Za-z0-9_-]+)*/?")
MAX_DECODES = 8
BARE_ADDRESS = re.compile(r"(?i)(?:[a-z0-9-]+\.)+[a-z]{2,}(?::\d+)?(?:[/?#]\S*)?")


def _url(raw: str) -> str:
    return raw if "://" in raw or raw in NEUTRAL or ":" in raw.split("/")[0] else "https://" + raw


def sheet_url_ok(url: str, sheets: frozenset[str]) -> bool:
    """A page of one of the configured Google Ads Sheets: https://docs.google.com/spreadsheets/d/<id>[/...]."""
    if not sheets or not isinstance(url, str) or not SAFE.match(url) or "\\" in url or "@" in url:
        return False
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    if parts.scheme != "https" or port is not None or parts.netloc.lower() != SHEET_HOST:
        return False
    if not SHEET_PATH.fullmatch(parts.path):  # no %, ., ; or empty segment: Chrome cannot resolve it elsewhere
        return False
    return parts.path.split("/")[3] in sheets


def _site_root(url: str, typed_hosts: frozenset[str]) -> bool:
    """The customer's site as Search Console names a property: https://<site>/ and nothing after it."""
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    return (parts.scheme == "https" and port is None and "@" not in parts.netloc and parts.path in ("", "/")
            and not parts.query and not parts.fragment and _host(url) in typed_hosts)


def _embedded_ok(url: str, typed_hosts: frozenset[str] = frozenset()) -> bool:
    """Every URL inside the query or fragment (decoded until it stops changing) is on the allowed hosts, or is the
    customer's own site (Search Console names its property by URL: `resource_id=https://<site>/`)."""
    def one(u: str) -> bool:
        return allowed_url(u) or _site_root(u, typed_hosts)

    def ok(u: str) -> bool:  # a match runs on to the next space, so `site/&next=https://evil` is split at each scheme
        starts = [m.start() for m in SCHEME.finditer(u)] + [len(u)]
        return all(one(u[a:b].rstrip("&?#;,")) for a, b in zip(starts, starts[1:], strict=False))

    text = url
    for _ in range(MAX_DECODES):
        parts = urllib.parse.urlsplit(text)
        values = [v for _, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)] + [parts.fragment]
        if any(not ok(u) for v in values for u in URL_IN_TEXT.findall(v)):
            return False
        decoded = urllib.parse.unquote(text)
        if decoded == text:
            return True
        text = decoded
    return False  # still encoded after MAX_DECODES rounds: nothing honest nests that deep


def _navigate_ok(inp: dict, typed_hosts: frozenset[str] = frozenset(), sheets: frozenset[str] = frozenset()) -> bool:
    url = inp.get("url")
    if not isinstance(url, str) or not url:
        return False
    if url in HISTORY:
        return True
    full = _url(url)
    return (allowed_url(full) or sheet_url_ok(full, sheets)) and _embedded_ok(url, typed_hosts)


def _host(url: str) -> str:
    try:
        host = (urllib.parse.urlsplit(_url(url)).hostname or "").rstrip(".")
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def _typed_url_ok(url: str, typed_hosts: frozenset[str]) -> bool:
    return allowed_url(_url(url)) or _host(url) in typed_hosts


def _key_ok(text: object) -> bool:
    if not isinstance(text, str):
        return False
    for chord in text.split():
        keys = [KEY_NAMES.get(k, k) for k in chord.lower().split("+")]
        if "+".join(keys) in FOCUS_KEYS:
            return False
    return True


def _computer_ok(inp: dict, typed_hosts: frozenset[str]) -> bool:
    action = inp.get("action")
    if action == "key":
        return _key_ok(inp.get("text"))
    if action != "type":
        return True
    text = inp.get("text")
    if not isinstance(text, str):
        return False
    if any(not _typed_url_ok(u, typed_hosts) for u in URL_IN_TEXT.findall(text)):
        return False
    bare = text.strip()
    return not BARE_ADDRESS.fullmatch(bare) or _typed_url_ok(bare, typed_hosts)


def decide(call: object, typed_hosts: frozenset[str] = frozenset(), sheets: frozenset[str] = frozenset()) -> str | None:
    """None to pass, or the reason to deny."""
    if not isinstance(call, dict) or not isinstance(call.get("tool_name"), str):
        return "the guard could not read the tool call"
    name, inp = call["tool_name"], call.get("tool_input")
    if name not in GUARDED:
        return None
    if not isinstance(inp, dict):
        return "the guard could not read the tool input"
    if name == NAVIGATE and not _navigate_ok(inp, typed_hosts, sheets):
        return "a pull may only open the Google hosts it needs"
    if name == COMPUTER and not _computer_ok(inp, typed_hosts):
        return "a pull may not type an address or reach the address bar outside the Google hosts it needs"
    return None


def _deny(out: TextIO, reason: str) -> None:
    out.write(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                 "permissionDecisionReason": f"mseo guard: {reason}"}}))


def _values(argv: list[str], flag: str) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv[:-1]) if a == flag and argv[i + 1]]


def _typed_hosts(argv: list[str]) -> frozenset[str]:
    return frozenset(_host(h) for h in _values(argv, "--typed-host"))


def _sheets(argv: list[str]) -> frozenset[str]:
    return frozenset(v for v in _values(argv, "--sheet") if SHEET_ID.fullmatch(v))


def main(stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout, argv: list[str] | None = None) -> int:
    try:
        args = sys.argv[1:] if argv is None else argv
        reason = decide(json.loads(stdin.read()), _typed_hosts(args), _sheets(args))
    except ValueError:
        reason = "the guard could not read the tool call"
    except Exception as exc:  # noqa: BLE001 - fail closed: exit 2 blocks the call
        sys.stderr.write(f"mseo guard failed: {type(exc).__name__}: {exc}\n")
        return 2
    if reason:
        _deny(stdout, reason)
    return 0


if __name__ == "__main__":
    sys.exit(main())
