"""Search Console by the Search Analytics API: the same tables, files and columns as the Performance export
(`search_console.TABLES`), one query per table.

Account proof: the credential's site list (GET /sites) holds `accounts.search_console.id` with a verified permission.
Values are normalized to what the export parser stores: CTR a fraction rounded to 6 places (the export's '3.20%' is
0.032), device title case ('MOBILE' -> 'Mobile'). Countries stay the API's ISO 3166-1 alpha-3 codes ('usa'); the UI
export shows country names. The Search generative AI report has no API: it is not pulled here (a note in the record).
"""

from __future__ import annotations

import urllib.parse

from mseo.adapters import search_console

SOURCE = search_console.SOURCE
SEEN_VIA = "api:searchconsole.sites"
LAG_DAYS = search_console.LAG_DAYS
BASE = "https://www.googleapis.com/webmasters/v3"
DIMENSIONS = {"dates": "date", "queries": "query", "pages": "page", "countries": "country", "devices": "device",
              "search_appearance": "searchAppearance"}
ROW_LIMIT = 25000  # the API's most rows per call
MAX_PAGES = 40  # 1,000,000 rows per table; past that the table is marked truncated
NO_ACCESS_LEVELS = ("siteUnverifiedUser",)
GENERATIVE_AI_NOTE = ("the Search generative AI report has no API; it is pulled only by the browser adapter")


def prove(session, site: str) -> str:
    """The site, when the credential's site list holds it with access; else ApiError no_access."""
    from mseo.google_api import NO_ACCESS, ApiError

    entries = session.request("GET", f"{BASE}/sites").get("siteEntry") or []
    level = next((e.get("permissionLevel") for e in entries if e.get("siteUrl") == site), None)
    if level is None:
        raise ApiError(NO_ACCESS, f"the authorized Google account's Search Console sites do not include {site}")
    if level in NO_ACCESS_LEVELS:
        raise ApiError(NO_ACCESS, f"the authorized Google account is not verified for {site} ({level})")
    return site


def _value(dimension: str, key: str) -> str:
    return key.title() if dimension == "device" else key


def _table(session, site: str, period: dict, dimension: str) -> tuple[list[dict], bool]:
    """(rows in the export's shape, truncated) for one dimension, paged by startRow."""
    url = f"{BASE}/sites/{urllib.parse.quote(site, safe='')}/searchAnalytics/query"
    key = search_console.TABLES[next(t for t, d in DIMENSIONS.items() if d == dimension)][2]
    rows: list[dict] = []
    for page in range(MAX_PAGES):
        got = session.request("POST", url, {"startDate": period["start"], "endDate": period["end"],
                                            "dimensions": [dimension], "type": "web", "dataState": "all",
                                            "rowLimit": ROW_LIMIT, "startRow": page * ROW_LIMIT}).get("rows") or []
        rows += [{key: _value(dimension, r["keys"][0]), "clicks": r.get("clicks", 0),
                  "impressions": r.get("impressions", 0), "ctr": round(float(r.get("ctr", 0)), 6),
                  "position": round(float(r.get("position", 0)), 6)} for r in got]
        if len(got) < ROW_LIMIT:
            return rows, False
    return rows, True


def fetch(session, ws, site: str, period: dict) -> tuple[dict, list[dict]]:
    """(parsed tables as search_console.parse_zip returns them, record checks)."""
    tables, truncated = {}, {}
    for table, dimension in DIMENSIONS.items():
        tables[table], truncated[table] = _table(session, site, period, dimension)
    if "dates" in tables:
        tables["dates"].sort(key=lambda r: r["date"])
    parsed = {"tables": tables, "truncated": truncated, "dates": [r["date"] for r in tables["dates"]]}
    checks = [{"table": t, "status": "skipped", "note": GENERATIVE_AI_NOTE} for t in search_console.extra_tables(ws)]
    return parsed, checks


def write(parsed: dict, run_dir) -> list[dict]:
    return search_console.write(parsed, run_dir)


def coverage(parsed: dict) -> tuple[str | None, str | None]:
    return search_console.coverage(parsed)
