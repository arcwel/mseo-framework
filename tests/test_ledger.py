"""The record ledger (docs/designs/record-signing.md; pentest 2026-11-26 F5 and F6): which run records and outcomes
mseo wrote, kept outside the workspace, checked by the watchdog (hashes), the keyed readers and the gate (MACs)."""

from __future__ import annotations

import datetime as dt
import json
import os
import stat
import sys

import pytest

from mseo import cli, ledger, private_files, signing, watchdog
from mseo.adapters import export, google_ads_sheet
from mseo.run import outcome, record
from mseo.runner import schedule, wrap
from tests.fakes import FakeKeychain
from tests.test_runner import NO_SEAL_CHECK, SOURCES, Pulls, ident
from tests.test_runner import ws as runner_ws  # noqa: F401 - fixture
from tests.test_runner import state as state  # noqa: F401 - fixture
from tests.test_runs_gate import MONDAYS, MONTHLY_AT, _monthly, _weekly
from tests.test_runs_gate import _clock as _clock  # noqa: F401 - fixture
from tests.test_watchdog import NOW, _outcome, _record, _schedule, _ws
from tests.test_watchdog import env as env  # noqa: F401 - fixture

KEY = bytes(range(32))


def _forge(ws, data: dict, *parts) -> None:
    """What an agent that can write the workspace does: the file, with no ledger entry."""
    path = ws.path(*parts)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2))


def _forged_pair(ws, *, started: dt.datetime, job: str | None = None) -> tuple[dict, dict]:
    """The pentest's F5 reproduction: an `ok` outcome and an `ok` record, dated a minute ago, written by hand."""
    job = job or outcome.new_job_id(kind="weekly", now=started)
    rec = record.build(run_id=record.new_run_id("ga4", now=started), job_id=job, workspace=ws.slug, source="ga4",
                       adapter="api", identity=None, period={"start": "2026-11-02", "end": "2026-11-09",
                                                             "tz": ws.config["timezone"]},
                       account_id_expected=ws.account("ga4"), account_id_seen=ws.account("ga4"), seen_via="api:ga4",
                       status="ok", complete={"value": True, "reason": None}, files=[], started=started,
                       finished=started)
    out = outcome.build(job_id=job, workspace=ws.slug, status="ok", scheduled_for=None, started=started,
                        finished=started, run_ids=[rec["run_id"]], identity_check={}, identity_shared=False,
                        usage=None, error=None)
    _forge(ws, rec, "data", "runs", rec["run_id"], "record.json")
    _forge(ws, out, "data", "outcomes", f"{job}.json")
    return out, rec


def _signed(ws, keychain: FakeKeychain, key: bytes = KEY) -> None:
    """Make `ws` a signed workspace: the seal marker says signed with `key`, which the Keychain holds."""
    keychain.items[(signing.KEY_SERVICE, signing.KEY_ACCOUNT)] = json.dumps({"key": key.hex()})
    signing.write_marker(ws.slug, {"schema": signing.MARKER_SCHEMA, "slug": ws.slug, "signed": True,
                                   "key_id": signing.key_id(key), "mac": "x", "sealed_at": "2026-11-01T00:00:00Z"})


def _conds(found) -> set:
    return {(f["condition"], f["source"]) for f in found}


def _entries(ws, job: str) -> list[dict]:
    return ledger.read_doc(ledger.job_file(ws.slug, job))["entries"]


# ------------------------------------------------------------------ writer

def test_every_record_and_outcome_write_leaves_one_entry(env):
    ws = _ws()
    job = outcome.new_job_id(kind="weekly", now=NOW)
    rec = _record(ws, "ga4", "ok", started=NOW, job=job)
    out = _outcome(ws, "ok", started=NOW, job=job)
    entries = _entries(ws, job)
    assert [(e["kind"], e["id"], e["path"]) for e in entries] == [
        ("record", rec["run_id"], f"data/runs/{rec['run_id']}/record.json"),
        ("outcome", job, f"data/outcomes/{job}.json")]
    assert entries[0]["sha256"] == ledger.sha256(rec) and entries[1]["sha256"] == ledger.sha256(out)
    assert all(e["slug"] == "fx" and e["job_id"] == job and e["mac"] is None for e in entries)


def test_a_record_outside_a_job_goes_in_hand(env):
    ws = _ws()
    rec = _record(ws, "sign_in", "ok", started=NOW, identity="x@example.com")
    doc = ledger.read_doc(ledger.slug_dir("fx") / "hand" / f"{rec['run_id']}.json")
    assert [e["id"] for e in doc["entries"]] == [rec["run_id"]]


def test_the_entry_is_written_before_the_file(env, monkeypatch):
    ws = _ws()
    seen = []
    real = record.write_json_atomic

    def spy(path, data, **kw):
        seen.append(ledger.load_index("fx", keyed=False).current.get(ledger.rel_path(ws.root, path)))
        return real(path, data, **kw)

    monkeypatch.setattr(record, "write_json_atomic", spy)
    _record(ws, "ga4", "ok", started=NOW, job=outcome.new_job_id(now=NOW))
    assert seen and seen[0] is not None


def test_a_rewrite_appends_and_the_latest_entry_counts(env):
    ws = _ws()
    job = outcome.new_job_id(now=NOW)
    rec = _record(ws, "google_ads", "ok", started=NOW, job=job)
    run_dir = ws.path("data", "runs", rec["run_id"])
    old = json.loads((run_dir / "record.json").read_text())
    new = google_ads_sheet.mark_fallback(run_dir, rec, "api_unavailable", ws=ws)
    entries = _entries(ws, job)
    assert [e["seq"] for e in entries] == [1, 2] and entries[1]["sha256"] == ledger.sha256(new)
    ledger.start(ws)  # nothing was written before, so nothing is grandfathered
    index = ledger.index_for(ws)
    rel = f"data/runs/{rec['run_id']}/record.json"
    assert index.verify(rel, new) is None
    assert index.verify(rel, old) == ledger.CHANGED  # the older version put back no longer matches


def test_close_run_writes_its_entry(env):
    ws = _ws()
    job = outcome.new_job_id(now=NOW)
    run_id = record.new_run_id("search_console", now=NOW)
    base = dict(run_id=run_id, job_id=job, workspace="fx", source="search_console", adapter="api", identity=None,
                period=None, account_id_expected="x", account_id_seen="x", seen_via="api:sc", started=NOW)
    export.close_run(base, ws.path("data", "runs", run_id), "ok", None, now=NOW, api=True, ws=ws,
                     complete={"value": True, "reason": None})
    assert [e["id"] for e in _entries(ws, job)] == [run_id]


def test_ledger_files_are_private(env):
    ws = _ws()
    job = outcome.new_job_id(now=NOW)
    _outcome(ws, "ok", started=NOW, job=job)
    path = ledger.job_file("fx", job)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(ledger.root()).st_mode) == 0o700


def test_a_symlinked_ledger_folder_is_refused_and_the_file_is_still_written(env, tmp_path, capsys):
    ws = _ws()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    ledger.root().mkdir(parents=True, exist_ok=True)
    ledger.slug_dir("fx").symlink_to(elsewhere)
    job = outcome.new_job_id(now=NOW)
    _outcome(ws, "ok", started=NOW, job=job)
    assert ws.path("data", "outcomes", f"{job}.json").is_file()  # a job always leaves its outcome
    assert "record ledger was not written" in capsys.readouterr().err
    assert list(elsewhere.iterdir()) == []
    with pytest.raises(ledger.LedgerError):
        ledger.append(ws.path("data", "outcomes", f"{job}.json"), _outcome(ws, "ok", started=NOW, job=job,
                                                                            write=False), ledger.OUTCOME, ws=ws)


def test_the_ledger_never_lives_where_an_agent_can_write(monkeypatch, root):
    from mseo.ads import batch

    monkeypatch.undo()  # the real root(), with the operator's home moved into the workspaces root
    monkeypatch.setenv("MSEO_WORKSPACES", str(root))
    monkeypatch.setattr(batch, "operator_home", lambda: root / "fx")
    with pytest.raises(ledger.LedgerError, match="agent can write"):
        ledger.root()


def test_a_path_outside_data_runs_and_outcomes_is_refused(env):
    ws = _ws()
    with pytest.raises(ledger.LedgerError):
        ledger.rel_path(ws.root, ws.path("data", "weeks", "x.json"))


# ------------------------------------------------------------------ watchdog (no key)

def _scheduled_failure(ws):
    """A real failed weekly job, started late: api_auth_failed on ga4, failed, late."""
    slot = schedule.last_slot(ws, NOW)
    job = outcome.new_job_id(kind="weekly", now=slot + dt.timedelta(hours=2))
    _record(ws, "ga4", "auth_failed", started=slot + dt.timedelta(hours=2), cls="api_auth_failed", job=job)
    _outcome(ws, "failed", started=slot + dt.timedelta(hours=2), scheduled_for=slot, job=job,
             sources={"ga4": "api_auth_failed"})
    return slot


def test_the_f5_pair_is_left_out_and_the_real_failures_stay(env):
    _schedule(env)
    ws = _ws()
    ledger.start(ws)
    _scheduled_failure(ws)
    before = _conds(watchdog.scan_workspace(ws, NOW, scheduled=True))
    assert {("failed", None), ("late", None)} <= before
    _forged_pair(ws, started=NOW - dt.timedelta(minutes=1))
    after = watchdog.scan_workspace(ws, NOW, scheduled=True)
    assert _conds(after) == before | {(ledger.UNVERIFIED_OUTCOME, None), (ledger.UNVERIFIED_RECORD, "ga4")}
    details = {f["condition"]: f["detail"] for f in after}
    assert ledger.NOT_IN in details[ledger.UNVERIFIED_OUTCOME] and ledger.NOT_IN in details[ledger.UNVERIFIED_RECORD]


def test_without_the_ledger_the_f5_pair_hides_the_failures(env):
    """The pentest's result, kept as the reason for the ledger: before `start` a workspace is checked as before."""
    _schedule(env)
    ws = _ws()
    _scheduled_failure(ws)
    _forged_pair(ws, started=NOW - dt.timedelta(minutes=1))
    found = _conds(watchdog.scan_workspace(ws, NOW, scheduled=True))
    assert ("failed", None) not in found and (ledger.NOT_STARTED, None) in found
    assert not [f for f in watchdog.scan_workspace(ws, NOW, scheduled=True)
                if f["condition"] == ledger.NOT_STARTED and f["alert"]]  # summary only


def test_a_forged_ok_record_does_not_clear_stale(env):
    _schedule(env)
    ws = _ws()
    ledger.start(ws)
    stale_before = {s for c, s in _conds(watchdog.scan_workspace(ws, NOW, scheduled=True)) if c == "stale"}
    assert "ga4" in stale_before
    _forged_pair(ws, started=NOW - dt.timedelta(minutes=1))
    found = watchdog.scan_workspace(ws, NOW, scheduled=True)
    assert ("stale", "ga4") in _conds(found)
    assert watchdog.withhold_reason(found)


def test_a_changed_file_and_an_unlisted_file(env):
    ws = _ws()
    ledger.start(ws)
    rec = _record(ws, "ga4", "ok", started=NOW - dt.timedelta(hours=1), job=outcome.new_job_id(now=NOW))
    path = ws.path("data", "runs", rec["run_id"], "record.json")
    path.write_text(json.dumps({**rec, "status": "ok", "error": None, "imported": True}))
    _forged_pair(ws, started=NOW - dt.timedelta(minutes=1))
    found = watchdog.scan_workspace(ws, NOW, scheduled=False)
    detail = next(f["detail"] for f in found if f["condition"] == ledger.UNVERIFIED_RECORD)
    assert ledger.CHANGED in detail and ledger.NOT_IN in detail


def test_an_entry_with_no_file_is_a_gap(env):
    ws = _ws()
    ledger.start(ws)
    job = outcome.new_job_id(now=NOW)
    rec = _record(ws, "ga4", "ok", started=NOW - dt.timedelta(hours=1), job=job)
    (ws.path("data", "runs", rec["run_id"], "record.json")).unlink()
    found = watchdog.scan_workspace(ws, NOW, scheduled=False)
    gap = next(f for f in found if f["condition"] == ledger.GAP)
    assert gap["alert"] and f"mseo ledger reconcile --workspace fx --job {job}" in gap["detail"]


@pytest.mark.parametrize("damage", ["fifo", "symlink", "bad_json"])
def test_an_unreadable_ledger_file_is_reported_at_once(env, tmp_path, damage):
    _schedule(env)
    ws = _ws()
    ledger.start(ws)
    job = outcome.new_job_id(now=NOW)
    _outcome(ws, "ok", started=NOW - dt.timedelta(hours=1), job=job)
    path = ledger.job_file("fx", job)
    path.unlink()
    if damage == "fifo":
        os.mkfifo(path)
    elif damage == "symlink":
        target = tmp_path / "planted.json"
        target.write_text("{}")
        path.symlink_to(target)
    else:
        path.write_text("{not json")
    found = watchdog.scan_workspace(ws, NOW, scheduled=True)  # a FIFO never blocks: read_private is O_NONBLOCK
    assert (ledger.UNREADABLE, None) in _conds(found)
    assert (ledger.UNVERIFIED_OUTCOME, None) in _conds(found)  # the files it listed are unverified
    assert any(watchdog._withholds(f) for f in found if f["condition"] == ledger.UNREADABLE)


def test_a_signed_workspace_entry_needs_a_mac_or_a_reason(env):
    keychain = FakeKeychain()
    ws = _ws()
    ws = type(ws)(ws.slug, ws.root, ws.config, keychain)
    _signed(ws, keychain)
    ledger.start(ws)
    job = outcome.new_job_id(now=NOW)
    _outcome(ws, "ok", started=NOW - dt.timedelta(hours=1), job=job)
    assert watchdog.scan_workspace(ws, NOW, scheduled=False) == []
    path = ledger.job_file("fx", job)
    doc = json.loads(path.read_text())
    doc["entries"][0]["mac"] = None  # stripped
    private_files.write_private(path, doc, ledger.root())
    found = watchdog.scan_workspace(_ws(), NOW, scheduled=False)
    assert "carries no MAC" in next(f["detail"] for f in found if f["condition"] == ledger.UNVERIFIED_OUTCOME)


# ------------------------------------------------------------------ gate

def _gate(ws, capsys, keychain=None, since="2026-11-01"):
    code = cli.main(["runs", "summary", "--workspace", "fx", "--phase", "gate", "--since", since, "--json"],
                    keychain=keychain or FakeKeychain())
    out = capsys.readouterr().out
    return code, (json.loads(out) if out.strip() else None)


def _classes(job) -> set:
    return {p["class"] for p in job["problems"]}


def test_the_f6_set_fails_the_gate_with_outcome_unverified(root, capsys):
    from mseo import workspace

    ws = workspace.open("fx", keychain=FakeKeychain())
    ledger.start(ws)
    for started, kind in ((MONDAYS[0], "weekly"), (MONDAYS[1], "weekly"), (MONTHLY_AT, "monthly")):
        out, rec = _forged_pair(ws, started=started, job=outcome.new_job_id(kind=kind, now=started))
        if kind == "monthly":
            _forge(ws, {**out, "run_ids": [], "month": "2026-11", "todo": 0}, "data", "outcomes",
                   f"{out['job_id']}.json")
    code, got = _gate(ws, capsys)
    assert (code, got["verdict"]) == (1, "fail")
    assert [_classes(j) for j in got["jobs"]] == [{"outcome_unverified"}] * 3
    assert got["counts"] == {"weekly": 0, "monthly": 0}


def test_without_the_ledger_the_f6_set_passes(root, capsys):
    """The pentest's result: three forged outcomes, each naming a forged ok record, exit 0."""
    from mseo import workspace

    ws = workspace.open("fx", keychain=FakeKeychain())
    for started, kind in ((MONDAYS[0], "weekly"), (MONDAYS[1], "weekly"), (MONTHLY_AT, "monthly")):
        out, _ = _forged_pair(ws, started=started, job=outcome.new_job_id(kind=kind, now=started))
        if kind == "monthly":
            _forge(ws, {**out, "run_ids": [], "month": "2026-11", "todo": 0}, "data", "outcomes",
                   f"{out['job_id']}.json")
    assert _gate(ws, capsys)[0] == 0


def test_a_named_record_that_fails_is_record_unverified(root, capsys):
    from mseo import workspace

    ws = workspace.open("fx", keychain=FakeKeychain())
    ledger.start(ws)
    started = MONDAYS[0]
    job = outcome.new_job_id(kind="weekly", now=started)
    out, rec = _forged_pair(ws, started=started, job=job)
    ws.path("data", "outcomes", f"{job}.json").unlink()  # only the record is forged
    _weekly(ws, started, run_ids=[rec["run_id"]])  # the outcome is mseo's; its record is not
    code, got = _gate(ws, capsys)
    assert code == 1 and "record_unverified" in _classes(got["jobs"][0])


def test_a_clean_gate_still_passes_with_the_ledger(root, capsys):
    from mseo import workspace

    ws = workspace.open("fx", keychain=FakeKeychain())
    ledger.start(ws)
    _weekly(ws, MONDAYS[0])
    _weekly(ws, MONDAYS[1])
    _monthly(ws)
    assert _gate(ws, capsys)[0] == 0


def test_a_signed_workspace_with_a_locked_keychain_is_undecided(root, capsys):
    from mseo import workspace

    class Locked(FakeKeychain):
        def get(self, service, account):
            from mseo.secrets import KeychainLocked

            raise KeychainLocked("the login Keychain is locked")

    keychain = FakeKeychain()
    ws = workspace.open("fx", keychain=keychain)
    _signed(ws, keychain)
    ledger.start(ws)
    _weekly(ws, MONDAYS[0])
    _weekly(ws, MONDAYS[1])
    _monthly(ws)
    assert _gate(ws, capsys, keychain=keychain)[0] == 0
    code, _ = _gate(ws, capsys, keychain=Locked())
    assert code == 3


def test_an_entry_from_a_lost_key_is_not_counted(root, capsys):
    from mseo import workspace

    keychain = FakeKeychain()
    ws = workspace.open("fx", keychain=keychain)
    _signed(ws, keychain)
    ledger.start(ws)
    _weekly(ws, MONDAYS[0])
    _weekly(ws, MONDAYS[1])
    _monthly(ws)
    new = bytes(32)
    _signed(ws, keychain, new)  # a new Mac: re-sealed with a new key
    code, got = _gate(ws, capsys, keychain=keychain)
    assert code == 1 and got["counts"] == {"weekly": 0, "monthly": 0}
    assert signing.key_id(KEY) in got["jobs"][0]["problems"][0]["detail"]


# ------------------------------------------------------------------ keyed readers

def test_load_all_skips_a_record_the_ledger_does_not_show(env):
    ws = _ws()
    ledger.start(ws)
    mine = _record(ws, "ga4", "ok", started=NOW - dt.timedelta(hours=1), job=outcome.new_job_id(now=NOW))
    _, forged = _forged_pair(ws, started=NOW - dt.timedelta(minutes=1))
    assert [r["run_id"] for r in record.load_all(ws)] == [mine["run_id"]]
    with pytest.raises(record.RecordUnverified):
        record.load(ws.path("data", "runs", forged["run_id"], "record.json"), ws=ws)
    assert record.load(ws.path("data", "runs", forged["run_id"], "record.json"))  # no ws: no ledger check


# ------------------------------------------------------------------ MAC

def test_sign_and_verify_and_an_entry_edited_under_its_mac(env):
    keychain = FakeKeychain()
    ws = _ws()
    ws = type(ws)(ws.slug, ws.root, ws.config, keychain)
    _signed(ws, keychain)
    ledger.start(ws)
    job = outcome.new_job_id(now=NOW)
    out = _outcome(ws, "ok", started=NOW - dt.timedelta(hours=1), job=job)
    entry = _entries(ws, job)[0]
    assert entry["key_id"] == signing.key_id(KEY) and ledger.mac_ok(entry, KEY)
    rel = entry["path"]
    assert ledger.index_for(ws).verify(rel, out) is None
    forged = {**out, "status": "failed", "error": "x"}  # whoever can write the ledger fixes the hash, not the MAC
    path = ledger.job_file("fx", job)
    doc = json.loads(path.read_text())
    doc["entries"][0]["sha256"] = ledger.sha256(forged)
    private_files.write_private(path, doc, ledger.root())
    assert ledger.index_for(ws, keyed=False).verify(rel, forged) is None  # the watchdog cannot tell
    assert "does not verify" in ledger.index_for(ws).verify(rel, forged)


def test_a_wrong_key_id_is_unverified_for_a_keyed_reader(env):
    keychain = FakeKeychain()
    ws = _ws()
    ws = type(ws)(ws.slug, ws.root, ws.config, keychain)
    _signed(ws, keychain)
    ledger.start(ws)
    job = outcome.new_job_id(now=NOW)
    out = _outcome(ws, "ok", started=NOW - dt.timedelta(hours=1), job=job)
    path = ledger.job_file("fx", job)
    doc = json.loads(path.read_text())
    doc["entries"][0]["key_id"] = "0" * 16
    private_files.write_private(path, doc, ledger.root())
    assert "key id 0000000000000000" in ledger.index_for(ws).verify(doc["entries"][0]["path"], out)


def test_a_lone_surrogate_in_a_record_hashes(env):
    ws = _ws()
    job = outcome.new_job_id(now=NOW)
    rec = _record(ws, "ga4", "auth_failed", started=NOW, job=job)
    odd = {**rec, "error": "bad \udcff byte"}
    record.write(ws.path("data", "runs", rec["run_id"]), odd, ws=ws)
    ledger.start(ws)
    assert ledger.index_for(ws).verify(f"data/runs/{rec['run_id']}/record.json", odd) is None


# ------------------------------------------------------------------ modes

def test_an_unsigned_workspace_writes_hash_only_entries(env):
    ws = _ws()
    job = outcome.new_job_id(now=NOW)
    _outcome(ws, "ok", started=NOW, job=job)
    entry = _entries(ws, job)[0]
    assert entry["mac"] is None and entry["key_id"] is None and "unsigned" not in entry


def test_a_signed_workspace_with_a_locked_keychain_writes_unsigned(env):
    class Locked(FakeKeychain):
        def get(self, service, account):
            from mseo.secrets import KeychainLocked

            raise KeychainLocked("locked")

    keychain = Locked()
    ws = _ws()
    _signed(ws, FakeKeychain())
    ws = type(ws)(ws.slug, ws.root, ws.config, keychain)
    ledger.start(ws)
    job = outcome.new_job_id(now=NOW)
    out = _outcome(ws, "ok", started=NOW - dt.timedelta(hours=1), job=job)
    entry = _entries(ws, job)[0]
    assert entry["mac"] is None and entry["unsigned"] == ledger.KEYCHAIN_LOCKED
    assert ledger.index_for(ws, keyed=False).verify(entry["path"], out) is None  # the watchdog accepts the hash
    unlocked = FakeKeychain()
    _signed(ws, unlocked)
    keyed = ledger.load_index("fx", keychain=unlocked)
    assert "without a MAC (keychain locked)" in keyed.verify(entry["path"], out)  # the gate does not count it


@pytest.mark.parametrize("mode", ["auto", "off"])
def test_record_signing_follows_the_seal_marker_not_the_mode(env, monkeypatch, mode):
    monkeypatch.setenv(signing.ENV, mode)
    keychain = FakeKeychain()
    ws = _ws()
    ws = type(ws)(ws.slug, ws.root, ws.config, keychain)
    _signed(ws, keychain)
    job = outcome.new_job_id(now=NOW)
    _outcome(ws, "ok", started=NOW, job=job)
    assert isinstance(_entries(ws, job)[0]["mac"], str)


# ------------------------------------------------------------------ baseline

def test_grandfathered_files_pass_and_a_back_dated_file_after_the_cut_over_fails(env):
    ws = _ws()
    old, _ = _forged_pair(ws, started=NOW - dt.timedelta(days=3))  # written before the ledger existed
    r = ledger.start(ws)
    assert f"data/outcomes/{old['job_id']}.json" in [f["path"] for f in r["files"]]
    late, _ = _forged_pair(ws, started=NOW - dt.timedelta(days=4))  # dated earlier, written after the cut-over
    found = _conds(watchdog.scan_workspace(ws, NOW, scheduled=False))
    assert (ledger.UNVERIFIED_OUTCOME, None) in found
    index = ledger.index_for(ws)
    assert index.verify(f"data/outcomes/{old['job_id']}.json", old) is None
    assert index.verify(f"data/outcomes/{late['job_id']}.json", late) == ledger.NOT_IN


def test_a_later_entry_replaces_the_baseline_line(env):
    ws = _ws()
    job = outcome.new_job_id(now=NOW)
    first = _outcome(ws, "ok", started=NOW, job=job)
    ledger.start(ws)
    _outcome(ws, "failed", started=NOW, job=job)  # mseo rewrote it after the cut-over
    _forge(ws, first, "data", "outcomes", f"{job}.json")  # the baselined bytes put back
    assert ledger.index_for(ws).verify(f"data/outcomes/{job}.json", first) == ledger.CHANGED


def test_start_dry_run_writes_nothing_and_start_runs_once(env, capsys):
    ws = _ws()
    _forged_pair(ws, started=NOW)
    assert cli.main(["ledger", "start", "--workspace", "fx", "--dry-run", "--json"], keychain=FakeKeychain()) == 0
    got = json.loads(capsys.readouterr().out)
    assert len(got["files"]) == 2 and not got["written"] and not ledger.baseline_file("fx").exists()
    assert cli.main(["ledger", "start", "--workspace", "fx"], keychain=FakeKeychain()) == 0
    assert ledger.baseline_file("fx").is_file()
    capsys.readouterr()
    assert cli.main(["ledger", "start", "--workspace", "fx", "--json"], keychain=FakeKeychain()) == 0
    assert json.loads(capsys.readouterr().out)["already"]


def test_the_weekly_job_starts_the_ledger_after_the_seal_check_and_before_any_pull(runner_ws, monkeypatch):
    order = []
    real = ledger.ensure_started
    monkeypatch.setattr(ledger, "ensure_started", lambda ws: order.append("start") or real(ws))
    p = Pulls(runner_ws)
    pulls = {s: (lambda fn: lambda *a, **k: order.append("pull") or fn(*a, **k))(p(s)) for s in SOURCES}

    def seal_check(ws, scope):
        order.append("seal")
        return []

    from mseo.runner import weekly

    out = weekly.run_job(runner_ws, week="2026-W44", job_id=outcome.new_job_id(now=NOW), now=NOW, pulls=pulls,
                         identity_check=ident(), api_check=lambda ws: [], report=lambda *a, **k: "sent",
                         **{**NO_SEAL_CHECK, "seal_check": seal_check})
    assert order[:3] == ["seal", "start", "pull"]
    assert ledger.baseline_file("fx").is_file()
    index = ledger.index_for(runner_ws)
    assert index.started and all(f"data/runs/{r}/record.json" in index.current for r in out["run_ids"])
    assert f"data/outcomes/{out['job_id']}.json" in index.current


def test_a_seal_refusal_does_not_start_the_ledger(runner_ws):
    from mseo.runner import weekly

    weekly.run_job(runner_ws, week="2026-W44", job_id=outcome.new_job_id(now=NOW), now=NOW,
                   pulls=Pulls(runner_ws).table(SOURCES), identity_check=ident(), api_check=lambda ws: [],
                   report=lambda *a, **k: "sent", seal_check=lambda ws, scope: ["stale"], migrate=lambda ws: False)
    assert not ledger.baseline_file("fx").exists()


# ------------------------------------------------------------------ crash and recovery

def _ledger_code(ws) -> str:
    return (f"import mseo.ledger, pathlib\nmseo.ledger.root = lambda: pathlib.Path({str(ledger.root())!r})\n")


def test_a_child_killed_between_the_entry_and_the_file_is_voided_by_the_wrapper(root, state, capsys):
    from mseo import workspace

    ws = workspace.open("fx", keychain=FakeKeychain())
    ledger.start(ws)
    job = "20261109T140000Z-weekly-c0de"
    run_id = record.new_run_id("ga4", now=NOW)
    rec = {"workspace": "fx", "job_id": job, "run_id": run_id, "started": None, "finished": None}
    path = ws.path("data", "runs", run_id, "record.json")
    code = (_ledger_code(ws) + "from mseo import ledger, workspace\n"
            f"ledger.append(pathlib.Path({str(path)!r}), {rec!r}, 'record', ws=workspace.open('fx'))\n"
            "import os, signal; os.kill(os.getpid(), signal.SIGKILL)\n")  # the entry, then the crash
    out = wrap.run_wrapped(ws, job_id=job, argv=[sys.executable, "-c", code], timeout_s=30)
    assert out["status"] == "failed" and out["run_ids"] == []
    entries = _entries(ws, job)
    void = [e for e in entries if e["kind"] == "void"]
    assert len(void) == 1 and void[0]["reason"] == ledger.VOID_MISSING
    assert ledger.index_for(ws).gaps(ws.root) == []


def test_a_rewrite_cut_short_is_reconciled(env):
    ws = _ws()
    job = outcome.new_job_id(now=NOW)
    first = _outcome(ws, "ok", started=NOW, job=job)
    second = _outcome(ws, "failed", started=NOW, job=job, write=False)
    ledger.append(ws.path("data", "outcomes", f"{job}.json"), second, ledger.OUTCOME, ws=ws)  # then the crash
    ledger.start(ws)
    rel = f"data/outcomes/{job}.json"
    assert ledger.index_for(ws).verify(rel, first) == ledger.CHANGED
    voids = ledger.reconcile(ws, job)
    assert [v["reason"] for v in voids] == [ledger.VOID_ROLLBACK]
    assert ledger.index_for(ws).verify(rel, first) is None


def test_reconcile_and_accept_with_dry_run_and_json(env, capsys):
    ws = _ws()
    ledger.start(ws)
    job = outcome.new_job_id(now=NOW)
    rec = _record(ws, "ga4", "ok", started=NOW, job=job)
    ws.path("data", "runs", rec["run_id"], "record.json").unlink()
    argv = ["ledger", "reconcile", "--workspace", "fx", "--job", job, "--json"]
    assert cli.main([*argv, "--dry-run"], keychain=FakeKeychain()) == 0
    assert json.loads(capsys.readouterr().out)["voids"][0]["reason"] == ledger.VOID_MISSING
    assert ledger.index_for(ws).gaps(ws.root)  # nothing written
    assert cli.main(argv, keychain=FakeKeychain()) == 0
    capsys.readouterr()
    assert ledger.index_for(ws).gaps(ws.root) == []

    out, _ = _forged_pair(ws, started=NOW)
    rel = f"data/outcomes/{out['job_id']}.json"
    argv = ["ledger", "accept", "--workspace", "fx", "--path", rel, "--json"]
    assert cli.main([*argv, "--dry-run"], keychain=FakeKeychain()) == 0
    assert not json.loads(capsys.readouterr().out)["written"]
    assert ledger.index_for(ws).verify(rel, out) == ledger.NOT_IN
    assert cli.main(argv, keychain=FakeKeychain()) == 0
    assert json.loads(capsys.readouterr().out)["accepted_by"] == ledger.OPERATOR
    assert ledger.index_for(ws).verify(rel, out) is None


def test_check_lists_every_finding(env, capsys):
    ws = _ws()
    assert cli.main(["ledger", "check", "--workspace", "fx", "--json"], keychain=FakeKeychain()) == 1
    assert [f["condition"] for f in json.loads(capsys.readouterr().out)["findings"]] == [ledger.NOT_STARTED]
    ledger.start(ws)
    _outcome(ws, "ok", started=NOW, job=outcome.new_job_id(now=NOW))
    assert cli.main(["ledger", "check", "--workspace", "fx"], keychain=FakeKeychain()) == 0
    capsys.readouterr()
    _forged_pair(ws, started=NOW)
    assert cli.main(["ledger", "check", "--workspace", "fx", "--json"], keychain=FakeKeychain()) == 1
    got = json.loads(capsys.readouterr().out)
    assert {f["condition"] for f in got["findings"]} == {ledger.UNVERIFIED_OUTCOME, ledger.UNVERIFIED_RECORD}


def test_doctor_reports_the_ledger(env):
    ws = _ws()
    item = ledger.doctor_item(ws)
    assert item["ok"] and "not started" in item["detail"]
    ledger.start(ws)
    _forged_pair(ws, started=NOW)
    item = ledger.doctor_item(ws)
    assert not item["ok"] and "2 unverified file(s), 0 gap(s)" in item["detail"] and "hash only" in item["detail"]
