"""Identity through the API (design §4): every `mseo auth` consent asks for `openid email`, reads the consenting
account from the ID token and stores it with the granted scopes; a consent by any other account than the expected
one is refused. `mseo auth status` shows what each credential holds without a network call."""

import json
import urllib.parse

import pytest

from mseo import auth_cli, cli, google_api
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_FAIL, EXIT_OK
from tests.conftest import FX, edit_config
from tests.fakes import FakeKeychain
from tests.test_auth_google import FakeServer, browser, client_file, run  # noqa: F401 - client_file: fixture
from tests.test_google_api import FakeHttp, fake_id_token

EXPECTED = FX["identity"]["email"]
OTHER = "someone-else@agency.example"
OVERRIDE = "operator@agency.example"
SERVICES = {c: (f"mseo.fx.{c}", "fx") for c in ("google_oauth", "google_ads_api", "google_business_api")}


def granted(scopes, email=EXPECTED, *, refresh="fresh-refresh"):
    """The token endpoint's answer to the code exchange: Google reports `email` back as userinfo.email."""
    return (200, {"access_token": "a", "refresh_token": refresh, "expires_in": 3599, "token_type": "Bearer",
                  "scope": " ".join(("openid", "https://www.googleapis.com/auth/userinfo.email", *scopes)),
                  "id_token": fake_id_token(email)})


def token_http(answer):
    return FakeHttp({("POST", google_api.TOKEN_URI): [answer]})


def override(root, source, email=OVERRIDE):
    edit_config(root, "fx", lambda c: c["accounts"][source].update(identity_override={
        "email": email, "chrome_profile": "mseo-operator", "allow_shared": True, "temporary": True,
        "until": "2026-12-31"}))


AUTHS = [
    (["auth", "google"], "google_oauth", google_api.SCOPES),
    (["auth", "google-ads", "--customer-id", "1000000001"], "google_ads_api", google_api.ADS_SCOPES),
    (["auth", "google-business"], "google_business_api", google_api.BUSINESS_SCOPES),
]


def argv(base, client_file, *extra):
    return [*base, "--workspace", "fx", "--client-file", str(client_file), *extra]


# ---------------------------------------------------------------- authorize(): the ID token and the scopes

def test_authorize_asks_for_openid_email_and_returns_the_consent_email_and_scopes():
    go, seen = browser()
    answer = granted(google_api.ADS_SCOPES)
    cred = google_api.authorize({"client_id": "cid", "client_secret": "cs"}, show_url=go, transport=token_http(answer),
                                server_factory=FakeServer, scopes=google_api.ADS_SCOPES)
    assert seen["query"]["scope"][0].split() == [*google_api.ADS_SCOPES, "openid", "email"]
    assert cred == {"client_id": "cid", "client_secret": "cs", "refresh_token": "fresh-refresh",
                    "consent_email": EXPECTED, "scopes": answer[1]["scope"]}


def test_the_granted_scope_check_ignores_the_identity_scopes():
    """Google answers `email` as userinfo.email, so a strict check would refuse every consent."""
    go, _ = browser()
    answer = (200, {**granted(google_api.SCOPES)[1], "scope": " ".join(google_api.SCOPES)})  # no openid, no email
    cred = google_api.authorize({"client_id": "cid", "client_secret": "cs"}, show_url=go, transport=token_http(answer),
                                server_factory=FakeServer)
    assert cred["consent_email"] == EXPECTED and cred["scopes"] == " ".join(google_api.SCOPES)


def test_a_code_exchange_without_an_id_token_stores_nothing(root, client_file, monkeypatch, capsys):
    go, _ = browser()
    answer = (200, {k: v for k, v in granted(google_api.SCOPES)[1].items() if k != "id_token"})
    kc = FakeKeychain()
    assert run(argv(["auth", "google"], client_file), kc, monkeypatch, http=token_http(answer), go=go) == EXIT_FAIL
    assert not kc.items and "ID token" in capsys.readouterr().out


# ---------------------------------------------------------------- what is stored

@pytest.mark.parametrize("base, credential, scopes", AUTHS)
def test_each_auth_stores_the_consent_email_and_the_granted_scopes(root, client_file, monkeypatch, capsys, base,
                                                                  credential, scopes):
    go, _ = browser()
    kc = FakeKeychain()
    answer = granted(scopes)
    assert run(argv(base, client_file, "--json"), kc, monkeypatch, http=token_http(answer), go=go) == EXIT_OK
    stored = json.loads(kc.items[SERVICES[credential]])
    assert stored["consent_email"] == EXPECTED and stored["scopes"] == answer[1]["scope"]
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "ok" and out["consent_email"] == EXPECTED and out["expected_email"] == EXPECTED


def test_the_email_is_compared_without_case(root, client_file, monkeypatch):
    go, _ = browser()
    kc = FakeKeychain()
    assert run(argv(["auth", "google"], client_file), kc, monkeypatch,
               http=token_http(granted(google_api.SCOPES, EXPECTED.upper())), go=go) == EXIT_OK


def test_a_look_alike_email_is_refused_not_casefolded(root, client_file, monkeypatch, capsys):
    """Review 2026-11-26 Low: casefold() matched the Kelvin sign (U+212A) to an ASCII k."""
    override(root, "google_ads", "kate@agency.example")
    go, _ = browser()
    kc = FakeKeychain()
    look_alike = "\u212aate@agency.example"
    assert look_alike.casefold() == "kate@agency.example"
    assert run(argv(AUTHS[1][0], client_file), kc, monkeypatch,
               http=token_http(granted(google_api.ADS_SCOPES, look_alike)), go=go) == EXIT_FAIL
    assert not kc.items


def test_same_email_compares_ascii_lower_after_strip_and_refuses_non_ascii():
    assert auth_cli.same_email("  Kate@Agency.Example ", "kate@agency.example")
    assert not auth_cli.same_email("\u212aate@agency.example", "kate@agency.example")
    assert not auth_cli.same_email("k\u00e4te@agency.example", "k\u00e4te@agency.example")  # non-ASCII never matches
    assert not auth_cli.same_email("kate@agency.example", "\u212aate@agency.example")


# ---------------------------------------------------------------- a consent by another account is refused

@pytest.mark.parametrize("base, credential, scopes", AUTHS)
def test_a_consent_by_another_account_is_refused_and_names_both_emails(root, client_file, monkeypatch, capsys, base,
                                                                      credential, scopes):
    go, _ = browser()
    old = {"client_id": "cid", "client_secret": "cs", "refresh_token": "old", "customer_id": "1000000001"}
    kc = FakeKeychain({SERVICES[credential]: old})
    code = run(argv(base, client_file), kc, monkeypatch, http=token_http(granted(scopes, OTHER)), go=go)
    assert code == EXIT_FAIL
    assert json.loads(kc.items[SERVICES[credential]]) == old  # the stored credential is untouched
    text = capsys.readouterr().out
    assert OTHER in text and EXPECTED in text and "identity_override" in text and "fresh-refresh" not in text


def test_a_refusal_in_json_says_identity_mismatch(root, client_file, monkeypatch, capsys):
    go, _ = browser()
    assert run(argv(["auth", "google"], client_file, "--json"), FakeKeychain(), monkeypatch,
               http=token_http(granted(google_api.SCOPES, OTHER)), go=go) == EXIT_FAIL
    out = json.loads(capsys.readouterr().out)
    assert (out["status"], out["consent_email"], out["expected_email"]) == ("identity_mismatch", OTHER, EXPECTED)


def test_an_identity_override_is_the_expected_email(root, client_file, monkeypatch):
    override(root, "google_ads")
    go, _ = browser()
    kc = FakeKeychain()
    assert run(argv(AUTHS[1][0], client_file), kc, monkeypatch,
               http=token_http(granted(google_api.ADS_SCOPES, OVERRIDE)), go=go) == EXIT_OK
    assert json.loads(kc.items[SERVICES["google_ads_api"]])["consent_email"] == OVERRIDE
    go, _ = browser()
    assert run(argv(AUTHS[1][0], client_file), FakeKeychain(), monkeypatch,
               http=token_http(granted(google_api.ADS_SCOPES, EXPECTED)), go=go) == EXIT_FAIL


def test_a_mismatch_under_an_override_names_the_override_field(root, client_file, monkeypatch, capsys):
    override(root, "business_profile")
    go, _ = browser()
    assert run(argv(AUTHS[2][0], client_file), FakeKeychain(), monkeypatch,
               http=token_http(granted(google_api.BUSINESS_SCOPES, EXPECTED)), go=go) == EXIT_FAIL
    assert "accounts.business_profile.identity_override.email" in capsys.readouterr().out


# ---------------------------------------------------------------- the shared GA4 and Search Console credential

def test_the_shared_credential_takes_one_override_when_both_sources_set_it(root, client_file, monkeypatch):
    override(root, "ga4")
    override(root, "search_console")
    go, _ = browser()
    kc = FakeKeychain()
    assert run(argv(["auth", "google"], client_file), kc, monkeypatch,
               http=token_http(granted(google_api.SCOPES, OVERRIDE)), go=go) == EXIT_OK


def test_the_shared_credential_refuses_sources_that_expect_different_emails(root, client_file, monkeypatch, capsys):
    override(root, "ga4")

    def never(url):
        raise AssertionError("no consent while the sources disagree on the account")
    kc = FakeKeychain()
    assert run(argv(["auth", "google"], client_file), kc, monkeypatch, http=FakeHttp({}), go=never) == EXIT_FAIL
    assert not kc.items
    text = capsys.readouterr().out
    assert OVERRIDE in text and EXPECTED in text and "ga4" in text and "search_console" in text
    assert "identity_override" in text


def test_a_disabled_source_does_not_count_for_the_shared_credential(root, client_file, monkeypatch):
    override(root, "ga4")
    edit_config(root, "fx", lambda c: c["accounts"]["search_console"].update(enabled=False))
    go, _ = browser()
    assert run(argv(["auth", "google"], client_file), FakeKeychain(), monkeypatch,
               http=token_http(granted(google_api.SCOPES, OVERRIDE)), go=go) == EXIT_OK


@pytest.mark.parametrize("source", ["ga4", "search_console"])
def test_a_browser_only_source_does_not_count_for_the_shared_credential(root, client_file, monkeypatch, source):
    """Review 2026-11-26 Low: a source with `api: false` never signs in with the credential, so its browser-only
    identity_override must not block `mseo auth google` for the other source."""
    override(root, source)
    edit_config(root, "fx", lambda c: c["accounts"][source].update(api=False, adapter="browser"))
    from mseo import workspace

    ws = workspace.open("fx", keychain=FakeKeychain())
    assert auth_cli.expected_email(ws, "google_oauth") == (EXPECTED, "identity.email")
    go, _ = browser()
    assert run(argv(["auth", "google"], client_file), FakeKeychain(), monkeypatch,
               http=token_http(granted(google_api.SCOPES, EXPECTED)), go=go) == EXIT_OK


def test_a_browser_only_ads_override_does_not_change_the_ads_consent(root):
    from mseo import workspace

    override(root, "google_ads")
    edit_config(root, "fx", lambda c: c["accounts"]["google_ads"].update(api=False, adapter="browser"))
    ws = workspace.open("fx", keychain=FakeKeychain())
    assert auth_cli.expected_email(ws, "google_ads_api") == (EXPECTED, "identity.email")


def test_the_dry_run_shows_the_expected_email_and_the_conflict(root, client_file, monkeypatch, capsys):
    assert run(argv(["auth", "google"], client_file, "--dry-run", "--json"), FakeKeychain(), monkeypatch,
               http=FakeHttp({})) == EXIT_OK
    assert json.loads(capsys.readouterr().out)["expected_email"] == EXPECTED
    override(root, "search_console")
    assert run(argv(["auth", "google"], client_file, "--dry-run"), FakeKeychain(), monkeypatch,
               http=FakeHttp({})) == EXIT_FAIL


def test_expected_email_helper(root):
    from mseo import workspace

    ws = workspace.open("fx", keychain=FakeKeychain())
    assert auth_cli.expected_email(ws, "google_oauth") == (EXPECTED, "identity.email")
    override(root, "google_ads")
    ws = workspace.open("fx", keychain=FakeKeychain())
    assert auth_cli.expected_email(ws, "google_ads_api") == (OVERRIDE, "accounts.google_ads.identity_override.email")
    override(root, "ga4")
    ws = workspace.open("fx", keychain=FakeKeychain())
    with pytest.raises(auth_cli.IdentityConflict):
        auth_cli.expected_email(ws, "google_oauth")


# ---------------------------------------------------------------- mseo auth status

def status(kc, *extra):
    return cli.main(["auth", "status", "--workspace", "fx", *extra], keychain=kc)


def stored_items():
    return {SERVICES["google_oauth"]: {"client_id": "c", "client_secret": "s", "refresh_token": "secret-refresh",
                                       "consent_email": EXPECTED, "scopes": "openid email analytics.readonly"},
            SERVICES["google_ads_api"]: {"client_id": "c", "client_secret": "s", "refresh_token": "secret-refresh",
                                         "customer_id": "1000000001"}}


def test_auth_status_lists_each_credential_and_its_consent_email(root, capsys):
    kc = FakeKeychain(stored_items())
    assert status(kc) == EXIT_OK
    lines = capsys.readouterr().out.splitlines()
    oauth = next(x for x in lines if "mseo.fx.google_oauth" in x)
    ads = next(x for x in lines if "mseo.fx.google_ads_api" in x)
    gbp = next(x for x in lines if "mseo.fx.google_business_api" in x)
    assert EXPECTED in oauth and "analytics.readonly" in oauth
    assert "not recorded" in ads
    assert "not stored" in gbp
    assert "secret-refresh" not in "\n".join(lines)


def test_auth_status_json(root, capsys):
    kc = FakeKeychain(stored_items())
    assert status(kc, "--json") == EXIT_OK
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "ok" and out["workspace"] == "fx"
    by = {c["credential"]: c for c in out["credentials"]}
    assert set(by) == {"google_oauth", "google_ads_api", "google_business_api"}
    assert by["google_oauth"] == {"credential": "google_oauth", "service": "mseo.fx.google_oauth", "stored": True,
                                  "sources": ["ga4", "search_console"], "consent_email": EXPECTED,
                                  "scopes": ["openid", "email", "analytics.readonly"]}
    assert (by["google_ads_api"]["stored"], by["google_ads_api"]["consent_email"], by["google_ads_api"]["scopes"]) == (
        True, None, [])
    assert (by["google_business_api"]["stored"], by["google_business_api"]["consent_email"]) == (False, None)
    assert "secret-refresh" not in json.dumps(out)


def test_auth_status_makes_no_network_call_and_writes_nothing(root, monkeypatch):
    def no_network(*a, **k):
        raise AssertionError("auth status must not call Google")
    monkeypatch.setattr(google_api, "urllib_transport", no_network)
    monkeypatch.setattr(auth_cli, "TRANSPORT", no_network)
    kc = FakeKeychain(stored_items())
    assert status(kc) == EXIT_OK
    assert not [c for c in kc.calls if c[0] == "set"]


def test_auth_status_for_a_workspace_that_cannot_be_opened_could_not_run(root, capsys):
    assert cli.main(["auth", "status", "--workspace", "nope"], keychain=FakeKeychain()) == EXIT_COULD_NOT_RUN


def test_auth_status_needs_a_workspace(root):
    assert cli.main(["auth", "status"], keychain=FakeKeychain()) == EXIT_COULD_NOT_RUN


def test_consent_url_still_takes_the_scopes_it_is_given():
    url = google_api.consent_url("cid", "http://127.0.0.1:1", "st", "ch", google_api.ADS_SCOPES)
    assert urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["scope"] == [" ".join(google_api.ADS_SCOPES)]
