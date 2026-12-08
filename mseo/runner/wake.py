"""The Mac's repeating wake: read it, work out the one the schedule needs, set it (docs/designs/schedule-wake.md,
section 5). macOS allows a single `pmset repeat` wake; `wake set` is the only command that uses sudo, and only on a
terminal.

`_read_sched` is the one place `pmset -g sched` is read (tests replace it). The wake is read without root.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from mseo.cli import CouldNotRun
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_FAIL, EXIT_OK
from mseo.runner import schedule

NO_JOBS = "no jobs scheduled"  # missing_wake()'s answer when nothing is scheduled: not a problem
WAKE_LEAD_MIN = 10  # minutes the wake comes before the earliest job
DAYS = "MTWRFSU"  # Monday to Sunday; R is Thursday, U is Sunday
PMSET = "/usr/bin/pmset"
SUDO = "/usr/bin/sudo"
WEEKDAY_LETTER = dict(zip(schedule.WEEKDAYS, DAYS, strict=True))
TIME = re.compile(r"^([01]\d|2[0-3]):[0-5]\d\Z")
WAKE_KINDS = ("wake", "wakepoweron", "poweron")
OTHER_KINDS = ("shutdown", "sleep")
EVENT = re.compile(r"^\s*(?P<kind>[a-z]+)\s+at\s+(?P<h>\d{1,2}):(?P<m>\d{2})(?P<ap>AM|PM)\s+"
                   r"(?P<days>every day|weekdays only|weekends only|[MTWRFSU]+)\s*$")


class WakeUnknown(Exception):
    """`pmset -g sched` could not be read or printed a line the parser does not know."""


@dataclass(frozen=True)
class Wake:
    days: str  # letters of MTWRFSU, in that order
    time: str  # HH:MM

    def as_dict(self) -> dict:
        return {"days": self.days, "time": self.time}


def _pmset(*args: str) -> str:
    try:
        done = subprocess.run([PMSET, *args], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise WakeUnknown(f"pmset {' '.join(args)} could not run: {type(exc).__name__}") from exc
    if done.returncode:
        raise WakeUnknown(f"pmset {' '.join(args)} exited {done.returncode}")
    return done.stdout


def _read_sched() -> str:
    """`pmset -g sched`. MSEO_FAKE_PMSET names a file whose text stands in for it: the isolation suite sets it so no
    case runs pmset."""
    fake = os.environ.get("MSEO_FAKE_PMSET")
    if fake:
        try:
            return Path(fake).read_text(encoding="utf-8")
        except OSError as exc:
            raise WakeUnknown(f"MSEO_FAKE_PMSET could not be read: {exc}") from exc
    return _pmset("-g", "sched")


def _clock(h: str, m: str, ap: str) -> str:
    hour = int(h) % 12 + (12 if ap == "PM" else 0)
    return f"{hour:02d}:{m}"


def _days(text: str) -> str:
    named = {"every day": DAYS, "weekdays only": "MTWRF", "weekends only": "SU"}
    return named.get(text) or "".join(d for d in DAYS if d in text)


def parse(text: str) -> Wake | None:
    """The repeating wake in `pmset -g sched` output: the first wake, wakepoweron or poweron line of the `Repeating
    power events:` block; None when there is none. The one-time `Scheduled power events:` block is ignored."""
    found, inside = None, False
    for line in text.splitlines():
        if line.strip().endswith("power events:"):
            inside = line.strip() == "Repeating power events:"
            continue
        if not inside or not line.strip():
            continue
        got = EVENT.match(line)
        if not got or got["kind"] not in WAKE_KINDS + OTHER_KINDS:
            raise WakeUnknown(f"pmset -g sched printed a line that is not understood: {line.strip()[:60]!r}")
        if got["kind"] in WAKE_KINDS and found is None:
            found = Wake(_days(got["days"]), _clock(got["h"], got["m"], got["ap"]))
    return found


def current_wake() -> Wake | None:
    """The Mac's repeating wake now; None for none. WakeUnknown when it cannot be read."""
    return parse(_read_sched())


def idle_sleep_min() -> int | None:
    """The idle-sleep timer in minutes (0: never), or None when `pmset -g` cannot be read."""
    try:
        got = re.search(r"^\s*sleep\s+(\d+)", _pmset("-g"), re.MULTILINE)
    except WakeUnknown:
        return None
    return int(got[1]) if got else None


def covers(current: Wake | None, expected: Wake | None) -> bool:
    """A current wake covers the expected one when its days include every expected day and its time is the same or
    earlier. Nothing expected is always covered; nothing current covers nothing."""
    if expected is None:
        return True
    if current is None:
        return False
    return set(expected.days) <= set(current.days) and current.time <= expected.time


def scheduled(opened: list | None = None) -> list:
    """The workspaces whose weekly plist exists (the rule the watchdog uses)."""
    opened = schedule.peers("")[0] if opened is None else opened
    return [ws for ws in opened if schedule.is_scheduled(ws.slug)]


def _minutes(clock: str) -> int:
    return int(clock[:2]) * 60 + int(clock[3:])


def _clock_text(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _jobs(ws) -> list[tuple[str, str | None, str]]:
    """(job, Mac weekday letter or None for any day, HH:MM) for each of the workspace's jobs on the Mac clock."""
    times = schedule.fire_times(ws)
    out = [("weekly", WEEKDAY_LETTER[schedule.WEEKDAYS[times["weekly"].weekday()]], times["weekly"].strftime("%H:%M"))]
    if times["signin"] is not None:
        out.append(("signin", WEEKDAY_LETTER[schedule.WEEKDAYS[times["signin"].weekday()]],
                    times["signin"].strftime("%H:%M")))
    _, (hh, mm) = times["monthly"]
    out.append(("monthly", None, f"{hh:02d}:{mm:02d}"))
    return out


def expected_wake(opened: list | None = None) -> Wake | None:
    """Every day, WAKE_LEAD_MIN before the earliest weekly, sign-in or monthly time of a scheduled workspace on the
    Mac's clock (midnight when that crosses it); None with no scheduled workspace. Watchdog times are left out."""
    clocks = [_minutes(t) for ws in scheduled(opened) for _, _, t in _jobs(ws)]
    if not clocks:
        return None
    return Wake(DAYS, _clock_text(max(min(clocks) - WAKE_LEAD_MIN, 0)))


def uncovered(current: Wake | None, opened: list | None = None) -> list[dict]:
    """Each job {slug, job, day, time} the current wake does not reach: its day is not in the wake's days (a monthly
    job needs every day) or it fires less than WAKE_LEAD_MIN after the wake. No wake leaves every job uncovered."""
    out = []
    for ws in scheduled(opened):
        for job, day, clock in _jobs(ws):
            need = DAYS if day is None else day
            ok = current is not None and set(need) <= set(current.days) and \
                _minutes(current.time) <= _minutes(clock) - WAKE_LEAD_MIN
            if not ok:
                out.append({"slug": ws.slug, "job": job, "day": day or "any", "time": clock})
    return out


def missing_wake() -> str | None:
    """Why the Mac's wake does not cover the schedule (with the fix), or None when it does. With nothing scheduled the
    answer is the text `no jobs scheduled` (a pass for doctor: see NO_JOBS). Names no workspace, so doctor can put it
    in a workspace's own record. WakeUnknown's text is folded in; any other exception reaches the caller."""
    opened = schedule.peers("")[0]
    want = expected_wake(opened)
    if want is None:
        return NO_JOBS
    fix = f"mseo wake set --time {want.time}"
    try:
        now = current_wake()
    except WakeUnknown as exc:
        return f"the Mac's wake is unknown ({exc}); expected {want.days} {want.time}; fix: {fix}"
    if covers(now, want):
        return None
    shown = f"{now.days} {now.time}" if now else "none"
    return (f"the Mac's repeating wake is {shown}, expected {want.days} {want.time}; "
            f"{len(uncovered(now, opened))} job(s) not covered; fix: {fix}")


# ---------------------------------------------------------------- commands

def _show(w: Wake | None) -> str:
    return f"{w.days} {w.time}" if w else "none"


def cmd_wake_show(args, ctx) -> int:
    opened = schedule.peers("")[0]
    want = expected_wake(opened)
    try:
        now = current_wake()
    except WakeUnknown as exc:
        ctx.emit({"status": "unknown", "error": str(exc), "expected": want and want.as_dict(), "current": None,
                  "messages": [f"wake: unknown ({exc})"]})
        return EXIT_COULD_NOT_RUN
    left = uncovered(now, opened)
    idle = idle_sleep_min()
    warnings = []
    if idle is not None and 0 < idle <= WAKE_LEAD_MIN:
        warnings.append(f"the idle-sleep timer is {idle} min, not longer than the {WAKE_LEAD_MIN}-minute wake lead: "
                        "the Mac could sleep again before the job starts")
    lines = [f"expected wake: {_show(want)}" + (" (00:00: the earliest job is within the lead of midnight)"
                                                 if want and want.time == "00:00" else ""),
             f"current wake: {_show(now)}",
             "the wake covers every job" if covers(now, want) and not left else
             "the wake does not cover: " + ", ".join(f"{u['slug']} {u['job']} {u['day']} {u['time']}" for u in left),
             *(f"warning: {w}" for w in warnings)]
    ctx.emit({"status": "ok", "expected": want and want.as_dict(), "current": now and now.as_dict(),
              "covers": covers(now, want) and not left, "uncovered": left, "idle_sleep_min": idle,
              "warnings": warnings, "messages": lines})
    return EXIT_OK


def _normal_days(text: str) -> str:
    if not text or len(set(text)) != len(text) or set(text) - set(DAYS):
        raise CouldNotRun(f"--days must be distinct letters from {DAYS} (R is Thursday, U is Sunday), got {text!r}")
    return "".join(d for d in DAYS if d in text)


def _target(args) -> Wake:
    want = expected_wake()
    days = _normal_days(args.days) if args.days is not None else (want.days if want else DAYS)
    if args.time is not None and not TIME.match(args.time):
        raise CouldNotRun(f"--time must be HH:MM from 00:00 to 23:59, got {args.time!r}")
    time = args.time or (want.time if want else None)
    if time is None:
        raise CouldNotRun("no jobs scheduled; pass --time")
    return Wake(days, time)


def _before() -> Wake | None:
    try:
        return current_wake()
    except WakeUnknown:
        return None


def cmd_wake_set(args, ctx) -> int:
    target = _target(args)
    argv = [SUDO, PMSET, "repeat", "wakeorpoweron", target.days, f"{target.time}:00"]
    before = _before()
    lines = [f"current repeating wake: {_show(before)}",
             "the new wake replaces any repeating power-on event; repeating shutdown or sleep events are kept"]
    out = {"argv": argv, "before": before and before.as_dict(), "after": None, "dry_run": bool(args.dry_run)}
    if args.dry_run:
        ctx.emit({"status": "ok", **out, "messages": lines + ["would run: " + " ".join(argv)]})
        return EXIT_OK
    if not ctx.stdin.isatty():
        raise CouldNotRun("wake set asks for the Mac password through sudo, so it needs a terminal: run it yourself")
    for line in lines:
        print(line)
    if subprocess.run(argv).returncode:
        ctx.emit({"status": "fail", **out, "messages": ["sudo or pmset failed; run: " + " ".join(argv)]})
        return EXIT_FAIL
    try:
        after = current_wake()
    except WakeUnknown as exc:
        ctx.emit({"status": "fail", **out, "messages": [f"the wake could not be read back: {exc}"]})
        return EXIT_FAIL
    out["after"] = after and after.as_dict()
    if after != target:
        ctx.emit({"status": "fail", **out, "messages": [f"the wake is {_show(after)}, not {_show(target)}"]})
        return EXIT_FAIL
    ctx.emit({"status": "ok", **out, "messages": [f"wake set: {_show(after)}"]})
    return EXIT_OK


def register(sub, parents) -> None:
    wk = sub.add_parser("wake", help="The Mac's repeating wake")
    wsub = wk.add_subparsers(dest="wake_command", required=True, parser_class=type(wk))
    show = wsub.add_parser("show", parents=[parents.json],
                           help="The wake the schedule needs, the Mac's wake now and the jobs it misses")
    show.set_defaults(func=cmd_wake_show, command_id="wake show")
    st = wsub.add_parser("set", parents=[parents.json],
                         help="Set the Mac's repeating wake (sudo pmset, on a terminal)")
    st.add_argument("--time", metavar="HH:MM", help="Wake time (default: 10 minutes before the earliest job)")
    st.add_argument("--days", metavar="LETTERS", help=f"Days, letters of {DAYS} (default: every day)")
    st.add_argument("--dry-run", action="store_true", help="Print the command; run nothing")
    st.set_defaults(func=cmd_wake_set, command_id="wake set")

