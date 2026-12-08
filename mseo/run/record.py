"""mseo.run/2: one module builds, validates, writes and loads every run record.

Rules beyond the JSON schema:
    files       only `ok` keeps files, except a manual export (`seen_via: operator`), which keeps them unverified
                for the shadow comparison only; `empty` and every failed status keep none
    error       null for `ok` and `empty`, a short reason for every other status
    complete    true only for `ok` and `empty`
"""

from __future__ import annotations

import datetime as dt
import json
import secrets
from functools import lru_cache
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

from mseo.fsutil import read_regular, write_json_atomic

SCHEMA_VERSION = "mseo.run/2"
SCHEMA_DIR = Path(__file__).resolve().parent.parent / "schema"
RECORD_FILE = "record.json"
OK, EMPTY = "ok", "empty"
FAILED = ("wrong_account", "unverified_account", "layout_changed", "auth_failed", "budget_exceeded", "no_access",
          "error")
STATUSES = (OK, EMPTY, *FAILED)


class RecordInvalid(ValueError):
    """A run or outcome record breaks its schema or the rules above."""


class RecordUnverified(RecordInvalid):
    """A run record or outcome that the record ledger does not show mseo wrote (pentest 2026-11-26 F5, F6)."""


@lru_cache(maxsize=None)
def schema_registry() -> Registry:
    """Every schema file under its file name, so one schema can `$ref` another ("week.v1.json#/$defs/source_entry")."""
    registry = Registry()
    for path in sorted(SCHEMA_DIR.glob("*.json")):
        resource = Resource.from_contents(json.loads(path.read_text(encoding="utf-8")), default_specification=DRAFT202012)
        registry = registry.with_resource(path.name, resource)
    return registry


@lru_cache(maxsize=None)
def validator(name: str) -> Draft202012Validator:
    schema = json.loads((SCHEMA_DIR / name).read_text(encoding="utf-8"))
    return Draft202012Validator(schema, format_checker=FormatChecker(), registry=schema_registry())


def check_schema(name: str, rec: dict) -> None:
    errors = sorted(validator(name).iter_errors(rec), key=lambda e: list(e.path))
    if errors:
        e = errors[0]
        where = "/".join(str(p) for p in e.path) or "(top level)"
        raise RecordInvalid(f"{rec.get('schema_version', '?')} record invalid at {where}: {e.message}")


def utc(moment: dt.datetime | str) -> str:
    if isinstance(moment, str):
        return moment
    if moment.tzinfo is None:
        raise RecordInvalid("record times must be timezone-aware")
    return moment.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _stamp(now: dt.datetime | None) -> str:
    return (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def new_run_id(source: str, *, now: dt.datetime | None = None, rand: str | None = None) -> str:
    return f"{_stamp(now)}-{source}-{rand or secrets.token_hex(2)}"


def validate(rec: dict) -> None:
    check_schema("run.v2.json", rec)
    status = rec["status"]
    manual_export = status == "unverified_account" and rec["seen_via"] == "operator"
    if rec["files"] and status != OK and not manual_export:
        raise RecordInvalid(f"status {status} saves no files, but the record lists {len(rec['files'])}")
    if status in (OK, EMPTY) and rec["error"] is not None:
        raise RecordInvalid(f"status {status} has no error, but error is {rec['error']!r}")
    if status not in (OK, EMPTY) and not rec["error"]:
        raise RecordInvalid(f"status {status} needs an error saying why")
    if rec["complete"]["value"] and status not in (OK, EMPTY):
        raise RecordInvalid(f"complete cannot be true for status {status}")


def build(*, run_id: str, workspace: str, source: str, adapter: str, identity: str | None, period: dict | None,
          account_id_expected: str | None, account_id_seen: str | None, seen_via: str, status: str,
          complete: dict, files: list, started, finished, job_id: str | None = None, identity_shared: bool = False,
          usage: dict | None = None, imported: bool = False, error: str | None = None,
          checks: list | None = None, captures: list | None = None, failure_class: str | None = None,
          fallback_reason: str | None = None) -> dict:
    rec = {"schema_version": SCHEMA_VERSION, "run_id": run_id, "job_id": job_id, "workspace": workspace,
           "source": source, "adapter": adapter, "identity": identity, "identity_shared": identity_shared,
           "period": period, "account_id_expected": account_id_expected, "account_id_seen": account_id_seen,
           "seen_via": seen_via, "status": status, "complete": complete, "files": files,
           "started": utc(started), "finished": utc(finished), "usage": usage, "imported": imported, "error": error}
    if failure_class is not None:
        rec["failure_class"] = failure_class
    if fallback_reason is not None:  # optional: absent means null, so records written before API-first are unchanged
        rec["fallback_reason"] = fallback_reason
    if checks is not None:
        rec["checks"] = checks
    if captures is not None:
        rec["captures"] = captures
    validate(rec)
    return rec


def write(run_dir: Path, rec: dict, *, name: str = RECORD_FILE, ws=None) -> Path:
    """Validate, add the record's entry to the record ledger (mseo/ledger.py), then write the file: the entry comes
    first, so a crash in between is a gap, never a record that passes. `ws` gives the ledger the workspace's
    Keychain for the MAC; without it the workspace is found from the record's `workspace` field."""
    from mseo import ledger

    validate(rec)
    path = Path(run_dir) / name
    ledger.write_guarded(path, rec, ledger.RECORD, ws=ws)
    write_json_atomic(path, rec)
    return path


def read_json(path: Path) -> dict:
    """A workspace JSON file, read through fsutil.read_regular (a FIFO, a device or a link at the path raises OSError
    at once; bytes that are not UTF-8 JSON raise ValueError)."""
    return json.loads(read_regular(Path(path)).decode("utf-8"))


def ledger_problem(ws, path: Path, data, *, index=None, strict: bool = False) -> str | None:
    """Why `data`, read at `path`, is not what mseo wrote (the record ledger, mseo/ledger.py), or None. Keyed when
    the workspace is signed and has a usable Keychain. A locked Keychain raises ledger.LedgerLocked with `strict`
    (the gate: undecided); otherwise the hashes alone are checked."""
    from mseo import ledger

    try:
        index = index or ledger.index_for(ws)
        rel = ledger.rel_path(ws.root, path)
        try:
            return index.verify(rel, data)
        except ledger.LedgerLocked:
            if strict:
                raise
            return index.verify(rel, data, keyed=False)
    except ledger.LedgerLocked:
        raise
    except ledger.LedgerError as exc:
        return str(exc)


def load(path: Path, *, workspace: str | None = None, ws=None, index=None, strict: bool = False) -> dict:
    """A valid mseo.run/2 record. With `workspace`, one whose `workspace` field names another workspace is refused:
    a record copied or linked in from another customer is never this one's evidence. With `ws` (which implies its
    slug) the record must also be in the record ledger (`ledger_problem`); `index` is the ledger already read."""
    if ws is not None and workspace is None:
        workspace = ws.slug
    rec = read_json(path)
    if not isinstance(rec, dict) or rec.get("schema_version") != SCHEMA_VERSION:
        found = (rec.get("schema_version") or rec.get("schema") or "none") if isinstance(rec, dict) else "not an object"
        raise RecordInvalid(f"{path} is {found}, not {SCHEMA_VERSION}; old records are never read as evidence")
    validate(rec)
    if workspace is not None and rec["workspace"] != workspace:
        raise RecordInvalid(f"{path} is a record of workspace {rec['workspace']!r}, not {workspace!r}")
    if ws is not None:
        why = ledger_problem(ws, path, rec, index=index, strict=strict)
        if why:
            raise RecordUnverified(f"{path}: {why}")
    return rec


def load_all(ws, *, status: str | None = None) -> list[dict]:
    """Every run record of the workspace that loads, in run-folder order; with `status`, only those of that status.
    A record that cannot be read or is not valid is skipped (the watchdog reports it), and so is a run folder that is
    a symbolic link, a record of another workspace (pentest F8) and one the record ledger does not show mseo wrote
    (F5)."""
    from mseo import ledger

    folder = ws.path("data", "runs")
    try:
        index = ledger.index_for(ws)
    except ledger.LedgerError:
        index = None  # an unusable ledger folder: every record is then unverified (ledger_problem says why)
    out = []
    for run_dir in sorted(folder.iterdir()) if folder.is_dir() else []:
        if run_dir.is_symlink() or not run_dir.is_dir():
            continue
        try:
            rec = load(run_dir / RECORD_FILE, ws=ws, index=index)
        except (OSError, ValueError):  # RecordInvalid and UnicodeDecodeError are ValueErrors
            continue
        if status is None or rec.get("status") == status:
            out.append(rec)
    return out


def week_label(day: dt.date) -> str:
    """The ISO week that holds `day`, e.g. 2026-W45."""
    year, week, _ = day.isocalendar()
    return f"{year}-W{week:02d}"


def week_monday(week: str) -> dt.date:
    """'2026-W45' -> the Monday of that ISO week."""
    year, _, num = week.partition("-W")
    return dt.date.fromisocalendar(int(year), int(num), 1)


def week_period(week: str, tz: str) -> dict:
    """'2026-W45' -> Monday to Sunday of that ISO week."""
    monday = week_monday(week)
    return {"start": monday.isoformat(), "end": (monday + dt.timedelta(days=6)).isoformat(), "tz": tz}
