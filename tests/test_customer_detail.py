"""The customer report's detail (November 2026 feedback): the AI questions that named the business, five plan
items with a reason and a measure, content waiting on the customer, notes that say something, and a site health
section with the checks behind it."""

from __future__ import annotations

import csv
import datetime as dt
import hashlib
import json

from mseo import report
from mseo.delivery import gate
from mseo.run import record
from tests.test_customer_detail_helpers import built, rebuild, section_text
from tests.test_report_delivery_acceptance import MONTH, mseo, ws_flags


# ---------------------------------------------------------------- AI questions

def _ai_week(ws, rows, *, tamper: bool = False, workspace: str | None = None):
    week = report.weeks_of_month(MONTH)[1]
    run_id = record.new_run_id("ai_visibility", now=dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc), rand="ab12")
    run = ws.path("data", "runs", run_id)
    run.mkdir(parents=True, exist_ok=True)
    fields = ["prompt", "engine", "answer_status", "mentioned", "cited", "position", "competitors"]
    with open(run / "answers.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
    sha = hashlib.sha256((run / "answers.csv").read_bytes()).hexdigest()
    started = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
    rec = record.build(run_id=run_id, workspace=workspace or ws.slug, source="ai_visibility", adapter="api",
                       identity=None, period=None, account_id_expected=None, account_id_seen=None,
                       seen_via="api:openseo.get_ai_visibility_tracker", status="ok",
                       complete={"value": True, "reason": None},
                       files=[{"path": "answers.csv", "sha256": sha, "rows": len(rows), "truncated": False}],
                       started=started, finished=started)
    record.write(run, rec)
    if tamper:
        with open(run / "answers.csv", "a") as fh:
            fh.write("best body shop near me,chatgpt,answered,True,False,1,\n")
    folder = ws.path("data", "weeks")
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{week}.json"
    data = json.loads(path.read_text()) if path.exists() else {"week": week, "sources": {}}
    data.setdefault("sources", {})["ai_visibility"] = {
        "status": "ok", "run_id": run_id, "complete": True, "metrics": {},
        "summary": {"answers": 4, "mentions": 2, "citations": 1}}
    path.write_text(json.dumps(data))
    return run_id


def _row(prompt, engine, mentioned, competitors="", status="answered"):
    return {"prompt": prompt, "engine": engine, "answer_status": status, "mentioned": str(mentioned),
            "cited": "False", "position": "1" if mentioned else "", "competitors": competitors}


ROWS = [_row("Who does insurance claims for collision repair in Fairfield?", "chatgpt", True),
        _row("Who does insurance claims for collision repair in Fairfield?", "gemini", True),
        _row("Best auto body shop in Fairfield", "chatgpt", False, "rivalbody.example; othershop.example"),
        _row("Best auto body shop in Fairfield", "gemini", False, "rivalbody.example"),
        _row("Dent repair cost", "gemini", True, status="error")]


def test_the_ai_section_lists_the_questions_that_named_the_business(root, tmp_path, monkeypatch):
    ws, _ = built(root, tmp_path, monkeypatch)
    _ai_week(ws, ROWS)
    rep = rebuild(ws)
    text = section_text(rep, "AI answers")
    assert '"Who does insurance claims for collision repair in Fairfield?" (named in 2 of 2 answers)' in text
    assert '"Best auto body shop in Fairfield" (named in 0 of 2 answers)' in text  # the gap list
    assert "Dent repair cost" not in text  # an answer that failed is not an answer
    assert not gate.text_problems(ws, render_text(rep))


def test_a_changed_answers_file_lists_no_questions(root, tmp_path, monkeypatch):
    ws, _ = built(root, tmp_path, monkeypatch)
    _ai_week(ws, ROWS, tamper=True)
    assert report.ai_questions(ws, MONTH) == []


def test_a_record_of_another_workspace_or_a_damaged_one_lists_no_questions(root, tmp_path, monkeypatch):
    ws, _ = built(root, tmp_path, monkeypatch)
    run_id = _ai_week(ws, ROWS, workspace="other")
    assert report.ai_questions(ws, MONTH) == []
    rec = ws.path("data", "runs", run_id, "record.json")
    rec.write_text(json.dumps({"run_id": "x", "files": [1]}))
    assert report.ai_questions(ws, MONTH) == []
    rebuild(ws)  # and the report still builds


def render_text(rep):
    from mseo.delivery import render
    return render.text(rep)


# ---------------------------------------------------------------- the plan

def test_the_plan_puts_operator_items_first_each_with_a_reason_and_a_measure(root, tmp_path, monkeypatch):
    ws, _ = built(root, tmp_path, monkeypatch)
    code, out = mseo(["report", "add-plan", *ws_flags("--what", "Install the new website form tracking",
                                                      "--why", "Form leads were not counted in November",
                                                      "--measure", "Form leads show in the December report")])
    assert code == 0, out
    _site_audit(ws)
    _ai_week(ws, ROWS)
    rep = rebuild(ws)
    plan = next(b for s in rep.sections if s.heading == "Next month plan" for b in s.blocks if b.kind == "ul").items
    assert 1 <= len(plan) <= 5
    assert plan[0].startswith("Install the new website form tracking.")
    assert "Why: Form leads were not counted in November." in plan[0]
    assert "How we will measure it: Form leads show in the December report." in plan[0]
    alt = next(p for p in plan if "47 images" in p)
    assert "Why:" in alt and "How we will measure it:" in alt
    assert any("Best auto body shop in Fairfield" in p for p in plan)  # an AI gap becomes an item
    assert "47" in rep.counts


def test_the_plan_holds_at_most_five_items(root, tmp_path, monkeypatch):
    ws, _ = built(root, tmp_path, monkeypatch)
    for n in range(6):
        code, out = mseo(["report", "add-plan", *ws_flags("--what", f"Task {chr(65 + n)}", "--why", "A reason",
                                                          "--measure", "A measure")])
        assert code == 0, out
    rep = rebuild(ws)
    plan = next(b for s in rep.sections if s.heading == "Next month plan" for b in s.blocks if b.kind == "ul").items
    assert len(plan) == 5


def test_add_plan_refuses_internal_words_and_a_dry_run_writes_nothing(root, tmp_path, monkeypatch):
    ws, _ = built(root, tmp_path, monkeypatch)
    code, out = mseo(["report", "add-plan", *ws_flags("--what", "Get the OEM pages approved", "--why", "x",
                                                      "--measure", "y")])
    assert code != 0 and "asks the customer to decide" in out
    code, out = mseo(["report", "add-note", *ws_flags("--text", "Lead counts return in December.", "--dry-run")])
    assert code == 0, out
    assert not ws.path("data", "reports", f"{MONTH}.extras.json").exists()


# ---------------------------------------------------------------- content

def _content(ws, entries):
    path = ws.file("content_log")
    log = json.loads(path.read_text()) if path.exists() else {}
    log.setdefault("articles", [])
    log.setdefault("gbp", [])
    for kind, e in entries:
        log[kind].append(e)
    path.write_text(json.dumps(log))


def test_content_waiting_on_the_customer_and_shared_this_month(root, tmp_path, monkeypatch):
    ws, _ = built(root, tmp_path, monkeypatch)
    _content(ws, [("articles", {"slug": "oem-honda", "title": "Honda certified collision repair", "status": "shared",
                                "date": f"{MONTH}-12", "shared_on": f"{MONTH}-12", "shape": "guide"}),
                  ("gbp", {"date": "2099-01-08", "headline": "our repair process, step by step",
                           "status": "scheduled", "shared_on": f"{MONTH}-20"})])
    rep = rebuild(ws, {"summary.done": "We sent you new pieces to look over."})  # work is on record now
    text = section_text(rep, "Content")
    assert "Waiting on your go-ahead" in text
    assert "Honda certified collision repair (sent to you on 12 " in text
    assert "our repair process, step by step" in text and "shared with you on 20 " in text
    assert "goes up on 8 January 2099" in text
    assert not gate.text_problems(ws, render_text(rep))


# ---------------------------------------------------------------- notes

def test_notes_drop_the_time_zone_line_and_carry_operator_notes(root, tmp_path, monkeypatch):
    ws, _ = built(root, tmp_path, monkeypatch)
    code, out = mseo(["report", "add-note", *ws_flags("--text", "We fixed form tracking on 5 December.")])
    assert code == 0, out
    rep = rebuild(ws)
    notes = section_text(rep, "Notes")
    assert "time zone" not in notes
    assert "We fixed form tracking on 5 December." in notes


# ---------------------------------------------------------------- site health

def _site_audit(ws, date="2026-12-05"):
    f = lambda level, check, detail, url="https://example.com/": {"level": level, "check": check, "url": url,  # noqa
                                                                  "detail": detail}
    audit = {"schema": "mseo.site-audit/1", "site": "https://example.com/", "date": date,
             "pages": [{"kind": "home", "url": "https://example.com/", "status": 200},
                       {"kind": "page", "url": "https://example.com/estimate/", "status": 200}],
             "findings": [f("fail", "image alt text", "47 image(s) without alt: a.jpg, b.jpg"),
                          f("warn", "title length", "67 chars, want 15-60"),
                          f("info", "internal links resolve", "11 checked, all resolve"),
                          f("info", "AI crawlers", "none blocked"),
                          f("info", "sitemap", "53 URL(s) in 6 file(s)"),
                          f("info", "http redirects to https", "301 -> https://example.com/"),
                          f("info", "www consistency", "301 -> https://example.com/"),
                          f("info", "Core Web Vitals", "unchecked (no PSI key)"),
                          f("info", "page size", "587554 bytes, 40 scripts")],
             "counts": {"fail": 1, "warn": 1, "info": 7}, "result": "fail"}
    folder = ws.path("data", "audits")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{date}-site.json").write_text(json.dumps(audit))


def test_site_health_shows_what_was_checked(root, tmp_path, monkeypatch):
    ws, _ = built(root, tmp_path, monkeypatch)
    _site_audit(ws)
    rep = rebuild(ws)
    text = section_text(rep, "Site health")
    for want in ("2 pages", "47 images have no description", "title of your home page is 67 characters",
                 "11 links", "53 pages", "secure address", "AI assistants"):
        assert want in text, want
    assert not gate.text_problems(ws, render_text(rep))


def test_site_health_never_prints_a_check_name_and_folds_per_page_rows(root, tmp_path, monkeypatch):
    ws, _ = built(root, tmp_path, monkeypatch)
    _site_audit(ws)
    path = ws.path("data", "audits", "2026-12-05-site.json")
    audit = json.loads(path.read_text())
    est = "https://example.com/estimate/"
    audit["findings"] += [
        {"level": "warn", "check": "robots.txt present", "url": "https://example.com/robots.txt", "detail": "HTTP 404"},
        {"level": "fail", "check": "image alt text", "url": est, "detail": "3 image(s) without alt: c.jpg"},
        {"level": "warn", "check": "title length", "url": est, "detail": "9 chars, want 15-60"},
        {"level": "fail", "check": "a check nobody named yet", "url": est, "detail": "x.example broke"},
        {"level": "fail", "check": "page loads", "url": est, "detail": "HTTP 500"}]
    path.write_text(json.dumps(audit))
    rep = rebuild(ws)
    text = section_text(rep, "Site health")
    assert "robots.txt" not in text and "x.example" not in text and "nobody named" not in text
    assert "Up to 47 images on a page have no description" in text and text.count("no description") == 1
    assert "title of your /estimate/ page is only 9 characters" in text
    assert "1 more check failed" in text and "did not load" in text
    assert not gate.text_problems(ws, render_text(rep))
    plan = next(b for s in rep.sections if s.heading == "Next month plan" for b in s.blocks if b.kind == "ul").items
    assert sum("alt text" in p for p in plan) == 1


def test_template_images_repeated_on_every_page_are_counted_once(root, tmp_path, monkeypatch):
    ws, _ = built(root, tmp_path, monkeypatch)
    _site_audit(ws)
    path = ws.path("data", "audits", "2026-12-05-site.json")
    audit = json.loads(path.read_text())
    for page in ("estimate/", "contact/"):
        audit["findings"].append({"level": "fail", "check": "image alt text", "url": f"https://example.com/{page}",
                                  "detail": "47 image(s) without alt: a.jpg"})
    path.write_text(json.dumps(audit))
    rep = rebuild(ws)
    text = section_text(rep, "Site health")
    assert "The same 47 images on all 3 pages we checked have no description" in text
    assert "141" not in text
    plan = next(b for s in rep.sections if s.heading == "Next month plan" for b in s.blocks if b.kind == "ul").items
    assert any("the 47 images your pages share" in p for p in plan)


def test_numbers_in_operator_plan_items_are_grounded(root, tmp_path, monkeypatch):
    ws, _ = built(root, tmp_path, monkeypatch)
    code, out = mseo(["report", "add-plan", *ws_flags("--what", "Add 7 answers to the FAQ page", "--why", "Asked often",
                                                      "--measure", "They are live")])
    assert code == 0, out
    assert "7" in rebuild(ws).counts


def test_add_plan_will_not_write_over_a_damaged_extras_file(root, tmp_path, monkeypatch):
    ws, _ = built(root, tmp_path, monkeypatch)
    path = ws.path("data", "reports", f"{MONTH}.extras.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json")
    code, out = mseo(["report", "add-note", *ws_flags("--text", "A note.")])
    assert code == 3 and "could not be read" in out
    assert path.read_text() == "{not json"
    rebuild(ws)  # the report still builds, without the lines


def test_the_report_build_is_unchanged_without_the_new_files(root, tmp_path, monkeypatch):
    ws, rep = built(root, tmp_path, monkeypatch)
    assert rep.month == MONTH and rep.today <= dt.date.today()


def test_a_single_checked_link_reads_in_the_singular(root, tmp_path, monkeypatch):
    ws, _ = built(root, tmp_path, monkeypatch)
    _site_audit(ws)
    path = ws.path("data", "audits", "2026-12-05-site.json")
    audit = json.loads(path.read_text())
    for f in audit["findings"]:
        if f["check"] == "internal links resolve":
            f["detail"] = "1 checked"
    path.write_text(json.dumps(audit))
    text = section_text(rebuild(ws), "Site health")
    assert "The 1 link we checked between your pages works." in text and "All 1 links" not in text
