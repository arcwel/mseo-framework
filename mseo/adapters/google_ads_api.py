"""Google Ads by the Google Ads API (googleAds:search): the ten tables of the Scripts Sheet path, same files and columns
(`google_ads_sheet.TABLES`), from the same GAQL the account's Ads Script runs.

The credential is mseo.<slug>.google_ads_api ({client_id, client_secret, refresh_token, customer_id, optional
login_customer_id}), written by `mseo auth google-ads`; no developer token since 2026-09-09. Account proof: the
customer resource answered for `accounts.google_ads.id` and names that same ID. Unlike Ads Scripts, the API reports a
Smart campaign, so the totals need no Report Editor pull. A side table whose query fails is written empty and named in
the `script_errors` check (the run is then incomplete), as the script's `_errors` tab does; a failed campaigns query
fails the pull. The applied_log tab exists only in the Sheet, so an API run carries none.

An API run adds what only the API can give: the resource names `ads.mutate` targets (API_EXTRA, appended to the API's
SELECT and written as extra CSV columns; `google_ads_sheet.TABLES` is unchanged) and the account's conversion
tracking setting (tracking_setting.csv, read by the enhanced_conversions check). `write_probe` proves the credential
may write, with a validate-only budget mutate that changes nothing.
"""

from __future__ import annotations

import datetime as dt
import os
import re

from mseo.adapters import google_ads_sheet as sheet

SOURCE = sheet.SOURCE
SEEN_VIA = "api:googleads.search"
LAG_DAYS = sheet.LAG_DAYS
CREDENTIAL = "google_ads_api"
RELOGIN = "run `mseo auth google-ads --workspace {slug}`"  # reuses the stored client and account ids
VERSION = "v26"  # newest major in the Google Ads API release notes on 2026-11-17
BASE = f"https://googleads.googleapis.com/{VERSION}"
MAX_PAGES = 50  # 10,000 rows a page
SEARCH_TERMS_DAYS = 30  # search terms need a longer window than one week, as in the script
CHANGE_LIMIT = 2000
CHANGE_DAYS = 30  # Google keeps change events for the last 30 days; an older range fails the query
GEO_CHUNK = 200
# REST JSON leaves zero values out; these are written 0, as the script writes them. Impression shares and the quality
# score stay blank when absent: for them a missing value means not reported, not zero.
DEFAULT_ZERO = ("metrics.cost_micros", "metrics.clicks", "metrics.impressions", "metrics.conversions",
                "metrics.conversions_value", "metrics.phone_calls", "metrics.ctr", "metrics.average_cpc",
                "campaign_budget.amount_micros", "segments.hour")
# table -> the columns the query selects, when they differ from the table's own (names resolved after the query)
SELECT = {
    "locations": ["campaign.name", "geographic_view.country_criterion_id", "geographic_view.location_type",
                  "segments.geo_target_city", "segments.geo_target_state", "metrics.cost_micros", "metrics.clicks",
                  "metrics.impressions", "metrics.conversions"],
    "change_history": ["change_event.change_date_time", "change_event.user_email", "change_event.change_resource_type",
                       "change_event.resource_change_operation", "change_event.client_type", "change_event.campaign"],
}
# table -> (GAQL field, CSV column, kind) appended to the API's SELECT only: the resource names ads.mutate targets
API_EXTRA: dict[str, list[tuple[str, str, str]]] = {
    "campaigns": [("campaign.resource_name", "resource_name", "text"),
                  ("campaign.campaign_budget", "budget_resource_name", "text")],
    "ad_groups": [("ad_group.resource_name", "resource_name", "text")],
    "keywords": [("ad_group_criterion.resource_name", "resource_name", "text")],
    # what a conversion_setting repair targets and its drift check reads (mseo.ads.tracking.repairs)
    "conversion_actions": [("conversion_action.resource_name", "resource_name", "text"),
                           ("conversion_action.phone_call_duration_seconds", "call_seconds", "text")],
}
# the account's conversion tracking setting; an API-only side table (the Sheet path has no equivalent)
TRACKING_TABLE = "tracking_setting"
TRACKING_FILE = f"{TRACKING_TABLE}.csv"
TRACKING_SPEC = [("customer.conversion_tracking_setting.effective_enablement_setting", "enhanced_conversions", "text"),
                 ("customer.conversion_tracking_setting.enablement_setting", "enablement_setting", "text"),
                 ("customer.conversion_tracking_setting.accepted_customer_data_terms", "accepted_customer_data_terms",
                  "flag"),
                 ("customer.conversion_tracking_setting.conversion_tracking_status", "conversion_tracking_status",
                  "text")]
# the campaign negative keywords already in place; API-only too: propose never asks for one a campaign has
NEGATIVES_TABLE = "campaign_negatives"
NEGATIVES_FILE = f"{NEGATIVES_TABLE}.csv"
NEGATIVES_SPEC = [("campaign.resource_name", "campaign_resource_name", "text"),
                  ("campaign_criterion.keyword.text", "text", "text"),
                  ("campaign_criterion.keyword.match_type", "match_type", "text")]
SIDE_TABLES = {TRACKING_TABLE: TRACKING_SPEC, NEGATIVES_TABLE: NEGATIVES_SPEC}
PROBE_QUERY = ("SELECT campaign_budget.resource_name, campaign_budget.amount_micros FROM campaign "
               "WHERE campaign.status = 'ENABLED' LIMIT 1")
_CAMPAIGN_RESOURCE = re.compile(r"/campaigns/(\d+)$")


def _between(start: str, end: str) -> str:
    return f"segments.date BETWEEN '{start}' AND '{end}'"


def _today() -> dt.date:
    env = os.environ.get("MSEO_TODAY")
    return dt.date.fromisoformat(env) if env else dt.date.today()


def change_window(period: dict, today: dt.date | None = None) -> tuple[str, str] | None:
    """The part of the period Google still keeps change events for; None when all of it is older."""
    # one day of margin: this Mac's date can be a day behind the account's timezone, and Google counts from its own now
    oldest = ((today or _today()) - dt.timedelta(days=CHANGE_DAYS - 2)).isoformat()
    start = max(period["start"], oldest)
    return (start, period["end"]) if start <= period["end"] else None


def queries(period: dict) -> dict[str, str | None]:
    """table -> GAQL, as templates/ads/mseo-report-export.gs builds them. change_history is None when the whole
    period is older than Google keeps change events: the table is then written empty, not failed."""
    start, end = period["start"], period["end"]
    terms_start = (dt.date.fromisoformat(end) - dt.timedelta(days=SEARCH_TERMS_DAYS - 1)).isoformat()
    week = _between(start, end)
    window = change_window(period)

    def cols(name):
        return ", ".join(SELECT.get(name) or [g for g, _, _ in spec(name)])

    return {
        "campaigns": f"SELECT {cols('campaigns')} FROM campaign WHERE {week} AND campaign.status != 'REMOVED'",
        "ad_groups": f"SELECT {cols('ad_groups')} FROM ad_group WHERE {week} AND ad_group.status != 'REMOVED'",
        "keywords": f"SELECT {cols('keywords')} FROM keyword_view WHERE {week} "
                    "AND ad_group_criterion.status != 'REMOVED'",
        "search_terms": f"SELECT {cols('search_terms')} FROM search_term_view WHERE {_between(terms_start, end)}",
        "assets": f"SELECT {cols('assets')} FROM ad_group_ad_asset_view WHERE {week}",
        "locations": f"SELECT {cols('locations')} FROM geographic_view WHERE {week}",
        "ad_schedule": f"SELECT {cols('ad_schedule')} FROM campaign WHERE {week}",
        "change_history": (f"SELECT {cols('change_history')} FROM change_event WHERE change_event.change_date_time "
                           f"BETWEEN '{window[0]} 00:00:00' AND '{window[1]} 23:59:59' "
                           f"ORDER BY change_event.change_date_time LIMIT {CHANGE_LIMIT}") if window else None,
        "conversion_actions": f"SELECT {cols('conversion_actions')} FROM conversion_action "
                              "WHERE conversion_action.status != 'REMOVED'",
        "budgets": f"SELECT {cols('budgets')} FROM campaign WHERE campaign.status = 'ENABLED'",
        TRACKING_TABLE: f"SELECT {cols(TRACKING_TABLE)} FROM customer",
        NEGATIVES_TABLE: f"SELECT {cols(NEGATIVES_TABLE)} FROM campaign_criterion WHERE campaign.status = 'ENABLED' "
                         "AND campaign_criterion.type = 'KEYWORD' AND campaign_criterion.negative = TRUE",
    }


def spec(name: str) -> list[tuple[str, str, str]]:
    """The columns an API run writes for one table: the sheet table's, then its API_EXTRA columns."""
    if name in SIDE_TABLES:
        return SIDE_TABLES[name]
    return sheet.TABLES[name] + API_EXTRA.get(name, [])


def fields(name: str) -> list[str]:
    return [out for _, out, _ in spec(name)]


def _camel(part: str) -> str:
    head, *rest = part.split("_")
    return head + "".join(w.title() for w in rest)


def field(row: dict, path: str):
    """A GAQL field ('ad_group_criterion.keyword.text') from one REST result (camelCase keys); None when absent."""
    cur = row
    for part in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(_camel(part))
    return cur


def _cell(row: dict, path: str, kind: str):
    """One value in the form the sheet adapter parses into: text, 'true'/'false', currency units, a number."""
    v = field(row, path)
    if kind == "flag":
        return "true" if v is True or str(v).lower() == "true" else "false"
    if kind == "text":
        return "" if v is None else str(v).strip()  # the sheet adapter strips every cell
    if v is None:
        if path not in DEFAULT_ZERO:
            return None
        v = 0
    n = float(v)
    if kind == "micros":
        return round(n / sheet.MICROS, 2)
    return int(n) if n == int(n) else n


def search(session, customer: str, query: str) -> list[dict]:
    """Every result row of one GAQL query, paged by nextPageToken."""
    from mseo.google_api import ERROR, ApiError

    url, out, token = f"{BASE}/customers/{customer}/googleAds:search", [], None
    for _ in range(MAX_PAGES):
        got = session.request("POST", url, {"query": query, **({"pageToken": token} if token else {})})
        out += got.get("results") or []
        token = got.get("nextPageToken")
        if not token:
            return out
    raise ApiError(ERROR, f"a query answered more than {MAX_PAGES} pages; nothing was kept")


def _digits(account) -> str:
    return re.sub(r"\D", "", str(account or ""))


def _manager(session) -> None:
    manager = _digits(session.credential.get("login_customer_id"))
    if manager:
        session.headers["login-customer-id"] = manager


def prove(session, expected) -> str:
    """The customer ID, when the customer resource answers for accounts.google_ads.id and names that ID."""
    from mseo.google_api import ERROR, NO_ACCESS, ApiError

    customer = _digits(expected)
    if len(customer) != 10:
        raise ApiError(ERROR, f"accounts.google_ads.id {expected!r} is not a 10-digit Google Ads customer ID")
    _manager(session)
    rows = search(session, customer, "SELECT customer.id, customer.descriptive_name FROM customer")
    if not rows:
        raise ApiError(NO_ACCESS, f"the Google Ads API answered no customer row for {customer}")
    return _digits(field(rows[0], "customer.id"))


def _geo_names(session, customer: str, resources: set[str]) -> dict[str, str]:
    ids, out = sorted(r for r in resources if r), {}
    for i in range(0, len(ids), GEO_CHUNK):
        chunk = ", ".join(f"'{r}'" for r in ids[i:i + GEO_CHUNK] if re.fullmatch(r"geoTargetConstants/\d+", r))
        if not chunk:
            continue
        for r in search(session, customer, "SELECT geo_target_constant.resource_name, geo_target_constant.name FROM "
                                           f"geo_target_constant WHERE geo_target_constant.resource_name IN ({chunk})"):
            out[field(r, "geo_target_constant.resource_name")] = field(r, "geo_target_constant.name") or ""
    return out


def _campaign_names(session, customer: str) -> dict[str, str]:
    return {str(field(r, "campaign.id")): field(r, "campaign.name") or ""
            for r in search(session, customer, "SELECT campaign.id, campaign.name FROM campaign")}


def _rows(session, customer: str, name: str, query: str) -> list[dict]:
    raw = search(session, customer, query)
    spec_ = spec(name)
    if name == "locations":
        names = _geo_names(session, customer, {field(r, p) or "" for r in raw
                                               for p in ("segments.geo_target_city", "segments.geo_target_state")})
        derived = {"city_name": "segments.geo_target_city", "state_name": "segments.geo_target_state"}
        return [{out: (names.get(field(r, derived[g]) or "", "") if g in derived else _cell(r, g, kind))
                 for g, out, kind in spec_} for r in raw]
    if name == "change_history":
        names = _campaign_names(session, customer) if raw else {}

        def campaign(r):
            res = field(r, "change_event.campaign") or ""
            m = _CAMPAIGN_RESOURCE.search(res)
            return names.get(m.group(1), res) if m else res

        return [{out: (campaign(r) if g == "campaign.name" else _cell(r, g, kind)) for g, out, kind in spec_}
                for r in raw]
    return [{out: _cell(r, g, kind) for g, out, kind in spec_} for r in raw]


def fetch(session, ws, expected, period: dict) -> tuple[dict, list[dict]]:
    """(parsed tables in google_ads_sheet.parse_all's shape, record checks)."""
    from mseo.google_api import ERROR, ApiError

    customer = _digits(expected)
    parsed, errors = {}, []
    for name, query in queries(period).items():
        try:
            rows = _rows(session, customer, name, query) if query else []
        except ApiError as exc:
            if exc.status != ERROR or name == "campaigns":  # access or sign-in, or the totals themselves
                raise
            errors.append({"table": name, "error": str(exc)})
            if name == NEGATIVES_TABLE:
                continue  # no file means unknown; an empty one would say no campaign has a negative
            rows = []
        parsed[name] = {"table": name, "customer_id": customer, "start": period["start"], "end": period["end"],
                        "rows": rows}
    detail = (f"{len(errors)} table(s) failed in the Google Ads API: " + ", ".join(e["table"] for e in errors)
              if errors else "every table was answered by the Google Ads API")
    check = {"name": sheet.SCRIPT_ERRORS_CHECK, "status": "fail" if errors else "pass", "detail": detail,
             "evidence": errors}
    return parsed, [check]


def write(parsed: dict, run_dir) -> list[dict]:
    """The ten sheet tables (with their API_EXTRA columns), then each side table that was queried and answered."""
    names = list(sheet.TABLES) + [t for t in SIDE_TABLES if t in parsed]
    return [sheet.write_table(run_dir, f"{name}.csv", fields(name), parsed[name]["rows"]) for name in names]


def coverage(parsed: dict) -> tuple[str | None, str | None]:
    """The asked period when any sheet table holds a row; (None, None) when the account answered nothing at all. The
    tracking setting is an account setting, not activity in the period, so it does not count."""
    tables = {k: v for k, v in parsed.items() if k in sheet.TABLES}
    if not any(t["rows"] for t in tables.values()):
        return None, None
    return sheet.coverage(tables)


def write_probe(session, customer) -> dict:
    """{ok, detail}: may this credential write to the account? Reads one enabled campaign budget, then sends a
    CampaignBudgetService mutate setting it to its current amount_micros with validateOnly, so nothing changes."""
    from mseo.google_api import ApiError

    cid = _digits(customer)
    if len(cid) != 10:
        return {"ok": False, "detail": f"{customer!r} is not a 10-digit Google Ads customer ID"}
    _manager(session)
    try:
        rows = search(session, cid, PROBE_QUERY)
        if not rows:
            return {"ok": False, "detail": "no enabled campaign budget to probe; the write check needs one"}
        budget = field(rows[0], "campaign_budget.resource_name")
        amount = field(rows[0], "campaign_budget.amount_micros") or "0"
        body = {"operations": [{"update": {"resourceName": budget, "amountMicros": str(amount)},
                                "updateMask": "amountMicros"}], "validateOnly": True}
        session.request("POST", f"{BASE}/customers/{cid}/campaignBudgets:mutate", body)
    except ApiError as exc:
        return {"ok": False, "detail": f"the Google Ads API refused a validate-only budget update: {exc}"}
    return {"ok": True, "detail": f"a validate-only update of {budget} was accepted; nothing was changed"}
