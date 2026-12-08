"""The customer report never says work was done when none is on record (the November 2026 draft said "We kept your
ads and your listing up to date" above "We made no changes to your ads this month")."""

from __future__ import annotations

import datetime as dt
import json

from mseo import workspace
from mseo.browser import run as browser_run
from mseo.delivery import customer, draft, render
from tests.fakes import FakeKeychain
from tests.test_report_delivery_acceptance import GOOD, MONTH, SLUG, agent, mseo, ready, ws_flags

CLAIM = "We kept your ads and your listing up to date."
DONE_NONE = "We tracked your results this month; the figures are below."


def _ws():
    return workspace.open(SLUG, keychain=FakeKeychain())


def _text(ws, slots) -> str:
    return render.text(customer.build(ws, MONTH, sentences={"slots": slots}, today=dt.date.today()))


def _publish_an_article(ws) -> None:
    path = ws.file("content_log")
    log = json.loads(path.read_text()) if path.exists() else {}
    log.setdefault("articles", []).append(
        {"slug": "a-test-article", "title": "A test article", "status": "published", "date": f"{MONTH}-10"})
    path.write_text(json.dumps(log))


def test_with_no_work_on_record_what_we_did_is_the_fixed_sentence_whatever_was_written(root, tmp_path, monkeypatch):
    ready(root, tmp_path, monkeypatch)
    text = _text(_ws(), {**GOOD, "summary.done": CLAIM})
    assert CLAIM not in text and DONE_NONE in text
    assert GOOD["summary.improved"] in text and GOOD["summary.next"] in text  # the other slots keep their sentence


def test_with_work_on_record_what_we_did_keeps_its_sentence(root, tmp_path, monkeypatch):
    ready(root, tmp_path, monkeypatch)
    ws = _ws()
    _publish_an_article(ws)
    text = _text(ws, {**GOOD, "summary.done": "We published a new article for your site."})
    assert "We published a new article for your site." in text and DONE_NONE not in text


def test_the_prompt_no_longer_suggests_a_claim_for_a_slot_with_no_facts(root, tmp_path, monkeypatch):
    ready(root, tmp_path, monkeypatch)
    rep = customer.build(_ws(), MONTH, sentences=None, today=dt.date.today())
    prompt = " ".join(draft.prompt_for(rep).split())  # the prompt file wraps its lines
    assert "kept your" not in prompt and "up to date" not in prompt
    assert "Never say that something was done" in prompt
    assert "still return a short sentence for this key" in prompt  # the reply needs all four keys


def test_a_draft_stores_the_fixed_sentence_when_the_agent_claims_work_with_none_on_record(root, tmp_path, monkeypatch):
    ready(root, tmp_path, monkeypatch)
    ws = _ws()
    monkeypatch.setattr(browser_run, "subprocess_runner", agent({**GOOD, "summary.done": CLAIM}))
    result = draft.draft(ws, MONTH, replace=True)
    assert result.ok, result.problems
    stored = draft.load_sentences(ws, MONTH)["slots"]
    assert stored["summary.done"] == DONE_NONE and stored["summary.improved"] == GOOD["summary.improved"]
    assert CLAIM not in draft.preview_path(ws, MONTH).read_text()


def test_a_replaced_sentence_is_not_judged_so_show_reports_no_problem_for_it(root, tmp_path, monkeypatch, capsys):
    """An operator-written sentence with a number the report does not print would be refused if it were printed."""
    ready(root, tmp_path, monkeypatch)
    ws = _ws()
    draft.write_sentences(ws, MONTH, {**GOOD, "summary.done": "We fixed 9,871 broken links."}, written_by="operator",
                          now=dt.datetime.now(dt.timezone.utc))
    code, out = mseo(["report", "show", *ws_flags()])
    assert code == 0, out
    assert DONE_NONE in out and "9,871" not in out and "problem(s)" not in out


def test_a_stored_fixed_sentence_is_dropped_once_work_is_on_record_so_the_report_waits_for_a_new_draft(
        root, tmp_path, monkeypatch):
    ready(root, tmp_path, monkeypatch)
    ws = _ws()
    stored = {**GOOD, "summary.done": DONE_NONE}  # what a draft stored while nothing was on record
    assert DONE_NONE in _text(ws, stored)
    _publish_an_article(ws)
    text = _text(ws, stored)
    assert DONE_NONE not in text and "TODO: summary.done" in text
