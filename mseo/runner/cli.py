"""CLI for the runner: `mseo run weekly`, `mseo lock run --browser -- CMD`, `mseo schedule generate|watchdog|status`."""

from __future__ import annotations

import argparse
import datetime as dt
import os
import subprocess
import sys
from zoneinfo import ZoneInfo

from mseo import report
from mseo.cli import CouldNotRun
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_FAIL, EXIT_OK
from mseo.run import outcome
from mseo.run.classes import JOB_KEY
from mseo.runner import lock, monthly, power, schedule, schedule_set, slots, wake, wrap


def _now() -> dt.datetime:
    fixed = os.environ.get("MSEO_NOW")  # tests only: a fixed clock
    return dt.datetime.fromisoformat(fixed) if fixed else dt.datetime.now(dt.timezone.utc)


def customer_today(ws, now: dt.datetime) -> dt.date:
    """Today's date in the customer's `timezone`: the test day, and the day `--until` is compared with."""
    return now.astimezone(ZoneInfo(ws.config["timezone"])).date()


def _until(value: str) -> dt.date:
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"--until must be a date like 2026-11-19, got {value!r}") from None


def _end_trial(ws) -> str:
    """A finished trial's job removes its own LaunchAgent, so it stops firing every day for nothing."""
    try:
        _, line = schedule.apply({"Label": schedule.label(ws.slug, "test")}, mode="unload")
    except OSError as exc:
        return f"the test job could not remove itself: {exc}; run mseo schedule generate --test --unload"
    return line


def cmd_run_weekly(args, ctx) -> int:
    power.hold_awake()
    ws = ctx.open(args.workspace)
    now = _now()
    if args.until is not None and not args.test:
        raise CouldNotRun("--until applies only to a test run; add --test")
    test_day = customer_today(ws, now) if args.test else None
    if test_day is not None and args.until is not None and test_day > args.until:
        ctx.emit({"status": "not_run", "test_day": test_day.isoformat(), "until": args.until.isoformat(),
                  "messages": [f"the trial is over: it ended on {args.until.isoformat()}; nothing was run",
                               _end_trial(ws)]})
        return EXIT_OK
    day = test_day.isoformat() if test_day is not None else None
    job_id = outcome.new_job_id(kind="test" if day else "weekly", now=now)
    scheduled = None if (args.unscheduled or day) else schedule.last_slot(ws, now)  # a test job has no slot
    argv = wrap.child_argv(ws, job_id=job_id, week=args.week, scheduled_for=scheduled, test_day=day)
    out = wrap.run_wrapped(ws.with_test(day) if day else ws, job_id=job_id, argv=argv, scheduled_for=scheduled,
                           timeout_s=args.timeout_h * 3600)
    ctx.emit({**out, "messages": [f"{out['job_id']} {out['status']}" + (f": {out['error']}" if out.get("error") else "")]})
    return weekly_exit(out)


MONTHLY_EXIT = {"ok": EXIT_OK, "partial": EXIT_FAIL, "failed": EXIT_COULD_NOT_RUN}


def delivery_exit(ws, month: str, delivery: dict | None, now: dt.datetime) -> int:
    """1 while the month's customer report is held or its send failed (D6), else 0. `delivery` is the outcome this
    firing wrote; with none (the state did not change) the newest recorded one decides, so every firing of a held
    report exits non-zero while its alert went out once."""
    from mseo.delivery import monthly as delivery_monthly

    state = ((delivery.get("delivery") or {}).get("status") if delivery is not None
             else delivery_monthly.latest_state(ws, month, now))
    return EXIT_FAIL if state in delivery_monthly.FAILED else EXIT_OK


def cmd_run_monthly(args, ctx) -> int:
    """The monthly draft and the delivery part, run directly (no wrapper, lock or seal): the draft gives 0 for nothing
    to do or ok, 1 partial, 3 failed; a held delivery (or a failed send) makes it at least 1."""
    power.hold_awake()
    ws = ctx.open(args.workspace)
    now = _now()
    month = args.month or monthly.default_month(ws, now)
    locked = monthly.keychain_locked(ws, month=month, now=now)  # before the draft and any pull
    if locked is not None:
        ctx.emit({**locked, "messages": [f"{locked['job_id']} {locked['status']}: {locked['error']}"]})
        return EXIT_COULD_NOT_RUN
    out = monthly.run_monthly(ws, month=month, now=now)
    delivery = monthly.run_delivery(ws, month=month, now=now)  # its own outcome and alert
    if delivery is not None:
        print(f"{delivery['job_id']} delivery {delivery['delivery']['status']}"
              + (f": {delivery['delivery']['why']}" if delivery["delivery"].get("why") else ""))
    delivered = delivery_exit(ws, month, delivery, now)
    if out is None:
        ctx.emit({"status": "nothing_to_do", "month": month,
                  "messages": [f"{month}: nothing to do (the draft is already written, or its weeks are not all in "
                               f"before day {schedule.monthly_window(ws)[0][-1]})"]})
        return delivered
    ctx.emit({**out, "messages": [f"{out['job_id']} {out['status']}: data/reports/{month}.md"
                                  + (f", {out['todo']} TODO: notes to fill" if out.get("todo") else "")
                                  + (f"; {out['error']}" if out.get("error") else "")]})
    return max(MONTHLY_EXIT[out["status"]], delivered)


COULD_NOT_START = ("seal_blocked", "keychain_locked")  # the job never started: exit 3, as for any command


def weekly_exit(out: dict) -> int:
    """0 for ok, 3 when the job could not start (a stale seal, section 3, or a locked login Keychain), 1 for any
    other outcome."""
    if (out.get("sources") or {}).get(JOB_KEY) in COULD_NOT_START:
        return EXIT_COULD_NOT_RUN
    return EXIT_OK if out["status"] == "ok" else EXIT_FAIL


def cmd_lock_run(args, ctx) -> int:
    cmd = args.cmd[1:] if args.cmd[:1] == ["--"] else args.cmd
    if not cmd:
        print("error: give the command after --", file=sys.stderr)
        return EXIT_COULD_NOT_RUN
    with lock.browser_lock(wait_s=args.wait_s) as held:
        if not held:
            print(f"error: the browser lock stayed held for {args.wait_s:.0f} s (holder pid {lock.holder('browser')})",
                  file=sys.stderr)
            return EXIT_FAIL
        return subprocess.run(cmd).returncode


def _mode(args) -> str:
    return "dry-run" if args.dry_run else "load" if args.load else "unload" if args.unload else "write"


def cmd_schedule_generate(args, ctx) -> int:
    """Every plist the workspace needs (weekly, monthly, and the day-before sign-in plist while a source is on a
    browser adapter), or only the monthly one with --monthly. --unload removes the kinds asked for (--monthly,
    --test), or with neither every kind's plist and the workspace's stored slot. --test is accepted only with
    --unload: no test plist is written. Writing the weekly plist places the workspace first (schedule.plan) and, once
    the plists are applied, stores its slot in operator state (runner/slots.py), all under the schedule lock; it
    refuses (exit 1, nothing written) when no browser slot is free inside the window."""
    ws = ctx.open(args.workspace)  # first, so the cwd guard runs for every flag combination
    mode = _mode(args)
    if args.test and mode != "unload":
        raise CouldNotRun("--test only removes an installed test job: add --unload (run a test on demand with "
                          "mseo run weekly --test)")
    if mode == "unload":
        kinds = [k for k, asked in (("monthly", args.monthly), ("test", args.test)) if asked] or list(schedule.KINDS)
        with schedule.schedule_lock():
            problem = slots.store_problem() if "weekly" in kinds else None
            if problem:  # checked first, so the plists and the stored slot never part company
                raise CouldNotRun(f"{problem}: nothing was removed; fix or remove the store, then unload again")
            done = [schedule.apply({"Label": schedule.label(ws.slug, kind)}, mode=mode) for kind in kinds]
            if "weekly" in kinds:  # the weekly job is gone, so its slot is free for another workspace
                schedule.store_slot(ws.slug, None)
        return _emit_done(ctx, done, mode, {})
    if args.monthly:
        return _emit_done(ctx, [schedule.apply(schedule.monthly_plist(ws), mode=mode)], mode, {})
    if mode == "dry-run":
        return _place_and_apply(ws, ctx, mode)
    with schedule.schedule_lock():
        return _place_and_apply(ws, ctx, mode)


def _place_and_apply(ws, ctx, mode: str) -> int:
    placed = schedule.place_and_apply(ws, mode)
    got = placed.plan
    info = {"slot": got.slot, "lane": got.lane, "weekday": got.weekday, "outside_window": got.outside,
            "slot_written": placed.slot_written}
    notes = schedule.warnings(got)
    if placed.refused:
        text = schedule.refusal(ws, got)
        ctx.emit({"status": "refused", **info, "paths": [], "error": text, "messages": [text, *notes]})
        return EXIT_FAIL
    return _emit_done(ctx, placed.done, mode, info, [placed.note, *notes])


def _emit_done(ctx, done: list, mode: str, extra: dict, notes: list[str] | None = None) -> int:
    ctx.emit({"status": "ok", "path": str(done[0][0]), "paths": [str(path) for path, _ in done], **extra,
              "messages": (notes or []) + [msg for _, msg in done] + _unpinned(mode)})
    return EXIT_OK


def cmd_schedule_status(args, ctx) -> int:
    """Operator-level: every workspace's lane, slot and start, names included. Exit 1 when a stored slot is ignored
    or stale, or a browser slot is outside the window."""
    out = schedule.status()
    lines = [f"{r['workspace']}: {r['lane']} lane, {r['start']} {r['timezone']}, "
             + (f"stored slot {r['slot']}" if r["stored"] else "no stored slot (folder order)")
             for r in out["workspaces"]]
    bad = out["slot_problems"] or out["stale"] or out["outside_window"]
    lines.append(f"browser lane: {len(out['browser_lane'])} workspace(s): {', '.join(out['browser_lane']) or 'none'}")
    lines += [f"ignored stored slot: {p}" for p in out["slot_problems"]]
    lines += [f"stale stored slot: {r['workspace']}: {r['stale']}" for r in out["workspaces"] if r["stale"]]
    lines += [f"outside the {schedule.window_text()} window: {', '.join(out['outside_window'])}"] if out["outside_window"] else []
    lines += [f"did not open: {', '.join(out['unreadable'])}"] if out["unreadable"] else []
    lines += _wake_lines(out)
    ctx.emit({"status": "fail" if bad else "ok", **out, "messages": lines})
    return EXIT_FAIL if bad else EXIT_OK


def _wake_lines(out: dict) -> list[str]:
    """The watchdog times and the wake, shown beside the weekly slots."""
    show = lambda w: f"{w['days']} {w['time']}" if w else "none"  # noqa: E731
    lines = [f"watchdog: {', '.join(out['watchdog_times'])}", f"wake: expected {show(out['expected_wake'])}, "
             f"current {show(out['current_wake']) if not out['wake_unknown'] else 'unknown (' + out['wake_unknown'] + ')'}"]
    lines += [f"not covered by the wake: {u['slug']} {u['job']} {u['day']} {u['time']}" for u in out["uncovered"]]
    return lines


def _unpinned(mode: str) -> list[str]:
    """The warning that the plists run from a checkout (audit 2026-11-22 H6); nothing to say when removing them."""
    warning = None if mode == "unload" else schedule.unpinned_warning()
    return [warning] if warning else []


def cmd_schedule_watchdog(args, ctx) -> int:
    mode = _mode(args)
    path, msg = schedule.apply(schedule.watchdog_plist(), mode=mode)
    ctx.emit({"status": "ok", "path": str(path), "messages": [msg] + _unpinned(mode)})
    return EXIT_OK


def _modes(p) -> None:
    g = p.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", help="Print the plist; write nothing")
    g.add_argument("--load", action="store_true", help="Write the plist and launchctl bootstrap it")
    g.add_argument("--unload", action="store_true", help="launchctl bootout and remove the plist")


def register(sub, parents) -> None:
    run = sub.add_parser("run", help="Run a scheduled job now")
    rsub = run.add_subparsers(dest="run_command", required=True, parser_class=type(run))
    wk = rsub.add_parser("weekly", parents=[parents.workspace, parents.json],
                         help="The weekly job under the wrapper: workspace lock, 12-hour kill, one outcome record")
    wk.add_argument("--week", help="ISO week (default: the last complete week)")
    wk.add_argument("--unscheduled", action="store_true", help="A hand-started run: no scheduled_for")
    wk.add_argument("--test", action="store_true",
                    help="Test mode: same job, but everything it writes goes under data/<d>/_test/<today>/")
    wk.add_argument("--until", type=_until, metavar="YYYY-MM-DD",
                    help="With --test: the last day of the trial; after it the job exits 0 without running")
    wk.add_argument("--timeout-h", type=float, default=wrap.KILL_AFTER_S / 3600, help=argparse.SUPPRESS)
    wk.set_defaults(func=cmd_run_weekly, command_id="run weekly")
    mo = rsub.add_parser("monthly", parents=[parents.workspace, parents.json],
                         help="Write the month's report draft once its weeks are in (by day 15 at the latest)")
    mo.add_argument("--month", type=report.month_arg, help="Calendar month, e.g. 2026-10 (default: the previous month)")
    mo.set_defaults(func=cmd_run_monthly, command_id="run monthly")

    lk = sub.add_parser("lock", help="Machine-wide locks")
    lsub = lk.add_subparsers(dest="lock_command", required=True, parser_class=type(lk))
    lr = lsub.add_parser("run", help="Run a command while holding the machine-wide browser lock")
    lr.add_argument("--browser", action="store_true", required=True, help="Hold the machine-wide browser lock")
    lr.add_argument("--wait-s", type=float, default=lock.BROWSER_WAIT_S, help="How long to wait for the lock")
    lr.add_argument("cmd", nargs=argparse.REMAINDER, help="-- then the command")
    lr.set_defaults(func=cmd_lock_run, command_id="lock run")

    sc = sub.add_parser("schedule", help="launchd jobs")
    ssub = sc.add_subparsers(dest="schedule_command", required=True, parser_class=type(sc))
    gen = ssub.add_parser("generate", parents=[parents.workspace, parents.json],
                          help="Write the workspace's weekly, monthly and (while a source is on a browser adapter) "
                               "day-before sign-in LaunchAgents from customer.json")
    _modes(gen)
    gen.add_argument("--monthly", action="store_true",
                     help="Only the monthly report job (07:00 on days 2-15)")
    gen.add_argument("--test", action="store_true",
                     help="With --unload: remove an installed daily test-run job")
    gen.set_defaults(func=cmd_schedule_generate, command_id="schedule generate")
    wd = ssub.add_parser("watchdog", parents=[parents.json], help="Write the operator-level watchdog LaunchAgent")
    _modes(wd)
    wd.set_defaults(func=cmd_schedule_watchdog, command_id="schedule watchdog")
    st = ssub.add_parser("status", parents=[parents.json],
                         help="Every workspace's lane, stored slot and start (operator view; names every workspace)")
    st.set_defaults(func=cmd_schedule_status, command_id="schedule status")
    schedule_set.register(ssub, parents)
    wake.register(sub, parents)
