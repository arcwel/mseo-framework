"""Pentest 2026-11-26 F9 (second half): a link in a run folder costs that source its week, never the whole assemble."""

import shutil

import pytest

from mseo import week, workspace
from tests.fakes import FakeKeychain
from tests.test_week import GA4, SC_DATES, _run

W = "2026-W44"
GA4_FIELDS = ["date", "channel", "sessions", "totalUsers", "engagedSessions", "keyEvents"]
SC_FIELDS = ["date", "clicks", "impressions", "ctr", "position"]


@pytest.fixture
def ws(root):
    return workspace.open("fx", keychain=FakeKeychain())


def _swap_for_link(ws, run_id: str, name: str, target) -> None:
    path = ws.root / "data" / "runs" / run_id / name
    shutil.copyfile(path, target)  # same bytes, so the sha256 in the record would still match through the link
    path.unlink()
    path.symlink_to(target)


@pytest.mark.parametrize("where", ["outside", "inside"])
def test_a_linked_metrics_file_makes_only_its_source_not_available(ws, tmp_path, where):
    sc = _run(ws, "search_console", "ok", {"dates.csv": (SC_FIELDS, SC_DATES)})
    ga = _run(ws, "ga4", "ok", {"traffic.csv": (GA4_FIELDS, GA4)}, minute=1)
    target = tmp_path / "elsewhere.csv" if where == "outside" else ws.root / "data" / "runs" / ga / "copy.csv"
    _swap_for_link(ws, ga, "traffic.csv", target)

    out = week.assemble(ws, W)

    ga4 = out["sources"]["ga4"]
    assert ga4["status"] == "not available" and ga4["failure_class"] == "agent_error"
    assert "link" in ga4["reason"] and str(tmp_path) not in ga4["reason"] and str(ws.root) not in ga4["reason"]
    assert out["sources"]["search_console"]["status"] == "ok" and out["sources"]["search_console"]["run_id"] == sc
    assert ws.path("data", "weeks", f"{W}.json").is_file()


def test_a_linked_summary_file_leaves_the_entry_without_a_summary(ws, tmp_path):
    bp = _run(ws, "business_profile", "ok", {"locations.csv": (["name", "title"], [{"name": "l/1", "title": "x"}])})
    _swap_for_link(ws, bp, "locations.csv", tmp_path / "elsewhere.csv")

    entry = week.assemble(ws, W)["sources"]["business_profile"]

    assert entry["status"] == "ok" and "summary" not in entry


def test_a_linked_run_folder_still_gives_not_available(ws, tmp_path):
    ga = _run(ws, "ga4", "ok", {"traffic.csv": (GA4_FIELDS, GA4)})
    folder = ws.root / "data" / "runs" / ga
    moved = tmp_path / ga
    shutil.move(folder, moved)
    folder.symlink_to(moved, target_is_directory=True)

    assert week.assemble(ws, W)["sources"]["ga4"]["status"] == "not available"


def test_a_linked_run_folder_reason_names_no_path(ws, tmp_path):
    ga = _run(ws, "ga4", "ok", {"traffic.csv": (GA4_FIELDS, GA4)})
    folder = ws.root / "data" / "runs" / ga
    shutil.move(folder, tmp_path / ga)
    folder.symlink_to(tmp_path / ga, target_is_directory=True)

    entry = week.assemble(ws, W)["sources"]["ga4"]

    assert str(tmp_path) not in entry["reason"] and str(ws.root) not in entry["reason"]


def test_a_linked_campaigns_file_makes_only_google_ads_not_available(ws, tmp_path):
    from tests.test_week import ADS

    ads = _run(ws, "google_ads", "ok", {"campaigns.csv": (list(ADS[0]), ADS)})
    _run(ws, "ga4", "ok", {"traffic.csv": (GA4_FIELDS, GA4)}, minute=1)
    _swap_for_link(ws, ads, "campaigns.csv", tmp_path / "elsewhere.csv")

    out = week.assemble(ws, W)

    assert out["sources"]["google_ads"]["status"] == "not available"
    assert str(tmp_path) not in out["sources"]["google_ads"]["reason"]
    assert out["sources"]["ga4"]["status"] == "ok"


# Review of the F9 fix: a recorded file that is malformed, huge, or an agent's free text never breaks the week.

def test_a_malformed_metrics_export_makes_only_its_source_not_available(ws):
    bad = [dict(GA4[0], sessions="abc")]
    _run(ws, "ga4", "ok", {"traffic.csv": (GA4_FIELDS, bad)})  # its sha256 is recorded: no forgery needed
    _run(ws, "search_console", "ok", {"dates.csv": (SC_FIELDS, SC_DATES)}, minute=1)

    out = week.assemble(ws, W)

    assert out["sources"]["ga4"]["status"] == "not available" and out["sources"]["ga4"]["failure_class"] == "agent_error"
    assert out["sources"]["search_console"]["status"] == "ok"


def test_a_short_ga4_row_makes_ga4_not_available(ws):
    ga = _run(ws, "ga4", "ok", {"traffic.csv": (GA4_FIELDS, GA4)})
    path = ws.root / "data" / "runs" / ga / "traffic.csv"
    path.write_text(",".join(GA4_FIELDS) + "\n2026-10-26\n2026-10-27,Direct,3,,3,0\n")  # a None and a str channel
    _rehash(ws, ga, "traffic.csv")

    assert week.assemble(ws, W)["sources"]["ga4"]["status"] == "not available"


def test_a_sparse_giant_run_file_is_refused_without_reading_it(ws):
    import os

    ga = _run(ws, "ga4", "ok", {"traffic.csv": (GA4_FIELDS, GA4)})
    path = ws.root / "data" / "runs" / ga / "traffic.csv"
    os.truncate(path, 100 * 1024 ** 3)  # 100 GB, no disk used

    assert week.assemble(ws, W)["sources"]["ga4"]["status"] == "not available"


def test_a_record_error_with_a_path_is_written_without_it(ws):
    ga = _run(ws, "ga4", "error", {})
    _edit_record(ws, ga, error="could not read /Users/someone/other-customer/secret.csv " + "x" * 500)

    reason = week.assemble(ws, W)["sources"]["ga4"]["reason"]

    assert "/Users" not in reason and "other-customer" not in reason and "<path>" in reason
    assert len(reason) < 400


def test_an_incomplete_reason_with_a_path_is_written_without_it(ws):
    bp = _run(ws, "business_profile", "ok", {"locations.csv": (["name", "title"], [{"name": "l/1", "title": "x"}])})
    _edit_record(ws, bp, complete={"value": False, "reason": "see ../other-customer/data for the rest"})

    entry = week.assemble(ws, W)["sources"]["business_profile"]

    assert "other-customer" not in entry["complete_reason"] and "<path>" in entry["complete_reason"]


def test_sha256_file_streams_and_honours_its_cap(tmp_path):
    import hashlib

    from mseo.fsutil import sha256_file

    path = tmp_path / "f"
    path.write_bytes(b"a" * (3 * 1024 * 1024 + 7))
    assert sha256_file(path) == hashlib.sha256(path.read_bytes()).hexdigest()
    assert sha256_file(path, cap=1024) is None
    assert sha256_file(path, cap=10 * 1024 * 1024) == sha256_file(path)


def _record_path(ws, run_id: str):
    from mseo.run.record import RECORD_FILE

    return ws.root / "data" / "runs" / run_id / RECORD_FILE


def _edit_record(ws, run_id: str, **fields) -> None:
    import json

    path = _record_path(ws, run_id)
    rec = json.loads(path.read_text())
    rec.update(fields)
    path.write_text(json.dumps(rec))


def _rehash(ws, run_id: str, name: str) -> None:
    import json

    from mseo.fsutil import sha256_file

    path = _record_path(ws, run_id)
    rec = json.loads(path.read_text())
    for f in rec["files"]:
        if f["path"] == name:
            f["sha256"] = sha256_file(path.parent / name)
    path.write_text(json.dumps(rec))


def test_a_relative_path_in_record_text_is_written_without_its_first_folder(ws):
    ga = _run(ws, "ga4", "error", {})
    _edit_record(ws, ga, error="fy/data/runs/x failed; see mseo-workspaces/fy/customer.json")

    reason = week.assemble(ws, W)["sources"]["ga4"]["reason"]

    assert "fy" not in reason.split("latest")[1].replace(ga, "") and "mseo-workspaces" not in reason
