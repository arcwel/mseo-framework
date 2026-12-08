"""Business Profile: the location row (name, address, verification state), then that location's performance for
the record's period (profile views, calls, direction requests, website clicks, and bookings and messages when shown).

The page shapes are UNVERIFIED (built on synthetic fixtures until an identity has Business Profile access). Only the
customer's own location row is stored. Other locations on the page are counted, never stored, and the snapshot is then
discarded, because it names them.

Google's Business Profile Performance API is not open to us, so performance is read from the signed-in browser:
agent-browser opens the location's Performance URL first (Python chooses it, nothing to attest); when Chrome cannot be
reached that way, or the page shows another date range (agent-browser cannot set one), an agent opens the view, sets
the custom range and saves the page, and its file counts only when the Chrome tool output backs it. Figures are stored
only when the page names the expected location and the week's own date range. A performance failure never fails the
location pull: the record stays ok with `complete` false and the reason.
"""

from __future__ import annotations

import datetime as dt

from mseo import identity, seal
from mseo.adapters import export
from mseo.browser import ab, attest, extract
from mseo.browser import run as browser_run
from mseo.exits import EXIT_EXISTS, EXIT_FAIL, EXIT_OK  # noqa: F401 - EXIT_EXISTS is this module's too
from mseo.run import classes
from mseo.run import record as run_record
from mseo import fsutil

SOURCE = "business_profile"
FALLBACK_USED = "fallback_used"  # the class of an ok pull the API fell back to (run/classes.py)
SNAPSHOT = "snapshot-business_profile.txt"
PERF_SNAPSHOT = "snapshot-business_profile-performance.txt"
FIELDS = ["id", "name", "address", "verification"]
PERF_FIELDS = ["metric", "value"]
PERF_FILE = "performance.csv"
PERF_URL = "https://business.google.com/n/{id}/performance"  # UNVERIFIED: the /n/<id>/ shape the locations page links
DEFAULT_RUNNER = browser_run.subprocess_runner


def _long_day(iso: str) -> str:
    day = dt.date.fromisoformat(iso)
    return f"{day:%B} {day.day}, {day.year}"


def _judge(value: dict | None, reason: str | None, expected: str, period: dict) -> str | None:
    """Why these figures cannot be stored, or None when they can."""
    if reason:
        return reason
    if value["location_id"] != expected:
        return "the page is not the location's own Performance view"
    if value["period"] != {"start": period["start"], "end": period["end"]}:
        shown = f"{value['period']['start']}..{value['period']['end']}" if value["period"] else "none"
        return f"the page's date range is not {period['start']}..{period['end']} (shown: {shown})"
    return None


CORE_METRICS = ("calls", "directions", "website_clicks")  # a driver read without these is treated as not rendered


def _performance_missing(ws, run_id: str) -> bool:
    """An ok record whose only gap is the performance step: a retry may pull the week again."""
    try:
        rec = run_record.load(ws.path("data", "runs", run_id, "record.json"))
    except Exception:  # noqa: BLE001 - unreadable records are the watchdog's to report
        return False
    reason = (rec.get("complete") or {}).get("reason") or ""
    return rec.get("status") == "ok" and not rec["complete"]["value"] and "performance not pulled" in reason


def _by_driver(ws, expected: str, period: dict, require_seal: bool) -> tuple[dict | None, str | None, bool]:
    """(figures, why not, hand over to the agent). agent-browser reads the Performance URL Python chose."""
    if require_seal:  # the same gate the agent path passes before it may drive Chrome
        seal.require_pull_ready(ws)
    try:
        page = ab.for_run(ws, SOURCE).page(PERF_URL.format(id=expected))
    except ab.Unavailable:
        return None, "agent-browser could not reach Chrome", True
    except ab.StepFailed as exc:
        return None, f"agent-browser: {exc}", False
    value, reason = extract.bp_performance(ab.snapshot_text(page))
    if value and not all(k in value["metrics"] for k in CORE_METRICS):
        value, reason = None, "layout_changed"  # read before every figure rendered: the agent gets the page instead
    why = _judge(value, reason, expected, period)
    if why is None:
        return value, None, False
    # the agent can set a date range, or find the view when the guessed URL did not show it; a signed-out profile or
    # another location's page is not something it should work around
    hand_over = reason == "layout_changed" or (not reason and value["location_id"] in (None, expected))
    return None, f"agent-browser: {why}", hand_over


def _by_agent(ws, expected: str, period: dict, email: str, runner, require_seal: bool):
    """(figures, why not, usage). The agent's file is always discarded: only performance.csv is kept."""
    snap = export.inbox(ws) / PERF_SNAPSHOT
    snap.unlink(missing_ok=True)
    res = browser_run.run_agent(ws, browser_run.prompt(
        "bp_performance", ws, source=SOURCE, snapshot=PERF_SNAPSHOT, email=email, location=expected,
        url=PERF_URL.format(id=expected), start=period["start"], end=period["end"],
        start_long=_long_day(period["start"]), end_long=_long_day(period["end"])),
        runner=runner, require_seal=require_seal)
    try:
        if not res.ok:
            return None, f"the agent run failed ({res.status}: {res.error})", res.usage
        if res.reply.lower().startswith("failed"):
            return None, f"the agent replied: {res.reply[:200]}", res.usage
        if not snap.is_file():
            return None, f"the agent saved no {PERF_SNAPSHOT}", res.usage
        value, reason = attest.attested(extract.bp_performance, fsutil.read_regular_text(snap, errors="replace"),
                                        res)
        if reason in attest.REASONS:
            return None, attest.why(reason, "performance page"), res.usage
        why = _judge(value, reason, expected, period)
        return (None if why else value), why, res.usage
    finally:
        snap.unlink(missing_ok=True)


def performance(ws, expected: str, period: dict, *, email: str, runner, require_seal: bool):
    """(figures or None, why not, agent usage)."""
    value, why, hand_over = _by_driver(ws, expected, period, require_seal)
    if not hand_over:
        return value, why, None
    value, agent_why, usage = _by_agent(ws, expected, period, email, runner, require_seal)
    return value, (f"{why}; {agent_why}" if agent_why else None), usage


def pull(ws, period: dict, *, runner=None, force: bool = False, job_id: str | None = None,
         now: dt.datetime | None = None, signed_in: bool = False, require_seal: bool = True,
         fallback_reason: str | None = None):
    """(exit code, record or None, one line). `fallback_reason` (api_disabled or quota) says the API pull fell back
    here: the record carries it and, when the pull ends ok, the class fallback_used."""
    runner = runner or DEFAULT_RUNNER
    started = now or dt.datetime.now(dt.timezone.utc)
    dup = [r for r in export.existing(ws, SOURCE, period) if not _performance_missing(ws, r)]
    if dup and not force:
        return export.already_recorded(SOURCE, period, dup)
    ident = ws.identity_for(SOURCE)
    expected = ws.account(SOURCE)
    run_id = run_record.new_run_id(SOURCE, now=started)
    run_dir = ws.path("data", "runs", run_id)
    base = dict(run_id=run_id, job_id=job_id, workspace=ws.slug, source=SOURCE, adapter="browser",
                identity=ident["email"], identity_shared=bool(ident["allow_shared"]), period=period,
                account_id_expected=expected, seen_via="page:bp_locations", started=started)

    def finish(status, error, *, seen=None, files=(), usage=None, notes=(), complete=True, stage="pull"):
        cls = classes.classify(stage, status)
        status = classes.record_status(cls, status)
        ok = status == "ok"
        if ok and fallback_reason:
            cls = FALLBACK_USED
        note = "; ".join(notes) or None
        rec = run_record.build(**base, account_id_seen=seen, status=status, error=error, files=list(files),
                               usage=usage, complete={"value": ok and complete, "reason": note if ok else status},
                               finished=now or dt.datetime.now(dt.timezone.utc), failure_class=cls,
                               fallback_reason=fallback_reason)
        run_record.write(run_dir, rec, ws=ws)
        code = EXIT_OK if status in ("ok", "empty") else EXIT_FAIL
        return code, rec, f"{status}: {SOURCE} -> {run_dir}"

    if not signed_in:
        sign = identity.sign_in_check(ws, SOURCE, period=period, runner=runner, now=now, job_id=job_id,
                                      require_seal=require_seal)
        if sign["status"] != "ok":
            return finish(sign["status"], f"sign-in check: {sign['error']}", stage="sign_in")
    inbox = export.inbox(ws)
    inbox.mkdir(parents=True, exist_ok=True)
    snap = inbox / SNAPSHOT
    snap.unlink(missing_ok=True)
    res = browser_run.run_agent(ws, browser_run.prompt("list_business_profile", ws, source=SOURCE, snapshot=SNAPSHOT,
                                                       email=ident["email"]), runner=runner, require_seal=require_seal)
    if not res.ok:
        snap.unlink(missing_ok=True)
        return finish(res.status, res.error, usage=res.usage)
    if res.reply.lower().startswith("failed"):
        snap.unlink(missing_ok=True)
        return finish("error", f"the agent replied: {res.reply[:300]}", usage=res.usage)
    if not snap.is_file():
        return finish("unverified_account", f"the agent saved no {SNAPSHOT}", usage=res.usage)
    rows, reason = attest.attested(extract.bp_locations, fsutil.read_regular_text(snap, errors="replace"), res)
    if reason in attest.REASONS:
        snap.unlink(missing_ok=True)
        return finish("unverified_account", attest.why(reason, "location list"), usage=res.usage)
    if reason:
        snap.unlink(missing_ok=True)
        status = "auth_failed" if reason == "signed_out" else "layout_changed"
        return finish(status, f"location list not recognised ({reason})", usage=res.usage)
    mine = [r for r in rows if r["id"] == expected]
    others = len(rows) - len(mine)
    if not mine:
        snap.unlink(missing_ok=True)
        return finish("no_access", f"location {expected} is not in the list ({others} other location(s), not "
                                       "stored)", usage=res.usage)
    try:  # before anything is written, so a seal that went stale leaves no run without a record
        perf, why, perf_usage = performance(ws, expected, period, email=ident["email"], runner=runner,
                                            require_seal=require_seal)
    except seal.StaleSeal:
        snap.unlink(missing_ok=True)
        raise
    run_dir.mkdir(parents=True, exist_ok=True)
    files, notes = [], []
    if others:
        snap.unlink()
        notes.append(f"{others} other location(s) on the page were not stored; the snapshot was discarded")
    else:
        files.append(export.ingest(ws, snap, run_dir))
    files.append(export.write_table(run_dir, "locations.csv", FIELDS, mine[:1]))
    usage = export.add_usage(res.usage, perf_usage)
    if perf is None:
        notes.append(f"performance not pulled: {why}")
        return finish("ok", None, seen=expected, files=files, usage=usage, notes=notes, complete=False)
    rows = [{"metric": k, "value": v} for k, v in perf["metrics"].items()]
    files.append(export.write_table(run_dir, PERF_FILE, PERF_FIELDS, rows))
    if perf["approximate"]:
        notes.append("performance figures the page rounded (approximate): " + ", ".join(perf["approximate"]))
    return finish("ok", None, seen=expected, files=files, usage=usage, notes=notes)
