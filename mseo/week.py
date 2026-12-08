"""`mseo week assemble`: <ws>/data/weeks/<W>.json, schema mseo.week/1.

Every enabled source gets an entry. It comes from its latest `ok` record whose period is the week, and only after the
file's sha256 still matches the record. A source without one is `"status": "not available"`, never zero, with the
`failure_class` of its latest record for the week (`not_run` when there is none). Business Profile and Open-SEO have
no metrics file: their ok entry carries no metrics, only a summary of their own files (Business Profile's
performance.csv adds the week's profile views, calls, directions and website clicks). Metrics are week totals
computed from the adapter's normalized file; GA4 totalUsers stays null because the export has no such column and
daily per-channel user counts do not add up to a week's users.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import re

from mseo.fsutil import FILE_LIMIT, read_regular, sha256_file, write_json_atomic
from mseo.run import classes
from mseo.run import record as record_mod
from mseo.sources import COMPANIONS
from mseo.workspace import OutsideWorkspace

SCHEMA_VERSION = "mseo.week/1"
FILES = {"search_console": "dates.csv", "ga4": "traffic.csv", "google_ads": "campaigns.csv"}
GA4_TOTALS = "totals.csv"  # written by the GA4 API adapter only
GA4_SUMS = ("sessions", "engagedSessions", "keyEvents")
ADS_SUMS = ("cost", "clicks", "impressions", "conversions")


class WeekError(Exception):
    pass


def _num(text) -> float | None:
    if text in (None, ""):
        return None
    return float(str(text).replace(",", ""))


def _tidy(v: float | None) -> float | int | None:
    if v is None:
        return None
    return int(v) if float(v).is_integer() else round(v, 6)


def _sum(rows: list[dict], col: str) -> float | int | None:
    vals = [_num(r.get(col)) for r in rows]
    vals = [v for v in vals if v is not None]
    return _tidy(sum(vals)) if vals else None


def _read(path) -> list[dict]:
    """A CSV the pull left in the workspace, read through fsutil.read_regular (a FIFO or a link raises OSError)."""
    text = read_regular(path).decode("utf-8")
    return list(csv.DictReader(io.StringIO(text, newline="")))


def search_console(rows: list[dict]) -> dict:
    clicks, impressions = _sum(rows, "clicks") or 0, _sum(rows, "impressions") or 0
    weighted = sum((_num(r["position"]) or 0) * (_num(r["impressions"]) or 0) for r in rows)
    return {"metrics": {"clicks": clicks, "impressions": impressions,
                        "ctr": round(clicks / impressions, 6) if impressions else None,
                        "position": round(weighted / impressions, 6) if impressions else None}}


def ga4(rows: list[dict]) -> dict:
    channels: dict[str, list[dict]] = {}
    for r in rows:
        channels.setdefault(r["channel"], []).append(r)
    return {"metrics": {**{m: _sum(rows, m) or 0 for m in GA4_SUMS}, "totalUsers": None},
            "by_channel": {c: {m: _sum(rs, m) or 0 for m in GA4_SUMS} for c, rs in sorted(channels.items())}}


def ga4_totals(rows: list[dict], totals: list[dict]) -> dict:
    """The GA4 entry from the period totals the API reports (totals.csv: an empty channel is the overall row), so a
    session that crosses midnight is counted once, as Google's own report does. Without an overall row the daily rows
    are summed (`ga4`)."""
    overall = next((t for t in totals if not t["channel"]), None)
    if overall is None:
        return ga4(rows)
    return {"metrics": {**{m: _tidy(_num(overall[m])) or 0 for m in GA4_SUMS}, "totalUsers": None},
            "by_channel": {t["channel"]: {m: _tidy(_num(t[m])) or 0 for m in GA4_SUMS}
                           for t in sorted((t for t in totals if t["channel"]), key=lambda t: t["channel"])}}


def google_ads(rows: list[dict]) -> dict:
    sums = list(ADS_SUMS) + (["calls"] if rows and "calls" in rows[0] else [])
    metrics = {m: _sum(rows, m) or 0 for m in sums}
    return {"metrics": metrics, "by_campaign": {r["campaign"]: {m: _tidy(_num(r.get(m))) for m in sums} for r in rows}}


METRICS = {"search_console": search_console, "ga4": ga4, "google_ads": google_ads}
ORDER = ("search_console", "ga4", "google_ads", "business_profile", "open_seo", "ai_visibility")  # the weekly job's pull order too


def week_sources(ws) -> list[str]:
    """The enabled account sources plus each companion of an enabled one, in the job's pull order."""
    enabled = ws.enabled_sources()
    enabled += [c for c, parent in COMPANIONS.items() if parent in enabled and c not in enabled]
    return [s for s in ORDER if s in enabled] + [s for s in enabled if s not in ORDER]
PULLED = ("ok", "empty")


def _not_available(reason: str, failure_class: str | None) -> dict:
    """A gap. `failure_class` is left out when nothing failed (an `empty` pull of a metrics source)."""
    out = {"status": "not available", "run_id": None, "metrics": {}, "reason": reason}
    if failure_class:
        out["failure_class"] = failure_class
    return out


def _in_week(rec: dict, source: str, period: dict) -> bool:
    return rec["source"] == source and bool(rec.get("period")) and \
        (rec["period"]["start"], rec["period"]["end"]) == (period["start"], period["end"])


def _record_class(rec: dict) -> str | None:
    """The class a failed record carries; one written before records carried a class is classified by its status.
    An ok or empty record has none."""
    if rec["status"] in PULLED:
        return None
    if rec.get("failure_class"):
        return rec["failure_class"]
    return classes.classify("pull", rec["status"], adapter=rec["adapter"]) or "agent_error"


def _missing(source: str, recs: list[dict], period: dict, job_id: str | None = None) -> dict:
    span = f"{period['start']}..{period['end']}"
    week_recs = sorted((r for r in recs if _in_week(r, source, period)), key=lambda r: r["started"])
    if not week_recs:
        return _not_available(f"job {job_id} has no record for {span}" if job_id else f"no record for {span}",
                              "not_run")
    last = week_recs[-1]
    return _not_available(f"no ok record for {span}; latest {last['run_id']}: {last['status']} ({_agent_text(last['error'])})",
                          _record_class(last))


def _entry(ws, source: str, recs: list[dict], period: dict, job_id: str | None = None) -> dict:
    wanted = PULLED if source not in METRICS else ("ok",)  # an empty rank check or location list was still pulled
    mine = sorted((r for r in recs if _in_week(r, source, period) and r["status"] in wanted),
                  key=lambda r: r["started"])
    if not mine:
        return _missing(source, recs, period, job_id)
    if source not in METRICS:
        return _plain_entry(ws, mine[-1])
    if source == "google_ads":
        return _ads_entry(ws, mine)
    return _metrics_entry(ws, source, mine[-1])


SUMMARY_FILES = {"open_seo": "rankings.csv", "business_profile": "locations.csv", "ai_visibility": "summary.csv"}
TOP_3, TOP_10 = 3, 10


def _rank(text) -> float | None:
    """A place on a results list: a positive number, else unranked (blank, 0, or text that is no number)."""
    try:
        v = _num(text)
    except ValueError:
        return None
    return v if v is not None and v > 0 else None


def open_seo_summary(rows: list[dict]) -> dict:
    """Counts, not totals: a rank is a snapshot, so the monthly report must never add weeks of them up."""
    pos = [p for p in (_rank(r.get("position")) for r in rows) if p is not None]
    return {"keywords": len(rows), "ranked": len(pos), "top_3": sum(p <= TOP_3 for p in pos),
            "top_10": sum(p <= TOP_10 for p in pos),
            "in_map_pack": sum(_rank(r.get("map_pack")) is not None for r in rows)}


def business_profile_summary(rows: list[dict]) -> dict:
    states = sorted({r.get("verification") or "unknown" for r in rows})
    return {"locations": len(rows), "verification": "/".join(states) if states else "none"}


BP_PERFORMANCE_FILE = "performance.csv"
BP_PERFORMANCE_CORE = ("views", "views_search", "views_maps", "calls", "directions", "website_clicks")
BP_PERFORMANCE_EXTRA = ("bookings", "messages", "interactions")  # only when the page showed them
NOT_AVAILABLE = "not available"


def business_profile_performance(rows: list[dict]) -> dict:
    """The week's profile figures from performance.csv (metric,value): each core figure, "not available" when the
    page did not show it; bookings, messages and interactions only when it did."""
    found = {r.get("metric"): _tidy(_num(r.get("value"))) for r in rows}
    out = {k: found[k] if found.get(k) is not None else NOT_AVAILABLE for k in BP_PERFORMANCE_CORE}
    out.update({k: found[k] for k in BP_PERFORMANCE_EXTRA if found.get(k) is not None})
    return out


def ai_visibility_summary(rows: list[dict]) -> dict:
    """summary.csv (metric,value) as numbers; a rate with no answers behind it stays None."""
    return {r["metric"]: _tidy(_num(r.get("value"))) for r in rows if r.get("metric")}


SUMMARIES = {"open_seo": open_seo_summary, "business_profile": business_profile_summary,
             "ai_visibility": ai_visibility_summary}
EXTRA_SUMMARIES = {"business_profile": (BP_PERFORMANCE_FILE, business_profile_performance)}


def _sha(path) -> str | None:
    """A run file's sha256, or None past FILE_LIMIT: an agent's sparse giant is refused from its size, not read."""
    return sha256_file(path, cap=FILE_LIMIT)


AGENT_TEXT_MAX = 200
_PATHISH = re.compile(r"(?:[\w~.][\w.~-]*)?/[^\s'\"(),;]+")  # absolute, ~, ./ and relative (fy/data/x)


def _agent_text(text) -> str:
    """A record's free text (error, incomplete reason) as the week file may carry it. record.json is agent-writable,
    so a path in it could name another customer's folder: every path-like token becomes <path>, and the text is
    cut to AGENT_TEXT_MAX characters."""
    return _PATHISH.sub("<path>", str(text))[:AGENT_TEXT_MAX]


def _run_file(ws, rec: dict, *name: str):
    """A path in the record's run folder, or None when it goes through a link or leaves the workspace. An agent can
    plant a link there; it costs that source its week, never the whole assemble (pentest 2026-11-26 F9). The
    refusal's own text names the link's target, so callers give a fixed reason instead."""
    try:
        return ws.path("data", "runs", rec["run_id"], *name)
    except OutsideWorkspace:
        return None


def _checked_rows(ws, rec: dict, name: str) -> list[dict] | None:
    """A run file's rows when it still matches its sha256 in the record; else None."""
    entry = next((f for f in rec["files"] if f["path"] == name), None)
    path = _run_file(ws, rec, name)
    if entry is None or path is None or not path.is_file() or _sha(path) != entry["sha256"]:
        return None
    try:
        return _read(path)
    except (OSError, ValueError, csv.Error):
        return None


def _summary(ws, rec: dict) -> dict:
    """The source's own file, summarised, when it still matches its sha256 in the record; else nothing. A second
    file (Business Profile performance) adds its figures only when it, too, still matches."""
    name = SUMMARY_FILES.get(rec["source"])
    rows = _checked_rows(ws, rec, name) if name else None
    if rows is None:
        return {}
    try:
        out = SUMMARIES[rec["source"]](rows)
        extra = EXTRA_SUMMARIES.get(rec["source"])
        more = _checked_rows(ws, rec, extra[0]) if extra else None
        if more is not None:
            out.update(extra[1](more))
    except (ValueError, KeyError, TypeError):
        return {}
    return {"summary": out}


def _plain_entry(ws, rec: dict) -> dict:
    """An ok record of a source with no metrics file (Business Profile, Open-SEO): nothing to total, but its file is
    summarised, and an incomplete pull says why."""
    out = {"status": "ok", "run_id": rec["run_id"], "complete": bool(rec["complete"]["value"]),
           "identity_shared": bool(rec.get("identity_shared")), "metrics": {}, **_summary(ws, rec)}
    if not out["complete"] and rec["complete"].get("reason"):
        out["complete_reason"] = _agent_text(rec["complete"]["reason"])
    return out


def _metrics_entry(ws, source: str, rec: dict) -> dict:
    name = FILES[source]
    entry = next((f for f in rec["files"] if f["path"] == name), None)
    path = _run_file(ws, rec, name)
    if path is None:
        return _not_available(f"{rec['run_id']}/{name} is a symbolic link or leaves the workspace; run files are "
                              "read only as plain files in their run folder", "agent_error")
    if entry is None or not path.is_file():
        return _not_available(f"{rec['run_id']} has no {name}", "agent_error")
    if _sha(path) != entry["sha256"]:
        return _not_available(f"{rec['run_id']}/{name} no longer matches its sha256 in the record", "agent_error")
    try:
        metrics = METRICS[source](_read(path))
        totals = next((f for f in rec["files"] if f["path"] == GA4_TOTALS), None) if source == "ga4" else None
        if totals is not None:  # an API run: Google's period totals, not the sum of the days
            tpath = _run_file(ws, rec, GA4_TOTALS)
            if tpath is None or not tpath.is_file() or _sha(tpath) != totals["sha256"]:
                return _not_available(f"{rec['run_id']}/{GA4_TOTALS} is missing, not a plain file in its run folder, "
                                      "or no longer matches its sha256 in the record", "agent_error")
            metrics = ga4_totals(_read(path), _read(tpath))
    except (OSError, ValueError, KeyError, TypeError, csv.Error):  # a file swapped after hashing, or a bad export
        return _not_available(f"{rec['run_id']}/{name} could not be read as a {source} export", "agent_error")
    return {"status": "ok", "run_id": rec["run_id"], "file": name, "complete": bool(rec["complete"]["value"]),
            "identity_shared": bool(rec.get("identity_shared")), **metrics}


def _ads_entry(ws, mine: list[dict]) -> dict:
    """The latest run's totals and sheet tables, except when the latest Scripts Sheet run cannot see the account's
    Smart campaign: Ads Scripts return nothing for one (live 2026-11-11: every query, account totals included, gave
    zero while the Ads UI showed the spend), so the totals come from the latest Report Editor run, else none."""
    sheets = [r for r in mine if _ads_tables(ws, r)]
    if sheets and smart_blind_run(ws, sheets[-1]):
        sheet = sheets[-1]
        ui = _report_editor_since(ws, mine, sheet)
        if not ui:
            return _not_available(f"{sheet['run_id']}: the Scripts Sheet has no Smart campaign row while Smart campaign "
                                  "conversion actions are enabled, and Ads Scripts cannot see a Smart campaign's "
                                  "spend; no Report Editor run since then holds the totals", "degraded")
        out = _metrics_entry(ws, "google_ads", ui[-1])
        if out["status"] == "ok":
            out.update(_ads_tables(ws, sheet), tables_run_id=sheet["run_id"])
        return out
    out = _metrics_entry(ws, "google_ads", mine[-1])
    if out["status"] == "ok":
        out.update(_ads_tables(ws, mine[-1]))
    return out


def _report_editor_since(ws, mine: list[dict], sheet: dict) -> list[dict]:
    """Report Editor runs started no earlier than the sheet run: older totals predate the blind spot it found."""
    return [r for r in mine if not _ads_tables(ws, r) and r["started"] >= sheet["started"]]


def blind_sheet_without_totals(ws, period: dict) -> dict | None:
    """The latest ok Scripts Sheet run of this period when it cannot see the Smart campaign and no Report Editor
    run has followed it: the totals the pull still owes. None otherwise."""
    mine = sorted((r for r in record_mod.load_all(ws) if _in_week(r, "google_ads", period) and r["status"] == "ok"),
                  key=lambda r: r["started"])
    sheets = [r for r in mine if _ads_tables(ws, r)]
    if sheets and smart_blind_run(ws, sheets[-1]) and not _report_editor_since(ws, mine, sheets[-1]):
        return sheets[-1]
    return None


def smart_blind_run(ws, rec: dict) -> bool:
    """Whether this Scripts Sheet run has no Smart campaign row while Smart campaign conversion actions are enabled.
    Never for a Google Ads API run: the API reports Smart campaigns, so a missing row is a week without Smart activity."""
    from mseo.ads.tables import read_table
    from mseo.ads.tracking import smart_blind

    if rec.get("adapter") == "api":
        return False

    folder = _run_file(ws, rec)
    if folder is None:
        return False
    actions, campaigns = folder / "conversion_actions.csv", folder / "campaigns.csv"
    if not (actions.is_file() and campaigns.is_file()):
        return False
    try:
        return smart_blind(read_table(actions, "conversion_actions"), read_table(campaigns, "campaigns"))
    except (OSError, ValueError, KeyError, csv.Error):  # an unreadable table is the sheet path's own failure to report
        return False


def _ads_tables(ws, rec: dict) -> dict:
    """The Scripts Sheet tables a Google Ads run holds beyond campaigns.csv, each still matching
    its sha256 in the record: {"tables": {name: {"file", "rows"}}}; nothing for a Report Editor pull."""
    from mseo.adapters import google_ads_sheet

    tables = {}
    for name, file in google_ads_sheet.TABLE_FILES.items():
        entry = next((f for f in rec["files"] if f["path"] == file), None)
        path = _run_file(ws, rec, file)
        if entry is not None and path is not None and path.is_file() and _sha(path) == entry["sha256"]:
            tables[name] = {"file": file, "rows": entry["rows"]}
    return {"tables": tables} if len(tables) > 1 else {}  # campaigns.csv alone is the Report Editor path


def _local_day(stamp, tz: str) -> str:
    """The workspace's calendar day of a UTC time (a datetime or an ISO string)."""
    from zoneinfo import ZoneInfo

    when = stamp if isinstance(stamp, dt.datetime) else dt.datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    return when.astimezone(ZoneInfo(tz)).date().isoformat()


def pulled_today(ws, source: str, period: dict, day: str) -> str | None:
    """The run that already gave `source` a usable week entry from pulls on local `day`, or None: a re-run that day
    skips it. A Scripts Sheet run that cannot see the Smart campaign is not usable until its Report Editor run is."""
    tz = ws.config["timezone"]
    recs = [r for r in record_mod.load_all(ws) if _in_week(r, source, period) and _local_day(r["started"], tz) == day]
    if not recs:
        return None
    entry = _entry(ws, source, recs, period)
    return entry["run_id"] if entry["status"] == "ok" else None


def job_day(job_id: str, tz: str) -> str:
    """The local day a job started, from its id (20261116T143031Z-weekly-5c61)."""
    started = dt.datetime.strptime(job_id[:16], "%Y%m%dT%H%M%SZ").replace(tzinfo=dt.timezone.utc)
    return _local_day(started, tz)


def assemble(ws, week: str, *, now: dt.datetime | None = None, job_id: str | None = None) -> dict:
    """The week file. With `job_id` (a weekly job) only records pulled on that job's local day count, its own and
    those of an earlier job or hand pull that day, so a re-run need only land the sources still missing and the
    report never shows an earlier day's pull; without it (the operator's CLI) the latest record per source does."""
    period = record_mod.week_period(week, ws.config["timezone"])
    recs = record_mod.load_all(ws)
    pulled_on = None
    if job_id is not None:
        pulled_on = job_day(job_id, ws.config["timezone"])
        recs = [r for r in recs if r.get("job_id") == job_id or _local_day(r["started"], ws.config["timezone"]) == pulled_on]
    sources = week_sources(ws)
    out = {"schema_version": SCHEMA_VERSION, "workspace": ws.slug, "week": week, "period": period,
           "assembled": record_mod.utc(now or dt.datetime.now(dt.timezone.utc)), "job_id": job_id,
           "sources": {s: _entry(ws, s, recs, period, job_id) for s in sources}}
    if pulled_on is not None:
        out["pulled_on"] = pulled_on
    record_mod.check_schema("week.v1.json", out)
    write_json_atomic(ws.path("data", "weeks", f"{week}.json"), out)
    return out


def load(ws, week: str) -> dict:
    path = ws.path("data", "weeks", f"{week}.json")
    try:
        out = json.loads(read_regular(path).decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise WeekError(f"{path} could not be read ({exc}); run `mseo week assemble` first") from exc
    record_mod.check_schema("week.v1.json", out)
    return out


def cmd_assemble(args, ctx) -> int:
    ws = ctx.open(args.workspace)
    out = assemble(ws, args.week)
    lines = [f"{s}: {e['status']}" + (f" ({e['run_id']})" if e["run_id"] else f" ({e.get('reason')})")
             for s, e in out["sources"].items()]
    ctx.emit({**out, "messages": lines})
    return 0


def cmd_analyze(args, ctx) -> int:
    from mseo import analyze

    ws = ctx.open(args.workspace)
    out = analyze.run(ws, args.week)
    ctx.emit({**out, "messages": analyze.lines(out)})
    return 1 if analyze.failed(out) else 0


def register(sub, parents) -> None:
    p = sub.add_parser("week", help="The weekly data file")
    wsub = p.add_subparsers(dest="week_command", required=True, parser_class=type(p))
    a = wsub.add_parser("assemble", parents=[parents.workspace, parents.json],
                        help="Write data/weeks/<W>.json from the week's ok run records")
    a.add_argument("--week", required=True, help="ISO week, e.g. 2026-W44")
    a.set_defaults(func=cmd_assemble, command_id="week assemble")
    n = wsub.add_parser("analyze", parents=[parents.workspace, parents.json],
                        help="Run the week's analysis steps (Ads gate, audit, batch, topics, site audit, measure)")
    n.add_argument("--week", required=True, help="ISO week, e.g. 2026-W44")
    n.set_defaults(func=cmd_analyze, command_id="week analyze")
    from mseo import week_report

    week_report.register(wsub, parents)
