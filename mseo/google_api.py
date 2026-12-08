"""Google REST APIs without client libraries: the OAuth 2.0 installed-app (loopback) consent, the access-token
refresh and one JSON request helper that maps Google's answers to run statuses.

The credential is the Keychain item mseo.<slug>.google_oauth ({client_id, client_secret, refresh_token}), written by
`mseo auth google`. Errors never carry a token: 401 and a revoked or expired refresh token are `auth_failed`, 403 is
`no_access` (except a disabled API or a missing scope), everything else is `error`. Each error also carries a `reason`
(REASONS) that says whether a browser fallback may be tried: only `api_disabled` and `quota` allow one.

Every consent also asks for IDENTITY_SCOPES, so the token endpoint returns an ID token naming the account that gave
consent; `mseo auth` stores that email (`consent_email`) with the granted scopes, and refuses a different account.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets as pysecrets
import time
import urllib.error
import urllib.parse
import urllib.request
from http.client import HTTPException
from typing import Callable

from mseo import http

CREDENTIAL = "google_oauth"
AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URI = "https://oauth2.googleapis.com/token"
SCOPES = ("https://www.googleapis.com/auth/webmasters.readonly",
          "https://www.googleapis.com/auth/analytics.readonly",
          "https://www.googleapis.com/auth/spreadsheets.readonly")
ADS_SCOPES = ("https://www.googleapis.com/auth/adwords",)  # Google Ads API; a separate consent and Keychain item
# Business Profile (Business Information and Performance APIs); a separate consent and Keychain item too
BUSINESS_SCOPES = ("https://www.googleapis.com/auth/business.manage",)
# Asked on top of every consent so the code exchange returns an ID token with the consenting account's email. Google
# reports `email` back as userinfo.email, so the granted-scope check never looks for these.
IDENTITY_SCOPES = ("openid", "email")
AUTH_FAILED, NO_ACCESS, ERROR = "auth_failed", "no_access", "error"
TIMEOUT_S = 60
RETRY_STATUSES = (429, 500, 502, 503, 504)
RETRIES = 3  # tries after the first, with BACKOFF_S * 2**n between them
BACKOFF_S = 2
MESSAGE_CHARS = 300
DISABLED_REASONS = ("SERVICE_DISABLED", "accessNotConfigured")
SCOPE_REASONS = ("ACCESS_TOKEN_SCOPE_INSUFFICIENT", "insufficientPermissions")
QUOTA_REASONS = ("rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded", "dailyLimitExceeded",
                 "RATE_LIMIT_EXCEEDED")  # a 403 that is not about access: try again later

# ApiError.reason values (design §3). The status says what the run records; the reason says what may happen next.
API_DISABLED, QUOTA, TRANSIENT, AUTH, ACCESS, WRONG_ACCOUNT, OTHER = (
    "api_disabled", "quota", "transient", "auth", "access", "wrong_account", "other")
REASONS = (API_DISABLED, QUOTA, TRANSIENT, AUTH, ACCESS, WRONG_ACCOUNT, OTHER)

Transport = Callable[[str, str, dict, "bytes | None", float], "tuple[int, bytes]"]


class ApiError(Exception):
    """A Google call that did not succeed. `status` is a run status: auth_failed, no_access or error. `reason` is one
    of REASONS (default `other`). `http_status` is Google's HTTP status when there was an answer, else None."""

    def __init__(self, status: str, message: str, reason: str = OTHER, http_status: int | None = None):
        super().__init__(message[:MESSAGE_CHARS])
        self.status = status
        self.reason = reason
        self.http_status = http_status


class GoogleRedirect(http.NoRedirect):
    error_type = OSError
    hint = "Google APIs do not redirect; check the URL."


def urllib_transport(method: str, url: str, headers: dict, body: bytes | None, timeout: float) -> tuple[int, bytes]:
    """One HTTPS call: (status, body). An HTTP error status is returned, not raised; a redirect is refused."""
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with http.opener(GoogleRedirect).open(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read() or b""


def relogin(slug: str) -> str:
    return f"run `mseo auth google --workspace {slug}`"


def _json(body: bytes) -> dict:
    try:
        out = json.loads(body or b"{}")
    except ValueError:
        return {}
    return out if isinstance(out, dict) else {}


def _reasons(err: dict) -> set[str]:
    found = {d.get("reason") for d in err.get("details") or [] if isinstance(d, dict)}
    found |= {e.get("reason") for e in err.get("errors") or [] if isinstance(e, dict)}
    return {r for r in found if r}


class Session:
    """One credential's calls. The access token is fetched on first use and kept for the session (an hour)."""

    def __init__(self, credential: dict, *, transport: Transport | None = None, sleep: Callable = time.sleep,
                 slug: str = "<slug>", relogin_hint: str | None = None):
        self.credential = credential
        self.transport = transport or urllib_transport
        self.sleep = sleep
        self.slug = slug
        self.hint = relogin_hint or relogin(slug)
        self.headers: dict[str, str] = {}  # sent with every API request (Google Ads: login-customer-id)
        self._token: str | None = None

    @classmethod
    def from_workspace(cls, ws, *, credential: str = CREDENTIAL, relogin_hint: str | None = None, **kw) -> "Session":
        """The session of one Keychain item: mseo.<slug>.google_oauth by default, or another Google credential
        (google_ads_api) with the sign-in command that writes it."""
        from mseo.secrets import CredentialError

        hint = relogin_hint or relogin(ws.slug)
        try:
            cred = ws.secret(credential)
        except CredentialError as exc:
            raise ApiError(AUTH_FAILED, f"no usable Google API credential ({type(exc).__name__}); {hint}",
                           AUTH) from None
        missing = [k for k in ("client_id", "client_secret", "refresh_token") if not cred.get(k)]
        if missing:
            raise ApiError(AUTH_FAILED, f"the Google API credential has no {', '.join(missing)}; {hint}", AUTH)
        return cls(cred, slug=ws.slug, relogin_hint=hint, **kw)

    def _send(self, method: str, url: str, headers: dict, body: bytes | None, *,
              retry: bool = True) -> tuple[int, bytes]:
        """One call, retried on RETRY_STATUSES unless retry is False (a request that changes something and is not
        safe to send twice: a Google Ads mutate that is not validate_only)."""
        tries = RETRIES + 1 if retry else 1
        for attempt in range(tries):
            try:
                status, payload = self.transport(method, url, headers, body, TIMEOUT_S)
            except (OSError, HTTPException) as exc:
                raise ApiError(ERROR, f"{method} {url.split('?')[0]} failed: {type(exc).__name__}: {exc}",
                               TRANSIENT) from None
            if status not in RETRY_STATUSES or attempt == tries - 1:
                return status, payload
            self.sleep(BACKOFF_S * 2 ** attempt)
        raise AssertionError("unreachable")

    def token(self) -> str:
        if self._token:
            return self._token
        form = urllib.parse.urlencode({"client_id": self.credential["client_id"],
                                       "client_secret": self.credential["client_secret"],
                                       "refresh_token": self.credential["refresh_token"],
                                       "grant_type": "refresh_token"}).encode()
        status, body = self._send("POST", TOKEN_URI, {"Content-Type": "application/x-www-form-urlencoded"}, form)
        data = _json(body)
        if status in (400, 401) and data.get("error") in ("invalid_grant", "invalid_client", "unauthorized_client"):
            raise ApiError(AUTH_FAILED, f"Google refused the refresh token ({data['error']}: "
                                        f"{data.get('error_description') or 'no detail'}); {self.hint}", AUTH)
        if status != 200 or not data.get("access_token"):
            raise ApiError(ERROR, f"the token endpoint answered {status} ({data.get('error') or 'no access token'})")
        self._token = data["access_token"]
        return self._token

    def request(self, method: str, url: str, payload: dict | None = None, *, retry: bool = True) -> dict:
        """The JSON answer of one call. retry=False sends it once whatever the answer (see _send)."""
        headers = {**self.headers, "Authorization": f"Bearer {self.token()}", "Accept": "application/json"}
        body = None
        if payload is not None:
            body = json.dumps(payload).encode()
            headers["Content-Type"] = "application/json"
        status, raw = self._send(method, url, headers, body, retry=retry)
        try:
            return self._answer(status, raw, url)
        except ApiError as exc:
            exc.http_status = status
            raise

    def _answer(self, status: int, raw: bytes, url: str) -> dict:
        if 200 <= status < 300:
            try:
                out = json.loads(raw or b"{}")
            except ValueError:
                out = None
            if not isinstance(out, dict):
                raise ApiError(ERROR, f"{url.split('?')[0]} answered {status} with a body that is not JSON (a proxy "
                                      "or portal page?); nothing was kept")
            return out
        err = _json(raw).get("error")
        err = err if isinstance(err, dict) else {}
        message = err.get("message") or f"HTTP {status}"
        where = url.split("?")[0]
        reasons = _reasons(err)
        if status == 401:
            raise ApiError(AUTH_FAILED, f"{where} answered 401 ({message}); {self.hint}", AUTH)
        if status == 403 and reasons & set(DISABLED_REASONS):
            raise ApiError(ERROR, f"{where}: the API is not enabled in the Google Cloud project; enable it there "
                                  f"({message})", API_DISABLED)
        if (status == 403 and reasons & set(QUOTA_REASONS)) or status == 429:
            raise ApiError(ERROR, f"{where}: Google's quota or rate limit was reached ({message}); run the pull again "
                                  "later", QUOTA)
        if status == 403 and reasons & set(SCOPE_REASONS):
            raise ApiError(AUTH_FAILED, f"{where}: the credential lacks a scope ({message}); {self.hint}", AUTH)
        if status == 403:
            raise ApiError(NO_ACCESS, f"{where} answered 403: {message}", ACCESS)
        if status >= 500:  # after the retries in _send
            raise ApiError(ERROR, f"{where} answered {status}: {message}", TRANSIENT)
        raise ApiError(ERROR, f"{where} answered {status}: {message}")


# ---------------------------------------------------------------- the installed-app consent (mseo auth google)

def pkce() -> tuple[str, str]:
    """(verifier, S256 challenge)."""
    verifier = base64.urlsafe_b64encode(pysecrets.token_bytes(48)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


CONSENT_TIMEOUT_S = 600
LOOPBACK = "127.0.0.1"  # Google allows any port on the loopback IP for a Desktop client; port 0 lets the OS pick one
DONE_PAGE = (b"<!doctype html><title>mseo</title><p>mseo has the Google answer. You can close this tab and go back to "
             b"the terminal.</p>")


def read_client_file(path) -> dict:
    """{client_id, client_secret} from a downloaded Google Cloud OAuth client JSON. Only a Desktop app client works
    with the loopback redirect."""
    from pathlib import Path

    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ApiError(ERROR, f"{path} could not be read as JSON ({type(exc).__name__})") from None
    if not isinstance(data, dict) or "installed" not in data:
        kind = next(iter(data), "unknown") if isinstance(data, dict) and data else "unknown"
        raise ApiError(ERROR, f"{path} is a {kind!r} client, not a Desktop app client; create an OAuth client of "
                              f"type Desktop app in Google Cloud > APIs & Services > Credentials and download it")
    inst = data["installed"]
    if not (isinstance(inst, dict) and inst.get("client_id") and inst.get("client_secret")):
        raise ApiError(ERROR, f"{path} has no client_id and client_secret under 'installed'")
    return {"client_id": inst["client_id"], "client_secret": inst["client_secret"]}


def consent_url(client_id: str, redirect_uri: str, state: str, challenge: str, scopes: tuple = SCOPES) -> str:
    """The consent page: offline access (a refresh token) for `scopes`; prompt=consent so Google always sends one."""
    return AUTH_URI + "?" + urllib.parse.urlencode({
        "client_id": client_id, "redirect_uri": redirect_uri, "response_type": "code", "scope": " ".join(scopes),
        "access_type": "offline", "prompt": "consent", "state": state, "code_challenge": challenge,
        "code_challenge_method": "S256"})


def safe_text(text: str, limit: int = 80) -> str:
    """Only letters, digits, `_`, `-` and `.`: a query value echoed to the terminal can carry no escape codes."""
    return "".join(c for c in str(text) if c.isalnum() or c in "_-.")[:limit]


def _same_state(wanted: str | None, got: str) -> bool:
    return wanted is None or hmac.compare_digest(wanted.encode(), got.encode())


def loopback_handler():
    """The request handler of the loopback server. Its server object carries `answer` (None until the redirect
    arrives) and `state` (the consent request's state; None accepts any, which only a test asks for)."""
    import http.server

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server API
            parsed = urllib.parse.urlparse(self.path)
            query = urllib.parse.parse_qs(parsed.query)
            found = parsed.path in ("", "/") and ("code" in query or "error" in query)
            ours = found and _same_state(self.server.state, query.get("state", [""])[0])
            if ours and self.server.answer is None:
                self.server.answer = {k: v[0] for k, v in query.items()}
            # a request with another state (a stray local process, a page that guessed the port) is not Google's
            # answer: 400, nothing kept, and the wait goes on (audit 2026-12-06, loopback-state-after-first-answer)
            self.send_response(200 if ours else 400 if found else 404)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(DONE_PAGE if ours else b"")

        timeout = 10  # a connection that sends nothing cannot hold the one-threaded server

        def log_message(self, *args):  # the query holds the one-time code: never logged
            pass

    return Handler


def _loopback_server():
    """An HTTP server on 127.0.0.1 and an OS-chosen port that keeps the first request carrying `code` or `error` and
    the state its `state` attribute names (`authorize` sets it)."""
    import http.server

    server = http.server.HTTPServer((LOOPBACK, 0), loopback_handler())
    server.answer = server.state = None
    return server


def _wait(server, timeout_s: float) -> dict:
    deadline = time.monotonic() + timeout_s
    server.timeout = 1
    while server.answer is None and time.monotonic() < deadline:
        server.handle_request()
    if server.answer is None:
        raise ApiError(ERROR, f"no answer from Google's consent page within {timeout_s:.0f} s")
    return server.answer


def id_token_email(id_token) -> str:
    """The `email` claim of an ID token's payload (base64url JSON). The token came straight from Google's token
    endpoint over TLS in this process, so its signature is not checked. Anything unreadable is auth_failed."""
    parts = id_token.split(".") if isinstance(id_token, str) else []
    if len(parts) != 3 or not parts[1]:
        raise ApiError(AUTH_FAILED, "Google sent no readable ID token; nothing was stored. Run the consent again")
    try:
        claims = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except (ValueError, TypeError):
        raise ApiError(AUTH_FAILED, "Google's ID token could not be read; nothing was stored. Run the consent "
                                    "again") from None
    email = claims.get("email") if isinstance(claims, dict) else None
    if not isinstance(email, str) or not email.strip():
        raise ApiError(AUTH_FAILED, "Google's ID token names no email (was the email scope refused?); nothing was "
                                    "stored. Run the consent again")
    return email.strip()


def authorize(client: dict, *, show_url: Callable[[str], None], transport: Transport | None = None,
              timeout_s: float = CONSENT_TIMEOUT_S, server_factory: Callable | None = None,
              scopes: tuple = SCOPES) -> dict:
    """The consent flow: listen on the loopback, show the consent URL (for `scopes` plus IDENTITY_SCOPES), take the
    code, exchange it. Returns the credential {client_id, client_secret, refresh_token, consent_email, scopes}, where
    `scopes` is the granted scopes, space-separated. Every refusal is an ApiError; nothing is stored here.
    `server_factory` (tests) returns an object with server_address, answer, timeout, handle_request, server_close."""
    verifier, challenge = pkce()
    state = pysecrets.token_urlsafe(24)
    try:
        server = (server_factory or _loopback_server)()
    except OSError as exc:
        raise ApiError(ERROR, f"could not listen on {LOOPBACK} for Google's answer ({exc})") from None
    server.state = state  # the handler keeps only an answer that carries it
    try:
        redirect = f"http://{LOOPBACK}:{server.server_address[1]}"
        asked = tuple(dict.fromkeys((*scopes, *IDENTITY_SCOPES)))
        show_url(consent_url(client["client_id"], redirect, state, challenge, asked))
        answer = _wait(server, timeout_s)
    finally:
        server.server_close()
    if answer.get("state") != state:
        raise ApiError(AUTH_FAILED, "the consent answer's state does not match this request; nothing was stored")
    if "error" in answer:
        raise ApiError(AUTH_FAILED, f"Google's consent page answered {safe_text(answer['error'])}; nothing was stored")
    form = urllib.parse.urlencode({"code": answer["code"], "client_id": client["client_id"],
                                   "client_secret": client["client_secret"], "redirect_uri": redirect,
                                   "grant_type": "authorization_code", "code_verifier": verifier}).encode()
    session = Session({**client, "refresh_token": ""}, transport=transport)
    status, body = session._send("POST", TOKEN_URI, {"Content-Type": "application/x-www-form-urlencoded"}, form)
    data = _json(body)
    if status != 200:
        raise ApiError(AUTH_FAILED, f"the code exchange answered {status} ({data.get('error') or 'no detail'})")
    granted = (data.get("scope") or "").split()
    missing = [s for s in scopes if s not in granted and s not in IDENTITY_SCOPES]
    if missing:
        raise ApiError(AUTH_FAILED, "consent did not grant " + ", ".join(s.rsplit("/", 1)[-1] for s in missing)
                       + "; run it again and tick every box")
    if not data.get("refresh_token"):
        raise ApiError(AUTH_FAILED, "Google sent no refresh token; remove mseo's access at "
                                    "myaccount.google.com/permissions and run it again")
    email = id_token_email(data.get("id_token"))
    return {**client, "refresh_token": data["refresh_token"], "consent_email": email, "scopes": " ".join(granted)}
