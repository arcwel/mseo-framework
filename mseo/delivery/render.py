"""Rendering the customer version (docs/designs/report-delivery.md, section 6): the canonical text, the HTML email
and the PDF. The text is what the approval hashes; the HTML and the PDF are made from the same model.

The HTML is a single column, 16 px text, inline styles, no image, script or remote resource, every text through
`html.escape`, and links only for web addresses on the customer's own site. Colors and fonts are the report_html
palette until DESIGN.md's "Customer report" section has its own.
"""

from __future__ import annotations

import html as html_lib
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from mseo import agentenv, private_files
from mseo.delivery import urlcheck
from mseo.delivery.customer import Block, CustomerReport, FigureLine
from mseo.report_html import ACCENT, CARD, INK, MUTED, PAPER, SANS, SERIF
from mseo.runner import lock

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
MAX_PDF_BYTES = 2 * 1024 * 1024
PDF_TIMEOUT_S = 60
WIDTH = 640
URL = re.compile(r"https?://[^\s<>\"']+")
URL_TRAIL = ".,;:)'\""
PAGE_OBJECT = re.compile(rb"/Type\s*/Page(?![A-Za-z])")


class RenderError(Exception):
    """The PDF could not be made, or what Chrome wrote is not an acceptable PDF. Maps to exit 3."""


@dataclass(frozen=True)
class PdfInfo:
    sha256: str
    pages: int
    size: int


# ---------------------------------------------------------------- text

def _block_text(block: Block) -> str:
    if block.kind == "ul":
        return "\n".join(f"- {item}" for item in block.items)
    if block.kind == "figures":
        return "\n".join(item.text() for item in block.items)
    return "\n".join(block.items)


def text(rep: CustomerReport) -> str:
    """The customer text: headings on their own line, bullets as `- `, figures as `label: value` lines. LF line
    endings and one final newline."""
    parts = [rep.title, rep.period_line, *([rep.correction_line] if rep.correction_line else [])]
    for section in rep.sections:
        parts.append(section.heading)
        parts += [_block_text(b) for b in section.blocks]
    return "\n\n".join(parts) + "\n"


# ---------------------------------------------------------------- html

TEXT_ON = ((INK, PAPER), (INK, CARD), (MUTED, PAPER), (MUTED, CARD), (ACCENT, CARD), (ACCENT, PAPER))  # token pairs used


def _luminance(hex_color: str) -> float:
    def channel(v: int) -> float:
        c = v / 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (int(hex_color[i:i + 2], 16) for i in (1, 3, 5))
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def contrast(foreground: str, background: str) -> float:
    """The WCAG contrast ratio of two #rrggbb colors."""
    a, b = sorted((_luminance(foreground), _luminance(background)), reverse=True)
    return (a + 0.05) / (b + 0.05)


def _e(value: str) -> str:
    return html_lib.escape(str(value), quote=True)


def _linked(value: str, host: str) -> str:
    """Escaped text, with each web address on the customer's own site turned into a link."""
    out, last = [], 0
    for m in URL.finditer(value):
        url = m.group(0).rstrip(URL_TRAIL)
        own = (urlcheck.strict_host(url) or "").removeprefix("www.")
        if not host or own != host:
            continue
        out += [_e(value[last:m.start()]), f'<a href="{_e(url)}" style="color:{INK}">{_e(url)}</a>']
        last = m.start() + len(url)
    return "".join(out) + _e(value[last:])


def _p(value: str, host: str) -> str:
    return f'<p style="margin:0 0 12px">{_linked(value, host)}</p>'


def _ul(items, host: str) -> str:
    rows = "".join(f'<li style="margin:0 0 6px">{_linked(i, host)}</li>' for i in items)
    return f'<ul style="margin:0 0 12px;padding-left:20px">{rows}</ul>'


def _figure_row(line: FigureLine) -> str:
    delta = _e(line.delta.strip())
    if delta and line.worse:
        delta = f'<span style="color:{ACCENT}">{delta}</span>'
    return (f'<tr><th scope="row" style="text-align:left;font-weight:400;padding:8px 8px 8px 0;'
            f'border-bottom:1px solid {INK}">{_e(line.label)}</th>'
            f'<td style="padding:8px 0;border-bottom:1px solid {INK};font-variant-numeric:tabular-nums">'
            f'{_e(line.value)} <span style="color:{MUTED}">{delta}</span></td></tr>')


def _figures(items) -> str:
    rows = "".join(_figure_row(i) for i in items)
    return (f'<table style="border-collapse:collapse;width:100%;margin:0 0 12px;border-top:1px solid {INK}">'
            f"<tbody>{rows}</tbody></table>")


def _h2(value: str) -> str:
    return (f'<h2 style="font-family:{SERIF};font-size:20px;line-height:1.3;margin:28px 0 8px;font-weight:700">'
            f"{_e(value)}</h2>")


def _block_html(block: Block, host: str) -> str:
    if block.kind == "ul":
        return _ul(block.items, host)
    if block.kind == "figures":
        return _figures(block.items)
    return "".join(_p(i, host) for i in block.items)


def html(rep: CustomerReport) -> str:
    """The complete HTML document for the email and the PDF. The same model gives the same bytes."""
    host = rep.site_host
    body = [f'<h1 style="font-family:{SERIF};font-size:28px;line-height:1.25;margin:0 0 16px">{_e(rep.title)}</h1>',
            f'<p style="margin:0 0 8px;padding:10px 12px;border:1px solid {INK};background:{CARD}">'
            f"{_e(rep.period_line)}</p>"]
    if rep.correction_line:
        body.append(f'<p style="margin:0 0 8px;padding:10px 12px;border:1px solid {ACCENT};background:{CARD}">'
                    f"{_e(rep.correction_line)}</p>")
    for section in rep.sections:
        body.append(_h2(section.heading))
        body += [_block_html(b, host) for b in section.blocks]
    return ("<!doctype html>\n"
            '<html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f"<title>{_e(rep.title)}</title></head>\n"
            f'<body style="margin:0;background:{PAPER};color:{INK};font-family:{SANS};font-size:16px;line-height:1.5">'
            f'<div style="max-width:{WIDTH}px;margin:0 auto;padding:24px 16px">\n'
            + "\n".join(body) + "\n</div></body></html>\n")


# ---------------------------------------------------------------- pdf

def _scratch_folder() -> Path:
    root = lock.state_dir() / "delivery"
    folder = root / "tmp"
    private_files.private_dir(folder, root, what="delivery files")
    return Path(tempfile.mkdtemp(dir=folder))


def pdf(html_text: str, *, chrome: str = CHROME, run=subprocess.run) -> tuple[bytes, PdfInfo]:
    """The PDF of `html_text` from headless Chrome: (bytes, PdfInfo). Chrome gets a throwaway profile folder and the
    allowlisted environment; nothing is written outside the private scratch folder, which is deleted. The output must
    start with `%PDF-` and be at most 2 MB."""
    try:
        scratch = _scratch_folder()
    except (OSError, private_files.PrivateFileError) as exc:
        raise RenderError(f"no private folder for the PDF: {exc}") from exc
    try:
        source, out = scratch / "report.html", scratch / "out.pdf"
        source.write_text(html_text, encoding="utf-8")
        argv = [chrome, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
                "--disable-extensions", "--disable-background-networking", f"--user-data-dir={scratch / 'profile'}",
                "--no-pdf-header-footer", f"--print-to-pdf={out}", source.as_uri()]
        try:
            proc = run(argv, env=agentenv.allowlisted(), timeout=PDF_TIMEOUT_S, capture_output=True, text=True,
                       check=False, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RenderError(f"Chrome ({chrome}) could not make the PDF: {type(exc).__name__}: {exc}") from exc
        if proc.returncode != 0:
            raise RenderError(f"Chrome ({chrome}) exited {proc.returncode}: {(proc.stderr or '')[-200:]}")
        try:
            data = out.read_bytes()
        except OSError as exc:
            raise RenderError(f"Chrome ({chrome}) wrote no PDF: {exc}") from exc
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    if not data.startswith(b"%PDF-"):
        raise RenderError(f"Chrome ({chrome}) wrote something that is not a PDF")
    if len(data) > MAX_PDF_BYTES:
        raise RenderError(f"the PDF is {len(data)} bytes; the limit is {MAX_PDF_BYTES}")
    import hashlib

    return data, PdfInfo(sha256=hashlib.sha256(data).hexdigest(), pages=len(PAGE_OBJECT.findall(data)), size=len(data))
