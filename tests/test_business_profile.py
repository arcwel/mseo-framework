"""M2 step 10 (build plan A2): the Business Profile location list.

The live page shape was recorded on 2026-11-11 (read-only, as a Manager identity): `real_row` mirrors it with
synthetic values. The older `row` fixtures are the pre-recon guess, still accepted by the extractor.
"""

import datetime as dt
import json

import pytest

from mseo import identity, workspace
from mseo.adapters import business_profile
from mseo.browser import extract
from tests.conftest import FX, FY, browser_only, edit_config
from tests.fake_agent import ACCOUNT_PAGE, SIGNED_OUT_PAGE, FakeRunner
from tests.fakes import FakeKeychain
from tests.test_export_pull import W44

LOC = FX["accounts"]["business_profile"]["id"]
OTHER = "9000800070006000500"
NOW = dt.datetime(2026, 11, 9, 14, 0, tzinfo=dt.timezone.utc)
SIGN_IN = {"snapshot-account.txt": ACCOUNT_PAGE.format(name="Agent", email=FX["identity"]["email"])}


def row(lid, name, address, state):
    return (f'  row "{name}"\n    link "{name}" href="https://business.google.com/dashboard/l/{lid}"\n'
            f'    generic "{address}"\n    generic "{state}"\n')


def locations_page(*rows):
    return "URL: https://business.google.com/locations\ntable \"Locations\"\n" + "".join(rows)


ADDR = FX["locations"][0]["address"]
OTHER_ADDR = FY["locations"][0]["address"]
MINE = row(LOC, "Fx Synthetic Shop", ADDR, "Verified")
THEIRS = row(OTHER, "Other Co", OTHER_ADDR, "Verified")


class Seq:
    def __init__(self, *runs):
        self.runs, self.calls = list(runs), []

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        return FakeRunner(self.runs.pop(0) if self.runs else {})(argv, **kw)


@pytest.fixture
def ws(root, monkeypatch):
    from mseo import seal

    monkeypatch.setattr(seal, "require_pull_ready", lambda ws: None)
    # fx ships on the API; the location lister is the browser path, kept manual here until a test says otherwise
    edit_config(root, "fx", lambda c: c["accounts"]["business_profile"].update(adapter="browser", check="manual"))
    return workspace.open("fx", keychain=FakeKeychain())


def _unmanual(ws):
    path = ws.path("customer.json")
    cfg = json.loads(path.read_text())
    cfg["accounts"]["business_profile"].pop("check")
    path.write_text(json.dumps(cfg))
    return workspace.open("fx", keychain=FakeKeychain())


def test_locations_extractor_reads_rows_by_link_id():
    rows, reason = extract.bp_locations(locations_page(MINE, THEIRS))
    assert reason is None
    assert rows == [{"id": LOC, "name": "Fx Synthetic Shop", "address": ADDR,
                     "verification": "Verified"},
                    {"id": OTHER, "name": "Other Co", "address": OTHER_ADDR,
                     "verification": "Verified"}]
    assert extract.bp_location_ids(locations_page(MINE, THEIRS)) == ([LOC, OTHER], None)


def test_locations_extractor_signed_out_and_unknown_pages():
    assert extract.bp_locations("URL: https://accounts.google.com/v3/signin/x\n")[1] == "signed_out"
    assert extract.bp_locations("URL: https://business.google.com/locations\nno rows")[1] == "layout_changed"


def test_pull_keeps_only_the_customers_location(ws):
    code, rec, _ = business_profile.pull(ws, W44, runner=Seq(SIGN_IN, {"snapshot-business_profile.txt":
                                                                      locations_page(MINE)}), now=NOW)
    assert code == 0 and rec["status"] == "ok" and rec["seen_via"] == "page:bp_locations"
    assert rec["account_id_seen"] == LOC
    assert [f["path"] for f in rec["files"]] == ["snapshot-business_profile.txt", "locations.csv"]
    text = ws.path("data", "runs", rec["run_id"], "locations.csv").read_text()
    assert "Fx Synthetic Shop" in text and "Verified" in text


def test_pull_with_other_locations_stores_none_of_them(ws):
    code, rec, _ = business_profile.pull(ws, W44, runner=Seq(SIGN_IN, {"snapshot-business_profile.txt":
                                                                      locations_page(MINE, THEIRS)}), now=NOW)
    assert rec["status"] == "ok"
    run = ws.path("data", "runs", rec["run_id"])
    assert [f["path"] for f in rec["files"]] == ["locations.csv"]
    blob = json.dumps(rec) + "".join(p.read_text() for p in run.iterdir())
    assert OTHER not in blob and "Other Co" not in blob
    assert "1 other location" in rec["complete"]["reason"]
    assert not list(ws.path("data", "inbox").iterdir())


def test_pull_without_the_location_is_no_access(ws):
    code, rec, _ = business_profile.pull(ws, W44, runner=Seq(SIGN_IN, {"snapshot-business_profile.txt":
                                                                      locations_page(THEIRS)}), now=NOW)
    assert code == 1 and rec["status"] == "no_access" and rec["files"] == []
    assert rec["failure_class"] == "no_access"
    assert OTHER not in json.dumps(rec)


def test_a_signed_out_self_sign_in_is_login_expired(ws):
    code, rec, _ = business_profile.pull(ws, W44, runner=Seq({"snapshot-account.txt": SIGNED_OUT_PAGE}), now=NOW)
    assert rec["status"] == "auth_failed" and rec["failure_class"] == "login_expired" and "sign-in" in rec["error"]


def test_manual_check_skips_the_lister(ws):
    out = identity.identity_check(ws, sources=["business_profile"], runner=Seq(), now=NOW)
    assert out["results"] == {"business_profile": "manual"}


def test_lister_runs_when_not_manual(ws):
    ws = _unmanual(ws)
    out = identity.identity_check(ws, sources=["business_profile"],
                                  runner=Seq(SIGN_IN, {"snapshot-business_profile-list.txt": locations_page(MINE)}),
                                  now=NOW)
    assert out["results"] == {"business_profile": "ok"}


def test_cli_pull_refuses_business_profile_on_the_browser(root, ws, monkeypatch):
    """The old browser path of `mseo pull` (the source kept on the browser, `api: false`) is refused before any agent
    runs: sealed workspaces are API-only (2026-11-28)."""
    from mseo import cli

    edit_config(root, "fx", browser_only)
    runner = Seq(SIGN_IN, {"snapshot-business_profile.txt": locations_page(MINE)})
    monkeypatch.setattr(business_profile, "DEFAULT_RUNNER", runner)
    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    assert cli.main(["pull", "--workspace", "fx", "--source", "business_profile", "--week", "2026-W44"],
                    keychain=FakeKeychain()) != 0
    assert runner.calls == []


def real_row(lid, name, address, state, store="00000000000000000001"):
    """The shape recorded from the live page on 2026-11-11: no `row` element; an unnamed link to /n/<id>/profile
    carries the name and address as child generics; the state is a sibling; two more links repeat the id."""
    href = f"https://business.google.com/n/{lid}/"
    return (f' checkbox [ref_74]\n generic "{store}" [ref_75]\n'
            f' link [ref_76] href="{href}profile?fid=1"\n  generic "{name}" [ref_77]\n  generic "{address}" [ref_78]\n'
            f' generic "{state}" [ref_79]\n button "0 Google updates" [ref_80]\n presentation "Add photo" [ref_81]\n'
            f'  link "Add photo" [ref_82] href="{href}photos/add?fid=1"\n button "Create post" [ref_83]\n'
            f' generic "See your profile" [ref_84]\n link "See your profile" [ref_85] href="{href}profile?fid=1"\n')


def real_page(*rows):
    head = (' generic "Store code" [ref_71]\n generic "Business" [ref_72]\n generic "Status" [ref_73]\n')
    return "URL: https://business.google.com/locations\ntable [ref_67]\n" + head + "".join(rows)


def test_locations_extractor_reads_the_live_page_shape():
    page = real_page(real_row(LOC, "Fx Synthetic Shop", ADDR, "Verified"),
                     real_row(OTHER, "Other Co", OTHER_ADDR, "Unverified"))
    rows, reason = extract.bp_locations(page)
    assert reason is None
    assert rows == [{"id": LOC, "name": "Fx Synthetic Shop", "address": ADDR, "verification": "Verified"},
                    {"id": OTHER, "name": "Other Co", "address": OTHER_ADDR, "verification": "Unverified"}]
    assert extract.bp_location_ids(page) == ([LOC, OTHER], None)


def test_locations_extractor_ignores_non_profile_links_and_stays_inside_each_row():
    """Review findings: a /n/<id>/promote link is not a location; a row's fields never come from the next row's
    store code or from the page footer."""
    promo = ' link "Ads" [ref_90] href="https://business.google.com/n/3333333333/promote?fid=1"\n'
    no_address = real_row(OTHER, "Other Co", "", "Verified").replace('  generic "" [ref_78]\n', "")
    footer = 'progressbar [ref_86]\ngeneric "Terms, Privacy" [ref_106]\n'
    page = real_page(promo, real_row(LOC, "Fx Synthetic Shop", ADDR, "Verified"),
                     no_address.replace("00000000000000000001", "S,1")) + footer
    rows, reason = extract.bp_locations(page)
    assert reason is None
    assert [r["id"] for r in rows] == [LOC, OTHER]
    assert rows[0]["address"] == ADDR
    assert rows[1] == {"id": OTHER, "name": "Other Co", "address": None, "verification": "Verified"}


def test_a_fallback_pull_records_its_reason_and_fallback_used(ws):
    code, rec, _ = business_profile.pull(ws, W44, runner=Seq(SIGN_IN, {"snapshot-business_profile.txt":
                                                                      locations_page(MINE)}), now=NOW,
                                         fallback_reason="api_disabled")
    assert code == 0 and rec["status"] == "ok"
    assert rec["fallback_reason"] == "api_disabled" and rec["failure_class"] == "fallback_used"


def test_a_failed_fallback_pull_keeps_its_class(ws):
    code, rec, _ = business_profile.pull(ws, W44, runner=Seq(SIGN_IN, {"snapshot-business_profile.txt":
                                                                      locations_page(THEIRS)}), now=NOW,
                                         fallback_reason="quota")
    assert rec["status"] == "no_access" and rec["failure_class"] == "no_access" and rec["fallback_reason"] == "quota"


def test_a_plain_pull_has_no_fallback_reason(ws):
    code, rec, _ = business_profile.pull(ws, W44, runner=Seq(SIGN_IN, {"snapshot-business_profile.txt":
                                                                      locations_page(MINE)}), now=NOW)
    assert "fallback_reason" not in rec and rec.get("failure_class") is None
