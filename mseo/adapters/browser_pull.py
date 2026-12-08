"""Browser-driven export pulls: an agent opens the report in the identity's browser, saves the
snapshot that shows the account, and clicks Export; Python checks the account from the snapshot, then ingests the
export with the same parsers as `mseo pull --file`.

Account check before data: a snapshot showing another account, or none, means nothing is kept: the export and the
snapshot are deleted, and the record says why. The URL is never evidence of the account.
"""

from __future__ import annotations

import datetime as dt
import re
import time
import urllib.parse

from mseo import identity
from mseo.adapters import export, ga4, google_ads, google_ads_sheet, search_console
from mseo.browser import attest, tie, extract
from mseo.browser import run as browser_run
from mseo.exits import EXIT_EXISTS, EXIT_OK
from mseo.run import record as run_record
from mseo import fsutil

DEFAULT_RUNNER = browser_run.subprocess_runner
SOURCES = {
    "search_console": {"adapter": search_console, "prompt": "export_search_console",
                       "seen_via": "page:sc_property_selector", "extract": extract.sc_selected_property},
    "ga4": {"adapter": ga4, "prompt": "export_ga4", "seen_via": "page:ga4_property_picker",
            "extract": extract.ga4_selected_property},
    "google_ads": {"adapter": google_ads, "prompt": "export_google_ads", "seen_via": "page:ads_account_header",
                   "extract": extract.ads_header_customer_id},
}
# A source with two paths: the resolver names the one the workspace's config selects. Google Ads
# goes through the Scripts Sheet when accounts.google_ads.scripts_sheet_id is set, else through Report Editor.
RESOLVERS = {google_ads_sheet.SOURCE: lambda ws: "sheet" if google_ads_sheet.configured(ws) else "report_editor"}
SHEET_PULLS = {google_ads_sheet.SOURCE: google_ads_sheet.pull}


def _sheet_smart_blind(ws, rec: dict) -> bool:
    from mseo import week

    return week.smart_blind_run(ws, rec)


# A sheet run that cannot see the account's Smart campaign (Ads Scripts return nothing for one): the week's totals
# then come from the page path, run right after it.
SMART_BLIND = {google_ads_sheet.SOURCE: _sheet_smart_blind}


def resolve(ws, source: str) -> str:
    """Which path `pull` takes for this source in this workspace: 'sheet', 'report_editor' or 'page'."""
    resolver = RESOLVERS.get(source)
    return resolver(ws) if resolver else "page"


def _ymd(day: str) -> str:
    return day.replace("-", "")


def _human(day: str) -> str:
    return dt.date.fromisoformat(day).strftime("%b %-d, %Y")


def _slash(day: str) -> str:
    d = dt.date.fromisoformat(day)
    return f"{d.month}/{d.day}/{d.year}"


def report_url(ws, source: str, period: dict) -> str:
    """The report's URL with the period filled in (a starting point; the agent checks the dates on the page)."""
    acct = ws.account(source)
    if source == "google_ads":
        return "https://ads.google.com/nav/selectaccount"
    if source == "search_console":
        q = urllib.parse.urlencode({"resource_id": acct, "start_date": _ymd(period["start"]),
                                    "end_date": _ymd(period["end"])}, safe=":/")
        # the property is written as Search Console writes it in its own URLs
        return f"https://search.google.com/search-console/performance/search-analytics?{q}"
    params = urllib.parse.quote(f"_u.date00={_ymd(period['start'])}&_u.date01={_ymd(period['end'])}")
    return (f"https://analytics.google.com/analytics/web/#/p{acct}/reports/explorer?params={params}"
            "&r=lifecycle-traffic-acquisition-v2")


def values(ws, source: str, period: dict) -> dict:
    return {"url": report_url(ws, source, period), "email": ws.identity_for(source)["email"],
            "snapshot": f"snapshot-{source}.txt", "totals_snapshot": f"totals-{source}.txt", "start_human": _human(period["start"]),
            "end_human": _human(period["end"]), "start": _ymd(period["start"]), "end": _ymd(period["end"]),
            "start_slash": _slash(period["start"]), "end_slash": _slash(period["end"]),
            "customer_id": ws.account(source), "home_url": home_url(ws, source)}


def home_url(ws, source: str) -> str | None:
    """The page an agent opens first. In the fresh window Claude in Chrome opens, a navigate straight to Search
    Console's dated Performance URL never leaves chrome://newtab/; the property's overview loads from there."""
    if source == "search_console":
        q = urllib.parse.urlencode({"resource_id": ws.account(source)}, safe=":/")
        return f"https://search.google.com/search-console?{q}"
    return None


def _discard(paths) -> None:
    for p in paths:
        if p is not None:
            p.unlink(missing_ok=True)


def _not_tied(source: str, spec: dict, res, run_dir, expected) -> str | None:
    """Why the export cannot be tied to the attested account, or None."""
    from mseo import shadow, week

    ours = week.METRICS[source](week._read(run_dir / week.FILES[source]))["metrics"]
    reason, detail = tie.check(source, res.calls, attest.attested_url(spec["extract"], res), ours,
                               shadow.tolerances(), shadow.within, expected=expected)
    return detail if reason else None


def pull(ws, source: str, period: dict, *, runner=None, force: bool = False, job_id: str | None = None,
         now: dt.datetime | None = None, signed_in: bool = False, require_seal: bool = True,
         fallback_reason: str | None = None):
    """(exit code, record or None, one line). signed_in=True when the job already ran the sign-in check.
    `fallback_reason` (api_disabled or quota) says the API pull fell back here: every record this pull writes carries
    it, and one that ends ok has the class fallback_used."""
    if resolve(ws, source) == "sheet":
        from mseo import week

        code, rec, line = SHEET_PULLS[source](ws, period, runner=runner or DEFAULT_RUNNER, force=force, job_id=job_id,
                                              now=now, signed_in=signed_in, require_seal=require_seal,
                                              fallback_reason=fallback_reason)
        owed = rec is None and code == EXIT_EXISTS and not force and week.blind_sheet_without_totals(ws, period)
        if not owed and (code != EXIT_OK or rec is None or not SMART_BLIND[source](ws, rec)):
            return code, rec, line
        code, ui, more = _pull_with_retry(ws, source, period, force=True, runner=runner, job_id=job_id, now=now,
                                          signed_in=signed_in if owed else True, require_seal=require_seal,
                                          fallback_reason=fallback_reason)
        if ui is not None and rec is not None:
            ui = {**ui, "preceded_by": rec}  # in memory only: the job lists both runs and counts both usages
        return code, ui, f"{line}\n{more} (the sheet cannot see the Smart campaign, so the totals come from the Ads UI)"
    return _pull_with_retry(ws, source, period, force=force, runner=runner, job_id=job_id, now=now,
                            signed_in=signed_in, require_seal=require_seal, fallback_reason=fallback_reason)


def _pull_with_retry(ws, source: str, period: dict, *, force: bool, **kw):
    """One page pull, and one fresh try when the agent slipped (see _retryable); both runs are recorded."""
    code, rec, line = _page_pull(ws, source, period, force=force, **kw)
    if not _retryable(rec):
        return code, rec, line
    # the agent misread the account or lost the report page (it gets both right on most runs): one fresh try,
    # both recorded
    code, again, more = _page_pull(ws, source, period, force=True, **{**kw, "signed_in": True})
    if again is not None:
        again = {**again, "retry_of": rec}  # not preceded_by: that marks an Ads sheet run before the Report Editor
    why = ("the first read of the account was not the selector" if _misread_account(rec) else
           "the account check had nothing to go on" if rec.get("status") == "unverified_account" else
           "the agent lost the page")
    return code, again, f"{line}\n{more} (retried once: {why})"


MISREAD = "account not found on the page"


def _misread_account(rec: dict | None) -> bool:
    return bool(rec) and rec.get("status") == "layout_changed" and str(rec.get("error") or "").startswith(MISREAD)


# The agent's own failures on a loaded report page; a missing browser or identity would fail the same way again.
AGENT_FLAKES = ("the agent replied: failed: totals not found", "no export arrived")
# Account checks that failed for want of a read, not for a wrong one: no snapshot saved, or totals that moved between
# the page read and the export (the last day of a week still settles). Another account's page is never retried.
UNPROVEN_FLAKES = ("the agent saved no snapshot-", "the export was not taken: the export's totals differ")


def _retryable(rec: dict | None) -> bool:
    if not rec:
        return False
    error = str(rec.get("error") or "")
    return _misread_account(rec) or (rec.get("status") == "error" and error.startswith(AGENT_FLAKES)) or \
        (rec.get("status") == "unverified_account" and error.startswith(UNPROVEN_FLAKES))


def _root_role(text: str) -> str:
    """The role of the element the agent read (e.g. `generic`), never its name: for the error, not the account."""
    words = extract._root(text).split()
    return words[0] if words and re.fullmatch(r"[a-z]+", words[0]) else "unknown"


def _page_pull(ws, source: str, period: dict, *, runner=None, force: bool = False, job_id: str | None = None,
               now: dt.datetime | None = None, signed_in: bool = False, require_seal: bool = True,
               fallback_reason: str | None = None):
    from mseo.capture.account import normalize

    spec = SOURCES[source]
    adapter = spec["adapter"]
    runner = runner or DEFAULT_RUNNER
    started = now or dt.datetime.now(dt.timezone.utc)
    dup = export.existing(ws, source, period)
    if dup and not force:
        return export.already_recorded(source, period, dup)
    ident = ws.identity_for(source)
    run_id = run_record.new_run_id(source, now=started)
    run_dir = ws.path("data", "runs", run_id)
    expected = ws.account(source)
    base = dict(run_id=run_id, job_id=job_id, workspace=ws.slug, source=source, adapter="export",
                identity=ident["email"], identity_shared=bool(ident["allow_shared"]), period=period,
                account_id_expected=expected, seen_via=spec["seen_via"], started=started)

    def finish(status, error, *, seen=None, **kw):
        code, rec, status = export.close_run(base, run_dir, status, error, now=now, ws=ws, account_id_seen=seen,
                                             fallback_reason=fallback_reason, **kw)
        return code, google_ads_sheet.mark_fallback(run_dir, rec, fallback_reason, ws=ws), \
            f"{status}: {source} {period['start']}..{period['end']} -> {run_dir}"

    if not signed_in:
        sign = identity.sign_in_check(ws, source, period=period, runner=runner, now=now, job_id=job_id,
                                      require_seal=require_seal)
        if sign["status"] != "ok":
            return finish(sign["status"], f"sign-in check: {sign['error']}", stage="sign_in")
    inbox = export.inbox(ws)
    inbox.mkdir(parents=True, exist_ok=True)
    vals = values(ws, source, period)
    snap = inbox / vals["snapshot"]
    totals = inbox / vals["totals_snapshot"]  # the page's own totals: the shadow baseline
    snap.unlink(missing_ok=True)
    totals.unlink(missing_ok=True)
    since = time.time() - 1
    res = browser_run.run_agent(ws, browser_run.prompt(spec["prompt"], ws, source=source, **vals), runner=runner,
                                require_seal=require_seal)
    snap_ok = snap.is_file()
    try:
        exported = next((p for p in [export.pick_up(ws, since, {snap.name, totals.name})] if p), None)
        pick_error = None
    except export.ExportError as exc:
        exported, pick_error = None, str(exc)
    if not res.ok:
        _discard([snap, totals, exported])
        return finish(res.status, res.error, usage=res.usage)
    if res.reply.lower().startswith("failed"):
        _discard([snap, totals, exported])
        gone = f"; discarded {exported.name}" if exported else "; no export arrived"
        return finish("error", f"the agent replied: {res.reply[:300]}{gone}", usage=res.usage)
    linked = [p.name for p in (snap, totals) if p.is_symlink()]
    if linked:  # a link could point anywhere, and ingest refuses it
        _discard([snap, totals, exported])
        return finish("error", f"the agent saved {', '.join(linked)} as a link, so nothing was taken", usage=res.usage)
    if not snap_ok:
        _discard([totals, exported])
        return finish("unverified_account", f"the agent saved no {snap.name}, so the account was not checked",
                      usage=res.usage)
    snap_text = fsutil.read_regular_text(snap, errors="replace")
    seen, reason = attest.attested(spec["extract"], snap_text, res)
    if reason in attest.REASONS:
        _discard([snap, totals, exported])
        return finish("unverified_account", attest.why(reason, "account"), usage=res.usage)
    if reason or normalize(seen) != normalize(expected):
        _discard([snap, totals, exported])
        if reason == "signed_out":
            return finish("auth_failed", "the report page asked to sign in", usage=res.usage)
        if reason:
            return finish("layout_changed", f"{MISREAD} ({reason}; the saved read was a "
                          f"{_root_role(snap_text)} element)", usage=res.usage)
        return finish("wrong_account", f"the page showed {seen}, expected {expected}; nothing was saved", seen=seen,
                      usage=res.usage)
    if exported is None:
        _discard([snap, totals])
        return finish("error", pick_error or "no export arrived", seen=seen, usage=res.usage)
    snap_entry = export.ingest(ws, snap, run_dir)
    original = export.ingest(ws, exported, run_dir, name=export.export_name(exported))
    try:
        parsed = adapter.parse(run_dir / original["path"])
        first, last = adapter.coverage(parsed)
        if first is None:
            raise export.ExportError("the export holds no days")
        if first < period["start"] or last > period["end"]:
            raise export.ExportError(f"the export covers {first} to {last}, outside {period['start']} to {period['end']}")
        tables = adapter.write(parsed, run_dir)
    except export.ExportError as exc:
        _discard([run_dir / snap_entry["path"], run_dir / original["path"], totals])
        return finish("layout_changed" if isinstance(exc, export.LayoutChanged) else "error", str(exc), seen=seen,
                      usage=res.usage)
    why = _not_tied(source, spec, res, run_dir, expected)
    if why:
        _discard([run_dir / snap_entry["path"], run_dir / original["path"], *(run_dir / t["path"] for t in tables),
                  totals])
        return finish("unverified_account", f"the export was not taken: {why} (Chrome tool output is the evidence)",
                      seen=seen, usage=res.usage)
    if (first, last) != (period["start"], period["end"]):
        complete = {"value": False, "reason": "period not covered"}
    else:
        complete = export.settled(period, adapter.LAG_DAYS)
    extra = [export.ingest(ws, totals, run_dir)] if totals.is_file() else []
    more, checks = _extra_tables(ws, source, spec, period, run_dir, runner, expected, require_seal, vals)
    rec_usage = res.usage
    for c in checks:
        _add_usage(rec_usage, c.pop("usage", None))
    base["checks"] = checks or None
    return finish("ok", None, seen=seen, files=[snap_entry, original, *tables, *extra, *more], usage=rec_usage,
                  complete=complete)


def _add_usage(total, part) -> None:
    if not total or not part:
        return
    for k, v in part.items():
        if isinstance(v, (int, float)) and isinstance(total.get(k), (int, float)):
            total[k] = total[k] + v


def extra_specs(ws, source: str, vals: dict) -> list[dict]:
    """The extra report tables this workspace pulls for `source` (accounts.<source>.tables): prompt, parse, write, url."""
    out = []
    if source == "search_console":
        for t in search_console.extra_tables(ws):
            out.append({"table": t, "prompt": search_console.extra_prompt(t), "parse": search_console.parse_generative_ai,
                        "write": search_console.write_generative_ai, "url": vals["home_url"]})
    elif source == "ga4":
        for t in ga4.extra_tables(ws):
            e = ga4.EXTRA[t]
            url = vals["url"].split("&r=")[0] + "&r=" + e["report"]
            out.append({"table": t, "prompt": e["prompt"], "parse": e["parse"], "write": e["write"], "url": url})
    return out


def _extra_tables(ws, source, spec, period, run_dir, runner, expected, require_seal, vals) -> tuple[list, list]:
    """One more agent run per extra table, after the main export passed. Each is attested on its own snapshot; a
    failure is recorded in the record's `checks` and never fails the main pull. Extras are not shadow-compared."""
    from mseo.capture.account import normalize

    files, checks = [], []
    inbox = export.inbox(ws)
    for e in extra_specs(ws, source, vals):
        snap = inbox / f"snapshot-{source}-{e['table']}.txt"
        totals = inbox / f"totals-{source}-{e['table']}.txt"
        snap.unlink(missing_ok=True)
        totals.unlink(missing_ok=True)
        since = time.time() - 1
        res = browser_run.run_agent(ws, browser_run.prompt(e["prompt"], ws, source=source, **{**vals, "url": e["url"],
                                    "snapshot": snap.name, "totals_snapshot": totals.name}), runner=runner,
                                    require_seal=require_seal)
        check = {"table": e["table"], "status": "error", "detail": None, "usage": res.usage}
        try:
            exported = export.pick_up(ws, since, {snap.name, totals.name})
        except export.ExportError as exc:
            exported = None
            check["detail"] = str(exc)
        if not res.ok or res.reply.lower().startswith("failed"):
            _discard([snap, totals, exported])
            check["detail"] = res.error or res.reply[:200]
            checks.append(check)
            continue
        if not snap.is_file() or snap.is_symlink():
            _discard([snap, totals, exported])
            check.update(status="unverified_account", detail=f"no {snap.name}")
            checks.append(check)
            continue
        seen, reason = attest.attested(spec["extract"], fsutil.read_regular_text(snap, errors="replace"), res)
        if reason or normalize(seen) != normalize(expected) or exported is None:
            _discard([snap, totals, exported])
            check.update(status="unverified_account" if reason or exported is None else "wrong_account",
                         detail=check["detail"] or (attest.why(reason, "account") if reason in attest.REASONS else reason or f"page showed {seen}"))
            checks.append(check)
            continue
        snap_entry = export.ingest(ws, snap, run_dir, name=f"snapshot-{e['table']}.txt")
        original = export.ingest(ws, exported, run_dir, name=f"export-{e['table']}{exported.suffix.lower()}")
        try:
            parsed = e["parse"](run_dir / original["path"])
            written = e["write"](parsed, run_dir)
        except export.ExportError as exc:
            _discard([run_dir / snap_entry["path"], run_dir / original["path"], totals])
            check.update(status="layout_changed" if isinstance(exc, export.LayoutChanged) else "error", detail=str(exc))
            checks.append(check)
            continue
        totals.unlink(missing_ok=True)
        files += [snap_entry, original, *written]
        check.update(status="ok", detail=f"{len(written)} table(s)")
        checks.append(check)
    return files, checks
