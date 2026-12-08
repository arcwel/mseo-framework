"""Google Ads by the Google Ads API (accounts.google_ads.adapter: api): the ten Scripts Sheet tables from GAQL, an api
run record, and the same week totals, audit tables and Smart campaign row the sheet path cannot give."""

import copy
import csv
import json
from pathlib import Path

import pytest

from mseo import doctor, google_api, week, workspace
from mseo.adapters import api_pull, google_ads_api, google_ads_sheet
from mseo.ads import tables as ads_tables
from tests.conftest import FX, edit_config
from tests.fakes import FakeKeychain
from tests.test_export_pull import W44

ADS_ITEM = ("mseo.fx.google_ads_api", "fx")
CID = "".join(c for c in FX["accounts"]["google_ads"]["id"] if c.isdigit())  # the fixture ID, digits only
CRED = {"client_id": "cid", "client_secret": "cs", "refresh_token": "rt", "customer_id": CID}
SEARCH = f"{google_ads_api.BASE}/customers/{CID}/googleAds:search"
GEO_CITY, GEO_STATE = "geoTargetConstants/1014221", "geoTargetConstants/21137"

ROWS = {
    "customer": [{"customer": {"id": CID, "descriptiveName": "Fixture Body Shop", "currencyCode": "USD"}}],
    "campaign": [
        {"campaign": {"name": "Smart", "advertisingChannelType": "SMART", "status": "ENABLED",
                      "biddingStrategyType": "TARGET_SPEND"},
         "campaignBudget": {"amountMicros": "20000000"},
         "metrics": {"costMicros": "113900437", "clicks": "156", "impressions": "6304", "conversions": 12,
                     "conversionsValue": 0, "phoneCalls": "6"}},
        {"campaign": {"name": "Search", "advertisingChannelType": "SEARCH", "status": "PAUSED",
                      "biddingStrategyType": "MAXIMIZE_CONVERSIONS"},
         "campaignBudget": {"amountMicros": "10000000"},
         "metrics": {"costMicros": "0", "clicks": "0", "impressions": "0", "searchImpressionShare": 0.0999}}],
    "ad_group": [{"campaign": {"name": "Search"}, "adGroup": {"name": "Collision", "status": "ENABLED"},
                  "metrics": {"costMicros": "1500000", "clicks": "2", "impressions": "40", "conversions": 1}}],
    "keyword_view": [{"campaign": {"name": "Search"}, "adGroup": {"name": "Collision"},
                      "adGroupCriterion": {"status": "ENABLED", "keyword": {"text": "body shop", "matchType": "PHRASE"},
                                           "qualityInfo": {"qualityScore": 7}},
                      "metrics": {"costMicros": "1500000", "clicks": "2", "impressions": "40", "ctr": 0.05,
                                  "averageCpc": 750000}}],
    "search_term_view": [{"campaign": {"name": "Search"}, "adGroup": {"name": "Collision"},
                          "searchTermView": {"searchTerm": "body shop jobs", "status": "NONE"},
                          "segments": {"searchTermMatchType": "BROAD"}, "metrics": {"clicks": "1"}}],
    "ad_group_ad_asset_view": [{"campaign": {"name": "Search"}, "adGroup": {"name": "Collision"},
                                "adGroupAdAssetView": {"fieldType": "HEADLINE", "performanceLabel": "PENDING"},
                                "asset": {"textAsset": {"text": "Fast Repairs"}}, "metrics": {"impressions": "40"}}],
    "geographic_view": [{"campaign": {"name": "Smart"},
                         "geographicView": {"countryCriterionId": "2840", "locationType": "LOCATION_OF_PRESENCE"},
                         "segments": {"geoTargetCity": GEO_CITY, "geoTargetState": GEO_STATE},
                         "metrics": {"costMicros": "5000000", "clicks": "9", "impressions": "300"}}],
    "geo_target_constant": [{"geoTargetConstant": {"resourceName": GEO_CITY, "name": "Springfield"}},
                            {"geoTargetConstant": {"resourceName": GEO_STATE, "name": "California"}}],
    "change_event": [{"changeEvent": {"changeDateTime": "2026-10-28 10:00:00.000000", "userEmail": "ops@example.com",
                                      "changeResourceType": "CAMPAIGN", "resourceChangeOperation": "UPDATE",
                                      "clientType": "GOOGLE_ADS_WEB_CLIENT",
                                      "campaign": f"customers/{CID}/campaigns/42"}}],
    "conversion_action": [{"conversionAction": {"name": "Calls from Smart Campaign Ads", "type": "SMART_CAMPAIGN_AD_CLICKS_TO_CALL",
                                                "category": "PHONE_CALL_LEAD", "status": "ENABLED", "primaryForGoal": True,
                                                "countingType": "ONE_PER_CLICK", "origin": "CALL_FROM_ADS",
                                                "includeInConversionsMetric": True}},
                          {"conversionAction": {"name": "Old form", "type": "WEBPAGE", "category": "SUBMIT_LEAD_FORM",
                                                "status": "ENABLED", "countingType": "ONE_PER_CLICK", "origin": "WEBSITE"}}],
}
CAMPAIGN_IDS = [{"campaign": {"id": "42", "name": "Search"}}]


def _from(query: str) -> str:
    return query.split(" FROM ")[1].split()[0]


class FakeAds:
    """Google's token endpoint and googleAds:search, answering by the query's FROM resource. `fail` maps a resource
    to (status, error body); `page` splits every answer into pages of that many rows."""

    def __init__(self, fail=None, page=None, rows=None):
        self.fail, self.page, self.rows = fail or {}, page, rows or ROWS
        self.calls = []

    def __call__(self, method, url, headers, body, timeout):
        if url == google_api.TOKEN_URI:
            return 200, json.dumps({"access_token": "at", "expires_in": 3600}).encode()
        payload = json.loads(body)
        self.calls.append((url, headers, payload))
        assert url == SEARCH, url
        resource = _from(payload["query"])
        if resource in self.fail:
            return self.fail[resource][0], json.dumps(self.fail[resource][1]).encode()
        rows = CAMPAIGN_IDS if resource == "campaign" and "campaign.id" in payload["query"] else self.rows.get(resource, [])
        if resource == "customer" and "conversion_tracking_setting" in payload["query"]:
            rows = self.rows.get("tracking_setting", [])
        if resource == "campaign" and "segments.day_of_week" in payload["query"]:
            rows = [{"campaign": {"name": "Smart"}, "segments": {"dayOfWeek": "MONDAY", "hour": 9},
                     "metrics": {"costMicros": "2000000", "clicks": "3", "impressions": "50"}}]
        if resource == "campaign" and "campaign_budget.delivery_method" in payload["query"]:
            rows = [{"campaign": {"name": "Smart"}, "campaignBudget": {"amountMicros": "20000000",
                                                                       "deliveryMethod": "STANDARD"}}]
        if self.page:
            start = int(payload.get("pageToken") or 0)
            got = rows[start:start + self.page]
            nxt = start + self.page
            return 200, json.dumps({"results": got, **({"nextPageToken": str(nxt)} if nxt < len(rows) else {})}).encode()
        return 200, json.dumps({"results": rows} if rows else {}).encode()

    def queries(self, resource):
        return [p["query"] for _, _, p in self.calls if _from(p["query"]) == resource]


@pytest.fixture
def ws(root, monkeypatch):
    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    edit_config(root, "fx", lambda c: c["accounts"]["google_ads"].update(adapter="api"))
    return workspace.open("fx", keychain=FakeKeychain({ADS_ITEM: CRED}))


def pull(ws, ads, **kw):
    return api_pull.pull(ws, "google_ads", W44, transport=ads, sleep=lambda s: None, **kw)


def read(ws, rec, name):
    with ws.path("data", "runs", rec["run_id"], name).open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def test_google_ads_routes_to_the_api_when_the_account_says_api(ws):
    assert api_pull.uses_api(ws, "google_ads") and "google_ads" in api_pull.api_sources(ws)


def test_the_pull_writes_the_ten_sheet_tables_and_an_api_record(ws):
    code, rec, line = pull(ws, FakeAds())
    assert code == 0 and rec["status"] == "ok", line
    assert (rec["adapter"], rec["identity"], rec["seen_via"]) == ("api", None, "api:googleads.search")
    assert rec["account_id_seen"] == CID and rec["account_id_expected"] == FX["accounts"]["google_ads"]["id"]
    assert [f["path"] for f in rec["files"]] == [f"{t}.csv" for t in google_ads_sheet.TABLES] + \
        [google_ads_api.TRACKING_FILE, google_ads_api.NEGATIVES_FILE]
    camp = read(ws, rec, "campaigns.csv")
    assert list(camp[0]) == google_ads_sheet.fields("campaigns") + ["resource_name", "budget_resource_name"]
    assert (camp[0]["campaign_type"], camp[0]["cost"], camp[0]["clicks"], camp[0]["calls"], camp[0]["budget"]) == \
        ("SMART", "113.9", "156", "6", "20.0")
    assert camp[1]["impression_share"] == "0.0999" and camp[1]["lost_is_budget"] == ""  # not reported: blank
    actions = read(ws, rec, "conversion_actions.csv")
    assert (actions[0]["primary"], actions[1]["primary"], actions[1]["in_conversions"]) == ("true", "false", "false")


def test_the_week_totals_and_audit_tables_read_the_api_run(ws):
    code, rec, _ = pull(ws, FakeAds())
    assert code == 0
    entry = week.assemble(ws, "2026-W44")["sources"]["google_ads"]
    assert entry["status"] == "ok" and entry["metrics"]["clicks"] == 156 and entry["metrics"]["calls"] == 6
    assert set(entry["tables"]) == set(google_ads_sheet.TABLES)  # a Smart campaign row: not the blind sheet path
    loaded = ads_tables.load_week(ws, "2026-W44")
    assert loaded["run_id"] == rec["run_id"] and loaded["tables"]["keywords"][0]["quality_score"] == 7.0


def test_each_query_covers_the_period_and_search_terms_take_thirty_days(ws):
    ads = FakeAds()
    pull(ws, ads)
    assert "segments.date BETWEEN '2026-10-26' AND '2026-11-01'" in ads.queries("keyword_view")[0]
    assert "segments.date BETWEEN '2026-10-03' AND '2026-11-01'" in ads.queries("search_term_view")[0]
    assert "BETWEEN '2026-10-26 00:00:00' AND '2026-11-01 23:59:59'" in ads.queries("change_event")[0]


def test_locations_and_change_history_get_names(ws):
    code, rec, _ = pull(ws, FakeAds())
    loc = read(ws, rec, "locations.csv")[0]
    assert (loc["city"], loc["state"], loc["location"]) == ("Springfield", "California", GEO_CITY)
    assert read(ws, rec, "change_history.csv")[0]["campaign"] == "Search"


def test_answers_are_paged_by_next_page_token(ws):
    ads = FakeAds(page=1)
    code, rec, _ = pull(ws, ads)
    assert code == 0 and len(read(ws, rec, "conversion_actions.csv")) == 2
    assert len(ads.queries("conversion_action")) == 2


def test_a_manager_account_is_sent_as_login_customer_id(root, monkeypatch):
    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    edit_config(root, "fx", lambda c: c["accounts"]["google_ads"].update(adapter="api"))
    ws = workspace.open("fx", keychain=FakeKeychain({ADS_ITEM: {**CRED, "login_customer_id": "9998887777"}}))
    ads = FakeAds()
    pull(ws, ads)
    assert all(h.get("login-customer-id") == "9998887777" for _, h, _ in ads.calls)
    plain = FakeAds()
    pull(workspace.open("fx", keychain=FakeKeychain({ADS_ITEM: CRED})), plain, force=True)
    assert not any("login-customer-id" in h for _, h, _ in plain.calls)


def test_a_failed_side_table_is_kept_empty_and_the_run_is_not_complete(ws):
    bad = {"error": {"code": 400, "message": "Request contains an invalid argument.", "status": "INVALID_ARGUMENT"}}
    code, rec, _ = pull(ws, FakeAds(fail={"change_event": (400, bad)}))
    assert code == 0 and rec["status"] == "ok" and rec["complete"]["value"] is False
    check = next(c for c in rec["checks"] if c["name"] == google_ads_sheet.SCRIPT_ERRORS_CHECK)
    assert check["status"] == "fail" and check["evidence"][0]["table"] == "change_history"
    assert read(ws, rec, "change_history.csv") == []


def test_a_failed_campaigns_query_fails_the_pull(ws):
    bad = {"error": {"code": 400, "message": "bad", "status": "INVALID_ARGUMENT"}}
    code, rec, _ = pull(ws, FakeAds(fail={"campaign": (400, bad)}))
    assert code == 1 and rec["status"] == "error" and rec["files"] == []


def test_an_account_the_credential_cannot_read_is_no_access(ws):
    denied = {"error": {"code": 403, "message": "The caller does not have permission", "status": "PERMISSION_DENIED"}}
    code, rec, _ = pull(ws, FakeAds(fail={"customer": (403, denied)}))
    assert code == 1 and rec["status"] == "no_access"


def test_another_customer_answering_is_wrong_account(ws):
    other = {**ROWS, "customer": [{"customer": {"id": "4445556666"}}]}
    code, rec, _ = pull(ws, FakeAds(rows=other))
    assert code == 1 and rec["status"] == "wrong_account" and rec["files"] == []


def test_a_missing_ads_credential_is_auth_failed_with_the_ads_sign_in(root, monkeypatch):
    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    edit_config(root, "fx", lambda c: c["accounts"]["google_ads"].update(adapter="api"))
    ws = workspace.open("fx", keychain=FakeKeychain())
    code, rec, _ = pull(ws, FakeAds())
    assert rec["status"] == "auth_failed" and "mseo auth google-ads --workspace fx" in rec["error"]


def test_doctor_checks_the_ads_credential(ws, root):
    missing = doctor.run(workspace.open("fx", keychain=FakeKeychain()), chrome_state=root / "none")
    check = next(c for c in missing.checks if c["check"] == "Google API credential mseo.fx.google_ads_api")
    assert not check["ok"] and "mseo auth google-ads --workspace fx" in check["detail"]
    oauth = next(c for c in missing.checks if "google_oauth" in c["check"])  # SC and GA4 go by API by default
    assert not oauth["ok"] and "run mseo auth google --workspace fx" in oauth["detail"]
    present = doctor.run(ws, chrome_state=root / "none")
    assert next(c for c in present.checks if c["check"] == "Google API credential mseo.fx.google_ads_api")["ok"]


def test_an_api_run_without_a_smart_row_is_not_smart_blind(ws):
    """The API reports Smart campaigns; a week with no Smart row means no Smart activity, not a blind spot."""
    quiet = {**ROWS, "campaign": ROWS["campaign"][1:]}
    code, rec, _ = pull(ws, FakeAds(rows=quiet))
    assert code == 0 and not week.smart_blind_run(ws, rec)
    assert week.assemble(ws, "2026-W44")["sources"]["google_ads"]["status"] == "ok"


def test_values_the_api_leaves_out_are_written_as_the_sheet_writes_them(ws):
    """REST JSON omits zeros: hour 0 (midnight), a zero CTR or CPC or budget. Text is stripped as the sheet's cells."""
    rows = {**ROWS, "keyword_view": [{"campaign": {"name": " Search "}, "adGroup": {"name": "Collision"},
                                      "adGroupCriterion": {"status": "ENABLED", "keyword": {"text": "body shop "}},
                                      "metrics": {}}]}
    ads = FakeAds(rows=rows)
    ads_hour = ads.__call__

    def midnight(method, url, headers, body, timeout):
        status, raw = ads_hour(method, url, headers, body, timeout)
        if url != google_api.TOKEN_URI and "segments.day_of_week" in json.loads(body)["query"]:
            got = json.loads(raw)
            del got["results"][0]["segments"]["hour"]
            raw = json.dumps(got).encode()
        return status, raw

    code, rec, _ = pull(ws, midnight)
    assert code == 0
    assert read(ws, rec, "ad_schedule.csv")[0]["hour"] == "0"
    kw = read(ws, rec, "keywords.csv")[0]
    assert (kw["campaign"], kw["keyword"], kw["ctr"], kw["average_cpc"], kw["clicks"]) == ("Search", "body shop", "0", "0.0", "0")
    assert kw["quality_score"] == ""  # no score is not a score of 0


def test_doctor_asks_no_scripts_sheet_for_an_api_ads_account(ws, root):
    report = doctor.run(ws, chrome_state=root / "none")
    assert not [c for c in report.checks if c["check"] == doctor.SHEET_ID]


def test_actions_status_reads_the_applied_log_from_an_earlier_sheet_run(ws):
    """An API run has no applied_log; the week's newest run that holds one is used for `mseo actions status`."""
    import datetime as dt

    code, first, _ = pull(ws, FakeAds(), now=dt.datetime(2026, 11, 9, 8, tzinfo=dt.timezone.utc))
    folder = ws.path("data", "runs", first["run_id"])
    entry = google_ads_sheet.write_table(folder, "applied_log.csv", google_ads_sheet.fields("applied_log"), [])
    path = folder / "record.json"
    rec = json.loads(path.read_text())
    rec["files"].append(entry)
    path.write_text(json.dumps(rec))
    code, second, _ = pull(ws, FakeAds(), force=True, now=dt.datetime(2026, 11, 9, 9, tzinfo=dt.timezone.utc))
    assert code == 0 and second["run_id"] != first["run_id"]
    assert ads_tables.load_week(ws, "2026-W44")["run_id"] == second["run_id"]
    assert ads_tables.load_week(ws, "2026-W44", need=google_ads_sheet.APPLIED_LOG)["run_id"] == first["run_id"]


# ---------------------------------------------------------------- API-only columns, tracking setting, write probe

RECORDED = Path(__file__).parent / "recorded" / "google_ads"
CAMPAIGN_RN = f"customers/{CID}/campaigns/42"
BUDGET_RN = f"customers/{CID}/campaignBudgets/77"


def test_api_extra_columns_go_on_the_api_select_only(ws):
    q = google_ads_api.queries(W44)
    assert "campaign.resource_name, campaign.campaign_budget FROM campaign" in q["campaigns"]
    assert "ad_group.resource_name FROM ad_group" in q["ad_groups"]
    assert "ad_group_criterion.resource_name FROM keyword_view" in q["keywords"]
    assert "resource_name" not in q["budgets"] and "resource_name" not in q["search_terms"]
    assert "customer.conversion_tracking_setting.effective_enablement_setting" in q["tracking_setting"]
    sheet_cols = {g for spec in google_ads_sheet.TABLES.values() for g, _, _ in spec}
    assert not sheet_cols & {g for extra in google_ads_api.API_EXTRA.values() for g, _, _ in extra}
    assert "tracking_setting" not in google_ads_sheet.TABLES


def test_resource_names_are_written_as_extra_columns_and_kept_by_the_typed_tables(ws):
    rows = copy.deepcopy(ROWS)
    rows["campaign"][0]["campaign"]["resourceName"] = CAMPAIGN_RN
    rows["campaign"][0]["campaign"]["campaignBudget"] = BUDGET_RN
    rows["ad_group"][0]["adGroup"]["resourceName"] = f"customers/{CID}/adGroups/9"
    rows["keyword_view"][0]["adGroupCriterion"]["resourceName"] = f"customers/{CID}/adGroupCriteria/9~11"
    code, rec, _ = pull(ws, FakeAds(rows=rows))
    assert code == 0
    camp = read(ws, rec, "campaigns.csv")[0]
    assert (camp["resource_name"], camp["budget_resource_name"]) == (CAMPAIGN_RN, BUDGET_RN)
    assert read(ws, rec, "ad_groups.csv")[0]["resource_name"] == f"customers/{CID}/adGroups/9"
    assert read(ws, rec, "keywords.csv")[0]["resource_name"] == f"customers/{CID}/adGroupCriteria/9~11"
    # the typed tables keep the API columns: Ads changes address the campaign and its budget by resource name
    assert list(ads_tables.load_week(ws, "2026-W44")["tables"]["campaigns"][0]) == \
        google_ads_sheet.fields("campaigns") + ["resource_name", "budget_resource_name"]


def test_the_tracking_setting_is_written_from_the_api(ws):
    rows = {**ROWS, "tracking_setting": json.loads((RECORDED / "search_tracking_setting.json").read_text())["results"]}
    code, rec, _ = pull(ws, FakeAds(rows=rows))
    assert code == 0
    [row] = read(ws, rec, google_ads_api.TRACKING_FILE)
    assert (row["enhanced_conversions"], row["accepted_customer_data_terms"]) == ("ON", "true")


class ProbeAds:
    """The write probe's two calls, answered from the recorded responses."""

    def __init__(self, mutate_status=200, mutate_body=None, budgets=True):
        self.mutate_status, self.budgets, self.calls = mutate_status, budgets, []
        self.mutate_body = mutate_body if mutate_body is not None else \
            json.loads((RECORDED / "mutate_validate_only_ok.json").read_text())

    def __call__(self, method, url, headers, body, timeout):
        if url == google_api.TOKEN_URI:
            return 200, json.dumps({"access_token": "at", "expires_in": 3600}).encode()
        payload = json.loads(body)
        self.calls.append((url, headers, payload))
        if url.endswith("googleAds:search"):
            got = json.loads((RECORDED / "search_probe_budget.json").read_text())
            return 200, json.dumps(got if self.budgets else {}).encode()
        return self.mutate_status, json.dumps(self.mutate_body).encode()


def probe_session(ads, cred=None):
    return google_api.Session(cred or CRED, transport=ads, sleep=lambda s: None)


def test_write_probe_sends_a_validate_only_budget_update_at_its_current_amount():
    ads = ProbeAds()
    out = google_ads_api.write_probe(probe_session(ads), "1234567890")
    assert out["ok"] is True and "nothing was changed" in out["detail"]
    (_, _, search), (url, _, payload) = ads.calls
    assert "FROM campaign WHERE campaign.status = 'ENABLED'" in search["query"]
    assert url == f"{google_ads_api.BASE}/customers/1234567890/campaignBudgets:mutate"
    assert payload == {"operations": [{"update": {"resourceName": "customers/1234567890/campaignBudgets/5550001",
                                                  "amountMicros": "25000000"}, "updateMask": "amountMicros"}],
                       "validateOnly": True}


def test_write_probe_reports_a_refusal():
    refused = json.loads((RECORDED / "mutate_request_error.json").read_text())
    out = google_ads_api.write_probe(probe_session(ProbeAds(400, refused)), "1234567890")
    assert out["ok"] is False and "invalid argument" in out["detail"]
    denied = {"error": {"code": 403, "message": "The caller does not have permission", "status": "PERMISSION_DENIED"}}
    out = google_ads_api.write_probe(probe_session(ProbeAds(403, denied)), "1234567890")
    assert out["ok"] is False and "permission" in out["detail"]


def test_write_probe_without_an_enabled_budget_or_a_valid_id():
    assert google_ads_api.write_probe(probe_session(ProbeAds(budgets=False)), "1234567890")["ok"] is False
    ads = ProbeAds()
    assert google_ads_api.write_probe(probe_session(ads), "12345")["ok"] is False and ads.calls == []


def test_write_probe_sends_the_manager_account():
    ads = ProbeAds()
    google_ads_api.write_probe(probe_session(ads, {**CRED, "login_customer_id": "9998887777"}), "1234567890")
    assert all(h.get("login-customer-id") == "9998887777" for _, h, _ in ads.calls)


SEPTEMBER = {"start": "2026-09-01", "end": "2026-09-30", "tz": "America/Los_Angeles"}
OCTOBER = {"start": "2026-10-01", "end": "2026-10-31", "tz": "America/Los_Angeles"}


def test_a_month_before_googles_change_history_window_skips_it_and_stays_complete(ws):
    # Google keeps change events for 30 days; on 2026-11-09 September is out of reach, so asking fails the table
    ads = FakeAds()
    code, rec, _ = api_pull.pull(ws, "google_ads", SEPTEMBER, transport=ads, sleep=lambda s: None)
    assert code == 0 and rec["status"] == "ok"
    assert ads.queries("change_event") == []
    check = next(c for c in rec["checks"] if c["name"] == google_ads_sheet.SCRIPT_ERRORS_CHECK)
    assert check["status"] == "pass"
    assert rec["complete"]["value"] is True
    assert read(ws, rec, "change_history.csv") == []


def test_a_month_partly_inside_the_window_asks_change_history_only_for_the_reachable_days(ws):
    ads = FakeAds()
    api_pull.pull(ws, "google_ads", OCTOBER, transport=ads, sleep=lambda s: None)
    (query,) = ads.queries("change_event")
    # one day of margin inside Google's 30 days: the Mac's date can be a day behind the account's timezone
    assert "BETWEEN '2026-10-12 00:00:00' AND '2026-10-31 23:59:59'" in query
    assert "segments.date BETWEEN '2026-10-01' AND '2026-10-31'" in ads.queries("keyword_view")[0]


def test_the_campaign_negatives_are_written_and_a_failed_read_leaves_no_file(ws):
    row = {"campaign": {"resourceName": "customers/1/campaigns/2"},
           "campaignCriterion": {"keyword": {"text": "free", "matchType": "BROAD"}}}
    _, rec, _ = pull(ws, FakeAds(rows={**ROWS, "campaign_criterion": [row]}))
    assert read(ws, rec, google_ads_api.NEGATIVES_FILE) == [
        {"campaign_resource_name": "customers/1/campaigns/2", "text": "free", "match_type": "BROAD"}]
    _, rec, _ = pull(ws, FakeAds(fail={"campaign_criterion": (500, {"error": {"message": "boom"}})}), force=True)
    assert google_ads_api.NEGATIVES_FILE not in [f["path"] for f in rec["files"]]
