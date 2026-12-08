"""The week's Scripts Sheet tables, read back from the latest ok Google Ads run that holds them all.

Every file must still match its sha256 in the run record. Numbers come back typed (the adapter wrote them as
currency units and plain numbers); text stays text. The script's optional tabs (applied_log, _errors) come along
under their names when the run holds them. A Google Ads API run's extra columns (google_ads_api.API_EXTRA: the
resource names) are kept; a Sheet run's rows carry them empty."""

from __future__ import annotations

import io
import csv
from pathlib import Path

from mseo.adapters import google_ads_api as api
from mseo.adapters import google_ads_sheet as sheet
from mseo.fsutil import sha256_file
from mseo.run import record as record_mod
from mseo import fsutil


class NoTables(Exception):
    """No ok run of the week holds the sheet tables. Maps to exit 3."""


def _typed(name: str, row: dict) -> dict:
    """The table's columns, typed, then the API_EXTRA columns an API run adds (the resource names `actions propose`
    targets); a Sheet run has none, so they come back empty and its proposals are not appliable."""
    out = {}
    for _, col, kind in sheet.ALL_TABLES[name] + api.API_EXTRA.get(name, []):
        v = row.get(col)
        if kind in sheet.NUMERIC_KINDS:
            out[col] = None if v in (None, "") else float(v)
        else:
            out[col] = v if v is not None else ""
    return out


def read_table(path: Path, name: str) -> list[dict]:
    text = fsutil.read_regular_text(Path(path))
    return [_typed(name, r) for r in csv.DictReader(io.StringIO(text, newline=""))]


def load_week(ws, week: str, *, need: str | None = None) -> dict:
    """{"run_id", "period", "week", "tables": {name: rows}} for the latest ok google_ads run of the week that holds
    every sheet table with a matching hash, and the optional table `need` when given (a Google Ads API run holds
    none of the script's optional tabs, so a reader that needs one gets the newest Sheet run that does)."""
    period = record_mod.week_period(week, ws.config["timezone"])
    mine = sorted((r for r in record_mod.load_all(ws) if r["source"] == sheet.SOURCE and r["status"] == "ok" and r.get("period")
                   and (r["period"]["start"], r["period"]["end"]) == (period["start"], period["end"])),
                  key=lambda r: r["started"])
    why = f"no ok {sheet.SOURCE} run for {week} holds the sheet tables; run `mseo pull --workspace {ws.slug} --source " \
          f"{sheet.SOURCE} --week {week}` with accounts.{sheet.SOURCE}.scripts_sheet_id set"
    for rec in reversed(mine):
        tables = {}
        for name, file in {**sheet.TABLE_FILES, **sheet.OPTIONAL_FILES}.items():
            entry = next((f for f in rec["files"] if f["path"] == file), None)
            if entry is None and name in sheet.OPTIONAL_TABLES:
                continue
            path = ws.path("data", "runs", rec["run_id"], file)
            if entry is None or not path.is_file() or sha256_file(path, cap=fsutil.FILE_LIMIT) != entry["sha256"]:
                break
            tables[name] = read_table(path, name)
        else:
            if need and need not in tables:
                continue
            return {"run_id": rec["run_id"], "period": period, "week": week, "tables": tables,
                    "complete": bool(rec["complete"]["value"])}
    raise NoTables(why)
