"""The operator's own to-do list (optional): one to-do per decision the weekly report asks for.

With no `~/.config/mseo/todo.toml` (MSEO_TODO_CONFIG moves it) nothing here runs, and the report prints the commands
that approve, reject and apply. With one, the weekly job files a to-do for each decision, with those commands in its
notes, and the report links the to-do instead. A decision with no to-do (the list could not be reached) keeps its
commands in the report, so no decision is ever lost.

    command = "/Users/me/.local/bin/todo"        # full path of a program that takes the calls below
    url = "https://todo.example.com/#{id}"       # where a person opens one to-do; {id} is its id
    project = "mseo"                             # optional, default mseo

    COMMAND --json add --category physical --project P --agent mseo --notes=TEXT TITLE    prints {"id": "..."}
        ("queued": true in the answer: the list is offline and gets the to-do later under that id)
    COMMAND --json list --status all --project P    prints [{"id": "...", "status": "..."}]
    COMMAND --json done ID     the decision was made
    COMMAND --json drop ID     the decision went away, or its commands changed and a new to-do replaces it

A to-do is a reminder, never an approval: closing one changes nothing in an account. Approving stays
`mseo actions approve` and `mseo content approve` at a terminal. Which to-do belongs to which decision is kept in the
state folder (todo/<workspace>.json), outside every workspace.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path

from mseo import fsutil, private_files
from mseo.runner import lock

TIMEOUT_S = 30
TITLE_CHARS, NOTES_CHARS = 300, 4000
MAX_NEW = 25  # to-dos one run files; the decisions past it keep their commands in the report
DEFAULT_PROJECT = "mseo"
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}")  # never an option of the program
URL = re.compile(r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?/[A-Za-z0-9/_.?=#-]*\{id\}")
WHAT = "to-do records"
CLOSED = ("done", "dropped", "expired", "archived")


class TodoError(Exception):
    """The settings are wrong or the to-do program failed. Never stops a job: the report prints the commands."""


@dataclass(frozen=True)
class Settings:
    command: str
    url: str
    project: str


@dataclass(frozen=True)
class Ask:
    """One decision. `key` is the same on every run while the decision is the same one."""
    key: str
    title: str
    notes: str


def config_path() -> Path:
    return Path(os.environ.get("MSEO_TODO_CONFIG") or "~/.config/mseo/todo.toml").expanduser()


def load() -> Settings | None:
    """The settings; None when there is no file (the feature is off)."""
    path = config_path()
    try:
        raw = tomllib.loads(fsutil.read_regular(path).decode("utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise TodoError(f"{path} could not be read ({type(exc).__name__})") from None
    command, url, project = raw.get("command"), raw.get("url"), raw.get("project", DEFAULT_PROJECT)
    if not isinstance(command, str) or not os.path.isabs(command):
        raise TodoError(f"{path}: command must be the full path of the to-do program")
    if not isinstance(url, str) or not URL.fullmatch(url):
        raise TodoError(f"{path}: url must be an https address that ends with {{id}}")
    if not isinstance(project, str) or not project.strip() or not project.isprintable():
        raise TodoError(f"{path}: project must be a plain name")
    return Settings(command, url, project.strip())


def _root() -> Path:
    return lock.state_dir() / "todo"


def _filed(ws) -> dict[str, dict]:
    """{decision key: {id, notes (a hash), queued, stale}}; empty when there is no record or it is damaged."""
    try:
        data = json.loads(fsutil.read_regular(_root() / f"{ws.slug}.json").decode("utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, dict) and isinstance(v.get("id"), str)
            and ID.fullmatch(v["id"])} if isinstance(data, dict) else {}


def _mark(ask: Ask) -> str:
    return hashlib.sha256(ask.notes.encode("utf-8", "replace")).hexdigest()


def links(ws) -> dict[str, str]:
    """{decision key: the address of its to-do}, for the to-dos the list has and whose commands still hold. Empty when the feature is off, and for a
    test job, whose batches nobody is asked to decide."""
    if getattr(ws, "test_day", None):
        return {}
    try:
        cfg = load()
    except TodoError:
        return {}
    return {k: cfg.url.replace("{id}", v["id"]) for k, v in _filed(ws).items()
            if not (v.get("queued") or v.get("stale"))} if cfg else {}


def _call(cfg: Settings, runner, *args: str, answer: type = dict):
    try:
        proc = runner([cfg.command, "--json", *args], capture_output=True, text=True, timeout=TIMEOUT_S,
                      stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as exc:
        raise TodoError(f"the to-do program could not run ({type(exc).__name__})") from None
    if proc.returncode != 0:
        raise TodoError(f"the to-do program's {args[0]} exited {proc.returncode}")
    try:
        out = json.loads(proc.stdout)
    except ValueError:
        out = None
    if not isinstance(out, answer):
        raise TodoError(f"the to-do program's {args[0]} printed no JSON {'list' if answer is list else 'object'}")
    return out


def _live(cfg: Settings, runner) -> set[str]:
    """The ids of the to-dos the list still shows (open or snoozed)."""
    rows = _call(cfg, runner, "list", "--status", "all", "--project", cfg.project, answer=list)
    return {r["id"] for r in rows if isinstance(r, dict) and isinstance(r.get("id"), str) and r.get("status") not in CLOSED}


def sync(ws, asks: list[Ask], decided, *, runner=subprocess.run) -> str | None:
    """Make the to-do list match `asks`. Closes what is gone (`done` when decided(key) is True, `drop` when it is False,
    left alone when it is None: nobody can tell), replaces a to-do
    whose commands changed, and files what is missing, including a to-do somebody closed while its decision still
    waits. Returns None, or why some of it did not happen; never raises. It stops at the first failure: a decision
    with no to-do keeps its commands in the report. Each change is saved as it is made; only a stop between the
    program's answer and that save can file a to-do twice."""
    if getattr(ws, "test_day", None):
        return None
    try:
        cfg = load()
        if cfg is None:
            return None
        filed, wanted = _filed(ws), {a.key: a for a in asks}

        def save() -> None:
            lock.private_dir()
            private_files.write_private(_root() / f"{ws.slug}.json", filed, _root(), what=WHAT)

        for key, entry in filed.items():
            entry["stale"] = key in wanted and entry.get("notes") != _mark(wanted[key])
        save()  # a record that cannot be written stops here, before a to-do nobody could find again
        live = _live(cfg, runner) if filed else set()
        for key, entry in list(filed.items()):
            current = key in wanted and entry.get("notes") == _mark(wanted[key])
            if entry["id"] in live:
                if current:
                    if entry.pop("queued", None):  # it was filed offline and has arrived
                        save()
                    continue
                made = False if key in wanted else decided(key)
                if made is None:
                    continue
                _call(cfg, runner, "done" if made else "drop", entry["id"])
            del filed[key]
            save()
        new = [(key, ask) for key, ask in wanted.items() if key not in filed]
        for key, ask in new[:MAX_NEW]:
            made = _call(cfg, runner, "add", "--category", "physical", "--project", cfg.project, "--agent", "mseo",
                         f"--notes={ask.notes[:NOTES_CHARS]}", ask.title[:TITLE_CHARS])
            if not isinstance(made.get("id"), str) or not ID.fullmatch(made["id"]):
                raise TodoError("the to-do program's add printed no id")
            filed[key] = {"id": made["id"], "notes": _mark(ask), **({"queued": True} if made.get("queued") else {})}
            save()
            if made.get("queued"):
                raise TodoError("the to-do list is offline")
        return f"{len(new) - MAX_NEW} decisions got no to-do: one run files {MAX_NEW} at most" if len(new) > MAX_NEW else None
    except Exception as exc:  # noqa: BLE001 - a to-do list never stops a job or a decision
        return str(exc) if isinstance(exc, TodoError) else f"{type(exc).__name__}: {exc}"[:300]
