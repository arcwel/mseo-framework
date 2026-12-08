"""The monthly job (section 7): writes the previous month's report draft without a person starting it.

launchd fires it at `schedule.monthly.time` (default 07:00) on `schedule.monthly.days` (default 2-15). Each firing does nothing (no outcome) until every ISO week overlapping the
month has a week file, then writes the draft once with `TODO:` notes where a person's sentence belongs. On the last day of the window in
the next month it writes the draft whatever is missing. It runs no agent and no browser, so it checks no seal and
does not go through the wrapper; it writes its own outcome. It takes its own `monthly-<slug>` lock (not the weekly
job's), so of two overlapping firings only one writes: the other does nothing.
"""

from __future__ import annotations

import datetime as dt
import sys
from typing import Callable
from zoneinfo import ZoneInfo

from mseo import report, sources
from mseo.fsutil import read_regular
from mseo.run import classes, outcome
from mseo.run import record as run_record
from mseo.run.record import RecordInvalid
from mseo.runner import lock
from mseo.runner import schedule
from mseo.runner.weekly import with_alert

DONE = ("ok", "partial")  # a draft was written for the month: later firings do nothing
ALREADY_THERE = "draft already exists, not overwritten"
ALERT_AT_ONCE = ("failed", "partial")  # sent before the outcome is written (D4); an ok draft waits for the watchdog


class MonthlyWindowInvalid(Exception):
    """schedule.monthly.days.first is after its last: the job refuses to run (exit 3)."""


def _today(ws, now: dt.datetime) -> dt.date:
    return now.astimezone(ZoneInfo(ws.config["timezone"])).date()


def default_month(ws, now: dt.datetime) -> str:
    """The calendar month before today's, in the customer's zone."""
    return report.previous_month(_today(ws, now).strftime("%Y-%m"))


def _deadline(ws, month: str) -> dt.date:
    """The window's last day in the month after `month` (day 15 by default): from then the draft is written whatever
    is missing."""
    _, last = report.month_period(month)
    return (last + dt.timedelta(days=1)).replace(day=schedule.monthly_window(ws)[0][-1])


def already_written(ws, month: str) -> bool:
    """True when a monthly outcome for `month` says the draft was written (ok or partial)."""
    folder = ws.path("data", "outcomes")
    for path in sorted(folder.glob("*-monthly-*.json")) if folder.is_dir() else []:
        try:
            out = outcome.load(path)
        except (OSError, ValueError, RecordInvalid) as exc:  # as the watchdog does: one bad file must not stop the job
            print(f"warning: skipped unreadable outcome {path.name}: {exc}", file=sys.stderr)
            continue
        if out.get("month") == month and out["status"] in DONE:
            return True
    return False


def gaps(ws, weeks: dict[str, dict | None]) -> list[str]:
    """Why the draft is not complete: each week with no week file, and each enabled source not available in a week
    that has one. The report itself says the same to the customer in its own words."""
    out = [f"no week file for {w}" for w, data in weeks.items() if data is None]
    starts = report.source_starts(ws)  # a week before a source's first ok week predates it: not a gap
    for w, data in weeks.items():
        entries = (data or {}).get("sources") or {}
        out += [f"{s} not available in {w}" for s in ws.enabled_sources()
                if data is not None and (entries.get(s) or {}).get("status") != "ok"
                and not (s in starts and w < starts[s])]
    return out


def stale_required(ws, today: dt.date) -> list[dict]:
    """Each required source the workspace pulls whose newest ok run record ends before today - fresh_days, in registry
    order: {source, newest (None when it has no ok record), cutoff}. As the watchdog does, a source whose every record
    ends inside the window was first pulled there and is exempt: it has not had a full cycle yet. Reads run records
    only (section 6): no API call."""
    enabled = set(ws.enabled_sources())
    recs = [r for r in run_record.load_all(ws) if not outcome.is_delivery_job(r.get("job_id"))]  # month pulls end on the month's last day
    out = []
    for name, src in sources.REGISTRY.items():
        if src.report != "required" or name not in enabled:
            continue
        cutoff = (today - dt.timedelta(days=src.fresh_days)).isoformat()
        ends = [(r.get("period") or {}).get("end", "") for r in recs if r["source"] == name]
        if ends and min(ends) >= cutoff:
            continue
        ok = [(r.get("period") or {}).get("end", "") for r in recs if r["source"] == name and r["status"] == "ok"]
        newest = max(ok) if ok else None
        if newest is None or newest < cutoff:
            out.append({"source": name, "newest": newest, "cutoff": cutoff})
    return out


def _stale_detail(s: dict) -> str:
    if s["newest"] is None:
        return f"no ok run record (needs one ending on or after {s['cutoff']})"
    return f"newest ok data ends {s['newest']} (needs {s['cutoff']} or later)"


def _wording(r: dict) -> list[str]:
    return [f"line {p['line']}: '{p['found']}' is banned wording; use {p['use']}" for p in r["wording_problems"]]


def _todos(text: str) -> int:
    return sum(1 for line in text.splitlines() if report.TODO in line)


def _report_there(ws, month: str) -> bool:
    return ws.path("data", "reports", f"{month}.md").exists()


def _draft(ws, month: str, weeks: dict) -> tuple[str, str | None, int]:
    """(status, error, todo) after writing the draft. Failed, with nothing written, when no week touches the month
    or the file cannot be written. A report already in place (written by hand, or by `mseo report monthly`) is never
    overwritten: the outcome is partial and says so, which also stops later firings."""
    existing = ws.path("data", "reports", f"{month}.md")
    if _report_there(ws, month):
        return "partial", ALREADY_THERE, _todos(read_regular(existing).decode("utf-8", errors="replace"))
    try:
        r = report.build(ws, month, skeleton=True)
    except report.ReportError as exc:
        return "failed", str(exc), 0
    try:
        report.write(ws, month, r["report"])  # written even with wording problems: the outcome lists them
    except OSError as exc:
        return "failed", f"data/reports/{month}.md could not be written: {exc}", 0
    todo = _todos(r["report"])
    problems = gaps(ws, weeks) + _wording(r)
    return ("partial" if problems else "ok"), "; ".join(problems) or None, todo


def run_monthly(ws, *, month: str | None, now: dt.datetime | None = None,
                alert: Callable | None = None) -> dict | None:
    """The five steps of section 7. None (and nothing written) when the draft exists, the weeks are not in yet or
    another firing holds the monthly lock."""
    started = now or dt.datetime.now(dt.timezone.utc)
    month = month or default_month(ws, started)
    report.month_period(month)  # a malformed month raises ReportError before anything is read or written
    problem = schedule.monthly_problem(ws)
    if problem:
        raise MonthlyWindowInvalid(f"{problem}: fix customer.json; the monthly job did not run")
    with lock.monthly_lock(ws.slug) as held:
        if not held:
            return None
        return _run_locked(ws, month=month, started=started, now=now, alert=alert)


def has_work(ws, month: str, now: dt.datetime) -> bool:
    """Whether a firing for `month` at `now` has work: the draft is not written yet (and the month is not before the
    data starts), or the delivery part has work (`delivery.monthly.has_work`)."""
    from mseo.delivery import monthly as delivery_monthly

    if not already_written(ws, month) and not report.before_start(ws, month):
        return True
    return delivery_monthly.has_work(ws, month, today=_today(ws, now), now=now)


def keychain_locked(ws, *, month: str, now: dt.datetime | None = None, probe: Callable | None = None,
                    notify: Callable | None = None) -> dict | None:
    """The run-start Keychain probe of the monthly job (both parts: the delivery part pulls by API and emails). When
    the login Keychain is locked: a `failed` monthly outcome with class `keychain_locked` (never "draft written", so
    the next firing once it is unlocked still drafts), a macOS notification in place of the email, and the outcome is
    returned; None when the Keychain can be read. A firing with no work (`has_work`) is not probed: a lock it would
    meet blocks nothing, and an outcome it wrote would be the month's newest, which no later firing replaces."""
    from mseo import notify as notify_mod, secrets

    report.month_period(month)  # a bad --month is still a usage error, never an outcome
    started = now or dt.datetime.now(dt.timezone.utc)
    if not has_work(ws, month, started):
        return None
    locked = (probe or secrets.locked_reason)(ws)
    if locked is None:
        return None
    out = outcome.build(job_id=outcome.new_job_id(kind="monthly", now=started), workspace=ws.slug, status="failed",
                        scheduled_for=None, started=started, finished=now or dt.datetime.now(dt.timezone.utc),
                        run_ids=[], identity_check={}, identity_shared=False, usage=None,
                        error=f"the login Keychain is locked: {locked}"[:500], month=month,
                        sources={classes.JOB_KEY: "keychain_locked"})
    out = notify_mod.with_notice(ws, out, "monthly", notify)  # no email: its SMTP password is in the same Keychain
    outcome.write(ws.path("data", "outcomes"), out, ws=ws)
    return out


def run_delivery(ws, *, month: str | None, now: dt.datetime | None = None, alert: Callable | None = None,
                 runner=None) -> dict | None:
    """The delivery part (docs/designs/report-delivery.md, section 10): pull the calendar month, draft the four
    sentences, record where the customer report stands. It runs an agent (no tools, one turn) and checks the seal, and
    sends nothing to a customer. None when it did nothing or another firing holds the monthly lock. Independent of the
    draft part: neither's result changes the other."""
    from mseo.delivery import monthly as delivery_monthly

    started = now or dt.datetime.now(dt.timezone.utc)
    month = month or default_month(ws, started)
    report.month_period(month)
    with lock.monthly_lock(ws.slug) as held:
        if not held:
            return None
        return delivery_monthly.step(ws, month, started=started, now=now or dt.datetime.now(dt.timezone.utc),
                                     alert=alert, runner=runner)


def _run_locked(ws, *, month: str, started: dt.datetime, now: dt.datetime | None,
                alert: Callable | None) -> dict | None:
    if already_written(ws, month) or report.before_start(ws, month):
        return None
    weeks = report.load_weeks(ws, month)
    if any(data is None for data in weeks.values()) and _today(ws, started) < _deadline(ws, month):
        return None
    job_id = outcome.new_job_id(kind="monthly", now=started)
    job_sources = job_detail = None
    try:  # the inputs are agent-writable: any error is a failed outcome with an alert, never a silent crash
        stale = [] if _report_there(ws, month) else stale_required(ws, _today(ws, started))
        if stale:  # section 6: never a report from stale required data, even on day 15
            status, todo = "failed", 0
            error = "; ".join(f"required source {s['source']} is stale: {_stale_detail(s)}" for s in stale) + (
                "; no report was built")
            job_sources = {classes.JOB_KEY: "stale_required"}
            job_detail = {"source": stale[0]["source"], "detail": _stale_detail(stale[0]), "newest": stale[0]["newest"]}
        else:
            status, error, todo = _draft(ws, month, weeks)
    except Exception as exc:  # noqa: BLE001 - reported in the outcome and the alert
        status, error, todo = "failed", f"the draft could not be made: {type(exc).__name__}: {exc}", 0
    out = outcome.build(job_id=job_id, workspace=ws.slug, status=status, scheduled_for=None, started=started,
                        finished=now or dt.datetime.now(dt.timezone.utc), run_ids=[],
                        identity_check={}, identity_shared=False, usage=None, error=error, month=month, todo=todo,
                        sources=job_sources, job_detail=job_detail)
    out = with_alert(ws, out, ALERT_AT_ONCE, alert)  # build, send, then write once
    outcome.write(ws.path("data", "outcomes"), out, ws=ws)
    return out
