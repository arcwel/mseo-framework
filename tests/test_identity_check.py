"""M2 step 8: mseo identity check, the page listers, allow_shared and the doctor rows (D1, The agent identity)."""

import datetime as dt
import json

import pytest

from mseo import doctor, identity, seal, workspace
from mseo.browser import extract
from mseo.run import record
from tests.conftest import FX, FY, browser_only, edit_config
from tests.fake_agent import (
    ACCOUNT_PAGE,
    SIGNED_OUT_PAGE,
    FakeRunner,
    ads_list,
    ga4_list,
    sc_list,
)
from tests.fakes import FakeKeychain

NOW = dt.datetime(2026, 11, 9, 14, 0, tzinfo=dt.UTC)
EMAIL = FX["identity"]["email"]
SC, GA4, ADS = FX["accounts"]["search_console"]["id"], FX["accounts"]["ga4"]["id"], FX["accounts"]["google_ads"]["id"]
OTHER_ADS = FY["accounts"]["google_ads"]["id"]  # another workspace's account: what a mixed-up identity would see


def browser_sign_in(cfg):
    """Search Console, GA4 and Google Ads on the browser (what this file checks); Business Profile and OpenSEO stay on
    the API, as the fixture ships them."""
    browser_only(cfg)
    bp = cfg["accounts"]["business_profile"]
    bp.update(adapter="api", api=True)
    return cfg


@pytest.fixture
def ws(dormant_browser, root, tmp_path):
    edit_config(root, "fx", browser_sign_in)
    state = tmp_path / "Local State"
    state.write_text(json.dumps({"profile": {"info_cache": {"Profile 3": {"name": "mseo-fx"}}}}))
    w = workspace.open("fx", keychain=FakeKeychain())
    seal.seal(w, live_test=lambda *_: {"status": "pass", "rows": []},
              pull_test=lambda *_: {"status": "pass", "rows": []}, sync=None, chrome_state=state)
    return w


def pages(sc=(SC,), ga4_props=(("Shop site", GA4),), ads=(("Shop", ADS),), email=EMAIL, account=None):
    return {"snapshot-account.txt": account or ACCOUNT_PAGE.format(name="Agent", email=email),
            "snapshot-search_console-list.txt": sc_list(*sc),
            "snapshot-ga4-list.txt": ga4_list([("Shop", "100200300")], list(ga4_props)),
            "snapshot-google_ads-list.txt": ads_list(email, *ads)}


class Seq:
    """One FakeRunner per agent run, in order (sign-in first, then the listers)."""

    def __init__(self, files):
        self.files = files
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        return FakeRunner(self.files)(argv, **kw)


def check(ws, files, **kw):
    return identity.identity_check(ws, runner=Seq(files), now=NOW, **kw)


# ------------------------------------------------------------------ extractors

def test_sc_lister_reads_options_and_skips_add_property():
    assert extract.sc_properties(sc_list("sc-domain:a.test", "https://b.test/")) == (["sc-domain:a.test", "https://b.test/"], None)


def test_ga4_lister_reads_account_and_property_numbers():
    text = ga4_list([("A", "111111111"), ("B", "222222222")], [("site", "333333333")])
    assert extract.ga4_ids(text) == ({"accounts": ["111111111", "222222222"], "properties": ["333333333"]}, None)


def test_ads_lister_reads_customer_ids():
    assert extract.ads_customer_ids(ads_list(EMAIL, ("A", ADS), ("B", OTHER_ADS))) == ([ADS, OTHER_ADS], None)


@pytest.mark.parametrize("fn", [extract.sc_properties, extract.ga4_ids, extract.ads_customer_ids])
def test_listers_refuse_an_unknown_page(fn):
    assert fn("Title: Something\nURL: https://example.test/\n---\nnothing")[1] == "layout_changed"


def test_ads_lister_reports_a_signed_out_page():
    assert extract.ads_customer_ids(SIGNED_OUT_PAGE)[1] == "signed_out"


# ------------------------------------------------------------------ results

def test_all_ok(ws):
    out = check(ws, pages())
    assert out["status"] == "ok" and out["not_pulled"] == []
    assert out["results"] == {"google_ads": "ok", "ga4": "ok", "search_console": "ok", "open_seo": "api",
                              "business_profile": "api"}
    rec = record.load(ws.path("data", "runs", out["run_id"], "record.json"))
    assert rec["source"] == "identity_check" and rec["status"] == "ok" and rec["identity_shared"] is False
    assert {c["check"] for c in rec["checks"]} == {"google_ads", "ga4", "search_console", "open_seo", "business_profile"}
    assert sorted(f["path"] for f in rec["files"]) == ["snapshot-ga4-list.txt", "snapshot-google_ads-list.txt",
                                                       "snapshot-search_console-list.txt"]
    assert not any(ws.path("data", "inbox").iterdir())


def test_a_foreign_property_refuses_and_drops_that_snapshot(ws):
    out = check(ws, pages(sc=(SC, "sc-domain:other-customer.test")))
    assert out["status"] == "refused" and out["results"]["search_console"] == "foreign"
    assert out["classes"]["search_console"] == "identity_mismatch" and "search_console" in out["not_pulled"]
    rec = record.load(ws.path("data", "runs", out["run_id"], "record.json"))
    assert rec["status"] == "wrong_account" and rec["files"] == [] and rec["failure_class"] == "identity_mismatch"
    assert "other-customer" not in json.dumps(rec)  # foreign IDs are counted, never stored
    assert not any(ws.path("data", "inbox").iterdir())


def test_missing_expected_account(ws):
    out = check(ws, pages(ads=(("Other", OTHER_ADS),)))
    assert out["results"]["google_ads"] in ("no_access", "foreign")
    out = check(ws, pages(ads=()))
    assert out["results"]["google_ads"] == "no_access" and out["status"] == "ok"
    assert out["classes"]["google_ads"] == "no_access" and out["not_pulled"] == ["google_ads"]
    assert out["classes"]["ga4"] is None and out["classes"]["search_console"] is None
    rec = record.load(ws.path("data", "runs", out["run_id"], "record.json"))
    assert rec["status"] == "ok" and rec["error"] is None and "failure_class" not in rec  # a missing grant alone


def test_ga4_compares_properties(ws):
    out = check(ws, pages(ga4_props=(("Shop site", GA4), ("Other site", "555666777"))))
    assert out["results"]["ga4"] == "foreign"


def test_wrong_sign_in_stops_before_listing(ws):
    runner = Seq(pages(email="operator@agency.example"))
    out = identity.identity_check(ws, runner=runner, now=NOW)
    assert out["status"] == "refused" and out["sign_in"] == "wrong_account"
    assert out["results"] == {"google_ads": "wrong_account", "ga4": "wrong_account", "search_console": "wrong_account",
                              "open_seo": "api", "business_profile": "api"}
    assert out["classes"] == {"google_ads": "identity_mismatch", "ga4": "identity_mismatch",
                              "search_console": "identity_mismatch", "open_seo": None,
                              "business_profile": None}
    assert sorted(out["not_pulled"]) == ["ga4", "google_ads", "search_console"]
    assert len(runner.calls) == 1


def test_signed_out_is_auth_failed(ws):
    out = check(ws, pages(account=SIGNED_OUT_PAGE))
    assert out["sign_in"] == "auth_failed" and out["status"] == "failed"
    assert out["classes"]["ga4"] == "login_expired" and "open_seo" not in out["not_pulled"]
    rec = record.load(ws.path("data", "runs", out["run_id"], "record.json"))
    assert rec["status"] == "auth_failed" and rec["failure_class"] == "login_expired"


def test_an_unknown_sign_in_status_blocks_the_identity(ws):
    out = check(ws, {})  # the sign-in agent saved no account page
    assert out["sign_in"] == "error" and out["status"] == "failed"
    assert {out["classes"][s] for s in ("ga4", "google_ads", "search_console")} == \
        {"identity_unconfirmed"}


def test_a_lister_that_fails_attestation_is_identity_unconfirmed(ws):
    files = pages()
    calls = [{"name": "mcp__claude-in-chrome__get_page_text", "input": {}, "text": "nothing like the list"}]
    runner = Seq(files)

    def lying(argv, **kw):  # the sign-in is honest; every lister's saved file differs from what the tool read
        runner.calls.append(argv)
        honest = len(runner.calls) == 1
        return FakeRunner(files, calls=None if honest else calls)(argv, **kw)

    out = identity.identity_check(ws, runner=lying, now=NOW)
    assert out["results"]["ga4"] == "unverified_account" and out["classes"]["ga4"] == "identity_unconfirmed"
    assert out["status"] == "failed"


def test_an_agent_off_the_subscription_blocks_every_identity(ws):
    out = identity.identity_check(ws, runner=lambda argv, **kw: FakeRunner(pages(), api_key_source="x")(argv, **kw),
                                  now=NOW)
    assert out["sign_in"] == "agent_auth" and out["status"] == "failed"
    assert {c for s, c in out["classes"].items() if s not in ("open_seo", "business_profile")} == {"agent_login"}
    rec = record.load(ws.path("data", "runs", out["run_id"], "record.json"))
    assert rec["status"] == "auth_failed" and rec["failure_class"] == "agent_login"


def test_groups_leave_out_api_sources(ws):
    assert identity.groups(ws, ws.enabled_sources()) == {
        EMAIL: ["ga4", "google_ads", "search_console"]}


def test_allow_shared_proceeds_and_marks_shared(ws):
    path = ws.path("customer.json")
    cfg = json.loads(path.read_text())
    cfg["identity"]["allow_shared"] = True
    path.write_text(json.dumps(cfg))
    w = workspace.open("fx", keychain=FakeKeychain())
    out = identity.identity_check(w, runner=Seq(pages(sc=(SC, "sc-domain:other.test"))), now=NOW, require_seal=False)
    assert out["status"] == "shared" and out["results"]["search_console"] == "foreign"
    rec = record.load(w.path("data", "runs", out["run_id"], "record.json"))
    assert rec["identity_shared"] is True and rec["status"] == "ok"


def test_source_without_a_lister_is_unchecked(ws):
    path = ws.path("customer.json")
    cfg = json.loads(path.read_text())
    cfg["accounts"]["open_seo"].pop("check", None)
    path.write_text(json.dumps(cfg))
    w = workspace.open("fx", keychain=FakeKeychain())
    out = identity.identity_check(w, runner=Seq(pages()), now=NOW, require_seal=False)
    assert out["results"]["open_seo"] == "api" and out["status"] == "ok"  # an API source has no identity to check
    assert out["classes"]["open_seo"] is None and out["not_pulled"] == []
    cfg["accounts"]["open_seo"]["check"] = "manual"
    path.write_text(json.dumps(cfg))
    w = workspace.open("fx", keychain=FakeKeychain())
    out = identity.identity_check(w, runner=Seq(pages()), now=NOW, require_seal=False)
    assert out["results"]["open_seo"] == "api" and out["status"] == "ok"


def test_source_filter(ws):
    runner = Seq(pages())
    out = identity.identity_check(ws, sources=["ga4"], runner=runner, now=NOW)
    assert out["results"] == {"ga4": "ok"}


def test_prompts_name_the_identity_and_no_customer_text(ws):
    from mseo.browser import run as browser_run

    for name in ("list_search_console", "list_ga4", "list_google_ads"):
        raw = (browser_run.PROMPTS / f"{name}.md").read_text()
        assert "{email}" in raw and EMAIL not in raw and ADS not in raw


# ------------------------------------------------------------------ CLI and doctor

def test_cli_exit_codes(ws, monkeypatch):
    from mseo import cli

    monkeypatch.setattr(identity, "DEFAULT_RUNNER", Seq(pages()))
    assert cli.main(["identity", "check", "--workspace", "fx", "--json"], keychain=FakeKeychain()) == 0
    monkeypatch.setattr(identity, "DEFAULT_RUNNER", Seq(pages(sc=(SC, "sc-domain:x.test"))))
    assert cli.main(["identity", "check", "--workspace", "fx", "--json"], keychain=FakeKeychain()) == 1


def test_doctor_flags_unchecked_sources_and_overrides(ws, tmp_path):
    path = ws.path("customer.json")
    cfg = json.loads(path.read_text())
    cfg["accounts"]["open_seo"].pop("check", None)
    cfg["accounts"]["google_ads"]["identity_override"] = {
        "email": "operator@agency.example", "chrome_profile": "Default", "allow_shared": True, "temporary": True,
        "until": "grant lands"}
    path.write_text(json.dumps(cfg))
    w = workspace.open("fx", keychain=FakeKeychain())
    rows = {c["check"]: c for c in doctor.run(w, chrome_state=tmp_path / "none").checks}
    assert rows["open_seo identity check"]["ok"] is True  # OpenSEO signs in through no browser
    assert rows["open_seo identity check"]["detail"] == "no browser identity"
    assert rows["google_ads identity override"]["ok"] is True
    assert "temporary" in rows["google_ads identity override"]["detail"]
    assert rows["ga4 identity check"]["ok"] is True


# ------------------------------------------------- launchd run 2026-11-15: one agent slip blocked four sources

TWO_TABS = [{"name": "mcp__claude-in-chrome__tabs_create_mcp", "input": {}, "text": "t"}] * 2


def test_an_unverified_sign_in_is_tried_once_more(ws):
    files, runner = pages(), Seq(pages())

    def slip_then_honest(argv, **kw):
        runner.calls.append(argv)
        return FakeRunner(files, calls=TWO_TABS if len(runner.calls) == 1 else None)(argv, **kw)

    out = identity.identity_check(ws, runner=slip_then_honest, now=NOW)
    assert out["sign_in"] == "ok" and out["status"] == "ok"


def test_a_second_unverified_sign_in_still_blocks(ws):
    out = identity.identity_check(ws, runner=lambda argv, **kw: FakeRunner(pages(), calls=TWO_TABS)(argv, **kw),
                                  now=NOW)
    assert out["sign_in"] == "unverified_account" and out["status"] == "failed"
    assert "tab trail: tabs_create_mcp, tabs_create_mcp" in out["details"]["ga4"]


def test_a_wrong_account_is_not_retried(ws):
    runner = Seq(pages(email="operator@agency.example"))
    identity.identity_check(ws, runner=runner, now=NOW)
    assert len(runner.calls) == 1


def test_an_off_site_sign_in_is_not_retried(ws):
    off = [{"name": "mcp__claude-in-chrome__navigate", "input": {"url": "https://evil.example/"}, "text": None}]
    runner = Seq(pages())

    def offsite(argv, **kw):
        runner.calls.append(argv)
        return FakeRunner(pages(), calls=off)(argv, **kw)

    out = identity.identity_check(ws, runner=offsite, now=NOW)
    assert out["sign_in"] == "unverified_account" and len(runner.calls) == 1


def test_a_pull_s_own_sign_in_check_is_tried_once_more_after_a_slip(ws):
    """Live 2026-11-16 (first customer, W46): the Business Profile pull's sign-in check opened a tab and navigated without its
    tabId; the identity check retried such slips, the pulls' own sign-in check did not."""
    files, runner = pages(), Seq(pages())

    def slip_then_honest(argv, **kw):
        runner.calls.append(argv)
        return FakeRunner(files, calls=TWO_TABS if len(runner.calls) == 1 else None)(argv, **kw)

    out = identity.sign_in_check(ws, "ga4", period={"start": "2026-11-09", "end": "2026-11-15", "tz": "America/Los_Angeles"},
                                 runner=slip_then_honest, now=NOW)
    assert out["status"] == "ok" and len(runner.calls) == 2


def test_the_sign_in_prompt_tells_the_agent_to_name_its_tab_on_every_call():
    from mseo.browser import run as browser_run

    assert "tabId" in (browser_run.PROMPTS / "sign_in.md").read_text(encoding="utf-8")
