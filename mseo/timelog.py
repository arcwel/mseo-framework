"""mseo time: the operator's minutes per customer per ISO week, against the weekly target.

    mseo time log --workspace S --minutes N [--date YYYY-MM-DD] [--note TEXT] [--dry-run]
    mseo time summary [--weeks N]

The target is about 2 hours of the operator's time per customer per week (docs/egm/local-growth/concepts_brief.md).
Entries are operator state, never workspace data: `<state>/time/log.json`, written 0o600 in a 0o700 folder and never
through a symbolic link (private_files). `log` opens the workspace only to check that it exists and that the cwd is
not inside another one. Exit 0 ok, 3 could not run (bad minutes, date or note; an unreadable store).
"""

from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path

from mseo.cli import CouldNotRun
from mseo.exits import EXIT_OK
from mseo.private_files import PrivateFileError, read_private, write_private
from mseo.runner import lock
from mseo.workspace import SLUG_RE

SCHEMA = "mseo.time/1"
STORE_DIR, STORE_FILE = "time", "log.json"
WHAT = "time entries"
TARGET_MIN = 120  # the weekly target per customer
MAX_MIN = 24 * 60  # one entry is at most a day
MAX_NOTE = 200
DEFAULT_WEEKS = 4
LOCK_WAIT_S = 10.0  # how long `time log` waits for another one to finish
DAY = re.compile(r"\d{4}-\d{2}-\d{2}")  # date.fromisoformat alone also takes 20261205 and 2026-W49


def root() -> Path:
    return lock.state_dir() / STORE_DIR


def path() -> Path:
    return root() / STORE_FILE


def entries() -> list[dict]:
    """Every stored entry. A store that is missing is empty; one that does not read as this schema stops the command,
    so a damaged file is never overwritten."""
    try:
        data = json.loads(read_private(path(), what=WHAT))
    except FileNotFoundError:
        return []
    except (PrivateFileError, OSError, ValueError, RecursionError) as exc:
        raise CouldNotRun(f"{path()} cannot be read ({exc}); fix it or move it aside") from exc
    if not isinstance(data, dict) or data.get("schema") != SCHEMA or not isinstance(data.get("entries"), list):
        raise CouldNotRun(f"{path()} is not a {SCHEMA} file; fix it or move it aside")
    if not all(_sound(e) for e in data["entries"]):
        raise CouldNotRun(f"{path()} holds an entry that is not a workspace, a day and whole minutes; fix or move it aside")
    return data["entries"]


def _sound(entry) -> bool:
    if not isinstance(entry, dict) or not isinstance(entry.get("workspace"), str) or not isinstance(entry.get("date"), str):
        return False
    if not SLUG_RE.fullmatch(entry["workspace"]) or _day(entry["date"]) is None:  # a slug is safe to print
        return False
    minutes = entry.get("minutes")
    if type(minutes) is not int or not 1 <= minutes <= MAX_MIN:  # a bool is not minutes
        return False
    return _note_ok(entry.get("note", ""))


def _note_ok(note) -> bool:
    return isinstance(note, str) and len(note) <= MAX_NOTE and note.isprintable()


def _day(text: str) -> dt.date | None:
    """The day written YYYY-MM-DD, or None."""
    if not DAY.fullmatch(text):
        return None
    try:
        return dt.date.fromisoformat(text)
    except ValueError:
        return None


def week_of(date: dt.date) -> str:
    year, week, _ = date.isocalendar()
    return f"{year:04d}-W{week:02d}"


def weeks(stored: list[dict], limit: int) -> list[dict]:
    """Minutes per customer per ISO week, newest week first, at most `limit` weeks per customer."""
    totals: dict[tuple[str, str], int] = {}
    for e in stored:
        key = (e["workspace"], week_of(_day(e["date"])))
        totals[key] = totals.get(key, 0) + e["minutes"]
    out, shown = [], {}
    for (slug, week), minutes in sorted(totals.items(), key=lambda kv: (kv[0][0], kv[0][1]), reverse=True):
        shown[slug] = shown.get(slug, 0) + 1
        if shown[slug] <= limit:
            out.append({"workspace": slug, "week": week, "minutes": minutes, "target_minutes": TARGET_MIN,
                        "over_target": minutes > TARGET_MIN})
    return sorted(out, key=lambda w: (w["workspace"], w["week"]))


def checked(args) -> tuple[dt.date, str]:
    """The entry's day and note, or CouldNotRun naming the value that is not usable."""
    if not 1 <= args.minutes <= MAX_MIN:
        raise CouldNotRun(f"--minutes must be a whole number from 1 to {MAX_MIN}")
    from mseo import doctor

    today = doctor.today()
    date = today if args.date is None else _day(args.date)
    if date is None or date > today:
        raise CouldNotRun(f"--date must be a day written YYYY-MM-DD, no later than today ({today.isoformat()})")
    note = args.note or ""
    if not _note_ok(note):
        raise CouldNotRun(f"--note must be one line of at most {MAX_NOTE} printable characters")
    return date, note


def cmd_log(args, ctx) -> int:
    from mseo import seal

    ws = ctx.open(args.workspace)
    refusal = seal.state_refusal(ws)  # a relative state folder, or one inside a workspace, would put the store there
    if refusal is not None:
        raise CouldNotRun(f"the state folder {lock.state_dir()} is relative or inside a workspace, the workspaces root "
                          "or the framework, so time entries would land there; set MSEO_STATE_DIR to an absolute "
                          "path outside them (or unset it)")
    date, note = checked(args)
    entry = {"workspace": ws.slug, "date": date.isoformat(), "minutes": args.minutes, "note": note}
    line = f"{args.minutes} min for {ws.slug} on {entry['date']} ({week_of(date)})"
    if args.dry_run:
        entries()  # a damaged store stops a dry run too
        ctx.emit({"schema": SCHEMA, "status": "dry-run", "entry": entry, "messages": [f"DRY RUN: would log {line}"]})
        return EXIT_OK
    with lock.time_lock(wait_s=LOCK_WAIT_S) as held:
        if not held:
            raise CouldNotRun("another `mseo time log` is still writing; run this again")
        write_private(path(), {"schema": SCHEMA, "entries": entries() + [entry]}, root(), what=WHAT)
    ctx.emit({"schema": SCHEMA, "status": "ok", "entry": entry, "messages": [f"logged {line}"]})
    return EXIT_OK


def cmd_summary(args, ctx) -> int:
    if args.weeks < 1:
        raise CouldNotRun("--weeks must be 1 or more")
    rows = weeks(entries(), args.weeks)
    lines = [f"{w['workspace']} {w['week']}: {w['minutes']} of {w['target_minutes']} min"
             + (f", {w['minutes'] - w['target_minutes']} over" if w["over_target"] else "") for w in rows]
    ctx.emit({"schema": SCHEMA, "status": "ok", "target_minutes": TARGET_MIN, "weeks": rows,
              "messages": lines or ["no time logged yet: mseo time log --workspace SLUG --minutes N"]})
    return EXIT_OK


def register(sub, parents) -> None:
    p = sub.add_parser("time", help="The operator's minutes per customer per week, against the 2-hour target")
    tsub = p.add_subparsers(dest="time_command", required=True, parser_class=type(p))
    g = tsub.add_parser("log", parents=[parents.workspace, parents.json, parents.dry_run], help="Record minutes spent on one customer")
    g.add_argument("--minutes", type=int, required=True, metavar="N", help="Whole minutes spent")
    g.add_argument("--date", metavar="YYYY-MM-DD", help="The day the time was spent (default: today)")
    g.add_argument("--note", metavar="TEXT", help="What the time went on")
    g.set_defaults(func=cmd_log, command_id="time log")
    s = tsub.add_parser("summary", parents=[parents.json], help="Minutes per customer per ISO week against the target")
    s.add_argument("--weeks", type=int, default=DEFAULT_WEEKS, metavar="N",
                   help=f"Show each customer's newest N weeks that have entries (default {DEFAULT_WEEKS})")
    s.set_defaults(func=cmd_summary, command_id="time summary")
