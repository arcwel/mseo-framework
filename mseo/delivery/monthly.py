"""The delivery part of the monthly job (docs/designs/report-delivery.md, section 10).

From day 5 of the next month it pulls the calendar month by API, runs the drafting agent once, builds the customer
version and records where the report stands as a `delivery` outcome: `waiting` for a source, `ready` for the operator to
approve, or `held` with a reason. It emails the operator when the status changes to ready or held, and never sends
anything to a customer: that is `mseo report approve` and `mseo report send`, at a terminal.
"""

from __future__ import annotations

import datetime as dt
from typing import Callable
from zoneinfo import ZoneInfo

from mseo import report, watchdog, workspace
from mseo.delivery import approval, customer, draft, recipients, render, store
from mseo.delivery import month as month_mod
from mseo.run import classes, outcome
from mseo.run.record import utc
from mseo.runner.weekly import with_alert

PULL_FROM_DAY = 5
DELIVER_BY_DAY = 10
WHY_CHARS = 300
NOTIFY = ("ready", "held")  # the statuses that email the operator when they are newly written
# the delivery states that make `mseo run monthly` exit non-zero (D6): held by the gate, or a send that failed or ended
# unclear. `ready` (waiting for the operator's approval) and `waiting` (for a source) are not failures.
FAILED = ("held", "not_sent", "unknown")


def _local_today(ws, now: dt.datetime) -> dt.date:
    return now.astimezone(ZoneInfo(ws.config["timezone"])).date()


def _day_in_next_month(month: str, day: int) -> dt.date:
    return (report.month_period(month)[1] + dt.timedelta(days=1)).replace(day=day)


def _outcomes(ws, month: str) -> list[dict]:
    """The month's delivery outcomes, oldest first. A file that cannot be read is skipped: it only means one more
    outcome is written."""
    folder = ws.path("data", "outcomes")
    found = []
    for path in sorted(folder.glob("*-delivery-*.json")) if folder.is_dir() else []:
        try:
            out = outcome.load(path)
        except (OSError, ValueError):
            continue
        if outcome.job_of(out) == "delivery" and out.get("month") == month:
            found.append(out)
    return found


def _stopped(ws, month: str, now: dt.datetime) -> bool:
    """A live approval, or a sent record in any state, ends the delivery part for the month."""
    try:
        sent = store.load_sent(ws, month)
        record = store.load_approval(ws, month)
    except (store.StoreError, OSError, ValueError):
        return False
    return sent is not None or approval.live(record, now)


STEP_STATES = ("waiting", "ready", "held")  # what the delivery step records; send results come from the sent record
SENT_STATE = {"sent": "sent", "failed": "not_sent", "sending": "unknown", "unknown": "unknown"}


def is_test_send(out: dict) -> bool:
    """A `report send --to-operator` outcome: marked `delivery.test`; one written before the mark is a test_sent, or a
    failure whose why starts "test send"."""
    d = out.get("delivery") or {}
    return d.get("test") is True or d.get("status") == "test_sent" or str(d.get("why") or "").startswith("test send ")


def latest_state(ws, month: str, now: dt.datetime) -> str | None:
    """Where the month's customer report stands, for the monthly job's exit: the customer send's result from the sent
    record (sent, not_sent for failed, unknown for sending or unknown; unknown too when the record cannot be read),
    else the newest waiting, ready or held outcome the delivery step wrote, else None. Test sends never count: a test
    after a failed send does not hide it, and a failed test does not fail the month. A held report the operator has
    since approved is no longer held: the approval, not a new outcome, records that."""
    try:
        sent = store.load_sent(ws, month)
    except (store.StoreError, OSError, ValueError):
        return "unknown"
    if sent is not None:
        if sent["state"] == "failed" and store.last_delivered(sent):
            return "sent"  # a correction that failed: the customer still has the earlier send
        return SENT_STATE[sent["state"]]
    steps = [o for o in _outcomes(ws, month)
             if not is_test_send(o) and (o.get("delivery") or {}).get("status") in STEP_STATES]
    state = steps[-1]["delivery"]["status"] if steps else None
    return None if state == "held" and _stopped(ws, month, now) else state


def _needs_pull(ws, month: str, today: dt.date) -> bool:
    try:
        current = month_mod.load_month(ws, month)
    except month_mod.MonthInvalid:
        return True
    if current is None or month_mod.unusable(current, month_mod.required(ws)):
        return True
    return (today - dt.date.fromisoformat(current["as_of"])).days > approval.MAX_AS_OF_AGE


def _why(text: str) -> str:
    return text if len(text) <= WHY_CHARS else text[:WHY_CHARS - 1] + "…"


def _existing_problems(ws, month: str, today: dt.date) -> tuple[list[str], list[str], customer.CustomerReport]:
    """The sentence-rule and gate problems of the customer version as it is built now from the month files and the
    sentences already written."""
    rep = customer.build(ws, month, sentences=draft.load_sentences(ws, month), today=today)
    slots = approval.load_slots(ws, month)
    text = render.text(rep)
    draft.write_preview(ws, month, text)
    return approval.sentence_problems(ws, rep, slots), approval.text_problems(ws, text), rep


def _held_for(status: str) -> str:
    return {draft.SEAL_BLOCKED: "seal_blocked", draft.AGENT_FAILED: "agent_failed", draft.REFUSED: "sentences_refused",
            draft.GATE_REFUSED: "gate_refused"}.get(status, "agent_failed")


def _decide(ws, month: str, *, today: dt.date, now: dt.datetime, runner) -> dict:
    """The delivery state to record: {status, held_for, why, as_of, usage}."""
    current = month_mod.load_month(ws, month)
    wanted = month_mod.required(ws)
    missing = month_mod.unusable(current, wanted)
    state = {"as_of": current["as_of"] if current else None, "usage": None, "held_for": None}
    if missing and today < _day_in_next_month(month, DELIVER_BY_DAY):
        return {**state, "status": "waiting", "why": _why("waiting for " + ", ".join(missing))}
    usage = None
    if draft.load_sentences(ws, month) is None:
        result = draft.draft(ws, month, runner=runner, now=now)
        usage = result.usage
        if result.status in (draft.SEAL_BLOCKED, draft.AGENT_FAILED, draft.REFUSED, draft.OPERATOR_FILE):
            return {**state, "status": "held", "held_for": _held_for(result.status), "usage": usage,
                    "why": _why("; ".join(result.problems))}
    sentence_bad, text_bad, rep = _existing_problems(ws, month, today)
    if sentence_bad or text_bad:
        return {**state, "status": "held", "held_for": "sentences_refused" if sentence_bad else "gate_refused",
                "usage": usage, "why": _why("; ".join(sentence_bad + text_bad))}
    if rep.missing:
        return {**state, "status": "held", "held_for": "missing_sources", "usage": usage,
                "why": _why(f"{', '.join(rep.missing)} have no month figures; fix and run `mseo report pull`, or "
                            "approve with --missing-ok")}
    return {**state, "status": "ready", "usage": usage, "why": None}


def _outcome(ws, month: str, decided: dict, *, started: dt.datetime, now: dt.datetime, names: list[str]) -> dict:
    status = decided["status"]
    held = status == "held"
    delivery = {"status": status, "held_for": decided["held_for"], "at": utc(now), "as_of": decided["as_of"],
                "why": decided["why"], "recipients": None, "approval": None, "message_id": None}
    return outcome.build(
        job_id=outcome.next_delivery_job_id(names, now=started), workspace=ws.slug,
        status="ok" if status == "ready" else "partial", scheduled_for=None, started=started, finished=now, run_ids=[],
        identity_check={}, identity_shared=False, usage=decided["usage"], error=None, month=month,
        sources={classes.JOB_KEY: "report_held"} if held else None,
        job_detail={"source": "delivery", "detail": decided["why"]} if held else None, delivery=delivery)


def has_work(ws, month: str, *, today: dt.date, now: dt.datetime) -> bool:
    """Whether a firing on `today` has delivery work for `month`: the workspace has recipients, it is the pull day or
    later, the month is not before the data starts, and no live approval or sent record has ended the part."""
    try:
        if not recipients.of(ws):
            return False
    except workspace.WorkspaceError:
        return False
    return not (today < _day_in_next_month(month, PULL_FROM_DAY) or report.before_start(ws, month)
                or _stopped(ws, month, now))


def step(ws, month: str, *, started: dt.datetime, now: dt.datetime, alert: Callable | None = None,
         runner=None) -> dict | None:
    """One firing of the delivery part. The delivery outcome it wrote, or None when it did nothing or the state is the
    one already recorded."""
    today = _local_today(ws, started)
    if not has_work(ws, month, today=today, now=now):
        return None
    if _needs_pull(ws, month, today):
        month_mod.pull_month(ws, month, now=now)
    decided = _decide(ws, month, today=today, now=now, runner=runner)
    history = _outcomes(ws, month)
    last = (history[-1].get("delivery") or {}) if history else {}
    if last.get("status") == decided["status"] and last.get("why") == decided["why"]:
        return None
    names = [p.stem for p in ws.path("data", "outcomes").glob("*-delivery-*.json")]
    out = _outcome(ws, month, decided, started=started, now=now, names=names)
    if decided["status"] in NOTIFY:
        out = with_alert(ws, out, (out["status"],), alert or send_notice)
    outcome.write(ws.path("data", "outcomes"), out, ws=ws)
    return out


# ---------------------------------------------------------------- the operator's email

def notice(ws, out: dict, text: str | None = None):
    """The operator's email for a ready or held report (built over watchdog._message)."""
    cfg = watchdog.load_config()
    d, month = out["delivery"], out["month"]
    slug, state = ws.slug, d["status"]
    safe = report.printable("workspace", slug) and bool(report.MONTH_RE.fullmatch(month))
    flags = f"--workspace {slug} --month {month}" if safe else "..."
    said = "ready, waiting for your approval" if state == "ready" else state  # D6: a ready report is not a failure
    lines = [f"The {month} report for {slug} is {said}.", f"Figures read on: {d.get('as_of')}"]
    if state == "held":
        lines += [f"Why: {report.one_line(d.get('why'))}", "",
                  f"To see where it stands: mseo report status {flags}",
                  f"After a fix, pull again: mseo report pull {flags}",
                  f"To send a report that says a source is missing: mseo report approve {flags} --by NAME --missing-ok"]
    else:
        lines += ["", f"Approve at a terminal: mseo report approve {flags} --by NAME",
                  f"Send a test to yourself first: mseo report send {flags} --to-operator"]
        if text:
            lines += ["", "The report as the customer will get it:", "", text]
    return watchdog._message(cfg, f"mseo report {said}: {slug} {month}", "\n".join(lines) + "\n")


def send_notice(ws, out: dict) -> str | None:
    """Email the notice through the alerts account; the error as text, or None. Never raises."""
    try:
        text = None
        if out["delivery"]["status"] == "ready":
            rep = customer.build(ws, out["month"], sentences=draft.load_sentences(ws, out["month"]),
                                 today=_local_today(ws, dt.datetime.now(dt.timezone.utc)))
            text = render.text(rep)
        msg = notice(ws, out, text)
        watchdog.smtp_sender(keychain=ws.keychain)(msg)
    except Exception as exc:  # noqa: BLE001 - returned to the job, which adds it to the outcome's error
        return f"report email not sent: {type(exc).__name__}: {exc}"[:300]
    return None
