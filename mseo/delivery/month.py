"""The calendar-month pull and the month file `data/months/<YYYY-MM>.json` (schema mseo.month/1).

`report pull` asks each required source's API for the exact calendar month in the customer's timezone, once per
source and month, `force` always on so every record in a month file is from the one day named in `as_of` (the
single-day rule). A month file has the shape of a week file's `sources` block, so `report.search_totals`,
`visits_totals` and `ads_totals` read it unchanged as one "week" that is the whole month.
"""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass, field

from mseo import report, sources, week
from mseo.adapters import api_pull
from mseo.fsutil import read_regular, write_json_atomic
from mseo.run import outcome
from mseo.run import record as run_record

SCHEMA_VERSION = "mseo.month/1"
BROWSER_ONLY = "pulled by browser only; month figures need the API"
UNCHECKED = "unchecked"


class MonthInvalid(Exception):
    """A month file exists but cannot be read as mseo.month/1."""


@dataclass
class PullResult:
    job_id: str
    files: dict[str, dict] = field(default_factory=dict)  # month -> month file, the asked month and the one before
    lines: list[str] = field(default_factory=list)
    month: str = ""

    @property
    def ok(self) -> bool:
        """Every required source of the asked month has an ok, complete entry."""
        return not unusable(self.files[self.month], required_of(self.files[self.month]))


def required(ws) -> list[str]:
    """The sources the report cannot do without that this workspace has enabled, in registry order."""
    enabled = set(ws.enabled_sources())
    return [n for n, s in sources.REGISTRY.items() if s.report == "required" and n in enabled]


def required_of(month_file: dict) -> list[str]:
    return [s for s in sources.REGISTRY if s in month_file["sources"] and sources.REGISTRY[s].report == "required"]


def usable(entry: dict | None) -> bool:
    """An entry the customer version may print figures from: ok, complete, with metrics."""
    return bool(entry) and entry.get("status") == "ok" and bool(entry.get("complete")) and bool(entry.get("metrics"))


def unusable(month_file: dict | None, wanted: list[str]) -> list[str]:
    """Each of `wanted` without a usable entry in `month_file` (all of them when there is no file)."""
    entries = (month_file or {}).get("sources") or {}
    return [s for s in wanted if not usable(entries.get(s))]


def path_of(ws, month: str):
    report.month_period(month)
    return ws.path("data", "months", f"{month}.json")


def load_month(ws, month: str) -> dict | None:
    """The month file, schema-checked; None when there is none; MonthInvalid when it is not a valid one."""
    path = path_of(ws, month)
    try:
        data = json.loads(read_regular(path).decode("utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise MonthInvalid(f"{path} could not be read ({type(exc).__name__}: {exc}); run `mseo report pull`") from exc
    try:
        run_record.check_schema("month.v1.json", data)
    except run_record.RecordInvalid as exc:
        raise MonthInvalid(f"{path} is not a valid {SCHEMA_VERSION} file: {exc}") from exc
    if data["workspace"] != ws.slug or data["month"] != month:
        raise MonthInvalid(f"{path} is for {data['workspace']} {data['month']}, not {ws.slug} {month}")
    return data


def _entry(ws, source: str, period: dict, *, job_id: str, now: dt.datetime, transport, lines: list[str]) -> dict:
    if not api_pull.uses_api(ws, source):
        lines.append(f"{source}: {BROWSER_ONLY}")
        return week._not_available(BROWSER_ONLY, UNCHECKED)
    kw = {"transport": transport} if transport is not None else {}
    _, rec, line = api_pull.pull(ws, source, period, force=True, job_id=job_id, now=now, **kw)
    lines.append(line)
    if rec is None:
        return week._not_available(line, UNCHECKED)
    if rec["status"] == run_record.OK:
        return week._metrics_entry(ws, source, rec)
    why = rec.get("error") or "the API returned no rows for the period"
    return week._not_available(why, rec.get("failure_class"))


def _month_file(ws, month: str, *, job_id: str, now: dt.datetime, transport, lines: list[str]) -> dict:
    first, last = report.month_period(month)
    tz = ws.config["timezone"]
    period = {"start": first.isoformat(), "end": last.isoformat(), "tz": tz}
    entries = {s: _entry(ws, s, period, job_id=job_id, now=now, transport=transport, lines=lines)
               for s in required(ws)}
    out = {"schema_version": SCHEMA_VERSION, "workspace": ws.slug, "month": month, "period": period,
           "as_of": week._local_day(now, tz), "assembled": run_record.utc(now), "job_id": job_id, "sources": entries}
    run_record.check_schema("month.v1.json", out)
    write_json_atomic(path_of(ws, month), out)
    return out


def pull_month(ws, month: str, *, job_id: str | None = None, now: dt.datetime | None = None,
               transport=None) -> PullResult:
    """Pull `month` and the month before it (for the month-over-month lines) from each required source's API and write
    both month files. One delivery job id covers every record."""
    now = now or dt.datetime.now(dt.timezone.utc)
    job_id = job_id or outcome.new_job_id(kind="delivery", now=now)
    result = PullResult(job_id=job_id, month=month)
    for m in (month, report.previous_month(month)):
        result.files[m] = _month_file(ws, m, job_id=job_id, now=now, transport=transport, lines=result.lines)
    return result
