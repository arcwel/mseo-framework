"""`mseo report monthly --workspace S --month YYYY-MM [--goal TEXT] [--skeleton] [--json]`: the customer's month report.

Reads only what the month's commands wrote, all of it tolerant of a missing file: the week files touching the month
(and the previous month's for the comparison), each week's check and Ads audit files, the action batches, the content
log, the latest site audit and the month's AI-answers file. Every figure comes from those files: a source with no
week is "not available this month", never 0, and a month-over-month delta appears only when both months have every
week complete for that source.

The text is written for the customer: it leads with what improved, each plan item names the metric it moves, no
internal or tool word appears, and the workspace's content.wording rules are applied (a `never` match becomes its
`always` phrase; one without a replacement is exit 1 naming the line). Written to data/reports/<YYYY-MM>.md.
--skeleton leaves `TODO:` markers where a human sentence belongs; without it a leftover `TODO:` is exit 1.
Exit 0 written, 1 wording or TODO left, 3 no week touches the month or the month is malformed.
"""

from __future__ import annotations

import argparse
import calendar
import datetime as dt
import json
import math
import re
import unicodedata
from pathlib import Path

from mseo.content import wording
from mseo import fsutil
from mseo.fsutil import write_atomic
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_FAIL, EXIT_OK
from mseo.run.record import week_label

MONTH_RE = re.compile(r"^(\d{4})-(\d{2})$")
NOT_AVAILABLE = "not available this month"
BAD_NUMBER = "not a number in the file"  # an agent-writable file held text, an object or inf where a number goes
NO_COMPARISON = "comparison not available"
TODO = "TODO:"
TOP_CHANNELS = 3
SITE_FAILS_SHOWN = 5
# batch/2 item states (design §7): only `applied` is a change made; `proposed` and `approved` are still the plan.
# rejected, expired and the apply end states drifted, invalid, failed and unconfirmed are neither.
OPEN_ITEM_STATES = ("proposed", "approved")
APPLIED_STATE = "applied"
DRAFT_STATES = ("draft", "checked")
PUBLISHED_STATES = ("published",)
ALL_CAMPAIGNS = "*"
SOURCES = ("search_console", "ga4", "google_ads")
GA4_SUMS = ("sessions", "engagedSessions", "keyEvents")
ADS_SUMS = ("cost", "clicks", "conversions", "calls")
ITEM_WORDS = {"negative_keyword": "Blocked the search term '{text}' in {where}",
              "pause_keyword": "Paused the keyword '{text}' in {where}",
              "pause_ad_group": "Paused the ad group {ad_group} in {campaign}",
              "budget": "Changed the daily budget of {campaign} from {before} to {after}",
              "ad_schedule": "Stopped showing ads during hour {hour}",
              "conversion_setting": "Changed how '{name}' counts leads: {change}"}
LABELS = {"search_console": {"clicks": "Clicks from Google Search", "impressions": "Times the site appeared in results",
                             "ctr": "Click-through rate", "position": "Average position"},
          "ga4": {"sessions": "Visits", "engagedSessions": "Engaged visits",
                  "keyEvents": "Key actions (calls, forms, directions)"},
          "google_ads": {"cost": "Spend", "clicks": "Clicks", "impressions": "Impressions", "conversions": "Conversions",
                         "calls": "Calls", "cost_per_conversion": "Cost per conversion"},
          "business_profile": {"calls": "Calls from the profile", "directions": "Direction requests",
                               "website_clicks": "Website clicks from the profile", "views": "Profile views",
                               "views_search": "Profile views from Google Search",
                               "views_maps": "Profile views from Google Maps", "bookings": "Bookings from the profile",
                               "messages": "Messages from the profile",
                               "interactions": "Profile interactions (calls, directions, clicks and more)"},
          "ai_visibility": {"mention_rate": "AI answers that name the business",
                            "citation_rate": "AI answers that cite the website", "answers": "AI answers checked"}}
PLAN_WORDS = {"negative_keyword": "Block the search term '{text}' in {where}",
              "pause_keyword": "Pause the keyword '{text}' in {where}",
              "pause_ad_group": "Pause the ad group {ad_group} in {campaign}",
              "budget": "Change the daily budget of {campaign} from {before} to {after}",
              "ad_schedule": "Stop showing ads during hour {hour}",
              "conversion_setting": "Change how '{name}' counts leads: {change}"}


class ReportError(Exception):
    """The month cannot be reported. Maps to exit 3."""


# ---------------------------------------------------------------- values printed inside operator commands

# The watchdog email and the week report print command lines for the operator to paste. Every value in one that came
# from a file an agent can write must fullmatch its rule here first (security review 2026-11-26, High 1): ASCII
# classes only, so no quote, separator, `$(...)`, backtick, brace, newline or look-alike digit gets through. A value
# that fails is not printed as a command; the caller prints damaged_line() instead.
PRINTED = {
    "batch": re.compile(r"[0-9]{8}T[0-9]{6}Z-[a-z0-9-]+-[0-9a-f]{4}"),  # mseo/ads/batch.py BATCH_ID
    "change": re.compile(r"[0-9]{8}T[0-9]{6}Z-[a-z0-9-]+-[0-9a-f]{4}-[0-9]+-[0-9]+"),  # mseo/ads/mutate.py CHANGE_ID
    "job": re.compile(r"[0-9]{8}T[0-9]{6}Z-(?:weekly|monthly|test)-[0-9a-f]{4}"),  # run/outcome.py KIND_IN_ID
    "workspace": re.compile(r"[a-z][a-z0-9-]{1,30}"),  # workspace.SLUG_RE
    "slug": re.compile(r"[a-z0-9][a-z0-9-]{1,80}"),  # content/recipes.py SLUG_RE: an article's slug
    "items": re.compile(r"[0-9]{1,6}(?:-[0-9]{1,6})?(?:,[0-9]{1,6}(?:-[0-9]{1,6})?)*"),  # 1,3-5
}
SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]")
NAME_CHARS = 120


def printable(kind: str, value) -> bool:
    """Whether `value` may appear inside a printed command as a `kind` (a key of PRINTED)."""
    return isinstance(value, str) and PRINTED[kind].fullmatch(value) is not None


def item_number(item) -> str | None:
    """An item's number as command text, or None when the file holds anything but a positive whole number."""
    n = item.get("n") if isinstance(item, dict) else None
    return str(n) if isinstance(n, int) and not isinstance(n, bool) and n > 0 else None


def file_label(name) -> str:
    """A file name safe to print in a warning line: anything outside [A-Za-z0-9._-] becomes '?'."""
    return SAFE_NAME.sub("?", str(name or "unnamed"))[:NAME_CHARS]


def damaged_line(name, what: str = "its batch id") -> str:
    """The plain warning printed instead of a command whose value failed its rule."""
    return (f"damaged file {file_label(name)}: {what} is not one mseo writes, so no command is printed for it; "
            "look at the file before acting on it")


# The re-auth commands mseo itself prints (api_pull.relogin_hint: google_api.relogin and each adapter's RELOGIN, with
# FILE and ID left as placeholders). A job_detail.relogin is printed only when it is exactly one of these for this
# workspace: no other flag, no second --workspace (argparse keeps the last one) (re-audit 2026-11-26, finding 2).
RELOGIN_FORMS = ("mseo auth google --workspace {slug}",
                 "mseo auth google-ads --workspace {slug}",
                 "mseo auth google-ads --workspace {slug} --client-file FILE --customer-id ID",
                 "mseo auth google-business --workspace {slug}")


def printed_relogin(value, slug: str) -> str | None:
    """A re-auth command read from a file (an outcome's job_detail.relogin), or None. Accepts one of RELOGIN_FORMS for
    this workspace, bare or in a "run `...`" wrapper, and nothing else."""
    if not isinstance(value, str) or not printable("workspace", slug):
        return None
    text = value.strip()
    if text.startswith("run `") and text.endswith("`"):
        text = text[len("run `"):-1]
    return text if text in {form.format(slug=slug) for form in RELOGIN_FORMS} else None


FALLBACK_REASON = re.compile(r"[a-z][a-z_]{1,30}")  # run.v2.json fallback_reason: api_disabled | quota


def fallback_words(rec) -> str | None:
    """'via browser (quota)' for a run record that is a browser fallback pull (`failure_class: fallback_used` with a
    `fallback_reason`, design section 3), else None. The digest and the week report name every fallback."""
    if not isinstance(rec, dict) or rec.get("failure_class") != "fallback_used":
        return None
    reason = rec.get("fallback_reason")
    via = rec.get("adapter") if rec.get("adapter") in ("browser", "export") else "browser"
    return f"via {via} ({reason if printable_reason(reason) else 'reason not recorded'})"


def printable_reason(value) -> bool:
    return isinstance(value, str) and FALLBACK_REASON.fullmatch(value) is not None


def run_record(ws, run_id) -> dict | None:
    """The run record a week entry names (data/runs/<run_id>/record.json), or None when it is gone or damaged."""
    if not isinstance(run_id, str) or not run_id or "/" in run_id or run_id.startswith("."):
        return None
    return _json(ws.path("data", "runs", run_id, "record.json"))


# ---------------------------------------------------------------- file and Google text in a printed line

ONE_LINE_CHARS = 300
# control (ESC, BEL, NUL, C1), format (bidi overrides, zero width), separators, and Cs: a lone UTF-16 surrogate, which
# JSON may carry ("\ud800") and UTF-8 cannot encode, so one in a batch file stopped the watchdog's summary (audit
# 2026-12-06, watchdog.py:lone-surrogate-aborts-pass). A whole pair is one character of another category and is kept.
DROPPED = ("Cc", "Cf", "Cs", "Zl", "Zp")


def one_line(value, limit: int | None = ONE_LINE_CHARS) -> str:
    """THE sanitizer for text from a file or from Google placed in a printed line (the week report, the month report,
    the watchdog email and digest): no Cc, Cf, Cs, Zl or Zp character, every whitespace run one space, at most `limit`
    characters (None: no cap). A newline in the text can then never start a line of its own, so it cannot forge a
    command for the operator to paste (re-audit 2026-11-26, findings 1 and 4). "" for None."""
    if value is None:
        return ""
    kept = "".join(" " if c.isspace() else "" if unicodedata.category(c) in DROPPED else c for c in str(value))
    flat = " ".join(kept.split())
    return flat if limit is None else flat[:limit]


def printed_block(text) -> str:
    """A whole printed page read back from a file (the week report emailed by the job): each line through one_line
    (no cap), its leading indent kept."""
    out = []
    for line in str(text or "").split("\n"):
        indent = len(line) - len(line.lstrip(" "))
        out.append(" " * indent + one_line(line, limit=None))
    return "\n".join(out)


def printed_text(value) -> str | None:
    """File text placed inside a fix sentence (detail, newest): one_line, no backticks (a fix quotes its command in
    them). None for nothing."""
    if value is None:
        return None
    return one_line(str(value).replace("`", "'")) or None


# ---------------------------------------------------------------- dates

def month_period(month: str) -> tuple[dt.date, dt.date]:
    m = MONTH_RE.fullmatch(month or "")
    if not m or not 1 <= int(m.group(2)) <= 12:
        raise ReportError(f"--month must be YYYY-MM, got {month!r}")
    year, num = int(m.group(1)), int(m.group(2))
    return dt.date(year, num, 1), dt.date(year, num, calendar.monthrange(year, num)[1])


def month_arg(value: str) -> str:
    """argparse `type` for a --month flag: the value, when it names a calendar month."""
    try:
        month_period(value)
    except ReportError:
        raise argparse.ArgumentTypeError(f"--month must be YYYY-MM, got {value!r}") from None
    return value


def previous_month(month: str) -> str:
    first, _ = month_period(month)
    last_of_prev = first - dt.timedelta(days=1)
    return last_of_prev.strftime("%Y-%m")


def weeks_of_month(month: str) -> list[str]:
    """Every ISO week with at least one day in the month, in order."""
    first, last = month_period(month)
    out: list[str] = []
    day = first
    while day <= last:
        label = week_label(day)
        if label not in out:
            out.append(label)
        day += dt.timedelta(days=1)
    return out


def month_name(month: str) -> str:
    first, _ = month_period(month)
    return f"{calendar.month_name[first.month]} {first.year}"


# ---------------------------------------------------------------- readers (all tolerant)

FILE_LIMIT = fsutil.FILE_LIMIT


def read_file(path: Path, *, limit: int = FILE_LIMIT) -> bytes:
    """The bytes of a regular file in a workspace, through fsutil.read_regular with `limit` as its size cap: a FIFO,
    a device, a directory or a link raises OSError at once instead of blocking the reader (pentest 2026-11-26 F2: the
    watchdog scans every workspace in turn), and a file over `limit` raises fsutil.TooLarge."""
    return fsutil.read_regular(Path(path), cap=limit)


def read_text(path: Path, **kw) -> str:
    return read_file(path, **kw).decode("utf-8")


def load_json(path: Path):
    """read_file, then JSON: OSError for a file that is not regular, ValueError for one that is not JSON."""
    return json.loads(read_text(path))


def _json(path: Path):
    try:
        data = load_json(path)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def load_weeks(ws, month: str) -> dict[str, dict | None]:
    """{week: file or None} for every week touching the month."""
    folder = ws.path("data", "weeks")
    return {w: _json(folder / f"{w}.json") for w in weeks_of_month(month)}


WEEK_FILE = re.compile(r"\d{4}-W\d{2}\.json")


def first_week(ws) -> str | None:
    """The earliest week with a week file: when the workspace's data starts."""
    folder = ws.path("data", "weeks")
    try:
        names = sorted(p.name for p in folder.iterdir() if WEEK_FILE.fullmatch(p.name)) if folder.is_dir() else []
    except OSError:  # unreadable: no start known, so nothing is skipped and nothing goes quiet
        return None
    return names[0].removesuffix(".json") if names else None


def source_starts(ws) -> dict[str, str]:
    """Each source's first week with an ok entry in a week file: before it, the source was not yet tracked."""
    folder = ws.path("data", "weeks")
    try:
        names = sorted(p.name for p in folder.iterdir() if WEEK_FILE.fullmatch(p.name)) if folder.is_dir() else []
    except OSError:
        return {}
    starts: dict[str, str] = {}
    for name in names:
        data = _json(folder / name)
        for source, entry in ((data or {}).get("sources") or {}).items() if isinstance(data, dict) else ():
            if isinstance(entry, dict) and entry.get("status") == "ok":
                starts.setdefault(source, name.removesuffix(".json"))
    return starts


def before_start(ws, month: str) -> bool:
    """True when the month began before the workspace's first week file, so it can never be complete: no monthly
    draft is made for it and the watchdog does not report one. No week file at all is not a start (still failed)."""
    first = first_week(ws)
    return first is not None and weeks_of_month(month)[0] < first


def _entries(weeks: dict[str, dict | None], source: str) -> dict[str, dict | None]:
    out = {}
    for w, data in weeks.items():
        e = ((data or {}).get("sources") or {}).get(source)
        out[w] = e if isinstance(e, dict) and e.get("status") == "ok" and isinstance(e.get("metrics"), dict) else None
    return out


def real(v) -> bool:
    """A finite int or float (never a bool): the only value a figure from a file may be added, compared or printed as."""
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _total(vals) -> float | int | str | None:
    """The sum of the values that are there: None when none is, BAD_NUMBER when any is not a number."""
    vals = [v for v in vals if v is not None]
    if not vals:
        return None
    if not all(real(v) for v in vals):
        return BAD_NUMBER
    total = sum(vals)
    if not math.isfinite(total):
        return BAD_NUMBER
    return int(total) if float(total).is_integer() else round(total, 6)


def _ratio(a, b, digits: int) -> float | str | None:
    """a / b rounded; None when either is missing or b is 0, BAD_NUMBER when either is not a number."""
    if a is None or b is None:
        return None
    if not (real(a) and real(b)):
        return BAD_NUMBER
    return round(a / b, digits) if b else None


def _sum(entries: list[dict], key: str, *, nested: str = "metrics") -> float | int | str | None:
    return _total(e[nested].get(key) for e in entries if isinstance(e.get(nested), dict))


def _coverage(weeks: dict[str, dict | None], source: str) -> dict:
    entries = _entries(weeks, source)
    ok = [e for e in entries.values() if e]
    complete = [w for w, e in entries.items() if e and e.get("complete")]
    return {"weeks": len(weeks), "weeks_ok": len(ok), "weeks_complete": len(complete),
            "complete": bool(weeks) and len(complete) == len(weeks),
            "missing_weeks": [w for w, e in entries.items() if not e],
            "incomplete_weeks": [w for w, e in entries.items() if e and not e.get("complete")], "entries": ok}


def search_totals(weeks: dict[str, dict | None]) -> dict | None:
    cov = _coverage(weeks, "search_console")
    if not cov["entries"]:
        return None
    clicks, impressions = _sum(cov["entries"], "clicks"), _sum(cov["entries"], "impressions")
    pairs = [(e["metrics"].get("position") or 0, e["metrics"].get("impressions") or 0) for e in cov["entries"]]
    weighted = _total(p * i for p, i in pairs) if all(real(p) and real(i) for p, i in pairs) else BAD_NUMBER
    out = {"clicks": clicks, "impressions": impressions, "ctr": _ratio(clicks, impressions, 6),
           "position": _ratio(weighted, impressions, 2) if impressions else None}
    return {**out, **{k: v for k, v in cov.items() if k != "entries"}}


def visits_totals(weeks: dict[str, dict | None]) -> dict | None:
    cov = _coverage(weeks, "ga4")
    if not cov["entries"]:
        return None
    seen: dict[str, list] = {}
    for e in cov["entries"]:
        by_channel = e.get("by_channel") if isinstance(e.get("by_channel"), dict) else {}
        for name, m in by_channel.items():
            seen.setdefault(str(name), []).append(m.get("sessions") if isinstance(m, dict) else BAD_NUMBER)
    channels = {name: _total(vals) for name, vals in seen.items()}
    top = sorted(channels.items(), key=lambda kv: (-(kv[1] if real(kv[1]) else 0), kv[0]))[:TOP_CHANNELS]
    out = {k: _sum(cov["entries"], k) for k in GA4_SUMS}
    out["top_channels"] = [{"channel": c, "sessions": s} for c, s in top]
    return {**out, **{k: v for k, v in cov.items() if k != "entries"}}


def ads_totals(weeks: dict[str, dict | None]) -> dict | None:
    cov = _coverage(weeks, "google_ads")
    if not cov["entries"]:
        return None
    out = {k: _sum(cov["entries"], k) for k in ADS_SUMS}
    out["cost_per_conversion"] = _ratio(out.get("cost"), out.get("conversions"), 2)
    return {**out, **{k: v for k, v in cov.items() if k != "entries"}}


def _in_month(date: str | None, month: str) -> bool:
    return bool(date) and str(date)[:7] == month


def batches(ws) -> list[dict]:
    folder = ws.path("data", "batches")
    out = []
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        b = _json(path)
        if b and isinstance(b.get("items"), list):
            out.append({**b, "_file": path.name})  # named in a damaged-file warning; never part of a command
    return out


def _batch_in_month(b: dict, month: str, weeks: list[str]) -> bool:
    return _in_month(b.get("created"), month) or b.get("week") in weeks


def applied_items(ws, month: str, weeks: list[str]) -> list[dict]:
    """Items applied in the month: by applied_at when the item carries it (a date in batch/1, the UTC time apply
    confirmed it in batch/2), else by the batch's created date or week."""
    out = []
    for b in batches(ws):
        for i in b["items"]:
            if not isinstance(i, dict) or i.get("status") != APPLIED_STATE:
                continue
            when = i.get("applied_at")
            if (_in_month(when, month) if when else _batch_in_month(b, month, weeks)):
                out.append(i)
    return out


def same_ask(item: dict) -> str:
    """What an item asks for, whatever batch holds it: its type, target and metric. The `campaigns` a '*' target
    expanded to is left out: a later pull may see more campaigns, and the ask is still all of them."""
    target = {k: v for k, v in (item.get("target") or {}).items() if k != "campaigns"}
    return json.dumps([item.get("type"), target, item.get("expected_metric")], sort_keys=True)


def open_items(ws) -> list[dict]:
    """Items still to decide or apply, each ask once: the newest batch that holds an ask speaks for it, so a weekly
    batch that proposes the same terms again (or decided them) does not count them twice."""
    seen: set[str] = set()
    kept = []
    for b in sorted(batches(ws), key=lambda b: str(b.get("batch_id")), reverse=True):
        items = [i for i in b["items"] if isinstance(i, dict)]
        kept.append([i for i in items if i.get("status") in OPEN_ITEM_STATES and same_ask(i) not in seen])
        seen |= {same_ask(i) for i in items}
    return [i for items in reversed(kept) for i in items]


def content_log(ws) -> dict:
    return _json(ws.file("content_log")) or {}


def published(log: dict, month: str) -> dict:
    arts = [a for a in log.get("articles", []) if a.get("status") in PUBLISHED_STATES and _in_month(a.get("date"), month)]
    posts = [g for g in log.get("gbp", []) if g.get("status") in PUBLISHED_STATES and _in_month(g.get("date"), month)]
    return {"articles": arts, "posts": posts}


def drafts(log: dict) -> dict:
    return {"articles": [a for a in log.get("articles", []) if a.get("status") in DRAFT_STATES],
            "posts": [g for g in log.get("gbp", []) if g.get("status") in ("draft", "scheduled")]}


SHARED_STATES = ("shared",)  # sent to the customer; waiting on their go-ahead
SCHEDULED_STATES = ("scheduled",)


def awaiting(log: dict) -> list[dict]:
    """Articles and posts sent to the customer and waiting on their go-ahead."""
    return [e for kind in ("articles", "gbp") for e in log.get(kind, [])
            if isinstance(e, dict) and e.get("status") in SHARED_STATES]


def scheduled(log: dict, today: dt.date) -> list[dict]:
    """Articles and posts scheduled for today or later, soonest first."""
    out = []
    for kind in ("articles", "gbp"):
        for e in log.get(kind, []):
            if not isinstance(e, dict) or e.get("status") not in SCHEDULED_STATES:
                continue
            try:
                day = dt.date.fromisoformat(str(e.get("date"))[:10])
            except ValueError:
                continue
            if day >= today:
                out.append((day, e))
    return [e for _, e in sorted(out, key=lambda p: p[0])]


def site_audit(ws) -> dict | None:
    folder = ws.path("data", "audits")
    files = sorted(folder.glob("*-site.json")) if folder.is_dir() else []
    audit = _json(files[-1]) if files else None
    if not audit:
        return None
    rows = audit.get("findings") if isinstance(audit.get("findings"), list) else audit.get("checks") or []
    fails = [r for r in rows if isinstance(r, dict) and (r.get("level") or r.get("status")) == "fail"]
    row = lambda r: {"check": _plain(str(r.get("check") or r.get("name") or "check")),  # noqa: E731
                     "url": one_line(r.get("url") or r.get("page") or ""), "detail": one_line(r.get("detail") or ""),
                     "level": one_line(r.get("level") or r.get("status") or "")}
    pages = audit.get("pages") if isinstance(audit.get("pages"), list) else []
    return {"date": one_line(audit.get("date") or files[-1].stem.replace("-site", "")), "fails": len(fails),
            "checks": [{k: v for k, v in row(r).items() if k != "level"} for r in fails],
            "site": one_line(audit.get("site") or ""), "pages": len(pages),
            "findings": [row(r) for r in rows if isinstance(r, dict)]}


def weekly_ai_answers(weeks: dict[str, dict | None]) -> dict | None:
    """The month's weekly AI checks (the ai_visibility source) added up: answers, names and site citations."""
    summaries = [e.get("summary") for e in _entries(weeks, "ai_visibility").values()
                 if e and isinstance(e.get("summary"), dict) and e["summary"].get("answers")]
    if not summaries:
        return None
    answers = _total(s["answers"] for s in summaries)
    mentions = _total(s.get("mentions") or 0 for s in summaries)
    citations = _total(s.get("citations") or 0 for s in summaries)
    return {"answers": answers, "checks": len(summaries), "mentioned_name_share": _ratio(mentions, answers, 4),
            "cited_site_share": _ratio(citations, answers, 4), "cited_profile_share": None}


AI_ANSWERS_FILE = "answers.csv"
AI_ANSWERED = "answered"


def ai_questions(ws, month: str) -> list[dict]:
    """Each question the month's weekly AI checks asked, from each run's answers.csv while it still matches its sha256
    in the run record: {prompt, answers, named, rivals}, answered answers only, the most often named first. A run whose
    file is gone or changed adds nothing."""
    from mseo import week as week_mod
    from mseo.run import record as record_mod

    tally: dict[str, dict] = {}
    for entry in _entries(load_weeks(ws, month), "ai_visibility").values():
        run_id = (entry or {}).get("run_id")
        if run_record(ws, run_id) is None:  # also refuses a run id that is no plain folder name
            continue
        try:  # a valid mseo.run/2 record of this workspace only: record.json is agent-writable
            rec = record_mod.load(ws.path("data", "runs", run_id, record_mod.RECORD_FILE), ws=ws)
        except (OSError, ValueError):
            continue
        if rec["status"] != "ok" or rec["source"] != "ai_visibility" or rec["run_id"] != run_id:
            continue
        rows = week_mod._checked_rows(ws, rec, AI_ANSWERS_FILE) or []
        for r in rows:
            prompt = one_line(r.get("prompt") or "")
            if not prompt or (r.get("answer_status") or "") != AI_ANSWERED:
                continue
            q = tally.setdefault(prompt, {"prompt": prompt, "answers": 0, "named": 0, "rivals": set()})
            q["answers"] += 1
            q["named"] += str(r.get("mentioned")).strip().lower() in ("true", "1", "yes")
            q["rivals"] |= {one_line(x) for x in str(r.get("competitors") or "").split(";") if x.strip()}
    out = [{**q, "rivals": sorted(q["rivals"])} for q in tally.values()]
    return sorted(out, key=lambda q: (-q["named"], -q["answers"], q["prompt"]))


def ai_answers(ws, month: str) -> dict | None:
    """The weekly AI checks of the month when there are any, else the monthly check file (mseo ai-visibility run)."""
    weekly = weekly_ai_answers(load_weeks(ws, month))
    if weekly is not None:
        return weekly
    data = _json(ws.path("data", "ai-visibility", f"{month}.json"))
    overall = ((data or {}).get("scores") or {}).get("overall") if data else None
    if not isinstance(overall, dict):
        return None
    return {"answers": overall.get("answers"), "cited_site_share": overall.get("cited_site_share"),
            "cited_profile_share": overall.get("cited_profile_share"), "mentioned_name_share": overall.get("mentioned_name_share")}


def week_checks(ws, weeks: list[str]) -> dict:
    """How many of the month's weeks had their figures confirmed against Google's own pages."""
    folder = ws.path("data", "weeks")
    status = {w: ((_json(folder / f"{w}.shadow.json") or {}).get("status")) for w in weeks}
    return {"confirmed": [w for w, s in status.items() if s == "pass"], "differed": [w for w, s in status.items() if s == "fail"],
            "unchecked": [w for w, s in status.items() if s not in ("pass", "fail")]}


def ads_account_checks(ws, weeks: list[str]) -> list[str]:
    """Failing Ads account checks from the latest week that has an audit file, in plain words."""
    folder = ws.path("data", "weeks")
    for w in reversed(weeks):
        audit = _json(folder / f"{w}.ads-audit.json")
        if audit and isinstance(audit.get("checks"), list):
            return sorted({_plain(str(c.get("name") or "")) for c in audit["checks"] if isinstance(c, dict) and c.get("status") == "fail"})
    return []


# ---------------------------------------------------------------- wording

def _plain(key: str) -> str:
    """A key or check name from a file in words: one_line, with `_` and `-` as spaces."""
    return one_line(str(key).replace("_", " ").replace("-", " "))


def _n(v, decimals: int | None = None) -> str:
    """A figure in words: 'not available' for none, BAD_NUMBER for anything a file held that is not a number."""
    if v is None:
        return "not available"
    if isinstance(v, bool):
        return str(v)
    if not real(v):
        return BAD_NUMBER
    if decimals is not None:
        return f"{v:,.{decimals}f}"
    if isinstance(v, float) and not v.is_integer():
        return f"{v:,.2f}"
    return f"{int(v):,}"


def _pct(v) -> str:
    if v is None:
        return "not available"
    return f"{v:.1%}" if real(v) else BAD_NUMBER


def _delta(now, before, *, lower_is_better: bool = False, decimals: int | None = None, period: str = "last month",
           absolute: bool = False, unit: str = "") -> str:
    """' (last month 80, +25%, better)'. `absolute` adds the signed difference ('+20, '); `unit` prefixes each amount."""
    if not (real(now) and real(before)):
        return ""
    was = f"{period} {unit}{_n(before, decimals)}"
    if before == 0:
        return f" ({was})"
    change = (now - before) / abs(before)
    if round(change, 2) == 0:
        return f" ({was}, unchanged)"
    better = change < 0 if lower_is_better else change > 0
    diff = f"{'+' if now > before else '-'}{unit}{_n(abs(now - before), decimals)}, " if absolute else ""
    return f" ({was}, {diff}{change:+.0%}, {'better' if better else 'worse'})"


def _improvements(cur: dict | None, prev: dict | None, keys: list[tuple[str, str, bool]]) -> list[str]:
    """Plain sentences for every metric that got better, when both months are complete for the source."""
    if not cur or not prev or not cur.get("complete") or not prev.get("complete"):
        return []
    out = []
    for key, label, lower in keys:
        a, b = cur.get(key), prev.get(key)
        if not (real(a) and real(b)) or a == b:
            continue
        if (a < b) if lower else (a > b):
            out.append(f"{label} {'fell' if a < b else 'rose'} from {_n(b)} to {_n(a)}")
    return out


def _where(t: dict) -> str:
    campaign = t.get("campaign")
    campaign = "all campaigns" if campaign == ALL_CAMPAIGNS else campaign
    return " / ".join(one_line(p) for p in (campaign, t.get("ad_group")) if p) or "the account"


def conversion_change_words(after) -> str:
    """A conversion_setting's after state in words: 'secondary, no longer counted as a lead', 'one lead per click',
    'calls of at least 60 seconds'."""
    if not isinstance(after, dict):
        return ""
    out = []
    if after.get("primary") is False:
        out.append("secondary, no longer counted as a lead")
    elif after.get("primary") is True:
        out.append("counted as a lead")
    if after.get("counting_type") == "ONE_PER_CLICK":
        out.append("one lead per click")
    elif after.get("counting_type") == "MANY_PER_CLICK":
        out.append("every conversion after a click")
    if isinstance(after.get("call_seconds"), int) and not isinstance(after.get("call_seconds"), bool):
        out.append(f"calls of at least {after['call_seconds']} seconds")
    return ", ".join(out)


def item_fields(item: dict) -> dict:
    """Every field ITEM_WORDS and PLAN_WORDS use, for the operator's report and the customer's."""
    t = item.get("target") or {}
    before, after = item.get("before") or {}, item.get("after") or {}
    return {"text": one_line(t.get("text")), "where": _where(t), "campaign": _where({"campaign": t.get("campaign")}),
            "ad_group": one_line(t.get("ad_group")), "hour": one_line(t.get("hour")),
            "name": one_line(t.get("name")), "change": conversion_change_words(after),
            "before": _n(before.get("budget")) if isinstance(before, dict) else "",
            "after": _n(after.get("budget")) if isinstance(after, dict) else ""}


def item_words(item: dict, *, plan: bool = False) -> str:
    template = (PLAN_WORDS if plan else ITEM_WORDS).get(item.get("type") or "")
    text = template.format(**item_fields(item)) if template else \
        f"{_plain(str(item.get('type') or 'change')).capitalize()} on {_where(item.get('target') or {})}"
    metric = one_line(item.get("expected_metric"))
    line = text + (f"; metric: {metric}" if metric else "")
    if not plan:
        line += measured_words(item.get("measured"))
    return line


def measured_words(m) -> str:
    """'; measured: cost 40.00 -> 31.50, conversions 3 -> 4 over 4 week(s) after' from an item's measured block."""
    if not isinstance(m, dict) or not isinstance(m.get("before"), dict) or not isinstance(m.get("after"), dict):
        return ""
    if not m.get("weeks_after"):
        return "; measured: not enough weeks after the change yet"
    money = lambda k, v: _n(v, 2) if k == "cost" and v is not None else _n(v)  # noqa: E731
    pairs = [f"{_plain(k)} {money(k, m['before'].get(k))} -> {money(k, v)}" for k, v in m["after"].items() if isinstance(v, (int, float))]
    tail = "" if m.get("status") == "complete" else " so far"
    return f"; measured: {', '.join(pairs)} over the {_n(m.get('weeks_after'))} week(s) after{tail}"


def apply_wording(text: str, rules: list[tuple[str, str]]) -> tuple[str, list[tuple[int, str, str]]]:
    """Replace every banned phrase that has a house phrase; return the text and what still remains."""
    for pat, fix in rules:
        if fix != wording.NO_REPLACEMENT:
            try:
                text = re.sub(pat, fix, text, flags=re.I)
            except re.error:
                continue
    return text, wording.check(text, rules)


# ---------------------------------------------------------------- sections

def _todo(line: str, skeleton: bool) -> str:
    return f"{TODO} {line}" if skeleton else line


def summary_section(r: dict, *, skeleton: bool) -> list[str]:
    improved = r["improved"]
    changed = []
    if r["ads_changes"]:
        changed.append(f"{len(r['ads_changes'])} change(s) to the ads account")
    if r["content"]["articles"]:
        changed.append(f"{len(r['content']['articles'])} article(s) published")
    if r["content"]["posts"]:
        changed.append(f"{len(r['content']['posts'])} Business Profile post(s) published")
    if improved:
        first = "What improved: " + "; ".join(improved[:3]) + "."
    elif r["comparable"]:
        first = "What improved: no figure beat last month; the plan below says what changes."
    else:
        first = "What improved: a comparison with last month is not available yet; this report sets the baseline."
    out = ["## Summary", ""]
    if r.get("goal"):
        out.append(f"Goal: {one_line(r['goal'], limit=None)}")
        out.append("")
    second = "What we changed: " + ("; ".join(changed) if changed else "no change was applied this month") + "."
    third = "What is next: " + (f"{len(r['plan'])} item(s) in the plan below" if r["plan"] else "nothing is waiting on a decision") + "."
    out += [f"- {_todo(first, skeleton)}", f"- {_todo(second, skeleton)}", f"- {_todo(third, skeleton)}"]
    return out


def search_section(cur: dict | None, prev: dict | None) -> list[str]:
    out = ["## Search", ""]
    if not cur:
        return out + [f"Google Search results: {NOT_AVAILABLE}."]
    cmp_ok = bool(prev) and cur["complete"] and prev["complete"]
    p = prev if cmp_ok else {}
    label = LABELS["search_console"]
    out += [f"- {label['clicks']}: {_n(cur['clicks'])}{_delta(cur['clicks'], p.get('clicks'))}",
            f"- {label['impressions']}: {_n(cur['impressions'])}{_delta(cur['impressions'], p.get('impressions'))}",
            f"- {label['ctr']}: {_pct(cur['ctr'])}" + (f" (last month {_pct(p['ctr'])})" if cmp_ok and p.get("ctr") is not None else ""),
            f"- {label['position']}: {_n(cur['position'], 1)}{_delta(cur['position'], p.get('position'), lower_is_better=True, decimals=1)}"]
    if not cmp_ok:
        out.append(f"- Month over month: {NO_COMPARISON}")
    if not cur["complete"]:
        out.append(f"- Figures cover {cur['weeks_complete']} complete week(s) of {cur['weeks']}")
    return out


def visits_section(cur: dict | None, prev: dict | None) -> list[str]:
    out = ["## Website visits", ""]
    if not cur:
        return out + [f"Google Analytics: {NOT_AVAILABLE}."]
    cmp_ok = bool(prev) and cur["complete"] and prev["complete"]
    p = prev if cmp_ok else {}
    out += [f"- {LABELS['ga4'][k]}: {_n(cur[k])}{_delta(cur[k], p.get(k))}" for k in GA4_SUMS]
    if cur["top_channels"]:
        out.append("- Where visits came from: " + ", ".join(f"{one_line(c['channel'])} {_n(c['sessions'])}"
                                                          for c in cur["top_channels"]))
    if not cmp_ok:
        out.append(f"- Month over month: {NO_COMPARISON}")
    if not cur["complete"]:
        out.append(f"- Figures cover {cur['weeks_complete']} complete week(s) of {cur['weeks']}")
    return out


def ads_section(cur: dict | None, prev: dict | None, changes: list[dict], account_checks: list[str]) -> list[str]:
    out = ["## Ads", ""]
    if not cur:
        out.append(f"Google Ads figures: {NOT_AVAILABLE}.")
    else:
        cmp_ok = bool(prev) and cur["complete"] and prev["complete"]
        p = prev if cmp_ok else {}
        label = LABELS["google_ads"]
        out += [f"- {label['cost']}: {_n(cur['cost'], 2)}{_delta(cur['cost'], p.get('cost'), lower_is_better=True, decimals=2)}",
                f"- {label['clicks']}: {_n(cur['clicks'])}{_delta(cur['clicks'], p.get('clicks'))}",
                f"- {label['conversions']}: {_n(cur['conversions'])}{_delta(cur['conversions'], p.get('conversions'))}"]
        if cur.get("calls") is not None:
            out.append(f"- {label['calls']}: {_n(cur['calls'])}{_delta(cur['calls'], p.get('calls'))}")
        out.append(f"- {label['cost_per_conversion']}: {_n(cur['cost_per_conversion'], 2)}"
                   f"{_delta(cur['cost_per_conversion'], p.get('cost_per_conversion'), lower_is_better=True, decimals=2)}")
        if not cmp_ok:
            out.append(f"- Month over month: {NO_COMPARISON}")
        if not cur["complete"]:
            out.append(f"- Figures cover {cur['weeks_complete']} complete week(s) of {cur['weeks']}")
    out += ["", "Changes applied this month:"] + ([f"- {item_words(i)}" for i in changes] or ["- none"])
    if account_checks:
        out += ["", "Account checks that need attention: " + ", ".join(account_checks)]
    return out


def content_section(pub: dict) -> list[str]:
    out = ["## Content", ""]
    for a in pub["articles"]:
        m = a.get("measured_28d") if isinstance(a.get("measured_28d"), dict) else None
        measured = (f"; {_n(m.get('clicks'))} clicks from Google Search in the first 28 days"
                    + ("" if m.get("status") == "complete" else f" (so far, {_n(m.get('weeks_counted'))} week(s) counted)")) if m else ""
        out.append(f"- Article: {one_line(a.get('title') or a.get('slug'))} ({one_line(a.get('date'))}) "
                   f"{one_line(a.get('url')) or 'live address not recorded'}{measured}")
    for g in pub["posts"]:
        out.append(f"- Business Profile post: {one_line(g.get('headline'))} ({one_line(g.get('date'))})"
                   + (f" {one_line(g['url'])}" if one_line(g.get("url")) else ""))
    if not pub["articles"] and not pub["posts"]:
        out.append("No article or Business Profile post was published this month.")
    return out


def site_section(site: dict | None) -> list[str]:
    out = ["## Site health", ""]
    if site is None:
        return out + [f"Website check: {NOT_AVAILABLE}."]
    if not site["fails"]:
        return out + [f"Website check on {site['date']}: every check passed."]
    out.append(f"Website check on {site['date']}: {site['fails']} check(s) need a fix.")
    out += [f"- {c['check']}: {c['detail']}" + (f" ({c['url']})" if c["url"] else "") for c in site["checks"][:SITE_FAILS_SHOWN]]
    return out


def ai_section(ai: dict | None, prev: dict | None = None) -> list[str]:
    out = ["## AI answers", ""]
    if ai is None:
        return out + [f"Share of AI answers citing the website or the Business Profile: {NOT_AVAILABLE}."]
    if ai.get("checks"):  # the weekly OpenSEO checks: no Business Profile citation figure
        line = (f"Of {_n(ai['answers'])} AI answers checked across {_n(ai['checks'])} weekly check(s), "
                f"{_pct(ai['mentioned_name_share'])} mentioned the business by name and {_pct(ai['cited_site_share'])} "
                "cited the website.")
        out.append(line)
        if prev and prev.get("checks") and real(ai["mentioned_name_share"]) and real(prev["mentioned_name_share"]):
            pts = (ai["mentioned_name_share"] - prev["mentioned_name_share"]) * 100
            change = "unchanged" if round(pts, 1) == 0 else f"{pts:+.1f} points"
            out.append(f"Named in {_pct(prev['mentioned_name_share'])} of answers last month ({change}).")
        return out
    return out + [f"Of {_n(ai['answers'])} AI answers checked, {_pct(ai['cited_site_share'])} cited the website, "
                  f"{_pct(ai['cited_profile_share'])} cited the Business Profile and {_pct(ai['mentioned_name_share'])} mentioned the business by name."]


def plan_items(open_ads: list[dict], draft: dict, site: dict | None) -> list[str]:
    items = [item_words(i, plan=True) for i in open_ads]
    items += [f"Approve the article '{one_line(a.get('title') or a.get('slug'))}'; metric: clicks from Google Search to "
              "a new page" for a in draft["articles"]]
    items += [f"Approve the Business Profile post '{one_line(g.get('headline'))}' for {one_line(g.get('date'))}; metric: "
              "profile views and calls" for g in draft["posts"]]
    if site and site["fails"]:
        items += [f"Fix the website check '{c['check']}'" + (f" on {c['url']}" if c["url"] else "") + "; metric: pages Google can index and rank"
                  for c in site["checks"][:SITE_FAILS_SHOWN]]
    return items


def plan_section(items: list[str], goal: str | None, *, skeleton: bool) -> list[str]:
    out = ["## Next month plan", ""]
    if goal:
        out.append(f"Every item below works toward: {one_line(goal, limit=None)}.")
    if skeleton:
        out.append(f"{TODO} one paragraph on the month ahead")
    out += [f"{i}. {line}" for i, line in enumerate(items, 1)] or ["Nothing is waiting on a decision."]
    return out


def notes_section(notes: list[str]) -> list[str]:
    return ["## Notes", ""] + ([f"- {n}" for n in notes] or ["- Every source had a complete month."])


PLAIN_SOURCES = {"business_profile": "Google Business Profile", "open_seo": "Search rankings"}  # no monthly figures


def _plain_notes(weeks: dict[str, dict | None]) -> list[str]:
    """Business Profile and rankings: "not available this month" when no week has them, else the weeks without."""
    out = []
    for source, label in PLAIN_SOURCES.items():
        if not any(source in ((data or {}).get("sources") or {}) for data in weeks.values()):
            continue  # not a source of this workspace
        entries = _entries(weeks, source)
        missing = [w for w, e in entries.items() if not e]
        if len(missing) == len(entries):
            out.append(f"{label}: {NOT_AVAILABLE}")
        elif missing:
            out.append(f"{label}: not available for week(s) " + ", ".join(missing))
    return out


def _notes(cur: dict, prev: dict, prev_month: str, checks: dict, site, ai, weeks: dict[str, dict | None]) -> list[str]:
    labels = {"search": "Google Search", "visits": "Google Analytics", "ads": "Google Ads"}
    out = []
    for key, label in labels.items():
        c = cur.get(key)
        if c is None:
            out.append(f"{label}: no figures for the month")
            continue
        if c["missing_weeks"] or c["incomplete_weeks"]:
            parts = []
            if c["missing_weeks"]:
                parts.append("no figures for week(s) " + ", ".join(c["missing_weeks"]))
            if c["incomplete_weeks"]:
                parts.append("week(s) " + ", ".join(c["incomplete_weeks"]) + " still within Google's reporting delay")
            out.append(f"{label}: " + "; ".join(parts))
        p = prev.get(key)
        if p is None or not p["complete"]:
            out.append(f"{label}: {month_name(prev_month)} is not complete, so no month-over-month comparison")
    out += _plain_notes(weeks)
    if checks["confirmed"]:
        out.append(f"Figures for {len(checks['confirmed'])} week(s) were confirmed against Google's own pages")
    if checks["differed"]:
        out.append("Figures for week(s) " + ", ".join(checks["differed"]) + " differed from Google's pages and were reviewed by hand")
    if site is None:
        out.append("No website check ran this month")
    if ai is None:
        out.append("No AI-answers check ran this month")
    out.append("Monthly figures are totals of the weeks that touch the month, so a week shared with a neighbouring month counts in both")
    return out


# ---------------------------------------------------------------- build

def build(ws, month: str, *, goal: str | None = None, skeleton: bool = False) -> dict:
    """The structured numbers plus the markdown under "report". Raises ReportError when no week touches the month."""
    weeks = load_weeks(ws, month)
    if not any(weeks.values()):
        raise ReportError(f"no week file touches {month} under data/weeks; run `mseo week assemble` for its weeks first")
    prev_month = previous_month(month)
    prev_weeks = load_weeks(ws, prev_month)
    cur = {"search": search_totals(weeks), "visits": visits_totals(weeks), "ads": ads_totals(weeks)}
    prev = {"search": search_totals(prev_weeks), "visits": visits_totals(prev_weeks), "ads": ads_totals(prev_weeks)}
    week_list = list(weeks)
    log = content_log(ws)
    pub, draft = published(log, month), drafts(log)
    site, ai = site_audit(ws), ai_answers(ws, month)
    changes, open_ads = applied_items(ws, month, week_list), open_items(ws)
    improved = (_improvements(cur["search"], prev["search"], [("clicks", "Clicks from Google Search", False), ("position", "Average position", True)])
                + _improvements(cur["visits"], prev["visits"], [("sessions", "Website visits", False), ("keyEvents", "Key actions", False)])
                + _improvements(cur["ads"], prev["ads"], [("conversions", "Ads conversions", False), ("calls", "Calls from ads", False),
                                                         ("cost_per_conversion", "Cost per conversion", True)]))
    comparable = any(cur[k] and prev[k] and cur[k]["complete"] and prev[k]["complete"] for k in cur)
    plan = plan_items(open_ads, draft, site)
    checks = week_checks(ws, week_list)
    notes = _notes(cur, prev, prev_month, checks, site, ai, weeks)
    r = {"status": "ok", "month": month, "previous_month": prev_month, "goal": goal, "weeks": week_list,
         "search": _with_prev(cur["search"], prev["search"]), "visits": _with_prev(cur["visits"], prev["visits"]),
         "ads": _with_prev(cur["ads"], prev["ads"]), "ads_changes": changes, "content": pub, "drafts": draft, "site": site,
         "ai": ai, "improved": improved, "comparable": comparable, "plan": plan, "notes": notes}
    lines = [f"# {one_line(ws.config['business']['name'])}: {month_name(month)}", ""]
    lines += summary_section(r, skeleton=skeleton) + [""]
    lines += search_section(cur["search"], prev["search"]) + [""]
    lines += visits_section(cur["visits"], prev["visits"]) + [""]
    lines += ads_section(cur["ads"], prev["ads"], changes, ads_account_checks(ws, week_list)) + [""]
    lines += content_section(pub) + [""]
    lines += site_section(site) + [""]
    lines += ai_section(ai, ai_answers(ws, prev_month)) + [""]
    lines += plan_section(plan, goal, skeleton=skeleton) + [""]
    lines += notes_section(notes)
    text, remaining = apply_wording("\n".join(lines) + "\n", wording.rules(ws))
    r["report"], r["wording_problems"] = text, [{"line": l, "found": h, "use": f} for l, h, f in remaining]
    return r


def _with_prev(cur: dict | None, prev: dict | None) -> dict | None:
    if cur is None:
        return None
    return {**cur, "previous": prev}


def write(ws, month: str, text: str) -> Path:
    out = ws.path("data", "reports", f"{month}.md")
    write_atomic(out, text)
    return out


def cmd_monthly(args, ctx) -> int:
    ws = ctx.open(args.workspace)
    try:
        r = build(ws, args.month, goal=args.goal, skeleton=args.skeleton)
    except ReportError as exc:
        ctx.emit({"status": "error", "messages": [f"error: {exc}"]})
        return EXIT_COULD_NOT_RUN
    problems = [f"line {p['line']}: '{p['found']}' is banned wording; use {p['use']}" for p in r["wording_problems"]]
    if not args.skeleton:
        problems += [f"line {n}: fill the notes ({line.strip()})" for n, line in enumerate(r["report"].splitlines(), 1) if TODO in line]
    if problems:
        ctx.emit({**{k: v for k, v in r.items() if k != "report"}, "status": "fail", "problems": problems,
                  "messages": problems + [f"{len(problems)} problem(s); nothing written"]})
        return EXIT_FAIL
    path = write(ws, args.month, r["report"])
    ctx.emit({**r, "path": str(path), "messages": r["report"].splitlines() + [f"written: {path}"]})
    return EXIT_OK


def register(sub, parents) -> None:
    p = sub.add_parser("report", help="Reports for the customer")
    rsub = p.add_subparsers(dest="report_command", required=True, parser_class=type(p))
    m = rsub.add_parser("monthly", parents=[parents.workspace, parents.json],
                        help="Write data/reports/<YYYY-MM>.md: search, visits, ads, content, site health, AI answers, next month plan")
    m.add_argument("--month", required=True, help="Calendar month, e.g. 2026-10")
    m.add_argument("--goal", help="The customer's goal; the plan is written toward it")
    m.add_argument("--skeleton", action="store_true", help="Leave TODO: markers where a human sentence belongs")
    m.set_defaults(func=cmd_monthly, command_id="report monthly")
