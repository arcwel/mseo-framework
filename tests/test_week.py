"""M2 step 12 (build plan A4): `mseo week assemble` writes data/weeks/<W>.json (mseo.week/1) from ok records only."""

import csv
import datetime as dt
import json

import pytest

from mseo import cli, week, workspace
from mseo.fsutil import sha256_file
from mseo.run import record
from tests.conftest import FX
from tests.fakes import FakeKeychain

W = "2026-W44"
PERIOD = record.week_period(W, FX["timezone"])
NOW = dt.datetime(2026, 11, 7, 16, 0, tzinfo=dt.timezone.utc)


@pytest.fixture
def ws(root):
    return workspace.open("fx", keychain=FakeKeychain())


def _csv(path, fields, rows):
    with path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


def _run(ws, source, status, files: dict, *, period=PERIOD, minute=0, shared=False, job_id=None):
    started = NOW + dt.timedelta(minutes=minute)
    run_id = record.new_run_id(source, now=started)
    folder = ws.path("data", "runs", run_id)
    folder.mkdir(parents=True)
    entries = []
    for name, (fields, rows) in files.items():
        _csv(folder / name, fields, rows)
        entries.append({"path": name, "sha256": sha256_file(folder / name), "rows": len(rows), "truncated": False})
    ok = status == "ok"
    rec = record.build(run_id=run_id, job_id=job_id, workspace="fx", source=source, adapter="export", identity=FX["identity"]["email"],
                       identity_shared=shared, period=period, account_id_expected=ws.account(source),
                       account_id_seen=ws.account(source) if ok else None, seen_via="page:test_header" if ok else "none",
                       status=status, complete={"value": ok, "reason": None if ok else status}, files=entries if ok else [],
                       started=started, finished=started, error=None if status in ("ok", "empty") else "for the test")
    record.write(folder, rec)
    return run_id


SC_DATES = [{"date": "2026-10-26", "clicks": 2, "impressions": 100, "ctr": 0.02, "position": 10.0},
            {"date": "2026-10-27", "clicks": 3, "impressions": 300, "ctr": 0.01, "position": 20.0}]
GA4 = [{"date": "2026-10-26", "channel": "Organic Search", "sessions": 5, "totalUsers": "", "engagedSessions": 2,
        "keyEvents": 1},
       {"date": "2026-10-27", "channel": "Organic Search", "sessions": 4, "totalUsers": "", "engagedSessions": 1,
        "keyEvents": 0},
       {"date": "2026-10-27", "channel": "Direct", "sessions": 3, "totalUsers": "", "engagedSessions": 3,
        "keyEvents": 0}]
ADS = [{"campaign": "Campaign A", "campaign_type": "Search", "status": "Eligible", "currency": "USD", "cost": 10.5,
        "clicks": 4, "impressions": 200, "conversions": 1.5, "calls": 2},
       {"campaign": "Campaign B", "campaign_type": "Search", "status": "Eligible", "currency": "USD", "cost": 1.25,
        "clicks": 1, "impressions": 50, "conversions": 0, "calls": 0}]


def _all_ok(ws):
    return {"search_console": _run(ws, "search_console", "ok", {"dates.csv": (list(SC_DATES[0]), SC_DATES)}),
            "ga4": _run(ws, "ga4", "ok", {"traffic.csv": (list(GA4[0]), GA4)}),
            "google_ads": _run(ws, "google_ads", "ok", {"campaigns.csv": (list(ADS[0]), ADS)})}


def test_metrics_are_week_totals_from_the_normalized_files(ws):
    ids = _all_ok(ws)
    out = week.assemble(ws, W)
    sc, ga, ads = (out["sources"][s] for s in ("search_console", "ga4", "google_ads"))
    assert sc["run_id"] == ids["search_console"] and sc["status"] == "ok" and sc["complete"] is True
    assert sc["metrics"] == {"clicks": 5, "impressions": 400, "ctr": pytest.approx(5 / 400),
                             "position": pytest.approx((10 * 100 + 20 * 300) / 400)}
    assert ga["metrics"]["sessions"] == 12 and ga["metrics"]["engagedSessions"] == 6 and ga["metrics"]["keyEvents"] == 1
    assert ga["metrics"]["totalUsers"] is None  # not in the export, and not additive across days and channels
    assert ga["by_channel"]["Organic Search"]["sessions"] == 9 and ga["by_channel"]["Direct"]["sessions"] == 3
    assert ads["metrics"] == {"cost": pytest.approx(11.75), "clicks": 5, "impressions": 250,
                              "conversions": pytest.approx(1.5), "calls": 2}
    assert ads["by_campaign"]["Campaign A"]["cost"] == pytest.approx(10.5)


def test_the_file_is_written_where_agents_cannot_write(ws):
    _all_ok(ws)
    week.assemble(ws, W)
    data = json.loads(ws.path("data", "weeks", f"{W}.json").read_text())
    assert data["schema_version"] == "mseo.week/1" and data["workspace"] == "fx" and data["week"] == W


def test_a_source_without_an_ok_record_is_not_available_never_zero(ws):
    _run(ws, "ga4", "layout_changed", {})
    out = week.assemble(ws, W)
    ga = out["sources"]["ga4"]
    assert (ga["status"], ga["run_id"], ga["metrics"]) == ("not available", None, {})
    assert "no ok record" in ga["reason"]
    assert out["sources"]["search_console"]["status"] == "not available"


def test_the_latest_ok_record_for_the_week_wins(ws):
    _run(ws, "google_ads", "ok", {"campaigns.csv": (list(ADS[0]), ADS[:1])}, minute=0)
    newer = _run(ws, "google_ads", "ok", {"campaigns.csv": (list(ADS[0]), ADS)}, minute=5)
    _run(ws, "google_ads", "error", {}, minute=9)
    assert week.assemble(ws, W)["sources"]["google_ads"]["run_id"] == newer


def test_a_job_s_week_uses_only_that_job_s_records(ws):
    _run(ws, "google_ads", "ok", {"campaigns.csv": (list(ADS[0]), ADS)}, minute=0, job_id="20261101T000000Z-weekly-0a10")
    _run(ws, "google_ads", "error", {}, minute=5, job_id="20261108T200000Z-weekly-0b20")
    out = week.assemble(ws, W, job_id="20261108T200000Z-weekly-0b20")
    assert out["job_id"] == "20261108T200000Z-weekly-0b20"
    ads = out["sources"]["google_ads"]
    assert ads["status"] == "not available" and ads["run_id"] is None and "error" in ads["reason"]


def test_a_rerun_the_same_day_keeps_the_sources_an_earlier_job_that_day_pulled(ws):
    """Asked 2026-11-16 (first customer, W46): four runs that morning each pulled every source at least once but never all in one
    run. A report may mix the same day's pulls, so a re-run only has to land the sources still missing."""
    early = _run(ws, "google_ads", "ok", {"campaigns.csv": (list(ADS[0]), ADS)}, minute=0,
                 job_id="20261107T160000Z-weekly-0a10")
    _run(ws, "google_ads", "error", {}, minute=30, job_id="20261107T163000Z-weekly-0c30")
    out = week.assemble(ws, W, job_id="20261107T163000Z-weekly-0c30")
    assert out["sources"]["google_ads"]["status"] == "ok" and out["sources"]["google_ads"]["run_id"] == early


def test_a_same_day_mix_takes_the_newest_ok_pull(ws):
    _run(ws, "google_ads", "ok", {"campaigns.csv": (list(ADS[0]), ADS)}, minute=0, job_id="20261107T160000Z-weekly-0a10")
    newer = _run(ws, "google_ads", "ok", {"campaigns.csv": (list(ADS[0]), ADS)}, minute=30,
                 job_id="20261107T163000Z-weekly-0c30")
    _run(ws, "google_ads", "error", {}, minute=50, job_id="20261107T165000Z-weekly-0d50")
    assert week.assemble(ws, W, job_id="20261107T165000Z-weekly-0d50")["sources"]["google_ads"]["run_id"] == newer


def test_pulled_today_names_a_good_pull_from_that_day_only(ws):
    early = _run(ws, "google_ads", "ok", {"campaigns.csv": (list(ADS[0]), ADS)}, job_id="20261107T160000Z-weekly-0a10")
    assert week.pulled_today(ws, "google_ads", PERIOD, "2026-11-07") == early
    assert week.pulled_today(ws, "google_ads", PERIOD, "2026-11-08") is None
    assert week.pulled_today(ws, "ga4", PERIOD, "2026-11-07") is None


def test_a_blind_sheet_pull_is_not_a_good_pull_for_the_day(ws):
    _sheet_run(ws)
    assert week.pulled_today(ws, "google_ads", PERIOD, "2026-11-07") is None


def test_the_report_says_a_week_mixes_the_job_day_s_pulls(ws):
    from mseo import week_report

    line = week_report._provenance({"job_id": "20261107T163000Z-weekly-0c30", "pulled_on": "2026-11-07"})
    assert "2026-11-07" in line and "20261107T163000Z-weekly-0c30" in line and "earlier day" in line


def test_a_job_that_did_not_pull_a_source_says_so(ws):
    _run(ws, "google_ads", "ok", {"campaigns.csv": (list(ADS[0]), ADS)}, job_id="20261101T000000Z-weekly-0a10")
    ads = week.assemble(ws, W, job_id="20261108T200000Z-weekly-0b20")["sources"]["google_ads"]
    assert ads["status"] == "not available" and "20261108T200000Z-weekly-0b20" in ads["reason"]


def test_a_record_for_another_week_is_ignored(ws):
    _run(ws, "google_ads", "ok", {"campaigns.csv": (list(ADS[0]), ADS)}, period=record.week_period("2026-W43", FX["timezone"]))
    assert week.assemble(ws, W)["sources"]["google_ads"]["status"] == "not available"


def test_incomplete_and_shared_are_carried(ws):
    rid = _run(ws, "google_ads", "ok", {"campaigns.csv": (list(ADS[0]), ADS)}, shared=True)
    path = ws.path("data", "runs", rid, "record.json")
    rec = json.loads(path.read_text())
    rec["complete"] = {"value": False, "reason": "within reporting lag"}
    path.write_text(json.dumps(rec))
    ads = week.assemble(ws, W)["sources"]["google_ads"]
    assert ads["complete"] is False and ads["identity_shared"] is True


def test_a_changed_file_is_refused(ws):
    rid = _run(ws, "google_ads", "ok", {"campaigns.csv": (list(ADS[0]), ADS)})
    with ws.path("data", "runs", rid, "campaigns.csv").open("a") as fh:
        fh.write("Campaign C,Search,Eligible,USD,999,1,1,0,0\n")
    ads = week.assemble(ws, W)["sources"]["google_ads"]
    assert ads["status"] == "not available" and "sha256" in ads["reason"]


def test_cli_week_assemble(ws, capsys):
    _all_ok(ws)
    assert cli.main(["week", "assemble", "--workspace", "fx", "--week", W, "--json"], keychain=FakeKeychain()) == 0
    assert json.loads(capsys.readouterr().out)["sources"]["google_ads"]["status"] == "ok"


SMART_ACTION = {"name": "Calls from Smart Campaign Ads", "type": "SMART_CAMPAIGN_TRACKED_CALLS",
                "category": "PHONE_CALL_LEAD", "status": "ENABLED", "primary": "true", "counting_type": "ONE_PER_CLICK",
                "origin": "GOOGLE_HOSTED", "in_conversions": "false"}


def _sheet_run(ws, *, campaigns=(), actions=(SMART_ACTION,), minute=0):
    """A Scripts Sheet run: every sheet table, empty unless given."""
    from mseo.adapters import google_ads_sheet as sheet

    files = {f: (sheet.fields(n), []) for n, f in sheet.TABLE_FILES.items()}
    files["campaigns.csv"] = (sheet.fields("campaigns"), [dict.fromkeys(sheet.fields("campaigns"), "") | c
                                                           for c in campaigns])
    files["conversion_actions.csv"] = (sheet.fields("conversion_actions"), list(actions))
    return _run(ws, "google_ads", "ok", files, minute=minute)


def test_a_sheet_that_cannot_see_the_smart_campaign_leaves_ads_totals_not_available(ws):
    """Live 2026-11-11 (first customer, W45): the Ads UI showed $131.21 on the Smart campaign while every Ads Script query,
    account totals included, returned zero, so the sheet's empty campaigns table is not a zero week."""
    sheet_run = _sheet_run(ws)
    entry = week.assemble(ws, W)["sources"]["google_ads"]
    assert entry["status"] == "not available" and entry["metrics"] == {} and entry["run_id"] is None
    assert "Smart campaign" in entry["reason"] and sheet_run in entry["reason"]


def test_totals_for_a_smart_campaign_come_from_the_report_editor_run_and_tables_from_the_sheet(ws):
    sheet_run = _sheet_run(ws)
    ui_run = _run(ws, "google_ads", "ok", {"campaigns.csv": (list(ADS[0]), ADS)}, minute=1)
    entry = week.assemble(ws, W)["sources"]["google_ads"]
    assert entry["status"] == "ok" and entry["run_id"] == ui_run and entry["tables_run_id"] == sheet_run
    assert entry["metrics"]["cost"] == 11.75 and entry["metrics"]["clicks"] == 5
    assert "conversion_actions" in entry["tables"]


def test_a_report_editor_run_older_than_the_blind_sheet_run_is_not_used(ws):
    """Its totals predate the sheet run that found the blind spot, so a failed retry must not fall back on them."""
    _run(ws, "google_ads", "ok", {"campaigns.csv": (list(ADS[0]), ADS)})
    _sheet_run(ws, minute=1)
    entry = week.assemble(ws, W)["sources"]["google_ads"]
    assert entry["status"] == "not available" and "since" in entry["reason"]


def test_an_unreadable_sheet_table_is_not_a_crash(ws):
    sheet_run = _sheet_run(ws)
    rec = record.load(ws.path("data", "runs", sheet_run, "record.json"))
    fields = ",".join(__import__("mseo.adapters.google_ads_sheet", fromlist=["x"]).fields("campaigns"))
    ws.path("data", "runs", sheet_run, "campaigns.csv").write_text(fields + "\n" + ",".join(["x"] * 14) + "\n")
    assert week.smart_blind_run(ws, rec) is False


def test_blind_sheet_without_totals_names_the_sheet_run_until_a_report_editor_run_follows(ws):
    sheet_run = _sheet_run(ws)
    assert week.blind_sheet_without_totals(ws, PERIOD)["run_id"] == sheet_run
    _run(ws, "google_ads", "ok", {"campaigns.csv": (list(ADS[0]), ADS)}, minute=1)
    assert week.blind_sheet_without_totals(ws, PERIOD) is None


def test_a_search_row_beside_an_unseen_smart_campaign_is_still_blind(ws):
    """Live 2026-11-16 (first customer, W46): a new Search campaign put one zero row in the sheet while the Smart campaign that
    spends stayed invisible, so the week read $0 and the Report Editor pull never ran."""
    row = {"campaign": "Search | Repairs + Extras", "campaign_type": "SEARCH", "status": "PAUSED",
           "cost": 0, "clicks": 0, "impressions": 0, "conversions": 0}
    sheet_run = _sheet_run(ws, campaigns=[row])
    rec = record.load(ws.path("data", "runs", sheet_run, "record.json"))
    assert week.smart_blind_run(ws, rec) is True


def test_a_sheet_with_campaign_rows_keeps_its_own_totals(ws):
    row = {"campaign": "Campaign A", "campaign_type": "SEARCH", "status": "ENABLED", "cost": 3, "clicks": 2,
           "impressions": 9, "conversions": 1}
    sheet_run = _sheet_run(ws, campaigns=[row], actions=())
    _run(ws, "google_ads", "ok", {"campaigns.csv": (list(ADS[0]), ADS)}, minute=-1)
    entry = week.assemble(ws, W)["sources"]["google_ads"]
    assert entry["run_id"] == sheet_run and entry["metrics"]["cost"] == 3 and "tables_run_id" not in entry


# ------------------------------------------------------------------ every enabled source (weekly resilience, Stage A)

def _skip(ws, source, cls, *, minute=0):
    from mseo.runner import weekly

    return weekly._skip_record(ws, source, cls, f"for the test: {cls}", PERIOD, None,
                               NOW + dt.timedelta(minutes=minute))


def test_every_enabled_source_has_an_entry(ws):
    _all_ok(ws)
    _skip(ws, "business_profile", "no_access")
    out = week.assemble(ws, W)
    assert list(out["sources"]) == ["search_console", "ga4", "google_ads", "business_profile", "open_seo", "ai_visibility"]
    bp, rank = out["sources"]["business_profile"], out["sources"]["open_seo"]
    assert bp["status"] == "not available" and bp["failure_class"] == "no_access" and "no_access" in bp["reason"]
    assert rank["status"] == "not available" and rank["failure_class"] == "not_run" and rank["run_id"] is None
    record.check_schema("week.v1.json", out)


def test_an_ok_business_profile_has_no_metrics_and_no_file_check(ws):
    rid = _run(ws, "business_profile", "ok", {"locations.csv": (["id", "name", "address", "verification"], [])})
    bp = week.assemble(ws, W)["sources"]["business_profile"]
    assert bp == {"status": "ok", "run_id": rid, "complete": True, "identity_shared": False, "metrics": {},
                  "summary": {"locations": 0, "verification": "none"}}


def test_the_latest_record_names_the_class(ws):
    _skip(ws, "ga4", "budget_exceeded", minute=0)
    _skip(ws, "ga4", "login_expired", minute=5)
    assert week.assemble(ws, W)["sources"]["ga4"]["failure_class"] == "login_expired"


def test_a_failed_record_without_a_class_is_classified_by_its_status(ws):
    _run(ws, "ga4", "layout_changed", {})  # written before records carried failure_class
    assert week.assemble(ws, W)["sources"]["ga4"]["failure_class"] == "page_changed"


def test_an_ok_record_whose_file_changed_is_an_agent_error(ws):
    rid = _run(ws, "google_ads", "ok", {"campaigns.csv": (list(ADS[0]), ADS)})
    with ws.path("data", "runs", rid, "campaigns.csv").open("a") as fh:
        fh.write("Campaign C,Search,Eligible,USD,999,1,1,0,0\n")
    ads = week.assemble(ws, W)["sources"]["google_ads"]
    assert ads["status"] == "not available" and ads["failure_class"] == "agent_error"


def test_an_old_week_file_still_loads(ws):
    old = {"schema_version": "mseo.week/1", "workspace": "fx", "week": W, "period": PERIOD, "assembled": "x",
           "sources": {"ga4": {"status": "not available", "run_id": None, "metrics": {}, "reason": "no ok record"}}}
    ws.path("data", "weeks").mkdir(parents=True)
    ws.path("data", "weeks", f"{W}.json").write_text(json.dumps(old))
    assert week.load(ws, W) == old


def test_an_empty_open_seo_record_is_an_ok_entry(ws):
    rid = _run(ws, "open_seo", "empty", {})
    rank = week.assemble(ws, W)["sources"]["open_seo"]
    assert rank == {"status": "ok", "run_id": rid, "complete": False, "identity_shared": False, "metrics": {},
                    "complete_reason": "empty"}


def test_an_empty_record_of_a_metrics_source_gets_no_class(ws):
    _run(ws, "ga4", "empty", {})
    ga = week.assemble(ws, W)["sources"]["ga4"]
    assert ga["status"] == "not available" and "failure_class" not in ga and "empty" in ga["reason"]


def test_companions_come_from_the_source_registry():
    from mseo import sources

    assert week.COMPANIONS is sources.COMPANIONS


def test_week_sources_adds_the_companion_of_an_enabled_parent(ws):
    listed = week.week_sources(ws)
    assert "open_seo" in listed and "ai_visibility" in listed
    assert listed.index("ai_visibility") > listed.index("open_seo")
