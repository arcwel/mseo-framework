"""The three non-Ads Google API adapters (GA4, Search Console, Business Profile) replayed against recorded REST
response shapes (tests/recorded/<source>/, synthetic data; field names per Google's API reference): each adapter's
prove() and its pull through `api_pull.pull`, for an ok answer, an answer for another account, a 403
SERVICE_DISABLED (fallback_reason api_disabled) and a 429 (fallback_reason quota). Design api-first-automation
item 26 ("tests/recorded/ with recorded responses for the four Google adapters"; Google Ads is
tests/recorded/google_ads). No network: the transport answers from the files."""

from __future__ import annotations

import csv
import json
import urllib.parse

import pytest

from mseo import google_api, workspace
from mseo.adapters import api_pull, business_profile_api, ga4_api, search_console_api
from mseo.run import record
from tests.conftest import FX, TESTS, edit_config
from tests.fakes import FakeKeychain
from tests.test_export_pull import W44  # 2026-10-26..2026-11-01, the week the recordings cover

RECORDED = TESTS / "recorded"
PLACEHOLDERS = {"PROPERTY_ID": FX["accounts"]["ga4"]["id"], "SITE_URL": FX["accounts"]["search_console"]["id"],
                "LOCATION_ID": FX["accounts"]["business_profile"]["id"]}
CRED = {"client_id": "cid", "client_secret": "cs", "refresh_token": "rt"}
SOURCES = ["ga4", "search_console", "business_profile"]
GA4_FILES = {("date", ga4_api.CHANNEL): "run_report_traffic.json", ("landingPage",): "run_report_landing_pages.json",
             ("eventName",): "run_report_key_events.json"}


def recorded(source: str, name: str) -> dict:
    """One recorded answer, with the placeholders filled in from the fx fixture."""
    text = (RECORDED / source / name).read_text()
    for placeholder, value in PLACEHOLDERS.items():
        text = text.replace(placeholder, value)
    return json.loads(text)


def totals_answer(dims: tuple) -> dict:
    """The period-total runReports (no dimensions, or the channel only), built from the recorded daily answer: no
    recording of them exists, and here every day is counted once, so they equal the sums."""
    traffic = recorded("ga4", "run_report_traffic.json")
    pick = (0, 2, 3)  # sessions, engagedSessions, keyEvents among sessions, totalUsers, engagedSessions, keyEvents
    sums: dict[str, list[int]] = {}
    for r in traffic["rows"]:
        channel = r["dimensionValues"][1]["value"] if dims else ""
        sums.setdefault(channel, [0, 0, 0])
        for i, k in enumerate(pick):
            sums[channel][i] += int(r["metricValues"][k]["value"])
    heads = [{"name": n, "type": "TYPE_INTEGER"} for n in ("sessions", "engagedSessions", "keyEvents")]
    rows = [{"dimensionValues": [{"value": c}] if dims else [], "metricValues": [{"value": str(v)} for v in vals]}
            for c, vals in sums.items()]
    return {"metricHeaders": heads, "rows": rows, "rowCount": len(rows)}


class Recorded:
    """Google's token endpoint plus each adapter's calls, answered from tests/recorded. `swap` maps a recorded file
    to the one served in its place; `fail` is a recorded error file every API call (not the token) answers, with
    its own `code` as the HTTP status. `calls` records (method, url) of every API call."""

    def __init__(self, swap: dict | None = None, fail: tuple[str, str] | None = None):
        self.swap, self.fail, self.calls = swap or {}, fail, []

    def _file(self, source: str, name: str) -> tuple[int, bytes]:
        return 200, json.dumps(recorded(source, self.swap.get(name, name))).encode()

    def __call__(self, method, url, headers, body, timeout):
        if url == google_api.TOKEN_URI:
            return 200, json.dumps({"access_token": "at", "expires_in": 3600}).encode()
        self.calls.append((method, url))
        if self.fail:
            answer = recorded(*self.fail)
            return answer["error"]["code"], json.dumps(answer).encode()
        payload = json.loads(body) if body else None
        prop = PLACEHOLDERS["PROPERTY_ID"]
        if url == f"{ga4_api.BASE}/properties/{prop}:runReport":
            if payload == ga4_api.PROOF_BODY:
                return self._file("ga4", "run_report_proof.json")
            if payload["offset"]:
                return 200, json.dumps({"rowCount": 0, "kind": "analyticsData#runReport"}).encode()
            dims = tuple(d["name"] for d in payload["dimensions"])
            if dims in ((), (ga4_api.CHANNEL,)):
                return 200, json.dumps(totals_answer(dims)).encode()
            return self._file("ga4", GA4_FILES[dims])
        if url == f"{search_console_api.BASE}/sites":
            return self._file("search_console", "sites_list.json")
        site = urllib.parse.quote(PLACEHOLDERS["SITE_URL"], safe="")
        if url == f"{search_console_api.BASE}/sites/{site}/searchAnalytics/query":
            if payload["startRow"]:
                return 200, json.dumps({"responseAggregationType": "byProperty"}).encode()
            return self._file("search_console", f"query_{payload['dimensions'][0]}.json")
        loc = PLACEHOLDERS["LOCATION_ID"]
        if url.startswith(f"{business_profile_api.INFO_BASE}/locations/{loc}?"):
            return self._file("business_profile", "location.json")
        if url.startswith(f"{business_profile_api.PERF_BASE}/locations/{loc}:fetchMultiDailyMetricsTimeSeries?"):
            return self._file("business_profile", "daily_metrics.json")
        raise AssertionError(f"unexpected {method} {url}")


@pytest.fixture
def ws(root, monkeypatch):
    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    return workspace.open("fx", keychain=FakeKeychain({("mseo.fx.google_oauth", "fx"): CRED,
                                                       ("mseo.fx.google_business_api", "fx"): CRED}))


def session(ws, source, google):
    return google_api.Session.from_workspace(ws, credential=api_pull.credential(source), transport=google,
                                             sleep=lambda s: None)


def pull(ws, source, google):
    return api_pull.pull(ws, source, W44, transport=google, sleep=lambda s: None)


def read(ws, rec, name):
    with ws.path("data", "runs", rec["run_id"], name).open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def test_every_recording_is_synthetic_json_with_no_placeholder_left():
    for source in SOURCES:
        names = [p.name for p in (RECORDED / source).glob("*.json")]
        assert "README.json" in names and len(names) > 4
        for name in names:
            text = json.dumps(recorded(source, name))
            assert not any(p in text for p in PLACEHOLDERS), (source, name)


# ---------------------------------------------------------------- prove()

@pytest.mark.parametrize("source", SOURCES)
def test_prove_answers_the_configured_account(ws, source):
    google = Recorded()
    expected = ws.account(source)
    assert api_pull.ADAPTERS[source].prove(session(ws, source, google), expected) == expected


def test_ga4_prove_refuses_an_id_that_is_not_a_property_before_any_call():
    google = Recorded()
    with pytest.raises(google_api.ApiError) as exc:
        ga4_api.prove(google_api.Session(CRED, transport=google), "G-SAMPLE01")
    assert exc.value.status == google_api.ERROR and google.calls == []


@pytest.mark.parametrize("prop", ["\u00b2", "\u0661\u0662\u0663", "123\u00b2", "\uff11\uff12", "12\n"])
def test_ga4_prove_refuses_digits_that_are_not_ascii(prop):
    """Re-audit 2026-11-26 Info 8: str.isdigit() is true for superscripts and other scripts' digits."""
    google = Recorded()
    with pytest.raises(google_api.ApiError) as exc:
        ga4_api.prove(google_api.Session(CRED, transport=google), prop)
    assert exc.value.status == google_api.ERROR and google.calls == []


def test_ga4_prove_asks_one_row_of_the_configured_property(ws):
    """Review 2026-11-26 M8: the proof is a real runReport the credential must be allowed to make."""
    google = Recorded()
    prop = ws.account("ga4")
    assert ga4_api.prove(session(ws, "ga4", google), prop) == prop
    assert google.calls == [("POST", f"{ga4_api.BASE}/properties/{prop}:runReport")]
    assert ga4_api.PROOF_BODY["limit"] == 1 and "dimensions" not in ga4_api.PROOF_BODY


def test_ga4_prove_of_a_property_the_credential_cannot_read_is_no_access(ws):
    google = Recorded(fail=("ga4", "error_403_permission_denied.json"))
    with pytest.raises(google_api.ApiError) as exc:
        ga4_api.prove(session(ws, "ga4", google), ws.account("ga4"))
    assert exc.value.status == google_api.NO_ACCESS and exc.value.reason == google_api.ACCESS


def test_search_console_prove_refuses_a_site_list_without_the_site(ws):
    google = Recorded(swap={"sites_list.json": "sites_list_other_account.json"})
    with pytest.raises(google_api.ApiError) as exc:
        search_console_api.prove(session(ws, "search_console", google), ws.account("search_console"))
    assert exc.value.status == google_api.NO_ACCESS and exc.value.reason not in ("api_disabled", "quota")


def test_search_console_prove_refuses_an_unverified_permission(ws):
    google = Recorded(swap={"sites_list.json": "sites_list_unverified.json"})
    with pytest.raises(google_api.ApiError) as exc:
        search_console_api.prove(session(ws, "search_console", google), ws.account("search_console"))
    assert exc.value.status == google_api.NO_ACCESS and "siteUnverifiedUser" in str(exc.value)


def test_business_profile_prove_reads_the_location_from_its_name(ws):
    google = Recorded(swap={"location.json": "location_other_account.json"})
    seen = business_profile_api.prove(session(ws, "business_profile", google), ws.account("business_profile"))
    assert seen != ws.account("business_profile")
    assert recorded("business_profile", "location_other_account.json")["name"] == f"locations/{seen}"


# ---------------------------------------------------------------- pull: ok

@pytest.mark.parametrize("source", SOURCES)
def test_an_ok_answer_is_an_ok_complete_record(ws, source):
    code, rec, line = pull(ws, source, Recorded())
    assert code == 0 and rec["status"] == "ok", line
    assert (rec["adapter"], rec["identity"], rec["account_id_seen"]) == ("api", None, ws.account(source))
    assert rec["seen_via"] == api_pull.ADAPTERS[source].SEEN_VIA
    assert rec["complete"] == {"value": True, "reason": None} and rec["files"]
    assert rec.get("fallback_reason") is None and not api_pull.falls_back(source, rec)
    record.validate(rec)


def test_ga4_runreport_rows_become_the_traffic_table(ws):
    _, rec, _ = pull(ws, "ga4", Recorded())
    rows = read(ws, rec, "traffic.csv")
    answer = recorded("ga4", "run_report_traffic.json")
    assert len(rows) == answer["rowCount"] == 14
    first = answer["rows"][0]
    assert rows[0]["date"] == W44["start"] and first["dimensionValues"][0]["value"] == W44["start"].replace("-", "")
    assert sum(int(r["sessions"]) for r in rows) == sum(int(r["metricValues"][0]["value"]) for r in answer["rows"])


def test_ga4_extra_tables_are_their_own_runreports(root, ws):
    edit_config(root, "fx", lambda c: c["accounts"]["ga4"].update(tables=["landing_pages", "key_events"]))
    ws = workspace.open("fx", keychain=FakeKeychain({("mseo.fx.google_oauth", "fx"): CRED}))
    google = Recorded()
    code, rec, _ = pull(ws, "ga4", google)
    assert code == 0 and sum(1 for _, u in google.calls if u.endswith(":runReport")) == 1 + 5  # the proof, 2 totals, 3 tables
    assert {f["path"] for f in rec["files"]} >= {"traffic.csv", "totals.csv", "landing_pages.csv", "key_events.csv"}


def test_search_console_rows_are_normalized_like_the_export(ws):
    _, rec, _ = pull(ws, "search_console", Recorded())
    dates = read(ws, rec, "dates.csv")
    assert [r["date"] for r in dates] == [r["keys"][0] for r in recorded("search_console", "query_date.json")["rows"]]
    devices = {r["device"] for r in read(ws, rec, "devices.csv")}
    assert devices == {"Mobile", "Desktop"}  # the API's MOBILE, title case as the export shows it
    first = recorded("search_console", "query_date.json")["rows"][0]
    assert float(dates[0]["ctr"]) == round(first["ctr"], 6)


def test_business_profile_daily_values_sum_into_performance(ws):
    _, rec, _ = pull(ws, "business_profile", Recorded())
    totals = {r["metric"]: int(r["value"]) for r in read(ws, rec, "performance.csv")}
    series = recorded("business_profile", "daily_metrics.json")["multiDailyMetricTimeSeries"][0][
        "dailyMetricTimeSeries"]
    calls = next(s for s in series if s["dailyMetric"] == "CALL_CLICKS")["timeSeries"]["datedValues"]
    assert any("value" not in dv for dv in calls)  # a 0 day: Google leaves value out
    assert totals["calls"] == sum(int(dv.get("value", 0)) for dv in calls)
    (location,) = read(ws, rec, "locations.csv")
    assert location["id"] == ws.account("business_profile") and location["verification"] == "Verified"
    assert location["address"] == "Unit A, Sample Plaza, Testville, CA 95000"


# ---------------------------------------------------------------- pull: another account

def test_ga4_a_property_the_credential_cannot_read_is_no_access(ws):
    code, rec, _ = pull(ws, "ga4", Recorded(fail=("ga4", "error_403_permission_denied.json")))
    assert code == 1 and rec["status"] == "no_access" and rec["failure_class"] == "api_no_access"
    assert rec["files"] == [] and not api_pull.falls_back("ga4", rec)
    record.validate(rec)


def test_search_console_another_account_s_site_list_keeps_nothing(ws):
    google = Recorded(swap={"sites_list.json": "sites_list_other_account.json"})
    code, rec, _ = pull(ws, "search_console", google)
    assert code == 1 and rec["status"] == "no_access" and rec["failure_class"] == "api_no_access"
    assert rec["files"] == [] and not api_pull.falls_back("search_console", rec)
    assert not any("searchAnalytics" in u for _, u in google.calls)  # refused before any data was asked for
    record.validate(rec)


def test_business_profile_another_location_is_wrong_account_and_keeps_nothing(ws):
    google = Recorded(swap={"location.json": "location_other_account.json"})
    code, rec, _ = pull(ws, "business_profile", google)
    assert code == 1 and rec["status"] == "wrong_account" and rec["failure_class"] == "config_mismatch"
    assert rec["account_id_seen"] != rec["account_id_expected"] and rec["files"] == []
    assert not any("fetchMultiDailyMetricsTimeSeries" in u for _, u in google.calls)
    assert rec.get("fallback_reason") is None and not api_pull.falls_back("business_profile", rec)
    record.validate(rec)


# ---------------------------------------------------------------- pull: a disabled API and a spent quota

@pytest.mark.parametrize("source", SOURCES)
def test_a_403_service_disabled_is_api_unavailable_with_no_fallback(ws, source):
    """Sealed workspaces are API-only (2026-11-28): no browser fallback, a loud stop class instead."""
    google = Recorded(fail=(source, "error_403_service_disabled.json"))
    code, rec, _ = pull(ws, source, google)
    assert code == 1 and rec["status"] == "error" and rec["failure_class"] == "api_unavailable"
    assert rec.get("fallback_reason") is None and not api_pull.falls_back(source, rec)
    assert rec["files"] == [] and len(google.calls) == 1  # a 403 is not retried
    record.validate(rec)


@pytest.mark.parametrize("source", SOURCES)
def test_a_429_after_the_retries_is_api_unavailable_with_no_fallback(ws, source):
    google = Recorded(fail=(source, "error_429_quota.json"))
    code, rec, _ = pull(ws, source, google)
    assert code == 1 and rec["status"] == "error" and rec["failure_class"] == "api_unavailable"
    assert rec.get("fallback_reason") is None and not api_pull.falls_back(source, rec)
    assert len(google.calls) == google_api.RETRIES + 1 and rec["files"] == []
    record.validate(rec)


@pytest.mark.parametrize("loc", ["²", "١٢٣", "123²", "１２", "12\n", "", " 12"])
def test_business_profile_refuses_a_location_id_that_is_not_ascii_digits(loc):
    """Re-check N6: _location_id used str.isdigit(), true for superscripts and other scripts' digits."""
    google = Recorded()
    with pytest.raises(google_api.ApiError) as exc:
        business_profile_api.prove(google_api.Session(CRED, transport=google), loc)
    assert exc.value.status == google_api.ERROR and google.calls == []
