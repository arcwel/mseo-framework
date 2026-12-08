"""The GA4 and site half of the conversion-tracking gate.

Ads imports GA4 key events, and those key events are usually GA4 event-create rules over `form_submit` or `click`.
A rule that matches nothing (one written on `page_path`, say, which the web tag never sends) leaves the
Ads action "Inactive" with nothing in the Ads tables to say why. These checks read the rules from the GA4 Admin API,
28 days of event counts from the Data API, and the pages the rules match on.

Every check is opt-in through customer.json `ads.tracking`: `ga4_rules`, `ga4_key_events`, `site_markers`. A read
that fails (quota, network) is `unchecked`, never `pass`."""

from __future__ import annotations

import datetime as dt
import urllib.parse

ADMIN = "https://analyticsadmin.googleapis.com"
DATA = "https://analyticsdata.googleapis.com/v1beta"
BANNED_FIELDS = ("page_path",)  # the gtag web tag sends page_location; a rule on page_path never matches
KEY_EVENT_DAYS = 28
RULE_CHECKS = ("ga4_rules", "ga4_rule_duplicates", "ga4_rule_parameters")
OK_STATUS = 200


def _check(name: str, status: str, detail: str, evidence: list | None = None) -> dict:
    return {"name": name, "status": status, "detail": detail, "evidence": evidence or []}


def wanted(cfg: dict) -> list[str]:
    """The GA4 check names this config asks for, in order."""
    return [*(RULE_CHECKS if cfg.get("ga4_rules") else ()), *(("ga4_key_events",) if cfg.get("ga4_key_events") else ())]


def unchecked(cfg: dict, why: str) -> list[dict]:
    return [_check(n, "unchecked", why) for n in wanted(cfg)]


def _matches(rule: dict, want: dict) -> bool:
    return any(c["field"] == want["field"] and want["value"].lower() in str(c["value"]).lower()
               for c in rule["conditions"])


def checks(rules: list[dict], counts: dict[str, int], cfg: dict) -> list[dict]:
    """rules: [{stream, event, conditions: [{field, comparison, value}]}]; counts: eventName -> eventCount (28 days)."""
    out = []
    expect = cfg.get("ga4_rules") or {}
    if expect:
        by_event: dict[str, list[dict]] = {}
        for r in rules:
            by_event.setdefault(r["event"], []).append(r)
        wrong = []
        for event, conds in expect.items():
            got = by_event.get(event, [])
            if not got:
                wrong.append(f"{event} (no rule)")
            elif not any(all(_matches(r, c) for c in conds) for r in got):
                wrong.append(f"{event} (wants " + ", ".join(f"{c['field']} ~ {c['value']}" for c in conds) + ")")
        out.append(_check("ga4_rules", "fail" if wrong else "pass",
                          "rules missing or not matching: " + "; ".join(wrong) if wrong else
                          f"all {len(expect)} configured rule(s) match", [r for e in expect for r in by_event.get(e, [])]))
        dups = {e: rs for e, rs in by_event.items() if len(rs) > 1}
        out.append(_check("ga4_rule_duplicates", "fail" if dups else "pass",
                          "more than one rule creates: " + ", ".join(sorted(dups)) + " (each fires, so the event counts "
                          "twice)" if dups else f"{len(by_event)} rule event(s), one rule each",
                          [r for rs in dups.values() for r in rs]))
        banned = [r for r in rules if any(c["field"] in BANNED_FIELDS for c in r["conditions"])]
        out.append(_check("ga4_rule_parameters", "fail" if banned else "pass",
                          "rules on a parameter the web tag does not send (" + ", ".join(BANNED_FIELDS) + "): " +
                          ", ".join(r["event"] for r in banned) + "; use page_location" if banned else
                          "no rule uses " + ", ".join(BANNED_FIELDS), banned))
    keys = cfg.get("ga4_key_events") or []
    if keys:
        empty = [k for k in keys if not counts.get(k)]
        # a warning, not a fail: with the rules checked above, a quiet month is more often low volume than bad data
        out.append(_check("ga4_key_events", "warn" if empty else "pass",
                          f"no events in the last {KEY_EVENT_DAYS} days: " + ", ".join(empty) +
                          " (Ads marks the imported action Inactive; submit a test lead if the page gets traffic)" if empty else
                          f"all {len(keys)} key event(s) fired in the last {KEY_EVENT_DAYS} days",
                          [{"event": k, "count": counts.get(k, 0)} for k in keys]))
    return out


# ---------------------------------------------------------------- live GA4 reader

def _rules(session, prop: str) -> list[dict]:
    out = []
    streams = session.request("GET", f"{ADMIN}/v1beta/properties/{prop}/dataStreams").get("dataStreams") or []
    for s in streams:
        if s.get("type") != "WEB_DATA_STREAM":
            continue
        got = session.request("GET", f"{ADMIN}/v1alpha/{s['name']}/eventCreateRules").get("eventCreateRules") or []
        out += [{"stream": s["name"], "event": r.get("destinationEvent", ""),
                 "conditions": [{"field": c.get("field", ""), "comparison": c.get("comparisonType", ""),
                                 "value": c.get("value", "")} for c in r.get("eventConditions") or []]} for r in got]
    return out


def _counts(session, prop: str, today: dt.date) -> dict[str, int]:
    body = {"dateRanges": [{"startDate": (today - dt.timedelta(days=KEY_EVENT_DAYS)).isoformat(),
                            "endDate": today.isoformat()}],
            "dimensions": [{"name": "eventName"}], "metrics": [{"name": "eventCount"}], "limit": 10000}
    got = session.request("POST", f"{DATA}/properties/{prop}:runReport", body)
    return {r["dimensionValues"][0]["value"]: int(r["metricValues"][0]["value"]) for r in got.get("rows") or []}


def live_reader(ws) -> tuple[list[dict], dict[str, int]]:
    """(rules, counts) for the workspace's GA4 property, with the workspace's Google credential. Raises ApiError."""
    from mseo.google_api import ERROR, ApiError, Session

    prop = str(ws.account("ga4"))
    if not prop.isdigit():
        raise ApiError(ERROR, f"accounts.ga4.id {prop!r} is not a GA4 property id (digits only)")
    session = Session.from_workspace(ws)
    return _rules(session, prop), _counts(session, prop, dt.date.today())


# ---------------------------------------------------------------- site

def live_fetch(url: str) -> str:
    """The page body after redirects; OSError when it does not answer 200 or the answer cannot be read."""
    import http.client

    from mseo import site

    try:
        final, status, _headers, body = site.follow(site.urllib_fetch, url)
    except (http.client.HTTPException, ValueError) as exc:  # a response cut short, a line too long, a URL it refuses
        raise OSError(f"{url} could not be read: {type(exc).__name__}: {exc}") from exc
    if status != OK_STATUS:
        raise OSError(f"{final} answered {status}")
    return body


def page_url(base: str, path: str) -> str | None:
    """The URL of a path on the site, percent-encoded; None when the key names a scheme or another host. Only
    business.site is sealed, so a marker key must never choose the host that is fetched."""
    named = urllib.parse.urlsplit(path)
    if named.scheme or named.netloc or path.startswith("//"):
        return None
    root = base.rstrip("/") + "/"
    url = urllib.parse.urljoin(root, urllib.parse.quote(path.lstrip("/"), safe="/%?=&;,+@!$'()*-._~"))
    return url if urllib.parse.urlsplit(url)[:2] == urllib.parse.urlsplit(root)[:2] else None


def site_checks(base: str, cfg: dict, fetch) -> list[dict]:
    """site_markers: path -> strings every page must contain (tag ids, the form's id)."""
    markers = cfg.get("site_markers") or {}
    if not markers:
        return []
    missing, errors = [], []
    for path, want in markers.items():
        url = page_url(base, path)
        if url is None:
            missing.append(f"{path} is not a path on the site (ads.tracking.site_markers keys are paths)")
            continue
        try:
            body = fetch(url)
        except OSError as exc:
            errors.append(f"{path}: {exc}")
            continue
        missing += [f"{path} lacks {m}" for m in want if m not in body]
    if missing:
        return [_check("site_markers", "fail", "; ".join(missing + errors))]
    if errors:
        return [_check("site_markers", "unchecked", "could not load: " + "; ".join(errors))]
    return [_check("site_markers", "pass", f"all {len(markers)} page(s) carry their tags and forms")]
