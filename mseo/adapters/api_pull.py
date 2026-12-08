"""Search Console, GA4, Google Ads and Business Profile through Google's REST APIs, with no browser fallback.

Since 2026-11-28 sealed workspaces are API-only (docs/egm/sealed-agent-api-only): every registry `fallback` set is
empty, so `fallback_reason` stays null, `falls_back` is never true, and a disabled API or a spent quota
(sources.UNAVAILABLE_REASONS) is the stop class `api_unavailable`, a loud failure. The text below describes the
fallback as it was designed; the browser code stays, unreachable.

Every source with an adapter here goes by API by default, unless its account says `api: false`. Its `adapter` names
only the browser (or Sheet) path the weekly job may fall back to.

The fallback is declared, not assumed (design api-first-automation section 5). Each `google_api.ApiError` carries a
`reason`; `finish()` writes it to the run record as `fallback_reason` only when it is in the source's registry
`fallback` set (`sources.REGISTRY[source].fallback`: `api_disabled` or `quota`), else the field stays null. An answer
for another account is reason `wrong_account`, which never falls back. `falls_back(source, rec)` is true only for a
record with a `fallback_reason`: a disabled API or a spent quota goes to the browser, while a missing or expired
credential (`auth`), no access (`access`), a wrong account, a server or network error (`transient`) and anything
else (`other`) stop the source with their own class and fix text, because a browser that needs the same sign-in is
unlikely to do better. The browser pull then records the same `fallback_reason` and, when it ends ok, the class
`fallback_used`: a fallback is two run records.

No browser, no sign-in check, no attestation: the API answers only for what the stored credential can see
(mseo.<slug>.google_oauth from `mseo auth google`; Google Ads its own mseo.<slug>.google_ads_api from `mseo auth
google-ads`; Business Profile mseo.<slug>.google_business_api from `mseo auth google-business`), and each adapter
proves the account first: an answer for another account is wrong_account. One run record per pull, like
`open_seo.pull`: adapter api, identity none, the reporting-lag reason, existing-run dedupe.
"""

from __future__ import annotations

import datetime as dt

from mseo import google_api, sources
from mseo.capture.account import normalize
from mseo.adapters import business_profile_api, export, ga4_api, google_ads_api, search_console_api
from mseo.run import record as run_record

ADAPTERS = {"search_console": search_console_api, "ga4": ga4_api, "google_ads": google_ads_api,
            "business_profile": business_profile_api}
API = "api"


def fallback_reason(source: str, reason: str | None) -> str | None:
    """`reason` when it sends `source` to the browser (it is in the source's registry `fallback` set), else None."""
    src = sources.REGISTRY.get(source)
    return reason if src is not None and reason in src.fallback else None


def falls_back(source: str, rec: dict | None) -> bool:
    """True when the API run record `rec` says the browser should pull `source`: it carries a fallback_reason that is
    in the source's registry `fallback` set. Every set is empty (API-only, 2026-11-28), so this is never true and the
    weekly job and `mseo pull` never enter their browser branch, whatever a record says."""
    src = sources.REGISTRY.get(source)
    return bool(rec) and src is not None and rec.get("fallback_reason") in src.fallback


def uses_api(ws, source: str) -> bool:
    """True when `source` has a Google API adapter and its account does not say `api: false`: API first is the
    default, with or without a stored credential."""
    acct = ws.config["accounts"].get(source) or {}
    return source in ADAPTERS and acct.get("api") is not False


def api_sources(ws) -> set[str]:
    return {s for s in ADAPTERS if uses_api(ws, s)}


def credential(source: str) -> str:
    """The Keychain source name of the credential `source`'s API adapter signs in with."""
    return getattr(ADAPTERS[source], "CREDENTIAL", google_api.CREDENTIAL)


def relogin_hint(source: str, slug: str) -> str:
    hint = getattr(ADAPTERS[source], "RELOGIN", None)
    return hint.format(slug=slug) if hint else google_api.relogin(slug)


def _complete(adapter, parsed: dict, period: dict, checks: list[dict]) -> dict:
    failed = next((c for c in checks or [] if c.get("status") == "fail"), None)
    if failed:
        return {"value": False, "reason": failed["detail"]}
    first, last = adapter.coverage(parsed)
    if (first, last) != (period["start"], period["end"]):
        return {"value": False, "reason": "period not covered"}
    return export.settled(period, adapter.LAG_DAYS)


def pull(ws, source: str, period: dict, *, force: bool = False, job_id: str | None = None,
         now: dt.datetime | None = None, transport=None, sleep=None, **_ignored):
    """(exit code, record or None, one line). Takes and ignores the browser pulls' keywords (runner, signed_in)."""
    adapter = ADAPTERS[source]
    started = now or dt.datetime.now(dt.timezone.utc)
    dup = export.existing(ws, source, period)
    if dup and not force:
        return export.already_recorded(source, period, dup)
    expected = ws.account(source)
    run_id = run_record.new_run_id(source, now=started)
    run_dir = ws.path("data", "runs", run_id)
    base = dict(run_id=run_id, job_id=job_id, workspace=ws.slug, source=source, adapter=API, identity=None,
                identity_shared=False, period=period, account_id_expected=expected, seen_via=adapter.SEEN_VIA,
                started=started)

    def finish(status, error, *, seen=None, checks=None, reason=None, **kw):
        unavailable = "api_unavailable" if reason in sources.UNAVAILABLE_REASONS else None
        code, rec, status = export.close_run(base, run_dir, status, error, now=now, ws=ws, api=True, account_id_seen=seen,
                                             checks=checks or None, fallback_reason=fallback_reason(source, reason),
                                             failure_class=unavailable, **kw)
        return code, rec, f"{status}: {source} {period['start']}..{period['end']} -> {run_dir}"

    kw = {"transport": transport} if transport is not None else {}
    if sleep is not None:
        kw["sleep"] = sleep
    try:
        session = google_api.Session.from_workspace(ws, credential=credential(source),
                                                    relogin_hint=relogin_hint(source, ws.slug), **kw)
        seen = adapter.prove(session, expected)
        if normalize(seen) != normalize(expected):
            return finish("wrong_account", f"the API answered for {seen}, expected {expected}; nothing was kept",
                          seen=seen, reason=google_api.WRONG_ACCOUNT)
        parsed, checks = adapter.fetch(session, ws, expected, period)
    except google_api.ApiError as exc:
        return finish(exc.status, str(exc), reason=exc.reason)
    except (KeyError, TypeError, ValueError, IndexError) as exc:  # a response of a shape the adapter does not know
        return finish("error", f"the API answered in an unexpected shape ({type(exc).__name__}: {exc}); nothing was kept")
    first, last = adapter.coverage(parsed)
    if first is not None and (first < period["start"] or last > period["end"]):
        return finish("error", f"the API answered {first} to {last}, outside {period['start']} to {period['end']}",
                      seen=seen)
    if first is None:  # an empty record keeps no files (the run record rule)
        return finish("empty", None, seen=seen, complete={"value": True, "reason": None}, checks=checks)
    run_dir.mkdir(parents=True, exist_ok=True)
    files = adapter.write(parsed, run_dir)
    return finish("ok", None, seen=seen, files=files, complete=_complete(adapter, parsed, period, checks),
                  checks=checks)
