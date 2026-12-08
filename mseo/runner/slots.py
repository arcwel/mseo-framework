"""Stored weekly slots (docs/designs/capacity.md, B): operator state outside every workspace.

`<state>/schedule/slots.json` maps a workspace slug to `{weekday, lane, slot}`: the place `schedule generate` gave it
in its lane on that weekday. An agent cannot reach the file, a customer.json edit cannot move it, and the seals never
see it. It is written 0o600 in a 0o700 folder, never through a symbolic link (private_files), and only under the
schedule lock, after the plists were applied. An entry that fails `problem` (malformed, an unknown lane, a slot whose
offset would reach a week) is ignored, so the workspace keeps its computed slot, and `problems` reports it to the
doctor and the watchdog.
"""

from __future__ import annotations

import contextlib
import json
from pathlib import Path

from mseo.private_files import PrivateFileError, read_private, write_private
from mseo.runner import lock

STORE_DIR, STORE_FILE = "schedule", "slots.json"
WHAT = "schedule slots"
BROWSER, API = "browser", "api"  # the two lanes
UNIT_MIN = {BROWSER: 90, API: 5}  # minutes per slot: a browser job's longest measured run; a few minutes for API jobs
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
WEEK_MIN = 7 * 24 * 60
LOCK_WAIT_S = 30.0  # how long `schedule generate` waits for another one to finish
SHOWN = 30  # characters of a bad stored value shown in a problem line


class SlotStoreError(Exception):
    """The store cannot be written safely (it exists but does not read as a JSON object)."""


def root() -> Path:
    return lock.state_dir() / STORE_DIR


def path() -> Path:
    return root() / STORE_FILE


def max_slot(lane: str) -> int:
    """The highest slot whose offset stays under a week (H1): a larger one could push the job past next week."""
    return WEEK_MIN // UNIT_MIN[lane] - 1


def problem(entry) -> str | None:
    """Why a stored entry is not used, or None when it is sound."""
    if not isinstance(entry, dict):
        return "not an object"
    weekday, lane = entry.get("weekday"), entry.get("lane")  # types first: a list or dict is unhashable
    if not isinstance(weekday, str) or weekday not in WEEKDAYS:
        return f"weekday {_shown(weekday)} is not one of {', '.join(WEEKDAYS)}"
    if not isinstance(lane, str) or lane not in UNIT_MIN:
        return f"lane {_shown(lane)} is not {BROWSER} or {API}"
    n = entry.get("slot")
    if type(n) is not int or not 0 <= n <= max_slot(lane):  # a bool is not a slot; a huge int is out of range
        return f"slot {_shown(n)} is not a whole number from 0 to {max_slot(lane)}"
    return None


def _shown(value) -> str:
    """A short, safe rendering of a bad slot value (a huge int must not be turned into thousands of digits)."""
    if type(value) is int:
        return str(value) if value.bit_length() < 64 else "(a very large number)"
    if isinstance(value, str):
        return repr(value[:SHOWN])
    if isinstance(value, (list, dict)):
        return f"of type {type(value).__name__}"
    return repr(value)[:SHOWN]


def _load() -> tuple[dict, str | None]:
    """(the stored mapping, None) or ({}, why the file is not usable). No file is an empty store."""
    try:
        text = read_private(path(), what=WHAT)
    except FileNotFoundError:
        return {}, None
    except (OSError, PrivateFileError, UnicodeDecodeError) as exc:
        return {}, f"{path()} could not be read ({type(exc).__name__})"
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):  # bad JSON, a number too long to parse, or nesting deeper than the stack
        return {}, f"{path()} is not JSON that can be read (unreadable store, ignored)"
    if not isinstance(data, dict):
        return {}, f"{path()} is not a JSON object"
    return data, None


_PENDING: dict[str, dict] = {}  # entries in force while generate builds and applies plists, before it stores them


@contextlib.contextmanager
def pending(slug: str, entry: dict):
    """`entry` stands as the slug's stored slot inside the block, without being written (a dry run, or the plists
    built and applied before the store)."""
    _PENDING[slug] = entry
    try:
        yield
    finally:
        _PENDING.pop(slug, None)


def entry(slug: str) -> dict | None:
    """The slug's sound stored entry, or None (none stored, or one that `problem` rejects)."""
    if slug in _PENDING:
        return _PENDING[slug]
    got = _load()[0].get(slug)
    return got if got is not None and problem(got) is None else None


def problem_for(slug: str) -> str | None:
    """Why this slug's stored slot is ignored: the file, or its own entry. Names no other workspace."""
    data, bad = _load()
    if bad:
        return bad
    return problem(data[slug]) if slug in data else None


def problems() -> list[str]:
    """Every reason a stored slot is ignored, one line each, slugs named (operator-level output only)."""
    data, bad = _load()
    if bad:
        return [bad + ": every workspace uses its computed slot until it is fixed or removed"]
    return [f"{slug}: {why}" for slug, value in sorted(data.items()) if (why := problem(value))]


def store_problem() -> str | None:
    """Why the store cannot be written now (it exists but does not read as a JSON object), or None."""
    return _load()[1]


def store(slug: str, value: dict | None) -> None:
    """Write (or with None remove) one slug's entry, keeping the others. Call under `lock.schedule_lock`."""
    if value is not None and problem(value):
        raise SlotStoreError(f"refusing to store a bad slot for {slug}: {problem(value)}")
    data, bad = _load()
    if bad:
        raise SlotStoreError(f"{bad}: fix or remove it, then generate again; nothing was written")
    if value is None:
        if slug not in data:
            return
        data.pop(slug)
    else:
        data[slug] = value
    write_private(path(), data, root(), what=WHAT)
