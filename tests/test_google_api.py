"""Google REST access without client libraries: the OAuth refresh, the error mapping and the loopback consent flow.
No network: every test passes a fake transport."""

import json
import urllib.parse
import urllib.request

import pytest

from mseo import google_api, secrets
from tests.fakes import FakeKeychain

CRED = {"client_id": "cid.apps.googleusercontent.com", "client_secret": "csecret", "refresh_token": "rtoken"}


class FakeHttp:
    """Answers by (method, url prefix) from a script: each value is a list of (status, body) taken in order."""

    def __init__(self, routes: dict):
        self.routes = {k: list(v) for k, v in routes.items()}
        self.calls: list[tuple[str, str, dict, bytes | None]] = []

    def __call__(self, method, url, headers, body, timeout):
        self.calls.append((method, url, dict(headers), body))
        for (m, prefix), answers in self.routes.items():
            if m == method and url.startswith(prefix):
                status, payload = answers.pop(0) if len(answers) > 1 else answers[0]
                return status, payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        raise AssertionError(f"unexpected {method} {url}")


TOKEN_OK = (200, {"access_token": "atoken", "expires_in": 3599, "token_type": "Bearer"})


def session(routes, cred=CRED):
    return google_api.Session(cred, transport=FakeHttp(routes), sleep=lambda s: None)


def test_payload_keys_know_the_google_oauth_credential():
    assert secrets.PAYLOAD_KEYS[google_api.CREDENTIAL] == ("client_id", "client_secret", "refresh_token")


def test_refresh_posts_the_refresh_token_and_uses_the_access_token():
    s = session({("POST", google_api.TOKEN_URI): [TOKEN_OK], ("GET", "https://api.test/"): [(200, {"a": 1})]})
    assert s.request("GET", "https://api.test/x") == {"a": 1}
    (m, url, _, body), (_, _, headers, _) = s.transport.calls
    form = urllib.parse.parse_qs(body.decode())
    assert form == {"client_id": [CRED["client_id"]], "client_secret": [CRED["client_secret"]],
                    "refresh_token": ["rtoken"], "grant_type": ["refresh_token"]}
    assert headers["Authorization"] == "Bearer atoken"


def test_the_access_token_is_fetched_once_per_session():
    s = session({("POST", google_api.TOKEN_URI): [TOKEN_OK], ("GET", "https://api.test/"): [(200, {})]})
    s.request("GET", "https://api.test/1")
    s.request("GET", "https://api.test/2")
    assert [c[0] for c in s.transport.calls] == ["POST", "GET", "GET"]


def test_post_sends_json():
    s = session({("POST", google_api.TOKEN_URI): [TOKEN_OK], ("POST", "https://api.test/"): [(200, {"ok": 1})]})
    s.request("POST", "https://api.test/q", {"rowLimit": 5})
    _, _, headers, body = s.transport.calls[1]
    assert json.loads(body) == {"rowLimit": 5} and headers["Content-Type"] == "application/json"


@pytest.mark.parametrize("answer", [(400, {"error": "invalid_grant", "error_description": "Token has been expired"}),
                                    (401, {"error": "invalid_client"})])
def test_a_revoked_or_expired_refresh_token_is_auth_failed(answer):
    s = session({("POST", google_api.TOKEN_URI): [answer]})
    with pytest.raises(google_api.ApiError) as exc:
        s.request("GET", "https://api.test/x")
    assert exc.value.status == google_api.AUTH_FAILED
    assert "mseo auth google" in str(exc.value) and "rtoken" not in str(exc.value)


def test_api_401_is_auth_failed_and_403_is_no_access():
    s = session({("POST", google_api.TOKEN_URI): [TOKEN_OK], ("GET", "https://api.test/a"): [(401, {})],
                 ("GET", "https://api.test/b"): [(403, {"error": {"code": 403, "message": "User does not have "
                                                                  "sufficient permission for site"}})]})
    with pytest.raises(google_api.ApiError) as a:
        s.request("GET", "https://api.test/a")
    with pytest.raises(google_api.ApiError) as b:
        s.request("GET", "https://api.test/b")
    assert (a.value.status, b.value.status) == (google_api.AUTH_FAILED, google_api.NO_ACCESS)
    assert "sufficient permission" in str(b.value)


def test_a_disabled_api_is_an_error_that_names_the_fix():
    body = {"error": {"code": 403, "message": "Google Analytics Data API has not been used in project 1 before or it "
                                              "is disabled.", "status": "PERMISSION_DENIED",
                      "details": [{"reason": "SERVICE_DISABLED"}]}}
    s = session({("POST", google_api.TOKEN_URI): [TOKEN_OK], ("GET", "https://api.test/"): [(403, body)]})
    with pytest.raises(google_api.ApiError) as exc:
        s.request("GET", "https://api.test/x")
    assert exc.value.status == google_api.ERROR and "enable" in str(exc.value).lower()


def test_a_missing_scope_is_auth_failed():
    body = {"error": {"code": 403, "message": "Request had insufficient authentication scopes.",
                      "details": [{"reason": "ACCESS_TOKEN_SCOPE_INSUFFICIENT"}]}}
    s = session({("POST", google_api.TOKEN_URI): [TOKEN_OK], ("GET", "https://api.test/"): [(403, body)]})
    with pytest.raises(google_api.ApiError) as exc:
        s.request("GET", "https://api.test/x")
    assert exc.value.status == google_api.AUTH_FAILED


def test_rate_limits_and_server_errors_are_retried_then_reported():
    s = session({("POST", google_api.TOKEN_URI): [TOKEN_OK],
                 ("GET", "https://api.test/"): [(503, {}), (429, {}), (200, {"fine": True})]})
    assert s.request("GET", "https://api.test/x") == {"fine": True}
    always = session({("POST", google_api.TOKEN_URI): [TOKEN_OK], ("GET", "https://api.test/"): [(500, {})]})
    with pytest.raises(google_api.ApiError) as exc:
        always.request("GET", "https://api.test/x")
    assert exc.value.status == google_api.ERROR and "500" in str(exc.value)


def test_a_transport_failure_is_an_error():
    def broken(*a, **k):
        raise OSError("no route to host")
    s = google_api.Session(CRED, transport=broken, sleep=lambda s: None)
    with pytest.raises(google_api.ApiError) as exc:
        s.request("GET", "https://api.test/x")
    assert exc.value.status == google_api.ERROR and "no route" in str(exc.value)


def test_from_workspace_reads_the_keychain_and_a_missing_item_is_auth_failed(root):
    from mseo import workspace

    kc = FakeKeychain({("mseo.fx.google_oauth", "fx"): CRED})
    ws = workspace.open("fx", keychain=kc)
    assert google_api.Session.from_workspace(ws, transport=FakeHttp({})).credential == CRED
    empty = workspace.open("fx", keychain=FakeKeychain())
    with pytest.raises(google_api.ApiError) as exc:
        google_api.Session.from_workspace(empty, transport=FakeHttp({}))
    assert exc.value.status == google_api.AUTH_FAILED and "mseo auth google --workspace fx" in str(exc.value)


def test_a_2xx_answer_that_is_not_json_is_an_error_not_no_rows():
    s = session({("POST", google_api.TOKEN_URI): [TOKEN_OK], ("GET", "https://api.test/"): [(200, b"<html>portal</html>")]})
    with pytest.raises(google_api.ApiError) as exc:
        s.request("GET", "https://api.test/x")
    assert exc.value.status == google_api.ERROR and "not JSON" in str(exc.value)


@pytest.mark.parametrize("reason", ["rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded", "dailyLimitExceeded"])
def test_a_quota_403_is_an_error_not_no_access(reason):
    body = {"error": {"code": 403, "message": "Quota exceeded", "errors": [{"reason": reason}]}}
    s = session({("POST", google_api.TOKEN_URI): [TOKEN_OK], ("GET", "https://api.test/"): [(403, body)]})
    with pytest.raises(google_api.ApiError) as exc:
        s.request("GET", "https://api.test/x")
    assert exc.value.status == google_api.ERROR and "quota" in str(exc.value).lower()


def test_a_broken_response_stream_is_an_error():
    import http.client

    def broken(*a):
        raise http.client.IncompleteRead(b"")

    s = google_api.Session(CRED, transport=broken, sleep=lambda s: None)
    with pytest.raises(google_api.ApiError) as exc:
        s.token()
    assert exc.value.status == google_api.ERROR


def test_the_consent_error_text_is_sanitised():
    assert google_api.safe_text("access_denied\x1b[31m<script>") == "access_denied31mscript"


# ---------------------------------------------------------------- error reasons (design §3) and the ID token (§4)

def fake_id_token(email: str | None, **claims) -> str:
    """An unsigned JWT shaped like the one Google's token endpoint returns; only the payload is ever read."""
    import base64

    def part(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()
    payload = {"iss": "https://accounts.google.com", "aud": "cid", "sub": "1", **claims}
    if email is not None:
        payload["email"] = email
    return f"{part({'alg': 'RS256', 'typ': 'JWT'})}.{part(payload)}.c2lnbmF0dXJl"


def test_an_api_error_defaults_to_reason_other():
    assert google_api.ApiError(google_api.ERROR, "x").reason == "other"
    assert google_api.ApiError(google_api.ERROR, "x", reason="quota").reason == "quota"
    assert google_api.ApiError(google_api.ERROR, "x", "transient").reason == "transient"


def _raised(routes) -> google_api.ApiError:
    s = session({("POST", google_api.TOKEN_URI): [TOKEN_OK], **routes})
    with pytest.raises(google_api.ApiError) as exc:
        s.request("GET", "https://api.test/x")
    return exc.value


def _err(status, *, details=(), errors=(), message="m"):
    return (status, {"error": {"code": status, "message": message, "details": [{"reason": r} for r in details],
                               "errors": [{"reason": r} for r in errors]}})


@pytest.mark.parametrize("answer, status, reason", [
    (_err(403, details=["SERVICE_DISABLED"]), google_api.ERROR, "api_disabled"),
    (_err(403, errors=["accessNotConfigured"]), google_api.ERROR, "api_disabled"),
    (_err(403, errors=["rateLimitExceeded"]), google_api.ERROR, "quota"),
    (_err(403, details=["RATE_LIMIT_EXCEEDED"]), google_api.ERROR, "quota"),
    (_err(429), google_api.ERROR, "quota"),
    (_err(500), google_api.ERROR, "transient"),
    (_err(503), google_api.ERROR, "transient"),
    (_err(401), google_api.AUTH_FAILED, "auth"),
    (_err(403, details=["ACCESS_TOKEN_SCOPE_INSUFFICIENT"]), google_api.AUTH_FAILED, "auth"),
    (_err(403, message="no permission for site"), google_api.NO_ACCESS, "access"),
    (_err(400), google_api.ERROR, "other"),
    (_err(404), google_api.ERROR, "other"),
    ((200, b"<html>portal</html>"), google_api.ERROR, "other"),
])
def test_each_google_answer_gets_its_reason(answer, status, reason):
    err = _raised({("GET", "https://api.test/"): [answer]})
    assert (err.status, err.reason) == (status, reason)


def test_429_is_still_retried_before_the_reason_is_set():
    s = session({("POST", google_api.TOKEN_URI): [TOKEN_OK], ("GET", "https://api.test/"): [_err(429)]})
    with pytest.raises(google_api.ApiError) as exc:
        s.request("GET", "https://api.test/x")
    assert exc.value.reason == "quota"
    assert len([c for c in s.transport.calls if c[0] == "GET"]) == google_api.RETRIES + 1


def test_a_network_error_is_transient():
    def broken(*a, **k):
        raise OSError("no route to host")
    s = google_api.Session(CRED, transport=broken, sleep=lambda s: None)
    with pytest.raises(google_api.ApiError) as exc:
        s.request("GET", "https://api.test/x")
    assert (exc.value.status, exc.value.reason) == (google_api.ERROR, "transient")


@pytest.mark.parametrize("answer, status, reason", [
    ((400, {"error": "invalid_grant"}), google_api.AUTH_FAILED, "auth"),
    ((401, {"error": "unauthorized_client"}), google_api.AUTH_FAILED, "auth"),
    ((400, {"error": "invalid_request"}), google_api.ERROR, "other"),
    ((200, {"no": "token"}), google_api.ERROR, "other"),
])
def test_token_endpoint_reasons(answer, status, reason):
    s = session({("POST", google_api.TOKEN_URI): [answer]})
    with pytest.raises(google_api.ApiError) as exc:
        s.token()
    assert (exc.value.status, exc.value.reason) == (status, reason)


def test_a_missing_credential_is_reason_auth(root):
    from mseo import workspace

    with pytest.raises(google_api.ApiError) as exc:
        google_api.Session.from_workspace(workspace.open("fx", keychain=FakeKeychain()), transport=FakeHttp({}))
    assert (exc.value.status, exc.value.reason) == (google_api.AUTH_FAILED, "auth")


def test_id_token_email_is_decoded_without_padding():
    for email in ("a@b.example", "ab@b.example", "abc@b.example"):  # every base64 padding length
        assert google_api.id_token_email(fake_id_token(email)) == email


@pytest.mark.parametrize("token", ["", "not-a-jwt", "a.%%%.c", "a.bm90IGpzb24.c", None])
def test_an_unreadable_id_token_is_refused(token):
    with pytest.raises(google_api.ApiError) as exc:
        google_api.id_token_email(token)
    assert exc.value.status == google_api.AUTH_FAILED


def test_an_id_token_without_an_email_is_refused():
    with pytest.raises(google_api.ApiError, match="email"):
        google_api.id_token_email(fake_id_token(None))


def test_identity_scopes_are_openid_and_email():
    assert google_api.IDENTITY_SCOPES == ("openid", "email")


def test_a_request_without_retries_is_sent_once():
    """A real Ads mutate is not idempotent: a 5xx after Google applied it must not send it again (review Medium 4)."""
    s = session({("POST", google_api.TOKEN_URI): [TOKEN_OK], ("POST", "https://api.test/"): [(503, {}), (200, {})]})
    with pytest.raises(google_api.ApiError) as exc:
        s.request("POST", "https://api.test/x:mutate", {"operations": []}, retry=False)
    assert exc.value.reason == google_api.TRANSIENT and exc.value.http_status == 503
    assert len([c for c in s.transport.calls if c[1].startswith("https://api.test/")]) == 1
    assert s.request("POST", "https://api.test/x:mutate", {"operations": []}) == {}  # the default still retries
