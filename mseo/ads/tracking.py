"""`mseo ads tracking`: the conversion-tracking gate, over the sheet's
conversion_actions table and the campaigns' call counts. Optimizing on bad conversion data is worse than not
optimizing, so a fail here blocks the action plan.

Every rule comes from customer.json `ads.tracking`: phone_calls, ga4_import, enhanced_conversions, primary_actions,
secondary_actions, removed_actions, and the opt-in GA4 and site checks in `ga4_audit` (ga4_rules, ga4_key_events,
site_markers). Names in primary_actions are deliberate: a GA4 import or a shared category they cover does not fail.
Enhanced conversions: a Google Ads API run holds the account's conversion tracking setting (tracking_setting.csv),
and the check passes or fails on its effective_enablement_setting; a Sheet run has no such table, so the check is
`unchecked` with the UI path (the gate ignores `unchecked`)."""

from __future__ import annotations

import io
import csv
import datetime as dt
from collections.abc import Mapping

from mseo.adapters import google_ads_api
from mseo.ads import ga4_audit, tables
from mseo.fsutil import sha256_file
from mseo.fsutil import write_json_atomic
from mseo.report import one_line
from mseo.run import record as record_mod
from mseo import fsutil

SCHEMA_VERSION = "mseo.tracking/1"
ENABLED = "ENABLED"
GA4_TYPE = "GOOGLE_ANALYTICS_4"  # conversion_action.type of a GA4 import (GOOGLE_ANALYTICS_4_*); the API reports it
GA4_ORIGIN = "GOOGLE_ANALYTICS"  # with origin WEBSITE, so the type is the reliable mark; an origin match still counts
SMART_TYPE = "SMART_CAMPAIGN_"  # conversion_action.type of the actions a Smart campaign creates
SMART_CHANNEL = "SMART"  # campaign.advertising_channel_type of a Smart campaign
NO_CAMPAIGN_ROWS = ("the sheet has no Smart campaign row while Smart campaign conversion actions are enabled; the Ads Script's "
                    "campaign report does not cover Smart campaigns, so this cannot be read from the sheet: check it in "
                    "the Ads UI")
CALL_MARK = "CALL"  # AD_CALL, WEBSITE_CALL, CLICK_TO_CALL types and PHONE_CALL_LEAD category all carry it
TRUE_WORDS = ("true", "1", "yes")
ENHANCED_UI = "Goals > Conversions > Settings > Enhanced conversions (web and leads) in the Ads UI"
ENHANCED_ON = "ON"  # customer.conversion_tracking_setting.effective_enablement_setting


def _true(v) -> bool:
    return str(v or "").strip().lower() in TRUE_WORDS


def _enabled(actions: list[dict]) -> list[dict]:
    return [a for a in actions if (a.get("status") or "").upper() == ENABLED]


def _primary(actions: list[dict]) -> list[dict]:
    return [a for a in _enabled(actions) if _true(a.get("primary"))]


def _counted(a: dict) -> bool:
    """In the Conversions column (include_in_conversions_metric). A row without the column counts, as before."""
    v = a.get("in_conversions")
    return v in (None, "") or _true(v)


def _is_call(a: dict) -> bool:
    return CALL_MARK in f"{a.get('type', '')} {a.get('category', '')}".upper()


def _is_ga4(a: dict) -> bool:
    return (a.get("type") or "").upper().startswith(GA4_TYPE) or (a.get("origin") or "").upper().startswith(GA4_ORIGIN)


def smart_blind(actions: list[dict], campaigns: list[dict]) -> bool:
    """No Smart campaign row, yet enabled Smart campaign actions: the account runs a Smart campaign the script cannot
    see, so the sheet's totals leave out its spend even when other campaigns have rows. Without those actions the
    rows are the whole account, and the call checks judge them as before."""
    seen = any((c.get("campaign_type") or "").upper() == SMART_CHANNEL for c in campaigns)
    return not seen and any((a.get("type") or "").upper().startswith(SMART_TYPE) for a in _enabled(actions))


def _check(name: str, status: str, detail: str, evidence: list[dict] | None = None) -> dict:
    return {"name": name, "status": status, "detail": detail, "evidence": evidence or []}


def _enhanced(cfg: dict, setting: dict | None) -> dict:
    """setting: the API run's tracking_setting row, or None when the run has none (the Sheet fallback)."""
    if not cfg["enhanced_conversions"]:
        return _check("enhanced_conversions", "pass", "not expected (ads.tracking.enhanced_conversions)")
    if setting is None:
        return _check("enhanced_conversions", "unchecked",
                      f"not readable from the sheet; confirm by hand at {ENHANCED_UI}")
    effective = (setting.get("enhanced_conversions") or "").strip().upper()
    if effective == ENHANCED_ON:
        return _check("enhanced_conversions", "pass", "enhanced conversions are on (Google Ads API)", [setting])
    return _check("enhanced_conversions", "fail",
                  f"enhanced conversions are {effective or 'not set'} in the account (Google Ads API); turn them on "
                  f"at {ENHANCED_UI}", [setting])


def checks(actions: list[dict], campaigns: list[dict], cfg: dict, setting: dict | None = None) -> list[dict]:
    """setting: the account's conversion tracking setting from a Google Ads API run, or None."""
    out = []
    primary = _primary(actions)
    # 1. a primary phone-call action
    if cfg["phone_calls"]:
        calls = [a for a in primary if _is_call(a)]
        out.append(_check("phone_call_primary", "pass" if calls else "fail",
                          f"{len(calls)} primary phone-call action(s)" if calls else
                          "no enabled primary phone-call conversion action; calls from ads are not counted as conversions",
                          calls))
    else:
        out.append(_check("phone_call_primary", "pass", "phone calls are not a conversion for this account (ads.tracking.phone_calls)"))
    # 2. GA4 imports are secondary
    if cfg["ga4_import"]:
        ga4 = [a for a in _enabled(actions) if _is_ga4(a)]
        named = set(cfg["primary_actions"])
        ga4_primary = [a for a in ga4 if _true(a.get("primary")) and a["name"] not in named]
        if not ga4:
            out.append(_check("ga4_imports_secondary", "fail", "no enabled GA4-imported conversion action (type GOOGLE_ANALYTICS_4*)"))
        elif ga4_primary:
            out.append(_check("ga4_imports_secondary", "fail",
                              f"{len(ga4_primary)} GA4 import(s) are primary and double count with the Ads actions",
                              ga4_primary))
        else:
            out.append(_check("ga4_imports_secondary", "pass", f"{len(ga4)} GA4 import(s), all secondary or named in "
                              "ads.tracking.primary_actions", ga4))
    else:
        out.append(_check("ga4_imports_secondary", "pass", "no GA4 import expected (ads.tracking.ga4_import)"))
    # 3. configured names are primary
    names = list(cfg["primary_actions"])
    if names:
        by_name = {a["name"]: a for a in _enabled(actions)}
        wrong = [n for n in names if n not in by_name or not _true(by_name[n].get("primary"))]
        out.append(_check("primary_actions", "fail" if wrong else "pass",
                          "not primary or not enabled: " + ", ".join(wrong) if wrong else
                          f"all {len(names)} configured action(s) are primary", [by_name[n] for n in names if n in by_name]))
    else:
        out.append(_check("primary_actions", "pass", "no names configured (ads.tracking.primary_actions)"))
    # 4. one primary per category
    by_cat: dict[str, list[dict]] = {}
    for a in (a for a in primary if _counted(a)):  # left out of Conversions: no double count in that column or in bidding
        by_cat.setdefault((a.get("category") or "").upper(), []).append(a)
    doubled = {c: rows for c, rows in by_cat.items() if len(rows) > 1}
    # two primary call actions (a call asset and a website call, say) count the same lead class twice at worst, and
    # Google counts calls once per click: a warning. Any other shared category double counts and fails.
    named = set(cfg["primary_actions"])  # two named forms (contact and estimate) are two leads, not one counted twice
    hard = {c for c, rows in doubled.items() if CALL_MARK not in c and not all(a["name"] in named for a in rows)}
    if not doubled:
        status, detail = "pass", f"{len(by_cat)} primary categor{'y' if len(by_cat) == 1 else 'ies'}, one action each"
    elif hard:
        # a category that holds only named actions is deliberate and is left out; a shared call category is named
        status, detail = "fail", "two or more primary actions share a category (double counting): " + \
            ", ".join(sorted(c for c in doubled if c in hard or CALL_MARK in c))
    elif any(CALL_MARK in c for c in doubled):
        status, detail = "warn", "two or more primary phone-call actions share a category: " + \
            ", ".join(sorted(c for c in doubled if CALL_MARK in c)) + "; calls may be counted by more than one action"
    else:
        status, detail = "pass", "shared categories hold only actions named in ads.tracking.primary_actions: " + \
            ", ".join(sorted(doubled))
    out.append(_check("one_primary_per_category", status, detail, [a for rows in doubled.values() for a in rows]))
    # 5. named actions that must stay secondary, or stay removed
    by_name = {a["name"]: a for a in _enabled(actions)}
    second = list(cfg.get("secondary_actions") or [])
    bad = [n for n in second if n in by_name and _true(by_name[n].get("primary"))]
    out.append(_check("secondary_actions", "fail" if bad else "pass",
                      "primary but must be secondary (they overlap the primary actions): " + ", ".join(bad) if bad else
                      f"{len(second)} configured action(s) are secondary or absent", [by_name[n] for n in bad]))
    gone = list(cfg.get("removed_actions") or [])
    back = [n for n in gone if n in by_name]
    out.append(_check("removed_actions", "fail" if back else "pass",
                      "enabled but must stay removed: " + ", ".join(back) if back else
                      f"{len(gone)} configured action(s) are not enabled", [by_name[n] for n in back]))
    # 6. enhanced conversions: from the API's tracking setting, unchecked without it
    out.append(_enhanced(cfg, setting))
    # 7. calls reported this week
    total_calls = sum(c.get("calls") or 0 for c in campaigns)
    if cfg["phone_calls"] and smart_blind(actions, campaigns):
        out.append(_check("call_volume", "unchecked", NO_CAMPAIGN_ROWS))
    elif cfg["phone_calls"] and total_calls == 0:
        out.append(_check("call_volume", "warn", "campaigns report 0 phone calls this week: check the call asset is live"))
    else:
        out.append(_check("call_volume", "pass", f"{int(total_calls)} phone call(s) reported by the campaigns"))
    return out


# ---------------------------------------------------------------- repairs (conversion_setting batch items)

MIN_CALL_SECONDS = 60  # a call shorter than this is rarely a lead; Google's own default for call conversions
CALL_LENGTH_TYPES = ("AD_CALL", "WEBSITE_CALL")  # actions whose call length mseo sets
SMART_TAP, SMART_CALLS = "SMART_CAMPAIGN_AD_CLICKS_TO_CALL", "SMART_CAMPAIGN_TRACKED_CALLS"
ONE, MANY = "ONE_PER_CLICK", "MANY_PER_CLICK"


def _seconds(v) -> int | None:
    text = str(v if v is not None else "").strip()
    return int(text) if text.isdigit() else None


def repairs(actions: list[dict], cfg: dict) -> list[dict]:
    """The conversion settings mseo proposes so each lead is counted once, one dict per action that needs a change:
    {name, resource_name (None from a Sheet pull), before, after, evidence, expected, fixes (the gate check the
    change repairs, None for call hygiene)}. An action named in ads.tracking.primary_actions is never changed.

    - a primary GA4 import (when GA4 imports are expected) beside a primary Google Ads action of the same category:
      secondary; the Ads action counts the lead already. The only action counting a kind of lead stays primary.
    - a primary Smart campaign tap on the call button while the Smart campaign's tracked calls are primary: secondary;
      the tap is counted again as the call
    - a primary call-asset or website call action: counted once per click, and a call length of MIN_CALL_SECONDS
      when Google reports a shorter one (left alone when the pull has no call length)"""
    primary = _primary(actions)
    smart_calls = any((a.get("type") or "").upper() == SMART_CALLS for a in primary)
    named = set(cfg.get("primary_actions") or [])
    ads_categories = {(a.get("category") or "").upper() for a in primary if not _is_ga4(a) and _counted(a)}
    out = []
    for a in primary:
        kind = (a.get("type") or "").upper()
        before, after, why, fixes = {}, {}, None, None
        if a.get("name") in named:
            continue  # the operator named it primary (ads.tracking.primary_actions)
        if cfg.get("ga4_import") and _is_ga4(a):
            if (a.get("category") or "").upper() not in ads_categories:
                continue  # the only action counting this kind of lead: demoting it would stop counting those leads
            before, after, fixes = {"primary": True}, {"primary": False}, "ga4_imports_secondary"
            why = "each lead counted once: the GA4 import becomes secondary beside the Google Ads action"
        elif kind == SMART_TAP and smart_calls:
            before, after, fixes = {"primary": True}, {"primary": False}, "one_primary_per_category"
            why = "each call counted once: the tap on the call button becomes secondary beside the tracked call"
        elif kind in CALL_LENGTH_TYPES:
            if (a.get("counting_type") or "").upper() == MANY:
                before["counting_type"], after["counting_type"] = MANY, ONE
            seconds = _seconds(a.get("call_seconds"))
            if seconds is not None and seconds < MIN_CALL_SECONDS:
                before["call_seconds"], after["call_seconds"] = seconds, MIN_CALL_SECONDS
            why = (f"a lead is one call per click lasting at least {MIN_CALL_SECONDS} seconds" if after else None)
        if after:
            out.append({"name": a.get("name") or "", "resource_name": (a.get("resource_name") or "").strip() or None,
                        "before": before, "after": after, "evidence": [a], "expected": why, "fixes": fixes})
    return out


def side_rows(ws, run_id: str, file: str) -> list[dict] | None:
    """The rows of an API run's side table, when the run lists the file and its hash matches; else None (unknown)."""
    folder = ws.path("data", "runs", run_id)
    try:
        rec = record_mod.load(folder / record_mod.RECORD_FILE)
    except (OSError, ValueError):
        return None
    entry = next((f for f in rec.get("files") or [] if f["path"] == file), None)
    path = folder / file
    if entry is None or not path.is_file() or sha256_file(path, cap=fsutil.FILE_LIMIT) != entry["sha256"]:
        return None
    return list(csv.DictReader(io.StringIO(fsutil.read_regular_text(path), newline="")))


def tracking_setting(ws, run_id: str) -> dict | None:
    """The tracking_setting row of an API run, or None when it has none that can be trusted (side_rows)."""
    rows = side_rows(ws, run_id, google_ads_api.TRACKING_FILE)
    return rows[0] if rows else None


def _plain(value):
    """The frozen config as JSON-ready dicts and lists."""
    if isinstance(value, Mapping):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def _ga4_and_site(ws, cfg: dict, ga4_reader, fetch) -> list[dict]:
    from mseo.google_api import ApiError
    from mseo.workspace import ConfigInvalid

    out = []
    if ga4_audit.wanted(cfg):
        try:
            rules, counts = (ga4_reader or ga4_audit.live_reader)(ws)
        except ApiError as exc:
            out += ga4_audit.unchecked(cfg, f"GA4 could not be read: {exc}")
        except (ConfigInvalid, LookupError, ValueError, TypeError) as exc:
            # no GA4 account in the config, or an answer in a shape the reader does not know: the gate must not
            # crash on an opt-in read, or the weekly job loses its report
            out += ga4_audit.unchecked(cfg, f"GA4 could not be read: {type(exc).__name__}: {exc}")
        else:
            out += ga4_audit.checks(rules, counts, cfg)
    if cfg.get("site_markers"):
        out += ga4_audit.site_checks(ws.config["business"]["site"], cfg, fetch or ga4_audit.live_fetch)
    return out


def gate(ws, week: str, *, now: dt.datetime | None = None, ga4_reader=None, fetch=None) -> dict:
    """ga4_reader(ws) -> (rules, counts) and fetch(url) -> body are injectable; by default the live APIs and site."""
    data = tables.load_week(ws, week)
    cfg = ws.config["ads"]["tracking"]
    result = checks(data["tables"]["conversion_actions"], data["tables"]["campaigns"], cfg,
                    tracking_setting(ws, data["run_id"]))
    result += _ga4_and_site(ws, cfg, ga4_reader, fetch)
    status = "fail" if any(c["status"] == "fail" for c in result) else "pass"
    out = {"schema_version": SCHEMA_VERSION, "workspace": ws.slug, "week": week, "account": ws.account(tables.sheet.SOURCE),
           "run_id": data["run_id"], "checked": record_mod.utc(now or dt.datetime.now(dt.timezone.utc)),
           "config": _plain(cfg), "checks": result, "status": status}
    write_json_atomic(ws.path("data", "weeks", f"{week}.tracking.json"), out)
    return out


def lines(out: dict) -> list[str]:
    """The gate as terminal lines. A detail can hold text a remote site chose (a failed page's final address), so every
    line goes through one_line: no control byte reaches the terminal (security audit 2026-12-06)."""
    head = [f"tracking gate {out['workspace']} {out['week']}: {out['status'].upper()} (run {out['run_id']})"]
    body = [f"- {c['name']}: {c['status']} - {c['detail']}" for c in out["checks"]]
    return [one_line(line, None) for line in head + body]
