"""`mseo week report`: one markdown page from whatever the week's commands wrote; gaps are named, never zero."""

import datetime as dt
import json
import re

from mseo import cli, week, week_report, workspace
from mseo import report as month_report
from tests.fakes import FakeKeychain
from tests.test_week import GA4, SC_DATES, _run

W = "2026-W44"
TODAY = dt.date(2026, 11, 7)


def _ws(root):
    return workspace.open("fx", keychain=FakeKeychain())


def test_report_names_every_gap_and_every_file_it_read(root):
    ws = _ws(root)
    _run(ws, "search_console", "ok", {"dates.csv": (["date", "clicks", "impressions", "ctr", "position"], SC_DATES)})
    _run(ws, "ga4", "ok", {"traffic.csv": (["date", "channel", "sessions", "totalUsers", "engagedSessions", "keyEvents"], GA4)})
    week.assemble(ws, W)
    weeks = ws.path("data", "weeks")
    (weeks / f"{W}.shadow.json").write_text(json.dumps({"status": "fail", "rows": [
        {"source": "ga4", "metric": "sessions", "ours": 12, "page": 13, "ok": False, "note": "exact"}]}))
    (weeks / f"{W}.ads-audit.json").write_text(json.dumps({"checks": [
        {"name": "wasted_spend", "status": "fail", "detail": "2 terms"}, {"name": "call_asset", "status": "pass", "detail": ""}]}))
    text = week_report.report(ws, W, today=TODAY)
    assert "| search_console | ok |" in text and "| ga4 | ok |" in text
    assert "| google_ads | not available |" in text and " 0 |" not in text.split("## Sources")[1].split("## Shadow")[0]
    assert "result: **fail**" in text and "ga4 sessions: ours 12, page 13" in text
    assert "tracking gate: not run" in text and "audit: not run on this week's Ads pull" in text  # no Ads pull this week
    assert "none (mseo actions propose)" in text and "not run (mseo content topics)" in text
    assert "awaiting approval:" in text and "article good-article: check not checked" in text
    assert "not run (mseo site audit)" in text


def test_cli_writes_the_report_file(root, capsys):
    ws = _ws(root)
    _run(ws, "ga4", "ok", {"traffic.csv": (["date", "channel", "sessions", "totalUsers", "engagedSessions", "keyEvents"], GA4)})
    week.assemble(ws, W)
    assert cli.main(["week", "report", "--workspace", "fx", "--week", W], keychain=FakeKeychain()) == 0
    out = ws.path("data", "weeks", f"{W}.report.md")
    assert out.is_file() and out.read_text().startswith("# ")
    assert "week 2026-W44" in capsys.readouterr().out


def test_no_week_file_is_could_not_run(root, capsys):
    assert cli.main(["week", "report", "--workspace", "fx", "--week", W], keychain=FakeKeychain()) == 3


def test_the_report_ends_with_what_is_missing_and_how_to_fix_it(root):
    from mseo.runner import weekly
    from tests.test_week import NOW, PERIOD

    ws = _ws(root)
    _run(ws, "ga4", "ok", {"traffic.csv": (["date", "channel", "sessions", "totalUsers", "engagedSessions", "keyEvents"], GA4)})
    weekly._skip_record(ws, "business_profile", "no_access", "no Manager grant", PERIOD, None, NOW)
    week.assemble(ws, W)
    text = week_report.report(ws, W, today=TODAY)
    missing = text.split("## Missing this week")[1]
    assert text.rstrip().endswith(missing.rstrip())  # the last section
    lines = [line for line in missing.splitlines() if line.startswith("- ")]
    assert any(line.startswith("- business_profile: no_access:") and "Grant it access" in line for line in lines)
    assert any(line.startswith("- open_seo: not_run:") for line in lines)
    assert any(line.startswith("- search_console:") for line in lines) and not any("ga4" in line for line in lines)
    assert "{" not in missing


def test_nothing_missing_says_so(root):
    ws = _ws(root)
    weeks = ws.path("data", "weeks")
    weeks.mkdir(parents=True)
    data = {"schema_version": "mseo.week/1", "workspace": "fx", "week": W,
            "period": {"start": "2026-10-26", "end": "2026-11-01", "tz": "UTC"}, "assembled": "x",
            "sources": {"ga4": {"status": "ok", "run_id": "r", "metrics": {}}}}
    (weeks / f"{W}.json").write_text(json.dumps(data))
    assert "## Missing this week\n\nnothing: every source was pulled" in week_report.report(ws, W, today=TODAY)


# ---------------------------------------------------------------- first-customer W45 review, 2026-11-15

RANK_FIELDS = ["keyword", "position", "previous", "url", "local_pack", "map_pack", "maps", "as_of", "maps_as_of"]
RANKS = [{"keyword": "auto body shop", "position": 2, "previous": 3, "url": "", "local_pack": "", "map_pack": 1, "maps": 4,
          "as_of": "2026-10-31", "maps_as_of": ""},
         {"keyword": "collision repair", "position": 8, "previous": "", "url": "", "local_pack": "", "map_pack": "",
          "maps": "", "as_of": "2026-10-31", "maps_as_of": ""},
         {"keyword": "dent repair", "position": "", "previous": "", "url": "", "local_pack": "", "map_pack": "",
          "maps": "", "as_of": "2026-10-31", "maps_as_of": ""}]
LOC_FIELDS = ["id", "name", "address", "verification"]


def _incomplete(ws, run_id, reason):
    path = ws.path("data", "runs", run_id, "record.json")
    rec = json.loads(path.read_text())
    rec["complete"] = {"value": False, "reason": reason}
    path.write_text(json.dumps(rec))


def test_the_shadow_line_shows_our_value_from_the_shadow_file(root):
    ws = _ws(root)
    _run(ws, "ga4", "ok", {"traffic.csv": (["date", "channel", "sessions", "totalUsers", "engagedSessions", "keyEvents"], GA4)})
    week.assemble(ws, W)
    (ws.path("data", "weeks") / f"{W}.shadow.json").write_text(json.dumps({"status": "pass", "rows": [
        {"source": "google_ads", "metric": "clicks", "mseo": 63, "page": None, "ok": None, "note": "the page shows no total"}]}))
    text = week_report.report(ws, W, today=TODAY)
    assert "google_ads clicks: ours 63, page not available (the page shows no total)" in text


def test_rankings_and_the_listing_are_summarised_and_an_incomplete_source_says_why(root):
    ws = _ws(root)
    rid = _run(ws, "open_seo", "ok", {"rankings.csv": (RANK_FIELDS, RANKS)})
    _incomplete(ws, rid, "1 of 3 keywords not checked")
    _run(ws, "business_profile", "ok", {"locations.csv": (LOC_FIELDS, [
        {"id": "1", "name": "Shop", "address": "on file", "verification": "Verified"}])})
    data = week.assemble(ws, W)
    seo = data["sources"]["open_seo"]
    assert seo["metrics"] == {} and seo["complete_reason"] == "1 of 3 keywords not checked"
    assert seo["summary"] == {"keywords": 3, "ranked": 2, "top_3": 1, "top_10": 2, "in_map_pack": 1}
    assert data["sources"]["business_profile"]["summary"] == {"locations": 1, "verification": "Verified"}
    text = week_report.report(ws, W, today=TODAY)
    assert "| open_seo | ok | no: 1 of 3 keywords not checked | keywords 3, ranked 2, top_3 1, top_10 2, in_map_pack 1 |" in text
    assert "| business_profile | ok | yes | locations 1, verification Verified |" in text


def test_zero_or_text_is_unranked_and_a_reason_cannot_break_the_table():
    rows = [{"position": "0", "map_pack": "0"}, {"position": "n/a", "map_pack": "x"}, {"position": "1.0", "map_pack": "2"}]
    assert week.open_seo_summary(rows) == {"keywords": 3, "ranked": 1, "top_3": 1, "top_10": 1, "in_map_pack": 1}
    assert week.business_profile_summary([{"verification": "Verified"}, {"verification": "Pending"}])["verification"] \
        == "Pending/Verified"
    line = week_report.sources_section({"sources": {"open_seo": {"status": "ok", "complete": False, "metrics": {},
                                                                  "complete_reason": "a | b\nc"}}})[-1]
    assert line == "| open_seo | ok | no: a / b c |  |"


def test_an_ads_audit_from_another_run_is_labelled_not_shown():
    data = {"sources": {"google_ads": {"run_id": "new", "tables_run_id": "new"}}}
    old = {"run_id": "old", "checks": [{"status": "fail", "name": "conversion tag"}]}
    text = "\n".join(week_report.ads_section(old, old, data))
    assert "conversion tag" not in text and "from an earlier run" in text
    fresh = {"run_id": "new", "checks": [{"status": "fail", "name": "conversion tag"}]}
    assert "conversion tag" in "\n".join(week_report.ads_section(fresh, fresh, data))


def test_test_day_without_a_report_is_could_not_run(root, capsys):
    argv = ["week", "report", "--workspace", "fx", "--week", W, "--test-day", "2026-11-15"]
    assert cli.main(argv, keychain=FakeKeychain()) == 3
    assert "no report" in capsys.readouterr().out


def test_a_source_level_shadow_row_names_the_source_not_none():
    out = week_report.shadow_section({"status": "fail", "rows": [
        {"source": "search_console", "metric": None, "ours": None, "page": None, "ok": False, "note": "not available"}]})
    assert "None" not in "\n".join(out)
    assert "- search_console: not compared (not available)" in out


# ---------------------------------------------------------------- a readable, actionable week, 2026-11-16

def _site_audit(ws, body, name="2026-11-05-site.json"):
    folder = ws.path("data", "audits")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(json.dumps(body))


def test_the_site_audit_reads_findings_with_levels_and_the_older_checks_shape(root):
    ws = _ws(root)
    _site_audit(ws, {"date": "2026-11-05", "findings": [
        {"level": "fail", "check": "title present", "url": "https://x.test/a", "detail": "no title"},
        {"level": "warn", "check": "meta description", "url": "https://x.test/b", "detail": "short"}]})
    text = "\n".join(week_report.site_section(ws))
    assert "1 failing check(s)" in text and "title present: no title (https://x.test/a)" in text
    assert "meta description" not in text
    _site_audit(ws, {"checks": [{"status": "fail", "name": "robots", "page": "/robots.txt", "detail": "blocked"}]},
                "2026-11-06-site.json")
    text = "\n".join(week_report.site_section(ws))
    assert "1 failing check(s)" in text and "robots: blocked (/robots.txt)" in text


def test_a_topic_shows_its_tie_in():
    out = week_report.topics_section({"topics": [{"title": "How long does a repair take?", "tie_in": "Fair on Main St"},
                                                 {"title": "Paint match", "tie_in": None}]})
    assert "1. How long does a repair take? (tie-in: Fair on Main St)" in out
    assert "2. Paint match" in out


def _batch(ws, batch_id, week_label, items):
    folder = ws.path("data", "batches")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{batch_id}.json").write_text(json.dumps({"batch_id": batch_id, "week": week_label, "items": items}))


def test_only_this_week_s_and_last_week_s_batches_are_listed(root):
    ws = _ws(root)
    _batch(ws, "20261020T000000Z-fx-aaaa", "2026-W42", [{"n": 1, "status": "proposed"}])
    _batch(ws, "20261102T000000Z-fx-bbbb", W, [{"n": 1, "status": "proposed"}])
    text = "\n".join(week_report.batches_section(ws, W))
    assert "20261102T000000Z-fx-bbbb" in text and "20261020T000000Z-fx-aaaa" not in text


def test_the_batch_section_lists_v2_end_states_and_the_commands(root):
    """§7: the week report lists every item's end state; its commands gain reject and apply."""
    ws = _ws(root)
    _batch(ws, "20261102T000000Z-fx-bbbb", W, [
        {"n": 1, "type": "pause_keyword", "status": "proposed"},
        {"n": 2, "type": "pause_keyword", "status": "approved"},
        {"n": 3, "type": "budget", "status": "drifted", "detail": "changed since the proposal: budget"},
        {"n": 4, "type": "negative_keyword", "status": "applied", "change_ids": ["c"]},
        {"n": 5, "type": "pause_keyword", "status": "unconfirmed"},
        {"n": 6, "type": "budget", "status": "rejected"}, {"n": 7, "type": "budget", "status": "expired"}])
    text = "\n".join(week_report.batches_section(ws, W))
    where = "--workspace fx --batch 20261102T000000Z-fx-bbbb"
    assert "1 applied, 1 approved, 1 drifted, 1 expired, 1 proposed, 1 rejected, 1 unconfirmed" in text
    assert f"approve with: mseo actions approve {where} (--items N,M | --all) --by NAME" in text
    assert f"reject with: mseo actions reject {where} --items N --reason TEXT --by NAME" in text
    assert f"apply with: mseo actions apply {where} [--dry-run]" in text
    assert "item 3 budget: drifted: changed since the proposal: budget" in text
    assert "item 4 negative_keyword: applied" in text and "item 5 pause_keyword: unconfirmed" in text
    assert "item 6 budget: rejected: no reason recorded" in text  # CUJ 2: a rejection is listed, with its reason
    assert "item 7" not in text


B1 = "20261102T000000Z-fx-b1b1"  # a batch id in its own shape: any other is printed as damaged, never as a command


def test_the_plan_names_end_states_and_sheet_only_items_without_an_approve_command():
    batch = {"batch_id": B1, "items": [
        {"n": 1, "type": "budget", "status": "failed", "detail": "the API refused", "target": {"campaign": "Campaign A"},
         "before": {"budget": 10}, "after": {"budget": 12}},
        {"n": 2, "type": "pause_keyword", "status": "proposed", "appliable": False,
         "note": "proposed from Sheet data; re-propose after an API pull", "target": {"text": "cheap", "campaign": "A"}},
        {"n": 3, "type": "negative_keyword", "status": "rejected", "target": {"text": "x"}},
        {"n": 4, "type": "negative_keyword", "status": "expired", "target": {"text": "y"}}]}

    class Ws:
        slug = "fx"

    lines = week_report._batch_actions(Ws(), [batch])
    assert len(lines) == 2
    assert "not appliable: proposed from Sheet data; re-propose after an API pull" in lines[0]
    assert "mseo actions approve" not in lines[0]
    assert "apply ended it failed (the API refused)" in lines[1] and "proposes it again" in lines[1]
    batch["items"][0]["status"] = "invalid"
    assert "the same change is not proposed again" in week_report._batch_actions(Ws(), [batch])[1]


PREV = "2026-W43"


def _ok(metrics, **extra):
    return {"status": "ok", "run_id": "r", "complete": True, "metrics": metrics, **extra}


def _week_file(ws, label, sources, start="2026-10-26", end="2026-11-01"):
    folder = ws.path("data", "weeks")
    folder.mkdir(parents=True, exist_ok=True)
    data = {"schema_version": "mseo.week/1", "workspace": "fx", "week": label,
            "period": {"start": start, "end": end, "tz": "UTC"}, "assembled": "x", "sources": sources}
    (folder / f"{label}.json").write_text(json.dumps(data))


THIS_WEEK = {"search_console": _ok({"clicks": 120, "impressions": 4000, "ctr": 0.03, "position": 8.0}),
             "ga4": _ok({"sessions": 100, "engagedSessions": 60, "keyEvents": 9, "totalUsers": None}),
             "google_ads": _ok({"cost": 55.0, "clicks": 40, "impressions": 900, "conversions": 5, "calls": 3})}
LAST_WEEK = {"search_console": _ok({"clicks": 100, "impressions": 5000, "ctr": 0.02, "position": 10.0}),
             "ga4": _ok({"sessions": 80, "engagedSessions": 60, "keyEvents": 6, "totalUsers": None}),
             "google_ads": _ok({"cost": 50.0, "clicks": 40, "impressions": 1000, "conversions": 2, "calls": 3})}


def test_each_headline_metric_shows_its_change_from_last_week_in_plain_words(root):
    ws = _ws(root)
    _week_file(ws, W, THIS_WEEK)
    _week_file(ws, PREV, LAST_WEEK, "2026-10-19", "2026-10-25")
    text = week_report.report(ws, W, today=TODAY)
    part = text.split("## This week vs last week")[1].split("\n## ")[0]
    assert "- Clicks from Google Search: 120 (last week 100, +20, +20%, better)" in part
    assert "- Times the site appeared in results: 4,000 (last week 5,000, -1,000, -20%, worse)" in part
    assert "- Click-through rate: 3.0% (last week 2.0%, +1.0 points, better)" in part
    assert "- Average position: 8.0 (last week 10.0, -2.0, -20%, better)" in part
    assert "- Visits: 100 (last week 80, +20, +25%, better)" in part
    assert "- Engaged visits: 60 (last week 60, unchanged)" in part
    assert "- Key actions (calls, forms, directions): 9 (last week 6, +3, +50%, better)" in part
    assert "- Spend: $55.00 (last week $50.00, +$5.00, +10%, worse)" in part
    assert "- Conversions: 5 (last week 2, +3, +150%, better)" in part
    assert "- Calls: 3 (last week 3, unchanged)" in part
    assert "- Cost per conversion: $11.00 (last week $25.00, -$14.00, -56%, better)" in part
    assert "engagedSessions" not in part and "keyEvents" not in part


def test_without_last_week_s_file_the_figures_stand_alone_and_say_so(root):
    ws = _ws(root)
    _week_file(ws, W, THIS_WEEK)
    text = week_report.report(ws, W, today=TODAY)
    part = text.split("## This week vs last week")[1].split("\n## ")[0]
    assert "comparison not available: no week file for 2026-W43" in part
    assert "- Visits: 100\n" in part and "last week" not in part.replace("vs last week", "")


def test_a_source_missing_last_week_shows_this_week_only():
    prev = {"sources": {"ga4": {"status": "not available", "run_id": None, "metrics": {}}}}
    out = week_report.compare_section({"sources": THIS_WEEK}, prev, PREV)
    assert "- Visits: 100" in out and "- Website visits last week: not available" in out
    assert "- Visits: 100 (last week" not in "\n".join(out)


SC_FIELDS = ["clicks", "impressions", "ctr", "position"]


def _sc_rows(key, n):
    return [{key: f"{key} {i}", "clicks": i, "impressions": 100 + i, "ctr": i / 100, "position": 5.5} for i in range(n)]


def test_detail_tables_show_channels_campaigns_top_queries_pages_and_rank_moves(root):
    from tests.test_week import ADS

    ws = _ws(root)
    _run(ws, "search_console", "ok", {"dates.csv": (["date", *SC_FIELDS], SC_DATES),
                                      "queries.csv": (["query", *SC_FIELDS], _sc_rows("query", 12)),
                                      "pages.csv": (["page", *SC_FIELDS], _sc_rows("page", 3))})
    _run(ws, "ga4", "ok", {"traffic.csv": (["date", "channel", "sessions", "totalUsers", "engagedSessions", "keyEvents"], GA4)})
    _run(ws, "google_ads", "ok", {"campaigns.csv": (list(ADS[0]), ADS)})
    _run(ws, "open_seo", "ok", {"rankings.csv": (RANK_FIELDS, RANKS)})
    week.assemble(ws, W)
    text = week_report.report(ws, W, today=TODAY)
    part = text.split("## Details")[1].split("\n## ")[0]
    assert "| Channel | Visits | Engaged visits | Key actions (calls, forms, directions) |" in part
    assert "| Organic Search |" in part
    assert "| Campaign | Spend | Clicks |" in part and "| Campaign A | $10.50 |" in part
    queries = part.split("### Top search queries")[1].split("###")[0]
    assert queries.index("| query 11 |") < queries.index("| query 10 |")  # most clicks first
    assert "| query 0 |" not in queries and "| query 1 |" not in queries and "| query 2 |" in queries  # top 10 only
    assert "| query 11 | 11 | 111 | 11.0% | 5.5 |" in queries
    assert "### Top pages" in part and "| page 2 |" in part
    ranks = part.split("### Keyword rankings")[1]
    assert "| auto body shop | 2 | 3 | up 1 |" in ranks
    assert "| collision repair | 8 | not ranked | new |" in ranks
    assert "| dent repair | not ranked | not ranked | not ranked |" in ranks


def test_without_run_files_the_detail_tables_are_left_out_quietly(root):
    ws = _ws(root)
    _week_file(ws, W, {"ga4": _ok({"sessions": 1}), "search_console": _ok({"clicks": 1}, run_id="gone")})
    text = week_report.report(ws, W, today=TODAY)
    part = text.split("## Details")[1].split("\n## ")[0]
    assert "Top search queries" not in part and "Keyword rankings" not in part
    assert "no detail tables this week" in part


def _sidecar(ws, name, body):
    (ws.path("data", "weeks") / f"{W}.{name}.json").write_text(json.dumps(body))


def _analysed_week(ws):
    _week_file(ws, W, {**THIS_WEEK, "google_ads": {**THIS_WEEK["google_ads"], "run_id": "ads1"}})
    _sidecar(ws, "tracking", {"run_id": "ads1", "status": "fail", "checks": [
        {"name": "primary_action_enabled", "status": "fail", "detail": "no primary action is enabled", "evidence": [{}]},
        {"name": "one_primary_per_category", "status": "pass", "detail": "", "evidence": []}]})
    _sidecar(ws, "ads-audit", {"run_id": "ads1", "checks": [
        {"name": "call_asset", "status": "warn", "detail": "no call asset", "evidence": []},
        {"name": "wasted_spend", "status": "fail", "detail": "2 terms spent with no conversion", "evidence": [{}, {}]},
        {"name": "budget_limited", "status": "pass", "detail": "", "evidence": []}]})
    _sidecar(ws, "topics", {"topics": [{"title": "How long does a repair take?", "tie_in": "Fair on Main St"},
                                       {"title": "Paint match"}]})
    _batch(ws, "20261102T000000Z-fx-bbbb", W, [
        {"n": 1, "type": "negative_keyword", "target": {"campaign": "Campaign A", "text": "free"}, "status": "proposed",
         "expected_metric": "cost"},
        {"n": 2, "type": "pause_keyword", "target": {"campaign": "Campaign A", "text": "cheap"}, "status": "approved"},
        {"n": 3, "type": "pause_keyword", "target": {"campaign": "Campaign A", "text": "old"}, "status": "applied"}])
    _site_audit(ws, {"date": "2026-11-05", "findings": [
        {"level": "fail", "check": "title present", "url": "https://x.test/a", "detail": "no title"}]})


def test_this_week_s_actions_are_a_numbered_plan_with_the_command_for_each(root):
    ws = _ws(root)
    _analysed_week(ws)
    text = week_report.report(ws, W, today=TODAY)
    part = text.split("## This week's actions")[1].split("\n## ")[0]
    lines = [line for line in part.splitlines() if line[:1].isdigit()]
    want = [
        "Fix the conversion tracking check 'primary action enabled': no primary action is enabled; "
        "re-check with: mseo ads tracking --workspace fx --week 2026-W44",
        "Fix the Ads account check 'wasted spend': 2 terms spent with no conversion (2 evidence rows); "
        "see them with: mseo ads audit --workspace fx --week 2026-W44",
        "Review the Ads account check 'call asset': no call asset (0 evidence rows); "
        "see them with: mseo ads audit --workspace fx --week 2026-W44",
        "Block the search term 'free' in Campaign A; metric: cost; approve with: mseo actions approve --workspace fx "
        "--batch 20261102T000000Z-fx-bbbb --items 1 --by NAME, or reject with: mseo actions reject --workspace fx "
        "--batch 20261102T000000Z-fx-bbbb --items 1 --reason TEXT --by NAME",
        "Pause the keyword 'cheap' in Campaign A; approved, apply with: mseo actions apply --workspace fx "
        "--batch 20261102T000000Z-fx-bbbb",
        "Fix the website check 'title present' on https://x.test/a: no title; re-check with: mseo site audit --workspace fx",
        "Write the article 'How long does a repair take?' (tie-in: Fair on Main St); start it with: "
        "mseo content topics --workspace fx --week 2026-W44 --pick 1 --slug SLUG",
    ]
    assert [line.split(". ", 1)[1] for line in lines[:len(want)]] == want
    assert [line.split(". ", 1)[0] for line in lines] == [str(n) for n in range(1, len(lines) + 1)]
    assert "'old'" not in part  # applied: nothing left to do
    assert any("Approve the article '" in line and "(check not checked)" in line and "mseo publish drafts/good-article.md" in line for line in lines)
    assert "not analysed" not in part.lower()
    assert text.index("## Headline") < text.index("## This week's actions") < text.index("## This week vs last week")


def test_a_missing_analysis_is_one_not_analysed_line_not_a_wall(root):
    ws = _ws(root)
    _week_file(ws, W, THIS_WEEK)
    text = week_report.report(ws, W, today=TODAY)
    part = text.split("## This week's actions")[1].split("\n## ")[0]
    assert "not run" not in part
    line = next(line for line in part.splitlines() if line.startswith("Not analysed this week:"))
    for name in ("Ads tracking gate (mseo ads tracking --workspace fx --week 2026-W44)",
                 "Ads audit (mseo ads audit --workspace fx --week 2026-W44)",
                 "action batch (mseo actions propose --workspace fx --week 2026-W44)",
                 "content topics (mseo content topics --workspace fx --week 2026-W44)",
                 "site audit (mseo site audit --workspace fx)"):
        assert name in line


def test_an_analysis_of_an_earlier_ads_run_counts_as_not_analysed(root):
    ws = _ws(root)
    _analysed_week(ws)
    _sidecar(ws, "tracking", {"run_id": "older", "checks": [{"name": "x", "status": "fail", "detail": "", "evidence": []}]})
    part = week_report.report(ws, W, today=TODAY).split("## This week's actions")[1].split("\n## ")[0]
    assert "conversion tracking check" not in part
    assert "Ads tracking gate (saved from an earlier Ads run; mseo ads tracking" in part


def test_the_headline_is_the_three_biggest_moves_since_last_week(root):
    ws = _ws(root)
    _week_file(ws, W, THIS_WEEK)
    _week_file(ws, PREV, LAST_WEEK, "2026-10-19", "2026-10-25")
    text = week_report.report(ws, W, today=TODAY)
    part = text.split("## Headline")[1].split("\n## ")[0]
    bullets = [line for line in part.splitlines() if line.startswith("- ")]
    assert bullets == ["- Conversions rose from 2 to 5 (+150%), better",
                       "- Cost per conversion fell from $25.00 to $11.00 (-56%), better",
                       "- Click-through rate rose from 2.0% to 3.0% (+1.0 points), better"]
    assert text.index("## Headline") < text.index("## Sources")


def test_without_last_week_the_headline_says_so_and_still_has_three_lines(root):
    ws = _ws(root)
    _week_file(ws, W, {"ga4": THIS_WEEK["ga4"], "google_ads": {"status": "not available", "run_id": None, "metrics": {}}})
    part = week_report.report(ws, W, today=TODAY).split("## Headline")[1].split("\n## ")[0]
    bullets = [line for line in part.splitlines() if line.startswith("- ")]
    assert len(bullets) == 3
    assert "no week file for 2026-W43" in bullets[0]
    assert any("action(s) in the plan below" in b for b in bullets)
    assert any(b.startswith("- Not available this week: Google Ads") for b in bullets)


def test_the_previous_iso_week_crosses_the_year():
    assert week_report.previous_week("2026-W45") == "2026-W44"
    assert week_report.previous_week("2026-W01") == "2025-W52"
    assert week_report.previous_week("2027-W01") == "2026-W53"


def test_search_terms_blocked_together_are_one_action_not_one_per_term():
    batch = {"batch_id": B1, "items": [
        {"n": n, "type": "negative_keyword", "status": "proposed", "target": {"text": t, "campaign": None},
         "expected_metric": "fewer off-intent clicks"} for n, t in enumerate(["free", "diy", "jobs"], 1)]}
    batch["items"].append({"n": 4, "type": "pause_keyword", "status": "proposed",
                           "target": {"text": "cheap", "campaign": "Campaign A"}})

    class W:
        slug = "fx"

    lines = week_report._batch_actions(W(), [batch])
    assert lines[0] == ("Block 3 search terms in the account: 'free', 'diy', 'jobs'; metric: fewer off-intent clicks; "
                        f"approve with: mseo actions approve --workspace fx --batch {B1} --items 1,2,3 --by NAME, "
                        f"or reject with: mseo actions reject --workspace fx --batch {B1} --items 1,2,3 --reason TEXT --by NAME")
    assert lines[1].startswith("Pause the keyword 'cheap' in Campaign A;") and "--items 4 " in lines[1]


def test_topic_titles_are_one_line():
    out = week_report._topic_actions({"topics": [{"title": "Where can i find a good body shop? asking as: nearby \nrepair seeker?"}]},
                                     "--workspace fx --week 2026-W44")
    assert "\n" not in out[0] and "nearby repair seeker" in out[0]


def test_a_headline_move_from_figures_not_final_says_so(root):
    ws = _ws(root)
    lagging = {**THIS_WEEK, "google_ads": {**THIS_WEEK["google_ads"], "complete": False}}
    _week_file(ws, W, lagging)
    _week_file(ws, PREV, LAST_WEEK, "2026-10-19", "2026-10-25")
    head = week_report.report(ws, W, today=TODAY).split("## Headline")[1].split("\n## ")[0]
    ads = [line for line in head.splitlines() if "Conversions" in line]
    assert ads and all(line.endswith("(not final yet)") for line in ads)
    assert not any(line.endswith("(not final yet)") for line in head.splitlines() if "Clicks from Google" in line)


def test_a_site_audit_older_than_the_week_is_not_this_week_s_action(root):
    ws = _ws(root)
    _week_file(ws, W, THIS_WEEK)
    _site_audit(ws, {"date": "2026-09-01", "findings": [{"check": "title present", "level": "fail", "url": "https://x.test/a",
                                                         "detail": "no title"}]}, name="2026-09-01-site.json")
    part = week_report.report(ws, W, today=TODAY).split("## This week's actions")[1].split("\n## ")[0]
    assert "title present" not in part
    assert "site audit (latest is from 2026-09-01" in part


def test_an_analysis_step_that_failed_is_named_with_its_reason(root):
    ws = _ws(root)
    _week_file(ws, W, THIS_WEEK)
    (ws.path("data", "weeks") / f"{W}.analysis.json").write_text(json.dumps({"week": W, "steps": {
        "site_audit": {"result": "error", "detail": "URLError: site unreachable"},
        "ads_batch": {"result": "blocked", "detail": "the tracking gate fails"},
        "content_topics": {"result": "ok", "detail": None}}}))
    part = week_report.report(ws, W, today=TODAY).split("## This week's actions")[1].split("\n## ")[0]
    assert "Failed this week: site audit (error: URLError: site unreachable); ads batch (blocked: the tracking gate fails)" in part


def _terms(*words, status="proposed"):
    return [{"n": i, "status": status, "type": "negative_keyword", "target": {"text": w, "level": "account"},
             "expected_metric": "fewer off-intent clicks"} for i, w in enumerate(words, 1)]


def test_a_rerun_s_batch_does_not_repeat_the_same_proposals(root):
    """A rerun the same week proposes the same terms again: the plan asks once, from the newest batch."""
    ws = _ws(root)
    _batch(ws, "20261116T171632Z-fx-aaaa", W, _terms("free", "diy"))
    _batch(ws, "20261118T154714Z-fx-bbbb", W, _terms("free", "diy"))
    actions = week_report._batch_actions(ws, week_report.week_batches(ws, W))
    assert len(actions) == 1 and "--batch 20261118T154714Z-fx-bbbb" in actions[0]


def test_an_older_batch_keeps_what_the_newer_one_does_not_repeat(root):
    ws = _ws(root)
    _batch(ws, "20261116T171632Z-fx-aaaa", W, _terms("free", "jobs"))
    _batch(ws, "20261118T154714Z-fx-bbbb", W, _terms("free"))
    actions = week_report._batch_actions(ws, week_report.week_batches(ws, W))
    assert any("'jobs'" in a and "--batch 20261116T171632Z-fx-aaaa" in a for a in actions)
    assert sum("'free'" in a for a in actions) == 1


def _eight_weeks(ws, recent, prior, *, skip=()):
    """Week files for W37..W44: the four before (W37-W40) get `prior`, the last four (W41-W44) get `recent`."""
    for n in range(37, 45):
        label = f"2026-W{n:02d}"
        if label in skip:
            continue
        start = dt.date.fromisocalendar(2026, n, 1)
        _week_file(ws, label, recent if n >= 41 else prior, start.isoformat(),
                   (start + dt.timedelta(days=6)).isoformat())


def test_the_last_four_weeks_are_compared_with_the_four_before(root):
    ws = _ws(root)
    _eight_weeks(ws, THIS_WEEK, LAST_WEEK)
    text = week_report.report(ws, W, today=TODAY)
    part = text.split("## Last 4 weeks vs the 4 before")[1].split("\n## ")[0]
    assert "2026-W41 to 2026-W44 vs 2026-W37 to 2026-W40" in part
    assert "- Clicks from Google Search: 480 (prior 4 weeks 400, +80, +20%, better)" in part
    assert "- Click-through rate: 3.0% (prior 4 weeks 2.0%, +1.0 points, better)" in part
    assert "- Average position: 8.0 (prior 4 weeks 10.0, -2.0, -20%, better)" in part
    assert "- Visits: 400 (prior 4 weeks 320, +80, +25%, better)" in part
    assert "- Spend: $220.00 (prior 4 weeks $200.00, +$20.00, +10%, worse)" in part
    assert "- Cost per conversion: $11.00 (prior 4 weeks $25.00, -$14.00, -56%, better)" in part
    assert text.index("## This week vs last week") < text.index("## Last 4 weeks vs the 4 before")


def test_a_missing_week_is_named_and_nothing_is_compared_for_that_window(root):
    ws = _ws(root)
    _eight_weeks(ws, THIS_WEEK, LAST_WEEK, skip=("2026-W38",))
    text = week_report.report(ws, W, today=TODAY)
    part = text.split("## Last 4 weeks vs the 4 before")[1].split("\n## ")[0]
    assert "- Clicks from Google Search: 480" in part and "prior 4 weeks 400" not in part
    assert "- Prior 4 weeks: not available (no data for 2026-W38)" in part


def test_without_four_weeks_of_data_the_section_says_so(root):
    ws = _ws(root)
    _week_file(ws, W, THIS_WEEK)
    text = week_report.report(ws, W, today=TODAY)
    part = text.split("## Last 4 weeks vs the 4 before")[1].split("\n## ")[0]
    assert "not available yet: needs a week file for each of 2026-W41 to 2026-W44" in part


def test_all_campaigns_is_the_same_ask_whatever_campaigns_it_expanded_to(root):
    """The API pull sees more campaigns than the sheet did: '*' over a longer list still asks for the same block."""
    ws = _ws(root)
    old = _terms("free")
    old[0]["target"] = {"campaign": "*", "campaigns": ["Search A"], "text": "free", "match_type": "broad"}
    new = _terms("free")
    new[0]["target"] = {"campaign": "*", "campaigns": ["Search A", "Brand B"], "text": "free", "match_type": "broad"}
    _batch(ws, "20261116T171632Z-fx-aaaa", W, old)
    _batch(ws, "20261118T154714Z-fx-bbbb", W, new)
    actions = week_report._batch_actions(ws, week_report.week_batches(ws, W))
    assert len(actions) == 1 and "--batch 20261118T154714Z-fx-bbbb" in actions[0]


# ---------------------------------------------------------------- review 2026-11-26: fallbacks, rejections, job_detail

def _fallback(ws, run_id, reason="quota"):
    path = ws.path("data", "runs", run_id, "record.json")
    rec = json.loads(path.read_text())
    rec.update(adapter="browser", failure_class="fallback_used", fallback_reason=reason)
    path.write_text(json.dumps(rec))


def test_a_source_pulled_by_the_browser_fallback_says_so(root):
    """CUJ 4: the week report names the fallback, "via browser (quota)", from the run record its entry names."""
    ws = _ws(root)
    rid = _run(ws, "ga4", "ok", {"traffic.csv": (["date", "channel", "sessions", "totalUsers", "engagedSessions", "keyEvents"], GA4)})
    _run(ws, "search_console", "ok", {"dates.csv": (["date", "clicks", "impressions", "ctr", "position"], SC_DATES)},
         minute=1)
    week.assemble(ws, W)
    _fallback(ws, rid)
    text = week_report.report(ws, W, today=TODAY)
    assert "| ga4 | ok, via browser (quota) |" in text
    assert "| search_console | ok |" in text  # an API pull says nothing extra


def test_a_rejected_item_is_listed_with_the_reason_from_the_approval_record(root, tmp_path):
    """CUJ 2: the next weekly report lists what was applied and what was rejected, with the operator's reason."""
    ws = _ws(root)
    batch_id = "20261102T000000Z-fx-cccc"
    _batch(ws, batch_id, W, [{"n": 1, "type": "budget", "status": "rejected"},
                             {"n": 2, "type": "pause_keyword", "status": "applied"},
                             {"n": 3, "type": "pause_keyword", "status": "rejected", "detail": "kept by hand"}])
    folder = tmp_path / "approvals" / "fx"  # conftest points batch.approvals_dir here
    folder.mkdir(parents=True)
    (folder / f"{batch_id}.json").write_text(json.dumps({
        "schema_version": "mseo.approval/2", "batch_id": batch_id, "workspace": "fx", "batch_sha256": "0" * 64,
        "decisions": [{"n": 1, "item_hash": "0" * 64, "decision": "rejected", "reason": "budget review\nwith client",
                       "by": "Operator", "at": "2026-11-03T10:00:00Z", "tty": True}]}))
    text = "\n".join(week_report.batches_section(ws, W))
    assert "item 1 budget: rejected: budget review with client" in text
    assert "item 2 pause_keyword: applied" in text
    assert "item 3 pause_keyword: rejected: kept by hand" in text  # no decision on record: the item's own detail


def test_a_damaged_approval_record_leaves_the_reason_out_but_the_section_renders(root, tmp_path):
    ws = _ws(root)
    batch_id = "20261102T000000Z-fx-dddd"
    _batch(ws, batch_id, W, [{"n": 1, "type": "budget", "status": "rejected"}])
    folder = tmp_path / "approvals" / "fx"
    folder.mkdir(parents=True)
    (folder / f"{batch_id}.json").write_text("{not json")
    assert "item 1 budget: rejected: no reason recorded" in "\n".join(week_report.batches_section(ws, W))


def _job_week(ws, job, cls, job_detail):
    weeks = ws.path("data", "weeks")
    weeks.mkdir(parents=True, exist_ok=True)
    (weeks / f"{W}.json").write_text(json.dumps({
        "schema_version": "mseo.week/1", "workspace": "fx", "week": W, "job_id": job,
        "period": {"start": "2026-10-26", "end": "2026-11-01", "tz": "UTC"}, "assembled": "x",
        "sources": {"ga4": {"status": "not available", "run_id": None, "metrics": {}, "reason": "x",
                            "failure_class": cls}}}))
    if job_detail is not None:
        out = ws.path("data", "outcomes")
        out.mkdir(parents=True, exist_ok=True)
        (out / f"{job}.json").write_text(json.dumps({"job_id": job, "job_detail": job_detail}))


def test_missing_section_passes_newest_and_relogin_from_the_job_detail(root):
    """Review Medium 9: stale_required names the newest data and precheck_failed the re-auth command."""
    ws = _ws(root)
    _job_week(ws, "20261102T060000Z-weekly-ab12", "stale_required", {"source": "ga4", "newest": "2026-10-20"})
    missing = week_report.missing_section(ws, json.loads(ws.path("data", "weeks", f"{W}.json").read_text()))
    assert any("Required source ga4 has no fresh data (newest 2026-10-20)" in line for line in missing)
    _job_week(ws, "20261102T060000Z-weekly-ab12", "precheck_failed",
              {"source": "ga4", "detail": "no token", "relogin": "run `mseo auth google --workspace fx`"})
    missing = week_report.missing_section(ws, json.loads(ws.path("data", "weeks", f"{W}.json").read_text()))
    assert any("The ga4 API check failed: no token. Run `mseo auth google --workspace fx`." in line for line in missing)


def test_missing_section_without_a_job_detail_keeps_the_defaults(root):
    ws = _ws(root)
    _job_week(ws, "20261102T060000Z-weekly-ab12", "stale_required", None)
    missing = week_report.missing_section(ws, json.loads(ws.path("data", "weeks", f"{W}.json").read_text()))
    assert any("(newest none)" in line for line in missing) and "{" not in "\n".join(missing)


def test_a_rejection_of_last_week_s_batch_is_listed_in_the_next_week_s_report(root, tmp_path):
    """CUJ 2 (validation 2026-11-26, Medium 10): the operator signs off after the week's report, so the next weekly
    report lists what was applied and rejected from the batch before it."""
    ws = _ws(root)
    batch_id = "20261102T000000Z-fx-eeee"
    _batch(ws, batch_id, W, [{"n": 1, "type": "budget", "status": "rejected"},
                             {"n": 2, "type": "pause_keyword", "status": "applied"}])
    folder = tmp_path / "approvals" / "fx"
    folder.mkdir(parents=True)
    (folder / f"{batch_id}.json").write_text(json.dumps({
        "schema_version": "mseo.approval/2", "batch_id": batch_id, "workspace": "fx", "batch_sha256": "0" * 64,
        "decisions": [{"n": 1, "item_hash": "0" * 64, "decision": "rejected", "reason": "budget review",
                       "by": "Operator", "at": "2026-11-03T10:00:00Z", "tty": True}]}))
    text = "\n".join(week_report.batches_section(ws, "2026-W45"))
    assert f"{batch_id} (week {W})" in text
    assert "item 1 budget: rejected: budget review" in text and "item 2 pause_keyword: applied" in text
    assert "none (mseo actions propose)" not in text


def test_terminal_escapes_and_bidi_marks_never_reach_the_week_report():
    """Validation 2026-11-26 N3: ESC and bidi overrides from Google or agent text are dropped from report lines."""
    line = month_report.one_line("a\x1b[2Jb‮c⁦d\x9b\x00e")
    assert line == "a[2Jbcde"


# ---------------------------------------------------------------- re-audit 2026-11-26 N4: a bad number in a file

BAD_NUMBERS = ["abc", "1e999", {"x": 1}, [1], None]


def _full_week(ws):
    from tests.test_week import ADS

    _run(ws, "search_console", "ok", {"dates.csv": (["date", "clicks", "impressions", "ctr", "position"], SC_DATES)})
    _run(ws, "ga4", "ok", {"traffic.csv": (["date", "channel", "sessions", "totalUsers", "engagedSessions", "keyEvents"], GA4)},
         minute=1)
    _run(ws, "google_ads", "ok", {"campaigns.csv": (list(ADS[0]), ADS)}, minute=2)
    week.assemble(ws, W)


def test_a_non_numeric_budget_prints_as_not_a_number_and_the_week_report_still_builds(root):
    ws = _ws(root)
    _full_week(ws)
    items = [{"n": i, "type": "budget", "status": "proposed", "target": {"campaign": "Campaign A"},
              "before": {"budget": bad}, "after": {"budget": bad}, "expected_metric": "cost"}
             for i, bad in enumerate(["abc", "1e999", {"x": 1}, [1], float("inf")], 1)]
    _batch(ws, "20261102T000000Z-fx-eeee", W, items)
    text = week_report.report(ws, W, today=TODAY)
    plan = text.split("## This week's actions")[1].split("## This week vs last week")[0]
    assert plan.count(f"from {month_report.BAD_NUMBER} to {month_report.BAD_NUMBER}") == len(items)


def test_every_number_read_from_a_week_file_may_be_damaged_and_the_week_report_still_builds(root):
    """Re-audit 2026-11-26 N4: the current week's figures (inf, NaN pass the schema), last week's file (no schema)
    and the four weeks before it: any number that is not one prints as such, and every section still renders."""
    ws = _ws(root)
    _full_week(ws)
    path = ws.path("data", "weeks", f"{W}.json")
    data = json.loads(path.read_text())
    for entry in data["sources"].values():
        entry["metrics"] = {k: float("inf") if i % 2 else float("nan") for i, k in enumerate(entry["metrics"])}
    data["sources"]["ga4"]["by_channel"] = {"Organic Search": {"sessions": "abc"}, "Direct": "abc", "Paid": {"sessions": [1]}}
    data["sources"]["google_ads"]["by_campaign"] = {"Campaign A": {"cost": "abc", "conversions": {"x": 1}}, "B": "abc"}
    path.write_text(json.dumps(data))
    for back, bad in enumerate(BAD_NUMBERS, 1):
        prior = week_report.previous_week(W)
        for _ in range(back - 1):
            prior = week_report.previous_week(prior)
        old = json.loads(json.dumps(data))
        old["week"] = prior
        for entry in old["sources"].values():
            entry["metrics"] = {k: bad for k in entry["metrics"]}
            entry["complete"] = True
            entry["summary"] = {"answers": bad, "mentions": bad}
        ws.path("data", "weeks", f"{prior}.json").write_text(json.dumps(old))
    text = week_report.report(ws, W, today=TODAY)
    assert "## Missing this week" in text and "## Last 4 weeks vs the 4 before" in text
    assert month_report.BAD_NUMBER in text
    assert not re.search(r"\b(nan|inf)\b", text, re.I)


def test_the_number_helpers_say_when_a_value_is_not_a_number():
    for bad in ("abc", "1e999", {"x": 1}, [1], float("inf"), float("-inf"), float("nan")):
        assert month_report._n(bad) == month_report.BAD_NUMBER
        assert month_report._n(bad, 2) == month_report.BAD_NUMBER
        assert month_report._pct(bad) == month_report.BAD_NUMBER
        assert month_report._delta(bad, 3) == "" and month_report._delta(3, bad) == ""
        assert week_report._points(bad, 0.1) == "" and week_report._move("ga4", "sessions", bad, 2) is None
        assert week_report._shown(bad, "money") == month_report.BAD_NUMBER
    assert month_report._n(None) == "not available" and month_report._n(1234) == "1,234"
    assert month_report._pct(0.25) == "25.0%"


# ---------------------------------------------------------------- re-audit 2026-11-26 N5: the file is never shown

FORGED = "mseo publish --workspace fx --slug forged-by-an-agent"


def test_test_day_rebuilds_the_report_from_that_day_s_data_and_never_shows_the_file(root, capsys):
    ws = _ws(root).with_test("2026-11-15")
    _run(ws, "ga4", "ok", {"traffic.csv": (["date", "channel", "sessions", "totalUsers", "engagedSessions", "keyEvents"], GA4)})
    week.assemble(ws, W)
    out = ws.path("data", "weeks", f"{W}.report.md")
    out.write_text(f"# written by the test job\n{FORGED}\n")
    argv = ["week", "report", "--workspace", "fx", "--week", W, "--test-day", "2026-11-15"]
    assert cli.main(argv, keychain=FakeKeychain()) == 0
    shown = capsys.readouterr().out
    assert FORGED not in shown and "written by the test job" not in shown
    assert f"week {W}" in shown and "report written 2026-11-15" in shown
    assert out.read_text() == f"# written by the test job\n{FORGED}\n"  # read-only: the file is left as it was
    assert not _ws(root).path("data", "weeks", f"{W}.report.md").exists()  # the real week is untouched


def test_test_day_with_a_report_but_no_week_data_refuses_with_a_clear_line(root, capsys):
    ws = _ws(root).with_test("2026-11-15")
    out = ws.path("data", "weeks", f"{W}.report.md")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(f"{FORGED}\n")
    argv = ["week", "report", "--workspace", "fx", "--week", W, "--test-day", "2026-11-15"]
    assert cli.main(argv, keychain=FakeKeychain()) == 3
    shown = capsys.readouterr().out
    assert FORGED not in shown and "could not be rebuilt" in shown


# ---------------------------------------------------------------- 1.3.1: one action per kind, active ads only

B2 = "20261103T000000Z-fx-b2b2"


class _Fx:
    slug = "fx"


def _neg(n, text, status="proposed", campaign="Campaign A", **extra):
    return {"n": n, "type": "negative_keyword", "status": status, "target": {"text": text, "campaign": campaign},
            "expected_metric": f"cost on {text} to 0", **extra}


def test_every_blocked_term_is_one_action_whatever_its_campaign_metric_or_end_state():
    old = {"batch_id": B1, "items": [_neg(1, "free", "invalid"), _neg(2, "diy", "drifted"), _neg(3, "jobs", "drifted"),
                                     _neg(4, "school", "invalid")]}
    new = {"batch_id": B2, "items": [_neg(1, "free"), _neg(2, "salary", campaign="Campaign B")]}
    [line] = week_report._batch_actions(_Fx(), [old, new])
    assert line.startswith("Block 2 search terms: 'free' in Campaign A, and 'salary' in Campaign B; 3 more of this kind not "
                           "applied earlier: 2 already changed in the account, 1 refused, so not proposed again; ")
    assert f"--batch {B2} --items 1,2 " in line and B1 not in line


def test_terms_that_only_failed_to_apply_are_one_action_without_a_command():
    [line] = week_report._batch_actions(_Fx(), [{"batch_id": B1, "items": [_neg(1, "diy", "drifted"), _neg(2, "jobs", "drifted")]}])
    assert line == "Block 2 search terms in Campaign A: 'diy', 'jobs'; not applied: 2 already changed in the account"


def test_several_budgets_are_one_action():
    items = [{"n": n, "type": "budget", "status": "proposed", "target": {"campaign": c}, "before": {"budget": 10},
              "after": {"budget": 12}, "expected_metric": "more calls"} for n, c in ((1, "A"), (2, "B"))]
    [line] = week_report._batch_actions(_Fx(), [{"batch_id": B1, "items": items}])
    assert line.startswith("Change 2 daily budgets: A from 10 to 12, B from 10 to 12; metric: more calls; approve with: ")


def test_approved_and_proposed_items_of_one_kind_keep_their_own_commands():
    lines = week_report._batch_actions(_Fx(), [{"batch_id": B1, "items": [_neg(1, "diy", "approved"), _neg(2, "jobs")]}])
    assert len(lines) == 2 and "mseo actions apply" in lines[0] and "--items 2 " in lines[1]


def test_batch_items_that_ended_the_same_way_are_one_line(root):
    ws = _ws(root)
    _batch(ws, B1, W, [_neg(n, t, "invalid", detail=f"{B1}-{n}-1: Not allowed.; {B1}-{n}-2: Not allowed.")
                       for n, t in ((1, "free"), (2, "diy"))])
    text = "\n".join(week_report.batches_section(ws, W))
    assert "  items 1,2 negative_keyword: invalid: Not allowed." in text and text.count("Not allowed.") == 1


def _ads_table(by_campaign, last=None, off=frozenset()):
    return "\n".join(week_report.campaigns_table({"by_campaign": by_campaign}, {"by_campaign": last or {}}, off))


def test_only_active_campaigns_are_listed_and_the_rest_is_one_line_with_its_spend():
    ran, idle = {"cost": 10, "clicks": 1, "impressions": 5}, {"cost": 0, "clicks": 0, "impressions": 0}
    text = _ads_table({"Search": ran, "Paused midweek": {**ran, "cost": 4}, "Idle": idle}, off={"Paused midweek"})
    assert "| Search |" in text and "| Paused midweek |" not in text and "| Idle |" not in text
    assert text.endswith("Not listed: 2 campaign(s) paused or showing no ads, $4.00 of the spend above")


def test_an_enabled_campaign_that_stopped_showing_is_listed_the_week_it_stops():
    ran, idle = {"cost": 10, "clicks": 1, "impressions": 5}, {"cost": 0, "clicks": 0, "impressions": 0}
    assert "| Stopped |" in _ads_table({"Stopped": idle}, {"Stopped": ran})
    assert "no active campaign this week" in _ads_table({"Stopped": idle})


def test_the_report_reads_which_campaigns_are_paused_from_the_run(root):
    from tests.test_week import ADS

    ws = _ws(root)
    rows = [ADS[0], {**ADS[1], "status": "Paused"}]
    _run(ws, "google_ads", "ok", {"campaigns.csv": (list(ADS[0]), rows)})
    week.assemble(ws, W)
    text = week_report.report(ws, W, today=TODAY)
    assert "| Campaign A |" in text and "| Campaign B |" not in text and "$1.25 of the spend above" in text
