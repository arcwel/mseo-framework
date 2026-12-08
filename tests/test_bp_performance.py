"""Business Profile performance for the week: profile views, calls, directions, website clicks (and bookings and
messages when the page shows them), read through the signed-in browser because the Performance API is not open to us.

The Performance page shape is UNVERIFIED: these fixtures are synthetic, modelled on the labels Google's Performance
view uses today, in the two text shapes the pull reads (read_page's accessibility tree and plain page text).
"""

import datetime as dt
import json

import pytest

from mseo import week, week_report, workspace
from mseo.adapters import business_profile
from mseo.browser import ab, extract
from tests.conftest import FX
from tests.fake_agent import FakeRunner
from tests.fakes import FakeKeychain
from tests.test_ab import FakeAB
from tests.test_business_profile import MINE, OTHER, THEIRS, locations_page
from tests.test_export_pull import W44

pytestmark = pytest.mark.usefixtures("browser_agent")  # dormant browser agent code

LOC = FX["accounts"]["business_profile"]["id"]
NOW = dt.datetime(2026, 11, 9, 14, 0, tzinfo=dt.timezone.utc)
PERF_URL = f"https://business.google.com/n/{LOC}/performance"
RANGE = "Oct 26, 2026 – Nov 1, 2026"  # W44 in the workspace's own days


def tree_page(url=PERF_URL, range_text=RANGE, *, directions="1.2K", bookings="—"):
    """read_page shape: label generics followed by their value generics."""
    cells = [("button", range_text), ("generic", "Profile interactions"), ("generic", "57"),
             ("generic", "Calls"), ("generic", "12"), ("generic", "Messages"), ("generic", "0"),
             ("generic", "Bookings"), ("generic", bookings), ("generic", "Directions"), ("generic", directions),
             ("generic", "Website clicks"), ("generic", "33"), ("heading", "Profile views"), ("generic", "1,234"),
             ("generic", "Google Search – mobile"), ("generic", "600"), ("generic", "48%"),
             ("generic", "Google Search – desktop"), ("generic", "300"), ("generic", "24%"),
             ("generic", "Google Maps – mobile"), ("generic", "250"), ("generic", "20%"),
             ("generic", "Google Maps – desktop"), ("generic", "84"), ("generic", "7%")]
    body = "main [ref_1]\n" + "".join(f' {role} "{name}" [ref_{i}]\n' for i, (role, name) in enumerate(cells, 2))
    return f"URL: {url}\n{body}"


def text_page(url=PERF_URL, range_text="Oct 26 – Nov 1, 2026"):
    """Plain page text (agent-browser `read`, get_page_text): values before some labels, inline on others."""
    body = "\n".join(["Performance", range_text, "Business Profile interactions", "57",
                      "Calls made from your Business Profile", "12", "Direction requests", "1,200",
                      "Website clicks", "33", "1,234", "People viewed your Business Profile",
                      "Google Search - mobile: 600 (48%)", "Google Search - desktop 300", "Google Maps - mobile 250",
                      "Google Maps - desktop 84"])
    return f"URL: {url}\n---\n{body}"


# ------------------------------------------------------------------ the extractor

def test_the_tree_shape_gives_every_figure_and_the_period_and_the_location():
    value, reason = extract.bp_performance(tree_page())
    assert reason is None
    assert value["location_id"] == LOC
    assert value["period"] == {"start": "2026-10-26", "end": "2026-11-01"}
    assert value["metrics"] == {"interactions": 57, "calls": 12, "messages": 0, "directions": 1200,
                                "website_clicks": 33, "views": 1234, "views_search_mobile": 600,
                                "views_search_desktop": 300, "views_maps_mobile": 250, "views_maps_desktop": 84,
                                "views_search": 900, "views_maps": 334}
    assert value["approximate"] == ["directions"]  # 1.2K is the page's rounding, not a count


def test_a_dash_is_no_figure_and_never_borrows_a_neighbour():
    value, _ = extract.bp_performance(tree_page())
    assert "bookings" not in value["metrics"]


def test_the_plain_text_shape_reads_label_variants_inline_values_and_values_before_labels():
    value, reason = extract.bp_performance(text_page())
    assert reason is None
    m = value["metrics"]
    assert (m["interactions"], m["calls"], m["directions"], m["website_clicks"], m["views"]) == (57, 12, 1200, 33, 1234)
    assert (m["views_search"], m["views_maps"]) == (900, 334)
    assert value["period"] == {"start": "2026-10-26", "end": "2026-11-01"} and value["approximate"] == []


@pytest.mark.parametrize("shown", ["Oct 26, 2026 - Nov 1, 2026", "October 26, 2026 – November 1, 2026",
                                   "Oct 26 – Nov 1, 2026", "26 Oct 2026 – 1 Nov 2026"])
def test_date_range_variants(shown):
    assert extract.bp_performance(tree_page(range_text=shown))[0]["period"] == {"start": "2026-10-26",
                                                                                 "end": "2026-11-01"}


def test_a_same_month_range_and_no_range():
    assert extract.bp_performance(tree_page(range_text="Nov 2 – 8, 2026"))[0]["period"] == {
        "start": "2026-11-02", "end": "2026-11-08"}
    assert extract.bp_performance(tree_page(range_text="Last 6 months"))[0]["period"] is None


@pytest.mark.parametrize("label", ["Direction requests", "Directions requests", "Requests for directions"])
def test_directions_label_variants(label):
    page = tree_page().replace('"Directions"', f'"{label}"')
    assert extract.bp_performance(page)[0]["metrics"]["directions"] == 1200


def test_numbers_with_m_suffix_and_lowercase_k():
    page = tree_page(directions="2m").replace('"33"', '"4.5k"')
    m = extract.bp_performance(page)[0]
    assert m["metrics"]["directions"] == 2_000_000 and m["metrics"]["website_clicks"] == 4500
    assert m["approximate"] == ["directions", "website_clicks"]


def test_signed_out_and_unrecognised_pages():
    assert extract.bp_performance("URL: https://accounts.google.com/v3/signin/identifier\n---\nSign in")[1] == \
        "signed_out"
    assert extract.bp_performance(f"URL: {PERF_URL}\n---\nSomething went wrong")[1] == "layout_changed"


def test_the_location_comes_from_the_url_only():
    value, _ = extract.bp_performance(tree_page(url="https://business.google.com/performance"))
    assert value["location_id"] is None


# ------------------------------------------------------------------ the pull

class Seq:
    def __init__(self, *runs):
        self.runs, self.calls = list(runs), []

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        return FakeRunner(self.runs.pop(0) if self.runs else {})(argv, **kw)


@pytest.fixture
def ws(root, monkeypatch):
    from mseo import seal

    monkeypatch.setenv(ab.ATTACH_ENV, "1")
    monkeypatch.setattr(seal, "require_pull_ready", lambda ws: None)
    return workspace.open("fx", keychain=FakeKeychain())


LIST = {"snapshot-business_profile.txt": locations_page(MINE)}
PERF = business_profile.PERF_SNAPSHOT


def _pull(ws, *runs):
    seq = Seq(*runs)
    code, rec, _ = business_profile.pull(ws, W44, runner=seq, now=NOW, signed_in=True)
    return code, rec, seq


def _perf_csv(ws, rec):
    text = ws.path("data", "runs", rec["run_id"], "performance.csv").read_text()
    return dict(line.split(",") for line in text.splitlines()[1:])


def test_the_agent_path_writes_the_week_s_performance(ws):
    code, rec, seq = _pull(ws, LIST, {PERF: tree_page()})
    assert code == 0 and rec["status"] == "ok" and rec["complete"]["value"] is True
    assert [f["path"] for f in rec["files"]] == ["snapshot-business_profile.txt", "locations.csv", "performance.csv"]
    got = _perf_csv(ws, rec)
    assert got["calls"] == "12" and got["views"] == "1234" and got["views_maps"] == "334"
    assert "bookings" not in got
    assert "approximate" in rec["complete"]["reason"] and "directions" in rec["complete"]["reason"]
    prompt = " ".join(seq.calls[1])
    assert LOC in prompt and "2026-10-26" in prompt and "2026-11-01" in prompt
    assert not ws.path("data", "inbox", PERF).exists()


def test_no_performance_page_keeps_the_location_and_says_why(ws):
    code, rec, _ = _pull(ws, LIST, {})
    assert code == 0 and rec["status"] == "ok" and rec["complete"]["value"] is False
    assert "performance" in rec["complete"]["reason"] and f"saved no {PERF}" in rec["complete"]["reason"]
    assert [f["path"] for f in rec["files"]] == ["snapshot-business_profile.txt", "locations.csv"]


@pytest.mark.parametrize("page, why", [
    ("URL: https://accounts.google.com/v3/signin/identifier\n---\nSign in", "signed_out"),
    (f"URL: {PERF_URL}\n---\nNothing here", "layout_changed")])
def test_a_signed_out_or_unknown_performance_page_is_named(ws, page, why):
    code, rec, _ = _pull(ws, LIST, {PERF: page})
    assert rec["status"] == "ok" and rec["complete"]["value"] is False and why in rec["complete"]["reason"]
    assert not ws.path("data", "runs", rec["run_id"], "performance.csv").exists()


def test_another_location_s_performance_is_never_stored(ws):
    page = tree_page(url=f"https://business.google.com/n/{OTHER}/performance")
    code, rec, _ = _pull(ws, LIST, {PERF: page})
    assert rec["status"] == "ok" and rec["complete"]["value"] is False
    assert "not the location" in rec["complete"]["reason"] and OTHER not in json.dumps(rec)
    assert not ws.path("data", "runs", rec["run_id"], "performance.csv").exists()
    assert not ws.path("data", "inbox", PERF).exists()


def test_figures_for_another_period_are_never_stored(ws):
    code, rec, _ = _pull(ws, LIST, {PERF: tree_page(range_text="May 1, 2026 – Oct 31, 2026")})
    assert rec["complete"]["value"] is False and "date range" in rec["complete"]["reason"]
    assert not ws.path("data", "runs", rec["run_id"], "performance.csv").exists()


def test_an_agent_file_the_chrome_tool_output_does_not_back_is_not_taken(ws):
    from tests.fake_agent import tab_list

    honest = tree_page()
    shown = honest.split("\n", 1)[1].replace('"12"', '"99"')
    calls = [{"name": "mcp__claude-in-chrome__read_page", "input": {}, "text": shown}, tab_list(PERF_URL)]
    code, rec, _ = business_profile.pull(ws, W44, now=NOW, signed_in=True, runner=_Two(LIST, FakeRunner(
        {PERF: honest}, calls=calls)))
    assert rec["status"] == "ok" and rec["complete"]["value"] is False and "not taken" in rec["complete"]["reason"]


class _Two:
    """The list run from files, then a given FakeRunner for the performance run."""

    def __init__(self, files, second):
        self.first, self.second, self.n = FakeRunner(files), second, 0

    def __call__(self, argv, **kw):
        self.n += 1
        return (self.first if self.n == 1 else self.second)(argv, **kw)


def test_other_locations_on_the_list_and_missing_performance_both_reach_the_reason(ws):
    code, rec, _ = _pull(ws, {"snapshot-business_profile.txt": locations_page(MINE, THEIRS)}, {})
    assert "1 other location" in rec["complete"]["reason"] and "performance" in rec["complete"]["reason"]


# ------------------------------------------------------------------ the agent-browser path

def _chrome(page_text):
    return FakeAB({("get", "url"): {"success": True, "data": {"url": PERF_URL}},
                   ("read",): {"success": True, "data": {"content": page_text}}})


def test_agent_browser_reads_the_performance_page_without_an_agent(ws, monkeypatch):
    fake = _chrome(text_page().split("\n---\n", 1)[1])
    monkeypatch.setattr(ab, "subprocess_runner", fake)
    code, rec, seq = _pull(ws, LIST)
    assert len(seq.calls) == 1, "only the location list ran an agent"
    assert rec["complete"]["value"] is True and _perf_csv(ws, rec)["calls"] == "12"
    opened = next(a for a in fake.seen if ab.command_of(a)[:2] == ["tab", "new"])
    assert PERF_URL in opened


def test_agent_browser_on_another_date_range_hands_over_to_the_agent(ws, monkeypatch):
    monkeypatch.setattr(ab, "subprocess_runner", _chrome("Last 6 months\nCalls\n500"))
    code, rec, seq = _pull(ws, LIST, {PERF: tree_page()})
    assert len(seq.calls) == 2 and rec["complete"]["value"] is True and _perf_csv(ws, rec)["calls"] == "12"


def test_agent_browser_signed_out_is_named_without_an_agent(ws, monkeypatch):
    fake = FakeAB({("get", "url"): {"success": True, "data": {"url": "https://accounts.google.com/v3/signin/x"}},
                   ("read",): {"success": True, "data": {"content": "Sign in"}}})
    monkeypatch.setattr(ab, "subprocess_runner", fake)
    code, rec, seq = _pull(ws, LIST)
    assert len(seq.calls) == 1 and rec["complete"]["value"] is False and "signed_out" in rec["complete"]["reason"]


def test_a_chrome_that_cannot_be_reached_by_either_path_is_named(ws, monkeypatch):
    def broken(argv, **kw):
        from tests.fake_agent import FakeRunner as F
        return F({}, exit_code=1)(argv, **kw)
    code, rec, _ = business_profile.pull(ws, W44, now=NOW, signed_in=True, runner=_Two(LIST, broken))
    assert rec["status"] == "ok" and rec["complete"]["value"] is False
    assert "agent-browser could not reach Chrome" in rec["complete"]["reason"]


# ------------------------------------------------------------------ the week file and the report

def _bp_run(ws, perf_rows, *, minute=0, period=None):
    from tests.test_week import _run

    files = {"locations.csv": (["id", "name", "address", "verification"],
                               [{"id": LOC, "name": "Shop", "address": "on file", "verification": "Verified"}])}
    if perf_rows is not None:
        files["performance.csv"] = (["metric", "value"], [{"metric": k, "value": v} for k, v in perf_rows.items()])
    return _run(ws, "business_profile", "ok", files, minute=minute, **({"period": period} if period else {}))


def test_the_week_summary_carries_the_performance_figures(ws):
    from tests.test_week import W

    _bp_run(ws, {"views": 1234, "views_search": 900, "views_maps": 334, "calls": 12, "directions": 1200})
    bp = week.assemble(ws, W)["sources"]["business_profile"]
    assert bp["summary"] == {"locations": 1, "verification": "Verified", "views": 1234, "views_search": 900,
                             "views_maps": 334, "calls": 12, "directions": 1200,
                             "website_clicks": "not available"}


def test_without_a_performance_file_the_summary_is_the_location_only(ws):
    from tests.test_week import W

    _bp_run(ws, None)
    assert week.assemble(ws, W)["sources"]["business_profile"]["summary"] == {"locations": 1,
                                                                              "verification": "Verified"}


def test_a_changed_performance_file_is_not_summarised(ws):
    from tests.test_week import W

    rid = _bp_run(ws, {"calls": 12})
    ws.path("data", "runs", rid, "performance.csv").write_text("metric,value\ncalls,999\n")
    assert "calls" not in week.assemble(ws, W)["sources"]["business_profile"]["summary"]


def _bp_entry(**summary):
    return {"status": "ok", "run_id": "r", "complete": True, "metrics": {},
            "summary": {"locations": 1, "verification": "Verified", **summary}}


def test_the_report_compares_the_profile_week_over_week():
    this = {"business_profile": _bp_entry(views=1234, views_search=900, views_maps=334, calls=12, directions=30,
                                          website_clicks="not available")}
    last = {"sources": {"business_profile": _bp_entry(views=1000, views_search=700, views_maps=300, calls=15,
                                                      directions=30, website_clicks=20)}}
    out = "\n".join(week_report.compare_section({"sources": this}, last, "2026-W43"))
    assert "### Google Business Profile" in out
    assert "- Calls from the profile: 12 (last week 15, -3, -20%, worse)" in out
    assert "- Direction requests: 30 (last week 30, unchanged)" in out
    assert "- Website clicks from the profile: not available" in out
    assert "- Profile views: 1,234 (last week 1,000, +234, +23%, better)" in out
    assert "- Profile views from Google Search: 900 (last week 700, +200, +29%, better)" in out


def test_the_profile_block_names_why_performance_is_missing():
    entry = {**_bp_entry(), "complete": False, "complete_reason": "performance not pulled: signed_out"}
    out = "\n".join(week_report.compare_section({"sources": {"business_profile": entry}}, None, "2026-W43"))
    assert "### Google Business Profile" in out
    assert "- Profile performance: not available (performance not pulled: signed_out)" in out
    assert "Not final yet" not in out


def test_a_profile_move_can_make_the_headline():
    this = {"business_profile": _bp_entry(views=100, calls=40, directions=3, website_clicks=5)}
    last = {"sources": {"business_profile": _bp_entry(views=100, calls=10, directions=3, website_clicks=5)}}
    moves = week_report.biggest_moves({"sources": this}, last)
    assert moves == ["Calls from the profile rose from 10 to 40 (+300%), better"]


# ------------------------------------------------------------------ review fixes

def test_a_week_across_new_year_reads_the_start_in_the_year_before():
    value, _ = extract.bp_performance(tree_page(range_text="Dec 28 – Jan 3, 2027"))
    assert value["period"] == {"start": "2026-12-28", "end": "2027-01-03"}


def test_a_driver_read_without_the_core_figures_hands_over_to_the_agent(ws, monkeypatch):
    """A half-rendered page shows the range but not every figure yet; the agent gets the page instead."""
    monkeypatch.setattr(ab, "subprocess_runner", _chrome("Oct 26 – Nov 1, 2026\nCalls\n12"))
    code, rec, seq = _pull(ws, LIST, {PERF: tree_page()})
    assert len(seq.calls) == 2 and rec["complete"]["value"] is True and _perf_csv(ws, rec)["website_clicks"] == "33"


def test_a_week_whose_performance_was_missing_can_be_pulled_again(ws):
    _, first, _ = _pull(ws, LIST, {})
    assert first["complete"]["value"] is False
    code, again, _ = _pull(ws, LIST, {PERF: tree_page()})
    assert code == 0 and again["run_id"] != first["run_id"] and again["complete"]["value"] is True
    code, _, _ = _pull(ws, LIST, {PERF: tree_page()})
    assert code == business_profile.EXIT_EXISTS  # a complete record still blocks a third pull


def test_a_stale_seal_at_the_performance_step_leaves_no_half_written_run(ws, monkeypatch):
    from mseo import seal

    seen = []

    def stale(ws):  # ready for the location step, stale by the performance step
        seen.append(1)
        if len(seen) > 1:
            raise seal.StaleSeal("settings changed")

    monkeypatch.setattr(seal, "require_pull_ready", stale)
    with pytest.raises(seal.StaleSeal):
        _pull(ws, LIST, {PERF: tree_page()})
    runs = ws.path("data", "runs")
    assert not runs.is_dir() or not any(runs.iterdir())
    assert not ws.path("data", "inbox", "snapshot-business_profile.txt").exists()
