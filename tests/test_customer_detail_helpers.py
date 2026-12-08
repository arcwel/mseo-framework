"""Helpers for test_customer_detail (not a test module of its own)."""

from __future__ import annotations

import datetime as dt

from mseo import workspace
from mseo.delivery import customer
from tests.fakes import FakeKeychain
from tests.test_report_delivery_acceptance import GOOD, MONTH, SLUG, ready


def built(root, tmp_path, monkeypatch):
    ready(root, tmp_path, monkeypatch)
    ws = workspace.open(SLUG, keychain=FakeKeychain())
    return ws, rebuild(ws)


def rebuild(ws, slots: dict | None = None):
    """The report from GOOD; `slots` replaces single sentences (a month with work on record needs its own
    summary.done: the fixed one stored for a month with none is dropped)."""
    return customer.build(ws, MONTH, sentences={"slots": {**GOOD, **(slots or {})}}, today=dt.date.today())


def section_text(rep, heading: str) -> str:
    sec = next((s for s in rep.sections if s.heading == heading), None)
    if sec is None:
        return ""
    return " ".join(str(i.text() if hasattr(i, "text") else i) for b in sec.blocks for i in b.items)
