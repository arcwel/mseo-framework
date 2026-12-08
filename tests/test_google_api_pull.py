"""Search Console and GA4 by Google's REST APIs (accounts.<source>.adapter: api): the same files and columns the
export adapters write, an api run record (no identity, no browser), and Google's errors as run statuses."""

import csv
import json
import urllib.parse

import pytest

from mseo import google_api, workspace
from mseo.adapters import api_pull, ga4, ga4_api, search_console
from mseo.run import record
from tests.conftest import FX, edit_config
from tests.fakes import FakeKeychain
from tests.test_export_pull import DAYS, W44

SITE = FX["accounts"]["search_console"]["id"]
PROPERTY = FX["accounts"]["ga4"]["id"]
CRED = {"client_id": "cid", "client_secret": "cs", "refresh_token": "rt"}
SC_QUERY = (f"https://www.googleapis.com/webmasters/v3/sites/{urllib.parse.quote(SITE, safe='')}"
            "/searchAnalytics/query")
SC_SITES = "https://www.googleapis.com/webmasters/v3/sites"
GA4_REPORT = f"https://analyticsdata.googleapis.com/v1beta/properties/{PROPERTY}:runReport"


def sc_rows(dim):
    if dim == "date":
        return [{"keys": [d], "clicks": 3 + i, "impressions": 100 + i, "ctr": (3 + i) / (100 + i),
                 "position": 8.5 + i / 10} for i, d in enumerate(DAYS)]
    if dim == "device":
        return [{"keys": ["MOBILE"], "clicks": 5, "impressions": 50, "ctr": 0.1, "position": 4.25}]
    if dim == "country":
        return [{"keys": ["usa"], "clicks": 5, "impressions": 50, "ctr": 0.1, "position": 4.25}]
    return [{"keys": [f"{dim} {n}"], "clicks": n, "impressions": n * 10, "ctr": 0.1, "position": float(n)}
            for n in range(1, 4)]


def ga4_report(body):
    dims = [d["name"] for d in body["dimensions"]]
    mets = [m["name"] for m in body["metrics"]]
    if dims == ["date", "sessionPrimaryChannelGroup"]:
        rows = [(["20261026", "Organic Search"], ["10", "8", "6", "1"]),
                (["20261101", "Direct"], ["4", "3", "2", "0"])]
    elif dims == [] and mets == ["sessions", "engagedSessions", "keyEvents"]:  # the period total: 3 fewer than the days
        rows = [([], ["11", "6", "1"])]
    elif dims == ["sessionPrimaryChannelGroup"]:
        rows = [(["Organic Search"], ["8", "5", "1"]), (["Direct"], ["3", "1", "0"])]
    elif dims == ["landingPage"]:
        rows = [(["/"], ["9", "7", "1"])]
    else:
        rows = [(["generate_lead"], ["3", "3"])]
    return {"dimensionHeaders": [{"name": d} for d in dims], "metricHeaders": [{"name": m, "type": "TYPE_INTEGER"}
                                                                              for m in mets],
            "rows": [{"dimensionValues": [{"value": v} for v in dv], "metricValues": [{"value": v} for v in mv]}
                     for dv, mv in rows], "rowCount": len(rows)}


ORIGINAL_REPORT = ga4_report


class FakeGoogle:
    """Google's token, Search Console and GA4 endpoints, answering by the request body. `override` maps a URL prefix
    to a fixed (status, body)."""

    def __init__(self, sites=None, override=None, sc=sc_rows, page_cap=None):
        self.sites = sites if sites is not None else [{"siteUrl": SITE, "permissionLevel": "siteOwner"},
                                                       {"siteUrl": "https://other.test/", "permissionLevel": "siteFullUser"}]
        self.override, self.sc, self.page_cap = override or {}, sc, page_cap
        self.calls = []

    def __call__(self, method, url, headers, body, timeout):
        payload = json.loads(body) if body and headers.get("Content-Type") == "application/json" else None
        self.calls.append((method, url, payload))
        for prefix, answer in self.override.items():
            if url.startswith(prefix):
                return answer[0], json.dumps(answer[1]).encode()
        if url == google_api.TOKEN_URI:
            return 200, json.dumps({"access_token": "at", "expires_in": 3600}).encode()
        if url == SC_SITES:
            return 200, json.dumps({"siteEntry": self.sites}).encode()
        if url == SC_QUERY:
            rows = self.sc(payload["dimensions"][0])
            if self.page_cap is not None:  # paging: serve rows from startRow, page_cap at a time
                rows = rows[payload["startRow"]:payload["startRow"] + self.page_cap]
            elif payload["startRow"]:
                rows = []
            return 200, json.dumps({"rows": rows} if rows else {}).encode()
        if url == GA4_REPORT and payload == ga4_api.PROOF_BODY:  # prove(): one row of the property
            return 200, json.dumps({"metricHeaders": [{"name": "sessions", "type": "TYPE_INTEGER"}],
                                    "rows": [{"metricValues": [{"value": "1"}]}], "rowCount": 1}).encode()
        if url == GA4_REPORT:
            return 200, json.dumps(ga4_report(payload)).encode()
        raise AssertionError(f"unexpected {method} {url}")


@pytest.fixture
def ws(root, monkeypatch):
    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    edit_config(root, "fx", lambda c: [c["accounts"][s].update(adapter="api") for s in ("search_console", "ga4")])
    return workspace.open("fx", keychain=FakeKeychain({("mseo.fx.google_oauth", "fx"): CRED}))


def pull(ws, source, google, **kw):
    return api_pull.pull(ws, source, W44, transport=google, sleep=lambda s: None, **kw)


def read(ws, rec, name):
    with ws.path("data", "runs", rec["run_id"], name).open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


# ------------------------------------------------------------------ routing

def test_api_first_unless_the_account_says_api_false(root):
    plain = workspace.open("fx", keychain=FakeKeychain())
    assert api_pull.uses_api(plain, "search_console") and api_pull.uses_api(plain, "ga4")
    edit_config(root, "fx", lambda c: c["accounts"]["ga4"].update(api=False))
    ws = workspace.open("fx", keychain=FakeKeychain())
    assert api_pull.uses_api(ws, "search_console") and not api_pull.uses_api(ws, "ga4")
    assert not api_pull.uses_api(ws, "open_seo")  # pulled by its own CLI, not a Google API


# ------------------------------------------------------------------ Search Console

def test_search_console_writes_the_export_tables_and_an_api_record(ws):
    google = FakeGoogle()
    code, rec, line = pull(ws, "search_console", google)
    assert code == 0 and rec["status"] == "ok" and line.startswith("ok:")
    assert (rec["adapter"], rec["identity"], rec["identity_shared"]) == ("api", None, False)
    assert (rec["seen_via"], rec["account_id_seen"], rec["account_id_expected"]) == \
        ("api:searchconsole.sites", SITE, SITE)
    assert rec["complete"] == {"value": True, "reason": None} and rec["usage"] is None
    assert [f["path"] for f in rec["files"]] == [f"{t}.csv" for t in search_console.TABLES]
    record.validate(rec)
    dates = read(ws, rec, "dates.csv")
    assert list(dates[0]) == ["date", "clicks", "impressions", "ctr", "position"]
    assert [r["date"] for r in dates] == DAYS
    # CTR is stored as a fraction rounded like the export parser's ('3.00%' -> 0.03)
    assert dates[0]["ctr"] == str(round(3 / 100, 6)) and dates[1]["ctr"] == str(round(4 / 101, 6))
    assert read(ws, rec, "devices.csv")[0]["device"] == "Mobile"
    assert list(read(ws, rec, "queries.csv")[0]) == ["query", "clicks", "impressions", "ctr", "position"]


def test_search_console_asks_each_table_once_with_all_data_and_the_period(ws):
    google = FakeGoogle()
    pull(ws, "search_console", google)
    queries = [p for m, u, p in google.calls if u == SC_QUERY]
    assert [q["dimensions"] for q in queries] == [[d] for d in ("date", "query", "page", "country", "device",
                                                                   "searchAppearance")]
    assert all(q["startDate"] == W44["start"] and q["endDate"] == W44["end"] and q["rowLimit"] == 25000
               and q["dataState"] == "all" and q["type"] == "web" for q in queries)


def test_search_console_pages_with_start_row_until_a_short_page(ws, monkeypatch):
    monkeypatch.setattr(api_pull.search_console_api, "ROW_LIMIT", 2)
    google = FakeGoogle(page_cap=2)
    code, rec, _ = pull(ws, "search_console", google)
    assert code == 0
    starts = [p["startRow"] for m, u, p in google.calls if u == SC_QUERY and p.get("dimensions") == ["date"]]
    assert starts == [0, 2, 4, 6]
    assert len(read(ws, rec, "dates.csv")) == 7


def test_search_console_marks_a_table_truncated_at_the_page_cap(ws, monkeypatch):
    monkeypatch.setattr(api_pull.search_console_api, "ROW_LIMIT", 1)
    monkeypatch.setattr(api_pull.search_console_api, "MAX_PAGES", 2)
    code, rec, _ = pull(ws, "search_console", FakeGoogle(page_cap=1))
    assert {f["path"]: f["truncated"] for f in rec["files"]}["queries.csv"] is True


def test_a_site_the_credential_cannot_see_is_no_access_and_writes_nothing(ws):
    google = FakeGoogle(sites=[{"siteUrl": "https://other.test/", "permissionLevel": "siteOwner"}])
    code, rec, _ = pull(ws, "search_console", google)
    assert code == 1 and rec["status"] == "no_access" and rec["failure_class"] == "api_no_access"
    assert rec["files"] == [] and SITE in rec["error"]
    assert not [u for m, u, p in google.calls if u == SC_QUERY]


def test_an_unverified_site_entry_is_no_access(ws):
    google = FakeGoogle(sites=[{"siteUrl": SITE, "permissionLevel": "siteUnverifiedUser"}])
    code, rec, _ = pull(ws, "search_console", google)
    assert rec["status"] == "no_access"


def test_generative_ai_is_left_to_the_browser_with_a_note(root, ws):
    edit_config(root, "fx", lambda c: c["accounts"]["search_console"].update(tables=["generative_ai"]))
    ws = workspace.open("fx", keychain=FakeKeychain({("mseo.fx.google_oauth", "fx"): CRED}))
    code, rec, _ = pull(ws, "search_console", FakeGoogle())
    assert code == 0 and not [f for f in rec["files"] if f["path"].startswith("generative_ai")]
    assert rec["checks"] == [{"table": "generative_ai", "status": "skipped",
                              "note": api_pull.search_console_api.GENERATIVE_AI_NOTE}]


def test_search_console_within_the_reporting_lag_is_not_complete(ws, monkeypatch):
    monkeypatch.setenv("MSEO_TODAY", "2026-11-03")
    code, rec, _ = pull(ws, "search_console", FakeGoogle())
    assert code == 0 and rec["complete"] == {"value": False, "reason": "within reporting lag"}


def test_missing_days_are_not_complete(ws):
    code, rec, _ = pull(ws, "search_console", FakeGoogle(sc=lambda d: sc_rows(d)[:5] if d == "date" else sc_rows(d)))
    assert code == 0 and rec["complete"] == {"value": False, "reason": "period not covered"}


def test_no_rows_at_all_is_empty(ws):
    code, rec, _ = pull(ws, "search_console", FakeGoogle(sc=lambda d: []))
    assert code == 0 and rec["status"] == "empty" and rec["complete"]["value"] is True
    assert rec["files"] == []


# ------------------------------------------------------------------ errors and records

def test_a_missing_credential_is_auth_failed_with_the_fix(root, monkeypatch):
    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    edit_config(root, "fx", lambda c: c["accounts"]["search_console"].update(adapter="api"))
    ws = workspace.open("fx", keychain=FakeKeychain())
    code, rec, _ = pull(ws, "search_console", FakeGoogle())
    assert code == 1 and rec["status"] == "auth_failed" and rec["failure_class"] == "api_auth_failed"
    assert "mseo auth google --workspace fx" in rec["error"]
    record.validate(rec)


def test_a_revoked_refresh_token_is_auth_failed(ws):
    google = FakeGoogle(override={google_api.TOKEN_URI: (400, {"error": "invalid_grant"})})
    code, rec, _ = pull(ws, "ga4", google)
    assert rec["status"] == "auth_failed" and rec["failure_class"] == "api_auth_failed"


def test_a_403_on_the_report_is_no_access(ws):
    google = FakeGoogle(override={GA4_REPORT: (403, {"error": {"message": "User does not have sufficient "
                                                                          "permissions for this property."}})})
    code, rec, _ = pull(ws, "ga4", google)
    assert rec["status"] == "no_access" and rec["failure_class"] == "api_no_access" and rec["files"] == []


def test_a_server_error_is_an_error_record(ws):
    google = FakeGoogle(override={SC_QUERY: (500, {"error": {"message": "backend"}})})
    code, rec, _ = pull(ws, "search_console", google)
    assert code == 1 and rec["status"] == "error" and rec["files"] == []
    record.validate(rec)


def test_an_existing_record_is_not_pulled_again_unless_forced(ws):
    pull(ws, "search_console", FakeGoogle())
    code, rec, line = pull(ws, "search_console", FakeGoogle())
    assert code == 2 and rec is None and "already recorded" in line
    code, rec, _ = pull(ws, "search_console", FakeGoogle(), force=True, job_id=None)
    assert code == 0 and rec is not None


def test_the_weekly_keywords_are_taken_and_ignored(ws):
    code, rec, _ = pull(ws, "search_console", FakeGoogle(), signed_in=True, runner=object(), job_id=None)
    assert code == 0


# ------------------------------------------------------------------ GA4

def test_ga4_writes_traffic_with_the_export_columns(ws):
    google = FakeGoogle()
    code, rec, _ = pull(ws, "ga4", google)
    assert code == 0 and rec["status"] == "ok"
    assert (rec["adapter"], rec["identity"], rec["seen_via"], rec["account_id_seen"]) == \
        ("api", None, "api:analyticsdata.runReport", PROPERTY)
    assert [f["path"] for f in rec["files"]] == ["traffic.csv", "totals.csv"]
    rows = read(ws, rec, "traffic.csv")
    assert list(rows[0]) == ga4.FIELDS
    assert rows[0] == {"date": "2026-10-26", "channel": "Organic Search", "sessions": "10", "totalUsers": "8",
                       "engagedSessions": "6", "keyEvents": "1"}
    (body,) = [p for m, u, p in google.calls if u == GA4_REPORT and p.get("dimensions") ==
               [{"name": "date"}, {"name": "sessionPrimaryChannelGroup"}]]
    assert body["dateRanges"] == [{"startDate": W44["start"], "endDate": W44["end"]}]
    assert [m["name"] for m in body["metrics"]] == ["sessions", "totalUsers", "engagedSessions", "keyEvents"]
    record.validate(rec)


def test_ga4_asks_for_period_totals_and_writes_them_beside_the_daily_rows(ws):
    google = FakeGoogle()
    code, rec, _ = pull(ws, "ga4", google)
    sent = [(p["dimensions"], [m["name"] for m in p["metrics"]]) for m, u, p in google.calls
            if u == GA4_REPORT and p != ga4_api.PROOF_BODY]
    assert ([], ["sessions", "engagedSessions", "keyEvents"]) in sent
    assert ([{"name": "sessionPrimaryChannelGroup"}], ["sessions", "engagedSessions", "keyEvents"]) in sent
    assert read(ws, rec, "totals.csv") == [
        {"channel": "", "sessions": "11", "engagedSessions": "6", "keyEvents": "1"},
        {"channel": "Direct", "sessions": "3", "engagedSessions": "1", "keyEvents": "0"},
        {"channel": "Organic Search", "sessions": "8", "engagedSessions": "5", "keyEvents": "1"}]
    record.validate(rec)


def test_the_ga4_entry_uses_the_period_totals_not_the_summed_days(ws):
    """A session that crosses midnight counts on both days: the daily rows sum to 14 sessions, GA4 reports 11."""
    from mseo import week

    code, rec, _ = pull(ws, "ga4", FakeGoogle())
    entry = week._entry(ws, "ga4", [rec], W44)
    assert entry["metrics"] == {"sessions": 11, "engagedSessions": 6, "keyEvents": 1, "totalUsers": None}
    assert entry["by_channel"] == {"Direct": {"sessions": 3, "engagedSessions": 1, "keyEvents": 0},
                                   "Organic Search": {"sessions": 8, "engagedSessions": 5, "keyEvents": 1}}


def test_a_ga4_run_without_totals_still_sums_the_traffic_rows(ws):
    from mseo import week

    code, rec, _ = pull(ws, "ga4", FakeGoogle())
    old = {**rec, "files": [f for f in rec["files"] if f["path"] != "totals.csv"]}  # an older or UI-export run
    entry = week._entry(ws, "ga4", [old], W44)
    assert entry["metrics"] == {"sessions": 14, "engagedSessions": 8, "keyEvents": 1, "totalUsers": None}
    assert entry["by_channel"]["Organic Search"] == {"sessions": 10, "engagedSessions": 6, "keyEvents": 1}


def test_ga4_extra_tables_follow_accounts_tables(root, ws):
    edit_config(root, "fx", lambda c: c["accounts"]["ga4"].update(tables=["landing_pages", "key_events"]))
    ws = workspace.open("fx", keychain=FakeKeychain({("mseo.fx.google_oauth", "fx"): CRED}))
    google = FakeGoogle()
    code, rec, _ = pull(ws, "ga4", google)
    assert [f["path"] for f in rec["files"]] == ["traffic.csv", "totals.csv", "landing_pages.csv", "key_events.csv"]
    assert read(ws, rec, "landing_pages.csv") == [{"landingPage": "/", "sessions": "9", "engagedSessions": "7",
                                                   "keyEvents": "1"}]
    assert read(ws, rec, "key_events.csv") == [{"eventName": "generate_lead", "eventCount": "3", "keyEvents": "3"}]
    key_body = [p for m, u, p in google.calls if u == GA4_REPORT and p.get("dimensions") == [{"name": "eventName"}]][0]
    assert key_body["dimensionFilter"]["filter"]["fieldName"] == "isKeyEvent"


def test_ga4_pages_with_offset(ws, monkeypatch):
    monkeypatch.setattr(api_pull.ga4_api, "ROW_LIMIT", 1)
    calls = []

    def report(body):
        out = ORIGINAL_REPORT(body)
        if [d["name"] for d in body["dimensions"]] != ["date", "sessionPrimaryChannelGroup"]:
            return out  # the period-total queries are not paged here
        calls.append(body["offset"])
        out["rows"] = out["rows"][body["offset"]:body["offset"] + 1]
        return out
    google = FakeGoogle()
    monkeypatch.setattr("tests.test_google_api_pull.ga4_report", report)
    code, rec, _ = pull(ws, "ga4", google)
    assert calls == [0, 1] and len(read(ws, rec, "traffic.csv")) == 2


def test_a_response_row_of_an_unexpected_shape_is_an_error_record(ws):
    code, rec, _ = pull(ws, "search_console", FakeGoogle(sc=lambda dim: [{"clicks": 1}]))
    assert rec["status"] == "error" and "unexpected" in rec["error"]


def test_a_ga4_property_id_that_is_not_numeric_is_refused(root, monkeypatch):
    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    edit_config(root, "fx", lambda c: (c["accounts"]["ga4"].update(adapter="api", id="123/../456")))
    w = workspace.open("fx", keychain=FakeKeychain({("mseo.fx.google_oauth", "fx"): CRED}))
    code, rec, _ = pull(w, "ga4", FakeGoogle())
    assert rec["status"] == "error" and "not a GA4 property id" in rec["error"]


def test_a_manual_api_pull_needs_a_current_seal(ws, capsys):
    from mseo import cli

    code = cli.main(["pull", "--workspace", "fx", "--source", "search_console", "--week", "2026-W44"],
                    keychain=FakeKeychain({("mseo.fx.google_oauth", "fx"): CRED}))
    out = capsys.readouterr()
    assert code == 3 and "seal" in (out.out + out.err).lower()
