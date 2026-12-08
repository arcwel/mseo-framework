"""Business Profile by Google's APIs: the location row from the Business Information API and the week's figures from
the Business Profile Performance API (fetchMultiDailyMetricsTimeSeries), in the same locations.csv and performance.csv
the browser adapter writes, plus performance_daily.csv (date, metric, value as the API gave it).

The credential is mseo.<slug>.google_business_api (`mseo auth google-business`, scope business.manage). Account proof:
the Business Information API answers for locations/<id>; a location the credential cannot manage is a 403, no_access.
The API leaves `value` out of a day whose figure is 0; such a day still counts toward coverage.
"""

from __future__ import annotations

import re
import urllib.parse

from mseo.adapters import export
from mseo.adapters.business_profile import FIELDS, PERF_FIELDS, PERF_FILE, SOURCE

CREDENTIAL = "google_business_api"
RELOGIN = "run `mseo auth google-business --workspace {slug}`"
SEEN_VIA = "api:mybusinessbusinessinformation.locations.get"
LAG_DAYS = 3  # Google fills a day's profile figures in over the following days
INFO_BASE = "https://mybusinessbusinessinformation.googleapis.com/v1"
PERF_BASE = "https://businessprofileperformance.googleapis.com/v1"
READ_MASK = "name,title,storefrontAddress,metadata"
DAILY_FILE = "performance_daily.csv"
DAILY_FIELDS = ["date", "metric", "value"]
SEARCH = ("BUSINESS_IMPRESSIONS_DESKTOP_SEARCH", "BUSINESS_IMPRESSIONS_MOBILE_SEARCH")
MAPS = ("BUSINESS_IMPRESSIONS_DESKTOP_MAPS", "BUSINESS_IMPRESSIONS_MOBILE_MAPS")
# performance.csv metric -> the API's daily metrics summed into it (the names the browser adapter writes)
SINGLE = {"calls": "CALL_CLICKS", "directions": "BUSINESS_DIRECTION_REQUESTS", "website_clicks": "WEBSITE_CLICKS",
          "bookings": "BUSINESS_BOOKINGS", "messages": "BUSINESS_CONVERSATIONS"}
METRICS = (*SEARCH, *MAPS, *SINGLE.values())
INTERACTIONS = ("calls", "directions", "website_clicks", "bookings", "messages")  # Google's "interactions"


LOCATION_ID = re.compile(r"[0-9]+")  # always fullmatch: ASCII digits only, no trailing newline (str.isdigit takes "²")


def _location_id(expected: str) -> str:
    from mseo.google_api import ERROR, ApiError

    if not LOCATION_ID.fullmatch(str(expected)):
        raise ApiError(ERROR, f"accounts.business_profile.id {expected!r} is not a Business Profile location id "
                              "(digits only)")
    return str(expected)


def _info(session, loc: str) -> dict:
    return session.request("GET", f"{INFO_BASE}/locations/{loc}?readMask={READ_MASK}")


def prove(session, expected: str) -> str:
    """The location the Business Information API answered for (its name is locations/<id>)."""
    loc = _location_id(expected)
    return str(_info(session, loc)["name"]).removeprefix("locations/")


def _address(addr: dict | None) -> str:
    addr = addr or {}
    region = " ".join(x for x in (addr.get("administrativeArea"), addr.get("postalCode")) if x)
    return ", ".join(x for x in (*(addr.get("addressLines") or []), addr.get("locality"), region) if x)


def _location_row(info: dict, loc: str) -> dict:
    voice = (info.get("metadata") or {}).get("hasVoiceOfMerchant")
    state = "Verified" if voice else ("Unverified" if voice is False else "unknown")
    return {"id": loc, "name": info.get("title") or "", "address": _address(info.get("storefrontAddress")),
            "verification": state}


def _range_query(period: dict) -> list[tuple[str, str]]:
    out = [("dailyMetrics", m) for m in METRICS]
    for edge, iso in (("startDate", period["start"]), ("endDate", period["end"])):
        y, m, d = (int(x) for x in iso.split("-"))
        out += [(f"dailyRange.{edge}.year", str(y)), (f"dailyRange.{edge}.month", str(m)),
                (f"dailyRange.{edge}.day", str(d))]
    return out


def _daily(answer: dict) -> list[dict]:
    rows = []
    for multi in answer.get("multiDailyMetricTimeSeries") or []:
        for series in multi.get("dailyMetricTimeSeries") or []:
            metric = series["dailyMetric"]
            for dv in (series.get("timeSeries") or {}).get("datedValues") or []:
                d = dv["date"]
                rows.append({"date": f"{d['year']:04d}-{d['month']:02d}-{d['day']:02d}", "metric": metric,
                             "value": int(dv.get("value") or 0)})
    rows.sort(key=lambda r: (r["date"], r["metric"]))
    return rows


def _totals(daily: list[dict]) -> dict:
    by = {m: 0 for m in METRICS}
    for r in daily:
        if r["metric"] in by:
            by[r["metric"]] += r["value"]
    search, maps = sum(by[m] for m in SEARCH), sum(by[m] for m in MAPS)
    out = {"views": search + maps, "views_search": search, "views_maps": maps}
    out.update({k: by[m] for k, m in SINGLE.items()})
    out["interactions"] = sum(out[k] for k in INTERACTIONS)
    return out


def fetch(session, ws, expected: str, period: dict) -> tuple[dict, list[dict]]:
    loc = _location_id(expected)
    location = _location_row(_info(session, loc), loc)
    query = urllib.parse.urlencode(_range_query(period))
    daily = _daily(session.request("GET", f"{PERF_BASE}/locations/{loc}:fetchMultiDailyMetricsTimeSeries?{query}"))
    return {"location": location, "daily": daily, "totals": _totals(daily)}, []


def write(parsed: dict, run_dir) -> list[dict]:
    totals = [{"metric": k, "value": v} for k, v in parsed["totals"].items()]
    return [export.write_table(run_dir, "locations.csv", FIELDS, [parsed["location"]]),
            export.write_table(run_dir, PERF_FILE, PERF_FIELDS, totals),
            export.write_table(run_dir, DAILY_FILE, DAILY_FIELDS, parsed["daily"])]


def coverage(parsed: dict) -> tuple[str | None, str | None]:
    """The first and last day the API answered for (a day with no `value` still counts: its figure is 0)."""
    days = [r["date"] for r in parsed["daily"]]
    return (min(days), max(days)) if days else (None, None)


__all__ = ["SOURCE", "CREDENTIAL", "prove", "fetch", "write", "coverage"]
