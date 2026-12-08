"""The customer version of the monthly report (docs/designs/report-delivery.md, section 3).

Built from the month files and the workspace's own files by its own builder, never as a filter over the operator's
draft: it prints only what is meant for the customer. Every Google figure is for the exact calendar month and is
listed as a `Figure`, so the evidence page and number grounding (gate.py) use the same list. Fixed words live in
`PHRASES` and `MISSING_PHRASES`; the only text an agent adds is the four slot sentences.
"""

from __future__ import annotations

import calendar
import datetime as dt
import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from mseo import report
from mseo.content import wording
from mseo.ads import batch as ads_batch
from mseo.delivery import extras, gate, urlcheck
from mseo.delivery import month as month_mod
from mseo.report import one_line

SLOTS = ("summary.improved", "summary.done", "summary.next", "plan.intro")
SECTION_OF = {"search_console": "Search", "ga4": "Website visits", "google_ads": "Ads"}
PRODUCTS = {"search_console": "Google Search Console", "ga4": "Google Analytics", "google_ads": "Google Ads"}
ACCESS_CLASSES = ("api_auth_failed", "api_no_access", "no_access", "login_expired")
LATE_CLASSES = (None, "not_run")
LOWER_IS_BETTER = ("position", "cost_per_conversion")
NEUTRAL = ("cost",)  # spend going up or down is neither good nor bad on its own

PHRASES = {
    "search.clicks": "Clicks from Google Search: {n}",
    "search.impressions": "Times your site was shown: {n}",
    "search.ctr": "Click-through rate: {pct}",
    "search.position": "Average position: {pos}",
    "visits.sessions": "Visits to your website: {n}",
    "visits.engaged": "Engaged visits: {n}",
    "visits.key_events": "Calls, forms and other key actions: {n}",
    "visits.channels": "Where visits came from: {channels}",
    "ads.spend": "Ad spend: {money}",
    "ads.clicks": "Ad clicks: {n}",
    "ads.conversions": "Leads from ads: {n}",
    "ads.calls": "Calls from ads: {n}",
    "ads.cpa": "Cost per lead: {money}",
    "ads.changes_intro": "What we changed in your ads:",
    "ads.changes_none": "We made no changes to your ads this month.",
    "delta": " ({up_down} {pct} from {prev_month})",
    # average position: a higher number is lower on the page, so "up" would read as good news
    "delta.position": " ({where} on the page; was {prev} in {prev_month})",
    "ads.leads_hidden": ("Leads from ads and cost per lead are left out this month: Google Ads counted some leads "
                         "more than once during the month, so those figures would mislead. Calls from ads are counted "
                         "separately and are not affected."),
    "no_previous": "There is no comparison with {prev_month} yet.",
    "ai.line": "From our own check of {answers} AI answers this month, your business was named in {share} of them.",
    "ai.cited": "Your website was linked in {share} of them.",
    "ai.none": "We did not run a check of AI answers this month.",
    "ai.named_intro": "Questions where AI answers named you:",
    "ai.gap_intro": "Questions where AI answers named other businesses but not you:",
    "ai.question": "\"{q}\" (named in {named} of {answers} answers)",
    "content.none": "We published no new article or Business Profile post this month.",
    "content.published_intro": "Published this month:",
    # summary.done when no applied change and no content published or sent is on record: a sentence written for the
    # slot would claim work nobody recorded, so the report prints this one in its place. It claims nothing more: the
    # Ads and Content sections say what did and did not happen
    "done.none": "We tracked your results this month; the figures are below.",
    "content.article": "Article: {title} ({date}){url}",
    "content.post": "Business Profile post: {title} ({date}){url}",
    "content.shared_intro": "Waiting on your go-ahead:",
    "content.shared": "{title} (sent to you on {date})",
    "content.scheduled_intro": "Coming up:",
    "content.scheduled": "{title}: goes up on {date}",
    "content.shared_on": "; shared with you on {date}",
    "site.none": "We have no check of your website on file yet.",
    "site.pages": "We checked {pages} of your website on {date}.",
    "site.pass": "We checked your website on {date} and every check passed.",
    "site.found_one": "We found 1 thing to fix.",
    "site.found_many": "We found {n} things to fix.",
    "site.all_passed": "Every check passed.",
    "site.unnamed_one": "1 more check failed; we are looking into it.",
    "site.unnamed_many": "{n} more checks failed; we are looking into them.",
    "site.alt_shared": "The same {n} images on all {pages} pages we checked have no description (alt text), so "
                       "search engines and screen readers cannot tell what they show.",
    "site.alt_most": "Up to {n} images on a page have no description (alt text), so search engines and screen "
                     "readers cannot tell what they show.",
    "site.alt": "{n} images have no description (alt text), so search engines and screen readers cannot tell what "
                "they show.",
    "site.title_long": "The title of {page} is {n} characters; Google shows about 60 in search results.",
    "site.title_short": "The title of {page} is only {n} characters, too short to tell searchers much.",
    "site.links": "All {n} links we checked between your pages work.",
    "site.link": "The 1 link we checked between your pages works.",
    "site.sitemap": "Your sitemap lists {n} pages for Google to find.",
    "site.secure": "Visitors who type the plain or older address land on your secure address.",
    "site.ai_open": "AI assistants are allowed to read your site.",
    "site.ai_blocked": "Your site blocks some AI assistants from reading it.",
    "site.speed_unchecked": "Page speed was not measured this month.",
    "site.speed_ok": "Page speed: {name} is within Google's mark.",
    "site.speed_slow": "Page speed: {name} is slower than Google's mark.",
    "plan.item": "{what} Why: {why} How we will measure it: {measure}",
    "plan.article": "We will publish the article '{title}'.",
    "plan.post": "We will publish the Business Profile post '{title}'.",
    "plan.site_one": "We will fix the website problem found on {date}.",
    "plan.site_many": "We will fix the {n} website problems found on {date}.",
    "plan.ads_one": "We will review a proposed change to your ads.",
    "plan.ads_many": "We will review {n} proposed changes to your ads.",
    "plan.none": "Nothing else is planned yet.",
    "why.article": "It is written and in its final checks.",
    "measure.article": "It is live on your site and starts to show in Google Search.",
    "why.post": "It is written and ready to go up.",
    "measure.post": "It is live on your Business Profile.",
    "plan.shared": "Put up {title} once you give the go-ahead.",
    "why.shared": "It is written and waiting on you.",
    "measure.shared": "It is live.",
    "plan.scheduled": "Put up {title} on {date}.",
    "why.scheduled": "It is ready and you have seen it.",
    "measure.scheduled": "It is live on {date}.",
    "plan.alt": "Add descriptions (alt text) to the {n} images on your website that have none.",
    "plan.alt_shared": "Add descriptions (alt text) to the {n} images your pages share that have none.",
    "why.alt": "Search engines and screen readers cannot tell what those images show.",
    "measure.alt": "The next website check finds no image without a description.",
    "plan.title_long": "Shorten the title of {page} from {n} characters to 60 or fewer.",
    "plan.title_short": "Write a fuller title for {page}, 15 to 60 characters long.",
    "why.title_long": "Google cuts off longer titles in search results.",
    "why.title_short": "A short title tells searchers little about the page.",
    "measure.title": "The next website check shows the title within range.",
    "why.site": "Problems like these can keep pages out of search results or make them harder to use.",
    "measure.site": "The next website check passes.",
    "plan.ai_gap": "Publish a page that answers \"{q}\".",
    "why.ai_gap": "AI answers named other businesses for this question but named you in {named} of {answers}.",
    "measure.ai_gap": "Next month's AI checks name you for this question.",
    "why.ads": "They come from this month's search terms and results.",
    "measure.ads": "Each change we make is listed in next month's report.",
    "notes.business_profile": ("Your Google Business Profile figures (views, calls and direction requests) are not in "
                               "this report yet."),
    "notes.visits_actions": ("Visits went up {up} but calls, forms and other key actions went down {down}: more people "
                             "found your site, fewer got in touch from it."),
}
PLAN_MAX = 5
AI_LIST_MAX = 8
AI_GAP_MAX = 5
ACTIONS_DROP = 0.2  # key actions down by this share while visits rose: worth a note
MISSING_CLAUSES = {
    "access": "our access to {product} lapsed. We will add them as soon as access is restored.",
    "late": "Google had not finished counting them on {as_of}.",
    "error": "Google did not return them. We are looking into it.",
}
MISSING_PHRASES = {source: {kind: f"{section} figures are not in this report because {clause}"
                            for kind, clause in MISSING_CLAUSES.items()}
                   for source, section in SECTION_OF.items()}


# ---------------------------------------------------------------- the model

@dataclass(frozen=True)
class Figure:
    """One number the customer version prints. `google` is true for Search Console, GA4 and Ads figures: the ones
    a person can check on Google's own screen."""

    source: str
    metric: str
    label: str
    printed: str
    raw: object
    period: dict
    as_of: str
    run_id: str | None
    google: bool = True


@dataclass(frozen=True)
class FigureLine:
    label: str
    value: str
    delta: str = ""
    worse: bool = False

    def text(self) -> str:
        return f"{self.label}: {self.value}{self.delta}"


@dataclass(frozen=True)
class Block:
    """kind `p` (one paragraph in `items[0]`), `ul` (bullets) or `figures` (FigureLine items). `origin` is `mseo` or
    `slot:<name>`."""

    kind: str
    items: tuple
    origin: str = "mseo"


@dataclass(frozen=True)
class Section:
    heading: str
    blocks: tuple


@dataclass
class CustomerReport:
    month: str
    title: str
    period_line: str
    sections: list[Section]
    figures: list[Figure]
    missing: list[str]
    slot_facts: dict[str, list[str]]
    as_of: str
    counts: set[str] = field(default_factory=set)  # numbers mseo itself counted (articles, changes, problems, items)
    delta_pcts: set[str] = field(default_factory=set)  # the percentages printed beside figures
    used_files: list[str] = field(default_factory=list)  # workspace files the text drew on, for the approve preview
    today: dt.date | None = None
    site_host: str = ""  # the customer's own site host: the only host the HTML turns into a link
    correction_line: str = ""  # a correction send: the line under the period line naming the send it replaces


# ---------------------------------------------------------------- numbers and dates

def money(value) -> str:
    return f"${value:,.2f}"


def position(value) -> str:
    return f"{value:.1f}"


def month_label(month: str) -> str:
    first, _ = report.month_period(month)
    return f"{calendar.month_name[first.month]} {first.year}"


def day_words(day: dt.date | str) -> str:
    d = dt.date.fromisoformat(day) if isinstance(day, str) else day
    return f"{d.day} {calendar.month_name[d.month]} {d.year}"


def period_words(period: dict) -> str:
    first, last = dt.date.fromisoformat(period["start"]), dt.date.fromisoformat(period["end"])
    return f"{first.day} to {day_words(last)}"


def delta_pct(now, prev) -> str | None:
    """The unsigned percentage change from `prev` to `now` as printed ('12.5%'), or None when either is not a
    number, the previous value is 0, or the change rounds to nothing."""
    if not (report.real(now) and report.real(prev)) or prev == 0:
        return None
    pct = abs(now - prev) / abs(prev)
    return None if round(pct, 3) == 0 else f"{pct:.1%}"


def delta_phrase(now, prev, prev_month: str, metric: str | None = None) -> str:
    """' (up 12.5% from September)', or '' when there is nothing to say. Average position says where on the page
    instead: ' (lower on the page; was 9.0 in September)'. Not report._delta: its wording is the operator's."""
    pct = delta_pct(now, prev)
    if pct is None:
        return ""
    name = calendar.month_name[report.month_period(prev_month)[0].month]
    if metric == "position":
        return PHRASES["delta.position"].format(where="lower" if now > prev else "higher", prev=position(prev),
                                                prev_month=name)
    return PHRASES["delta"].format(up_down="up" if now > prev else "down", pct=pct, prev_month=name)


def whole(v) -> str:
    """A count Google reports with fractions (data-driven attribution splits a lead across clicks), as a whole
    number: '89', never '89.00'."""
    return report._n(round(v)) if report.real(v) else report._n(v)


DOUBLE_COUNT_CHECKS = ("ga4_imports_secondary", "one_primary_per_category")  # gate checks that mean leads miscounted


def tracking_failed(ws, month: str) -> bool:
    """Did a double-counting check of the tracking gate fail in any week touching the month? Then the leads total
    counts some leads twice. Other failed checks (enhanced conversions, say) leave the count as it was."""
    for week in report.weeks_of_month(month):
        verdict = report._json(ws.path("data", "weeks", f"{week}.tracking.json"))
        checks = verdict.get("checks") if isinstance(verdict, dict) else None
        if any(isinstance(c, dict) and c.get("status") == "fail" and c.get("name") in DOUBLE_COUNT_CHECKS
               for c in checks or []):
            return True
    return False


def _worse(metric: str, now, prev) -> bool:
    if metric in NEUTRAL or delta_pct(now, prev) is None:
        return False
    return (now > prev) if metric in LOWER_IS_BETTER else (now < prev)


# ---------------------------------------------------------------- figures from the month files

class _Source:
    """One required source's current and previous totals, as the report module computes them for a one-week month."""

    def __init__(self, ws, name: str, cur_file: dict, prev_file: dict | None):
        self.name = name
        self.ws, self.month = ws, cur_file["month"]
        totals = {"search_console": report.search_totals, "ga4": report.visits_totals,
                  "google_ads": report.ads_totals}[name]
        self.cur = totals({cur_file["month"]: cur_file})
        entry = cur_file["sources"][name]
        self.run_id = entry.get("run_id")
        prev_entry = ((prev_file or {}).get("sources") or {}).get(name)
        self.prev = totals({prev_file["month"]: prev_file}) if prev_file and month_mod.usable(prev_entry) else None
        self.period, self.as_of = cur_file["period"], cur_file["as_of"]
        self.prev_month = report.previous_month(cur_file["month"])


class _Lines:
    """The figure lines and Figure list of the sources that have usable totals."""

    def __init__(self):
        self.lines: dict[str, list[FigureLine]] = {}
        self.figures: list[Figure] = []
        self.improved: list[str] = []
        self.pcts: set[str] = set()
        self.no_previous: list[str] = []  # sources with no usable previous month to compare with
        self.leads_hidden = False  # the tracking gate failed in the month: no leads, no cost per lead

    def add(self, src: _Source, metric: str, key: str, printed: str, raw, *, compare: bool = True) -> None:
        prev_raw = (src.prev or {}).get(metric)
        compared = src.prev is not None and compare
        delta = delta_phrase(raw, prev_raw, src.prev_month, metric) if compared else ""
        pct = delta_pct(raw, prev_raw) if compared else None
        if pct:
            self.pcts.add(pct)
        label = PHRASES[key].split(":", 1)[0]
        line = FigureLine(label, printed, delta, compared and _worse(metric, raw, prev_raw))
        self.lines.setdefault(src.name, []).append(line)
        self.figures.append(Figure(src.name, metric, label, printed, raw, src.period, src.as_of, src.run_id))
        if pct and metric not in NEUTRAL and ((raw < prev_raw) if metric in LOWER_IS_BETTER else (raw > prev_raw)):
            self.improved.append(line.text())


def _search(src: _Source, out: _Lines) -> None:
    rows = (("clicks", "search.clicks", report._n), ("impressions", "search.impressions", report._n),
            ("ctr", "search.ctr", report._pct), ("position", "search.position", position))
    for metric, key, fmt in rows:
        value = src.cur.get(metric)
        if report.real(value):
            out.add(src, metric, key, fmt(value), value)


def _visits(src: _Source, out: _Lines) -> None:
    for metric, key in (("sessions", "visits.sessions"), ("engagedSessions", "visits.engaged"),
                        ("keyEvents", "visits.key_events")):
        value = src.cur.get(metric)
        if report.real(value):
            out.add(src, metric, key, report._n(value), value)
    channels = [c for c in src.cur.get("top_channels") or [] if report.real(c.get("sessions"))]
    if channels:
        names = ", ".join(f"{one_line(c['channel'])} {report._n(c['sessions'])}" for c in channels)
        out.lines.setdefault(src.name, []).append(
            FigureLine(PHRASES["visits.channels"].split(":", 1)[0], names))
        for c in channels:
            out.figures.append(Figure(src.name, f"sessions:{one_line(c['channel'])}",
                                      f"Visits from {one_line(c['channel'])}", report._n(c["sessions"]), c["sessions"],
                                      src.period, src.as_of, src.run_id))


def _ads(src: _Source, out: _Lines) -> None:
    rows = (("cost", "ads.spend", money), ("clicks", "ads.clicks", report._n),
            ("conversions", "ads.conversions", whole), ("calls", "ads.calls", report._n),
            ("cost_per_conversion", "ads.cpa", money))
    leads = ("conversions", "cost_per_conversion")
    out.leads_hidden = tracking_failed(src.ws, src.month)
    prev_hidden = tracking_failed(src.ws, src.prev_month)  # last month's leads were miscounted: no comparison
    for metric, key, fmt in rows:
        if out.leads_hidden and metric in leads:
            continue
        if metric in leads:
            value = src.cur.get(metric)
            if report.real(value):
                out.add(src, metric, key, fmt(value), value, compare=not prev_hidden)
            continue
        value = src.cur.get(metric)
        if report.real(value):
            out.add(src, metric, key, fmt(value), value)


BUILDERS = {"search_console": _search, "ga4": _visits, "google_ads": _ads}


def _month_files(ws, month: str) -> tuple[dict | None, dict | None]:
    return month_mod.load_month(ws, month), month_mod.load_month(ws, report.previous_month(month))


def _figure_lines(ws, cur_file: dict, prev_file: dict | None) -> tuple[_Lines, list[str]]:
    """(lines, missing): each required source with usable totals contributes lines; one without is missing."""
    out, missing = _Lines(), []
    wanted = month_mod.required(ws)
    unusable = set(month_mod.unusable(cur_file, wanted))
    for name in wanted:
        if name in unusable:
            missing.append(name)
            continue
        src = _Source(ws, name, cur_file, prev_file)
        BUILDERS[name](src, out)
        if src.prev is None:
            out.no_previous.append(name)
    return out, missing


def figures(ws, month: str) -> list[Figure]:
    """The Search, Website visits and Ads figures of the month, with their printed values. Needs no sentences, so the
    evidence page can list them before anything is drafted."""
    cur_file, prev_file = _month_files(ws, month)
    if cur_file is None:
        raise month_mod.MonthInvalid(f"there is no month file for {month}; run `mseo report pull`")
    return _figure_lines(ws, cur_file, prev_file)[0].figures


# ---------------------------------------------------------------- applied changes

def item_sentence(item: dict) -> str | None:
    """'We blocked the search term ...' from report.ITEM_WORDS, or None for a type with no words."""
    template = report.ITEM_WORDS.get(item.get("type") or "")
    if template is None:
        return None
    text = template.format(**report.item_fields(item))
    return "We " + text[:1].lower() + text[1:] + "."


def _sent_local_day(at: str, tz: str) -> str | None:
    try:
        when = dt.datetime.fromisoformat(str(at).replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        return None
    return when.astimezone(ZoneInfo(tz)).date().isoformat()


def applied_changes(ws, month: str) -> list[str]:
    """One sentence per Ads item that mseo's own records outside the workspace show went out in `month`: its number is
    in the batch's sent record, the sent entry's hash equals the item's hash recomputed from the batch file, and the
    batch file marks it applied. The day is the sent entry's `at`, never the batch file's own status or dates."""
    out = []
    for batch in report.batches(ws):
        try:
            sent = ads_batch.load_sent(ws, str(batch.get("batch_id")))
        except ads_batch.BatchError:
            continue
        for item in batch["items"]:
            if not isinstance(item, dict) or item.get("status") != report.APPLIED_STATE:
                continue
            entry = sent.get(item.get("n"))
            if entry is None or entry.get("item_hash") != ads_batch.item_hash(item):
                continue
            if (_sent_local_day(entry.get("at"), ws.config["timezone"]) or "")[:7] != month:
                continue
            sentence = item_sentence(item)
            if sentence:
                out.append(sentence)
    return out


# ---------------------------------------------------------------- the other sections

def allowed_site_host(ws) -> str:
    return urlcheck.site_host(ws.config["business"]["site"])


def _host_ok(ws, url: str) -> bool:
    return urlcheck.is_own(url, ws.config["business"]["site"])


def _live_address(ws, url) -> str:
    """' https://...' when the address is on the customer's own site, else nothing."""
    text = one_line(url)
    return f" {text}" if text.startswith(("http://", "https://")) and _host_ok(ws, text) else ""


def _title(entry: dict) -> str:
    return one_line(entry.get("title") or entry.get("headline") or entry.get("slug") or "")


def _content_blocks(ws, month: str, counts: set[str], after: dt.date) -> tuple[list[Block], list[str]]:
    """Published this month; waiting on the customer's go-ahead (status `shared`); coming up (scheduled for a day not
    before `after`, the day after the month). An entry's `shared_on` says when it went to the customer."""
    log = report.content_log(ws)
    pub = report.published(log, month)
    items, facts = [], []
    for a in pub["articles"]:
        items.append(PHRASES["content.article"].format(title=_title(a), date=_when(a.get("date")),
                                                       url=_live_address(ws, a.get("url"))))
    for g in pub["posts"]:
        items.append(PHRASES["content.post"].format(title=_title(g), date=_when(g.get("date")),
                                                    url=_live_address(ws, g.get("url"))))
    counts.update(str(n) for n in (len(pub["articles"]), len(pub["posts"])) if n)
    blocks = []
    if items:
        facts.append(f"We published {len(pub['articles'])} article(s) and {len(pub['posts'])} Business Profile "
                     "post(s).")
        blocks += [Block("p", (PHRASES["content.published_intro"],)), Block("ul", tuple(items))]
    else:
        blocks.append(Block("p", (PHRASES["content.none"],)))
    shared = report.awaiting(log)
    if shared:
        blocks += [Block("p", (PHRASES["content.shared_intro"],)),
                   Block("ul", tuple(PHRASES["content.shared"].format(title=_title(e), date=_when(e["shared_on"]))
                                     if e.get("shared_on") else _title(e) for e in shared))]
    coming = report.scheduled(log, after)
    if coming:
        lines = []
        for e in coming:
            line = PHRASES["content.scheduled"].format(title=_title(e), date=_when(e.get("date")))
            if e.get("shared_on"):
                line += PHRASES["content.shared_on"].format(date=_when(e.get("shared_on")))
            lines.append(line)
        blocks += [Block("p", (PHRASES["content.scheduled_intro"],)), Block("ul", tuple(lines))]
    sent = [e for e in [*shared, *coming] if str(e.get("shared_on") or "")[:7] == month]
    if sent:
        facts.append("We sent you " + ", ".join(_title(e) for e in sent) + " to look over.")
    return blocks, facts


def _when(value) -> str:
    try:
        return day_words(str(value)[:10])
    except ValueError:
        return one_line(value)


LEADING_NUMBER = re.compile(r"^\s*(\d+)")
TITLE_MIN, TITLE_MAX = 15, 60  # mseo/site_checks/page.py TITLE_LEN
# Every check the audit reports, in the customer's words (keys as _site_key makes them). A failed check missing here is
# counted ("1 more check failed"), never named: a check name or a finding's detail can hold a file name the gate reads
# as a foreign address (robots.txt, a.jpg).
SITE_WORDS = {
    "page loads": "A page on your website did not load when we checked it.",
    "page parses": "A page on your website could not be read.",
    "title present": "A page on your website has no title.",
    "meta description present": "A page on your website has no description for search results.",
    "meta description length": "A page's description for search results is too long or too short.",
    "exactly one h1": "A page on your website does not have exactly one main heading.",
    "canonical present": "A page does not tell Google which address is its main one.",
    "canonical self referencing": "A page points Google to a different address as its main one.",
    "viewport meta": "A page on your website is not set up for phones.",
    "json ld parses": "Business details on a page could not be read by Google.",
    "business schema on the home page": "Your home page does not give Google your business details in the form it "
                                        "reads.",
    "article schema": "An article is missing details Google uses to show it.",
    "indexable": "A page on your website is set to stay out of Google.",
    "robots allows googlebot": "Your site tells Google not to read it.",
    "robots does not block css js": "Your site stops Google from loading some of its styling or scripts.",
    "robots txt present": "Your site has no file telling search engines what they may read.",
    "sitemap present": "Google cannot find a sitemap for your site.",
    "sitemap lists the newest post": "Your newest post is not in your sitemap yet.",
    "sitemap lastmod": "Your sitemap does not show recent update dates.",
    "http redirects to https": "The plain address of your site does not send visitors to the secure one.",
    "www consistency": "Your site answers at two addresses, with and without www.",
    "internal links resolve": "Some links between your pages are broken.",
}
REDIRECT_CHECKS = ("http redirects to https", "www consistency")


def _site_key(check: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(check).lower()).strip()


def _lead(detail: str) -> int | None:
    m = LEADING_NUMBER.match(detail or "")
    return int(m.group(1)) if m else None


def _page(site: dict, url: str) -> str:
    """'your home page', or 'your /estimate/ page' (a path on the customer's own site, never a host)."""
    root = urlsplit(site.get("site") or "").path.rstrip("/")
    path = urlsplit(url or "").path
    return "your home page" if path.rstrip("/") == root else f"your {path} page"


@dataclass
class SiteView:
    """The latest audit folded for the customer: per-page findings summed or deduplicated."""

    fails: list[str] = field(default_factory=list)  # SITE_WORDS lines of failed checks, each once
    unnamed: int = 0  # failed checks with no customer words
    alt_counts: list[int] = field(default_factory=list)  # images without alt text, one count per page

    @property
    def alt(self) -> int:
        """The most on any one page: a site template repeats the same images on every page, so a sum overstates."""
        return max(self.alt_counts, default=0)

    @property
    def alt_shared(self) -> bool:
        """The same count on every page that has any: almost surely the same template images."""
        return len(self.alt_counts) > 1 and len(set(self.alt_counts)) == 1
    titles: list[tuple[str, int]] = field(default_factory=list)  # (page, length) of titles out of range
    warns: list[str] = field(default_factory=list)
    good: list[str] = field(default_factory=list)  # what is in order

    def problems(self) -> int:
        return len(self.fails) + self.unnamed + bool(self.alt)


def site_view(site: dict) -> SiteView:
    v = SiteView()
    rows = site.get("findings") or []
    redirect_warn = any(f["level"] in ("warn", "fail") and _site_key(f["check"]) in REDIRECT_CHECKS for f in rows)
    links = sitemap = None
    speed: dict[str, str] = {}
    ai = speed_unchecked = secure = False
    for f in rows:
        key, level, n = _site_key(f["check"]), f["level"], _lead(f["detail"])
        if level == "fail" and key == "image alt text":
            if n:
                v.alt_counts.append(n)
        elif level == "warn" and key == "title length" and n:
            v.titles.append((_page(site, f["url"]), n))
        elif key.startswith("cwv ") and "unchecked" not in f["detail"]:
            name = f["check"].split(None, 1)[-1].strip().upper()
            speed[name] = "slow" if level == "warn" or speed.get(name) == "slow" else "ok"
        elif level in ("fail", "warn"):
            line = SITE_WORDS.get(key)
            bucket = v.fails if level == "fail" else v.warns
            if line and line not in bucket:
                bucket.append(line)
            elif not line and level == "fail":
                v.unnamed += 1
        elif key == "internal links resolve" and n:
            links = n
        elif key == "sitemap" and n:
            sitemap = n
        elif key in REDIRECT_CHECKS:
            secure = not redirect_warn
        elif key == "ai crawlers":
            ai = "none blocked" in f["detail"]
            if not ai and PHRASES["site.ai_blocked"] not in v.warns:
                v.warns.append(PHRASES["site.ai_blocked"])
        elif key == "core web vitals" and "unchecked" in f["detail"]:
            speed_unchecked = True
    if links:
        v.good.append(PHRASES["site.link"] if links == 1 else PHRASES["site.links"].format(n=report._n(links)))
    if sitemap:
        v.good.append(PHRASES["site.sitemap"].format(n=report._n(sitemap)))
    if secure:
        v.good.append(PHRASES["site.secure"])
    if ai:
        v.good.append(PHRASES["site.ai_open"])
    for name, how in speed.items():
        (v.warns if how == "slow" else v.good).append(PHRASES[f"site.speed_{how}"].format(name=name))
    if speed_unchecked and not speed:
        v.good.append(PHRASES["site.speed_unchecked"])
    return v


def _title_line(page: str, n: int, plan: bool = False) -> str:
    kind = "short" if n < TITLE_MIN else "long"
    return PHRASES[("plan.title_" if plan else "site.title_") + kind].format(page=page, n=report._n(n))


def _site_lines(v: SiteView) -> list[str]:
    out = list(v.fails)
    if v.unnamed:
        out.append(PHRASES["site.unnamed_one" if v.unnamed == 1 else "site.unnamed_many"].format(n=v.unnamed))
    if v.alt:
        key = "site.alt_shared" if v.alt_shared else ("site.alt_most" if len(v.alt_counts) > 1 else "site.alt")
        out.append(PHRASES[key].format(n=report._n(v.alt), pages=report._n(len(v.alt_counts))))
    out += [_title_line(p, n) for p, n in v.titles] + v.warns + v.good
    return out


def _numbers_of(lines) -> set[str]:
    """The numbers printed in `lines`, as the gate compares them (a printed date's day and year are not numbers)."""
    return {gate.norm(t) for line in lines for t in gate.numbers(gate.DATE_RE.sub(" ", line))}


def _site_blocks(ws, counts: set[str]) -> tuple[list[Block], dict | None]:
    site = report.site_audit(ws)
    if site is None:
        return [Block("p", (PHRASES["site.none"],))], None
    date = _when(site["date"])
    v = site_view(site)
    site["view"] = v
    n_pages = site.get("pages") or 0
    pages = "1 page" if n_pages == 1 else (f"{report._n(n_pages)} pages" if n_pages else "your website")
    problems = v.problems() or (site["fails"] if not site.get("findings") else 0)
    head = PHRASES["site.pages"].format(pages=pages, date=date)
    if problems:
        head += " " + PHRASES["site.found_one" if problems == 1 else "site.found_many"].format(n=report._n(problems))
    elif not v.warns and not v.titles:
        head += " " + PHRASES["site.all_passed"]
    blocks = [Block("p", (head,))]
    lines = _site_lines(v)
    if lines:
        blocks.append(Block("ul", tuple(lines)))
    counts.update(_numbers_of([head, *lines]))
    return blocks, site


def _ai(ws, month: str, as_of: str, period: dict) -> tuple[list[Block], list[Figure]]:
    """The month's AI checks as the operator report counts them (report.ai_answers: the weekly checks, else the
    monthly check file)."""
    overall = report.ai_answers(ws, month)
    answers = (overall or {}).get("answers")
    share = (overall or {}).get("mentioned_name_share")
    if not (isinstance(overall, dict) and report.real(answers) and report.real(share)):
        return [Block("p", (PHRASES["ai.none"],))], []
    line = PHRASES["ai.line"].format(answers=report._n(answers), share=report._pct(share))
    figs = [Figure("ai_visibility", "answers", "AI answers checked", report._n(answers), answers, period, as_of, None,
                   google=False),
            Figure("ai_visibility", "mentioned_name_share", "AI answers that name the business", report._pct(share),
                   share, period, as_of, None, google=False)]
    cited = overall.get("cited_site_share")
    if report.real(cited):
        line += " " + PHRASES["ai.cited"].format(share=report._pct(cited))
        figs.append(Figure("ai_visibility", "cited_site_share", "AI answers that link the website",
                           report._pct(cited), cited, period, as_of, None, google=False))
    return [Block("p", (line,))], figs


def _printable(ws, text: str) -> bool:
    return not gate.text_problems(ws, text)


def ai_lists(ws, month: str, counts: set[str]) -> tuple[list[dict], list[dict]]:
    """(named, gaps): the questions AI answers named the business in, most often first; and those where they named
    other businesses but not this one. A question whose text the customer gate would refuse is left out."""
    qs = [q for q in report.ai_questions(ws, month) if _printable(ws, q["prompt"])]
    named = [q for q in qs if q["named"]][:AI_LIST_MAX]
    gaps = [q for q in qs if not q["named"] and q["rivals"]][:AI_GAP_MAX]
    for q in [*named, *gaps]:
        counts.update((str(q["named"]), str(q["answers"])))
    return named, gaps


def _ai_question_blocks(named: list[dict], gaps: list[dict]) -> list[Block]:
    line = lambda q: PHRASES["ai.question"].format(q=q["prompt"], named=q["named"], answers=q["answers"])  # noqa
    out = []
    if named:
        out += [Block("p", (PHRASES["ai.named_intro"],)), Block("ul", tuple(line(q) for q in named))]
    if gaps:
        out += [Block("p", (PHRASES["ai.gap_intro"],)), Block("ul", tuple(line(q) for q in gaps))]
    return out


def _item(what: str, why: str, measure: str) -> str:
    return PHRASES["plan.item"].format(what=what, why=why, measure=measure)


def _site_items(site: dict | None) -> list[str]:
    """One item for the images without alt text (all pages), one for the other failed checks, one for a title."""
    if not site:
        return []
    v = site.get("view") or site_view(site)
    out = []
    if v.alt:
        what = PHRASES["plan.alt_shared" if v.alt_shared else "plan.alt"].format(n=report._n(v.alt))
        out.append(_item(what, PHRASES["why.alt"], PHRASES["measure.alt"]))
    other = len(v.fails) + v.unnamed or (site["fails"] if not site.get("findings") else 0)
    if other:
        what = PHRASES["plan.site_one" if other == 1 else "plan.site_many"].format(date=_when(site["date"]),
                                                                                  n=report._n(other))
        out.append(_item(what, PHRASES["why.site"], PHRASES["measure.site"]))
    if v.titles:
        page, n = v.titles[0]
        why = PHRASES["why.title_short" if n < TITLE_MIN else "why.title_long"]
        out.append(_item(_title_line(page, n, plan=True), why, PHRASES["measure.title"]))
    return out


def _content_items(log: dict, after: dt.date) -> list[str]:
    out = [_item(PHRASES["plan.shared"].format(title=_title(e)), PHRASES["why.shared"], PHRASES["measure.shared"])
           for e in report.awaiting(log)]
    for e in report.scheduled(log, after):
        when = _when(e.get("date"))
        out.append(_item(PHRASES["plan.scheduled"].format(title=_title(e), date=when), PHRASES["why.scheduled"],
                         PHRASES["measure.scheduled"].format(date=when)))
    return out


def _draft_items(log: dict) -> list[str]:
    draft = report.drafts(log)
    out = [_item(PHRASES["plan.article"].format(title=_title(a)), PHRASES["why.article"], PHRASES["measure.article"])
           for a in draft["articles"]]
    out += [_item(PHRASES["plan.post"].format(title=_title(g)), PHRASES["why.post"], PHRASES["measure.post"])
            for g in draft["posts"] if g.get("status") not in report.SCHEDULED_STATES]
    return out


def _plan_lines(ws, month: str, site: dict | None, gaps: list[dict], counts: set[str], after: dt.date) -> list[str]:
    """At most PLAN_MAX items, each with what, why and how it is measured: the operator's own items first, then site
    fixes, content waiting or scheduled, AI questions that named other businesses, drafts, and open ad changes."""
    log = report.content_log(ws)
    lines = [_item(i["what"], i["why"], i["measure"]) for i in extras.load(ws, month)["plan"]]
    lines += _site_items(site)
    lines += _content_items(log, after)
    lines += [_item(PHRASES["plan.ai_gap"].format(q=q["prompt"]),
                    PHRASES["why.ai_gap"].format(named=q["named"], answers=q["answers"]), PHRASES["measure.ai_gap"])
              for q in gaps]
    lines += _draft_items(log)
    open_ads = len(report.open_items(ws))
    if open_ads:
        what = PHRASES["plan.ads_one" if open_ads == 1 else "plan.ads_many"].format(n=report._n(open_ads))
        lines.append(_item(what, PHRASES["why.ads"], PHRASES["measure.ads"]))
    kept = lines[:PLAN_MAX]
    counts.update(_numbers_of(kept))  # the agent sees these lines: a number it repeats from them is printed
    return kept


# ---------------------------------------------------------------- notes and missing text

def missing_kind(entry: dict | None) -> str:
    """access, late or error, from the entry's failure class; an entry that is ok but not complete is late."""
    if not entry or entry.get("status") == "ok":
        return "late"
    cls = entry.get("failure_class")
    if cls in ACCESS_CLASSES:
        return "access"
    return "late" if cls in LATE_CLASSES else "error"


def missing_sentence(source: str, entry: dict | None, as_of: str) -> str:
    return MISSING_PHRASES[source][missing_kind(entry)].format(product=PRODUCTS[source], as_of=day_words(as_of))


# ---------------------------------------------------------------- build

def _sentence_block(slots: dict, slot: str) -> Block:
    text = one_line((slots or {}).get(slot) or f"{report.TODO} {slot}", limit=None)
    return Block("p", (text,), f"slot:{slot}")


def settled_slots(slots: dict, slot_facts: dict) -> dict:
    """The slots as the report prints them: `summary.done` with no facts is the fixed sentence, whoever wrote the
    slot (the November 2026 draft said the ads were kept up to date in a month with no change on record)."""
    out = dict(slots or {})
    if not slot_facts.get("summary.done"):
        out["summary.done"] = PHRASES["done.none"]
    elif out.get("summary.done") == PHRASES["done.none"]:
        # stored while nothing was on record; work has been recorded since, so the slot waits for a new draft
        # (it prints TODO:, which the text gate refuses)
        out.pop("summary.done")
    return out


def _slots_of(sentences: dict | None) -> dict:
    """The four slots from a sentences.json dict (`slots` key) or from the slots dict itself."""
    if not isinstance(sentences, dict):
        return {}
    inner = sentences.get("slots")
    return dict(inner if isinstance(inner, dict) else sentences)


def _section_blocks(ws, name: str, lines: _Lines, prev_month: str, changes: list[str]) -> Section:
    blocks = [Block("figures", tuple(lines.lines[name]))]
    if name == "google_ads":
        if changes:
            blocks += [Block("p", (PHRASES["ads.changes_intro"],)), Block("ul", tuple(changes))]
        else:
            blocks.append(Block("p", (PHRASES["ads.changes_none"],)))
        if lines.leads_hidden:
            blocks.append(Block("p", (PHRASES["ads.leads_hidden"],)))
    if name in lines.no_previous:
        blocks.append(Block("p", (PHRASES["no_previous"].format(prev_month=month_name(prev_month)),)))
    return Section(SECTION_OF[name], tuple(blocks))


def month_name(month: str) -> str:
    return calendar.month_name[report.month_period(month)[0].month]


def _used_files(ws, month: str, slots: dict, site, ai_figs) -> list[str]:
    names = [("data/content_log.json", bool(report.content_log(ws))), ("the latest website check", site is not None),
             ("the month's AI answer checks", bool(ai_figs)), (f"data/reports/{month}.sentences.json", bool(slots)),
             (f"data/reports/{month}.extras.json", any(extras.load(ws, month).values()))]
    return [n for n, used in names if used]


def build(ws, month: str, *, sentences: dict | None, today: dt.date) -> CustomerReport:
    """The customer version of `month`. `sentences` is a sentences.json dict (or its slots); a slot with none is
    `TODO: <slot>` so the gate refuses the text until it has one."""
    cur_file, prev_file = _month_files(ws, month)
    if cur_file is None:
        raise month_mod.MonthInvalid(f"there is no month file for {month}; run `mseo report pull`")
    counts: set[str] = set()
    lines, missing = _figure_lines(ws, cur_file, prev_file)
    prev_month = report.previous_month(month)
    changes = applied_changes(ws, month)
    if changes:
        counts.add(str(len(changes)))
    after = report.month_period(month)[1] + dt.timedelta(days=1)  # scheduled from here on: still to come
    content_blocks, content_facts = _content_blocks(ws, month, counts, after)
    site_blocks, site = _site_blocks(ws, counts)
    ai_blocks, ai_figs = _ai(ws, month, cur_file["as_of"], cur_file["period"])
    named, gaps = ai_lists(ws, month, counts)
    ai_blocks += _ai_question_blocks(named, gaps)
    plan = _plan_lines(ws, month, site, gaps, counts, after)
    if plan:
        counts.add(str(len(plan)))
    slot_facts = {"summary.improved": lines.improved, "summary.done": [*changes, *content_facts],
                  "summary.next": list(plan), "plan.intro": list(plan)}
    slots = settled_slots(_slots_of(sentences), slot_facts)
    plan_blocks = [_sentence_block(slots, "plan.intro"),
                   Block("ul", tuple(plan)) if plan else Block("p", (PHRASES["plan.none"],))]
    notes = [missing_sentence(s, cur_file["sources"].get(s), cur_file["as_of"]) for s in missing]
    if lines.no_previous:
        notes.append(PHRASES["no_previous"].format(prev_month=month_name(prev_month)))
    notes += _auto_notes(ws, cur_file, prev_file, lines) + extras.load(ws, month)["notes"]
    sections = [Section("Summary", tuple(_sentence_block(slots, s) for s in SLOTS[:3]))]
    sections += [_section_blocks(ws, n, lines, prev_month, changes) for n in SECTION_OF if n in lines.lines]
    sections += [Section("Content", tuple(content_blocks)), Section("Site health", tuple(site_blocks)),
                 Section("AI answers", tuple(ai_blocks)), Section("Next month plan", tuple(plan_blocks))]
    if notes:
        sections.append(Section("Notes", (Block("ul", tuple(notes)),)))
    period = cur_file["period"]
    rules = wording.rules(ws)
    return CustomerReport(
        month=month, title=_worded(f"{one_line(ws.config['business']['name'])}: your report for {month_label(month)}",
                                   rules),
        period_line=(f"Figures for {period_words(period)} ({period['tz']}), as Google showed them on "
                     f"{day_words(cur_file['as_of'])}."),
        site_host=allowed_site_host(ws), sections=[_worded_section(s, rules) for s in sections], figures=[*lines.figures, *ai_figs, *_site_figs(site, cur_file)], missing=missing,
        slot_facts=slot_facts,
        as_of=cur_file["as_of"], counts=counts, delta_pcts=lines.pcts,
        used_files=_used_files(ws, month, _slots_of(sentences), site, ai_figs), today=today)


def _auto_notes(ws, cur_file: dict, prev_file: dict | None, lines: _Lines) -> list[str]:
    """Notes the figures call for: the Business Profile is not tracked; visits rose while key actions fell."""
    out = []
    if "business_profile" not in set(ws.enabled_sources()):
        out.append(PHRASES["notes.business_profile"])
    if "ga4" in lines.lines:
        src = _Source(ws, "ga4", cur_file, prev_file)
        cur, prev = src.cur, src.prev or {}
        up = delta_pct(cur.get("sessions"), prev.get("sessions"))
        down = delta_pct(cur.get("keyEvents"), prev.get("keyEvents"))
        if (up and down and cur["sessions"] > prev["sessions"] and cur["keyEvents"] < prev["keyEvents"]
                and (prev["keyEvents"] - cur["keyEvents"]) / prev["keyEvents"] >= ACTIONS_DROP):
            out.append(PHRASES["notes.visits_actions"].format(up=up, down=down))
    return out


def _worded(text: str, rules) -> str:
    """The house phrase for each banned phrase that has one; a banned phrase with none stays for the gate."""
    return report.apply_wording(text, rules)[0]


def _worded_section(section: Section, rules) -> Section:
    def fix_item(item):
        if isinstance(item, FigureLine):
            return FigureLine(item.label, _worded(item.value, rules), item.delta, item.worse)
        return _worded(item, rules)

    return Section(section.heading, tuple(Block(b.kind, tuple(fix_item(i) for i in b.items), b.origin)
                                           for b in section.blocks))


def _site_figs(site: dict | None, cur_file: dict) -> list[Figure]:
    if site is None:
        return []
    return [Figure("site_audit", "fails", "Website checks that failed", str(site["fails"]), site["fails"],
                   cur_file["period"], cur_file["as_of"], None, google=False)]
