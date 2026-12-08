"""Design §7 Approvals (mseo.approval/2): `mseo actions approve | reject`. The record outside the workspace is an
appendable list of decisions and the authoritative copy; each item's status in the batch is written from it by the
same call. A terminal on stdin is required; a rejection needs a reason; each item takes one decision; --all decides
every item still proposed."""

from __future__ import annotations

import io
import json

import pytest

from mseo import cli
from mseo.ads import batch as batch_mod
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_OK
from mseo.run import record
from tests.fakes import FakeKeychain
from tests.test_ads_actions import NOW, Tty, approve, fx, propose, saved, yes  # noqa: F401 - fixture

REASON = "budget review with client"


def reject(ws, batch_id, items, reason=REASON, by="Operator"):
    return batch_mod.reject(ws, batch_id, items, by=by, reason=reason, now=NOW, stdin=Tty(), confirm=yes)


def record_of(ws, batch_id) -> dict:
    return json.loads(batch_mod.approval_path(ws, batch_id).read_text())


def agree(ws, batch_id) -> None:
    """Every decision in the record is the item's status in the batch, and every undecided item is still proposed."""
    rec = record_of(ws, batch_id)
    record.check_schema("approval.v2.json", rec)
    decided = {d["n"]: d["decision"] for d in rec["decisions"]}
    for item in saved(ws, batch_id)["items"]:
        assert item["status"] == decided.get(item["n"], "proposed"), item["n"]


def cli_decide(*argv, stdin=None):
    return cli.main(["actions", *argv], keychain=FakeKeychain(), stdin=stdin or Tty())


# ------------------------------------------------------------------ a terminal is required

def test_a_decision_needs_a_terminal_on_stdin(fx, capsys):
    b = propose(fx)
    argv = ["approve", "--workspace", "fx", "--batch", b["batch_id"], "--items", "1", "--by", "Operator"]
    assert cli_decide(*argv, stdin=io.StringIO("")) == EXIT_COULD_NOT_RUN
    assert "terminal" in capsys.readouterr().err and not batch_mod.approval_path(fx, b["batch_id"]).exists()
    reject_argv = ["reject", "--workspace", "fx", "--batch", b["batch_id"], "--items", "2", "--reason", REASON, "--by", "Op"]
    assert cli_decide(*reject_argv, stdin=io.StringIO("")) == EXIT_COULD_NOT_RUN
    with pytest.raises(batch_mod.BatchError, match="terminal"):
        batch_mod.approve(fx, b["batch_id"], [1], by="Operator", now=NOW, stdin=io.StringIO(""), confirm=yes)
    with pytest.raises(batch_mod.BatchError, match="tty: true"):  # skipping the check still writes no false record
        batch_mod.approve(fx, b["batch_id"], [1], by="Operator", now=NOW, stdin=io.StringIO(""), require_tty=False, confirm=yes)
    assert not batch_mod.approval_path(fx, b["batch_id"]).exists()
    assert {i["status"] for i in saved(fx, b["batch_id"])["items"]} == {"proposed"}
    assert cli_decide(*argv) == EXIT_OK
    assert record_of(fx, b["batch_id"])["decisions"][0]["tty"] is True


def test_the_record_is_written_outside_the_workspace(fx, tmp_path):
    b = propose(fx)
    approve(fx, b["batch_id"], [1, 2])
    path = batch_mod.approval_path(fx, b["batch_id"])
    assert path.is_file() and fx.root not in path.parents and str(path).startswith(str(tmp_path / "approvals"))


# ------------------------------------------------------------------ a rejection needs a reason

def test_a_rejection_needs_a_reason(fx, capsys):
    b = propose(fx)
    for blank in ("", "   ", None):
        with pytest.raises(batch_mod.BatchError, match="reason"):
            reject(fx, b["batch_id"], [2], reason=blank)
    assert not batch_mod.approval_path(fx, b["batch_id"]).exists()
    assert cli_decide("reject", "--workspace", "fx", "--batch", b["batch_id"], "--items", "2", "--by", "Op") == EXIT_COULD_NOT_RUN
    assert "--reason" in capsys.readouterr().err
    rec = reject(fx, b["batch_id"], [2])
    d = rec["decisions"][0]
    assert (d["n"], d["decision"], d["reason"], d["by"]) == (2, "rejected", REASON, "Operator")
    assert saved(fx, b["batch_id"])["items"][1]["status"] == "rejected"
    agree(fx, b["batch_id"])


def test_reject_cli_records_the_reason(fx, capsys):
    b = propose(fx)
    code = cli_decide("reject", "--workspace", "fx", "--batch", b["batch_id"], "--items", "2,3", "--reason", REASON,
                      "--by", "Operator", "--json")
    assert code == EXIT_OK
    out = json.loads(capsys.readouterr().out)
    assert out["decided"] == [2, 3] and {d["reason"] for d in out["decisions"]} == {REASON}
    agree(fx, b["batch_id"])


# ------------------------------------------------------------------ one decision per item

def test_each_item_takes_one_decision(fx, capsys):
    b = propose(fx)
    approve(fx, b["batch_id"], [1])
    with pytest.raises(batch_mod.BatchError, match="item 1 was already approved by Operator"):
        approve(fx, b["batch_id"], [1])
    with pytest.raises(batch_mod.BatchError, match="one decision per item"):
        reject(fx, b["batch_id"], [1, 2])
    assert [d["n"] for d in record_of(fx, b["batch_id"])["decisions"]] == [1]  # the refused call wrote nothing
    assert saved(fx, b["batch_id"])["items"][1]["status"] == "proposed"
    reject(fx, b["batch_id"], [2])  # a later decision on another item appends
    approve(fx, b["batch_id"], [3, 4], by="Second Person")
    rec = record_of(fx, b["batch_id"])
    assert [(d["n"], d["decision"], d["by"]) for d in rec["decisions"]] == [
        (1, "approved", "Operator"), (2, "rejected", "Operator"), (3, "approved", "Second Person"),
        (4, "approved", "Second Person")]
    argv = ["approve", "--workspace", "fx", "--batch", b["batch_id"], "--items", "1", "--by", "Operator"]
    assert cli_decide(*argv) == EXIT_COULD_NOT_RUN and "one decision per item" in capsys.readouterr().err
    agree(fx, b["batch_id"])


def test_an_item_no_longer_proposed_takes_no_decision(fx):
    b = propose(fx)
    path = fx.path("data", "batches", f"{b['batch_id']}.json")
    data = json.loads(path.read_text())
    data["items"][0]["status"] = "expired"
    path.write_text(json.dumps(data))
    with pytest.raises(batch_mod.BatchError, match="item 1 is expired"):
        approve(fx, b["batch_id"], [1])


# ------------------------------------------------------------------ --all

def test_all_decides_every_item_still_proposed(fx, capsys):
    b = propose(fx)
    reject(fx, b["batch_id"], [2])
    code = cli_decide("approve", "--workspace", "fx", "--batch", b["batch_id"], "--all", "--by", "Operator", "--json")
    assert code == EXIT_OK
    out = json.loads(capsys.readouterr().out)
    assert out["decided"] == [i["n"] for i in b["items"] if i["n"] != 2]
    states = [i["status"] for i in saved(fx, b["batch_id"])["items"]]
    assert states[1] == "rejected" and states.count("approved") == len(states) - 1
    agree(fx, b["batch_id"])
    assert cli_decide("approve", "--workspace", "fx", "--batch", b["batch_id"], "--all", "--by", "Operator") == EXIT_COULD_NOT_RUN
    assert "still proposed" in capsys.readouterr().err


def test_items_and_all_are_one_or_the_other(fx, capsys):
    b = propose(fx)
    base = ["approve", "--workspace", "fx", "--batch", b["batch_id"], "--by", "Operator"]
    assert cli_decide(*base) == EXIT_COULD_NOT_RUN
    assert cli_decide(*base, "--items", "1", "--all") == EXIT_COULD_NOT_RUN
    assert not batch_mod.approval_path(fx, b["batch_id"]).exists()


# ------------------------------------------------------------------ the record and the batch agree

def test_the_record_and_the_item_states_agree_and_bind_the_content(fx):
    b = propose(fx)
    rec = approve(fx, b["batch_id"], [1, 3])
    assert rec["schema_version"] == "mseo.approval/2" and rec["batch_sha256"] == batch_mod.batch_content_sha256(saved(fx, b["batch_id"]))
    assert [d["item_hash"] for d in rec["decisions"]] == [b["items"][0]["item_hash"], b["items"][2]["item_hash"]]
    assert all(d["at"] == "2026-11-09T15:00:00Z" for d in rec["decisions"])
    for gone in ("rows", "rows_sha256", "items", "approved_by", "rejected"):
        assert gone not in record_of(fx, b["batch_id"])
    agree(fx, b["batch_id"])


def test_a_changed_item_or_batch_is_refused(fx):
    b = propose(fx)
    path = fx.path("data", "batches", f"{b['batch_id']}.json")
    data = json.loads(path.read_text())
    data["items"][0]["after"] = {"tampered": True}
    path.write_text(json.dumps(data))
    with pytest.raises(batch_mod.BatchError, match="hash"):
        approve(fx, b["batch_id"], [1])
    assert not batch_mod.approval_path(fx, b["batch_id"]).exists()
    data["items"][0]["item_hash"] = batch_mod.item_hash(data["items"][0])
    path.write_text(json.dumps(data))
    approve(fx, b["batch_id"], [1])  # the batch as it is now is what the first decision binds
    data["items"][1]["after"] = {"tampered": True}
    data["items"][1]["item_hash"] = batch_mod.item_hash(data["items"][1])
    data["items"][0]["status"] = "approved"
    path.write_text(json.dumps(data))
    with pytest.raises(batch_mod.BatchError, match="changed after its first decision"):
        approve(fx, b["batch_id"], [2])


def test_unknown_item_or_batch_and_v1_batches_are_refused(fx):
    b = propose(fx)
    with pytest.raises(batch_mod.BatchError, match="no item"):
        approve(fx, b["batch_id"], [999])
    with pytest.raises(batch_mod.BatchError, match="no batch"):
        approve(fx, "20260101T000000Z-fx-dead", [1])
    v1 = {"schema_version": "mseo.batch/1", "batch_id": "20261101T000000Z-fx-0001", "workspace": "fx",
          "week": b["week"], "created": "2026-11-01T00:00:00Z",
          "items": [{k: v for k, v in b["items"][0].items() if k != "appliable"}]}
    batch_mod.save_batch(fx, v1)
    with pytest.raises(batch_mod.BatchError, match="re-propose this batch"):
        approve(fx, v1["batch_id"], [1])


def test_a_v1_approval_record_is_not_read_as_a_decision(fx):
    b = propose(fx)
    path = batch_mod.approval_path(fx, b["batch_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema_version": "mseo.approval/1", "batch_id": b["batch_id"], "workspace": "fx"}))
    with pytest.raises(batch_mod.BatchError, match="not mseo.approval/2"):
        batch_mod.apply(fx, b["batch_id"], dry_run=True)
