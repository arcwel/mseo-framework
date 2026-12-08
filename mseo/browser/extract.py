"""Named page extractors. Each reads the text an agent saved from one page and returns what Python needs, or a
reason it could not: an extractor never guesses. The agent's own words are never trusted for an account."""

from __future__ import annotations

import re

EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
# Snapshots are the Chrome tool's get_page_text output: "Title: ...", "URL: ...", "Source element: ...", "---", text.
URL_LINE = re.compile(r"^URL:\s*(\S+)", re.MULTILINE)
ACCOUNT_URL = re.compile(r"^https://myaccount\.google\.com(/|$)")
SIGN_IN_URL = re.compile(r"^https://accounts\.google\.com/")


def signed_in_email(text: str) -> tuple[str | None, str | None]:
    """(email, None) from the Google Account page, or (None, reason): signed_out, ambiguous, layout_changed."""
    url = URL_LINE.search(text)
    url = url.group(1) if url else ""
    if SIGN_IN_URL.match(url):
        return None, "signed_out"
    if not ACCOUNT_URL.match(url):
        return None, "layout_changed"
    body = text.split("\n---\n", 1)[-1]
    found = sorted({m.lower() for m in EMAIL.findall(body)})
    if len(found) == 1:
        return found[0], None
    return None, "ambiguous" if found else "layout_changed"


def page_header(text: str) -> str:
    """The snapshot's Title and URL lines (URL without its query), for an error message; never the page body."""
    head = text.split("\n---\n", 1)[0] if "\n---\n" in text else "\n".join(text.splitlines()[:3])
    title = re.search(r"^Title: (.{0,80})", head, re.MULTILINE)
    url = re.search(r"^URL: ([^?#\s]{0,200})", head, re.MULTILINE)
    parts = [f"Title: {title.group(1).strip()}" if title else "", f"URL: {url.group(1)}" if url else ""]
    return " | ".join(p for p in parts if p) or "no Title/URL lines"


# ---------------------------------------------------------------- account listers (identity check)
# Search Console and GA4 lists are read from the accessibility tree of the open picker (read_page); the Ads account
# chooser from its page text. Each returns (ids, None) or (None, reason).

OPTION = re.compile(r'^\s*option "([^"]+)"', re.MULTILINE)
QUOTED_DIGITS = re.compile(r'^\s*generic "(\d{6,})"', re.MULTILINE)
CUSTOMER_ID = re.compile(r"^\s*(\d{3}-\d{3}-\d{4})\s*$", re.MULTILINE)


def _url(text: str) -> str:
    m = URL_LINE.search(text)
    return m.group(1) if m else ""


def sc_properties(text: str) -> tuple[list[str] | None, str | None]:
    if SIGN_IN_URL.match(_url(text)):
        return None, "signed_out"
    if "listbox" not in text or "Add property" not in text:
        return None, "layout_changed"
    return [p for p in OPTION.findall(text) if p != "Add property"], None


def ga4_ids(text: str) -> tuple[dict | None, str | None]:
    if SIGN_IN_URL.match(_url(text)):
        return None, "signed_out"
    acc_at, prop_at = text.find('listbox "Analytics Accounts"'), text.find('listbox "Properties & Apps"')
    if acc_at < 0 or prop_at < 0 or prop_at < acc_at:
        return None, "layout_changed"
    return {"accounts": QUOTED_DIGITS.findall(text[acc_at:prop_at]),
            "properties": QUOTED_DIGITS.findall(text[prop_at:])}, None


def ads_customer_ids(text: str) -> tuple[list[str] | None, str | None]:
    url = _url(text)
    if SIGN_IN_URL.match(url):
        return None, "signed_out"
    if not url.startswith("https://ads.google.com/") or "Select a Google Ads account" not in text:
        return None, "layout_changed"
    return CUSTOMER_ID.findall(text.split("Select a Google Ads account", 1)[1]), None


# ---------------------------------------------------------------- the account a report page shows (pull snapshots)

COMBOBOX = re.compile(r'^\s*combobox "([^"]+)"', re.MULTILINE)
OPTION_BLOCK = re.compile(r"^\s*option \[[^\]]*\]\n((?:\s{2,}.*\n?)*)", re.MULTILINE)


def _root(text: str) -> str:
    """The read element's own line: the first line that is not the `URL:` line. read_page puts the element it was
    given first, so a name found deeper (a search box, a nested child) is not the selector (Strix vuln-0001)."""
    return next((line for line in text.splitlines() if line.strip() and not line.startswith("URL:")), "")


def sc_selected_property(text: str) -> tuple[str | None, str | None]:
    """The property in Search Console's property selector (read_page of the combobox)."""
    if SIGN_IN_URL.match(_url(text)):
        return None, "signed_out"
    m = COMBOBOX.match(_root(text))
    return (m.group(1), None) if m else (None, "layout_changed")


def ga4_selected_property(text: str) -> tuple[str | None, str | None]:
    """The checked row's property number in GA4's open property picker (read_page of `Properties & Apps`)."""
    if SIGN_IN_URL.match(_url(text)):
        return None, "signed_out"
    at = text.find('listbox "Properties & Apps"')
    if at < 0 or not _root(text).lstrip().startswith('listbox "Properties & Apps"'):
        return None, "layout_changed"
    checked = [b for b in OPTION_BLOCK.findall(text[at:]) if 'img "check"' in b]
    if len(checked) != 1:
        return None, "layout_changed"
    ids = QUOTED_DIGITS.findall(checked[0])
    return (ids[0], None) if len(ids) == 1 else (None, "layout_changed")


ADS_HEADER = re.compile(r'^\s*generic "(\d{3}-\d{3}-\d{4})\b', re.MULTILINE)


def ads_header_customer_id(text: str) -> tuple[str | None, str | None]:
    """The customer ID in the Ads account header (read_page of the header text, e.g. `generic "<customer ID> <name>"`)."""
    if SIGN_IN_URL.match(_url(text)):
        return None, "signed_out"
    m = ADS_HEADER.match(_root(text))
    return (m.group(1), None) if m else (None, "layout_changed")


# ---------------------------------------------------------------- Business Profile locations
# Live shape (recorded 2026-11-11 on business.google.com/locations): the table has no `row` elements. Each location is
# a link to business.google.com/n/<location id>/profile whose name and address are child generics, followed by a
# sibling generic with the verification state; later links on the same row repeat the id. The older synthetic shape
# (a named link to .../l/<id>) is still read. A location starts at the first link carrying a new id.

BP_LINK = re.compile(r'^([ \t]*)link(?: "([^"]*)")?[^\n]*?href="https://business\.google\.com'
                     r'(?:/n/(\d{10,})/profile\b|/[^"\n]*?/l/(\d{10,}))', re.MULTILINE)
BP_GENERIC = re.compile(r'^([ \t]*)generic "([^"]+)"')
BP_ROW_START = re.compile(r'^[ \t]*(?:checkbox|row)\b')
BP_STATES = ("Verified", "Unverified", "Pending verification", "Needs reverification", "Suspended", "Disabled")
BP_NOT_NAMES = ("See your profile", "Add photo")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def _bp_row(text: str, m: re.Match, lid: str) -> dict:
    """One location from the lines after its first link: children (deeper) and siblings (same indent), ending at the
    next checkbox or row, at a link to another location, or where the indent drops below the link's."""
    depth = len(m.group(1))
    children, siblings = [], []
    for line in text[m.end():].splitlines()[1:]:
        if not line.strip():
            continue
        if _indent(line) < depth or (_indent(line) == depth and BP_ROW_START.match(line)):
            break
        other = BP_LINK.match(line)
        if other and (other.group(3) or other.group(4)) != lid:
            break
        g = BP_GENERIC.match(line)
        if g and g.group(2) not in BP_NOT_NAMES:
            (children if _indent(line) > depth else siblings).append(g.group(2))
    texts = children + siblings
    state = next((t for t in texts if t in BP_STATES), None)
    label = (m.group(2) or "").strip()
    name = label if label and label not in BP_NOT_NAMES else next((t for t in children if t != state), None)
    address = next((t for t in children if t not in (state, name) and "," in t), None) or \
        next((t for t in siblings if t not in (state, name) and "," in t), None)
    return {"id": lid, "name": name, "address": address, "verification": state}


def bp_locations(text: str) -> tuple[list[dict] | None, str | None]:
    """[{id, name, address, verification}] from the locations table, or (None, reason)."""
    if SIGN_IN_URL.match(_url(text)):
        return None, "signed_out"
    rows, seen = [], set()
    for m in BP_LINK.finditer(text):
        lid = m.group(3) or m.group(4)
        if lid not in seen:
            seen.add(lid)
            rows.append(_bp_row(text, m, lid))
    return (rows, None) if rows else (None, "layout_changed")


def bp_location_ids(text: str) -> tuple[list[str] | None, str | None]:
    rows, reason = bp_locations(text)
    return ([r["id"] for r in rows], None) if rows else (None, reason)


# ---------------------------------------------------------------- Business Profile performance
# UNVERIFIED: built on synthetic fixtures modelled on the labels of Google's Performance view (2026-11); no live page
# has been recorded yet. The text is read as a sequence of cells: the quoted name of each accessibility-tree line
# (read_page), else each plain text line (get_page_text, agent-browser `read`). A label takes a number inline in its
# own cell ("Calls: 12", "Google Search - mobile 600 (48%)"), else the number in the cell after it ("Calls" "12"), else,
# when the cell after it is no number, an unclaimed number in the cell before it ("1,234" "People viewed your Business
# Profile"). A dash after a label is the page's "no data": that figure is left out, never borrowed from a neighbour.

BP_PERF_LABELS = {
    "interactions": ("profile interactions", "business profile interactions", "total interactions", "interactions"),
    "calls": ("calls", "calls made from your business profile", "call clicks", "phone calls"),
    "messages": ("messages", "message conversations", "chat clicks", "chats"),
    "bookings": ("bookings", "bookings made from your business profile"),
    "directions": ("directions", "direction requests", "directions requests", "requests for directions"),
    "website_clicks": ("website clicks", "website visits", "clicks to your website",
                       "website clicks made from your business profile"),
    "views": ("profile views", "business profile views", "people viewed your business profile",
              "people who viewed your business profile"),
    "views_search_mobile": ("google search - mobile", "google search (mobile)", "google search mobile"),
    "views_search_desktop": ("google search - desktop", "google search (desktop)", "google search desktop"),
    "views_maps_mobile": ("google maps - mobile", "google maps (mobile)", "google maps mobile"),
    "views_maps_desktop": ("google maps - desktop", "google maps (desktop)", "google maps desktop"),
}
BP_PERF_SUMS = {"views_search": ("views_search_mobile", "views_search_desktop"),
                "views_maps": ("views_maps_mobile", "views_maps_desktop")}
BP_NO_DATA = {"-", "n/a", "no data", "not available"}
BP_LOCATION_IN_URL = re.compile(r"^https://business\.google\.com/(?:n/(\d{10,})/|(?:[^?#\s]*/)?l/(\d{10,})\b)")
_CELL_QUOTED = re.compile(r'^\s*[a-z][A-Za-z]*\s+"((?:[^"\\]|\\.)*)"')
_COUNT = re.compile(r"^(\d{1,3}(?:,\d{3})+|\d+)$")
_SHORT = re.compile(r"^(\d+(?:\.\d+)?)\s?([kKmM])$")
_INLINE_NUMBER = re.compile(r"^[:\s]*(\d{1,3}(?:,\d{3})+(?![\d.])|\d+(?:\.\d+)?\s?[kKmM]\b|\d+(?![\d.,]))(?!\s*%)")
_MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov",
                                       "dec"), 1)}
_MON = r"([a-z]{3,9})\.?"
_RANGES = (  # (pattern, the groups as (month1, day1, year1, month2, day2, year2); None: year1 is year2)
    (re.compile(_MON + r" (\d{1,2}), (\d{4}) - " + _MON + r" (\d{1,2}), (\d{4})"), (0, 1, 2, 3, 4, 5)),
    (re.compile(_MON + r" (\d{1,2}) - " + _MON + r" (\d{1,2}), (\d{4})"), (0, 1, None, 2, 3, 4)),
    (re.compile(_MON + r" (\d{1,2}) - (\d{1,2}), (\d{4})"), (0, 1, None, 0, 2, 3)),
    (re.compile(r"(\d{1,2}) " + _MON + r" (\d{4}) - (\d{1,2}) " + _MON + r" (\d{4})"), (1, 0, 2, 4, 3, 5)),
)
_DASHES = ("–", "—", "−", "‒")


def _norm(cell: str) -> str:
    for dash in _DASHES:
        cell = cell.replace(dash, "-")
    return " ".join(cell.split()).strip().rstrip(":").lower()


def _cells(body: str) -> list[str]:
    out = []
    for line in body.splitlines():
        if not line.strip():
            continue
        q = _CELL_QUOTED.match(line)
        if q:
            out.append(q.group(1))
        elif "[ref_" not in line:
            out.append(line.strip())
    return out


def _count(cell: str) -> tuple[int, bool] | None:
    """(value, approximate) for a count cell ('1,234', '57', '1.2K'); None for anything else."""
    t = cell.strip()
    if _COUNT.match(t):
        return int(t.replace(",", "")), False
    m = _SHORT.match(t)
    if m:
        scale = 1_000 if m.group(2).lower() == "k" else 1_000_000
        return int(round(float(m.group(1)) * scale)), True
    return None


def _bp_period(body: str) -> dict | None:
    """The date range the page shows, as ISO days; None when no range is shown."""
    import datetime as _dt

    text = _norm(body.replace("\n", " ")).replace(" to ", " - ")
    for rx, order in _RANGES:
        for m in rx.finditer(text):
            g = m.groups()
            m1, d1, y1, m2, d2, y2 = (g[i] if i is not None else None for i in order)
            try:
                start_year = int(y1) if y1 else int(y2) - (_MONTHS[m1[:3]] > _MONTHS[m2[:3]])  # Dec 28 - Jan 3, 2027
                start = _dt.date(start_year, _MONTHS[m1[:3]], int(d1))
                end = _dt.date(int(y2), _MONTHS[m2[:3]], int(d2))
            except (KeyError, ValueError):
                continue
            return {"start": start.isoformat(), "end": end.isoformat()}
    return None


def _label_hits(cells: list[str], labels: tuple[str, ...]) -> list[tuple[int, str]]:
    """(index, the rest of the cell) for each cell that is the label, or the label followed by an inline value."""
    out = []
    for i, cell in enumerate(cells):
        n = _norm(cell)
        for label in sorted(labels, key=len, reverse=True):
            if n == label:
                out.append((i, ""))
                break
            if n.startswith(label) and n[len(label):len(label) + 1] in (" ", ":", "("):
                out.append((i, n[len(label):]))
                break
    return out


def _value_after(cells: list[str], i: int, rest: str) -> tuple[str, tuple | None]:
    """('value', (count, approx)), ('no_data', None) or ('none', None) for one label hit (pass 1)."""
    if rest:
        inline = _INLINE_NUMBER.match(rest)
        got = _count(inline.group(1)) if inline else None
        return ("value", got) if got else ("none", None)
    if i + 1 >= len(cells):
        return "none", None
    if _norm(cells[i + 1]) in BP_NO_DATA:
        return "no_data", None
    got = _count(cells[i + 1])
    return ("value", got) if got else ("none", None)


def bp_performance(text: str) -> tuple[dict | None, str | None]:
    """{location_id, period, metrics, approximate} from one location's Performance page, or (None, reason):
    signed_out, layout_changed (no figure found). UNVERIFIED page shape (see the notes above). `location_id` comes
    from the URL line only; `period` is the date range the page shows ({start, end} ISO days) or None; `approximate`
    names the figures the page rounded (1.2K)."""
    url = _url(text)
    if "\n---\n" in text:
        body = text.split("\n---\n", 1)[1]
    else:
        body = text.split("\n", 1)[1] if url and "\n" in text else ("" if url else text)
    if SIGN_IN_URL.match(url) or "use your google account" in body.lower():
        return None, "signed_out"
    cells = _cells(body)
    metrics, approx, claimed, pending = {}, set(), set(), []
    for key, labels in BP_PERF_LABELS.items():
        hits = _label_hits(cells, labels)
        outcome = "none"
        for i, rest in hits:
            outcome, got = _value_after(cells, i, rest)
            if outcome == "none":
                continue
            if not rest:
                claimed.add(i + 1)
            if got:
                metrics[key] = got[0]
                if got[1]:
                    approx.add(key)
            break
        if outcome == "none":
            pending.append((key, hits))
    for key, hits in pending:  # pass 2: an unclaimed number just before the label
        for i, rest in hits:
            got = None if rest or i == 0 or (i - 1) in claimed else _count(cells[i - 1])
            if got:
                claimed.add(i - 1)
                metrics[key] = got[0]
                if got[1]:
                    approx.add(key)
                break
    if not metrics:
        return None, "layout_changed"
    for total, parts in BP_PERF_SUMS.items():
        if total not in metrics and all(p in metrics for p in parts):
            metrics[total] = sum(metrics[p] for p in parts)
            if any(p in approx for p in parts):
                approx.add(total)
    loc = BP_LOCATION_IN_URL.match(url)
    return {"location_id": (loc.group(1) or loc.group(2)) if loc else None, "period": _bp_period(body),
            "metrics": metrics, "approximate": sorted(approx)}, None


# ------------------------------------------------------------------ page totals (the shadow baseline)

_QUOTED = re.compile(r'"([^"]*)"')
_NUMBER = re.compile(r"^\$?-?[\d,]+(\.\d+)?%?$")
SC_CARDS = {"Total clicks": "clicks", "Total impressions": "impressions", "Average CTR": "ctr",
            "Average position": "position"}
GA4_COLUMNS = {"Sessions": "sessions", "Engaged sessions": "engagedSessions", "Key events": "keyEvents"}
ADS_COLUMNS = {"Conversions": "conversions", "Clicks": "clicks", "Impr.": "impressions", "Cost": "cost",
               "Phone calls": "calls"}


def _page_number(text: str) -> float | int | None:
    t = text.strip()
    if not _NUMBER.match(t):
        return None
    pct = t.endswith("%")
    v = float(t.strip("$%").replace(",", ""))
    if pct:
        return round(v / 100, 6)
    return int(v) if v.is_integer() and "." not in t else v


def sc_page_totals(text: str) -> dict:
    """The four summary cards: each label's first number before the next label (a tooltip repeats the label)."""
    out, label = {}, None
    for line in text.splitlines():
        m = _QUOTED.search(line)
        if not m:
            continue
        value = m.group(1)
        if value in SC_CARDS:
            label = SC_CARDS[value]
            continue
        if label and label not in out:
            num = _page_number(value)
            if num is not None:
                out[label] = num
            label = None if num is not None or "generic" in line else label
    return out


def _rows(text: str) -> list[list[list[str]]]:
    """read_page rows -> cells -> the quoted texts inside each cell (a cell is a line indented by one space)."""
    rows: list[list[list[str]]] = []
    for line in text.splitlines():
        if line.startswith("row "):
            rows.append([])
        elif rows and re.match(r"^ (columnheader|gridcell)\b", line):
            rows[-1].append([m for m in _QUOTED.findall(line.split("[ref")[0])])
        elif rows and rows[-1] and line.startswith("  "):
            rows[-1][-1].extend(_QUOTED.findall(line.split("[ref")[0]))
    return [r for r in rows if r]


def _table_totals(text: str, columns: dict) -> dict:
    rows = _rows(text)
    total = next((r for r in rows if any("Total" in t for c in r[:3] for t in c)), None)
    header = next((r for r in rows if r is not total), None)
    if not total or not header:
        return {}
    names = [c[0] if c else "" for c in header]
    out = {}
    for name, cell in zip(reversed(names), reversed(total), strict=False):  # the label cell may span columns: align from the right
        if name in columns:
            nums = [n for n in (_page_number(t) for t in cell) if n is not None]
            if nums:
                out[columns[name]] = nums[0]
    return out


def _ga4_text_totals(text: str, names: list[str]) -> dict:
    """GA4's read_page leaves out some totals cells; its page text has them in column order after the row label."""
    lines = [ln.strip() for ln in text.partition("--- page text ---")[2].splitlines()]
    try:
        start = lines.index("Empty Summary Totals cell for Index column")
    except ValueError:
        return {}
    values, stop_col = [], None
    for ln in lines[start + 2:]:  # skip the "Total" label
        m = re.match(r"^Empty Summary Totals cell for (.+) column$", ln)
        if m:
            stop_col = m.group(1)
            break
        if ln and ln != "100% of total" and not ln.startswith("Avg "):
            values.append(ln)
    if stop_col not in names:
        return {}
    cols = names[:names.index(stop_col)]
    out = {}
    for name, value in zip(reversed(cols), reversed(values), strict=False):
        num = _page_number(value)
        if name in GA4_COLUMNS and num is not None:
            out[GA4_COLUMNS[name]] = num
    return out


def ga4_page_totals(text: str) -> dict:
    table = text.partition("--- page text ---")[0]
    out = _table_totals(table, GA4_COLUMNS)
    rows = _rows(table)
    if rows and len(out) < len(GA4_COLUMNS):
        names = [c[0] if c else "" for c in rows[0]]
        out = {**_ga4_text_totals(text, names), **out}
    return out


def ads_page_totals(text: str) -> dict:
    return _table_totals(text, ADS_COLUMNS)


PAGE_TOTALS = {"search_console": sc_page_totals, "ga4": ga4_page_totals, "google_ads": ads_page_totals}
