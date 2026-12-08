"""Keychain access, scoped to one workspace.

Items are named mseo.<slug>.<source> with account <slug>, and hold a JSON payload. There are no credential dotfiles.
`security` is always called with a list argv, never through a shell.
"""

from __future__ import annotations

import json
import re
import subprocess
import unicodedata
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mseo.workspace import Workspace

SECURITY = "/usr/bin/security"
SOURCE_RE = re.compile(r"[a-z][a-z0-9_]{1,30}")  # always fullmatch: `$` lets a newline through
TIMEOUT = 30
NOT_FOUND = 44  # security's exit code for "item could not be found"
# security exits with the low byte of the Security framework's OSStatus: errSecItemNotFound (-25300) gives the 44 above
# and errSecInteractionNotAllowed (-25308) gives 36. That is what a locked login Keychain answers under launchd, where
# no unlock prompt can be shown (and the answer to an access prompt nobody can see); either way a job cannot read its
# credentials until a person acts. errSecAuthFailed (51) and every other code stay a plain CredentialError.
LOCKED = 36
# The run-start probe reads the secret of this item (the run reads it anyway): an attribute-only lookup answers while a
# file-based login Keychain is locked, so only a read meets the lock. The value is discarded inside `probe_read`.
PROBE_SOURCE = "google_oauth"
# Short, so an unlock dialog nobody answers does not stall the job; a probe that times out counts as locked.
PROBE_TIMEOUT = 10

# What each source's payload must hold.
PAYLOAD_KEYS = {"wordpress": ("site", "user", "app_password"),
                "google_oauth": ("client_id", "client_secret", "refresh_token"),
                # Google Ads API: developer tokens were sunset on 2026-09-09; access comes from the OAuth client's
                # Cloud project. The refresh token must carry the adwords scope.
                "google_ads_api": ("client_id", "client_secret", "refresh_token", "customer_id"),
                # Business Profile APIs: the refresh token must carry the business.manage scope
                "google_business_api": ("client_id", "client_secret", "refresh_token"),
                # the PageSpeed Insights API key, used by the site audit
                "pagespeed": ("key",)}
# Keys a payload may add; each must still be a non-empty string. `mseo auth` records the account that gave consent
# (consent_email, from the ID token) and the granted scopes (space-separated); a credential stored before that has
# neither, still loads, and fails the run-start identity check until it is re-authorized.
CONSENT_KEYS = ("consent_email", "scopes")
OPTIONAL_KEYS = {"google_oauth": CONSENT_KEYS,
                 "google_ads_api": ("login_customer_id", *CONSENT_KEYS),  # login_customer_id: the manager (MCC) account
                 "google_business_api": CONSENT_KEYS}
# 10-digit Google Ads account ids, stored without hyphens.
ADS_ID_KEYS = ("customer_id", "login_customer_id")
ADS_ID_RE = re.compile(r"[0-9]{10}")  # always fullmatch; \d takes non-ASCII digits
# Sources only some workspaces have: `workspace init` does not ask for them; mseo secret set stores them.
OPTIONAL_SOURCES = ("google_ads_api", "google_business_api", "pagespeed")
# Credentials a command obtains (a consent flow), never typed in: `workspace init` does not ask for them.
COMMAND_CREDENTIALS = {"google_oauth": "mseo auth google --workspace {slug}"}
# Where the operator gets each credential; shown by `workspace init` before it asks.
CREDENTIAL_HELP = {"wordpress": "an Application Password from WordPress > Users > the editor user > Application Passwords "
                                "(name it mseo); the site is the one in cms.site",
                   "google_oauth": "a Google API refresh token: run mseo auth google, which stores it"}


class CredentialError(Exception):
    """A credential cannot be used. Maps to exit 3. The message never carries the secret."""


class MissingCredential(CredentialError):
    pass


class KeychainLocked(CredentialError):
    """`security` exited 36 (errSecInteractionNotAllowed): the login Keychain is locked, or wants a prompt nobody can
    answer. A scheduled job that meets it at run start ends `keychain_locked`."""


class KeychainTimeout(CredentialError):
    """`security` did not answer in time. For an ordinary read it is a plain CredentialError; the run-start probe
    calls it locked (an unlock prompt waiting for someone)."""


def _refuse(code: int, what: str, service: str) -> None:
    """Raise for a `security` exit that is neither success nor "no item": KeychainLocked for 36, else CredentialError."""
    if code == LOCKED:
        raise KeychainLocked(f"security could not {what} {service} (exit {LOCKED}): the login Keychain is locked")
    raise CredentialError(f"security could not {what} {service} (exit {code})")


class SecretExists(Exception):
    """secret set without --replace on an existing item. Maps to exit 2."""


def service_name(slug: str, source: str) -> str:
    if not isinstance(source, str) or not SOURCE_RE.fullmatch(source):
        raise CredentialError(f"bad credential source {source!r}: must match {SOURCE_RE.pattern}")
    return f"mseo.{slug}.{source}"


def quote_interactive(value: str) -> str:
    """A double-quoted argument for a `security -i` command line (backslash escapes " and \\)."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


# `security -i` runs one command per line of its input and no quoting carries a line break, so a name with one would
# start a second command. Control characters (newline, CR, NUL, ESC), format characters, lone surrogates and the
# Unicode line and paragraph separators have no place in a service or account name: they are refused, never escaped.
REFUSED_IN_NAMES = ("Cc", "Cf", "Cs", "Zl", "Zp")


def interactive_name(value, what: str) -> str:
    """`value` as one quoted argument of a `security -i` command line, or CredentialError when it is empty or holds
    a character of REFUSED_IN_NAMES. `what` (service, account) names it in the message; the value is not echoed
    whole, since it may be what an attacker wrote."""
    if not isinstance(value, str) or not value:
        raise CredentialError(f"the Keychain {what} must be a non-empty string")
    if any(unicodedata.category(c) in REFUSED_IN_NAMES for c in value):
        raise CredentialError(f"the Keychain {what} holds a control character (a line break or the like); "
                              "nothing was stored")
    return quote_interactive(value)


class Keychain:
    """The macOS login Keychain through /usr/bin/security."""

    def _run(self, argv: list[str], input: str | None = None, timeout: float = TIMEOUT) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(argv, input=input, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:  # `from None`: the exception carries whatever was printed so far
            raise KeychainTimeout(f"could not run {argv[0]} (TimeoutExpired after {timeout} s)") from None
        except (OSError, subprocess.SubprocessError) as exc:
            raise CredentialError(f"could not run {argv[0]} ({type(exc).__name__})") from exc

    def probe_read(self, service: str, account: str) -> None:
        """Read the item's secret and discard it: None when it can be read or there is no item (44); KeychainLocked
        for exit 36 or no answer within PROBE_TIMEOUT; CredentialError for any other exit. The value never leaves
        this method: it is not returned, logged or put in a message."""
        argv = [SECURITY, "find-generic-password", "-s", service, "-a", account, "-w"]
        try:
            code = self._run(argv, timeout=PROBE_TIMEOUT).returncode  # only the exit code is kept
        except KeychainTimeout:
            raise KeychainLocked(f"the Keychain did not answer within {PROBE_TIMEOUT} s: locked or waiting for an "
                                 "unlock prompt") from None
        if code not in (0, NOT_FOUND):
            _refuse(code, "read", service)

    def exists(self, service: str, account: str) -> bool:
        proc = self._run([SECURITY, "find-generic-password", "-s", service, "-a", account])
        if proc.returncode == NOT_FOUND:
            return False
        if proc.returncode != 0:  # locked Keychain, denied access: not the same as "no item"
            _refuse(proc.returncode, "read", service)
        return True

    def delete(self, service: str, account: str) -> bool:
        """Remove the item: True when one was removed, False when there was none. Only names go in argv."""
        proc = self._run([SECURITY, "delete-generic-password", "-s", service, "-a", account])
        if proc.returncode == NOT_FOUND:
            return False
        if proc.returncode != 0:
            _refuse(proc.returncode, "delete", service)
        return True

    def get(self, service: str, account: str) -> dict:
        proc = self._run([SECURITY, "find-generic-password", "-s", service, "-a", account, "-w"])
        if proc.returncode not in (0, NOT_FOUND):
            _refuse(proc.returncode, "read", service)
        if proc.returncode == NOT_FOUND:
            raise MissingCredential(f"no Keychain item {service} (account {account}); "
                                    f"store it with: mseo secret set --workspace {account} --source {service.split('.')[-1]}")
        try:
            payload = json.loads(proc.stdout)
        except ValueError:
            raise CredentialError(f"Keychain item {service} is not JSON; re-store it with mseo secret set --replace") from None
        if not isinstance(payload, dict):
            raise CredentialError(f"Keychain item {service} must hold a JSON object")
        return payload

    def set(self, service: str, account: str, payload: dict, replace: bool = False) -> None:
        # Checked before any command runs: one write is one command line (audit 2026-12-06,
        # secrets.py:security-i-unquoted-service-account). An unquoted account "x -A" added a flag, and one with a
        # line break ran a second command.
        quoted_service, quoted_account = interactive_name(service, "service"), interactive_name(account, "account")
        if self.exists(service, account) and not replace:
            raise SecretExists(f"Keychain item {service} exists; pass --replace to overwrite it")
        # The secret never goes in argv (visible in the process list). `security -i` reads the whole command from
        # stdin; plain `-w` on stdin truncates at 128 characters. `-i` exits 0 even when the command fails, so the
        # item is read back and compared.
        text = json.dumps(payload)
        command = f"add-generic-password -s {quoted_service} -a {quoted_account} -U -w {quote_interactive(text)}\n"
        proc = self._run([SECURITY, "-i"], input=command)
        if proc.returncode != 0:
            _refuse(proc.returncode, "write", service)
        try:
            stored = self.get(service, account)
        except CredentialError as exc:
            raise CredentialError(f"read-back of {service} failed after writing it: {exc}") from None
        if stored != payload:
            raise CredentialError(f"read-back of {service} does not match what was written")


def locked_reason_of(keychain, slug: str) -> str | None:
    """Why `keychain` cannot be read right now (it is locked), or None. One read of the workspace's Google item
    (`probe_read`: `find-generic-password -w`, the value discarded), because a locked file-based Keychain still
    answers an attribute lookup. 36, or no answer within PROBE_TIMEOUT, is locked; a missing item answers 44, so "no
    item" is not "locked". Any other error is left to the step that reads the credential, which reports it as its own
    class."""
    try:
        keychain.probe_read(service_name(slug, PROBE_SOURCE), slug)
    except KeychainLocked as exc:
        return str(exc)
    except CredentialError:
        return None
    return None


def locked_reason(ws: "Workspace") -> str | None:
    """The run-start Keychain probe of a scheduled job: `locked_reason_of` the workspace's store, None for the
    watchdog's workspace, which is opened without one."""
    from mseo import doctor

    if not doctor.keychain_available(ws):
        return None
    return locked_reason_of(ws.keychain, ws.slug)


def workspace_secret(ws: "Workspace", source: str) -> dict:
    if ws.keychain is None:
        raise CredentialError("this workspace was opened without a keychain")
    return ws.keychain.get(service_name(ws.slug, source), ws.slug)


def validate_payload(ws: "Workspace", source: str, payload) -> dict:
    """The payload checked against its source's keys; WordPress's site must equal cms.site."""
    keys = PAYLOAD_KEYS.get(source)
    if keys is None:
        raise CredentialError(f"no credential format for source {source!r} (known: {', '.join(sorted(PAYLOAD_KEYS))})")
    if not isinstance(payload, dict):
        raise CredentialError("the payload must be a JSON object")
    optional = OPTIONAL_KEYS.get(source, ())
    if not set(keys) <= set(payload) <= set(keys) | set(optional):
        extra = f" (optional: {', '.join(optional)})" if optional else ""
        raise CredentialError(f"the {source} payload must have exactly the keys {', '.join(keys)}{extra}")
    present = [k for k in (*keys, *optional) if k in payload]
    empty = [k for k in present if not isinstance(payload[k], str) or not payload[k].strip()]
    if empty:
        raise CredentialError(f"empty or non-string value for {', '.join(empty)}")
    if source == "google_ads_api":
        payload = {**payload, **{k: payload[k].replace("-", "").strip() for k in ADS_ID_KEYS if k in payload}}
        bad = [k for k in ADS_ID_KEYS if k in payload and not ADS_ID_RE.fullmatch(payload[k])]
        if bad:
            raise CredentialError(f"{', '.join(bad)} must be a 10-digit Google Ads account id")
    if source == "wordpress" and payload["site"].rstrip("/") != ws.config["cms"]["site"].rstrip("/"):
        raise CredentialError(f"the credential's site {payload['site']} differs from cms.site {ws.config['cms']['site']}")
    return payload


# ---------------------------------------------------------------- CLI

def is_terminal(stream) -> bool:
    isatty = getattr(stream, "isatty", None)
    return bool(isatty and isatty())


def prompted_payload(ws, source: str, service: str, *, replace: bool) -> dict | None:
    """The payload typed at the terminal (secret keys hidden), checked like a piped one. None when the item exists
    and `replace` is off: nothing is asked then. A source a command obtains is refused, naming the command."""
    from mseo import onboard

    if source in COMMAND_CREDENTIALS:
        raise CredentialError(f"{source} is obtained by a command, never typed in: "
                              f"{COMMAND_CREDENTIALS[source].format(slug=ws.slug)}")
    if source not in PAYLOAD_KEYS:
        validate_payload(ws, source, {})  # raises the "no credential format" error
    if not replace and ws.keychain.exists(service, ws.slug):
        return None
    try:
        payload = onboard.prompt_payload(ws, source, onboard.SecretPrompter().ask, with_optional=True)
    except EOFError:
        raise CredentialError("no answer typed; nothing stored") from None
    return validate_payload(ws, source, payload)


def cmd_secret_set(args, ctx) -> int:
    from mseo.exits import EXIT_EXISTS, EXIT_OK

    if args.prompt and not is_terminal(ctx.stdin):
        raise CredentialError("secret set --prompt needs a terminal: run it yourself, or pipe the JSON payload "
                              "without --prompt")
    if not args.prompt and is_terminal(ctx.stdin):
        raise CredentialError(
            f"secret set reads a JSON payload from a pipe, and stdin is a terminal: run "
            f"mseo secret set --workspace {args.workspace} --source {args.source} --prompt "
            f"to be asked for each part, or pipe the JSON in")
    ws = ctx.open(args.workspace)
    service = service_name(ws.slug, args.source)
    if args.prompt:
        payload = prompted_payload(ws, args.source, service, replace=args.replace)
        if payload is None:
            ctx.emit({"status": "exists", "service": service,
                      "messages": [f"Keychain item {service} exists; pass --replace to overwrite it"]})
            return EXIT_EXISTS
    else:
        try:
            payload = json.loads(ctx.stdin.read())
        except ValueError:
            raise CredentialError("stdin is not JSON") from None
        payload = validate_payload(ws, args.source, payload)
    try:
        ws.keychain.set(service, ws.slug, payload, replace=args.replace)
    except SecretExists as exc:
        ctx.emit({"status": "exists", "service": service, "messages": [str(exc)]})
        return EXIT_EXISTS
    ctx.emit({"status": "ok", "service": service, "messages": [f"stored {service}"]})
    return EXIT_OK


def register(sub, parents) -> None:
    p = sub.add_parser("secret", help="Store a workspace credential in the Keychain")
    ssub = p.add_subparsers(dest="secret_command", required=True, parser_class=type(p))
    s = ssub.add_parser("set", parents=[parents.workspace, parents.json],
                        help="Read a JSON payload from stdin and store it as mseo.<slug>.<source>")
    s.add_argument("--source", required=True, help="Credential source, e.g. wordpress")
    s.add_argument("--replace", action="store_true", help="Overwrite an existing item")
    s.add_argument("--prompt", action="store_true",
                   help="Ask for each part on the terminal, secret parts hidden, instead of reading JSON from stdin")
    s.set_defaults(func=cmd_secret_set, command_id="secret set")
