"""`mseo schedule generate`: one launchd LaunchAgent per workspace from customer.json, plus the
operator-level watchdog job.

The slot is `schedule.weekly` ({weekday, time}, default Mon 06:00) in the customer's `timezone`, moved later by the
workspace's place in its lane (docs/designs/capacity.md). A workspace with a browser source (`takes_browser`, the test
the sign-in plist uses) is in the browser lane: one GAP_MIN per place, so two jobs never want Chrome at once, and each
place must fit BROWSER_WINDOW. A workspace pulled only by API is in the API lane: API_GAP_MIN per place, since nothing
it does is exclusive. The place is stored per slug in operator state (runner/slots.py) by `generate`, so adding a
workspace never moves another. Browser places are compared on the machine clock (UTC) in a January and a July week, so
customers in different zones never overlap in Chrome in either season. A workspace with no stored place keeps the old slot, one GAP_MIN per folder before it in slug
order, until it is generated again. `plan` opens the other workspaces' customer.json read-only, without credentials,
for their lanes and times. launchd fires in the machine's zone, so the slot is converted to it (a zone pair with
different DST dates drifts by an hour for a few weeks a year; the outcome's `scheduled_for` is computed from the
customer zone, so the watchdog stays right).
"""

from __future__ import annotations

import contextlib
import datetime as dt
import os
import plistlib
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

from mseo import release
from mseo.cli import CouldNotRun
from mseo import workspace as workspace_mod
from mseo.fsutil import write_atomic
from mseo.private_files import FILE_MODE as PRIVATE_FILE
from mseo.private_files import PrivateFileError
from mseo.runner import lock, slots

BROWSER, API = slots.BROWSER, slots.API  # the two lanes
GAP_MIN = slots.UNIT_MIN[BROWSER]  # minutes between two browser-lane jobs; wider than the longest measured job
API_GAP_MIN = slots.UNIT_MIN[API]  # minutes between two API-only jobs: they take no browser lock
BROWSER_WINDOW = (dt.time(6, 0), dt.time(12, 0))  # every browser slot starts and ends inside it (customer wall clock)
DEFAULT_SLOT = {"weekday": "Mon", "time": "06:00"}
WEEKDAYS = slots.WEEKDAYS
REFERENCE_MONDAY = dt.date(2024, 1, 1)  # any Monday: slot() is a weekday and a time, placed in this week
WATCHDOG_TIMES = ((3, 0), (9, 0), (21, 0))  # 03:00: the last file check before an early-morning weekly slot (D6)
# One launchd job per kind, each with its own label and logs. `test` is no longer written, but stays so label() and
# --unload still reach a test plist installed before (section 8).
KINDS = ("weekly", "signin", "monthly", "test")
MONTHLY_DAYS = range(2, 16)  # default window: days 2-15; on the last it writes the draft whatever is missing
MONTHLY_TIME = (7, 0)  # default time, machine-local, launchd's clock
TRIAL_RUNS = 4  # test runs in the trial (the operator's success rule, scored by `runs summary --phase trial`)
PATH = "~/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
PASS_ENV = ("MSEO_WORKSPACES", "MSEO_STATE_DIR", "MSEO_OPERATOR_DENY", "MSEO_RELEASES")
WATCHDOG_LABEL = "com.mseo.watchdog"


def agents_dir() -> Path:
    return Path(os.environ.get("MSEO_LAUNCH_AGENTS") or "~/Library/LaunchAgents").expanduser()


def _order(slug: str) -> int:
    root = workspace_mod.workspaces_root()
    names = sorted(p.name for p in root.iterdir() if p.is_dir() and not p.name.startswith("."))
    return names.index(slug) if slug in names else 0


def takes_browser(ws) -> bool:
    """Whether some enabled source signs in through Chrome (`identity.groups`): such a workspace gets the sign-in plist
    and a place in the browser lane. A workspace pulled only by API has no identity to check."""
    from mseo import identity

    return bool(identity.groups(ws, ws.enabled_sources()))


def lane(ws) -> str:
    return BROWSER if takes_browser(ws) else API


DAY_MIN = 24 * 60


def _weekly(ws) -> dict:
    return (ws.config.get("schedule") or {}).get("weekly") or DEFAULT_SLOT


def _minutes(t: dt.time) -> int:
    return t.hour * 60 + t.minute


def _base_min(ws) -> int:
    hh, mm = (int(x) for x in _weekly(ws)["time"].split(":"))
    return _minutes(dt.time(hh, mm))


def _week_start_min(ws) -> int:
    """Minutes from Monday 00:00 to schedule.weekly, on the customer's clock: where slot 0 starts in the week."""
    return WEEKDAYS.index(_weekly(ws)["weekday"]) * DAY_MIN + _base_min(ws)


def _past_week(ws, got: dict) -> str | None:
    """Why a sound entry still cannot be used here: its start would pass the end of the week `_occurrence` places it
    in (H1), so `last_slot` could land in the future and `slots_between` skip a week."""
    start = _week_start_min(ws) + got["slot"] * slots.UNIT_MIN[got["lane"]]
    if start < slots.WEEK_MIN:
        return None
    return f"slot {got['slot']} would start {start} minutes into the week, past its end at {slots.WEEK_MIN}"


def stored(ws) -> dict | None:
    """The workspace's usable stored place {weekday, lane, slot} (runner/slots.py), or None: none stored, or one that
    failed validation or would start past the week's end (it is ignored, and the doctor and the watchdog say so)."""
    got = slots.entry(ws.slug)
    return None if got is None or _past_week(ws, got) else got


def stored_slot(ws) -> int | None:
    got = stored(ws)
    return got["slot"] if got else None


def slot_problem(ws) -> str | None:
    """Why this workspace's stored slot is ignored (the store, its entry, or the week bound), or None. Names no
    other workspace."""
    why = slots.problem_for(ws.slug)
    if why:
        return why
    got = slots.entry(ws.slug)
    return _past_week(ws, got) if got else None


def slot_problems() -> list[str]:
    """Every ignored stored slot, slugs named: operator-level output only (the watchdog, `schedule status`)."""
    found = slots.problems()
    opened, _ = peers("")
    return found + [f"{ws.slug}: {why}" for ws in opened
                    if (got := slots.entry(ws.slug)) and (why := _past_week(ws, got))]


def _stale_of(ws, got: dict | None, now_lane: str) -> str | None:
    if got is None:
        return None
    changed = [f"{what} is {now}, stored {then}" for what, now, then in
               (("lane", now_lane, got["lane"]), ("weekday", _weekly(ws)["weekday"], got["weekday"])) if now != then]
    return "; ".join(changed) or None


def stale(ws) -> str | None:
    """Why the stored place no longer matches the workspace (its lane or weekday changed since generate), or None."""
    return _stale_of(ws, stored(ws), lane(ws))


def _offset_of(ws, got: dict | None) -> int:
    if got is None:
        return GAP_MIN * _order(ws.slug)  # not placed yet: the old slot from the folder list
    return got["slot"] * slots.UNIT_MIN[got["lane"]]  # the stored lane's unit, until generate places it again (M2)


def _at(ws, offset_min: int, monday: dt.date = REFERENCE_MONDAY) -> dt.datetime:
    """schedule.weekly moved by offset_min, in the customer zone, in the week starting `monday`."""
    day = monday + dt.timedelta(days=WEEKDAYS.index(_weekly(ws)["weekday"]))
    base = dt.datetime.combine(day, dt.time(), tzinfo=ZoneInfo(ws.config["timezone"]))
    return base + dt.timedelta(minutes=_base_min(ws) + offset_min)


def slot(ws) -> dt.datetime:
    """The slot as a datetime in the customer zone, placed in a fixed reference week."""
    return _at(ws, _offset_of(ws, stored(ws)))


# ---------------------------------------------------------------- the plan across workspaces (capacity B and C)

# Browser slots are compared in a January and a July week: every zone's summer and winter offsets, so a pair whose
# relative offset changes during the year must be clear of each other in both seasons.
SEASON_MONDAYS = (REFERENCE_MONDAY, dt.date(2024, 7, 1))


def _machine_min(when: dt.datetime, monday: dt.date) -> int:
    """Minutes into the week starting `monday` on the machine-independent clock (UTC), wrapped to one week."""
    anchor = dt.datetime.combine(monday, dt.time(), tzinfo=dt.timezone.utc)
    return int((when - anchor).total_seconds() // 60) % slots.WEEK_MIN


def _starts(ws, offset_min: int) -> tuple[int, ...]:
    return tuple(_machine_min(_at(ws, offset_min, m), m) for m in SEASON_MONDAYS)


def _overlaps(a: tuple[int, ...], b: tuple[int, ...]) -> bool:
    """Whether two browser jobs, each GAP_MIN long, overlap on the machine clock in any season."""
    def near(x: int, y: int) -> bool:
        gap = (x - y) % slots.WEEK_MIN
        return gap < GAP_MIN or slots.WEEK_MIN - gap < GAP_MIN
    return any(near(x, y) for x, y in zip(a, b, strict=True))


def _fits_window(local_min: int) -> bool:
    return _minutes(BROWSER_WINDOW[0]) <= local_min and local_min + GAP_MIN <= _minutes(BROWSER_WINDOW[1])


@dataclass(frozen=True)
class Place:
    """One workspace as the plan sees it: its lane now, its stored slot (None when there is none) and whether that
    entry still matches the lane and weekday, and when its job starts."""
    slug: str
    weekday: str
    lane: str
    slot: int | None
    usable: bool  # a sound stored entry for this lane and weekday
    starts: tuple[int, ...]  # machine minutes into the week in each season (the slot actually in force)
    local_min: int  # minutes after midnight on the customer's clock (may pass 24:00)
    stale: str | None = None

    def fits(self) -> bool:
        """A browser place fits when it starts and ends inside BROWSER_WINDOW; the API lane has no window."""
        return self.lane != BROWSER or _fits_window(self.local_min)


def place(ws) -> Place:
    """The workspace's place, reading the store once."""
    got, now_lane = stored(ws), lane(ws)
    offset, changed = _offset_of(ws, got), _stale_of(ws, got, now_lane)
    return Place(ws.slug, _weekly(ws)["weekday"], now_lane, got["slot"] if got else None,
                 got is not None and changed is None, _starts(ws, offset), _base_min(ws) + offset, changed)


class _NoCredentials:
    """The plan reads the other workspaces' customer.json only: no credential store is in reach."""

    def __getattr__(self, name):
        raise AttributeError("the schedule plan holds no customer credentials")


def peers(slug: str) -> tuple[list, list[str]]:
    """Every workspace under the root but `slug`, opened read-only and without credentials, and the folders that did
    not open (a workspace still being set up, say): those are left out of the plan."""
    root = workspace_mod.workspaces_root()
    opened, unreadable = [], []
    for folder in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")):
        if folder.name == slug:
            continue
        try:
            opened.append(workspace_mod.open(folder.name, cwd=root, keychain=_NoCredentials()))
        except workspace_mod.WorkspaceError:
            unreadable.append(folder.name)
    return opened, unreadable


@dataclass
class Plan:
    slot: int | None  # the slot this workspace takes; None when no browser slot is free inside the window
    lane: str
    weekday: str
    outside: list[str] = field(default_factory=list)  # browser workspaces whose slot is outside the window
    unplaced: list[str] = field(default_factory=list)  # other workspaces with no stored slot: they still move
    unreadable: list[str] = field(default_factory=list)

    def entry(self) -> dict:
        return {"weekday": self.weekday, "lane": self.lane, "slot": self.slot}


def _choose(ws, mine: Place, others: list[Place]) -> int | None:
    """The stored slot while it is free (and fits), else the lowest free one; None when none is. Browser slots are
    free when they fit the window and overlap no other browser job on the machine clock in either season (M3); API
    slots when no other API-only workspace holds that number on that weekday and the slot starts before the week
    ends (H1)."""
    if mine.lane == BROWSER:
        busy = [p.starts for p in others if p.lane == BROWSER]

        def free(n: int) -> bool:
            starts = _starts(ws, n * GAP_MIN)
            return _fits_window(_base_min(ws) + n * GAP_MIN) and not any(_overlaps(starts, b) for b in busy)

        if mine.usable and free(mine.slot):
            return mine.slot
        last = (_minutes(BROWSER_WINDOW[1]) - GAP_MIN - _base_min(ws)) // GAP_MIN  # the last slot that ends in time
        return next((n for n in range(max(last + 1, 0)) if free(n)), None)
    taken = {p.slot for p in others if p.lane == API and p.usable and p.weekday == mine.weekday}
    if mine.usable and mine.slot not in taken:
        return mine.slot
    last = (slots.WEEK_MIN - 1 - _week_start_min(ws)) // API_GAP_MIN  # the last slot that starts inside the week
    return next((n for n in range(max(last + 1, 0)) if n not in taken), None)


def plan(ws) -> Plan:
    """Where `generate` puts this workspace, and which browser slots do not fit the window."""
    opened, unreadable = peers(ws.slug)
    others = [place(o) for o in opened]
    mine = place(ws)
    chosen = _choose(ws, mine, others)
    outside = {p.slug for p in others if not p.fits()}
    if mine.lane == BROWSER and chosen is None:
        outside.add(mine.slug)
    return Plan(chosen, mine.lane, mine.weekday, sorted(outside), [p.slug for p in others if p.slot is None],
                unreadable)


def browser_lane() -> list[Place]:
    """Every readable workspace that takes a browser slot (the browser exceptions), in slug order."""
    opened, _ = peers("")
    return [p for p in (place(w) for w in opened) if p.lane == BROWSER]


def monthly_window(ws) -> tuple[range, tuple[int, int]]:
    """The monthly job's days and time: `schedule.monthly` (days first..last, 1 to 28, and HH:MM on the machine's
    clock), each part defaulting to MONTHLY_DAYS and MONTHLY_TIME. The last day is the one on which the draft is
    written whatever is missing."""
    monthly = (ws.config.get("schedule") or {}).get("monthly") or {}
    days = monthly.get("days") or {}
    first, last = days.get("first", MONTHLY_DAYS[0]), days.get("last", MONTHLY_DAYS[-1])
    hh, mm = (int(x) for x in monthly["time"].split(":")) if monthly.get("time") else MONTHLY_TIME
    return range(first, last + 1), (hh, mm)


def monthly_problem(ws) -> str | None:
    """Why the monthly window cannot be used (the first day is after the last, only possible by editing customer.json
    by hand), or None."""
    days, _ = monthly_window(ws)
    if len(days) == 0:
        return "schedule.monthly.days.first is after schedule.monthly.days.last"
    return None


def fire_times(ws, *, local_tz: dt.tzinfo | None = None, now: dt.datetime | None = None) -> dict:
    """When this workspace's jobs fire, in the machine's zone: `weekly` (a datetime), `signin` (the day before the
    weekly slot at the same clock time, or None for a workspace with no browser source) and `monthly` (days, time)."""
    fire = _fire(ws, local_tz, now)
    signin = fire - dt.timedelta(days=1) if takes_browser(ws) else None
    return {"weekly": fire, "signin": signin, "monthly": monthly_window(ws)}


def is_scheduled(slug: str) -> bool:
    """A workspace whose weekly plist file exists: the rule the watchdog uses."""
    return (agents_dir() / f"{label(slug, 'weekly')}.plist").exists()


def _wake_view(opened: list) -> dict:
    """The expected and current repeating wake and the jobs the current one does not cover, for `status`."""
    from mseo.runner import wake

    expected = wake.expected_wake(opened)
    unknown = None
    try:
        current = wake.current_wake()
    except wake.WakeUnknown as exc:
        current, unknown = None, str(exc)
    as_dict = lambda w: None if w is None else {"days": w.days, "time": w.time}  # noqa: E731
    return {"expected_wake": as_dict(expected), "current_wake": as_dict(current), "wake_unknown": unknown,
            "uncovered": wake.uncovered(current, opened)}


def status() -> dict:
    """Every workspace's lane, slot and start, for the operator (`mseo schedule status`); names every customer, so
    it is printed, never written into a workspace."""
    opened, unreadable = peers("")
    rows = []
    for ws in opened:
        p = place(ws)
        start = _at(ws, p.local_min - _base_min(ws))
        times = fire_times(ws)
        rows.append({"workspace": ws.slug, "lane": p.lane, "weekday": p.weekday, "slot": p.slot,
                     "stored": p.slot is not None, "stale": p.stale, "start": start.strftime("%a %H:%M"),
                     "timezone": ws.config["timezone"], "fits_window": p.fits(),
                     "weekly_mac": times["weekly"].strftime("%a %H:%M"),
                     "signin": times["signin"].strftime("%a %H:%M") if times["signin"] else None,
                     "monthly": monthly_text(ws),
                     "plists": [k for k in KINDS if (agents_dir() / f"{label(ws.slug, k)}.plist").exists()]})
    return {"workspaces": rows, "browser_lane": [r["workspace"] for r in rows if r["lane"] == BROWSER],
            "outside_window": [r["workspace"] for r in rows if not r["fits_window"]],
            "stale": [r["workspace"] for r in rows if r["stale"]], "slot_problems": slot_problems(),
            "unreadable": unreadable, "watchdog_times": [f"{h:02d}:{m:02d}" for h, m in WATCHDOG_TIMES],
            **_wake_view(opened)}


def monthly_text(ws) -> str:
    days, (hh, mm) = monthly_window(ws)
    return f"days {days[0]}-{days[-1]} at {hh:02d}:{mm:02d}" if len(days) else "invalid window"


# ---------------------------------------------------------------- placing a workspace and applying its plists

def window_text() -> str:
    return "-".join(t.strftime("%H:%M") for t in BROWSER_WINDOW)


def refusal(ws, got: Plan) -> str:
    """Capacity B: no browser slot is free inside the window (or, rarely, no API slot before the week ends). Nothing
    is written."""
    if got.lane == API:
        return (f"refused: no API-only slot is free on {got.weekday} for {ws.slug} before the week ends "
                f"({API_GAP_MIN} minutes each); move it to another weekday or an earlier "
                "schedule.weekly.time; nothing was written")
    return (f"refused: no browser slot is free inside the {window_text()} window on {got.weekday} for {ws.slug} "
            f"({GAP_MIN} minutes each, compared on the machine clock); outside the window: "
            f"{', '.join(got.outside)}. Move a workspace to another weekday (schedule.weekly.weekday) or onto the API "
            "(adapter: api); nothing was written")


def warnings(got: Plan) -> list[str]:
    """Shown with a placement and with a refusal (L2)."""
    notes = []
    if got.outside and got.slot is not None:
        notes.append(f"warning: browser slots outside the {window_text()} window: {', '.join(got.outside)}")
    if got.unplaced:
        notes.append(f"warning: {len(got.unplaced)} workspace(s) have no stored slot, so their time still moves when a "
                     f"folder is added: run mseo schedule generate --workspace <slug> --load for each "
                     f"({', '.join(got.unplaced)})")
    if got.unreadable:
        notes.append(f"warning: left out of the plan, customer.json did not open: {', '.join(got.unreadable)}")
    return notes


@contextlib.contextmanager
def schedule_lock():
    """The schedule lock around plan and store (L5): two schedule commands never take the same slot. Waits
    `slots.LOCK_WAIT_S`, read when called."""
    with lock.schedule_lock(wait_s=slots.LOCK_WAIT_S) as held:
        if not held:
            raise CouldNotRun(f"another mseo schedule command held the schedule lock for {slots.LOCK_WAIT_S:.0f} s "
                              f"(holder pid {lock.holder('schedule')}); nothing was written, try again")
        yield


def store_slot(slug: str, value: dict | None) -> None:
    try:
        slots.store(slug, value)
    except (slots.SlotStoreError, PrivateFileError, OSError) as exc:
        raise CouldNotRun(f"the stored slots could not be written: {exc}") from exc


@dataclass
class Placed:
    """What `place_and_apply` did: the plan, the plists it applied and whether it stored the slot."""
    plan: Plan
    done: list = field(default_factory=list)  # (path, message) per applied plist
    slot_written: bool = False
    note: str = ""

    @property
    def refused(self) -> bool:
        return self.plan.slot is None


def place_and_apply(ws, mode: str) -> Placed:
    """Place the workspace in its lane (`plan`), apply every plist it needs and, once they are all applied, store its
    slot (L4). The caller holds the schedule lock unless `mode` is a dry run. A refusal applies and stores nothing."""
    got = plan(ws)
    if got.slot is None:
        return Placed(got)
    entry = got.entry()
    write = mode != "dry-run" and slots.entry(ws.slug) != entry
    if write:
        problem = slots.store_problem()  # checked before any plist is applied: a store that cannot be written
        if problem:
            raise CouldNotRun(f"{problem}: fix or remove it, then generate again; nothing was written")
    with slots.pending(ws.slug, entry):
        done = [apply(p, mode=mode) for p in workspace_plists(ws)] + _drop_stale_sign_in(ws, mode)
    if write:
        store_slot(ws.slug, entry)
    where = f"the {got.lane} lane, {got.weekday} slot {got.slot}"
    note = (f"stored slot: {where} ({slots.path()})" if write else
            f"slot: {where}; a dry run stores nothing" if mode == "dry-run" else f"slot: {where} (unchanged)")
    return Placed(got, done, write, note)


def _drop_stale_sign_in(ws, mode: str) -> list[tuple[Path, str]]:
    """A workspace that no longer signs in through Chrome keeps no day-before sign-in job: an installed one is booted
    out and its file removed (a dry run only says so). Nothing happens when there is no such file."""
    name = label(ws.slug, "signin")
    path = agents_dir() / f"{name}.plist"
    if takes_browser(ws) or not path.exists():
        return []
    if mode == "dry-run":
        return [(path, f"would unload {name} and remove {path}: no source signs in through Chrome")]
    return [apply({"Label": name}, mode="unload")]


def _in_week(ws, monday: dt.date) -> dt.datetime:
    """The slot in the week starting `monday`, on the customer's wall clock."""
    offset = slot(ws).replace(tzinfo=None) - dt.datetime.combine(REFERENCE_MONDAY, dt.time())
    return (dt.datetime.combine(monday, dt.time()) + offset).replace(tzinfo=ZoneInfo(ws.config["timezone"]))


def _monday(ws, when: dt.datetime) -> dt.date:
    local = when.astimezone(ZoneInfo(ws.config["timezone"]))
    return local.date() - dt.timedelta(days=local.weekday())


def _occurrence(ws, now: dt.datetime, weeks_back: int) -> dt.datetime:
    return _in_week(ws, _monday(ws, now) - dt.timedelta(weeks=weeks_back))


def slots_between(ws, start: dt.datetime, end: dt.datetime) -> list[dt.datetime]:
    """Every weekly slot s with start <= s < end, oldest first. A workspace with no stored slot uses today's folder
    list (`_order`), so a workspace added later moves its past slots by GAP_MIN; `runs summary` allows for that."""
    out, monday = [], _monday(ws, start) - dt.timedelta(weeks=1)  # the stagger can push a slot into the next week
    while (s := _in_week(ws, monday)) < end:
        if s >= start:
            out.append(s)
        monday += dt.timedelta(weeks=1)
    return out


def last_slot(ws, now: dt.datetime) -> dt.datetime:
    """The latest slot at or before now: what a job started now was scheduled for."""
    got = _occurrence(ws, now, 0)
    return got if got <= now else _occurrence(ws, now, 1)


def next_slot(ws, now: dt.datetime) -> dt.datetime:
    got = _occurrence(ws, now, 0)
    return got if got > now else _occurrence(ws, now, -1)


SLUG = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def label(slug: str, kind: str = "weekly") -> str:
    if not SLUG.match(slug):
        raise ValueError(f"not a workspace slug: {slug!r}")
    if kind not in KINDS:
        raise ValueError(f"unknown job kind {kind!r}: expected one of {', '.join(KINDS)}")
    return f"com.mseo.{slug}.{kind}"


def _env() -> dict:
    env = {"PATH": os.path.expanduser(PATH), "PYTHONSAFEPATH": "1"}
    env.update({k: os.environ[k] for k in PASS_ENV if os.environ.get(k)})
    if "MSEO_WORKSPACES" not in env:
        env["MSEO_WORKSPACES"] = str(workspace_mod.workspaces_root())
    return env


def _logs(name: str) -> dict:
    folder = lock.state_dir() / "logs"
    return {"StandardOutPath": str(folder / f"{name}.out.log"), "StandardErrorPath": str(folder / f"{name}.err.log")}


def _launchd_weekday(python_weekday: int) -> int:
    """launchd counts from Sunday (0); Python from Monday (0)."""
    return (python_weekday + 1) % 7


def _fire(ws, local_tz: dt.tzinfo | None, now: dt.datetime | None) -> dt.datetime:
    """The next weekly slot in the machine's zone: launchd fires in it."""
    local_tz = local_tz or dt.datetime.now().astimezone().tzinfo
    return next_slot(ws, now or dt.datetime.now(dt.timezone.utc)).astimezone(local_tz)


def job_python() -> str:
    """The interpreter every plist runs: the pinned release once one is installed (release.py), else this process's
    own, which in a checkout is its mutable venv (`unpinned_warning` says so)."""
    return str(release.job_python() or sys.executable)


def unpinned_warning() -> str | None:
    if release.job_python() is not None:
        return None
    return (f"warning: no pinned release, so these jobs run {sys.executable} and whatever its checkout holds at that "
            "minute: run mseo release install, then generate again")


def _job(ws, kind: str, argv: list[str], interval: dict | list[dict]) -> dict:
    return {"Label": label(ws.slug, kind), "ProgramArguments": [job_python(), "-P", "-m", "mseo", *argv],
            "WorkingDirectory": str(lock.state_dir()),  # never the agent-writable workspace
            "StartCalendarInterval": interval, "EnvironmentVariables": _env(), "ProcessType": "Background",
            **_logs(f"{ws.slug}.{kind}")}


def weekly_plist(ws, *, local_tz: dt.tzinfo | None = None, now: dt.datetime | None = None) -> dict:
    fire = _fire(ws, local_tz, now)
    return _job(ws, "weekly", ["run", "weekly", "--workspace", ws.slug],
                {"Weekday": _launchd_weekday(fire.weekday()), "Hour": fire.hour, "Minute": fire.minute})


def sign_in_plist(ws, *, local_tz: dt.tzinfo | None = None, now: dt.datetime | None = None) -> dict:
    """`mseo doctor --sign-in` the day before the weekly slot, at the same clock time: a calendar weekday and time,
    so a daylight-saving change between the two days does not move it (D6)."""
    fire = _fire(ws, local_tz, now)
    return _job(ws, "signin", ["doctor", "--workspace", ws.slug, "--sign-in"],
                {"Weekday": _launchd_weekday((fire.weekday() - 1) % 7), "Hour": fire.hour, "Minute": fire.minute})


def monthly_plist(ws) -> dict:
    """`mseo run monthly` at `schedule.monthly.time` (default 07:00) machine-local on its days (default 2-15): it does
    nothing until the month's weeks are in, then writes the draft once (section 7)."""
    days, (hh, mm) = monthly_window(ws)
    return _job(ws, "monthly", ["run", "monthly", "--workspace", ws.slug],
                [{"Day": d, "Hour": hh, "Minute": mm} for d in days])


def workspace_plists(ws) -> list[dict]:
    """Every plist `schedule generate` writes for a workspace: the weekly and monthly plists, plus the sign-in plist
    while some source is on a browser adapter (section 8). A workspace pulled only by API has no identity to check.
    The test plist is never written: `mseo run weekly --test` runs on demand."""
    return [weekly_plist(ws), monthly_plist(ws)] + ([sign_in_plist(ws)] if takes_browser(ws) else [])


def watchdog_plist() -> dict:
    return {"Label": WATCHDOG_LABEL, "ProgramArguments": [job_python(), "-P", "-m", "mseo", "watchdog"],
            "WorkingDirectory": str(lock.state_dir()),
            "StartCalendarInterval": [{"Hour": h, "Minute": m} for h, m in WATCHDOG_TIMES],
            "EnvironmentVariables": _env(), "ProcessType": "Background", **_logs("watchdog")}


def launchctl(*args: str) -> int:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True).returncode


def apply(plist: dict, *, mode: str) -> tuple[Path, str]:
    """mode: dry-run (print only), write (file only), load (write + bootstrap) or unload (bootout + remove)."""
    path = agents_dir() / f"{plist['Label']}.plist"
    domain = f"gui/{os.getuid()}"
    if mode == "dry-run":
        return path, plistlib.dumps(plist).decode()
    if mode == "unload":
        launchctl("bootout", f"{domain}/{plist['Label']}")
        path.unlink(missing_ok=True)
        return path, f"unloaded {plist['Label']} and removed {path}"
    # The state folder and its logs name every customer: 0o700, and the plist 0o600, whatever the umask (audit
    # 2026-12-06, state-dir-default-modes). launchd starts the job as this user, who owns the plist and can read it.
    lock.private_dir(Path(plist["WorkingDirectory"]))
    lock.private_dir(Path(plist["StandardOutPath"]).parent)
    write_atomic(path, plistlib.dumps(plist), mode=PRIVATE_FILE)  # makes the LaunchAgents folder when it is missing
    if mode != "load":
        return path, f"wrote {path}"
    launchctl("bootout", f"{domain}/{plist['Label']}")  # a stale copy may be loaded; ignore "not loaded"
    code = launchctl("bootstrap", domain, str(path))
    if code:
        raise RuntimeError(f"launchctl bootstrap {domain} {path} exited {code}")
    return path, f"loaded {plist['Label']} from {path}"
