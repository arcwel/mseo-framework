"""`mseo schedule set`: change a workspace's requested weekly day and time and its monthly window, then place it in its
lane again (docs/designs/schedule-wake.md, section 3).

The order under the schedule lock: validate, plan with the new values in memory (a refusal writes nothing), write
only the keys given through `onboard.set_fields`, then `schedule.place_and_apply` reloads the plists and stores the
slot. A weekly time before the browser window opens is refused here, though `schedule.plan` alone would move it to a
later slot: a person who asked for 05:30 must not get 07:00 without saying so.
"""

from __future__ import annotations

import contextlib
import re
from types import MappingProxyType

from mseo import onboard
from mseo.cli import CouldNotRun
from mseo.exits import EXIT_FAIL, EXIT_OK
from mseo.runner import schedule, wake

WEEKLY = re.compile(rf"^({'|'.join(schedule.WEEKDAYS)})@(([01]\d|2[0-3]):[0-5]\d)\Z")
CLOCK = re.compile(r"^([01]\d|2[0-3]):[0-5]\d\Z")
DAYS = re.compile(r"^(\d{1,2})-(\d{1,2})$")
LAST_DAY = 28  # every month has it
BASE = "$.schedule"


def parse(weekly: str | None, days: str | None, time: str | None) -> dict:
    """The customer.json paths to write, from the three options. A usage error (exit 3) when none is given or one is
    malformed."""
    values: dict = {}
    if weekly is not None:
        got = WEEKLY.match(weekly)
        if not got:
            raise CouldNotRun(f"--weekly must be DAY@HH:MM with DAY one of {', '.join(schedule.WEEKDAYS)}, "
                              f"got {weekly!r}")
        values[f"{BASE}.weekly.weekday"], values[f"{BASE}.weekly.time"] = got[1], got[2]
    if days is not None:
        got = DAYS.match(days)
        first, last = (int(got[1]), int(got[2])) if got else (0, 0)
        if not got or not 1 <= first <= last <= LAST_DAY:
            raise CouldNotRun(f"--monthly-days must be A-B with 1 <= A <= B <= {LAST_DAY}, got {days!r}")
        values[f"{BASE}.monthly.days.first"], values[f"{BASE}.monthly.days.last"] = first, last
    if time is not None:
        if not CLOCK.match(time):
            raise CouldNotRun(f"--monthly-time must be HH:MM from 00:00 to 23:59, got {time!r}")
        values[f"{BASE}.monthly.time"] = time
    if not values:
        raise CouldNotRun("give at least one of --weekly, --monthly-days, --monthly-time")
    return values


def _thaw(node):
    if isinstance(node, (dict, MappingProxyType)):
        return {k: _thaw(v) for k, v in node.items()}
    if isinstance(node, (list, tuple)):
        return [_thaw(v) for v in node]
    return node


class Preview:
    """The workspace as it will be once the values are written, for planning: its config is the new one, everything
    else is the opened workspace's."""

    def __init__(self, ws, values: dict):
        config = _thaw(ws.config)
        for path, value in values.items():
            onboard.set_at(config, path, value, create=True)
        self._ws, self.config = ws, config

    def __getattr__(self, name):
        return getattr(self._ws, name)


def _shown(ws) -> dict:
    """The workspace's fire times as text, on the Mac's clock."""
    got = schedule.fire_times(ws)
    return {"weekly": got["weekly"].strftime("%a %H:%M"),
            "signin": got["signin"].strftime("%a %H:%M") if got["signin"] else None,
            "monthly": schedule.monthly_text(ws)}


def _too_early(ws) -> bool:
    """A browser-lane request that starts before the window opens (on the customer's clock)."""
    return schedule.lane(ws) == schedule.BROWSER and schedule._base_min(ws) < schedule._minutes(schedule.BROWSER_WINDOW[0])


def _refuse(ctx, ws, got, extra: dict) -> int:
    got.outside = sorted({*got.outside, ws.slug})
    got.slot = None
    text = schedule.refusal(ws, got)
    ctx.emit({"status": "refused", "slug": ws.slug, "error": text, "messages": [text], **extra})
    return EXIT_FAIL


def _slot_line(placed, requested: str | None) -> str:
    plan = placed.plan
    unit = schedule.slots.UNIT_MIN[plan.lane]
    line = f"{plan.lane} lane, {plan.weekday} slot {plan.slot}"
    if plan.slot:
        line += (f": it fires {plan.slot * unit} minutes after the requested time"
                 f"{' ' + requested if requested else ''}, because an earlier slot was taken")
    return line


def _run(args, ctx, ws, values: dict) -> int:
    dry = args.dry_run
    old, old_wake = _shown(ws), wake.expected_wake()
    preview = Preview(ws, values)
    got = schedule.plan(preview)
    base = {"dry_run": dry, "old": old}
    if got.slot is None or _too_early(preview):
        return _refuse(ctx, ws, got, base)
    if dry:
        placed = schedule.place_and_apply(preview, "dry-run")
        written, shown = values, _shown(preview)
    else:
        written = onboard.set_fields(ws.slug, values)
        ws = ctx.open(ws.slug)
        try:
            placed = schedule.place_and_apply(ws, "load")
        except RuntimeError as exc:  # launchctl refused: the setting stays, no slot is stored
            print(f"error: {exc}; the setting is written, the slot is not stored: run "
                  f"mseo schedule generate --workspace {ws.slug} --load", flush=True)
            return 3
        shown = _shown(ws)
    new_wake = None if dry else wake.expected_wake()
    stale = not dry and new_wake != old_wake
    plan = placed.plan
    notes = [f"old: weekly {old['weekly']}, sign-in {old['signin'] or 'none'}, monthly {old['monthly']}",
             f"new: weekly {shown['weekly']}, sign-in {shown['signin'] or 'none'}, monthly {shown['monthly']}",
             "slot: " + _slot_line(placed, preview.config["schedule"]["weekly"]["time"]),
             *schedule.warnings(plan), *(m for _, m in placed.done), placed.note]
    if stale:
        notes.append("wake now stale: run mseo wake set")
    ctx.emit({"status": "ok", "slug": ws.slug, "written": written, "new": shown, "slot": plan.slot, "lane": plan.lane,
              "weekday": plan.weekday, "slot_written": placed.slot_written, "outside_window": plan.outside,
              "wake_stale": stale, **base, "messages": notes})
    return EXIT_OK


def cmd_schedule_set(args, ctx) -> int:
    values = parse(args.weekly, args.monthly_days, args.monthly_time)
    ws = ctx.open(args.workspace)
    with contextlib.nullcontext() if args.dry_run else schedule.schedule_lock():
        return _run(args, ctx, ws, values)


def register(ssub, parents) -> None:
    p = ssub.add_parser("set", parents=[parents.workspace, parents.json],
                        help="Set a workspace's weekly day and time and its monthly window, then place it again")
    p.add_argument("--weekly", metavar="DAY@HH:MM", help="Requested weekly start on the customer's clock, e.g. Tue@06:30")
    p.add_argument("--monthly-days", metavar="A-B", help="Monthly job days, 1 to 28, e.g. 3-10")
    p.add_argument("--monthly-time", metavar="HH:MM", help="Monthly job time on the Mac's clock")
    p.add_argument("--dry-run", action="store_true", help="Show the new times; write and reload nothing")
    p.set_defaults(func=cmd_schedule_set, command_id="schedule set")

