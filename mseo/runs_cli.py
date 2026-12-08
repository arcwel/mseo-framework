"""`mseo runs summary`: scores the trial, one calendar month or the API-first exit gate against the operator's success
rule (section 9; gate: design api-first-automation CUJ 5).

Trial: the test outcomes (data/outcomes/_test/<day>/) started on or after --since; passes with at least 4 and no
failure the system could have fixed. Month: every weekly slot in the month needs a weekly outcome, and the month needs
its monthly draft; passes when nothing the system could have fixed went wrong. Gate: the production weekly and monthly
outcomes started on or after --since; passes with at least 2 weekly and 1 monthly and no failure the system could have
fixed (a browser fallback is one), fails on any such failure. A failure a person must fix (an
expired login, a missing grant) never counts. Exit 0 pass, 1 fail, 3 not enough jobs yet to decide.

The outcome and run-record folders are agent-writable, so the gate trusts an outcome only as far as its evidence
(pentest 2026-11-26 F6): an outcome dated after now (plus FUTURE_SKEW) is a system-fixed failure; so is a weekly
outcome that says it pulled (ok or partial) but names no run record, or names one that is unreadable, of another
workspace, or written by another job on another day. A weekly outcome that pulled nothing (refused, not_run, ...)
keeps its job class, so the person-fixed rule is unchanged. A monthly job pulls nothing (its run_ids are always
empty), so only its date is checked. Once the record ledger has started (mseo/ledger.py), an outcome it does not show
mseo wrote is not counted and is outcome_unverified, and such a named record is record_unverified; in a signed
workspace the MACs are checked too, and a locked Keychain makes the summary exit 3.
"""

from __future__ import annotations

import argparse
import datetime as dt
import re
from pathlib import Path
from zoneinfo import ZoneInfo

from mseo import ledger, report
from mseo.cli import CouldNotRun
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_FAIL, EXIT_OK
from mseo.run import classes, outcome
from mseo.run import record as run_record
from mseo.runner import monthly as monthly_runner
from mseo.runner import weekly as weekly_runner
from mseo.runner import schedule
from mseo.workspace import TEST_FOLDER, WorkspaceError

TRIAL_RUNS = schedule.TRIAL_RUNS
RERUN_WINDOW = dt.timedelta(hours=12)  # a hand-started run this soon after a missed slot stands in for it
DRAFT_WRITTEN = ("ok", "partial")  # open TODO: notes are a person's step
# A report was already at data/reports/<month>.md, so the job wrote none. That folder is agent-writable, so the month
# stays undecided until a person confirms the report is theirs (pentest info 8).
DRAFT_NOT_WRITTEN = "draft_not_written"
MONTHLY_FAILED = "monthly_failed"  # the monthly job wrote no draft: the system's failure (section 9)
RECORD_DONE = ("ok", "empty")
STATUS_CLASS = {"not_run": "not_run", "killed": "killed", "failed": "child_crashed"}  # older wrapper outcomes
VERDICT_EXIT = {"pass": EXIT_OK, "fail": EXIT_FAIL, "undecided": EXIT_COULD_NOT_RUN}


def _load(path: Path) -> dict:
    try:
        return outcome.load(path)
    except (OSError, ValueError, run_record.RecordInvalid) as exc:
        raise CouldNotRun(f"cannot score {path}: {exc}") from exc


RECORD_UNREADABLE = "record_unreadable"  # a run record an outcome names is missing or unreadable: the system's
RECORD_UNVERIFIED = "record_unverified"  # a run record the record ledger does not show mseo wrote (F6)
OUTCOME_UNVERIFIED = "outcome_unverified"  # an outcome the record ledger does not show mseo wrote: not counted (F6)
RUN_ID_SOURCE = re.compile(r"[0-9]{8}T[0-9]{6}Z-([a-z0-9_]+)-[0-9a-f]{4}")  # record.new_run_id; always fullmatch


def _records(ws, out: dict) -> tuple[list[dict], dict[str, str]]:
    """(the outcome's readable run records, {source: record_unreadable} for each one missing or unreadable). A bad
    record is a data problem in the score, never a reason the summary cannot run; it is keyed by the source its run
    id names (`_records` when the id names none). A run id that is not one (a path, a trailing newline), a linked run
    folder and a record of another workspace are unreadable too."""
    recs, bad = [], {}
    index = _index(ws)
    for rid in out.get("run_ids") or []:
        match = RUN_ID_SOURCE.fullmatch(rid) if isinstance(rid, str) else None
        try:
            if match is None:
                raise run_record.RecordInvalid(f"{rid!r} is not a run id")
            recs.append(run_record.load(ws.path("data", "runs", rid, run_record.RECORD_FILE), ws=ws, index=index,
                                        strict=True))
        except run_record.RecordUnverified:  # not what mseo wrote (the record ledger): never evidence
            bad[match.group(1)] = RECORD_UNVERIFIED
        except (OSError, ValueError, WorkspaceError):  # RecordInvalid is a ValueError; OutsideWorkspace: a link
            bad[match.group(1) if match else "_records"] = RECORD_UNREADABLE
    return recs, bad


def _index(ws):
    """The workspace's record ledger, keyed when it is signed and the Keychain is usable; None when the ledger
    folder cannot be used (every record is then unverified, see record.ledger_problem)."""
    try:
        return ledger.index_for(ws)
    except ledger.LedgerError:
        return None


def _record_classes(ws, out: dict) -> dict[str, str]:
    """An older outcome's classes: each record's failure_class; a failed record with no class is agent_error; a
    missing or unreadable record is record_unreadable."""
    recs, found = _records(ws, out)
    for rec in recs:
        cls = rec.get("failure_class") or (None if rec["status"] in RECORD_DONE else "agent_error")
        if cls:
            found[rec["source"]] = cls
    return found


def outcome_classes(ws, out: dict) -> dict[str, str]:
    """source (or _job) -> class for one outcome. `ws` is the view the outcome's records live in."""
    if "sources" in out:
        return dict(out["sources"])
    found = _record_classes(ws, out)
    if out["status"] in ("not_run", "killed"):
        found[classes.JOB_KEY] = STATUS_CLASS[out["status"]]
    elif out["status"] != "ok" and not found:
        found[classes.JOB_KEY] = STATUS_CLASS.get(out["status"], "agent_error")
    return found


def fixed_by(cls: str) -> str:
    """Who fixes a class. An unknown class (or the monthly job's own failure) counts as the system's: it is never
    let through as a person's step."""
    if cls not in classes.CLASSES or classes.counts_against_success(cls):
        return classes.SYSTEM
    return classes.PERSON


def _problems(found: dict[str, str]) -> list[dict]:
    return [{"source": s, "class": c, "fixed_by": fixed_by(c)} for s, c in sorted(found.items())]


def _row(out: dict | None, *, kind: str, problems: list[dict], **extra) -> dict:
    return {"job_id": out["job_id"] if out else None, "kind": kind, "status": out["status"] if out else "not_run",
            "started": out["started"] if out else None, "problems": problems, **extra}


def _verdict(rows: list[dict], decided: bool) -> tuple[str, int]:
    failures = sum(p["fixed_by"] == classes.SYSTEM for r in rows for p in r["problems"])
    return ("undecided" if not decided else "fail" if failures else "pass"), failures


# ------------------------------------------------------------------ trial

def _started_day(ws, out: dict) -> dt.date:
    started = dt.datetime.strptime(out["started"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    return started.astimezone(ZoneInfo(ws.config["timezone"])).date()


def trial(ws, since: dt.date) -> dict:
    """Every test outcome started on or after `since` (customer zone), oldest first."""
    folder = ws.path("data", "outcomes", TEST_FOLDER)
    rows = []
    for path in sorted(folder.glob("*/*.json")) if folder.is_dir() else []:
        if path.parent.is_symlink():  # a test day linked in from elsewhere is never this workspace's (pentest F8)
            continue
        out = _load(path)
        if outcome.job_of(out) != "test" or _started_day(ws, out) < since:
            continue
        rows.append(_row(out, kind="test", problems=_problems(outcome_classes(ws.with_test(path.parent.name), out))))
    rows.sort(key=lambda r: r["started"])
    verdict, failures = _verdict(rows, len(rows) >= TRIAL_RUNS)
    return {"phase": "trial", "since": since.isoformat(), "jobs": rows, "verdict": verdict,
            "system_failures": failures, "needed": TRIAL_RUNS}


# ------------------------------------------------------------------ month

def _when(value: str | None) -> dt.datetime | None:
    if value is None:
        return None
    return dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)


def _production(ws, kind: str) -> list[dict]:
    return [o for _, o in _production_files(ws, kind)]


def _production_files(ws, kind: str) -> list[tuple[Path, dict]]:
    folder = ws.path("data", "outcomes")
    outs = [(p, _load(p)) for p in sorted(folder.glob(f"*-{kind}-*.json"))] if folder.is_dir() else []
    return sorted(((p, o) for p, o in outs if outcome.job_of(o) == kind), key=lambda po: po[1]["started"])


def _outcome_unverified(ws, index, path: Path, out: dict) -> list[dict]:
    """[outcome_unverified] when the record ledger does not show mseo wrote this outcome (keyed in a signed
    workspace; a locked Keychain raises ledger.LedgerLocked: undecided)."""
    if index is None:
        why = "the record ledger cannot be read"
    else:
        why = index.verify(ledger.rel_path(ws.root, path), out)
    if not why:
        return []
    return [_evidence_problem(classes.JOB_KEY, OUTCOME_UNVERIFIED, why)]


def match_slots(slots: list[dt.datetime], weekly: list[dict]) -> list[dict | None]:
    """The outcome of each slot: the one scheduled for it, else the first unclaimed one started within 12 hours after
    it (a hand-started re-run)."""
    by_slot = {_when(o["scheduled_for"]): o for o in weekly if o["scheduled_for"]}
    matched = [by_slot.get(s) for s in slots]
    claimed = {id(o) for o in matched if o}
    for i, s in enumerate(slots):
        if matched[i] is not None:
            continue
        rerun = next((o for o in weekly if id(o) not in claimed and s <= _when(o["started"]) <= s + RERUN_WINDOW), None)
        if rerun is not None:
            matched[i] = rerun
            claimed.add(id(rerun))
    return matched


def _already_there(out: dict | None) -> bool:
    return bool(out) and out["status"] == "partial" and out.get("error") == monthly_runner.ALREADY_THERE


def _monthly_row(monthly: list[dict]) -> dict | None:
    """The draft-written outcome if there is one, else the latest failed one."""
    written = [o for o in monthly if o["status"] in DRAFT_WRITTEN]
    ours = [o for o in written if not _already_there(o)]  # a rerun that found the system's own draft changes nothing
    chosen = (ours or written or monthly or [None])[-1]
    if chosen is None:
        return None
    problems = [] if chosen["status"] in DRAFT_WRITTEN else _problems({classes.JOB_KEY: MONTHLY_FAILED})
    if _already_there(chosen):
        problems = [{"source": classes.JOB_KEY, "class": DRAFT_NOT_WRITTEN, "fixed_by": classes.PERSON}]
    return _row(chosen, kind="monthly", problems=problems, todo=chosen.get("todo"))


def month_summary(ws, month: str) -> dict:
    first, last = report.month_period(month)
    tz = ZoneInfo(ws.config["timezone"])
    slots = schedule.slots_between(ws, dt.datetime.combine(first, dt.time(), tzinfo=tz),
                                   dt.datetime.combine(last + dt.timedelta(days=1), dt.time(), tzinfo=tz))
    rows = []
    for s, out in zip(slots, match_slots(slots, _production(ws, "weekly")), strict=True):
        found = outcome_classes(ws, out) if out else {classes.JOB_KEY: "not_run"}
        rows.append(_row(out, kind="weekly", problems=_problems(found), slot=s.isoformat()))
    monthly = _monthly_row([o for o in _production(ws, "monthly") if o.get("month") == month])
    verdict, failures = _verdict(rows + ([monthly] if monthly else []), monthly is not None)
    if verdict == "pass" and any(p["class"] == DRAFT_NOT_WRITTEN for p in monthly["problems"]):
        verdict = "undecided"  # system failures still fail the month; a report already there waits for a person
    return {"phase": "month", "month": month, "jobs": rows + ([monthly] if monthly else []), "verdict": verdict,
            "system_failures": failures, "slots": len(slots)}


# ------------------------------------------------------------------ gate (CUJ 5)

GATE_NEEDS = {"weekly": 2, "monthly": 1}
FALLBACK = "fallback_used"
FUTURE_SKEW = dt.timedelta(minutes=10)  # clock drift between the job's machine and the operator's
IN_FUTURE = "outcome_in_future"  # an outcome started after now: forged or a broken clock, the system's either way
NO_RUN_RECORDS = "no_run_records"  # a weekly outcome that says it pulled but names no run record
NOT_THIS_JOB = "record_not_this_job"  # a named run record another job wrote on another day
PULLED = ("ok", "partial")  # weekly statuses that claim data was pulled


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _fallbacks(ws, out: dict) -> dict[str, str]:
    """source -> fallback_used for each of the outcome's records pulled through the browser fallback, so a fallback
    the outcome itself does not name still counts (a fallback is the system's to fix). A missing or unreadable record
    cannot show whether it fell back: it counts as record_unreadable and scoring goes on."""
    recs, found = _records(ws, out)
    for rec in recs:
        if rec.get("failure_class") == FALLBACK or rec.get("fallback_reason"):
            found[rec["source"]] = FALLBACK
    return found


def _gate_monthly_problems(ws, out: dict) -> list[dict]:
    """The month rule for one monthly outcome: a written draft is clean (a report already there is a person's step);
    one not written carries its job class (stale_required), else monthly_failed."""
    if _already_there(out):
        return [{"source": classes.JOB_KEY, "class": DRAFT_NOT_WRITTEN, "fixed_by": classes.PERSON}]
    if out["status"] in DRAFT_WRITTEN:
        return []
    return _problems(dict(out.get("sources") or {}) or {classes.JOB_KEY: MONTHLY_FAILED})


def _evidence_problem(source: str, cls: str, detail: str) -> dict:
    return {"source": source, "class": cls, "fixed_by": classes.SYSTEM, "detail": detail}


def _evidence_problems(ws, out: dict, kind: str, now: dt.datetime) -> list[dict]:
    """What makes an outcome untrustworthy as gate evidence (pentest F6); each is a system-fixed failure. Unreadable
    records are found by `_fallbacks` (record_unreadable)."""
    found = []
    if _when(out["started"]) > now + FUTURE_SKEW:
        found.append(_evidence_problem(classes.JOB_KEY, IN_FUTURE,
                                       f"started {out['started']}, after now ({run_record.utc(now)})"))
    if kind != "weekly" or out["status"] not in PULLED:
        return found
    if not out.get("run_ids"):
        found.append(_evidence_problem(classes.JOB_KEY, NO_RUN_RECORDS,
                                       f"status {out['status']} but the outcome names no run record, so nothing "
                                       "shows the job pulled"))
        return found
    day = _started_day(ws, out)
    recs, _ = _records(ws, out)
    for rec in recs:  # the job's own, or a pull it reused from earlier on its local day (week.assemble's rule)
        if rec.get("job_id") != out["job_id"] and _started_day(ws, rec) != day:
            found.append(_evidence_problem(rec["source"], NOT_THIS_JOB,
                                           f"{rec['run_id']} was written by {rec.get('job_id') or 'a hand pull'} "
                                           f"on {_started_day(ws, rec)}, not by this job"))
    return found


def gate(ws, since: dt.date, *, now: dt.datetime | None = None) -> dict:
    """Every production weekly and monthly outcome started on or after `since` (customer zone), oldest first. pass:
    at least GATE_NEEDS of each and no system-fixed problem; fail: any system-fixed problem (a browser fallback
    or an outcome its evidence does not back included), however few runs; undecided otherwise."""
    now = now or _now()
    index = _index(ws)
    rows = []
    for kind in GATE_NEEDS:
        for path, out in _production_files(ws, kind):
            if _started_day(ws, out) < since:
                continue
            unverified = _outcome_unverified(ws, index, path, out)
            if unverified:  # not counted: only the failure it adds
                rows.append(_row(out, kind=kind, problems=unverified, counted=False))
                continue
            if kind == "weekly":
                problems = _problems({**outcome_classes(ws, out), **_fallbacks(ws, out)})
            else:
                problems = _gate_monthly_problems(ws, out)
            rows.append(_row(out, kind=kind, problems=problems + _evidence_problems(ws, out, kind, now)))
    rows.sort(key=lambda r: r["started"])
    counts = {k: sum(r["kind"] == k and r.get("counted", True) for r in rows) for k in GATE_NEEDS}
    failures = sum(p["fixed_by"] == classes.SYSTEM for r in rows for p in r["problems"])
    enough = all(counts[k] >= n for k, n in GATE_NEEDS.items())
    verdict = "fail" if failures else "pass" if enough else "undecided"
    return {"phase": "gate", "since": since.isoformat(), "jobs": rows, "verdict": verdict,
            "system_failures": failures, "needed": dict(GATE_NEEDS), "counts": counts}


# ------------------------------------------------------------------ CLI

def _lines(r: dict) -> list[str]:
    out = []
    for j in r["jobs"]:
        head = f"{j['job_id'] or 'no outcome for the slot ' + j.get('slot', '')} {j['status']}"
        out.append(head + (f" ({j['todo']} TODO: notes to fill)" if j.get("todo") else ""))
        out += [f"  {p['source']}: {p['class']} (fixed by {'the system' if p['fixed_by'] == classes.SYSTEM else 'a person'})"
                + (f": {p['detail']}" if p.get("detail") else "") for p in j["problems"]]
    scope = {"trial": lambda: f"{len(r['jobs'])} test run(s) since {r['since']}",
             "gate": lambda: (f"{r['counts']['weekly']} weekly and {r['counts']['monthly']} monthly outcome(s) since "
                              f"{r['since']}"),
             "month": lambda: f"{r['slots']} weekly slot(s) and the monthly draft for {r['month']}"}[r["phase"]]()
    undecided = {"trial": lambda: f"needs at least {r['needed']} test runs",
                 "gate": lambda: (f"needs at least {r['needed']['weekly']} weekly and {r['needed']['monthly']} "
                                  "monthly outcome(s)"),
                 "month": lambda: "the monthly draft has no outcome yet"}[r["phase"]]
    why = {"pass": "no failure the system could have fixed",
           "fail": f"{r['system_failures']} failure(s) the system could have fixed",
           "undecided": undecided()}[r["verdict"]]
    return out + [f"{r['verdict']}: {scope}; {why}"]


def _date(value: str) -> dt.date:
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"--since must be a date like 2026-11-13, got {value!r}") from None


def cmd_summary(args, ctx) -> int:
    if args.phase == "trial" and args.since is None:
        raise CouldNotRun("--phase trial needs --since YYYY-MM-DD (the first day of the trial)")
    if args.phase == "gate" and args.since is None:
        raise CouldNotRun("--phase gate needs --since YYYY-MM-DD (the first day of the validation)")
    if args.phase == "month" and args.month is None:
        raise CouldNotRun("--phase month needs --month YYYY-MM")
    ws = ctx.open(args.workspace)
    try:
        r = (trial(ws, args.since) if args.phase == "trial" else gate(ws, args.since) if args.phase == "gate"
             else month_summary(ws, args.month))
    except ledger.LedgerLocked as exc:  # a signed workspace whose MACs cannot be checked: undecided, never pass
        raise CouldNotRun(str(exc)) from None
    ctx.emit({"status": r["verdict"], "workspace": ws.slug, **r, "messages": _lines(r)})
    return VERDICT_EXIT[r["verdict"]]


# ------------------------------------------------------------------ show

JOB_ID = re.compile(r"[0-9]{8}T[0-9]{6}Z-[a-z]+-[0-9a-f]{4}")  # outcome.new_job_id; never a path; always fullmatch
LATEST = "latest"


def _outcome_files(ws) -> list[tuple[Path, str | None]]:
    """Every outcome file, each with its test day (None for a scheduled or hand-started job)."""
    folder = ws.path("data", "outcomes")
    found = [(p, None) for p in sorted(folder.glob("*.json"))] if folder.is_dir() else []
    test = folder / TEST_FOLDER
    for day in sorted(d for d in test.iterdir() if d.is_dir() and not d.is_symlink()) if test.is_dir() and not test.is_symlink() else []:
        found += [(p, day.name) for p in sorted(day.glob("*.json"))]
    return found


def _find_job(ws, job: str) -> tuple[dict, str | None]:
    if job != LATEST and not JOB_ID.fullmatch(job):
        raise CouldNotRun(f"--job must be a job id like 20261114T174203Z-test-2502 or {LATEST!r}, got {job!r}")
    files = _outcome_files(ws) if job == LATEST else [(p, d) for p, d in _outcome_files(ws) if p.stem == job]
    if not files:
        raise CouldNotRun(f"no outcome for job {job} in {ws.slug}")
    loaded = [(_load(p), d) for p, d in files]
    return max(loaded, key=lambda od: od[0]["started"])


def _source_row(view, run_id: str) -> dict:
    from mseo import watchdog

    try:
        if not (isinstance(run_id, str) and RUN_ID_SOURCE.fullmatch(run_id)):
            raise run_record.RecordInvalid("not a run id")
        rec = run_record.load(view.path("data", "runs", run_id, run_record.RECORD_FILE), ws=view)
    except (OSError, ValueError, WorkspaceError) as exc:
        return {"run_id": run_id, "source": None, "adapter": None, "status": "unreadable", "failure_class": None,
                "failure": watchdog._flat(f"{run_id}: record unreadable: {exc}")}
    bad = rec["status"] not in weekly_runner.DONE or watchdog._bad_check(rec) is not None
    return {"run_id": run_id, "source": rec["source"], "adapter": rec.get("adapter"), "status": rec["status"],
            "failure_class": rec.get("failure_class"),
            "failure": watchdog.failure_text(watchdog.failure(view, rec)) if bad else None}


def show(ws, job: str) -> dict:
    """One job's outcome and one row per run record it wrote: status, class, and what failed and where."""
    out, day = _find_job(ws, job)
    view = ws.with_test(day) if day else ws
    return {"job_id": out["job_id"], "status": out["status"], "test_day": day, "started": out["started"],
            "finished": out.get("finished"), "error": out.get("error"), "usage": out.get("usage"),
            "sources": [_source_row(view, r) for r in out.get("run_ids") or []]}


def _show_lines(r: dict) -> list[str]:
    from mseo import watchdog

    head = f"{r['job_id']}: {r['status']}" + (f" (test {r['test_day']})" if r["test_day"] else "")
    lines = [head + (f": {watchdog._flat(r['error'])}" if r["error"] else "")]
    for s in r["sources"]:
        via = f" ({s['adapter']})" if s.get("adapter") else ""
        lines.append(f"  {s['failure']}{via}" if s["failure"] else f"  {s['source']} {s['status']}{via}")
    return lines


def cmd_show(args, ctx) -> int:
    ws = ctx.open(args.workspace)
    r = show(ws, args.job)
    ctx.emit({"workspace": ws.slug, **r, "messages": _show_lines(r)})
    return EXIT_OK if r["status"] == "ok" and not any(s["failure"] for s in r["sources"]) else EXIT_FAIL


def register(sub, parents) -> None:
    p = sub.add_parser("runs", help="Run history")
    rsub = p.add_subparsers(dest="runs_command", required=True, parser_class=type(p))
    s = rsub.add_parser("summary", parents=[parents.workspace, parents.json],
                        help="Score the trial, a month or the API-first exit gate against the success rule: pass, "
                             "fail or not enough runs yet")
    s.add_argument("--phase", required=True, choices=("trial", "month", "gate"))
    s.add_argument("--since", type=_date, metavar="YYYY-MM-DD",
                   help="Trial: the first day of the trial. Gate: the first day of the validation runs")
    s.add_argument("--month", type=report.month_arg, metavar="YYYY-MM", help="Month: the calendar month to score")
    s.set_defaults(func=cmd_summary, command_id="runs summary")
    v = rsub.add_parser("show", parents=[parents.workspace, parents.json],
                        help="One job's outcome and, per source, what failed and where (test runs included)")
    v.add_argument("--job", required=True, metavar="JOB_ID", help=f"The job id, or {LATEST!r} for the newest job")
    v.set_defaults(func=cmd_show, command_id="runs show")
