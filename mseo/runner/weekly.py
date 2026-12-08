"""The weekly job: the pull seal, the run-start API checks, browser lock, identity check, every source in a fixed
order, the token budget, the required-source freshness gate, then the outcome record. Each pull's failure class decides what happens next (`run.classes`): a skipped
source never stops the next, a blocked identity stops only its own sources, a wrong account stops the run. Every
enabled source the job does not pull gets a skip record. A failed or refused job emails its alert before it writes
its outcome (`watchdog.send_now`, D4). The runner wrapper (`wrap.py`) holds the workspace lock and the 12-hour kill
around this.

API only (operator decision 2026-11-28, docs/egm/sealed-agent-api-only): a source with a Google API adapter is
pulled by API before the browser lock and never goes to the browser: `api_pull.falls_back` is never true, so a
disabled API or a spent quota is the stop class `api_unavailable` (the job is refused and alerts at once) and a
missing credential, no access or any other API failure stops the source with its own class. The browser branch below
(the identity check, the lock, the fallback queue) stays, unreachable from a sealed workspace.

A locked login Keychain comes first (`secrets.locked_reason`, before the seal check, which reads the Keychain to verify
a signature): the job ends `keychain_locked`, refused with nothing pulled, posts a macOS notification instead of an
email (the SMTP password is in that Keychain) and exits 3; the watchdog emails the outcome once the Keychain opens.

Two gates bracket the pulls. Before them, `doctor.api_checks` (section 2): a required source that fails ends the job
refused with `precheck_failed` and nothing is pulled; an optional one is skipped with its check's class. After them,
the freshness gate (section 6): every required source needs an ok or empty record among this job's run_ids, else the
job ends refused with `stale_required` and no week is written.
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Callable

from mseo import identity, ledger, seal, secrets, sources as sources_mod
from mseo import notify as notify_mod
from mseo import report as month_report
from mseo import week as week_mod
from mseo.adapters import export
from mseo.fsutil import write_atomic
from mseo.run import classes, outcome
from mseo.run import record as run_record
from mseo.runner import lock
from mseo.week import ORDER  # noqa: F401 - one source order for the job and the week file (tests read it here)

NO_BROWSER = frozenset({"open_seo", "ai_visibility"})  # CLI-only sources: pulled after the browser lock is released
DONE = ("ok", "empty")
FALLBACK_USED = "fallback_used"
USAGE_KEYS = ("tokens_in", "tokens_out", "cache_read", "cache_write", "turns", "minutes")
SELF_SIGN_IN = ("manual", "unchecked")  # sources the identity check did not sign in for
ALERT_AT_ONCE = ("failed", "refused")  # the job alerts before it exits (D4); the watchdog covers the rest


def send_now(ws, out: dict) -> str | None:
    """`watchdog.send_now`: imported here, not at the top, because the watchdog imports this module."""
    from mseo import watchdog

    return watchdog.send_now(ws, out)


def send_report(ws, out: dict, week: str, path, *, text: str | None = None) -> str:
    """`watchdog.send_report`: imported here, not at the top, because the watchdog imports this module."""
    from mseo import watchdog

    return watchdog.send_report(ws, out, week, path, text=text)


def with_report(ws, out: dict, week: str | None, report: Callable | None, *, text: str | None = None) -> dict:
    """Email the report this job wrote (data/weeks/<W>.report.md) and note the answer as `report_email`; no report
    written, no email. `text` is the report the after step built in memory (its Ads batch lines included), sent
    instead of a rebuild from the week's data. The caller (`run_job`'s finish) turns a failed send into
    `report_email_failed` (`email_failure`)."""
    if week is None:
        return out
    path = ws.path("data", "weeks", f"{week}.report.md")
    if not path.is_file():
        return out
    sender = report or send_report
    sent = sender(ws, out, week, path, text=text) if text is not None else sender(ws, out, week, path)
    return {**out, "report_email": sent}


def email_failure(out: dict) -> str | None:
    """Why the job's report email did not send, or None when it was sent or none was due."""
    sent = out.get("report_email")
    return None if sent in (None, "sent") else sent


def with_alert(ws, out: dict, statuses: tuple[str, ...], alert: Callable | None) -> dict:
    """Send the outcome's alert when its status is one of `statuses`; a send error joins the outcome's error and
    changes nothing else."""
    if out["status"] not in statuses:
        return out
    sent = (alert or send_now)(ws, out)
    return {**out, "error": "; ".join(e for e in (out.get("error"), sent) if e)} if sent else out


def off_browser(ws) -> set[str]:
    """The sources pulled without Chrome: the CLI-only ones (after the browser lock is released) and every source that
    goes by its Google API adapter (before it, so one the API cannot answer joins the browser pulls)."""
    from mseo.adapters import api_pull

    return set(NO_BROWSER) | api_pull.api_sources(ws)


def default_pulls() -> dict[str, Callable]:
    from mseo.adapters import ai_visibility, api_pull, browser_pull, business_profile, open_seo

    def by_api_or(fallback, source):
        """The Google API adapter when the source goes by API (api_pull.uses_api), else `fallback`, the browser path
        (chosen per call). `browser=True` is the weekly job's fallback after the API could not answer."""
        def pull(ws, period, *, browser=False, **kw):
            if not browser and api_pull.uses_api(ws, source):
                return api_pull.pull(ws, source, period, **kw)
            return fallback(ws, period, **kw)
        return pull

    def browser(source):
        return by_api_or(lambda ws, period, **kw: browser_pull.pull(ws, source, period, **kw), source)

    return {"search_console": browser("search_console"), "ga4": browser("ga4"),
            "google_ads": browser("google_ads"),
            "business_profile": by_api_or(business_profile.pull, "business_profile"),
            "open_seo": lambda ws, period, signed_in=False, **kw: open_seo.pull(ws, period, **kw),
            "ai_visibility": ai_visibility.pull}


def tokens(usage: dict | None) -> int:
    """What the budget counts: every token the agent processed, cache reads included."""
    if not usage:
        return 0
    return int(sum(usage.get(k) or 0 for k in ("tokens_in", "tokens_out", "cache_read", "cache_write")))


def _add(total: dict, usage: dict | None) -> None:
    for k in USAGE_KEYS:
        total[k] = round(total.get(k, 0) + ((usage or {}).get(k) or 0), 2)


def _adapter(ws, source: str, api) -> str:
    """The adapter `source` goes by in this job: api when it is in `api` (the job's API sources), else its browser
    adapter; with no `api`, the account's adapter as configured."""
    from mseo.adapters import api_pull

    if source in week_mod.COMPANIONS:  # no account of its own: it reads its parent's by API
        return "api"
    configured = ws.config["accounts"][source].get("adapter", "browser")
    if api is None or source not in api_pull.ADAPTERS:  # a CLI-only source (OpenSEO) keeps its own adapter
        return configured
    return "api" if source in api else ("browser" if configured == "api" else configured)


def _skip_record(ws, source: str, cls: str, detail: str, period: dict, job_id: str, now, api=None) -> str:
    """The record for a source the job did not pull (section 2.2): its class, the reason, no files, never complete.
    The identity is the source's own, or none for an API source (`api`: the job's API sources)."""
    started = now or dt.datetime.now(dt.timezone.utc)
    run_id = run_record.new_run_id(source, now=started)
    parent = week_mod.COMPANIONS.get(source)  # a companion has no account of its own: it reads its parent's by API
    adapter = _adapter(ws, source, api)
    ident = ws.identity_for(source) if adapter != "api" else {"email": None, "allow_shared": False}
    status = classes.RECORD_STATUS[cls]
    rec = run_record.build(run_id=run_id, job_id=job_id, workspace=ws.slug, source=source, adapter=adapter,
                           identity=ident["email"], identity_shared=bool(ident["allow_shared"]), period=period,
                           account_id_expected=ws.account(parent or source), account_id_seen=None, seen_via="none",
                           status=status, complete={"value": False, "reason": status}, files=[], started=started,
                           finished=started, error=detail, failure_class=cls)
    run_record.write(ws.path("data", "runs", run_id), rec, ws=ws)
    return run_id


def _budget_record(ws, source: str, period: dict, job_id: str, now, spent: int, budget: int) -> str:
    return _skip_record(ws, source, "budget_exceeded", f"the job's token budget is spent ({spent} of {budget})",
                        period, job_id, now)


def _pull_class(rec: dict) -> str | None:
    """The class the adapter wrote, or `degraded` for an ok Ads record whose Report Editor totals are incomplete. A
    failed record from an adapter that wrote no class is never taken as ok. Degraded wins over fallback_used: the job
    stays partial, and the record keeps its fallback_reason, which `runs summary --phase gate` counts."""
    cls = rec.get("failure_class")
    if cls is None and rec["status"] not in DONE:
        return "agent_error"
    if cls in (None, FALLBACK_USED) and rec.get("preceded_by") is not None and not rec["complete"]["value"]:
        return "degraded"
    return cls


def _landed(ws, run_id: str) -> bool:
    """Whether an earlier pull that day is good enough to keep: no problem class, and complete or short only of the
    days Google may still revise. A degraded or otherwise incomplete pull is pulled again."""
    try:
        rec = run_record.load(ws.path("data", "runs", run_id, "record.json"), ws=ws)
    except (OSError, ValueError, run_record.RecordInvalid):
        return False
    done = rec["complete"]["value"] or rec["complete"].get("reason") == export.REPORTING_LAG
    return _pull_class(rec) is None and done


def _same_identity(ws, source: str, others: list[str], api=None) -> list[str]:
    """The sources in `others` that sign in as the same Google identity as `source` (API sources have none)."""
    def email(s):
        return None if _adapter(ws, s, api) == "api" else ws.identity_for(s)["email"]

    mine = email(source)
    return [s for s in others if mine is not None and email(s) == mine]


def _react(ws, source: str, rec: dict, cls: str, rest: list[str], blocked: dict, skip: Callable,
           api=None) -> str | None:
    """Apply a pull's class to the sources after it. stop_run: skip records for all of them, keep what was pulled
    before (D5), and return the stop reason. stop_identity: block that identity's remaining sources."""
    effect = classes.CLASSES[cls].effect
    why = f"{source} {rec['status']}: {rec.get('error') or cls}"[:300]
    if effect == classes.STOP_RUN:  # a source the identity check already blocked keeps its own class and reason
        for other in rest:
            skip(other, *blocked.get(other, (cls, f"not pulled: {why}")))
        return f"stopped after {why}"
    if effect == classes.STOP_IDENTITY:
        for other in _same_identity(ws, source, rest, api):
            blocked.setdefault(other, (cls, f"not pulled: {why}"))
    return None


def _run_after(ws, after: Callable | None, week_name: str, found: dict, job_id: str,
               reported: list[str] | None = None, run_ids: list[str] | None = None,
               job_detail: dict | None = None, job_sources: list[str] | None = None,
               texts: dict[str, str] | None = None) -> str | None:
    """The after step (week assemble, shadow, week report) on this job's records only. A failure is recorded as
    `after_step_failed`; on success the week is added to `reported`. With `run_ids` and `job_sources` (the sources the
    job pulls, landed ones included), the freshness gate runs first
    (section 6): a required source without an ok or empty record among them ends the job `stale_required` (noted in
    `job_detail`) and the after step does not run, so no week is written. The report text the after step returns
    (`report_text`) goes into `texts` by week, for the email."""
    if after is None:
        return None
    if run_ids is not None and job_sources is not None:
        from mseo import doctor  # the day the job's period was resolved against (MSEO_TODAY honoured)

        stale = stale_in_job(ws, run_ids, doctor.today(), job_sources)
        if stale:
            if classes.JOB_KEY not in found and job_detail is not None:  # an earlier job-level class keeps its own
                found[classes.JOB_KEY] = "stale_required"
                job_detail.update(source=stale[0]["source"], detail=stale[0]["detail"], newest=stale[0]["newest"])
            return ("; ".join(f"required source {s['source']} has no fresh data ({s['detail']})" for s in stale)
                    + "; no week was written")[:500]
    try:
        result = after(ws, week_name, job_id=job_id)
    except Exception as exc:  # noqa: BLE001 - the week file is a convenience; the outcome and records are the truth
        found.setdefault(classes.JOB_KEY, "after_step_failed")
        return f"after step failed: {type(exc).__name__}: {exc}"[:300]
    if reported is not None:
        reported.append(week_name)
    if texts is not None and isinstance(result, dict) and isinstance(result.get("report_text"), str):
        texts[week_name] = result["report_text"]
    return None


def run_start_checks(ws) -> list[dict]:
    """`doctor.api_checks` with doctor's transport, only when a Keychain is in reach, as `doctor.run` does."""
    from mseo import doctor

    if not doctor.keychain_available(ws):
        return []
    return doctor.api_checks(ws, transport=doctor.TRANSPORT)


def precheck(ws, api_check: Callable, job_sources) -> tuple[dict | None, list[dict], dict[str, tuple[str, str]]]:
    """(the first failing required item, every failing required item, {optional source: (class, detail)}) from the
    run-start API checks, for the sources in `job_sources` only (a source the job does not pull cannot stop it). An
    exception from the checks is a failing required check (fail closed), with no source. Every failed item counts,
    one that carries `fallback_reason` too: sealed workspaces are API-only (2026-11-28), so the CUJ 4 browser fallback
    that once let such a source run is gone and a disabled API or a spent quota refuses or skips like any failure."""
    try:
        items = api_check(ws)
    except Exception as exc:  # noqa: BLE001 - reported as the precheck failure, never a crash
        crash = {"source": None, "detail": f"the API checks could not run ({type(exc).__name__}: {exc})"[:300]}
        return crash, [crash], {}
    failed = [i for i in items if not i.get("ok") and i.get("source") in job_sources]
    required = [i for i in failed if i.get("report") != "optional"]
    optional: dict[str, tuple[str, str]] = {}
    for i in failed:
        if i.get("report") == "optional":
            optional.setdefault(i["source"], (i.get("cls") or "agent_error", f"API check: {i['check']}: {i['detail']}"[:300]))
    return (required[0] if required else None), required, optional


def relogin_command(ws, source: str | None) -> str | None:
    """The re-auth command for `source`'s API credential, as doctor's fix text names it (api_pull.relogin_hint without
    its `run` wrapper); None for a source with no API adapter."""
    from mseo.adapters import api_pull

    if source not in api_pull.ADAPTERS:
        return None
    return api_pull.relogin_hint(source, ws.slug).removeprefix("run `").removesuffix("`")


def _newest_ok(recs: list[dict], source: str) -> str | None:
    ends = [(r.get("period") or {}).get("end", "") for r in recs if r["source"] == source and r["status"] == "ok"]
    return max(ends) if ends else None


def stale_in_job(ws, run_ids: list[str], today: dt.date, job_sources: list[str]) -> list[dict]:
    """The required sources in `job_sources` (what this job pulls) with no ok or empty record among `run_ids` (section 6), in
    registry order: {source, newest, detail}. As the watchdog and the monthly job do, a source whose every record ends
    inside its fresh_days window was first pulled there and is exempt."""
    mine = []
    for run_id in run_ids:
        try:
            mine.append(run_record.load(ws.path("data", "runs", run_id, "record.json"), ws=ws))
        except (OSError, ValueError, run_record.RecordInvalid):
            continue
    pulled = set(job_sources)
    every = None
    out = []
    for name, src in sources_mod.REGISTRY.items():
        if src.report != "required" or name not in pulled:
            continue
        if any(r["source"] == name and r["status"] in DONE for r in mine):
            continue
        every = run_record.load_all(ws) if every is None else every
        cutoff = (today - dt.timedelta(days=src.fresh_days)).isoformat()
        ends = [(r.get("period") or {}).get("end", "") for r in every if r["source"] == name]
        if ends and min(ends) >= cutoff:  # first pulled inside the window: no full cycle yet
            continue
        newest = _newest_ok(every, name)
        detail = (f"this job has no ok record for it; newest ok data ends {newest}" if newest
                  else "this job has no ok record for it, and no earlier one exists")
        out.append({"source": name, "newest": newest, "detail": detail})
    return out


def seal_problems(ws, seal_check: Callable, migrate: Callable) -> list[str]:
    """The pull seal's problems after the one-time /1 migration (section 4.4) and the sibling update (a customer
    added or removed: seal.adopt_siblings). The wrapper holds the workspace lock, so neither can race another job. Fail closed: any exception from either step is a problem (the job
    ends seal_blocked, exit 3), with its text, never a crash."""
    try:
        migrate(ws)
    except Exception as exc:  # noqa: BLE001 - reported as the seal problem, not swallowed
        return [f"the seal could not be brought up to date ({type(exc).__name__}: {exc})"[:500]]
    try:
        return seal_check(ws, scope=seal.PULL)
    except Exception as exc:  # noqa: BLE001 - reported as the seal problem, not swallowed
        return [f"the seal could not be checked ({type(exc).__name__}: {exc})"[:500]]


def run_job(ws, *, week: str | None = None, job_id: str, scheduled_for=None, now: dt.datetime | None = None,
            runner=None, pulls: dict | None = None, identity_check: Callable = identity.identity_check,
            browser_wait_s: float = lock.BROWSER_WAIT_S, after: Callable | None = None,
            seal_check: Callable = seal.check_seal, migrate: Callable = seal.prepare_for_job,
            alert: Callable | None = None, report: Callable | None = None, test_day: str | None = None,
            api_check: Callable | None = None, keychain_probe: Callable | None = None,
            notify: Callable | None = None) -> dict:
    """One weekly job. With `test_day` it runs on the test view of the workspace (section 8): every record, outcome,
    week and report it writes goes under data/<d>/_test/<day>/; the lock, seal and budget are the same.
    `api_check(ws)` gives the run-start API check items (default `run_start_checks`). `keychain_probe(ws)` is the
    run-start Keychain probe (default `secrets.locked_reason`) and `notify(title, text)` the notification a locked
    Keychain posts in place of the email (default `notify.post`)."""
    if test_day is not None:
        ws = ws.with_test(test_day)
    started = now or dt.datetime.now(dt.timezone.utc)
    from mseo.adapters import api_pull

    pulls = pulls if pulls is not None else default_pulls()
    run_ids: list[str] = []
    usage: dict = {}
    checks: dict = {}
    found: dict[str, str] = {}  # source (or _job) -> class; a source pulled without a problem is left out
    reported: list[str] = []  # the week whose report this job's after step wrote
    report_texts: dict[str, str] = {}  # that report's text, as the after step built it
    job_detail: dict = {}  # the source behind a job-level class (precheck_failed, stale_required)

    def build(error: str | None, shared: bool, status: str | None) -> dict:
        return outcome.build(job_id=job_id, workspace=ws.slug, status=status or classes.job_status(found.values()),
                             scheduled_for=scheduled_for, started=started,
                             finished=now or dt.datetime.now(dt.timezone.utc), run_ids=run_ids,
                             identity_check=checks, identity_shared=shared, usage=usage or None, error=error,
                             sources=dict(found) or None, job_detail=job_detail or None)

    def finish(error: str | None, shared: bool = False, status: str | None = None) -> dict:
        """Build, email the report, alert, then write once. The report email goes first, so a report that did not
        send is `report_email_failed` (D6) and the alert sent after it says so."""
        week_done = reported[0] if reported else None
        out = with_report(ws, build(error, shared, status), week_done, report, text=report_texts.get(week_done or ""))
        not_sent = email_failure(out)
        if not_sent is not None:
            if classes.JOB_KEY not in found:  # an earlier job-level class keeps its own; the error still says it
                found[classes.JOB_KEY] = "report_email_failed"
                job_detail.update(source="report_email", detail=not_sent)
            error = "; ".join(e for e in (error, f"the weekly report email was not sent: {not_sent}") if e)
            out = {**build(error, shared, status), "report_email": not_sent}
        out = with_alert(ws, out, ALERT_AT_ONCE if not_sent is None else (out["status"],), alert)
        outcome.write(ws.path("data", "outcomes"), out, ws=ws)
        return out

    by_api: list[str] = []  # the Google sources this job pulls by API first (set below)
    fell_back: list[str] = []  # those whose API record declared a fallback: pulled with the browser under the lock
    reasons: dict[str, str] = {}  # each fell_back source's fallback_reason, passed on to its browser pull

    def via_api() -> set[str]:
        return set(by_api) - set(fell_back)

    def skip(source: str, cls: str, detail: str, api=None) -> None:
        run_ids.append(_skip_record(ws, source, cls, detail, period, job_id, now,
                                    api=via_api() if api is None else api))
        found[source] = cls

    locked = (keychain_probe or secrets.locked_reason)(ws)
    if locked is not None:  # before the seal (signing reads the Keychain) and before any pull
        found[classes.JOB_KEY] = "keychain_locked"
        out = notify_mod.with_notice(ws, build(f"the login Keychain is locked: {locked}"[:500], False, None),
                                     "weekly", notify)  # no email: its SMTP password is in the same Keychain
        outcome.write(ws.path("data", "outcomes"), out, ws=ws)
        return out
    problems = seal_problems(ws, seal_check, migrate)
    if problems:  # nothing was pulled and nothing is skipped: the job never started (section 3, exit 3)
        found[classes.JOB_KEY] = "seal_blocked"
        return finish("the seal is not current: " + "; ".join(problems))
    ledger.ensure_started(ws)  # the first job after the upgrade: after the seal check, before any agent runs
    first, required_failed, pre_skips = precheck(ws, api_check or run_start_checks,
                                                 {s for s in week_mod.week_sources(ws) if s in pulls})
    if first is not None:  # nothing is pulled and no tokens are spent (CUJ 3)
        found[classes.JOB_KEY] = "precheck_failed"
        if first.get("source"):
            job_detail.update(source=first["source"], detail=first.get("detail"))
            relogin = relogin_command(ws, first["source"])
            if relogin:
                job_detail["relogin"] = relogin
        return finish("the run-start API check failed: " + "; ".join(
            f"{i['source']}: {i.get('check', 'API check')}: {i['detail']}" if i.get("source") else i["detail"]
            for i in required_failed)[:1000])
    budget = (ws.config.get("budget") or {}).get("weekly_tokens")
    if not budget:
        return finish("customer.json has no budget.weekly_tokens; set it before scheduling", status="failed")
    period = export.resolve_period(ws, week=week, start=None, end=None)
    sources = [s for s in week_mod.week_sources(ws) if s in pulls]
    job_sources = list(sources)  # every source this job pulls or reuses: the freshness gate's scope
    # a re-run on the job's day keeps what an earlier run that day landed (the week mixes that day's pulls) and pulls
    # only the rest
    day = week_mod.job_day(job_id, ws.config["timezone"])
    landed = {s: rid for s in sources if (rid := week_mod.pulled_today(ws, s, period, day)) and _landed(ws, rid)}
    run_ids.extend(landed.values())
    sources = [s for s in sources if s not in landed]
    off = off_browser(ws)  # the API set, before the pre-skips: a run-start skip is an API source's
    for source in [s for s in sources if s in pre_skips]:  # an optional source whose API check failed
        skip(source, *pre_skips[source], api=off)
    sources = [s for s in sources if s not in pre_skips]

    def pull_under_lock() -> dict:
        """Everything that needs the browser: the identity check and the pulls. The job's end is decided here and
        finished after the lock is released, so its alert never goes out while the browser is held."""
        checked = [s for s in on_browser if s not in week_mod.COMPANIONS]  # a companion has no sign-in to check
        by = dict(sources=checked, now=now, period=period, job_id=job_id, api=())  # every source here is a browser one
        try:
            check = identity_check(ws, runner=runner, **by) if runner is not None else identity_check(ws, **by)
        except seal.StaleSeal as exc:
            found[classes.JOB_KEY] = "seal_blocked"
            return {"end": f"the seal is not current: {exc}", "shared": False}
        checks.update(check.get("results") or {})
        if check.get("run_id"):
            run_ids.append(check["run_id"])
        shared = check.get("status") == "shared"
        found_by_check = check.get("classes", {})
        details = check.get("details") or {}
        if check.get("status") not in ("ok", "shared", "failed"):
            trigger = classes.stop_class(found_by_check.values()) or "identity_mismatch"
            for source in [*on_browser, *no_browser]:  # the API pulls before the lock keep their own records
                skip(source, trigger, f"identity check: {details.get(source) or trigger}")
            refused = "the identity check refused: " + ", ".join(
                f"{s} {r}" for s, r in sorted(checks.items()) if r not in ("ok", "manual", identity.API))
            after_error = _run_after(ws, after, week or week_label(period), found, job_id, reported, run_ids,
                                     job_detail, job_sources, texts=report_texts)  # week.json and the report still
            return {"end": "; ".join([refused] + ([after_error] if after_error else [])), "shared": shared}
        blocked.update({s: (found_by_check.get(s) or "agent_error", f"identity check: {details.get(s) or 'not pulled'}")
                        for s in check.get("not_pulled", [])})
        crashes, stop_error = pull_each(on_browser, later=no_browser)
        return {"end": None, "shared": shared, "crashes": crashes, "stop_error": stop_error}

    by_api[:] = [s for s in sources if s in off and s not in NO_BROWSER]  # before the lock: API first
    no_browser = [s for s in sources if s in NO_BROWSER]  # after it: a long paid rank check never holds the browser
    blocked: dict = {}

    def pull_each(todo: list[str], later: list[str] | None = None,
                  fallback: list[str] | None = None) -> tuple[list[str], str | None]:
        """Pull each source in `todo`. A stop also skips every source in `later` and empties it in place, so the
        sources meant for after the browser lock (`no_browser`) are not pulled once the run has stopped. With
        `fallback`, a source whose API record declares a fallback (`api_pull.falls_back`) keeps its record, counts no
        class and is appended to `fallback` for the browser, which is passed the record's `fallback_reason`."""
        later = later if later is not None else []
        crashes, stop_error = [], None
        for i, source in enumerate(todo):
            if source in blocked:
                skip(source, *blocked[source])
                continue
            spent = tokens(usage)
            if spent >= budget:
                run_ids.append(_budget_record(ws, source, period, job_id, now, spent, budget))
                found[source] = "budget_exceeded"
                continue
            # force: every job pulls fresh, so its report never shows an earlier pull (the freshness rule, runbook)
            kw = dict(job_id=job_id, now=now, signed_in=checks.get(source) not in SELF_SIGN_IN, force=True)
            if runner is not None:
                kw["runner"] = runner
            if source in fell_back:
                kw["browser"] = True
                kw["fallback_reason"] = reasons[source]
            try:
                code, rec, line = pulls[source](ws, period, **kw)
            except seal.StaleSeal as exc:  # the seal changed during the run: this source and the rest are not pulled
                found[classes.JOB_KEY] = "seal_blocked"
                stop_error = f"the seal is not current: {exc}"
                for rest in [*todo[i:], *later]:
                    skip(rest, "agent_error", f"not pulled: the seal went stale during the run ({exc})"[:300])
                later.clear()
                break
            except Exception as exc:  # noqa: BLE001 - one source crashing must not stop the next
                detail = f"{source} crashed: {type(exc).__name__}: {exc}"[:300]
                crashes.append(detail)
                skip(source, "crash", detail)
                continue
            if rec is None:  # forced pulls always write a record; none means this job has no fresh data for it
                skip(source, "agent_error", f"{source} returned no record: {line}"[:300])
                continue
            # an Ads pull may run the Report Editor after the sheet; a browser pull may retry a misread account
            for r in (rec.get("preceded_by"), rec.get("retry_of"), rec):
                if r is not None:
                    run_ids.append(r["run_id"])
                    _add(usage, r.get("usage"))
            if fallback is not None and api_pull.falls_back(source, rec):
                fallback.append(source)
                reasons[source] = rec["fallback_reason"]
                continue
            cls = _pull_class(rec)
            if cls is None:
                continue
            found[source] = cls
            stop_error = _react(ws, source, rec, cls, [*todo[i + 1:], *later], blocked, skip, api=via_api())
            if stop_error:
                later.clear()
                break
        return crashes, stop_error

    # a stop by API (another account) skips the browser sources too; no_browser is then skipped by the stop_error below
    api_crashes, stop_error = pull_each(by_api, later=[*(s for s in sources if s not in off), *no_browser],
                                        fallback=fell_back) if by_api else ([], None)
    on_browser = [] if stop_error else [s for s in sources if s not in off or s in fell_back]  # the fixed order
    if stop_error:  # a source queued for the browser before the stop keeps a record of why it was not pulled
        stop_cls = next((c for s, c in found.items() if s != classes.JOB_KEY
                         and classes.CLASSES[c].effect == classes.STOP_RUN), "agent_error")
        for source in fell_back:
            skip(source, stop_cls, f"not pulled by browser: {stop_error}"[:300])
    if not on_browser:  # no browser source left: all landed earlier that day, by API, or the run stopped
        got = {"end": None, "shared": False, "crashes": [], "stop_error": stop_error}
    else:
        with lock.browser_lock(wait_s=browser_wait_s) as held:
            if not held:
                for source in fell_back:
                    skip(source, "agent_error", "not pulled by browser: the browser lock stayed held")
                found[classes.JOB_KEY] = "not_run"
                return finish(f"the browser lock stayed held for {browser_wait_s:.0f} s "
                              f"(holder pid {lock.holder('browser')})", status="not_run")
            got = pull_under_lock()
    if got["end"] is not None:  # refused by the identity check, or a stale seal inside it
        return finish(got["end"], got["shared"])
    crashes, stop_error, shared = api_crashes + got["crashes"], got["stop_error"], got["shared"]
    if no_browser and stop_error is None:  # a long paid rank check never holds the browser other jobs wait for
        more, stop_error = pull_each(no_browser)
        crashes += more
    after_error = _run_after(ws, after, week or week_label(period), found, job_id, reported, run_ids, job_detail,
                             job_sources, texts=report_texts)
    failed = [s for s in found if s != classes.JOB_KEY and classes.CLASSES[found[s]].effect != classes.NONE]
    parts = (([stop_error] if stop_error else []) + ([f"{len(failed)} source(s) not ok"] if failed else [])
             + crashes + ([after_error] if after_error else []))
    return finish("; ".join(parts) or None, shared)


def week_label(period: dict) -> str:
    """The ISO week of the period's first day, e.g. 2026-W44."""
    return run_record.week_label(dt.date.fromisoformat(period["start"]))


def _analyze(ws, week_name: str) -> str:
    """The analysis steps feed the report; each step already isolates its own failure, and a crash of the whole
    run is returned (not raised) so the report is still written."""
    from mseo import analyze

    try:
        out = analyze.run(ws, week_name)
    except Exception as exc:  # noqa: BLE001 - the report must still be written
        return f"error: {type(exc).__name__}: {exc}"[: analyze.DETAIL_CHARS]
    bad = analyze.failed(out)
    return f"error in: {', '.join(bad)}" if bad else "ok"


def _tracking_failure(ws, week_name: str) -> list[str] | None:
    """The failed check names when the tracking gate's verdict for the week (written during this after step) is a
    fail, else None: then a BatchError from propose was not the tracking gate's."""
    from mseo.fsutil import read_regular

    path = ws.path("data", "weeks", f"{week_name}.tracking.json")
    try:
        verdict = json.loads(read_regular(path).decode("utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(verdict, dict) or verdict.get("status") != "fail":
        return None
    return [str(c.get("name")) for c in verdict.get("checks") or [] if isinstance(c, dict) and c.get("status") == "fail"]


def propose_batch(ws, week_name: str, data: dict) -> tuple[str | None, str | None, list[str]]:
    """Section 7: propose the Ads batch when google_ads ended ok in this job (`data` is the week file). (batch_id,
    tracking status, report lines). When the tracking gate fails, propose writes a repair batch of conversion settings
    (tracking `fail`, a report line asking for its approval) or, with nothing it can repair, refuses: no batch and a
    report line naming the failed checks. Any other error raises, so the job records after_step_failed."""
    from mseo.ads import batch

    if ((data.get("sources") or {}).get("google_ads") or {}).get("status") != "ok":
        return None, None, []
    try:
        proposed = batch.propose(ws, week_name)
    except batch.BatchError:
        failed = _tracking_failure(ws, week_name)
        if failed is None:
            raise
        names = ", ".join(failed) or "a check"
        return None, "fail", ["", "## Ads batch", "",
                              f"No batch was proposed for {week_name}: the conversion tracking gate failed "
                              f"({names}). Fix the conversion setup (`mseo ads tracking --workspace {ws.slug} --week {week_name}`); the "
                              "next weekly run proposes again."]
    if proposed.get("tracking_repair"):
        bid = proposed.get("batch_id")
        return bid, "fail", ["", "## Ads batch", "",
                             f"The conversion tracking gate failed for {week_name} "
                             f"({', '.join(proposed.get('tracking_failed') or []) or 'a check'}), so batch {bid} holds only "
                             f"{len(proposed.get('items') or [])} conversion setting repair(s) that make each lead count "
                             "once; other Ads changes wait until it passes. This week's actions, at the top, say how "
                             "to approve them."]
    return proposed.get("batch_id"), None, []


def assemble_and_compare(ws, week_name: str, *, job_id: str | None = None) -> dict:
    """The scheduled job's after step: write data/weeks/<W>.json from this job's records only (never an earlier
    pull), the shadow verdict, the analysis, the Ads batch (when google_ads ended ok), then data/weeks/<W>.report.md,
    which lists the batch. All are also CLI commands. Returns the report text it wrote as `report_text`, so the job
    emails exactly that text."""
    from mseo import shadow, week, week_report

    for suffix in ("json", "shadow.json", "tracking.json", "report.md"):  # an earlier job's files never outlive a
        ws.path("data", "weeks", f"{week_name}.{suffix}").unlink(missing_ok=True)  # failed rebuild
    data = week.assemble(ws, week_name, job_id=job_id)
    verdict = shadow.compare(ws, week_name)
    analysis = _analyze(ws, week_name)
    batch_id, tracking, lines = propose_batch(ws, week_name, data or {})
    todo_error = week_report.sync_todos(ws)  # before the report, which links each to-do
    text = week_report.report(ws, week_name)
    if todo_error:
        lines = [*lines, "", "## To-do list", "", f"Not fully updated ({month_report.one_line(todo_error)}). A decision "
                 "without a to-do shows its commands above."]
    if lines:
        text = text.rstrip("\n") + "\n" + "\n".join(lines) + "\n"
    write_atomic(ws.path("data", "weeks", f"{week_name}.report.md"), text)
    out = {"week": week_name, "shadow": verdict.get("status"), "analysis": analysis, "report_text": text}
    return {**out, **({"batch": batch_id} if batch_id else {}), **({"tracking": tracking} if tracking else {})}
