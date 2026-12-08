"""Unit tests for report delivery beside the acceptance file: the gates, the renderer, the month file, the records."""

from __future__ import annotations

import dataclasses
import datetime as dt
import os
import stat

import pytest

from mseo import private_files, workspace
from mseo.delivery import customer, gate, render, store
from mseo.delivery import month as month_mod
from mseo.run import outcome
from tests.fakes import FakeKeychain
from tests.test_report_delivery_acceptance import GOOD, MONTH, SLUG, mseo, ready, ws_flags


def _ws():
    return workspace.open(SLUG, keychain=FakeKeychain())


def _built(root, tmp_path, monkeypatch):
    ready(root, tmp_path, monkeypatch)
    ws = _ws()
    return ws, customer.build(ws, MONTH, sentences={"slots": GOOD}, today=dt.date.today())


def test_month_file_is_the_calendar_month_in_the_workspace_zone(root, tmp_path, monkeypatch):
    ready(root, tmp_path, monkeypatch)
    data = month_mod.load_month(_ws(), MONTH)
    first, last = f"{MONTH}-01", data["period"]["end"]
    assert data["period"]["start"] == first and last.startswith(MONTH) and data["period"]["tz"] == "America/Los_Angeles"
    assert set(data["sources"]) == {"search_console", "ga4", "google_ads"}
    assert len({e["run_id"] for e in data["sources"].values()}) == 3


def test_number_grounding_signs_commas_and_percentages(root, tmp_path, monkeypatch):
    ws, rep = _built(root, tmp_path, monkeypatch)
    ok = lambda text: gate.sentence_problems(ws, rep, "summary.improved", text)  # noqa: E731
    assert ok("We saw 1,204 clicks.") == []
    assert ok("We saw +1,204 clicks.") == []
    assert ok("We saw 1204 clicks.")
    assert ok("Spend was 812.50 dollars.")
    assert ok("Spend was $812.50 this month.") == []
    assert ok("That is two clicks.")
    assert ok("See www.example.org")


def test_a_date_the_report_prints_may_be_repeated_but_an_invented_one_may_not(root, tmp_path, monkeypatch):
    ws, rep = _built(root, tmp_path, monkeypatch)
    printed = customer.PHRASES["plan.site_one"].format(date="25 November 2026")
    rep = dataclasses.replace(rep, slot_facts={**rep.slot_facts, "summary.next": [printed]})
    ok = lambda text: gate.sentence_problems(ws, rep, "summary.next", text)  # noqa: E731
    assert ok("Next we will fix the website problem found on 25 November 2026.") == []
    assert ok("Next we will fix it by 30 November 2026.")
    assert ok("Next we will fix the problem found on 25 November 2026 and 9,871 more.")
    assert ok("Fixed on 25 November 2026.5% better")  # a figure glued to a printed date is still checked


@pytest.mark.parametrize("line", ["Use `mseo report send` now", "see data/runs/x", "precheck_failed happened",
                                  "please approve this", "run --workspace fx", "visit https://other.example/x",
                                  "TODO: fill", "id 20261014T090000Z-fx-ab12"])
def test_the_text_gate_refuses_internal_words(root, tmp_path, monkeypatch, line):
    ws, _ = _built(root, tmp_path, monkeypatch)
    assert gate.text_problems(ws, line)


def test_the_text_gate_allows_the_customers_own_site_and_google(root, tmp_path, monkeypatch):
    ws, rep = _built(root, tmp_path, monkeypatch)
    site = ws.config["business"]["site"]
    assert gate.text_problems(ws, f"See {site}/a and https://www.google.com/maps and https://g.page/x") == []
    assert gate.text_problems(ws, render.text(rep)) == []


def test_text_and_html_are_deterministic_and_the_html_is_safe(root, tmp_path, monkeypatch):
    ws, rep = _built(root, tmp_path, monkeypatch)
    assert render.text(rep) == render.text(rep) and render.html(rep) == render.html(rep)
    page = render.html(rep)
    for banned in ("<img", "<script", "http://", "src="):
        assert banned not in page
    assert '<html lang="en">' in page and 'scope="row"' in page and "font-size:16px" in page
    assert render.text(rep).endswith("\n") and "\r" not in render.text(rep)


def test_every_color_pair_the_renderer_uses_meets_aa_contrast():
    assert all(render.contrast(fg, bg) >= 4.5 for fg, bg in render.TEXT_ON)


def test_html_escapes_text_from_files(root, tmp_path, monkeypatch):
    ws, rep = _built(root, tmp_path, monkeypatch)
    evil = customer.Section("X", (customer.Block("p", ("<b>&\"x\"</b>",)),))
    rep.sections.append(evil)
    assert "<b>" not in render.html(rep) and "&lt;b&gt;" in render.html(rep)


def test_private_bytes_keep_the_mode_and_refuse_a_link(tmp_path):
    root = tmp_path / "priv"
    path = root / "a" / "f.bin"
    private_files.write_private_bytes(path, b"\x00\x01", root)
    assert path.read_bytes() == b"\x00\x01" and stat.S_IMODE(path.stat().st_mode) == 0o600
    assert private_files.read_private_bytes(path) == b"\x00\x01"
    link = root / "a" / "l.bin"
    os.symlink(path, link)
    with pytest.raises(private_files.PrivateFileError):
        private_files.write_private_bytes(link, b"x", root)
    with pytest.raises(private_files.PrivateFileError):
        private_files.read_private_bytes(link)


def test_delivery_job_ids_sort_in_the_order_they_were_made():
    now = dt.datetime(2026, 11, 5, 15, tzinfo=dt.timezone.utc)
    ids = []
    for _ in range(5):
        ids.append(outcome.next_delivery_job_id(ids, now=now))
    assert ids == sorted(ids) and len(set(ids)) == 5 and all(outcome.is_delivery_job(i) for i in ids)


def test_status_and_evidence_read_the_records(root, tmp_path, monkeypatch):
    ready(root, tmp_path, monkeypatch)
    code, out = mseo(["report", "status", "--workspace", SLUG, "--month", MONTH])
    assert code == 0 and "month file" in out and "no" in out
    code, out = mseo(["report", "evidence", *ws_flags()])
    assert code == 0 and "Clicks from Google Search: 1,204" in out
    assert store.load_sent(_ws(), MONTH) is None


def test_status_refuses_workspace_and_all_together(root):
    code, _ = mseo(["report", "status", "--workspace", SLUG, "--all"])
    assert code == 3


# ---------------------------------------------------------------- the November 2026 check (2026-12-05)

def test_a_position_change_says_higher_or_lower_on_the_page_not_up_or_down():
    assert customer.delta_phrase(12.8, 9.0, "2026-10", metric="position") == " (lower on the page; was 9.0 in October)"
    assert customer.delta_phrase(8.1, 9.0, "2026-10", metric="position") == " (higher on the page; was 9.0 in October)"
    assert customer.delta_phrase(12.8, 9.0, "2026-10") == " (up 42.2% from October)"


def test_leads_print_as_whole_numbers():
    assert customer.whole(89.001577) == "89" and customer.whole(1204.6) == "1,205"


def test_the_weekly_ai_checks_are_reported(root, tmp_path, monkeypatch):
    ws, _ = _built(root, tmp_path, monkeypatch)
    monkeypatch.setattr(customer.report, "ai_answers", lambda w, m: {
        "answers": 80, "checks": 2, "mentioned_name_share": 0.2875, "cited_site_share": 0.325,
        "cited_profile_share": None})
    rep = customer.build(ws, MONTH, sentences={"slots": GOOD}, today=dt.date.today())
    ai = next(s for s in rep.sections if s.heading == "AI answers")
    text = " ".join(t for b in ai.blocks for t in b.items)
    assert "80 AI answers" in text and "28.7%" in text and "32.5%" in text
    assert {f.metric for f in rep.figures if f.source == "ai_visibility"} >= {"answers", "mentioned_name_share",
                                                                               "cited_site_share"}


def test_leads_are_left_out_when_the_tracking_gate_failed_in_the_month(root, tmp_path, monkeypatch):
    import json as _json
    from mseo import report as report_mod
    ws, before = _built(root, tmp_path, monkeypatch)
    labels = lambda rep: [ln.label for s in rep.sections if s.heading == "Ads" for b in s.blocks  # noqa: E731
                          if b.kind == "figures" for ln in b.items]
    assert "Leads from ads" in labels(before)
    week = report_mod.weeks_of_month(MONTH)[2]
    ws.path("data", "weeks").mkdir(parents=True, exist_ok=True)
    ws.path("data", "weeks", f"{week}.tracking.json").write_text(_json.dumps(
        {"status": "fail", "checks": [{"name": "one_primary_per_category", "status": "fail"}]}))
    rep = customer.build(ws, MONTH, sentences={"slots": GOOD}, today=dt.date.today())
    assert "Leads from ads" not in labels(rep) and "Cost per lead" not in labels(rep)
    assert "Calls from ads" in labels(rep)
    ads = next(s for s in rep.sections if s.heading == "Ads")
    assert any(customer.PHRASES["ads.leads_hidden"] in b.items for b in ads.blocks if b.kind == "p")
    assert not {f.metric for f in rep.figures} & {"conversions", "cost_per_conversion"}


def _gate_file(ws, week, checks):
    import json as _json
    ws.path("data", "weeks").mkdir(parents=True, exist_ok=True)
    ws.path("data", "weeks", f"{week}.tracking.json").write_text(_json.dumps({"status": "fail", "checks": checks}))


def test_leads_stay_when_the_gate_failed_on_a_check_that_does_not_count_leads(root, tmp_path, monkeypatch):
    from mseo import report as report_mod
    ws, _ = _built(root, tmp_path, monkeypatch)
    _gate_file(ws, report_mod.weeks_of_month(MONTH)[2], [{"name": "enhanced_conversions", "status": "fail"}])
    rep = customer.build(ws, MONTH, sentences={"slots": GOOD}, today=dt.date.today())
    assert "conversions" in {f.metric for f in rep.figures}


def test_the_month_after_a_hidden_month_shows_leads_without_a_comparison(monkeypatch):
    from types import SimpleNamespace
    hidden = {"2026-10"}
    monkeypatch.setattr(customer, "tracking_failed", lambda ws, month: month in hidden)
    src = SimpleNamespace(ws=None, month="2026-11", prev_month="2026-10", name="google_ads", period={}, as_of="x",
                          run_id="r", cur={"cost": 500.0, "clicks": 380, "conversions": 40.0, "calls": 46,
                                           "cost_per_conversion": 12.5},
                          prev={"cost": 480.0, "clicks": 330, "conversions": 89.0, "calls": 39,
                                "cost_per_conversion": 5.39})
    out = customer._Lines()
    customer._ads(src, out)
    by = {ln.label: ln for ln in out.lines["google_ads"]}
    assert by["Leads from ads"].delta == "" and not by["Leads from ads"].worse
    assert by["Cost per lead"].delta == "" and by["Calls from ads"].delta.startswith(" (up ")
    hidden.clear()
    out = customer._Lines()
    customer._ads(src, out)
    assert {ln.label: ln for ln in out.lines["google_ads"]}["Leads from ads"].worse  # compared again
