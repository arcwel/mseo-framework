"""`mseo auth google`: the installed-app consent on a loopback port, the code exchange and the Keychain item.
The browser is a thread that follows the printed consent URL's redirect; Google's token endpoint is a fake."""

import json
import threading
import urllib.error
import urllib.parse
import urllib.request

import pytest

from mseo import auth_cli, cli, google_api
from tests.conftest import FX
from tests.fakes import FakeKeychain
from tests.test_google_api import FakeHttp, fake_id_token

CLIENT = {"installed": {"client_id": "cid.apps.googleusercontent.com", "client_secret": "csecret",
                        "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                        "token_uri": "https://oauth2.googleapis.com/token", "redirect_uris": ["http://localhost"]}}
ID_TOKEN = fake_id_token(FX["identity"]["email"])  # every consent also asks for openid email (design §4)
CONSENT = {"consent_email": FX["identity"]["email"]}
GRANTED = (200, {"access_token": "a", "refresh_token": "fresh-refresh", "expires_in": 3599,
                 "scope": " ".join(google_api.SCOPES), "token_type": "Bearer", "id_token": ID_TOKEN})
SERVICE = ("mseo.fx.google_oauth", "fx")
DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({})).open  # loopback only, never a proxy


class FakeServer:
    """The loopback server without a socket: the fake browser queues the request paths it would have sent."""
    latest = None

    def __init__(self):
        self.server_address, self.answer, self.timeout, self.requests = ("127.0.0.1", 50123), None, None, []
        FakeServer.latest = self

    def handle_request(self):
        if not self.requests:
            raise AssertionError("the consent page sent nothing; the flow would wait")
        q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(self.requests.pop(0)).query).items()}
        if ("code" in q or "error" in q) and self.answer is None:
            self.answer = q

    def server_close(self):
        pass


def browser(params=None, *, extra_first=False):
    """A fake browser: follows the consent URL's redirect_uri with the state and `params` (default: a code)."""
    seen = {}

    def go(url):
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        seen["query"] = q
        answer = {"state": q["state"][0], **(params if params is not None else {"code": "the-code"})}
        if extra_first:
            FakeServer.latest.requests.append("/favicon.ico")
        FakeServer.latest.requests.append("/?" + urllib.parse.urlencode(answer))
    return go, seen


@pytest.fixture
def client_file(root):
    path = root.parent / "client.json"
    path.write_text(json.dumps(CLIENT))
    return path


def run(argv, kc, monkeypatch, *, http=None, go=None):
    monkeypatch.setattr(auth_cli, "SERVER", FakeServer)
    if http is not None:
        monkeypatch.setattr(auth_cli, "TRANSPORT", http)
    if go is not None:
        monkeypatch.setattr(auth_cli, "show_url", go)
    return cli.main(argv, keychain=kc)


def test_the_real_loopback_server_takes_the_redirect():
    """One real socket on 127.0.0.1 (skipped where local listening is not allowed, as in a sandbox)."""
    try:
        server = google_api._loopback_server()
    except PermissionError:
        pytest.skip("listening on 127.0.0.1 is not permitted here")
    port = server.server_address[1]

    def hit():
        try:
            DIRECT(f"http://127.0.0.1:{port}/favicon.ico", timeout=5)
        except urllib.error.HTTPError:
            pass  # 404: not the answer
        DIRECT(f"http://127.0.0.1:{port}/?state=s&code=c", timeout=5).read()
    t = threading.Thread(target=hit, daemon=True)
    t.start()
    try:
        assert google_api._wait(server, 10) == {"state": "s", "code": "c"}
    finally:
        server.server_close()
    assert server.server_address[0] == "127.0.0.1" and port > 0


def test_read_client_file_takes_a_desktop_client_and_refuses_a_web_one(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps(CLIENT))
    assert google_api.read_client_file(p) == {"client_id": "cid.apps.googleusercontent.com", "client_secret": "csecret"}
    p.write_text(json.dumps({"web": CLIENT["installed"]}))
    with pytest.raises(google_api.ApiError, match="Desktop"):
        google_api.read_client_file(p)


def test_consent_url_asks_offline_access_for_the_three_read_only_scopes():
    url = google_api.consent_url("cid", "http://127.0.0.1:5555", "st", "ch")
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    assert url.startswith(google_api.AUTH_URI)
    assert q["scope"][0].split() == list(google_api.SCOPES)
    assert (q["access_type"], q["prompt"], q["response_type"]) == (["offline"], ["consent"], ["code"])
    assert (q["code_challenge"], q["code_challenge_method"], q["state"]) == (["ch"], ["S256"], ["st"])
    assert q["redirect_uri"] == ["http://127.0.0.1:5555"]


def test_auth_google_stores_the_refresh_token_in_the_keychain(root, client_file, monkeypatch, capsys):
    kc = FakeKeychain()
    http = FakeHttp({("POST", google_api.TOKEN_URI): [GRANTED]})
    go, seen = browser(extra_first=True)
    code = run(["auth", "google", "--workspace", "fx", "--client-file", str(client_file), "--json"], kc, monkeypatch,
               http=http, go=go)
    assert code == 0
    assert json.loads(kc.items[SERVICE]) == {"client_id": "cid.apps.googleusercontent.com", "client_secret": "csecret",
                                             "refresh_token": "fresh-refresh", **CONSENT,
                                             "scopes": " ".join(google_api.SCOPES)}
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "ok" and out["service"] == "mseo.fx.google_oauth" and "fresh-refresh" not in str(out)
    form = urllib.parse.parse_qs(http.calls[0][3].decode())
    assert form["grant_type"] == ["authorization_code"] and form["code"] == ["the-code"]
    assert form["redirect_uri"] == seen["query"]["redirect_uri"]
    assert form["code_verifier"][0] and form["client_secret"] == ["csecret"]
    port = urllib.parse.urlparse(seen["query"]["redirect_uri"][0]).port
    assert seen["query"]["redirect_uri"][0] == f"http://127.0.0.1:{port}"


def test_auth_google_again_reuses_the_stored_client(root, monkeypatch):
    kc = FakeKeychain({SERVICE: {"client_id": "cid.apps.googleusercontent.com", "client_secret": "csecret",
                                 "refresh_token": "old"}})
    go, _ = browser()
    code = run(["auth", "google", "--workspace", "fx"], kc, monkeypatch,
               http=FakeHttp({("POST", google_api.TOKEN_URI): [GRANTED]}), go=go)
    assert code == 0 and json.loads(kc.items[SERVICE])["refresh_token"] == "fresh-refresh"


def test_no_client_file_and_no_stored_client_could_not_run(root, monkeypatch, capsys):
    code = run(["auth", "google", "--workspace", "fx"], FakeKeychain(), monkeypatch)
    assert code == 3 and "--client-file" in capsys.readouterr().err


def test_refused_consent_stores_nothing(root, client_file, monkeypatch, capsys):
    kc = FakeKeychain()
    go, _ = browser({"error": "access_denied"})
    code = run(["auth", "google", "--workspace", "fx", "--client-file", str(client_file)], kc, monkeypatch,
               http=FakeHttp({}), go=go)
    assert code == 1 and SERVICE not in kc.items
    assert "access_denied" in capsys.readouterr().out


def test_a_wrong_state_is_refused(root, client_file, monkeypatch):
    kc = FakeKeychain()

    def go(url):
        FakeServer.latest.requests.append("/?code=x&state=forged")
    code = run(["auth", "google", "--workspace", "fx", "--client-file", str(client_file)], kc, monkeypatch,
               http=FakeHttp({}), go=go)
    assert code == 1 and SERVICE not in kc.items


def test_a_missing_scope_or_refresh_token_stores_nothing(root, client_file, monkeypatch, capsys):
    kc = FakeKeychain()
    partial = (200, {"access_token": "a", "refresh_token": "r", "scope": google_api.SCOPES[0]})
    go, _ = browser()
    code = run(["auth", "google", "--workspace", "fx", "--client-file", str(client_file)], kc, monkeypatch,
               http=FakeHttp({("POST", google_api.TOKEN_URI): [partial]}), go=go)
    assert code == 1 and SERVICE not in kc.items and "analytics.readonly" in capsys.readouterr().out
    go, _ = browser()
    code = run(["auth", "google", "--workspace", "fx", "--client-file", str(client_file)], kc, monkeypatch,
               http=FakeHttp({("POST", google_api.TOKEN_URI): [(200, {"access_token": "a",
                                                                       "scope": " ".join(google_api.SCOPES)})]}),
               go=go)
    assert code == 1 and SERVICE not in kc.items


def test_dry_run_listens_for_nothing_and_writes_nothing(root, client_file, monkeypatch, capsys):
    kc = FakeKeychain()

    def never(url):
        raise AssertionError("a dry run opens no consent")
    code = run(["auth", "google", "--workspace", "fx", "--client-file", str(client_file), "--dry-run", "--json"], kc,
               monkeypatch, http=FakeHttp({}), go=never)
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["status"] == "dry_run" and out["scopes"] == list(google_api.SCOPES)
    assert not [c for c in kc.calls if c[0] == "set"]


# ---------------------------------------------------------------- mseo auth google-ads (adwords scope, no developer token)

ADS_GRANTED = (200, {"access_token": "a", "refresh_token": "ads-refresh", "expires_in": 3599,
                     "scope": " ".join(google_api.ADS_SCOPES), "token_type": "Bearer", "id_token": ID_TOKEN})
ADS_SERVICE = ("mseo.fx.google_ads_api", "fx")


def test_auth_google_ads_asks_only_for_the_adwords_scope_and_stores_the_ads_credential(root, client_file, monkeypatch,
                                                                                       capsys):
    go, seen = browser()
    kc = FakeKeychain()
    code = run(["auth", "google-ads", "--workspace", "fx", "--client-file", str(client_file), "--customer-id",
                "1000000001", "--json"], kc, monkeypatch, http=FakeHttp({("POST", google_api.TOKEN_URI): [ADS_GRANTED]}),
               go=go)
    assert code == 0
    assert seen["query"]["scope"] == [" ".join((*google_api.ADS_SCOPES, *google_api.IDENTITY_SCOPES))]
    stored = json.loads(kc.items[ADS_SERVICE])
    assert stored == {"client_id": "cid.apps.googleusercontent.com", "client_secret": "csecret",
                      "refresh_token": "ads-refresh", "customer_id": "1000000001", **CONSENT,
                      "scopes": " ".join(google_api.ADS_SCOPES)}
    out = capsys.readouterr()
    assert "ads-refresh" not in out.out + out.err and "csecret" not in out.out + out.err
    assert SERVICE not in kc.items  # the Search Console / GA4 credential is untouched


def test_auth_google_ads_keeps_the_manager_account(root, client_file, monkeypatch):
    go, _ = browser()
    kc = FakeKeychain()
    assert run(["auth", "google-ads", "--workspace", "fx", "--client-file", str(client_file), "--customer-id",
                "1000000001", "--login-customer-id", "2000000002"], kc, monkeypatch,
               http=FakeHttp({("POST", google_api.TOKEN_URI): [ADS_GRANTED]}), go=go) == 0
    assert json.loads(kc.items[ADS_SERVICE])["login_customer_id"] == "2000000002"


def test_auth_google_ads_refuses_a_bad_customer_id_before_any_consent(root, client_file, monkeypatch):
    def never(url):
        raise AssertionError("no consent for a bad id")
    kc = FakeKeychain()
    assert run(["auth", "google-ads", "--workspace", "fx", "--client-file", str(client_file), "--customer-id", "12345"],
               kc, monkeypatch, http=FakeHttp({}), go=never) == 3
    assert not kc.items


def test_auth_google_ads_again_reuses_the_stored_client_and_account_ids(root, monkeypatch):
    # renewing consent (for example to record who gave it) needs no client file or ids: the stored credential has them
    go, _ = browser()
    old = {"client_id": "stored.apps.googleusercontent.com", "client_secret": "stored-secret", "refresh_token": "old",
           "customer_id": "1000000001", "login_customer_id": "2000000002"}
    kc = FakeKeychain({ADS_SERVICE: old})
    assert run(["auth", "google-ads", "--workspace", "fx"], kc, monkeypatch,
               http=FakeHttp({("POST", google_api.TOKEN_URI): [ADS_GRANTED]}), go=go) == 0
    stored = json.loads(kc.items[ADS_SERVICE])
    assert (stored["client_id"], stored["client_secret"]) == (old["client_id"], old["client_secret"])
    assert (stored["customer_id"], stored["login_customer_id"]) == ("1000000001", "2000000002")
    assert stored["refresh_token"] == "ads-refresh" and stored["consent_email"] == CONSENT["consent_email"]


def test_auth_google_ads_without_a_stored_credential_still_needs_the_client_and_id(root, monkeypatch):
    def never(url):
        raise AssertionError("no consent without a client")
    kc = FakeKeychain()
    assert run(["auth", "google-ads", "--workspace", "fx"], kc, monkeypatch, http=FakeHttp({}), go=never) == 3
    assert not kc.items


def test_auth_google_ads_without_the_adwords_scope_stores_nothing(root, client_file, monkeypatch):
    go, _ = browser()
    kc = FakeKeychain()
    assert run(["auth", "google-ads", "--workspace", "fx", "--client-file", str(client_file), "--customer-id",
                "1000000001"], kc, monkeypatch, http=FakeHttp({("POST", google_api.TOKEN_URI): [GRANTED]}), go=go) == 1
    assert not kc.items


# ---------------------------------------------------------------- mseo auth google-business (business.manage scope)

GBP_GRANTED = (200, {"access_token": "a", "refresh_token": "gbp-refresh", "expires_in": 3599,
                     "scope": " ".join(google_api.BUSINESS_SCOPES), "token_type": "Bearer", "id_token": ID_TOKEN})
GBP_SERVICE = ("mseo.fx.google_business_api", "fx")


def test_auth_google_business_asks_only_for_business_manage_and_stores_its_credential(root, client_file, monkeypatch,
                                                                                      capsys):
    go, seen = browser()
    kc = FakeKeychain()
    code = run(["auth", "google-business", "--workspace", "fx", "--client-file", str(client_file), "--json"], kc,
               monkeypatch, http=FakeHttp({("POST", google_api.TOKEN_URI): [GBP_GRANTED]}), go=go)
    assert code == 0
    assert seen["query"]["scope"] == ["https://www.googleapis.com/auth/business.manage openid email"]
    assert json.loads(kc.items[GBP_SERVICE]) == {"client_id": "cid.apps.googleusercontent.com",
                                                 "client_secret": "csecret", "refresh_token": "gbp-refresh", **CONSENT,
                                                 "scopes": " ".join(google_api.BUSINESS_SCOPES)}
    out = capsys.readouterr()
    assert "gbp-refresh" not in out.out + out.err and "csecret" not in out.out + out.err


def test_auth_google_business_reuses_the_ads_client_when_no_file_is_given(root, monkeypatch):
    go, _ = browser()
    ads = {"client_id": "ads-cid", "client_secret": "ads-cs", "refresh_token": "r", "customer_id": "1000000001"}
    kc = FakeKeychain({ADS_SERVICE: ads})
    assert run(["auth", "google-business", "--workspace", "fx"], kc, monkeypatch,
               http=FakeHttp({("POST", google_api.TOKEN_URI): [GBP_GRANTED]}), go=go) == 0
    stored = json.loads(kc.items[GBP_SERVICE])
    assert (stored["client_id"], stored["refresh_token"]) == ("ads-cid", "gbp-refresh")
    assert json.loads(kc.items[ADS_SERVICE]) == ads  # the Ads credential is untouched


def test_auth_google_business_without_a_client_could_not_run(root, monkeypatch, capsys):
    assert run(["auth", "google-business", "--workspace", "fx"], FakeKeychain(), monkeypatch, http=FakeHttp({})) == 3
    assert "--client-file" in capsys.readouterr().err


def test_auth_google_business_without_the_scope_stores_nothing(root, client_file, monkeypatch):
    go, _ = browser()
    kc = FakeKeychain()
    assert run(["auth", "google-business", "--workspace", "fx", "--client-file", str(client_file)], kc, monkeypatch,
               http=FakeHttp({("POST", google_api.TOKEN_URI): [GRANTED]}), go=go) == 1
    assert not kc.items


def test_auth_google_reuses_the_business_profile_client_when_no_file_is_given(root, monkeypatch):
    """Live 2026-11-24: a workspace's Business Profile credential already held the project's Desktop client, and `mseo auth
    google` still asked for a client file the console no longer lets anyone download again."""
    go, _ = browser()
    gbp = {"client_id": "gbp-cid", "client_secret": "gbp-cs", "refresh_token": "r"}
    kc = FakeKeychain({GBP_SERVICE: gbp})
    assert run(["auth", "google", "--workspace", "fx"], kc, monkeypatch,
               http=FakeHttp({("POST", google_api.TOKEN_URI): [GRANTED]}), go=go) == 0
    stored = json.loads(kc.items[SERVICE])
    assert (stored["client_id"], stored["refresh_token"]) == ("gbp-cid", "fresh-refresh")
    assert json.loads(kc.items[GBP_SERVICE]) == gbp  # the Business Profile credential is untouched
