"""`mseo week report --workspace S --week W`: the weekly markdown the operator reads.

Reads only what the week's commands wrote: data/weeks/<W>.json (source status first; a gap is "not available",
never zero) and the previous ISO week's file for the comparison, <W>.shadow.json, <W>.tracking.json,
<W>.ads-audit.json, <W>.topics.json, this week's data/batches/*.json, the content log (drafts awaiting approval,
measured pieces), the latest data/audits/*-site.json, and the source runs' queries.csv, pages.csv and rankings.csv
for the detail tables when they are still there.

It opens with a three-line headline (the biggest moves since last week), then this week's actions as a numbered plan,
each with the command that does it (a batch item: approve or reject, then apply; an item apply ended drifted,
invalid, failed or unconfirmed says so with why; one proposed from Sheet data says to re-propose); an analysis whose file is missing is named once on a "Not analysed" line. Then
each figure with its change from last week, the detail tables, and the per-source sections. It ends with "Missing
this week": each source week.json marks not available, its failure class and the fix (`run.classes.fix_text`).
Writes data/weeks/<W>.report.md and prints it.

A source the browser fallback pulled reads "ok, via browser (<reason>)" in the Sources table; the Action batches
section lists each rejected item with the reason from its approval record. Every printed command carries only
values that pass `report.PRINTED` (batch ids, item numbers, article slugs, re-auth commands); a value that fails gets
a damaged-file warning instead (security review 2026-11-26, High 1). Every other value from a file or from Google
goes through `report.one_line`, so no newline, control or bidi character in it can start a line of its own (re-audit
2026-11-26, finding 1).
"""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import io
import re
from pathlib import Path

from mseo import report as month_report
from mseo import todo
from mseo import week as week_mod
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_OK
from mseo.fsutil import write_atomic
from mseo.run import classes
from mseo.run import record as record_mod

_line = month_report.one_line  # every file or Google value placed in a report line goes through it (re-audit finding 1)


def _json(path: Path):
    try:
        return month_report.load_json(path)
    except (OSError, ValueError):
        return None


def _load_week(ws, week: str) -> dict:
    """week.load through report.read_file: a FIFO or a link at the week file is refused, never waited on."""
    path = ws.path("data", "weeks", f"{week}.json")
    try:
        out = month_report.load_json(path)
    except (OSError, ValueError) as exc:
        raise week_mod.WeekError(f"{path} could not be read ({exc}); run `mseo week assemble` first") from exc
    if not isinstance(out, dict):
        raise week_mod.WeekError(f"{path} is not a week file; run `mseo week assemble` first")
    record_mod.check_schema("week.v1.json", out)
    return out


def _csv_rows(path: Path) -> list[dict]:
    return list(csv.DictReader(io.StringIO(month_report.read_text(path), newline="")))


def _fmt(v) -> str:
    if v is None:
        return "not available"
    if isinstance(v, float) and not month_report.real(v):
        return month_report.BAD_NUMBER
    if isinstance(v, float):
        return f"{v:,.4f}".rstrip("0").rstrip(".") if abs(v) < 1 else f"{v:,.2f}"
    return f"{v:,}" if isinstance(v, int) else _line(v)


def previous_week(week: str) -> str:
    """The ISO week before `week` (2027-W01 -> 2026-W53)."""
    return record_mod.week_label(record_mod.week_monday(week) - dt.timedelta(days=7))


# ---------------------------------------------------------------- this week vs last week

GROUPS = (("search_console", "Google Search"), ("ga4", "Website visits"), ("google_ads", "Google Ads"),
          ("business_profile", "Google Business Profile"), ("ai_visibility", "AI answers"))
KINDS = {("search_console", "ctr"): "pct", ("search_console", "position"): "position",
         ("ai_visibility", "mention_rate"): "pct", ("ai_visibility", "citation_rate"): "pct",
         ("google_ads", "cost"): "money", ("google_ads", "cost_per_conversion"): "money"}
LOWER_IS_BETTER = {("search_console", "position"), ("google_ads", "cost"), ("google_ads", "cost_per_conversion")}
DECIMALS = {"money": 2, "position": 1}
SUMMARY_FIGURES = {"business_profile": (week_mod.BP_PERFORMANCE_CORE, week_mod.BP_PERFORMANCE_EXTRA),
                   "ai_visibility": (("mention_rate", "citation_rate", "answers"), ())}
NONE_LABEL = {"business_profile": "Profile performance", "ai_visibility": "AI answers"}
ENGINE_NAMES = {"chatgpt": "ChatGPT", "gemini": "Gemini", "google_ai_overview": "Google AI Overviews",
                "google_ai_mode": "Google AI Mode", "perplexity": "Perplexity", "claude": "Claude"}


def _engine_line(entry: dict) -> list[str]:
    """'By engine: ChatGPT 1 of 2 named, ...' from the week's per-engine answers and mentions."""
    summary = entry.get("summary") if isinstance(entry.get("summary"), dict) else {}
    parts = []
    for key, n in summary.items():
        if key.startswith("answers_") and month_report.real(n) and n:
            engine = key.removeprefix("answers_")
            named = summary.get(f"mentions_{engine}") or 0
            parts.append(f"{ENGINE_NAMES.get(engine) or _line(engine)} {month_report._n(named)} of {month_report._n(n)} named")
    return [f"- By engine: {', '.join(parts)}"] if parts else []


def _summary_values(source: str, entry: dict) -> dict:
    """A summarised source's figures: each core figure it carries (None when "not available"), and each extra one
    that is a number. Empty when the week has none (the pull could not read them)."""
    core, extra = SUMMARY_FIGURES[source]
    summary = entry.get("summary") if isinstance(entry.get("summary"), dict) else {}

    def number(v):
        return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    out = {k: number(summary[k]) for k in core if k in summary}
    out.update({k: summary[k] for k in extra if number(summary.get(k)) is not None})
    return out


def _values(entry, source: str | None = None) -> dict | None:
    """An ok source's metrics, plus cost per conversion for Ads; a summarised source's figures; None for a gap."""
    if not isinstance(entry, dict) or entry.get("status") != "ok" or not isinstance(entry.get("metrics"), dict):
        return None
    if source in SUMMARY_FIGURES:
        return _summary_values(source, entry)
    out = dict(entry["metrics"])
    if "cost" in out:
        out["cost_per_conversion"] = month_report._ratio(out.get("cost"), out.get("conversions"), 2)
    return out


def _shown(v, kind: str | None) -> str:
    if kind == "pct":
        return month_report._pct(v)
    if kind == "money":
        return month_report._n(v) if v is None or not month_report.real(v) else f"${month_report._n(v, 2)}"
    return month_report._n(v, DECIMALS.get(kind))


def _points(now, before, period: str = "last week") -> str:
    """A rate's change in percentage points: ' (last week 2.0%, +1.0 points, better)'."""
    if not (month_report.real(now) and month_report.real(before)):
        return ""
    pts = (now - before) * 100
    if round(pts, 1) == 0:
        return f" ({period} {month_report._pct(before)}, unchanged)"
    return f" ({period} {month_report._pct(before)}, {pts:+.1f} points, {'better' if pts > 0 else 'worse'})"


def _change(source: str, key: str, now, before, period: str = "last week") -> str:
    kind = KINDS.get((source, key))
    if kind == "pct":
        return _points(now, before, period)
    return month_report._delta(now, before, lower_is_better=(source, key) in LOWER_IS_BETTER, decimals=DECIMALS.get(kind),
                               period=period, absolute=True, unit="$" if kind == "money" else "")


def _metric_lines(source: str, cur: dict, before: dict | None, period: str = "last week") -> list[str]:
    out = []
    for key, label in month_report.LABELS[source].items():
        if key in cur:
            prior = (before or {}).get(key)
            change = _change(source, key, cur[key], prior, period)
            out.append(f"- {label}: {_shown(cur[key], KINDS.get((source, key)))}{change}")
    return out


def _summary_lines(source: str, entry: dict, cur: dict, before: dict | None) -> list[str]:
    """Business Profile's figures with their change, or one line naming why the week has none. Its `complete` flag
    is false only when the figures are missing, so it never means "Google is still adding"."""
    if all(v is None for v in cur.values()):
        why = entry.get("complete_reason")
        return [f"- {NONE_LABEL[source]}: not available" + (f" ({_line(why)})" if _line(why) else "")]
    lines = _metric_lines(source, cur, before)
    return lines + (_engine_line(entry) if source == "ai_visibility" else [])


def compare_section(data: dict, prev: dict | None, prev_label: str) -> list[str]:
    """Each headline figure with its change from last week; a gap last week leaves this week's figure alone."""
    out = ["## This week vs last week", ""]
    if prev is None:
        out += [f"comparison not available: no week file for {prev_label}", ""]
    for source, group in GROUPS:
        entry = (data.get("sources") or {}).get(source)
        cur = _values(entry, source)
        if cur is None:
            continue
        before = _values(((prev or {}).get("sources") or {}).get(source), source)
        if source in SUMMARY_FIGURES:
            out += [f"### {group}", ""] + _summary_lines(source, entry, cur, before) + [""]
            continue
        out += [f"### {group}", ""] + _metric_lines(source, cur, before)
        if prev is not None and before is None:
            out.append(f"- {group} last week: not available")
        if not entry.get("complete"):
            out.append("- Not final yet: Google is still adding to this week's figures")
        out.append("")
    return out[:-1] if out[-1] == "" else out


# ---------------------------------------------------------------- last 4 weeks vs the 4 before

SPAN = 4
SPAN_PERIOD = "prior 4 weeks"
SPAN_TOTALS = (("search_console", "Google Search", month_report.search_totals),
               ("ga4", "Website visits", month_report.visits_totals),
               ("google_ads", "Google Ads", month_report.ads_totals))


def weeks_before(week: str, count: int) -> list[str]:
    """`count` ISO weeks ending with `week`, oldest first."""
    out = [week]
    while len(out) < count:
        out.insert(0, previous_week(out[0]))
    return out


def _span_figures(totals: dict | None, source: str) -> dict | None:
    """The labelled figures of a 4-week total, or None when any of its weeks has no ok data for the source."""
    if not totals or totals.get("missing_weeks"):
        return None
    return {k: totals.get(k) for k in month_report.LABELS[source] if k in totals}


def span_section(ws, week: str) -> list[str]:
    """The last four weeks' totals with their change from the four weeks before. A window with a week missing for a
    source is never summed: its figures would read as a drop."""
    recent = weeks_before(week, SPAN)
    prior = weeks_before(previous_week(recent[0]), SPAN)
    folder = ws.path("data", "weeks")
    load = {w: _json(folder / f"{w}.json") for w in prior + recent}
    out = ["## Last 4 weeks vs the 4 before", "",
           f"{recent[0]} to {recent[-1]} vs {prior[0]} to {prior[-1]}", ""]
    shown = False
    for source, group, total in SPAN_TOTALS:
        now_t = total({w: load[w] for w in recent})
        before_t = total({w: load[w] for w in prior})
        cur = _span_figures(now_t, source)
        if cur is None:
            continue
        shown = True
        before = _span_figures(before_t, source)
        out += [f"### {group}", ""] + _metric_lines(source, cur, before, SPAN_PERIOD)
        if before is None:
            gaps = (before_t or {}).get("missing_weeks") or prior
            out.append(f"- Prior 4 weeks: not available (no data for {', '.join(gaps)})")
        if now_t.get("incomplete_weeks"):
            out.append("- Not final yet: Google is still adding to " + ", ".join(now_t["incomplete_weeks"]))
        out.append("")
    if not shown:
        out += [f"not available yet: needs a week file for each of {recent[0]} to {recent[-1]}", ""]
    return out[:-1] if out[-1] == "" else out


# ---------------------------------------------------------------- headline

HEADLINE_BULLETS = 3
HEADLINE_NAMES = {("google_ads", "clicks"): "Ad clicks", ("google_ads", "impressions"): "Ad impressions"}
SOURCE_NAMES = {"search_console": "Google Search", "ga4": "Google Analytics", "google_ads": "Google Ads",
                **month_report.PLAIN_SOURCES}


def _move(source: str, key: str, now, before) -> tuple[float, str] | None:
    """(size, sentence) for one figure that changed since last week; None when it did not or cannot be compared."""
    if not (month_report.real(now) and month_report.real(before)) or before == 0 or now == before:
        return None
    kind = KINDS.get((source, key))
    rel = (now - before) / abs(before)
    lower = (source, key) in LOWER_IS_BETTER
    better = (rel < 0) if lower else (rel > 0)
    step = f"{(now - before) * 100:+.1f} points" if kind == "pct" else f"{rel:+.0%}"
    name = HEADLINE_NAMES.get((source, key)) or month_report.LABELS[source][key]
    return (round(abs(rel), 4), f"{name} {'rose' if now > before else 'fell'} from {_shown(before, kind)} to "
                                f"{_shown(now, kind)} ({step}), {'better' if better else 'worse'}")


def biggest_moves(data: dict, prev: dict | None) -> list[str]:
    moves = []
    for source, _ in GROUPS:
        entry, last = (data.get("sources") or {}).get(source), ((prev or {}).get("sources") or {}).get(source)
        cur, before = _values(entry, source), _values(last, source)
        if cur is None or before is None:
            continue
        final = bool(entry.get("complete")) and bool(last.get("complete"))
        moves += [(m[0], m[1] if final else f"{m[1]} (not final yet)")
                  for k in month_report.LABELS[source] if k in cur and (m := _move(source, k, cur[k], before.get(k)))]
    moves.sort(key=lambda m: -m[0])  # stable: a tie keeps the report's own order
    return [sentence for _, sentence in moves[:HEADLINE_BULLETS]]


def headline_section(data: dict, prev: dict | None, prev_label: str, actions: int) -> list[str]:
    """Three bullets: the biggest moves since last week, topped up with what to do and what is missing."""
    bullets = biggest_moves(data, prev)
    if prev is None:
        bullets.insert(0, f"No comparison yet: there is no week file for {prev_label}, so this week sets the baseline")
    elif not bullets:
        bullets.append("No figure moved since last week")
    gaps = [SOURCE_NAMES.get(s) or _line(s) for s, e in (data.get("sources") or {}).items() if e.get("status") != "ok"]
    extra = [f"{actions} action(s) in the plan below" if actions else "Nothing in the plan below needs doing this week",
             ("Not available this week: " + ", ".join(gaps)) if gaps else "Every source was pulled this week"]
    bullets += extra[:max(0, HEADLINE_BULLETS - len(bullets))]
    return ["## Headline", ""] + [f"- {b}" for b in bullets[:HEADLINE_BULLETS]]


# ---------------------------------------------------------------- this week's actions

SITE_ACTIONS = 5


def _tracking_actions(tracking: dict, cmd: str) -> list[str]:
    return [f"Fix the conversion tracking check '{month_report._plain(str(c.get('name')))}': {_line(c.get('detail'))}; "
            f"re-check with: mseo ads tracking {cmd}" for c in tracking.get("checks", []) if c.get("status") == "fail"]


def _audit_actions(audit: dict, cmd: str) -> list[str]:
    out = []
    for status, verb in (("fail", "Fix"), ("warn", "Review")):
        out += [f"{verb} the Ads account check '{month_report._plain(str(c.get('name')))}': {_line(c.get('detail'))} "
                f"({len(c.get('evidence') or [])} evidence rows); see them with: mseo ads audit {cmd}"
                for c in audit.get("checks", []) if c.get("status") == status]
    return out


# Changes of one kind are one action, however many there are: how many of what, then each in a few words. {each} is
# one entry per item; the term kinds are listed by where they apply instead (_terms_words).
TERMS = {"negative_keyword": "Block {count} search terms", "pause_keyword": "Pause {count} keywords"}
GROUPED = {"pause_ad_group": ("Pause {count} ad groups: {each}", "{ad_group} in {campaign}"),
           "budget": ("Change {count} daily budgets: {each}", "{campaign} from {before} to {after}"),
           "ad_schedule": ("Stop showing ads in {count} hours of the day: {each}", "hour {hour}"),
           "conversion_setting": ("Change how {count} conversions count leads: {each}", "'{name}' ({change})")}
ENDED_WORDS = {"drifted": "already changed in the account", "invalid": "refused, so not proposed again",
               "failed": "failed", "unconfirmed": "sent but not confirmed: check the account"}


def _terms_words(head: str, items: list[dict]) -> str:
    """"Block 3 search terms in Campaign A: 'free', 'diy', 'jobs'", or each place with its own terms."""
    by_place: dict[str, list[str]] = {}
    for i in items:
        t = i.get("target") or {}
        by_place.setdefault(month_report._where(t), []).append(f"'{_line(t.get('text'))}'")
    head = head.format(count=len(items))
    if len(by_place) == 1:
        [(place, terms)] = by_place.items()
        return f"{head} in {place}: {', '.join(terms)}"
    return f"{head}: " + ", and ".join(f"{', '.join(terms)} in {place}" for place, terms in by_place.items())


def _group_words(kind, items: list[dict]) -> str:
    """One action's words: a single item as it always read, several of a kind as one sentence. A metric is printed
    when the items share it; each item's own figures are in the batch."""
    if len(items) == 1:
        return month_report.item_words(items[0], plan=True)
    if kind in TERMS:
        words = _terms_words(TERMS[kind], items)
    else:
        template, each = GROUPED[kind]
        words = template.format(count=len(items), each=", ".join(each.format(**month_report.item_fields(i)) for i in items))
    metrics = {_line(i.get("expected_metric")) for i in items}
    metric = metrics.pop() if len(metrics) == 1 else ""
    return words + (f"; metric: {metric}" if metric else "")


API_TYPES = ("negative_keyword", "pause_keyword", "pause_ad_group", "budget", "conversion_setting", "undo")  # what `actions apply` changes
END_STATES = ("drifted", "invalid", "failed", "unconfirmed")  # apply ended the item somewhere other than applied
BATCH_SCHEMA = "mseo.batch/2"  # the only batches a decision is taken on (mseo/ads/batch.py)
SHEET_NOTE = "proposed from Sheet data; re-propose after an API pull"
SEEDS_NOTE = "a seed negative: apply first checks every campaign for it, and one that has it already ends the item drifted"
OWN_NOTES = (SHEET_NOTE, f"{SEEDS_NOTE}; {SHEET_NOTE}")  # every note mseo/ads/batch.py writes on a sheet-only item


def _sheet_only(item: dict) -> bool:
    """A change apply would make, proposed without resource names (batch/2 `appliable: false`): nothing to approve."""
    return item.get("appliable") is False and item.get("type") in API_TYPES


BY_HAND = "make this change by hand in Google Ads"


def _applies(item: dict) -> bool:
    """Whether `actions apply` makes this change; the others are written recommendations."""
    return item.get("type") in API_TYPES and item.get("appliable") is not False


def _own_note(item: dict, file) -> str:
    """Why a sheet-only item cannot be applied: its note when mseo wrote it, SHEET_NOTE when it has none. Any other
    note is the batch file's own text (the file is agent-writable), and an action line never ends with file text: the
    HTML email reads the end of the line as the command to paste (security audit 2026-12-06, coverage N1)."""
    note = item.get("note")
    if note in (None, ""):
        return SHEET_NOTE
    return note if note in OWN_NOTES else month_report.damaged_line(file, "an item's note")


def _approve_or_reject(where: str, items: str) -> str:
    return (f"approve with: mseo actions approve {where} --items {items} --by NAME, or reject with: "
            f"mseo actions reject {where} --items {items} --reason TEXT --by NAME")


_same = month_report.same_ask


def _not_repeated(batches: list[dict]) -> list[list[dict]]:
    """Each batch's items, less the ones a newer batch asks for again: a rerun proposes the same terms, and a change
    that did not apply is old news once it is proposed (or decided) again."""
    newer: set[str] = set()
    kept = []
    for b in sorted(batches, key=lambda b: str(b.get("batch_id")), reverse=True):
        items = [i for i in b["items"] if isinstance(i, dict)]
        kept.append((b, [i for i in items if not (i.get("status") in ("proposed", *END_STATES) and _same(i) in newer)]))
        newer |= {_same(i) for i in items}
    order = {id(b): n for n, b in enumerate(batches)}
    return [items for _, items in sorted(kept, key=lambda k: order[id(k[0])])]


def _where_flags(ws, b: dict) -> str | None:
    """'--workspace S --batch ID' for a batch whose id is in its own shape (report.PRINTED), else None: the file is
    agent-writable and the line is pasted into a shell (security review 2026-11-26, High 1)."""
    batch_id = b.get("batch_id")
    if not (month_report.printable("batch", batch_id) and month_report.printable("workspace", ws.slug)):
        return None
    return f"--workspace {ws.slug} --batch {batch_id}"


def _numbered(items: list[dict]) -> str:
    return ",".join(n for n in (month_report.item_number(i) for i in items) if n)


def batch_key(batch_id: str, kind) -> str:
    """The decision one kind of change in one batch asks for, as mseo/todo.py files it."""
    return f"{batch_id}:{kind if kind in (*month_report.PLAN_WORDS, *API_TYPES) else 'other'}"


def _kind(item: dict):
    """What groups an item with others: its type when the report has words for several, else the item alone."""
    return item.get("type") if item.get("type") in (*TERMS, *GROUPED) else id(item)


def _ended(items: list[dict]) -> str:
    """Changes of one kind that apply did not make, as one action: how many ended each way, and which."""
    if len(items) == 1:
        [i] = items
        detail = f" ({_line(i['detail'])})" if _line(i.get("detail")) else ""
        then = ("it was refused, so the same change is not proposed again" if i["status"] == "invalid" else
                "the next weekly run proposes it again if its rule still fires")
        return f"{month_report.item_words(i, plan=True)}; apply ended it {i['status']}{detail}: check the account; {then}"
    return f"{_group_words(items[0]['type'], items)}; not applied: {_ended_counts(items)}"


def _ended_counts(items: list[dict]) -> str:
    counts = {s: sum(1 for i in items if i["status"] == s) for s in END_STATES}
    return ", ".join(f"{n} {ENDED_WORDS[s]}" for s, n in counts.items() if n)


def _decide(b: dict, where: str, items: list[dict], links: dict) -> str:
    """How to decide these items: the to-do that holds the commands when there is one, else the commands."""
    link = links.get(batch_key(b["batch_id"], items[0].get("type")))
    approved = items[0].get("status") == "approved"
    if approved and not _applies(items[0]):
        return f"approved: {BY_HAND}"
    if link:
        return f"{'approved, apply it' if approved else 'decide'} from your to-do list: {link}"
    if approved:
        return f"approved, apply with: mseo actions apply {where}"
    nums = _numbered(items)
    return _approve_or_reject(where, nums) if nums else month_report.damaged_line(b.get("_file"), "its item number")


def _batch_actions(ws, batches: list[dict], links: dict | None = None) -> list[str]:
    """One action per kind of change: everything of a kind a batch proposes, then what of that kind did not apply."""
    links = links or {}
    out, open_groups, ended = [], {}, {}
    for b, items in zip(batches, _not_repeated(batches), strict=True):
        where = _where_flags(ws, b)
        if where is None:
            if any(isinstance(i, dict) and i.get("status") in ("proposed", "approved", *END_STATES) for i in items):
                out.append(month_report.damaged_line(b.get("_file")))
            continue
        for i in items:
            if i.get("status") == "proposed" and _sheet_only(i):
                note = _own_note(i, b.get("_file"))
                key = (b["batch_id"], _kind(i), SHEET_NOTE if note in OWN_NOTES else note)
            elif i.get("status") in ("proposed", "approved"):
                key = (b["batch_id"], _kind(i), i["status"])
            elif i.get("status") in END_STATES:
                ended.setdefault(_kind(i), []).append(i)
                continue
            else:
                continue
            open_groups.setdefault(key, (b, where, []))[2].append(i)
    for (_, kind, state), (b, where, items) in open_groups.items():
        words = _group_words(kind, items)
        old = ended.pop(kind, None)
        if old:
            words += f"; {len(old)} more of this kind not applied earlier: {_ended_counts(old)}"
        if items[0]["status"] == "proposed" and _sheet_only(items[0]):
            notes = {_own_note(i, b.get("_file")) for i in items}
            out.append(f"{words}; not appliable: {notes.pop() if len(notes) == 1 else state}")
        else:
            out.append(f"{words}; {_decide(b, where, items, links)}")
    return out + [_ended(items) for items in ended.values()]


def _batch_asks(ws) -> list[todo.Ask]:
    """A to-do for each kind of change some batch still waits on, with the commands that decide it. The commands come
    first, so a long list of items can never push them past the to-do's size limit."""
    batches = month_report.batches(ws)
    out = {}
    for b, items in zip(batches, _not_repeated(batches), strict=True):
        if b.get("schema_version") != BATCH_SCHEMA:
            continue  # an older batch is history: approve, reject and apply refuse it
        where = _where_flags(ws, b)
        waiting = [i for i in items if month_report.item_number(i) and not _sheet_only(i)
                   and (i.get("status") == "proposed" or (i.get("status") == "approved" and _applies(i)))]
        if where is None:
            continue
        groups: dict[str, list[dict]] = {}
        for i in waiting:
            groups.setdefault(batch_key(b["batch_id"], i.get("type")), []).append(i)
        for key, group in groups.items():
            kind = group[0].get("type")
            words = (_group_words(kind, group) if len(group) == 1 or kind in (*TERMS, *GROUPED)
                     else f"{len(group)} changes to the Ads account")
            if kind in TERMS:  # strangers type search terms: the title, which other tools may read, only counts them
                words = TERMS[kind].format(count=len(group))
                words = words.removesuffix("s") if len(group) == 1 else words
            proposed = [i for i in group if i["status"] == "proposed"]
            commands = [f"Approve: mseo actions approve {where} --items {_numbered(proposed)} --by NAME",
                        f"Reject: mseo actions reject {where} --items {_numbered(proposed)} --reason TEXT --by NAME"] \
                if proposed else []
            notes = ["Run in Terminal. Closing this to-do changes nothing in the account.", *commands,
                     f"Apply what you approved: mseo actions apply {where}" if any(map(_applies, group)) else
                     f"After approving, {BY_HAND}.", "",
                     *(f"{i['n']}. {month_report.item_words(i, plan=True)}" for i in group)]
            out[key] = todo.Ask(key, f"{ws.slug} Ads: {words}", "\n".join(notes))
    return list(out.values())


def _decided(ws, key: str) -> bool | None:
    """Whether a decision that is no longer waiting was made (True) or only replaced by a newer batch (False); None
    when its batch file is there but cannot be read, so nobody knows."""
    batch_id, _, name = key.partition(":")
    if batch_id in (ARTICLE, POST):
        log = _content_log(ws)
        entries = ([a for a in log.get("articles", []) if a.get("slug") == name] if batch_id == ARTICLE else
                   [g for g in log.get("gbp", []) if _post_mark(g) == name])
        return any(e.get("status") in month_report.PUBLISHED_STATES for e in entries)
    for b in month_report.batches(ws):
        if b.get("batch_id") == batch_id:
            return any(isinstance(i, dict) and batch_key(batch_id, i.get("type")) == key
                       and i.get("status") in ("approved", "applied", "rejected", *END_STATES) for i in b["items"])
    return None if ws.path("data", "batches", f"{batch_id}.json").exists() else False


def _content_log(ws) -> dict:
    """The content log; TodoError when the file is there but damaged. Its drafts still wait, so nothing is closed."""
    if not ws.file("content_log").exists():
        return {}
    log = _json(ws.file("content_log"))
    if not isinstance(log, dict):
        raise todo.TodoError(f"{_log_name(ws)} could not be read, so no to-do was changed")
    return log


def sync_todos(ws, *, runner=None) -> str | None:
    """Make the operator's to-do list match what waits on a decision (mseo/todo.py; off without todo.toml). None, or
    why some of it did not happen. Never raises."""
    try:
        if todo.load() is None:
            return None
        _content_log(ws)
        asks = _batch_asks(ws) + [a for _, a in _draft_asks(ws) if a]
    except todo.TodoError as exc:
        return str(exc)
    except Exception as exc:  # noqa: BLE001 - a damaged file costs the to-dos, never the job or the decision
        return f"{type(exc).__name__}: {exc}"[:300]
    return todo.sync(ws, asks, lambda key: _decided(ws, key), **({"runner": runner} if runner else {}))


def _site_actions(ws, site: dict) -> list[str]:
    return [f"Fix the website check '{c['check']}'" + (f" on {c['url']}" if c["url"] else "")
            + f": {c['detail']}; re-check with: mseo site audit --workspace {ws.slug}" for c in site["checks"][:SITE_ACTIONS]]


def _topic_actions(topics: dict, cmd: str) -> list[str]:
    items = topics.get("topics") or topics.get("shortlist") or []
    if not items:
        return []
    top = items[0]
    tie = f" (tie-in: {_tie_in(top)})" if _tie_in(top) else ""
    title = _line(top.get("title") or top.get("query"))
    return [f"Write the article '{title}'{tie}; start it with: "
            f"mseo content topics {cmd} --pick 1 --slug SLUG"]


def _log_name(ws) -> str:
    return Path(str(ws.config["files"].get("content_log") or "content log")).name


ARTICLE, POST = "article", "post"


def _post_words(g: dict) -> str:
    return f"Approve the Business Profile post '{_line(g.get('headline'))}' for {_line(g.get('date'))}"


def _post_mark(g: dict) -> str:
    """A post has no slug: its headline and date name it."""
    return hashlib.sha256(_post_words(g).encode("utf-8", "replace")).hexdigest()[:16]


def _draft_asks(ws) -> list[tuple[str, todo.Ask | None]]:
    """(the action's words, its decision) for each draft waiting for approval; no decision for a damaged slug. The
    decision's notes are the two commands."""
    draft = month_report.drafts(month_report.content_log(ws))
    out = []
    for a in draft["articles"]:
        slug = a.get("slug")
        if not month_report.printable("slug", slug):  # the content log is agent-writable
            out.append((f"Approve the article '{_line(a.get('title'))}': "
                        + month_report.damaged_line(_log_name(ws), "its article slug"), None))
            continue
        words = f"Approve the article '{_line(a.get('title')) or slug}' (check {_check_result(ws, slug)})"
        out.append((words, todo.Ask(f"{ARTICLE}:{slug}", f"{ws.slug} content: {words}",
                                    _approve_then_publish(ws, f"drafts/{slug}.md", "article", slug))))
    for g in draft["posts"]:
        words = _post_words(g)
        out.append((words, todo.Ask(f"{POST}:{_post_mark(g)}", f"{ws.slug} content: {words}",
                                    _approve_then_publish(ws, "drafts/FILE", "gbp"))))
    return out


def _draft_actions(ws, today: dt.date, links: dict | None = None) -> list[str]:
    out = []
    for words, ask in _draft_asks(ws):
        link = (links or {}).get(ask.key) if ask else None
        out.append(words if ask is None else f"{words}; decide from your to-do list: {link}" if link else
                   f"{words}; approve with: {ask.notes}")
    return out


def _check_result(ws, slug: str) -> str:
    """The result a draft's check file records, as one line; "not checked" without one."""
    check = _json(ws.path("drafts", f"{slug}.md.check.json"))
    return _line(check.get("result", "not checked")) if isinstance(check, dict) else "not checked"


def _approve_then_publish(ws, draft: str, kind: str, slug: str = "") -> str:
    """The two operator commands for one draft: the approval record (content/approval.py), then the publish."""
    target = f"{draft} --workspace {ws.slug} --kind {kind}" + (f" --slug {slug}" if slug else "")
    return f"mseo content approve {target} --by NAME, then: mseo publish {target}"


def week_plan(ws, week: str, data: dict, today: dt.date, links: dict | None = None) -> tuple[list[str], list[str]]:
    """(numbered actions, analyses not found) from the files the week's analysis commands wrote."""
    weeks, cmd = ws.path("data", "weeks"), f"--workspace {ws.slug} --week {week}"
    items, missing = [], []
    for name, cmd_name, act in (("tracking", "ads tracking", _tracking_actions), ("ads-audit", "ads audit", _audit_actions)):
        found, stale = _for_this_pull(_json(weeks / f"{week}.{name}.json"), data)
        label = "Ads tracking gate" if name == "tracking" else "Ads audit"
        if found:
            items += act(found, cmd)
        else:
            missing.append(f"{label} ({'saved from an earlier Ads run; ' if stale else ''}mseo {cmd_name} {cmd})")
    batches = week_batches(ws, week)
    items += _batch_actions(ws, batches, links)
    if not batches:
        missing.append(f"action batch (mseo actions propose {cmd})")
    site = month_report.site_audit(ws)
    week_end = ((data.get("period") or {}).get("end")) or ""
    if site is None:
        missing.append(f"site audit (mseo site audit --workspace {ws.slug})")
    elif str(site.get("date") or "") < week_end:
        missing.append(f"site audit (latest is from {site.get('date')}; mseo site audit --workspace {ws.slug})")
    else:
        items += _site_actions(ws, site)
    topics = _json(weeks / f"{week}.topics.json")
    if topics:
        items += _topic_actions(topics, cmd)
    else:
        missing.append(f"content topics (mseo content topics {cmd})")
    return items + _draft_actions(ws, today, links), missing


def failed_steps(ws, week: str) -> list[str]:
    """'site audit (error: ...)' for each analysis step that errored or was blocked in <W>.analysis.json."""
    steps = (_json(ws.path("data", "weeks", f"{week}.analysis.json")) or {}).get("steps") or {}
    return [f"{month_report._plain(name)} ({s.get('result')}: {_line(s.get('detail'))})" for name, s in steps.items()
            if isinstance(s, dict) and s.get("result") in ("error", "blocked")]


def actions_section(items: list[str], missing: list[str], failed: list[str] = ()) -> list[str]:
    out = ["## This week's actions", ""]
    out += [f"{n}. {line}" for n, line in enumerate(items, 1)] or ["Nothing is waiting on a decision."]
    if failed:
        out += ["", "Failed this week: " + "; ".join(failed)]
    if missing:
        out += ["", "Not analysed this week: " + "; ".join(missing)]
    return out


# ---------------------------------------------------------------- details

TOP_ROWS = 10
SC_DETAIL_FILES = (("queries.csv", "query", "Top search queries", "Query"), ("pages.csv", "page", "Top pages", "Page"))


def _table(head: list[str], rows: list[list[str]]) -> list[str]:
    cell = lambda v: _line(str(v).replace("|", "/"))  # noqa: E731
    return (["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
            + ["| " + " | ".join(cell(v) for v in r) + " |" for r in rows])


def _sort_number(v) -> float:
    """A figure as a sort key: 0 for one that is missing or not a number."""
    return v if month_report.real(v) else 0


def channels_table(entry: dict) -> list[str]:
    channels = entry.get("by_channel") if isinstance(entry.get("by_channel"), dict) else {}
    if not channels:
        return []
    label = month_report.LABELS["ga4"]
    channels = {str(name): m if isinstance(m, dict) else {k: month_report.BAD_NUMBER for k in label}
                for name, m in channels.items()}
    order = sorted(channels.items(), key=lambda kv: (-_sort_number(kv[1].get("sessions")), kv[0]))
    rows = [[name] + [month_report._n(m.get(k)) for k in label] for name, m in order]
    return ["### Visits by channel", ""] + _table(["Channel", *label.values()], rows)


OFF = ("PAUSED", "REMOVED", "ENDED")  # the API's and the Ads page's words for a campaign that shows nothing


def _ran(metrics) -> bool:
    return isinstance(metrics, dict) and any(_sort_number(metrics.get(k)) > 0 for k in ("cost", "clicks", "impressions"))


def campaigns_table(entry: dict, prev: dict | None = None, off: set[str] = frozenset()) -> list[str]:
    """The active campaigns: not paused or ended (`off`, from the run's campaigns.csv) and with ads shown this week
    or last, so one that stopped showing is seen the week it stops. The others are one line, with
    what they spent, because the totals above include it."""
    campaigns = entry.get("by_campaign") if isinstance(entry.get("by_campaign"), dict) else {}
    if not campaigns:
        return []
    before = (prev or {}).get("by_campaign")
    before = before if isinstance(before, dict) else {}
    label = month_report.LABELS["google_ads"]
    rows = {str(name): _values({"status": "ok", "metrics": m}) or {"cost": month_report.BAD_NUMBER}
            for name, m in campaigns.items()
            if str(name) not in off and (not isinstance(m, dict) or _ran(m) or _ran(before.get(name)))}
    hidden = [m for name, m in campaigns.items() if str(name) not in rows]
    note = []
    if hidden:
        spent = sum(_sort_number(m.get("cost")) for m in hidden if isinstance(m, dict))
        note = ["", f"Not listed: {len(hidden)} campaign(s) paused or showing no ads"
                    + (f", {_shown(spent, 'money')} of the spend above" if spent else "")]
    if not rows:
        return ["### Ads by campaign", "", "no active campaign this week", *note]
    keys = [k for k in label if any(k in v for v in rows.values())]
    order = sorted(rows.items(), key=lambda kv: (-_sort_number(kv[1].get("cost")), kv[0]))
    body = [[name] + [_shown(v.get(k), KINDS.get(("google_ads", k))) for k in keys] for name, v in order]
    return ["### Ads by campaign", ""] + _table(["Campaign", *(label[k] for k in keys)], body) + note


def _off_campaigns(ws, entry: dict | None) -> set[str]:
    """The campaigns the Ads run says are off; a name two campaigns share is off only when both are."""
    rows = [(str(r.get("campaign") or ""), str(r.get("status") or "").upper() in OFF)
            for r in _run_rows(ws, entry, "campaigns.csv")]
    return {name for name, off in rows if off} - {name for name, off in rows if not off}


def _run_rows(ws, entry: dict | None, name: str) -> list[dict]:
    """A file from the source run's folder; nothing when the run, the file or its contents are gone."""
    if not isinstance(entry, dict) or entry.get("status") != "ok" or not entry.get("run_id"):
        return []
    path = ws.path("data", "runs", entry["run_id"], name)
    try:
        return _csv_rows(path) if path.exists() or path.is_symlink() else []
    except (OSError, ValueError, csv.Error):
        return []


def _num(v) -> float | None:
    try:
        return week_mod._num(v)
    except ValueError:
        return None


def search_tables(ws, entry: dict | None) -> list[str]:
    out = []
    for name, key, title, head in SC_DETAIL_FILES:
        rows = sorted(_run_rows(ws, entry, name), key=lambda r: (-_sort_number(_num(r.get("clicks"))),
                                                                  -_sort_number(_num(r.get("impressions"))),
                                                                  str(r.get(key) or "")))
        if rows:
            body = [[r.get(key, ""), month_report._n(_num(r.get("clicks"))), month_report._n(_num(r.get("impressions"))),
                     month_report._pct(_num(r.get("ctr"))), month_report._n(_num(r.get("position")), 1)] for r in rows[:TOP_ROWS]]
            out += [f"### {title}", ""] + _table([head, "Clicks", "Impressions", "Click-through rate", "Average position"], body) + [""]
    return out[:-1]


def _movement(now: float | None, before: float | None) -> str:
    if now is None:
        return "lost" if before is not None else "not ranked"
    if before is None:
        return "new"
    if not (month_report.real(now) and month_report.real(before)):
        return month_report.BAD_NUMBER
    if now == before:
        return "no change"
    return f"{'up' if now < before else 'down'} {month_report._n(abs(before - now))}"


def rankings_table(ws, entry: dict | None) -> list[str]:
    rows = _run_rows(ws, entry, "rankings.csv")
    if not rows:
        return []
    place = lambda v: "not ranked" if v is None else month_report._n(v)  # noqa: E731
    body = []
    for r in rows:
        now, before = week_mod._rank(r.get("position")), week_mod._rank(r.get("previous"))
        body.append([r.get("keyword", ""), place(now), place(before), _movement(now, before),
                     place(week_mod._rank(r.get("map_pack")))])
    return ["### Keyword rankings", ""] + _table(["Keyword", "Position", "Last check", "Movement", "Map pack"], body)


def details_section(ws, data: dict, prev: dict | None = None) -> list[str]:
    """Where the totals came from: channels and campaigns from the week file, queries, pages and ranks from the
    source run's own files when they are still there."""
    src = data.get("sources") or {}
    ok = lambda s: src.get(s) if (src.get(s) or {}).get("status") == "ok" else {}  # noqa: E731
    last = ((prev or {}).get("sources") or {}).get("google_ads")
    ads = campaigns_table(ok("google_ads"), last if isinstance(last, dict) else None, _off_campaigns(ws, ok("google_ads")))
    parts = [channels_table(ok("ga4")), ads, search_tables(ws, ok("search_console")),
             rankings_table(ws, ok("open_seo"))]
    out = ["## Details", ""]
    for p in (p for p in parts if p):
        out += p + [""]
    return out[:-1] if len(out) > 2 else out + ["no detail tables this week"]


def sources_section(week: dict, ws=None) -> list[str]:
    """One row per source. An ok source pulled by the browser fallback says so ("ok, via browser (quota)"), from
    the run record its entry names (CUJ 4)."""
    out = ["## Sources", "", "| Source | Status | Complete | Metrics |", "|---|---|---|---|"]
    for name, e in week.get("sources", {}).items():
        if e.get("status") != "ok":
            out.append(f"| {_line(name).replace('|', '/')} | not available | | {_line(e.get('reason')).replace('|', '/')} |")
            continue
        shown = {**(e.get("metrics") or {}), **(e.get("summary") or {})}
        metrics = ", ".join(f"{_line(k)} {_fmt(v)}" for k, v in shown.items()).replace("|", "/")
        flag = "yes" if e.get("complete") else ("no: " + _line(e["complete_reason"].replace("|", "/"))
                                                 if e.get("complete_reason") else "no")
        shared = " (shared identity)" if e.get("identity_shared") else ""
        via = month_report.fallback_words(month_report.run_record(ws, e.get("run_id"))) if ws is not None else None
        out.append(f"| {_line(name).replace('|', '/')} | ok{shared}{f', {via}' if via else ''} | {flag} | {metrics} |")
    return out


def shadow_section(shadow: dict | None) -> list[str]:
    if not shadow:
        return ["## Shadow check", "", "not run (mseo shadow compare)"]
    rows = [r for r in shadow.get("rows", []) if not r.get("ok")]
    out = ["## Shadow check", "", f"result: **{_line(shadow.get('status'))}**"]
    out += [_shadow_line(r) for r in rows[:10]]
    return out


def _shadow_line(r: dict) -> str:
    if not r.get("metric"):  # a whole source with nothing to compare (its pull failed)
        return f"- {_line(r.get('source'))}: not compared ({_line(r.get('note')) or 'no metrics'})"
    return (f"- {_line(r.get('source'))} {_line(r.get('metric'))}: ours {_fmt(r.get('mseo', r.get('ours')))}, "
            f"page {_fmt(r.get('page'))} ({_line(r.get('note'))})")


def _for_this_pull(sidecar: dict | None, data: dict) -> tuple[dict | None, bool]:
    """(sidecar, stale). A tracking or audit file computed from another Ads run than this week file's is stale."""
    if not sidecar:
        return None, False
    ads = (data.get("sources") or {}).get("google_ads") or {}
    ids = {ads.get("run_id"), ads.get("tables_run_id")} - {None}
    if sidecar.get("run_id") in ids:
        return sidecar, False
    return None, True


def ads_section(tracking: dict | None, audit: dict | None, data: dict | None = None) -> list[str]:
    out = ["## Google Ads", ""]
    stale_t = stale_a = False
    if data is not None:
        tracking, stale_t = _for_this_pull(tracking, data)
        audit, stale_a = _for_this_pull(audit, data)
    if stale_t:
        out.append("tracking gate: not run on this week's Ads pull (the saved one is from an earlier run; "
                   "mseo ads tracking)")
    elif tracking:
        bad = [c for c in tracking.get("checks", []) if c.get("status") == "fail"]
        out.append(f"tracking gate: **{'fail' if bad else 'pass'}**" + (f" ({len(bad)} failing: " + ", ".join(_line(c.get('name')) for c in bad) + ")" if bad else ""))
    else:
        out.append("tracking gate: not run (mseo ads tracking)")
    if stale_a:
        out.append("audit: not run on this week's Ads pull (the saved one is from an earlier run; mseo ads audit)")
    elif audit:
        checks = audit.get("checks", [])
        counts = {s: sum(1 for c in checks if c.get("status") == s) for s in ("fail", "warn", "pass", "unchecked")}
        out.append(f"audit: {counts['fail']} fail, {counts['warn']} warn, {counts['pass']} pass, {counts['unchecked']} unchecked")
        out += [f"- {c['status']}: {_line(c.get('name'))}: {_line(c.get('detail'))}" for c in checks
                if c.get("status") in ("fail", "warn")]
    else:
        out.append("audit: not run (mseo ads audit)")
    return out


def week_batches(ws, week: str) -> list[dict]:
    """The action batches proposed for this week; an older week's batches belong to that week's report."""
    return [b for b in month_report.batches(ws) if b.get("week") == week]


def report_batches(ws, week: str) -> list[dict]:
    """This week's batches, then last week's: the operator signs a batch off after its week's report, so the next
    report lists what was applied and rejected from it (design CUJ 2)."""
    return week_batches(ws, week) + week_batches(ws, previous_week(week))


CHANGE_PREFIX = re.compile(r"[0-9]{8}T[0-9]{6}Z-[a-z0-9-]+-[0-9a-f]{4}-[0-9]+-[0-9]+: ")  # a change id before its error


def _end_line(b_items: list[tuple[str, str, str]]) -> list[str]:
    """'  items 4,5,6 negative_keyword: drifted: why' for (number, 'type: state', why) rows that end the same way."""
    groups: dict[tuple[str, str], list[str]] = {}
    for n, state, why in b_items:
        groups.setdefault((state, why), []).append(n)
    return [f"  item{'s' if len(ns) > 1 else ''} {','.join(ns)} {state}{why}" for (state, why), ns in groups.items()]


def _why(detail) -> str:
    """An item's detail without the change ids in it, each reason once."""
    return "; ".join(dict.fromkeys(CHANGE_PREFIX.sub("", p) for p in _line(detail).split("; ")))


def batches_section(ws, week: str, links: dict | None = None) -> list[str]:
    out = ["## Action batches", ""]
    found = False
    for b in report_batches(ws, week):
        found = True
        by = {}
        for it in b["items"]:
            by[it.get("status", "proposed")] = by.get(it.get("status", "proposed"), 0) + 1
        state = ", ".join(f"{n} {_line(s)}" for s, n in sorted(by.items(), key=lambda kv: str(kv[0])))
        where = _where_flags(ws, b)
        if where is None:
            out.append(f"- {month_report.damaged_line(b.get('_file'))} (week {_line(b.get('week'))}): {state}")
            continue
        out.append(f"- {b.get('batch_id')} (week {_line(b.get('week'))}): {state}")
        kinds = {batch_key(b["batch_id"], i.get("type")) for i in b["items"] if i.get("status") in ("proposed", "approved")
                 and not _sheet_only(i)}
        if kinds and kinds <= set(links or {}):
            out.append("  waiting in your to-do list")
        else:
            if by.get("proposed"):
                out.append(f"  approve with: mseo actions approve {where} (--items N,M | --all) --by NAME")
                out.append(f"  reject with: mseo actions reject {where} --items N --reason TEXT --by NAME")
            if by.get("approved"):
                out.append(f"  apply with: mseo actions apply {where} [--dry-run]")
        reasons = _rejections(ws, b)
        ends = []
        for it in b["items"]:  # every item apply ended somewhere, with why; every rejection with its reason
            n = month_report.item_number(it) or "?"
            if it.get("status") in ("applied", *END_STATES):
                why = f": {_why(it['detail'])}" if it.get("detail") else ""
                ends.append((n, f"{_line(it.get('type'))}: {it['status']}", why))
            elif it.get("status") == "rejected":
                why = reasons.get(it.get("n")) or _line(it.get("detail") or it.get("note")) or "no reason recorded"
                ends.append((n, f"{_line(it.get('type'))}: rejected", f": {why}"))
        out += _end_line(ends)
    if not found:
        out.append("none (mseo actions propose)")
    return out


def _rejections(ws, b: dict) -> dict:
    """n -> the reason the operator typed when rejecting it, from the approval record (mseo.approval/2, kept outside
    the workspace by `mseo actions reject`). Empty when there is no record or it cannot be read: the item's own
    `detail` or `note` is used instead (design CUJ 2: the next weekly report lists what was rejected, with why)."""
    if not month_report.printable("batch", b.get("batch_id")):
        return {}
    from mseo.ads import batch as batch_mod

    try:
        rec = batch_mod.load_approval(ws, b["batch_id"], missing_ok=True)
    except Exception:  # noqa: BLE001 - a damaged or misplaced record leaves the reasons out; the report still builds
        return {}
    return {d["n"]: _line(d["reason"]) for d in (rec or {}).get("decisions") or []
            if d.get("decision") == "rejected" and d.get("reason")}


def topics_section(topics: dict | None) -> list[str]:
    if not topics:
        return ["## Topic shortlist", "", "not run (mseo content topics)"]
    items = topics.get("topics") or topics.get("shortlist") or []
    out = ["## Topic shortlist", ""]
    out += [f"{i}. {_line(t.get('title') or t.get('query'))}" + (f" (tie-in: {_tie_in(t)})" if _tie_in(t) else "")
            for i, t in enumerate(items[:8], 1)] or ["no candidates"]
    return out


def _tie_in(topic: dict) -> str | None:
    """The local tie-in a topic carries (`tie_in`; a file written before it had that name says `local`)."""
    return _line(topic.get("tie_in") or topic.get("local")) or None


def content_section(ws, today: dt.date, links: dict | None = None) -> list[str]:
    log = _json(ws.file("content_log")) or {}
    out = ["## Content", ""]
    drafts = []
    for a in log.get("articles", []):
        if a.get("status") in ("draft", "checked"):
            if not month_report.printable("slug", a.get("slug")):
                drafts.append("- article: " + month_report.damaged_line(_log_name(ws), "its article slug"))
                continue
            result = _check_result(ws, a["slug"])
            commands = _approve_then_publish(ws, f"drafts/{a.get('slug')}.md", "article", a.get("slug") or "")
            how = ("waiting in your to-do list" if f"{ARTICLE}:{a['slug']}" in (links or {}) else
                   f"approve with: {commands}")
            drafts.append(f"- article {a.get('slug')}: check {result}; {how}")
    for g in log.get("gbp", []):
        if g.get("status") in ("draft", "scheduled"):
            drafts.append(f"- Business Profile post {_line(g.get('date'))}: {_line(g.get('headline'), 60)} ({g.get('status')})")
    out += ["awaiting approval:"] + (drafts or ["- none"])
    measured = [a for a in log.get("articles", []) if isinstance(a.get("measured_28d"), dict)]
    recent = [a for a in measured if (a["measured_28d"].get("measured_on") or "") >= (today - dt.timedelta(days=7)).isoformat()]
    out += ["", "measured in the last 7 days:"] + (
        [f"- {_line(a.get('slug'))}: clicks {_fmt(a['measured_28d'].get('clicks'))}, impressions "
         f"{_fmt(a['measured_28d'].get('impressions'))} over {_fmt(a['measured_28d'].get('weeks_counted'))} week(s)"
         for a in recent] or ["- none"])
    return out


def site_section(ws) -> list[str]:
    """The latest site audit's failing findings (`findings` with `level`; an older file's `checks` with `status`)."""
    site = month_report.site_audit(ws)
    if site is None:
        return ["## Site audit", "", "not run (mseo site audit)"]
    return (["## Site audit", "", f"{site['date']}: {site['fails']} failing check(s)"]
            + [f"- {c['check']}: {c['detail']}" + (f" ({c['url']})" if c["url"] else "") for c in site["checks"][:10]])


def missing_section(ws, week: dict) -> list[str]:
    """One line per source week.json marks not available: the source, its class and the fix text. Reads only
    week.json; an entry from before entries carried a class shows its reason instead."""
    out = ["## Missing this week", ""]
    jd = _job_detail(ws, week)
    for raw, e in week.get("sources", {}).items():
        if e.get("status") == "ok":
            continue
        name, cls = _line(raw), e.get("failure_class")
        if cls in classes.CLASSES and cls in classes.JOB_CLASSES:  # the job's outcome names the source behind it
            from mseo import watchdog

            out.append(f"- {name}: {cls}: {watchdog.job_fix_text(ws, cls, jd)}")
        elif cls in classes.CLASSES:
            out.append(f"- {name}: {cls}: {classes.fix_text(cls, source=name, ws=ws)}")
        else:
            out.append(f"- {name}: {_line(e.get('reason')) or 'not available'}")
    if len(out) == 2:
        out.append("nothing: every source was pulled")
    return out


def _job_detail(ws, week: dict) -> dict | None:
    """The job_detail of the outcome that assembled the week ({source, detail, relogin, newest}; any may be
    missing), or None for a week rebuilt by hand or an outcome that is gone."""
    job = week.get("job_id")
    if not month_report.printable("job", job):
        return None
    jd = (_json(ws.path("data", "outcomes", f"{job}.json")) or {}).get("job_detail")
    return jd if isinstance(jd, dict) else None


def _provenance(data: dict) -> str:
    """Which pulls the report shows: one day's (a weekly job and any re-run that day) or the latest per source."""
    if data.get("job_id") and data.get("pulled_on"):
        return (f"pulled fresh on {_line(data['pulled_on'])}, assembled by job {_line(data['job_id'])}; each source is that day's "
                "newest ok pull, and no pull from an earlier day is used")
    if data.get("job_id"):
        return f"pulled fresh by job {_line(data['job_id'])}; no earlier pull is used"
    return "latest record per source (rebuilt by hand, not by a scheduled job)"


def report(ws, week: str, *, today: dt.date | None = None) -> str:
    today = today or dt.date.today()
    data = _load_week(ws, week)
    weeks = ws.path("data", "weeks")
    period = data["period"]
    lines = [f"# {_line(ws.config['business']['name'])}: week {week}", "",
             f"period {_line(period['start'])} to {_line(period['end'])}, assembled {_line(data.get('assembled'))}, "
             f"report written {today.isoformat()}", "",
             f"data: {_provenance(data)}", ""]
    prev_label = previous_week(week)
    prev = _json(weeks / f"{prev_label}.json")
    prev = prev if isinstance(prev, dict) else None
    links = todo.links(ws)
    items, missing = week_plan(ws, week, data, today, links)
    lines += headline_section(data, prev, prev_label, len(items)) + [""]
    lines += actions_section(items, missing, failed_steps(ws, week)) + [""]
    lines += compare_section(data, prev, prev_label) + [""]
    lines += span_section(ws, week) + [""]
    lines += details_section(ws, data, prev) + [""]
    lines += sources_section(data, ws) + [""]
    lines += shadow_section(_json(weeks / f"{week}.shadow.json")) + [""]
    lines += ads_section(_json(weeks / f"{week}.tracking.json"), _json(weeks / f"{week}.ads-audit.json"), data) + [""]
    lines += batches_section(ws, week, links) + [""]
    lines += topics_section(_json(weeks / f"{week}.topics.json")) + [""]
    lines += content_section(ws, today, links) + [""]
    lines += site_section(ws) + [""]
    lines += missing_section(ws, data)
    return "\n".join(lines) + "\n"


def _show_test_report(ws, week: str, day: str, ctx) -> int:
    """Read-only: show the report of the week a test job assembled under data/<d>/_test/<day>/, rebuilt in memory
    from that day's week data. The .report.md file only says a test job wrote one; its text is never shown, since an
    agent can rewrite it whole, forged `mseo ...` lines included (re-audit 2026-11-26 N5). Nothing is written."""
    try:
        ws = ws.with_test(day)
    except ValueError as exc:
        ctx.emit({"status": "error", "messages": [f"error: {exc}"]})
        return EXIT_COULD_NOT_RUN
    path = ws.path("data", "weeks", f"{week}.report.md")
    if not path.is_file():
        ctx.emit({"status": "error", "messages": [f"error: no report for {week} from the test jobs of {day}"]})
        return EXIT_COULD_NOT_RUN
    try:
        text = report(ws, week, today=dt.date.fromisoformat(day))
    except (week_mod.WeekError, record_mod.RecordInvalid) as exc:
        ctx.emit({"status": "error", "messages": [
            f"error: the report for {week} from the test jobs of {day} could not be rebuilt from its week data "
            f"({_line(str(exc))}); the written file is not shown"]})
        return EXIT_COULD_NOT_RUN
    ctx.emit({"status": "ok", "path": str(path), "report": text, "messages": text.splitlines()})
    return EXIT_OK


def cmd_report(args, ctx) -> int:
    ws = ctx.open(args.workspace)
    if args.test_day:
        return _show_test_report(ws, args.week, args.test_day, ctx)
    try:
        text = report(ws, args.week)
    except week_mod.WeekError as exc:
        ctx.emit({"status": "error", "messages": [f"error: {exc}"]})
        return EXIT_COULD_NOT_RUN
    out = ws.path("data", "weeks", f"{args.week}.report.md")
    write_atomic(out, text)
    ctx.emit({"status": "ok", "path": str(out), "report": text, "messages": text.splitlines()})
    return EXIT_OK


def register(wsub, parents) -> None:
    r = wsub.add_parser("report", parents=[parents.workspace, parents.json],
                        help="Write data/weeks/<W>.report.md: headline, this week's actions, change from last week, "
                             "details, sources, shadow, Ads, batches, topics, content, site audit, missing sources")
    r.add_argument("--week", required=True, help="ISO week, e.g. 2026-W44")
    r.add_argument("--test-day", metavar="DAY", help="Show (read-only) the report a test job wrote on DAY, e.g. 2026-11-15")
    r.set_defaults(func=cmd_report, command_id="week report")
