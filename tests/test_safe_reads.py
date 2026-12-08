"""Pentest 2026-11-26 F2 follow-up: every workspace file the watchdog and the jobs read goes through
fsutil.read_regular, so a FIFO, a symlink out or a device planted by an agent is refused at once (a clear error or an
`unreadable` finding), never waited on. Each test runs under a short alarm that raises a BaseException."""

import datetime as dt
import json
import os
import signal
from contextlib import contextmanager

import pytest

from mseo import seal, watchdog, week, workspace
from mseo.ads import batch as batch_mod
from mseo.runner import wrap
from tests.fakes import FakeKeychain
from tests.test_watchdog import NOW, _conds, _outcome, _ws
from tests.test_watchdog import env as env  # noqa: F401 - fixture

BATCH_ID = "20261109T120000Z-fx-ab12"


class Hung(BaseException):
    """Raised by the alarm: a BaseException, so no `except Exception` in the code under test can swallow it."""


@contextmanager
def no_hang(seconds: int = 3):
    def fire(signum, frame):
        raise Hung(f"blocked for {seconds}s")

    old = signal.signal(signal.SIGALRM, fire)
    signal.alarm(seconds)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def _fifo(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    os.mkfifo(path)


# ------------------------------------------------------------------ one reader per path


def test_workspace_open_refuses_a_fifo_customer_json(root):
    _fifo(root / "fx" / "customer.json")
    with no_hang(), pytest.raises(workspace.ConfigInvalid, match="not a regular file"):
        workspace.open("fx", keychain=FakeKeychain())


def test_workspace_open_refuses_a_symlinked_customer_json(root):
    cfg = root / "fx" / "customer.json"
    cfg.unlink()
    cfg.symlink_to(root / "fy" / "customer.json")
    with no_hang(), pytest.raises(workspace.ConfigInvalid):
        workspace.open("fx", keychain=FakeKeychain())


def test_week_load_refuses_a_fifo(env):
    ws = _ws()
    _fifo(ws.path("data", "weeks", "2026-W45.json"))
    with no_hang(), pytest.raises(week.WeekError, match="not a regular file"):
        week.load(ws, "2026-W45")


def test_week_read_refuses_a_fifo_csv(tmp_path):
    _fifo(tmp_path / "export.csv")
    with no_hang(), pytest.raises(OSError):
        week._read(tmp_path / "export.csv")


def test_week_read_still_reads_a_csv(tmp_path):
    (tmp_path / "export.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    assert week._read(tmp_path / "export.csv") == [{"a": "1", "b": "2"}]


def test_load_batch_refuses_a_fifo(env):
    ws = _ws()
    _fifo(ws.path("data", "batches", f"{BATCH_ID}.json"))
    with no_hang(), pytest.raises(batch_mod.BatchError, match="not a regular file"):
        batch_mod.load_batch(ws, BATCH_ID)


def test_load_batch_still_says_no_batch_when_it_is_missing(env):
    with pytest.raises(batch_mod.BatchError, match="no batch"):
        batch_mod.load_batch(_ws(), BATCH_ID)


def test_batches_skip_a_fifo_and_a_symlink(env):
    ws = _ws()
    _fifo(ws.path("data", "batches", f"{BATCH_ID}.json"))
    outside = ws.root.parent / "fy" / "planted.json"
    outside.write_text(json.dumps({"batch_id": "20261109T120000Z-fx-cd34", "workspace": "fx"}))
    ws.path("data", "batches", "20261109T120000Z-fx-cd34.json").symlink_to(outside)
    with no_hang():
        assert batch_mod._batches(ws) == []


def test_job_run_ids_skip_a_fifo_and_a_symlinked_run_folder(env):
    """The job's run ids come from its record-ledger file (record-signing design, point 4); a FIFO or a symlinked
    run folder at a path the ledger names is still skipped, never waited on."""
    from mseo import ledger

    ws = _ws()
    job = "20261109T120000Z-weekly-aaaa"
    runs = ws.path("data", "runs")
    good = runs / "20261109T120000Z-ga4-aaaa"
    good.mkdir(parents=True)
    rec = {"workspace": "fx", "job_id": job, "run_id": good.name}
    ledger.append(good / "record.json", rec, ledger.RECORD, ws=ws)
    (good / "record.json").write_text(json.dumps(rec))
    fifo = runs / "20261109T120000Z-ga4-bbbb" / "record.json"
    ledger.append(fifo, {**rec, "run_id": fifo.parent.name}, ledger.RECORD, ws=ws)
    _fifo(fifo)
    elsewhere = ws.root.parent / "fy" / "data" / "runs" / "20261109T120000Z-ga4-cccc"
    elsewhere.mkdir(parents=True)
    (elsewhere / "record.json").write_text(json.dumps(rec))
    ledger.append(runs / elsewhere.name / "record.json", {**rec, "run_id": elsewhere.name}, ledger.RECORD, ws=ws)
    (runs / "20261109T120000Z-ga4-cccc").symlink_to(elsewhere)
    planted = runs / "20261109T120000Z-ga4-dddd"  # names the job, but mseo never wrote it
    planted.mkdir()
    (planted / "record.json").write_text(json.dumps({**rec, "run_id": planted.name}))
    with no_hang():
        assert wrap._job_run_ids(ws, job) == ["20261109T120000Z-ga4-aaaa"]


def test_the_seal_record_and_sibling_configs_never_block(env):
    ws = _ws()
    _fifo(ws.path(".mseo", "seal.json"))
    _fifo(ws.root.parent / "fy" / "customer.json")
    with no_hang():
        assert seal._read_record(ws) is None
        configs, unread = seal._sibling_configs(ws, ["fy"])
    assert configs == [] and unread and unread[0].startswith("fy")


def test_security_values_refuse_a_fifo_customer_json(env):
    ws = _ws()
    _fifo(ws.path("customer.json"))
    with no_hang(), pytest.raises(OSError):
        seal.security_values(ws)


# ------------------------------------------------------------------ end to end: one planted FIFO, two workspaces

PLANTED = {
    "customer.json": lambda root: root / "fx" / "customer.json",
    "week file": lambda root: root / "fx" / "data" / "weeks" / "2026-W45.json",
    "batch file": lambda root: root / "fx" / "data" / "batches" / f"{BATCH_ID}.json",
    "run record": lambda root: root / "fx" / "data" / "runs" / "20261109T120000Z-ga4-aaaa" / "record.json",
}


def test_a_symlinked_run_folder_is_an_unreadable_finding(env, root):
    fx, fy = _ws("fx"), _ws("fy")
    _outcome(fy, "failed", started=NOW - dt.timedelta(hours=2))
    theirs = fy.path("data", "runs", "20261109T120000Z-ga4-aaaa")
    theirs.mkdir(parents=True)
    (theirs / "record.json").write_text("{}")
    fx.path("data", "runs").mkdir(parents=True, exist_ok=True)
    (fx.path("data", "runs") / theirs.name).symlink_to(theirs)
    with no_hang():
        found = watchdog.scan(NOW)
    assert ("unreadable", None) in _conds(found, "fx") and ("failed", None) in _conds(found, "fy")


@pytest.mark.parametrize("where", sorted(PLANTED))
def test_a_planted_fifo_makes_fx_unreadable_and_fy_is_still_scanned(env, root, where):
    _outcome(_ws("fx"), "failed", started=NOW - dt.timedelta(hours=3), kind="monthly", month="2026-10")
    _outcome(_ws("fy"), "failed", started=NOW - dt.timedelta(hours=2))
    _fifo(PLANTED[where](root))
    with no_hang():
        found = watchdog.scan(NOW)
    (bad,) = [f for f in found if f["workspace"] == "fx" and f["condition"] == "unreadable"]
    assert "regular file" in bad["detail"] and bad["alert"]
    assert ("failed", None) in _conds(found, "fy")
