"""record.load / load_all against an agent that can write any workspace file (pentest 2026-11-26 F2, F8)."""

import datetime as dt
import json
import os

import pytest

from mseo import workspace
from mseo.run import record
from tests.fakes import FakeKeychain
from tests.test_export_pull import W44
from tests.test_fsutil import no_hang

STARTED = dt.datetime(2026, 11, 16, 14, tzinfo=dt.timezone.utc)


@pytest.fixture
def ws(root):
    return workspace.open("fx", keychain=FakeKeychain())


@pytest.fixture
def wy(root):
    return workspace.open("fy", keychain=FakeKeychain())


def _rec(ws, source="ga4", *, rand=None, slug=None):
    run_id = record.new_run_id(source, now=STARTED, rand=rand)
    rec = record.build(run_id=run_id, workspace=slug or ws.slug, source=source, adapter="api", identity=None,
                       period=W44, account_id_expected="x", account_id_seen="x", seen_via="api:ga4", status="ok",
                       complete={"value": True, "reason": None}, files=[], started=STARTED, finished=STARTED)
    record.write(ws.path("data", "runs", run_id), rec)
    return run_id


def test_load_all_reads_this_workspace_s_records(ws):
    rid = _rec(ws)
    assert [r["run_id"] for r in record.load_all(ws)] == [rid]


def test_a_fifo_record_is_skipped_and_load_all_returns(ws):
    good = _rec(ws, rand="aaaa")
    bad_dir = ws.path("data", "runs", record.new_run_id("ga4", now=STARTED, rand="bbbb"))
    bad_dir.mkdir(parents=True)
    os.mkfifo(bad_dir / record.RECORD_FILE)
    with no_hang():
        assert [r["run_id"] for r in record.load_all(ws)] == [good]


def test_load_of_a_fifo_record_raises_at_once(ws):
    run_dir = ws.path("data", "runs", "20261116T140000Z-ga4-cccc")
    run_dir.mkdir(parents=True)
    os.mkfifo(run_dir / record.RECORD_FILE)
    with no_hang(), pytest.raises(OSError):
        record.load(run_dir / record.RECORD_FILE)


def test_a_symlinked_run_folder_of_another_workspace_is_not_read(ws, wy):
    """F8: a link from fx/data/runs to a run folder of fy must not count as fresh data for fx."""
    foreign = _rec(wy, rand="dddd")
    runs = ws.path("data", "runs")
    runs.mkdir(parents=True, exist_ok=True)
    (runs / foreign).symlink_to(wy.path("data", "runs", foreign), target_is_directory=True)
    assert record.load_all(ws) == []


def test_a_symlinked_record_file_is_not_read(ws, wy):
    foreign = _rec(wy, rand="eeee")
    run_dir = ws.path("data", "runs", foreign)
    run_dir.mkdir(parents=True)
    (run_dir / record.RECORD_FILE).symlink_to(wy.path("data", "runs", foreign, record.RECORD_FILE))
    assert record.load_all(ws) == []


def test_a_record_naming_another_workspace_is_refused(ws):
    """F8: a copied record keeps its `workspace` field; it must not load as this workspace's."""
    rid = _rec(ws, slug="fy")
    assert record.load_all(ws) == []
    with pytest.raises(record.RecordInvalid, match="workspace"):
        record.load(ws.path("data", "runs", rid, record.RECORD_FILE), workspace="fx")


def test_load_without_a_workspace_still_checks_the_schema(ws):
    rid = _rec(ws)
    path = ws.path("data", "runs", rid, record.RECORD_FILE)
    data = json.loads(path.read_text())
    data["status"] = "nonsense"
    path.write_text(json.dumps(data))
    with pytest.raises(record.RecordInvalid):
        record.load(path)


def test_a_non_utf8_record_is_a_value_error(ws):
    run_dir = ws.path("data", "runs", "20261116T140000Z-ga4-ffff")
    run_dir.mkdir(parents=True)
    (run_dir / record.RECORD_FILE).write_bytes(b"\xff\xfe{")
    with pytest.raises(ValueError):
        record.load(run_dir / record.RECORD_FILE)
    assert record.load_all(ws) == []


def test_the_run_schema_refuses_a_trailing_newline_and_non_ascii_digits():
    """The run.v2 patterns end in \\Z with ASCII digits, as outcome.v1 does (pentest F10)."""
    import json
    import re
    from importlib import resources

    schema = json.loads(resources.files("mseo.schema").joinpath("run.v2.json").read_text())
    pat = re.compile(schema["properties"]["run_id"]["pattern"])
    assert pat.search("20261102T060000Z-ga4-ab12")
    for bad in ("20261102T060000Z-ga4-ab12\n", "２0261102T060000Z-ga4-ab12", "20261102T060000Z-ga4-ab12x"):
        assert not pat.search(bad)
