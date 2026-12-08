"""Business Profile by Google's APIs (accounts.business_profile.adapter: api): the location row from the Business
Information API, the week's daily figures from the Performance API, the same locations.csv and performance.csv the
browser path writes, and an api run record."""

import csv
import json
import urllib.parse

import pytest

from mseo import google_api, week, workspace
from mseo.adapters import api_pull, business_profile_api
from mseo.runner import weekly
from tests.conftest import FX, edit_config
from tests.fakes import FakeKeychain
from tests.test_export_pull import W44

ITEM = ("mseo.fx.google_business_api", "fx")
LOC = FX["accounts"]["business_profile"]["id"]
CRED = {"client_id": "cid", "client_secret": "cs", "refresh_token": "rt"}
DAYS = [f"2026-10-{d}" for d in range(26, 32)] + ["2026-11-01"]
INFO = {"name": f"locations/{LOC}", "title": "Fixture Body Shop",
        "storefrontAddress": {"addressLines": ["Building A"], "locality": "Springfield", "administrativeArea": "CA",
                              "postalCode": "90001"},
        "metadata": {"hasVoiceOfMerchant": True}}
DAILY = {"BUSINESS_IMPRESSIONS_DESKTOP_SEARCH": 10, "BUSINESS_IMPRESSIONS_MOBILE_SEARCH": 20,
         "BUSINESS_IMPRESSIONS_DESKTOP_MAPS": 3, "BUSINESS_IMPRESSIONS_MOBILE_MAPS": 4, "CALL_CLICKS": 2,
         "BUSINESS_DIRECTION_REQUESTS": 1, "WEBSITE_CLICKS": 5, "BUSINESS_CONVERSATIONS": 0, "BUSINESS_BOOKINGS": 0}


def _date(iso):
    y, m, d = (int(x) for x in iso.split("-"))
    return {"year": y, "month": m, "day": d}


def _series(metrics, days=DAYS):
    """The API leaves `value` out of a day whose figure is 0."""
    return {"multiDailyMetricTimeSeries": [{"dailyMetricTimeSeries": [
        {"dailyMetric": m, "timeSeries": {"datedValues": [
            {"date": _date(d), **({"value": str(DAILY[m])} if DAILY[m] else {})} for d in days]}}
        for m in metrics]}]}


class FakeGbp:
    """Google's token endpoint, the Business Information location GET and the Performance time series."""

    def __init__(self, fail=None, days=DAYS):
        self.fail, self.days, self.urls = fail or {}, days, []

    def __call__(self, method, url, headers, body, timeout):
        if url == google_api.TOKEN_URI:
            return 200, json.dumps({"access_token": "at", "expires_in": 3600}).encode()
        self.urls.append(url)
        parts = urllib.parse.urlparse(url)
        q = urllib.parse.parse_qs(parts.query)
        kind = "perf" if parts.netloc == urllib.parse.urlparse(business_profile_api.PERF_BASE).netloc else "info"
        if kind in self.fail:
            return self.fail[kind][0], json.dumps(self.fail[kind][1]).encode()
        if kind == "info":
            assert parts.path == f"/v1/locations/{LOC}", parts.path
            return 200, json.dumps(INFO).encode()
        assert parts.path == f"/v1/locations/{LOC}:fetchMultiDailyMetricsTimeSeries", parts.path
        assert (q["dailyRange.startDate.day"], q["dailyRange.endDate.month"]) == (["26"], ["11"])
        return 200, json.dumps(_series(q["dailyMetrics"], self.days)).encode()


@pytest.fixture
def ws(root, monkeypatch):
    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    edit_config(root, "fx", lambda c: c["accounts"]["business_profile"].update(adapter="api"))
    return workspace.open("fx", keychain=FakeKeychain({ITEM: CRED}))


def pull(ws, fake, **kw):
    return api_pull.pull(ws, "business_profile", W44, transport=fake, sleep=lambda s: None, **kw)


def read(ws, rec, name):
    with ws.path("data", "runs", rec["run_id"], name).open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def test_business_profile_routes_to_the_api_with_its_own_credential(ws):
    assert api_pull.uses_api(ws, "business_profile") and "business_profile" in api_pull.api_sources(ws)
    assert api_pull.credential("business_profile") == "google_business_api"
    assert api_pull.relogin_hint("business_profile", "fx") == "run `mseo auth google-business --workspace fx`"


def test_the_pull_writes_the_location_and_the_week_totals(ws):
    code, rec, line = pull(ws, FakeGbp())
    assert code == 0 and rec["status"] == "ok", line
    assert (rec["adapter"], rec["identity"], rec["account_id_seen"]) == ("api", None, LOC)
    assert rec["complete"] == {"value": True, "reason": None}
    loc = read(ws, rec, "locations.csv")
    assert loc == [{"id": LOC, "name": "Fixture Body Shop", "address": "Building A, Springfield, CA 90001",
                    "verification": "Verified"}]
    perf = {r["metric"]: r["value"] for r in read(ws, rec, "performance.csv")}
    assert perf == {"views": "259", "views_search": "210", "views_maps": "49", "calls": "14", "directions": "7",
                    "website_clicks": "35", "bookings": "0", "messages": "0", "interactions": "56"}
    assert len(read(ws, rec, "performance_daily.csv")) == 7 * len(business_profile_api.METRICS)


def test_the_week_reads_the_api_figures(ws):
    pull(ws, FakeGbp())
    entry = week.assemble(ws, "2026-W44")["sources"]["business_profile"]
    assert entry["status"] == "ok"
    figures = json.dumps(entry)
    assert '"calls": 14' in figures and '"website_clicks": 35' in figures and '"views": 259' in figures


def test_a_week_the_api_has_not_finished_is_not_complete(ws):
    code, rec, _ = pull(ws, FakeGbp(days=DAYS[:5]))
    assert code == 0 and rec["complete"] == {"value": False, "reason": "period not covered"}


def test_a_location_the_credential_cannot_manage_is_no_access(ws):
    denied = {"error": {"code": 403, "message": "The caller does not have permission", "status": "PERMISSION_DENIED"}}
    code, rec, _ = pull(ws, FakeGbp(fail={"info": (403, denied)}))
    assert code == 1 and rec["status"] == "no_access" and rec["files"] == []


def test_a_location_id_that_is_not_digits_is_refused_before_any_call(root, monkeypatch):
    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    edit_config(root, "fx", lambda c: c["accounts"]["business_profile"].update(adapter="api", id="locations/../x"))
    fake = FakeGbp()
    code, rec, _ = pull(workspace.open("fx", keychain=FakeKeychain({ITEM: CRED})), fake)
    assert code == 1 and rec["status"] == "error" and fake.urls == []


def test_the_weekly_job_pulls_business_profile_by_api_when_set(ws, monkeypatch):
    seen = []
    monkeypatch.setattr(api_pull, "pull", lambda ws, source, period, **kw: seen.append(source) or (0, None, "ok"))
    weekly.default_pulls()["business_profile"](ws, W44)
    assert seen == ["business_profile"]
