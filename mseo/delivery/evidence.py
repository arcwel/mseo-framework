"""`mseo report evidence`: every figure of the customer version with its source, exact date range, read date and the
place on Google's own screen to check it (DoD criterion 4; docs/designs/report-delivery.md, section 12).
"""

from __future__ import annotations

import html as html_lib
from pathlib import Path

from mseo import fsutil, private_files
from mseo.delivery import customer
from mseo.runner import lock

WHERE = {
    "search_console": "Search Console > Performance > Search results; Date: Custom, start to end; the Total clicks, "
                      "Total impressions, Average CTR and Average position cards",
    "ga4": "Analytics > Reports > Acquisition > Traffic acquisition; the same dates; the totals row (Sessions, Engaged "
           "sessions, Key events); channels: the Session primary channel group rows",
    "google_ads": "Google Ads > Campaigns; the same dates; the totals row (Cost, Clicks, Conversions, Phone calls, "
                  "Cost / conv.); budget changes: Change history",
}
NOT_GOOGLE = "not on a Google screen: mseo's own check, not compared"
SOURCE_NAMES = {"search_console": "Search Console", "ga4": "Google Analytics (GA4)", "google_ads": "Google Ads",
                "ai_visibility": "AI answers (mseo's own check)", "site_audit": "Website check (mseo's own check)"}


def rows(ws, month: str, *, today) -> list[dict]:
    """One row per printed figure of the customer version, in the order it is printed."""
    rep = customer.build(ws, month, sentences=None, today=today)
    return [{"label": f.label, "printed": f.printed, "raw": f.raw, "source": f.source,
             "source_name": SOURCE_NAMES.get(f.source, f.source), "metric": f.metric, "start": f.period["start"],
             "end": f.period["end"], "tz": f.period["tz"], "as_of": f.as_of, "run_id": f.run_id, "google": f.google,
             "where": WHERE.get(f.source, NOT_GOOGLE) if f.google else NOT_GOOGLE} for f in rep.figures]


def _cell(value) -> str:
    return html_lib.escape("" if value is None else str(value))


def page(found: list[dict], *, title: str) -> str:
    """One page with one table; the `matches` column is left empty for the person doing the check."""
    heads = ("Figure", "Printed", "Source", "From", "To", "Time zone", "Read on", "Run", "Where on Google's screen",
             "Matches?")
    head = "".join(f"<th scope=\"col\">{_cell(h)}</th>" for h in heads)
    body = "".join(
        "<tr>" + "".join(f"<td>{_cell(r[k])}</td>" for k in
                         ("label", "printed", "source_name", "start", "end", "tz", "as_of", "run_id", "where"))
        + "<td></td></tr>" for r in found)
    return ("<!doctype html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
            f"<title>{_cell(title)}</title>"
            "<style>body{font:15px/1.4 system-ui,sans-serif;margin:24px;color:#111;background:#fff}"
            "table{border-collapse:collapse}th,td{border:1px solid #111;padding:6px 8px;text-align:left;"
            "vertical-align:top}</style></head><body>"
            f"<h1>{_cell(title)}</h1><p>Open each Google screen for the same dates and mark whether it matches. "
            "Rows that are not on a Google screen are not compared.</p>"
            f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></body></html>\n")


def write_private_page(path: Path, text: str) -> None:
    """The page at `path`, mode 0o600 and never through a symbolic link. Under the state folder it goes through
    private_files; elsewhere through fsutil.write_atomic, which refuses a link at the path or its temp file."""
    path = Path(path).expanduser()
    state = lock.state_dir()
    if state in path.parents:
        private_files.write_private_text(path, text, state, what="evidence pages")
        return
    fsutil.write_atomic(path, text, mode=0o600)
