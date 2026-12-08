"""The gates on the customer version (docs/designs/report-delivery.md, section 5).

`sentence_problems` judges one slot's agent sentence, including number grounding: every number in it must be one mseo
printed in the same report. `text_problems` judges the whole customer text and refuses anything internal: class names,
ids, commands, paths, the workspace slug, a request to approve, a foreign link. Both are pure.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

from mseo import report
from mseo.content import wording
from mseo.delivery import urlcheck
from mseo.run import classes

MAX_SENTENCE = 300
MAX_LINE = 2000  # a longer line of customer text is refused unread: the address pattern is slow on huge lines
NUMBER_RE = re.compile(r"(?<![\d.])[+-]?\$?(?:\d[\d,]*(?:\.\d+)?|\.\d+)%?")  # '.5%' is a number too
# a date as the report prints it ('25 November 2026'); a sentence may repeat one only when a fact printed that date
DATE_RE = re.compile(r"\b\d{1,2} (?:January|February|March|April|May|June|July|August|September|October|November|"
                     r"December) \d{4}\b")
NUMBER_WORDS = re.compile(
    r"\b(?:two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|"
    r"eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand|million|dozen|half|"
    r"double|twice|triple|percent|per\s+cent|zero|one|once|first)\b", re.I)
URL_RE = re.compile(r"(?:https?://|\bwww\.)[^\s<>\"'`]+", re.I)
# a domain written with no scheme or www.: `name.tld`, `name.tld/path` (the tld is letters, so `3.5` and `e.g.` are not)
# Unicode-aware on purpose: a look-alike or IDN host is a domain too, and the strict check then refuses it. No `.`, `-`
# or `@` in the lookbehind, so `...evil.example/pay`, `-evil.example` and `name@evil.example` are all caught. An
# underscore or a hyphen next to the name is a boundary, not part of a word (`_evil.example`, `evil.example_/pay`); the
# tld may be punycode (`xn--90a3ac1x`); four dotted numbers are an IPv4 host, while `3.5` and `1.2.3` are not (security
# audit 2026-12-06).
_NAME = r"(?:[^\W_](?:[\w-]*[^\W_])?\.)+(?:[xX][nN]--(?:[^\W_]|-)*[^\W_]|[^\W\d_]{2,63})"
_IPV4 = r"(?:\d{1,3}\.){3}\d{1,3}"
BARE_RE = re.compile(rf"(?<![^\W_])(?:{_NAME}|{_IPV4})(?![^\W_])(?:/[^\s<>\"'`]*)?")
EMAIL_RE = re.compile(r"[^\s@<>]+@[^\s@<>]+")
DOT_LIKE = str.maketrans({"\u3002": ".", "\uff0e": ".", "\uff61": "."})
# The Google pages customer text may link: exact hosts (no `www.`), each with the paths of a Business Profile, a map or
# a review page ("" is every path of that host). Not a domain suffix: sites.google.com and docs.google.com hold pages
# anyone can publish, and `/url` on a Google host forwards to an address its writer chose (security audit 2026-12-06).
GOOGLE_PAGES = {"google.com": ("/maps",), "maps.google.com": ("",), "g.page": ("",),
                "search.google.com": ("/local/writereview",)}
GOOGLE_REDIRECT = "url"
TRAILING = ".,;:!?)]}'\""


@dataclass(frozen=True)
class Problem:
    line: int
    found: str
    why: str

    def text(self) -> str:
        return f"line {self.line}: '{self.found}' {self.why}"


# ---------------------------------------------------------------- numbers

def numbers(text: str) -> list[str]:
    return [m.group(0) for m in NUMBER_RE.finditer(text)]


def norm(token: str) -> str:
    """A number token as comparable text: no leading sign, no trailing comma; `$`, `%`, commas and decimals as
    written."""
    return token.lstrip("+-").rstrip(",")


def _variants(token: str) -> set[str]:
    """A printed '3.0%' also grounds '3%': a whole percentage is the same figure."""
    out = {norm(token)}
    if token.endswith(".0%"):
        out.add(norm(token)[:-3] + "%")
    return out


def grounded(rep, slot: str = "") -> set[str]:
    """The numbers a slot sentence may use: each printed figure, the percentage of each delta phrase, and the counts
    mseo made. Nothing is read back out of text with an account or file string in it."""
    out: set[str] = set()
    for fig in rep.figures:
        out |= _variants(fig.printed)
    for pct in rep.delta_pcts:
        out |= _variants(pct)
    return out | set(rep.counts)


# ---------------------------------------------------------------- one sentence

def _unfixable(ws) -> list[tuple[str, str]]:
    """The workspace's banned phrases that have no house replacement: the builder replaces the others itself."""
    return [(p, f) for p, f in wording.rules(ws) if f == wording.NO_REPLACEMENT]


def _hosts_in(text: str) -> list[str]:
    return [m.group(0) for m in URL_RE.finditer(text)]


def _fold(text: str) -> str:
    """NFKC, with the ideographic full stops (which NFKC leaves) turned into dots, as a browser reads them."""
    return unicodedata.normalize("NFKC", text).translate(DOT_LIKE)


def _addresses_in(line: str) -> list[str]:
    """Every link in a line, after NFKC: those with http(s):// or www., and bare `name.tld/path` domains."""
    line = _fold(line)
    found, spans = [], []
    for m in URL_RE.finditer(line):
        found.append(m.group(0))
        spans.append(m.span())
    for m in BARE_RE.finditer(line):
        if not any(a <= m.start() < b for a, b in spans):
            found.append(m.group(0))
    return found


def sentence_problems(ws, rep, slot: str, text) -> list[str]:
    """Why `text` may not stand in `slot`; [] when it may."""
    if not isinstance(text, str):
        return [f"{slot}: the sentence is not text"]
    out = []
    flat = report.one_line(text, limit=None)
    if "\n" in text or "\r" in text:
        out.append(f"{slot}: must be one line")
    if not 1 <= len(flat) <= MAX_SENTENCE:
        out.append(f"{slot}: must be 1 to {MAX_SENTENCE} characters, got {len(flat)}")
    if len(flat) > MAX_SENTENCE:
        return out  # refused already; the patterns below are slow on a huge line (pentest 2026-12-07, P2)
    lowered = _fold(flat).lower()
    for needle, why in (("http", "has a link"), ("www.", "has a link"), ("@", "has an address with @"),
                        ("`", "has a backtick"), ("mseo", "names the tool"), (report.TODO.lower(), "still has TODO:")):
        if needle in lowered:
            out.append(f"{slot}: {why} ('{needle}')")
    for m in BARE_RE.finditer(lowered):
        out.append(f"{slot}: has a web domain ('{m.group(0).rstrip(TRAILING)}')")
    for _, found, use in wording.check(flat, _unfixable(ws)):
        out.append(f"{slot}: banned wording '{found}'; use {use}")
    allowed = grounded(rep, slot)
    printed_dates = {d for facts in (getattr(rep, "slot_facts", None) or {}).values() for f in facts
                     for d in DATE_RE.findall(f)}
    # a printed date becomes a word, not a space, so a figure glued to it ('2026.5%') is still read as a number
    for token in numbers(DATE_RE.sub(lambda m: " date " if m.group(0) in printed_dates else m.group(0), flat)):
        if norm(token) not in allowed:
            out.append(f"{slot}: '{token}' is not a number this report prints")
    for m in NUMBER_WORDS.finditer(flat):
        out.append(f"{slot}: number word '{m.group(0)}' is not allowed; use a printed figure")
    return out


# ---------------------------------------------------------------- the whole text

def _words(name: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", name.lower()))


def _url_host(raw: str) -> str:
    """The host of a link as the strict check reads it; '' when the link is not a plain address."""
    return urlcheck.bare_host(raw.rstrip(TRAILING)) or ""


def _path_parts(raw: str) -> list[str]:
    """The path of a link whose host passed the strict check, as a server reads it: percent-decoded, split on `/`,
    empty parts dropped. So `//url` and `/%75rl` are both ['url']."""
    token = raw.rstrip(TRAILING)
    path = urlsplit(token if "://" in token else "http://" + token).path
    return [p for p in re.split(r"[/\\]", unquote(path)) if p]


def _google_page(host: str, raw: str) -> bool:
    """True when the link is one of GOOGLE_PAGES: never the `/url` redirector, never a path with a `.` or `..` part
    (a browser resolves `/maps/../url` to `/url`)."""
    prefixes = GOOGLE_PAGES.get(host)
    if prefixes is None:
        return False
    parts = _path_parts(raw)
    if any(p in (".", "..") for p in parts) or (parts and parts[0].lower() == GOOGLE_REDIRECT):
        return False
    path = "/" + "/".join(parts)
    return any(not prefix or path == prefix or path.startswith(prefix + "/") for prefix in prefixes)


def allowed_link(ws, raw: str) -> bool:
    """True for a plain address on the customer's own site or on one of the Google pages the report may link."""
    host = _url_host(raw).removeprefix("www.")
    if not host:
        return False
    return host == urlcheck.site_host(ws.config["business"]["site"]) or _google_page(host, raw)


def _slug_patterns(ws) -> list[tuple[re.Pattern, str]]:
    slug = re.escape(ws.slug)
    found = [(re.compile(rf"/{slug}(?![\w-])|(?<![\w-]){slug}/", re.I), "names the workspace"),
             (re.compile(rf"--workspace\s+{slug}(?![\w-])", re.I), "names the workspace")]
    if ws.slug not in _words(ws.config["business"]["name"]):
        found.append((re.compile(rf"(?<![\w-]){slug}(?![\w-])", re.I), "names the workspace"))
    return found


def _fixed_patterns() -> list[tuple[re.Pattern, str]]:
    keys = "|".join(re.escape(k) for k in sorted(classes.CLASSES, key=len, reverse=True))
    return [(re.compile(rf"(?<![\w])(?:{keys})(?![\w])", re.I), "is an internal class name"),
            (report.PRINTED["change"], "is a change id"), (report.PRINTED["batch"], "is a batch id"),
            (report.PRINTED["job"], "is a job id"),
            (re.compile(r"(?<![\w])mseo ", re.I), "is a command"), (re.compile("`"), "is a command quote"),
            (re.compile(r"~/"), "is a path"), (re.compile(r"(?<![\w])data/", re.I), "is a path"),
            (re.compile(r"\.json\b", re.I), "is a file name"), (re.compile(r"--[A-Za-z]"), "is a command flag"),
            (re.compile(r"(?<![\w])(?:approv|reject)", re.I), "asks the customer to decide"),
            (re.compile(re.escape(report.TODO)), "is a note nobody filled in")]


def text_problems(ws, text: str) -> list[Problem]:
    """Every refused thing in the customer text, with its line number."""
    patterns = _fixed_patterns() + _slug_patterns(ws)
    out: list[Problem] = []
    for n, line in enumerate(text.splitlines(), 1):
        if len(line) > MAX_LINE:
            out.append(Problem(n, line[:40], f"is a line of over {MAX_LINE} characters, too long to check"))
            continue
        for pattern, why in patterns:
            for m in pattern.finditer(line):
                out.append(Problem(n, m.group(0), why))
        for mail in EMAIL_RE.findall(_fold(line)):
            if urlcheck.email_host(mail.rstrip(TRAILING)) != urlcheck.site_host(ws.config["business"]["site"]):
                out.append(Problem(n, mail.rstrip(TRAILING), "is an e-mail address that is not the customer's own"))
        for raw in _addresses_in(line):
            if not allowed_link(ws, raw):
                out.append(Problem(n, raw.rstrip(TRAILING), "is a link to a site that is not the customer's own"))
    for line, found, use in wording.check(text, _unfixable(ws)):
        out.append(Problem(line, found, f"is banned wording; use {use}"))
    return out
