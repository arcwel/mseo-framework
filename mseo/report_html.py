"""The weekly report as a styled HTML email: a dark masthead, four key-figure tiles, the headline as a callout, the
actions as numbered cards, the comparisons as tables whose changes carry an arrow and the word better or worse (and the
accent colour only when worse), then the details, with the bookkeeping sections last under "Behind the numbers".

Input is the markdown `week_report.report` writes; its line shapes are fixed by that module, so this is a reader of our
own output, not a general markdown converter. Every piece of text is HTML-escaped: report lines carry search terms,
page titles and agent replies. Styles are inline and the layout is tables, as email clients need.
"""

from __future__ import annotations

import html
import re

from mseo.delivery import urlcheck

INK = "#111111"
PAPER = "#fafaf9"
CARD = "#ffffff"
MUTED = "#44403c"  # stone-700: readable on white, recedes by weight and size, not by pale grey
RULE = "#111111"
ACCENT = "#c2410c"  # one accent (burnt orange, 5.2:1 on white): worse changes and the action numbers
SERIF = "Georgia, 'Times New Roman', serif"
SANS = "-apple-system, 'Segoe UI', Helvetica, Arial, sans-serif"
MONO = "'SFMono-Regular', Menlo, Consolas, monospace"
WIDTH = 640
UP, DOWN, LEVEL = "&#9650;", "&#9660;", "&#9644;"
ELLIPSIS = "&#8230;"
WRAP = "overflow-wrap:break-word;word-wrap:break-word"  # long URLs and commands wrap instead of widening the email

COMPARE = {"This week vs last week", "Last 4 weeks vs the 4 before"}
BEHIND = {"Sources", "Shadow check", "Action batches", "Missing this week"}
TILES = (("Website visits", "Visits", "Visits"), ("Google Search", "Clicks from Google Search", "Search clicks"),
         ("Google Ads", "Clicks", "Ad clicks"), ("Google Ads", "Conversions", "Conversions"))
METRIC = re.compile(r"^- (?P<label>[^:]+): (?P<value>.+?)(?: \((?P<change>[^()]*)\))?$")
SHORT = re.compile(r"[+-][\d,.]+%|[+-][\d.]+ points|unchanged")
BOLD = re.compile(r"\*\*(.+?)\*\*")
URL = re.compile(r"https?://[^\s<>\"']+")
TRAIL = re.compile(r"(?:&#x27;|&quot;|[.,;:)])+$")
BEFORE = re.compile(r"^(.*?)(?:, [+-]|, unchanged|$)")
# The last clause of an action line is a command only when it is one week_report itself writes: one of its own
# openings, then nothing but the characters its commands use. No quote, `$`, `&`, `;`, `|`, `<`, `>`, bracket or
# backtick, so text from a file is never shown in the box the operator copies from (security audit 2026-12-06, N1).
COMMAND = re.compile(r"(?:approve with|approved, apply with|re-check with|see them with|start it with): mseo "
                     r"[A-Za-z0-9 ,.:/_-]+")


def _label(url: str, site: str = "") -> str:
    """A link's visible text. On the workspace's own site: the last part of its path, or the host for the home page.
    On any other site the host always shows (`host/…/last`), and an address that is not a plain one is shown whole: a
    search term or a page title can hold an outside link, and it must not read as one of the customer's pages
    (security audit 2026-12-06)."""
    rest = url.split("://", 1)[1]
    written, _, path = rest.partition("/")
    parts = [p for p in path.split("?")[0].split("/") if p]
    if urlcheck.is_own(url, site):
        return parts[-1] if parts else written
    host = urlcheck.strict_host(url)
    if host is None:
        return url
    if len(parts) > 1:
        return f"{host}/{ELLIPSIS}/{parts[-1]}"
    return f"{host}/{parts[0]}" if parts else host


def _link(m: re.Match, site: str = "") -> str:
    url = TRAIL.sub("", m.group(0))  # a closing quote or the sentence's punctuation is not part of the address
    tail = m.group(0)[len(url):]
    return f'<a href="{url}" style="color:{INK};text-decoration:underline">{_label(url, site)}</a>{tail}'


def _t(text: str, site: str = "") -> str:
    """Escaped text with the report's **bold** kept and each web address a short link (escaped first, so the
    address can hold no quote or tag). `site` is the workspace's own site address."""
    return URL.sub(lambda m: _link(m, site), BOLD.sub(r"<strong>\1</strong>", html.escape(text)))


# ---------------------------------------------------------------- parsing our own markdown

def parse(md: str) -> dict:
    """{title, meta: [line], sections: [{name, blocks: [(kind, payload)], subs: [{name, blocks}]}]}."""
    doc = {"title": "", "meta": [], "sections": []}
    section, target = None, None
    for raw in md.splitlines():
        line = raw.rstrip()
        if line.startswith("# "):
            doc["title"] = line[2:]
        elif line.startswith("## "):
            section = {"name": line[3:], "blocks": [], "subs": []}
            doc["sections"].append(section)
            target = section["blocks"]
        elif line.startswith("### ") and section is not None:
            sub = {"name": line[4:], "blocks": []}
            section["subs"].append(sub)
            target = sub["blocks"]
        elif not line:
            continue
        elif target is None:
            doc["meta"].append(line)
        else:
            target.append(_block(line))
    return doc


def _block(line: str) -> tuple[str, object]:
    if line.startswith("|"):
        cells = [c.strip() for c in line.strip("|").split("|")]
        return ("rule", None) if all(set(c) <= set("-: ") for c in cells) else ("row", cells)
    m = re.match(r"^(\d+)\. (.*)$", line)
    if m:
        return "item", (int(m.group(1)), m.group(2))
    if line.startswith("- "):
        return "bullet", line[2:]
    if line.startswith("  "):
        return "note", line.strip()
    return "para", line


def _metric(text: str) -> dict | None:
    m = METRIC.match(f"- {text}")
    if not m or not re.match(r"^[$\d-]", m.group("value")):
        return None
    change = m.group("change") or ""
    verdict = "better" if change.endswith("better") else "worse" if change.endswith("worse") else ""
    short = SHORT.findall(change)
    return {"label": m.group("label"), "value": m.group("value"), "change": change, "verdict": verdict,
            "short": short[-1] if short else ""}


def tiles(doc: dict) -> list[dict]:
    """The four key figures from this week's comparison, when the report has them."""
    week = next((s for s in doc["sections"] if s["name"] == "This week vs last week"), None)
    if week is None:
        return []
    found = {}
    for sub in week["subs"]:
        for kind, payload in sub["blocks"]:
            m = _metric(payload) if kind == "bullet" else None
            if m:
                found[(sub["name"], m["label"])] = m
    return [{**found[(g, label)], "name": name} for g, label, name in TILES if (g, label) in found]


# ---------------------------------------------------------------- rendering

def _arrow(m: dict) -> str:
    if not m["short"] or m["short"] == "unchanged":
        return f'<span style="color:{MUTED}">{LEVEL} unchanged</span>' if m["short"] else ""
    up = not m["short"].startswith("-")
    colour = ACCENT if m["verdict"] == "worse" else INK
    word = f" {m['verdict']}" if m["verdict"] else ""
    return (f'<span style="color:{colour};font-weight:700">{UP if up else DOWN} {html.escape(m["short"])}'
            f"{word}</span>")


def _tiles_html(items: list[dict]) -> str:
    if not items:
        return ""
    cells = []
    for m in items:
        cells.append(
            f'<td width="25%" valign="top" style="border:1px solid {RULE};background:{CARD};padding:14px 12px 16px">'
            f'<div style="font:700 10px/1.2 {SANS};letter-spacing:.12em;text-transform:uppercase;color:{MUTED}">'
            f'{html.escape(m["name"])}</div>'
            f'<div style="font:700 28px/1.1 {MONO};color:{INK};padding:8px 0 6px">{html.escape(m["value"])}</div>'
            f'<div style="font:12px/1.3 {SANS}">{_arrow(m)}</div>'
            f'<div style="font:11px/1.3 {SANS};color:{MUTED};padding-top:2px">vs last week</div></td>')
    return ('<!--tiles--><table role="presentation" width="100%" cellspacing="0" cellpadding="0" '
            f'style="border-collapse:collapse;margin:0 0 28px;table-layout:fixed"><tr>{"".join(cells)}</tr></table>'
            "<!--/tiles-->")


def _kicker(text: str) -> str:
    return (f'<div style="font:700 11px/1.2 {SANS};letter-spacing:.14em;text-transform:uppercase;color:{INK};'
            f'border-bottom:2px solid {INK};padding:0 0 6px;margin:32px 0 14px">{html.escape(text)}</div>')


def _sub(text: str) -> str:
    return f'<div style="font:700 17px/1.3 {SERIF};color:{INK};margin:18px 0 8px">{html.escape(text)}</div>'


def _para(text: str, *, small: bool = False, site: str = "") -> str:
    size = "13px/1.5" if small else "15px/1.55"
    return f'<p style="font:{size} {SANS};color:{INK};margin:0 0 10px">{_t(text, site)}</p>'


def _bullets(items: list[str], *, small: bool = False, tag: str = "ul", site: str = "") -> str:
    size = "13px/1.5" if small else "15px/1.55"
    lis = "".join(f'<li style="margin:0 0 6px">{_t(i, site)}</li>' for i in items)
    return f'<{tag} style="font:{size} {SANS};color:{INK};margin:0 0 12px;padding-left:22px">{lis}</{tag}>'


def _table(rows: list[list[str]], *, small: bool = False, site: str = "") -> str:
    size = "12px/1.4" if small else "13px/1.45"
    head, *body = rows
    th = "".join(f'<th align="left" style="font:700 {size} {SANS};color:{PAPER};background:{INK};padding:7px 8px">'
                 f"{_t(c, site)}</th>" for c in head)
    first = "overflow-wrap:anywhere;"  # a label column may hold one long name (a system campaign id, a URL)
    trs = "".join("<tr>" + "".join(f'<td style="font:{size} {SANS};color:{INK};border-bottom:1px solid #d6d3d1;'
                                   f'{first if n == 0 else ""}padding:7px 8px">{_t(c, site)}</td>'
                                   for n, c in enumerate(r)) + "</tr>" for r in body)
    return (f'<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="border-collapse:collapse;'
            f'border:1px solid {RULE};background:{CARD};margin:0 0 16px"><tr>{th}</tr>{trs}</table>')


def _blocks(blocks: list[tuple[str, object]], *, small: bool = False, site: str = "") -> str:
    """Runs of rows become one table, runs of bullets one list; everything else a paragraph."""
    out, rows, bullets, numbered = [], [], [], []

    def flush():
        if rows:
            out.append(_table(rows, small=small, site=site))
            rows.clear()
        if bullets:
            out.append(_bullets(bullets, small=small, site=site))
            bullets.clear()
        if numbered:
            out.append(_bullets(numbered, small=small, tag="ol", site=site))
            numbered.clear()

    for kind, payload in blocks:
        if kind == "rule":
            continue
        if kind == "row":
            if bullets:
                flush()
            rows.append(payload)
            continue
        if rows:
            flush()
        if kind == "bullet":
            bullets.append(payload)
        elif kind == "item":
            numbered.append(payload[1])
        else:
            flush()
            out.append(_para(str(payload), small=small, site=site))
    flush()
    return "".join(out)


def _metrics_table(blocks: list[tuple[str, object]], *, site: str = "") -> str:
    rows, notes = [], []
    for kind, payload in blocks:
        m = _metric(payload) if kind == "bullet" else None
        if m is None:
            notes.append(payload if isinstance(payload, str) else str(payload))
            continue
        before = BEFORE.match(m["change"]).group(1)  # 'last week 3,581', the text up to the signed change
        rows.append(f'<tr><td style="font:14px/1.4 {SANS};color:{INK};border-bottom:1px solid #d6d3d1;padding:8px">'
                    f'{html.escape(m["label"])}</td>'
                    f'<td align="right" style="font:700 14px/1.4 {MONO};color:{INK};border-bottom:1px solid #d6d3d1;'
                    f'padding:8px;white-space:nowrap">{html.escape(m["value"])}</td>'
                    f'<td align="right" style="font:12px/1.4 {SANS};border-bottom:1px solid #d6d3d1;padding:8px;'
                    f'white-space:nowrap">{_arrow(m)}<div style="color:{MUTED}">{html.escape(before)}</div></td></tr>')
    table = (f'<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="border-collapse:collapse;'
             f'border:1px solid {RULE};background:{CARD};margin:0 0 10px">{"".join(rows)}</table>') if rows else ""
    return table + "".join(_para(n, small=True, site=site) for n in notes)


def _headline(section: dict, *, site: str = "") -> str:
    items = [p for k, p in section["blocks"] if k == "bullet"]
    lis = "".join(f'<li style="margin:0 0 6px">{_t(i, site)}</li>' for i in items)
    return ('<!--headline-->'
            f'<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="border-collapse:collapse;'
            f'margin:0 0 8px"><tr><td style="background:{INK};padding:18px 20px 16px;box-shadow:4px 4px 0 {ACCENT}">'
            f'<div style="font:700 10px/1.2 {SANS};letter-spacing:.14em;text-transform:uppercase;color:{PAPER};'
            f'opacity:.85;padding-bottom:8px">The headline</div>'
            f'<ul style="font:600 16px/1.45 {SERIF};color:{PAPER};margin:0;padding-left:18px">{lis}</ul></td></tr>'
            '</table><!--/headline-->')


def _actions(section: dict, *, site: str = "") -> str:
    cards = []
    for kind, payload in section["blocks"]:
        if kind != "item":
            continue
        n, text = payload
        what, _, how = text.rpartition("; ")  # the last clause is the command that does it, when it is one of ours
        if not COMMAND.fullmatch(how):
            what, how = text, ""
        cmd = (f'<div style="font:11px/1.45 {MONO};color:{MUTED};background:{PAPER};border:1px solid #d6d3d1;'
               f'padding:6px 8px;margin-top:8px;word-break:break-all">{html.escape(how)}</div>') if how else ""
        cards.append(
            '<!--action-->'
            f'<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="border-collapse:collapse;'
            f'border:1px solid {RULE};background:{CARD};margin:0 0 10px"><tr>'
            f'<td width="44" valign="top" style="background:{ACCENT};color:#ffffff;font:700 20px/1 {MONO};'
            f'text-align:center;padding:14px 0">{n}</td>'
            f'<td valign="top" style="padding:12px 14px;font:15px/1.5 {SANS};color:{INK};{WRAP}">{_t(what, site)}{cmd}</td>'
            '</tr></table>')
    return "<!--actions-->" + "".join(cards) + "<!--/actions-->"


def _section(section: dict, *, small: bool = False, site: str = "") -> str:
    name = section["name"]
    if name == "Headline":
        return _headline(section, site=site)
    body = _kicker(name)
    if name == "This week's actions":
        return body + _actions(section, site=site)
    if name in COMPARE:
        body += _blocks(section["blocks"], small=True, site=site)
        for sub in section["subs"]:
            body += _sub(sub["name"]) + _metrics_table(sub["blocks"], site=site)
        return body
    body += _blocks(section["blocks"], small=small, site=site)
    for sub in section["subs"]:
        body += _sub(sub["name"]) + _blocks(sub["blocks"], small=small, site=site)
    return body


def render(md: str, *, footer: str = "", site: str = "") -> str:
    """The report as one HTML page. `site` is the workspace's own site address (`business.site`): a link there keeps
    its short label, and every other link shows its host; with no `site`, every link shows its host."""
    doc = parse(md)
    client, _, week = doc["title"].partition(": week ")
    main = [s for s in doc["sections"] if s["name"] not in BEHIND]
    behind = [s for s in doc["sections"] if s["name"] in BEHIND]
    masthead = (
        f'<tr><td style="background:{INK};padding:26px 28px 22px">'
        f'<div style="font:700 11px/1.2 {SANS};letter-spacing:.16em;text-transform:uppercase;color:{ACCENT}">'
        f'Weekly report{(" &middot; " + html.escape(week)) if week else ""}</div>'
        f'<div style="font:700 34px/1.1 {SERIF};color:{PAPER};padding:10px 0 8px">{html.escape(client)}</div>'
        + "".join(f'<div style="font:12px/1.5 {SANS};color:#d6d3d1">{_t(m, site)}</div>' for m in doc["meta"][:1])
        + "</td></tr>")
    body = _tiles_html(tiles(doc)) + "".join(_section(s, site=site) for s in main)
    if behind:
        body += (f'<div style="font:700 20px/1.2 {SERIF};color:{INK};margin:40px 0 4px">Behind the numbers</div>'
                 + "".join(_section(s, small=True, site=site) for s in behind))
    foot = (f'<tr><td style="border-top:1px solid {RULE};padding:14px 28px 26px;font:11px/1.5 {MONO};color:{MUTED}">'
            f'{_t(footer, site)}</td></tr>') if footer else ""
    return ('<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" '
            'content="width=device-width,initial-scale=1"><meta name="color-scheme" content="light"></head>'
            f'<body style="margin:0;padding:0;background:{PAPER}">'
            f'<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:{PAPER}">'
            f'<tr><td align="center" style="padding:24px 12px">'
            f'<table role="presentation" width="{WIDTH}" cellspacing="0" cellpadding="0" style="width:100%;'
            f'max-width:{WIDTH}px;background:{PAPER};border:1px solid {RULE};table-layout:fixed">{masthead}'
            f'<tr><td style="padding:24px 28px 8px;{WRAP}">{body}</td></tr>{foot}</table></td></tr></table></body></html>')
