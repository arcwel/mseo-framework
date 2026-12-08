"""AI visibility from OpenSEO's weekly tracker: the week's scheduled check read through the local server's free tools,
answers.csv and summary.csv with an api run record, then the week file, the weekly report and the monthly report."""

import csv
import json

import pytest

from mseo import report as month_report
from mseo import week, week_report, workspace
from mseo.adapters import ai_visibility
from mseo.runner import weekly
from tests.conftest import FX
from tests.fakes import FakeKeychain
from tests.test_export_pull import W44  # 2026-10-26..2026-11-01

PROJECT = FX["accounts"]["open_seo"]["id"]
IN_WEEK, MANUAL, LATER = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222", \
    "33333333-3333-4333-8333-333333333333"


def _row(prompt, engine, mentioned, cited, competitors=(), status="answered"):
    brands = [{"name": "Fixture Body Shop", "domain": "body-shop.example", "own": True, "mentioned": mentioned,
               "cited": cited, "firstMention": 1 if mentioned else None}]
    brands += [{"name": c, "domain": c, "own": False, "mentioned": True, "cited": False, "firstMention": 2}
               for c in competitors]
    return {"prompt": prompt, "topic": "Local", "branded": False, "engine": engine, "status": "completed",
            "brands": brands, "answerStatus": status, "citationCount": 3, "error": None}


ROWS = [_row("best body shop in town", "chatgpt", True, False, ["rival.example"]),
        _row("best body shop in town", "gemini", True, True),
        _row("bumper repair in town", "chatgpt", False, False, ["rival.example", "other.example"]),
        _row("bumper repair in town", "gemini", False, False, status="no_answer")]


class FakeOpenSeo:
    """The local OpenSEO MCP tools: the tracker (with its recent runs) and one run's results, paged by cursor."""

    def __init__(self, *, project=PROJECT, configured=True, runs=None, rows=ROWS, page=None):
        self.project, self.configured, self.rows, self.page, self.calls = project, configured, rows, page, []
        self.runs = runs if runs is not None else [
            {"id": LATER, "status": "completed", "trigger": "scheduled", "createdAt": "2026-11-07T05:37:00.000Z"},
            {"id": MANUAL, "status": "completed", "trigger": "manual", "createdAt": "2026-10-31T03:00:00.000Z"},
            {"id": IN_WEEK, "status": "completed", "trigger": "scheduled", "createdAt": "2026-10-31T05:37:00.000Z"}]

    def __call__(self, tool, args):
        self.calls.append((tool, args))
        assert tool in ai_visibility.FREE_TOOLS, tool  # never a tool that spends credits
        if tool == "get_ai_visibility_tracker":
            tracker = {"id": self.project, "projectId": self.project, "enabled": True} if self.configured else None
            return {"status": "success", "data": {"configured": self.configured, "tracker": tracker,
                                                  "engines": ["chatgpt", "gemini"], "recentRuns": self.runs}}
        assert args["runId"] == IN_WEEK and args["branded"] == "neutral"
        start = int(args.get("cursor") or 0)
        size = self.page or len(self.rows)
        got = self.rows[start:start + size]
        nxt = str(start + size) if start + size < len(self.rows) else None
        return {"status": "success", "data": {"runId": args["runId"], "rows": got, "nextCursor": nxt,
                                              "coverage": {"expected": 4, "completed": 4, "failed": 0, "pending": 0,
                                                           "noAnswer": 1}}}


@pytest.fixture
def ws(root, monkeypatch):
    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    return workspace.open("fx", keychain=FakeKeychain())


def read(ws, rec, name):
    with ws.path("data", "runs", rec["run_id"], name).open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def test_the_week_s_scheduled_check_is_read_and_summarised(ws):
    fake = FakeOpenSeo(page=1)
    code, rec, line = ai_visibility.pull(ws, W44, call=fake)
    assert code == 0 and rec["status"] == "ok", line
    assert (rec["adapter"], rec["identity"], rec["account_id_seen"]) == ("api", None, PROJECT)
    assert rec["complete"] == {"value": True, "reason": None}
    summary = {r["metric"]: r["value"] for r in read(ws, rec, "summary.csv")}
    assert summary["answers"] == "3" and summary["mentions"] == "2" and summary["citations"] == "1"
    assert summary["mention_rate"] == "0.6667" and summary["citation_rate"] == "0.3333"
    assert summary["mentions_chatgpt"] == "1" and summary["answers_gemini"] == "1"
    answers = read(ws, rec, "answers.csv")
    assert len(answers) == 4 and answers[2]["competitors"] == "rival.example; other.example"
    assert sum(1 for t, _ in fake.calls if t == "get_ai_visibility_results") == 4  # paged one row at a time


def test_a_week_without_a_scheduled_check_is_empty_and_keeps_no_files(ws):
    runs = [{"id": MANUAL, "status": "completed", "trigger": "manual", "createdAt": "2026-10-31T03:00:00.000Z"}]
    code, rec, _ = ai_visibility.pull(ws, W44, call=FakeOpenSeo(runs=runs))
    assert code == 0 and rec["status"] == "empty" and rec["files"] == []
    assert "no scheduled AI check" in rec["complete"]["reason"]


def test_no_tracker_is_empty_with_the_reason(ws):
    code, rec, _ = ai_visibility.pull(ws, W44, call=FakeOpenSeo(configured=False))
    assert rec["status"] == "empty" and "no AI visibility tracker" in rec["complete"]["reason"]


def test_a_tracker_for_another_project_is_wrong_account(ws):
    code, rec, _ = ai_visibility.pull(ws, W44, call=FakeOpenSeo(project="99999999-9999-4999-8999-999999999999"))
    assert code == 1 and rec["status"] == "wrong_account" and rec["files"] == []


def test_an_unreachable_server_is_an_error_record(ws):
    def down(tool, args):
        raise ai_visibility.OpenSeoUnavailable("connection refused")
    code, rec, _ = ai_visibility.pull(ws, W44, call=down)
    assert code == 1 and rec["status"] == "error" and "connection refused" in rec["error"]


def test_the_week_file_carries_the_rates_and_the_report_compares_them(ws):
    ai_visibility.pull(ws, W44, call=FakeOpenSeo())
    entry = week.assemble(ws, "2026-W44")["sources"]["ai_visibility"]
    assert entry["status"] == "ok" and entry["summary"]["mention_rate"] == pytest.approx(0.6667)
    data = {"sources": {"ai_visibility": entry}}
    prev = {"sources": {"ai_visibility": {"status": "ok", "metrics": {}, "summary": {
        "answers": 4, "mentions": 1, "citations": 1, "mention_rate": 0.25, "citation_rate": 0.25}}}}
    text = "\n".join(week_report.compare_section(data, prev, "2026-W43"))
    assert "### AI answers" in text
    assert "AI answers that name the business: 66.7% (last week 25.0%, +41.7 points, better)" in text
    assert "By engine: ChatGPT 1 of 2 named, Gemini 1 of 1 named" in text


def test_a_week_with_no_check_says_so_in_the_report(ws):
    data = {"sources": {"ai_visibility": {"status": "ok", "metrics": {}, "complete": True,
                                          "complete_reason": None}}}
    text = "\n".join(week_report.compare_section(data, None, "2026-W43"))
    assert "- AI answers: not available" in text and "Profile performance" not in text


def test_workspaces_with_open_seo_pull_ai_visibility_after_it(ws):
    assert week.week_sources(ws)[-2:] == ["open_seo", "ai_visibility"]
    assert "ai_visibility" in weekly.default_pulls() and "ai_visibility" in weekly.NO_BROWSER


def test_the_monthly_report_totals_the_weeks_checks(ws):
    def wk(label, start, end, answers, mentions, citations):
        folder = ws.path("data", "weeks")
        folder.mkdir(parents=True, exist_ok=True)
        summary = {"answers": answers, "mentions": mentions, "citations": citations}
        (folder / f"{label}.json").write_text(json.dumps({
            "schema_version": "mseo.week/1", "workspace": "fx", "week": label,
            "period": {"start": start, "end": end, "tz": "UTC"}, "assembled": "x",
            "sources": {"ai_visibility": {"status": "ok", "metrics": {}, "summary": summary}}}))
    wk("2026-W45", "2026-11-02", "2026-11-08", 40, 10, 4)
    wk("2026-W46", "2026-11-09", "2026-11-15", 40, 14, 6)
    ai = month_report.ai_answers(ws, "2026-11")
    assert (ai["answers"], ai["mentioned_name_share"], ai["cited_site_share"]) == (80, 0.3, 0.125)
    text = "\n".join(month_report.ai_section(ai))
    assert "Of 80 AI answers checked" in text and "30.0% mentioned the business by name" in text
