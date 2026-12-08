"""GA4 by the Analytics Data API (runReport): the same files and columns as the UI export adapter (`ga4.py`).

traffic.csv: date x session primary channel group (the Traffic acquisition report's dimension) with sessions,
totalUsers, engagedSessions and keyEvents. With `accounts.ga4.tables`: landing_pages.csv (landingPage) and
key_events.csv (eventName filtered to key events). Account proof: a one-row runReport for yesterday on properties/<id>;
a 403 is no_access.

totals.csv: the period totals GA4 itself reports (a runReport with no dimensions, and one by channel only, neither by
date). A session that crosses midnight counts on both days, so summing the daily rows overcounts what the Traffic
acquisition report shows for the whole period; the week and month entries read this file when the run has it.
"""

from __future__ import annotations

import datetime as dt
import re

from mseo.adapters import ga4
from mseo.adapters.export import write_table

SOURCE = ga4.SOURCE
SEEN_VIA = "api:analyticsdata.runReport"
LAG_DAYS = ga4.LAG_DAYS
BASE = "https://analyticsdata.googleapis.com/v1beta"
PROPERTY_ID = re.compile(r"[0-9]+")  # always fullmatch: ASCII digits only, no trailing newline (str.isdigit takes "²")
ROW_LIMIT = 100000  # rows per call (the API allows up to 250,000)
MAX_PAGES = 50
CHANNEL = "sessionPrimaryChannelGroup"  # the UI's "Session primary channel group (Default Channel Group)"
TRAFFIC_METRICS = ["sessions", "totalUsers", "engagedSessions", "keyEvents"]
TOTALS_METRICS = ["sessions", "engagedSessions", "keyEvents"]
TOTALS_FILE = "totals.csv"
TOTALS_FIELDS = ["channel", *TOTALS_METRICS]  # the overall row has an empty channel
KEY_EVENT_FILTER = {"filter": {"fieldName": "isKeyEvent", "stringFilter": {"value": "true"}}}
PROOF_BODY = {"dateRanges": [{"startDate": "yesterday", "endDate": "yesterday"}], "metrics": [{"name": "sessions"}],
              "limit": 1}  # prove(): the lightest runReport, no dimensions
# table -> (dimensions, metrics, file field names in order, extra request fields)
EXTRA = {
    "landing_pages": (["landingPage"], ["sessions", "engagedSessions", "keyEvents"], ga4.LANDING_FIELDS, {}),
    "key_events": (["eventName"], ["eventCount", "keyEvents"], ga4.KEY_EVENT_FIELDS,
                   {"dimensionFilter": KEY_EVENT_FILTER}),
}


def _number(text: str):
    try:
        return int(text)
    except (TypeError, ValueError):
        return float(text)


def _report(session, prop: str, period: dict, dimensions: list[str], metrics: list[str], extra: dict) -> list[list]:
    """Every row of one runReport as [dimension values..., metric values...], paged by offset."""
    from mseo.google_api import ERROR, ApiError

    out: list[list] = []
    for page in range(MAX_PAGES):
        body = {"dateRanges": [{"startDate": period["start"], "endDate": period["end"]}],
                "dimensions": [{"name": d} for d in dimensions], "metrics": [{"name": m} for m in metrics],
                "limit": ROW_LIMIT, "offset": page * ROW_LIMIT, **extra}
        got = session.request("POST", f"{BASE}/properties/{prop}:runReport", body)
        heads = [h.get("name") for h in got.get("metricHeaders") or []]
        if got.get("rows") and heads != metrics:
            raise ApiError(ERROR, f"runReport answered metrics {heads}, not {metrics}")
        rows = got.get("rows") or []
        out += [[v.get("value") for v in r.get("dimensionValues") or []] +
                [_number(v.get("value")) for v in r.get("metricValues") or []] for r in rows]
        if not rows or len(out) >= int(got.get("rowCount") or 0):
            return out
    raise ApiError(ERROR, f"runReport for {dimensions} has more than {MAX_PAGES * ROW_LIMIT} rows")


def prove(session, prop: str) -> str:
    """A one-row runReport (sessions for yesterday) on properties/<id>: the same Data API call and scope
    (analytics.readonly) the pull uses, so it proves this credential can read this property (a property it cannot
    read answers 403 PERMISSION_DENIED, no_access; a disabled API answers SERVICE_DISABLED). The Admin API's
    properties/<id> get would need a second API enabled in the Cloud project. The id goes into the URL path, so it
    must be the bare number the config holds; anything else is refused before any call."""
    from mseo.google_api import ERROR, ApiError

    if not PROPERTY_ID.fullmatch(str(prop)):
        raise ApiError(ERROR, f"accounts.ga4.id {prop!r} is not a GA4 property id (digits only)")
    session.request("POST", f"{BASE}/properties/{prop}:runReport", PROOF_BODY)
    return prop


def fetch(session, ws, prop: str, period: dict) -> tuple[dict, list[dict]]:
    traffic = _report(session, prop, period, ["date", CHANNEL], TRAFFIC_METRICS, {})
    rows = [{"date": dt.datetime.strptime(d, "%Y%m%d").date().isoformat(), "channel": ch,
             **dict(zip(TRAFFIC_METRICS, vals, strict=True))} for d, ch, *vals in traffic]
    rows.sort(key=lambda r: (r["date"], r["channel"]))
    overall = _report(session, prop, period, [], TOTALS_METRICS, {})
    by_channel = _report(session, prop, period, [CHANNEL], TOTALS_METRICS, {})
    totals = [{"channel": "", **dict(zip(TOTALS_METRICS, overall[0] if overall else [0] * len(TOTALS_METRICS),
                                         strict=True))}]
    totals += sorted(({"channel": ch, **dict(zip(TOTALS_METRICS, vals, strict=True))} for ch, *vals in by_channel),
                     key=lambda r: r["channel"])
    extras = {}
    for table in ga4.extra_tables(ws):
        dims, mets, fields, more = EXTRA[table]
        extras[table] = [dict(zip(fields, r, strict=True)) for r in _report(session, prop, period, dims, mets, more)]
    return {"start": period["start"], "end": period["end"], "rows": rows, "totals": totals, "extras": extras}, []


def write(parsed: dict, run_dir) -> list[dict]:
    files = ga4.write(parsed, run_dir)
    files.append(write_table(run_dir, TOTALS_FILE, TOTALS_FIELDS, parsed["totals"]))
    for table, rows in parsed["extras"].items():
        files += ga4.EXTRA[table]["write"]({"rows": rows}, run_dir)
    return files


def coverage(parsed: dict) -> tuple[str | None, str | None]:
    """The asked range when any row came back: GA4 omits days without sessions, so the range itself is the
    coverage (as the UI export's own Start date / End date lines are)."""
    return (parsed["start"], parsed["end"]) if parsed["rows"] else (None, None)
