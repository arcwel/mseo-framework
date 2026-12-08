"""mseo.outcome/1: exactly one per scheduled job, written by the runner wrapper whatever happens."""

from __future__ import annotations

import datetime as dt
import re
import secrets
from pathlib import Path

from mseo.fsutil import write_json_atomic
from mseo.run.record import RecordInvalid, _stamp, check_schema, read_json, utc

SCHEMA_VERSION = "mseo.outcome/1"
STATUSES = ("ok", "partial", "refused", "not_run", "killed", "failed")
KINDS = ("weekly", "monthly", "test", "delivery")
KIND_IN_ID = re.compile(r"[0-9]{8}T[0-9]{6}Z-(weekly|monthly|test|delivery)-[0-9a-f]{4}")  # always fullmatch


def new_job_id(*, kind: str = "weekly", now: dt.datetime | None = None, rand: str | None = None) -> str:
    if kind not in KINDS:
        raise ValueError(f"unknown job kind {kind!r}: expected one of {', '.join(KINDS)}")
    return f"{_stamp(now)}-{kind}-{rand or secrets.token_hex(2)}"


def job_of(out: dict) -> str:
    """The job kind (weekly, monthly, test, delivery) named in the outcome's job_id."""
    match = KIND_IN_ID.fullmatch(str(out.get("job_id") or ""))
    if not match:
        raise RecordInvalid(f"job_id {out.get('job_id')!r} names no job kind")
    return match.group(1)


def is_delivery_job(job_id) -> bool:
    """True for the id of a delivery job (a month pull, a delivery step or a send): its run records are month pulls, which
    the weekly freshness checks and failure findings must not read as weekly data."""
    match = KIND_IN_ID.fullmatch(str(job_id or ""))
    return bool(match) and match.group(1) == "delivery"


def next_delivery_job_id(existing: list[str], *, now: dt.datetime | None = None) -> str:
    """A new delivery job id that sorts after every id in `existing`, even when two share one second: the same-second
    ones get the next suffix. Outcome files are listed by name, so their order is their history."""
    stamp = _stamp(now)
    same = [j for j in existing if j.startswith(f"{stamp}-delivery-")]
    last = max((int(j[-4:], 16) for j in same), default=None)
    if last is None:
        return new_job_id(kind="delivery", now=now)
    if last >= 0xFFFF:
        later = (now or dt.datetime.now(dt.timezone.utc)) + dt.timedelta(seconds=1)
        return next_delivery_job_id(existing, now=later)
    return new_job_id(kind="delivery", now=now, rand=f"{last + 1:04x}")


def _check_times(out: dict, where: str) -> None:
    """The schema checks the shape of an outcome's times; this checks the calendar."""
    for field in ("scheduled_for", "started", "finished"):
        value = out.get(field)
        if value is None and field == "scheduled_for":
            continue
        try:
            dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
        except (TypeError, ValueError):
            raise RecordInvalid(f"{where}: {field} {value!r} is not a real UTC time") from None


def build(*, job_id: str, workspace: str, status: str, scheduled_for, started, finished, run_ids: list,
          identity_check: dict, identity_shared: bool, usage: dict | None, error: str | None,
          sources: dict | None = None, month: str | None = None, todo: int | None = None,
          job_detail: dict | None = None, delivery: dict | None = None) -> dict:
    """job_detail ({source, detail}) names the source behind a job-level class such as precheck_failed. `delivery` is
    the report-delivery state of a `delivery` job (docs/designs/report-delivery.md, Data)."""
    out = {"schema_version": SCHEMA_VERSION, "job_id": job_id, "workspace": workspace, "status": status,
           "scheduled_for": utc(scheduled_for) if scheduled_for is not None else None, "started": utc(started),
           "finished": utc(finished), "run_ids": run_ids, "identity_check": identity_check,
           "identity_shared": identity_shared, "usage": usage, "error": error}
    for field, value in (("sources", sources), ("month", month), ("todo", todo), ("job_detail", job_detail),
                         ("delivery", delivery)):  # optional: old outcomes lack them
        if value is not None:
            out[field] = value
    check_schema("outcome.v1.json", out)
    _check_times(out, f"outcome {job_id}")
    return out


def write(outcomes_dir: Path, out: dict, *, ws=None) -> Path:
    """Validate, add the outcome's entry to the record ledger, then write the file (see record.write)."""
    from mseo import ledger

    check_schema("outcome.v1.json", out)
    path = Path(outcomes_dir) / f"{out['job_id']}.json"
    ledger.write_guarded(path, out, ledger.OUTCOME, ws=ws)
    write_json_atomic(path, out)
    return path


def load(path: Path) -> dict:
    """A valid outcome, read through fsutil.read_regular (a FIFO or a link at the path raises OSError at once). The
    job_id must match whole: the schema's `^...$` pattern lets a trailing newline through (pentest F10)."""
    out = read_json(path)
    if not isinstance(out, dict) or out.get("schema_version") != SCHEMA_VERSION:
        raise RecordInvalid(f"{path} is not {SCHEMA_VERSION}")
    check_schema("outcome.v1.json", out)
    job_of(out)
    _check_times(out, str(path))
    return out
