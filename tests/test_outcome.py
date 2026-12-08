"""outcome.load against a planted file (pentest 2026-11-26 F2, F10)."""

import datetime as dt
import json
import os

import pytest

from mseo import workspace
from mseo.run import outcome, record
from tests.fakes import FakeKeychain
from tests.test_fsutil import no_hang

STARTED = dt.datetime(2026, 11, 20, 17, tzinfo=dt.timezone.utc)


@pytest.fixture
def ws(root):
    return workspace.open("fx", keychain=FakeKeychain())


def _write(ws, **change):
    out = outcome.build(job_id=outcome.new_job_id(kind="weekly", now=STARTED, rand="931f"), workspace=ws.slug,
                        status="ok", scheduled_for=STARTED, started=STARTED, finished=STARTED, run_ids=[],
                        identity_check={}, identity_shared=False, usage=None, error=None)
    path = outcome.write(ws.path("data", "outcomes"), out)
    if change:
        data = json.loads(path.read_text())
        data.update(change)
        path.write_text(json.dumps(data))
    return path


def test_an_outcome_loads(ws):
    assert outcome.load(_write(ws))["job_id"] == "20261120T170000Z-weekly-931f"


def test_a_fifo_outcome_raises_at_once(ws):
    folder = ws.path("data", "outcomes")
    folder.mkdir(parents=True, exist_ok=True)
    os.mkfifo(folder / "20260101T000000Z-weekly-aaaa.json")
    with no_hang(), pytest.raises(OSError):
        outcome.load(folder / "20260101T000000Z-weekly-aaaa.json")


def test_a_symlinked_outcome_is_refused(ws, tmp_path):
    real = _write(ws)
    link = real.with_name("20261121T170000Z-weekly-bbbb.json")
    link.symlink_to(real)
    with pytest.raises(OSError):
        outcome.load(link)


def test_a_job_id_with_a_trailing_newline_is_refused(ws):
    """F10: the schema's `^...$` pattern lets "...-931f\\n" through; load must not."""
    path = _write(ws, job_id="20261120T170000Z-weekly-931f\n")
    with pytest.raises(record.RecordInvalid, match="job_id"):
        outcome.load(path)


@pytest.mark.parametrize("job_id", ["20261120T170000Z-weekly-931f\n", "２0261120T170000Z-weekly-931f",
                                    "20261120T170000Z-weekly-931f-x"])
def test_job_of_needs_the_whole_id(job_id):
    with pytest.raises(record.RecordInvalid):
        outcome.job_of({"job_id": job_id})


def _schema_outcome(job_id: str) -> dict:
    return {**outcome.build(job_id="20261120T170000Z-weekly-931f", workspace="fx", status="ok", scheduled_for=STARTED,
                            started=STARTED, finished=STARTED, run_ids=[], identity_check={}, identity_shared=False,
                            usage=None, error=None), "job_id": job_id}


@pytest.mark.parametrize("job_id", ["20261120T170000Z-weekly-931f\n", "２0261120T170000Z-weekly-931f",
                                    "2026112٠T170000Z-weekly-931f", "20261120T170000Z-weekly-931f-x"])
def test_the_outcome_schema_alone_refuses_a_job_id_that_is_not_exactly_one(job_id):
    """The schema is checked by the watchdog and every reader: its job_id pattern must stop a trailing newline and
    non-ASCII digits by itself (Python's `$` matches before a final newline and `\\d` matches any Unicode digit)."""
    with pytest.raises(record.RecordInvalid, match="job_id"):
        record.check_schema("outcome.v1.json", _schema_outcome(job_id))


def test_the_outcome_schema_takes_a_real_job_id():
    record.check_schema("outcome.v1.json", _schema_outcome("20261120T170000Z-test-0a9f"))


def test_job_of_names_the_kind():
    assert outcome.job_of({"job_id": "20261120T170000Z-monthly-931f"}) == "monthly"
