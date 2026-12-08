"""Design §7 Undo: `mseo actions undo --workspace S --change <change_id>` writes a one-item batch of type `undo` from
the stored change record. It is approved at the terminal and applied like any other batch: its drift check is that
the target still equals the change record's re-read. No network: the fake account of tests/test_mutate."""

from __future__ import annotations

import json

import pytest

from mseo import cli
from mseo.ads import batch as batch_mod
from mseo.ads import mutate
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_OK
from mseo.run import record
from tests.fakes import FakeKeychain
from tests.test_ads_actions import (LATER, NOW, api, approve, fake_account, first, propose, saved,  # noqa: F401
                                    sealed, session_for)
from tests.test_mutate import CAMP, KW


@pytest.fixture
def applied(root, api):  # noqa: F811 - the api fixture
    """The pause and the term negative applied; (ws, account, batch, pause change id, negative change id)."""
    b = propose(api)
    pause, neg = first(b, "pause_keyword", text="bumper repair"), first(b, "negative_keyword", text="free bumper repair kit")
    approve(api, b["batch_id"], [pause["n"], neg["n"]])
    ws = sealed(root)
    acct = fake_account()
    out = batch_mod.apply(ws, b["batch_id"], now=NOW, session=session_for(acct))
    assert {r["state"] for r in out["items"]} == {"applied"}
    return ws, acct, b, f"{b['batch_id']}-{pause['n']}-1", f"{b['batch_id']}-{neg['n']}-1"


def test_undo_writes_a_one_item_undo_batch(applied):
    ws, acct, b, change_id, _ = applied
    u = batch_mod.undo(ws, change_id, now=LATER)
    record.check_schema("batch.v2.json", saved(ws, u["batch_id"]))
    assert u["batch_id"] != b["batch_id"] and u["week"] == b["week"] and len(u["items"]) == 1
    item = u["items"][0]
    change = mutate.load_change(ws, change_id)
    assert item["type"] == "undo" and item["status"] == "proposed" and item["appliable"] is True
    assert item["target"] == {"resource_name": KW, "change_id": change_id}
    assert item["before"] == {"reread": change["reread"]} and item["after"] == {"undo": change["undo"]}
    assert item["after"]["undo"]["body"]["update"]["status"] == "ENABLED"
    assert item["item_hash"] == batch_mod.item_hash(item)
    assert "expired" not in {i["status"] for i in saved(ws, b["batch_id"])["items"]}  # only propose expires


def test_an_undo_is_approved_and_applied_like_any_batch(applied):
    ws, acct, _, change_id, _ = applied
    u = batch_mod.undo(ws, change_id, now=LATER)
    with pytest.raises(batch_mod.BatchError, match="no approval"):
        batch_mod.apply(ws, u["batch_id"], session=session_for(acct))
    approve(ws, u["batch_id"], [1], now=LATER)
    out = batch_mod.apply(ws, u["batch_id"], now=LATER, session=session_for(acct))
    assert [r["state"] for r in out["items"]] == ["applied"] and acct.status[KW] == "ENABLED"
    undo_change = mutate.load_change(ws, f"{u['batch_id']}-1-1")
    assert undo_change["type"] == "undo" and undo_change["undo"] is None  # an undo of an undo is a new proposal
    assert saved(ws, u["batch_id"])["items"][0]["status"] == "applied"
    with pytest.raises(batch_mod.BatchError, match="an undo is not undone"):
        batch_mod.undo(ws, f"{u['batch_id']}-1-1")


def test_an_undo_drifts_when_the_target_moved_since_the_change(applied):
    ws, acct, _, change_id, _ = applied
    u = batch_mod.undo(ws, change_id, now=LATER)
    approve(ws, u["batch_id"], [1], now=LATER)
    acct.status[KW] = "ENABLED"  # someone turned it back on by hand
    calls = len(acct.mutates())
    out = batch_mod.apply(ws, u["batch_id"], now=LATER, session=session_for(acct))
    assert [r["state"] for r in out["items"]] == ["drifted"] and len(acct.mutates()) == calls  # nothing sent
    assert not list(ws.path("data", "changes").glob(f"{u['batch_id']}-*.json"))
    dry = batch_mod.undo(ws, change_id, now=LATER.replace(minute=5))
    approve(ws, dry["batch_id"], [1], now=LATER)
    assert batch_mod.apply(ws, dry["batch_id"], dry_run=True, session=session_for(acct))["items"][0]["state"] == "drifted"


def test_undoing_a_created_negative_removes_it(applied):
    ws, acct, _, _, neg_change = applied
    created = mutate.load_change(ws, neg_change)["response"]["resourceName"]
    assert created in acct.negatives and acct.negatives[created]["campaign"] == CAMP[0]
    u = batch_mod.undo(ws, neg_change, now=LATER)
    assert u["items"][0]["target"]["resource_name"] == created and u["items"][0]["after"]["undo"]["kind"] == "remove"
    approve(ws, u["batch_id"], [1], now=LATER)
    out = batch_mod.apply(ws, u["batch_id"], now=LATER, session=session_for(acct))
    assert [r["state"] for r in out["items"]] == ["applied"] and created not in acct.negatives


def test_undo_cli_prints_the_batch_and_the_commands(applied, capsys):
    ws, _, _, change_id, _ = applied
    assert cli.main(["actions", "undo", "--workspace", "fx", "--change", change_id], keychain=FakeKeychain()) == EXIT_OK
    out = capsys.readouterr().out
    assert "undo batch" in out and "mseo actions approve --workspace fx" in out and "mseo actions apply" in out
    assert cli.main(["actions", "undo", "--workspace", "fx", "--change", change_id, "--json"], keychain=FakeKeychain()) == EXIT_OK
    data = json.loads(capsys.readouterr().out)
    assert data["items"][0]["type"] == "undo"


def test_an_unknown_or_unusable_change_is_refused(applied, capsys):
    ws, _, b, change_id, _ = applied
    assert cli.main(["actions", "undo", "--workspace", "fx", "--change", f"{b['batch_id']}-99-1"],
                    keychain=FakeKeychain()) == EXIT_COULD_NOT_RUN
    assert "no change record" in capsys.readouterr().err
    with pytest.raises(batch_mod.BatchError, match="not a change id"):
        batch_mod.undo(ws, "../../etc")
    path = mutate.change_path(ws, change_id)
    rec = json.loads(path.read_text())
    rec["reread"] = None
    path.write_text(json.dumps(rec))
    with pytest.raises(batch_mod.BatchError, match="never re-read"):
        batch_mod.undo(ws, change_id)
