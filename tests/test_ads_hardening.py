"""The 2026-11-26 API-first review fixes on the Ads apply path (docs/security/2026-11-26-api-first-review.md): undo
bound to its target (High 2), no change record lost after a send (High 3), no retry on a real mutate (Medium 4), no
second send from one approval (Medium 5), the shared-budget guard (Medium 7), malformed items, control characters in
the approval terminal, and the id regexes. No network: the fake account of tests/test_mutate."""

from __future__ import annotations

import fcntl
import json
import os
import stat

import pytest

from mseo import cli
from mseo.ads import batch as batch_mod
from mseo.ads import mutate
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_OK
from mseo.fsutil import write_json_atomic
from tests.fakes import FakeKeychain
from tests.test_ads_actions import (LATER, NOW, Tty, api, approve, fake_account, first, fx, propose,  # noqa: F401
                                    saved, sealed, session_for)
from tests.test_mutate import (AG, APPROVALS, BATCH, BUDGET, CAMP, CID, KW, acct, budget, changes, neg,  # noqa: F401
                               pause_ag, pause_kw, run, session, ws)
from tests.test_undo import applied  # noqa: F401 - fixture

OTHER_BUDGET = f"customers/{CID}/campaignBudgets/402"


def undo_item(op: dict, target_rn: str | None = None, n: int = 1, reread: dict | None = None) -> dict:
    rn = target_rn or op["resource_name"]
    return {"n": n, "type": "undo", "status": "approved",
            "target": {"resource_name": rn, "change_id": f"{BATCH}-9-1"},
            "before": {"reread": reread or {"resource_name": rn, "exists": True, "amount_micros": 12_000_000,
                                            "explicitly_shared": False}},
            "after": {"undo": op}}


def budget_undo(rn=BUDGET, micros="10000000", **over) -> dict:
    op = {"service": "CampaignBudgetService", "kind": "update", "resource_name": rn,
          "body": {"update": {"resourceName": rn, "amountMicros": micros}, "updateMask": "amountMicros"},
          "update_mask": "amountMicros", "change_id": None}
    op.update(over)
    return op


# ---------------------------------------------------------------- High 2: undo bound to its target

def test_an_undo_operation_must_target_the_approved_resource(session, acct, ws):
    acct.budgets[BUDGET] = 12_000_000
    acct.budgets[OTHER_BUDGET] = 5_000_000
    out = run(session, ws, [undo_item(budget_undo(rn=OTHER_BUDGET, micros="999000000"), target_rn=BUDGET)])
    assert out[1]["state"] == "invalid" and "target" in out[1]["detail"]
    assert acct.mutates() == [] and acct.budgets[OTHER_BUDGET] == 5_000_000


@pytest.mark.parametrize("op, why", [
    (budget_undo(service="AdGroupService"), "service"),
    (budget_undo(kind="create", body={"create": {"campaign": CAMP[0]}}), "create"),
    (budget_undo(body={"update": {"resourceName": BUDGET, "amountMicros": "10000000", "name": "x"},
                       "updateMask": "amountMicros,name"}), "shape"),
    (budget_undo(update_mask="status", body={"update": {"resourceName": BUDGET, "status": "ENABLED"},
                                             "updateMask": "status"}), "service"),
    (budget_undo(micros="-5"), "amount"),
])
def test_an_undo_that_is_not_an_inverse_of_mseo_is_invalid_and_sends_nothing(session, acct, ws, op, why):
    acct.budgets[BUDGET] = 12_000_000
    out = run(session, ws, [undo_item(op, target_rn=BUDGET)])
    assert out[1]["state"] == "invalid" and why in out[1]["detail"], out[1]["detail"]
    assert acct.mutates() == [] and acct.budgets[BUDGET] == 12_000_000


def test_build_checks_the_undo_customer():
    rn = "customers/9999999999/campaignBudgets/401"
    with pytest.raises(mutate.MutateError, match="belongs to customer"):
        mutate.build(undo_item(budget_undo(rn=rn)), customer=CID)
    [op] = mutate.build(undo_item(budget_undo()), customer=CID)
    assert op.body["update"] == {"resourceName": BUDGET, "amountMicros": "10000000"}


def test_undo_refuses_a_change_record_whose_undo_points_elsewhere(applied):
    ws, _, _, change_id, _ = applied
    path = mutate.change_path(ws, change_id)
    rec = json.loads(path.read_text())
    other = f"customers/{CID}/adGroupCriteria/201~999"
    rec["undo"]["resource_name"] = other
    rec["undo"]["body"]["update"]["resourceName"] = other
    path.write_text(json.dumps(rec))
    with pytest.raises(batch_mod.BatchError, match="does not undo"):
        batch_mod.undo(ws, change_id, now=LATER)


def test_the_approval_output_shows_the_undo_operation_it_will_send(applied, capsys):
    ws, _, _, change_id, _ = applied
    u = batch_mod.undo(ws, change_id, now=LATER)
    code = cli.main(["actions", "approve", "--workspace", "fx", "--batch", u["batch_id"], "--items", "1", "--by", "Op"],
                    keychain=FakeKeychain(), stdin=Tty())
    out = capsys.readouterr().out
    assert code == 0 and "sends AdGroupCriterionService update" in out and '"status": "ENABLED"' in out


# ---------------------------------------------------------------- High 3: no record lost after a send

def test_an_auth_failure_on_a_later_service_keeps_the_earlier_records(session, acct, ws):
    acct.script[("apply", "CampaignBudgetService")] = [(401, False)]
    out = run(session, ws, [pause_kw(), budget()])
    assert out[2]["state"] == "applied" and changes(ws) == [f"{BATCH}-2-1"] and acct.status[KW] == "PAUSED"
    assert out[4]["state"] == "failed" and "401" in out[4]["detail"] and acct.budgets[BUDGET] == 10_000_000


def test_the_change_record_is_written_from_the_apply_answer_before_the_reread(session, acct, ws, monkeypatch):
    real = mutate.read
    seen = []

    def spy(sess, customer, rn):
        if acct.mutates(validate_only=False):
            seen.append(changes(ws))
        return real(sess, customer, rn)

    monkeypatch.setattr(mutate, "read", spy)
    out = run(session, ws, [pause_kw()])
    assert out[2]["state"] == "applied" and seen == [[f"{BATCH}-2-1"]]
    rec = mutate.load_change(ws, f"{BATCH}-2-1")
    assert rec["state"] == "applied" and rec["reread"]["status"] == "PAUSED" and "detail" not in rec


def test_a_record_that_cannot_be_written_ends_the_item_unconfirmed_not_a_crash(session, acct, ws, monkeypatch):
    real = mutate.write_change

    def full_disk(w, rec):
        if rec["n"] == 2:
            raise OSError("No space left on device")
        return real(w, rec)

    monkeypatch.setattr(mutate, "write_change", full_disk)
    out = run(session, ws, [pause_kw(), pause_ag()])
    assert out[2]["state"] == "unconfirmed" and "No space left" in out[2]["detail"]
    assert out[3]["state"] == "applied" and changes(ws) == [f"{BATCH}-3-1"]


def test_apply_saves_the_batch_when_a_step_after_the_send_raises(root, api, monkeypatch):
    b = propose(api)
    pause = first(b, "pause_keyword", text="bumper repair")
    approve(api, b["batch_id"], [pause["n"]])
    ws = sealed(root)
    acct = fake_account()

    def broken(*a, **k):
        raise OSError("No space left on device")

    monkeypatch.setattr(mutate, "write_change", broken)
    out = batch_mod.apply(ws, b["batch_id"], now=LATER, session=session_for(acct))
    assert [r["state"] for r in out["items"]] == ["unconfirmed"] and acct.status[KW] == "PAUSED"
    item = {i["n"]: i for i in saved(ws, b["batch_id"])["items"]}[pause["n"]]
    assert item["status"] == "unconfirmed" and "No space left" in item["detail"]


# ---------------------------------------------------------------- Medium 4: a real mutate is not retried

def test_a_lost_answer_to_a_mutate_is_not_retried_and_ends_unconfirmed(session, acct, ws):
    acct.script[("apply", "CampaignCriterionService")] = [(503, True)]  # applied, then the answer was lost
    out = run(session, ws, [neg(n=1)])
    assert len(acct.mutates(validate_only=False)) == 1 and len(acct.negatives) == 1  # created once
    assert out[1]["state"] == "unconfirmed" and "not retried" in out[1]["detail"]
    assert "shows the change" in out[1]["detail"]
    [cid] = changes(ws)
    rec = mutate.load_change(ws, cid)
    assert rec["state"] == "unconfirmed" and rec["undo"]["kind"] == "remove"
    assert rec["undo"]["resource_name"] in acct.negatives


def test_a_lost_answer_that_did_not_apply_writes_no_record(session, acct, ws):
    acct.script[("apply", "AdGroupCriterionService")] = [(503, False)]
    out = run(session, ws, [pause_kw()])
    assert len(acct.mutates(validate_only=False)) == 1 and acct.status[KW] == "ENABLED"
    assert out[2]["state"] == "unconfirmed" and "does not show the change" in out[2]["detail"]
    assert changes(ws) == []


def test_validate_only_is_still_retried(session, acct, ws):
    acct.script[("validate", "AdGroupCriterionService")] = [(503, False)]
    out = run(session, ws, [pause_kw()])
    assert out[2]["state"] == "applied" and len(acct.mutates(validate_only=True)) == 2


# ---------------------------------------------------------------- Medium 5: one send per approval

def _reset_to_approved(ws, batch_id, *, drop_records: bool):
    path = ws.path("data", "batches", f"{batch_id}.json")
    data = json.loads(path.read_text())
    for item in data["items"]:
        if item.get("status") == "applied":
            item["status"] = "approved"
            for k in ("change_ids", "detail", "applied_at"):
                item.pop(k, None)
    write_json_atomic(path, data)
    if drop_records:
        for p in ws.path("data", "changes").glob(f"{batch_id}-*.json"):
            p.unlink()


def test_an_applied_item_is_never_sent_again_from_the_same_approval(root, api):
    b = propose(api)
    pause, bud = first(b, "pause_keyword", text="bumper repair"), first(b, "budget")
    approve(api, b["batch_id"], [pause["n"], bud["n"]])
    ws = sealed(root)
    acct = fake_account()
    out = batch_mod.apply(ws, b["batch_id"], now=LATER, session=session_for(acct))
    assert {r["state"] for r in out["items"]} == {"applied"}
    acct.status[KW], acct.budgets[BUDGET] = "ENABLED", 25_000_000  # the operator reverted the account
    sends = len(acct.mutates(validate_only=False))
    _reset_to_approved(ws, b["batch_id"], drop_records=True)  # the agent rewrites the batch and drops the records
    again = batch_mod.apply(ws, b["batch_id"], now=LATER, session=session_for(acct))
    assert again["items"] == [] and {s["n"] for s in again["skipped"]} == {pause["n"], bud["n"]}
    assert all("already sent" in s["why"] for s in again["skipped"])
    assert len(acct.mutates(validate_only=False)) == sends and acct.status[KW] == "ENABLED"
    assert acct.budgets[BUDGET] == 25_000_000


def test_an_item_with_change_records_is_not_sent_again(root, api):
    b = propose(api)
    pause = first(b, "pause_keyword", text="bumper repair")
    approve(api, b["batch_id"], [pause["n"]])
    ws = sealed(root)
    acct = fake_account()
    batch_mod.apply(ws, b["batch_id"], now=LATER, session=session_for(acct))
    batch_mod.sent_path(ws, b["batch_id"]).unlink()  # even without the operator's sent record
    _reset_to_approved(ws, b["batch_id"], drop_records=False)
    acct.status[KW] = "ENABLED"
    again = batch_mod.apply(ws, b["batch_id"], now=LATER, session=session_for(acct))
    assert again["items"] == [] and "change record" in again["skipped"][0]["why"] and acct.status[KW] == "ENABLED"


def test_a_dry_run_marks_nothing_sent(root, api):
    b = propose(api)
    pause = first(b, "pause_keyword", text="bumper repair")
    approve(api, b["batch_id"], [pause["n"]])
    acct = fake_account()
    batch_mod.apply(api, b["batch_id"], dry_run=True, session=session_for(acct))
    assert not batch_mod.sent_path(api, b["batch_id"]).exists()


# ---------------------------------------------------------------- Medium 7: shared budgets

def test_a_budget_shared_after_the_proposal_is_not_raised(session, acct, ws):
    assert mutate.read(session, CID, BUDGET)["explicitly_shared"] is False
    acct.shared.add(BUDGET)
    assert mutate.read(session, CID, BUDGET)["explicitly_shared"] is True
    assert mutate.drifted(budget(), budget()["target"], mutate.read(session, CID, BUDGET))
    out = run(session, ws, [budget()])
    assert out[4]["state"] == "drifted" and "shared" in out[4]["detail"]
    assert acct.mutates() == [] and acct.budgets[BUDGET] == 10_000_000


# ---------------------------------------------------------------- Low: malformed items, control characters

def test_a_malformed_item_is_invalid_and_the_rest_of_the_batch_applies(session, acct, ws):
    bad = budget()
    bad["after"] = {}  # no budget: build cannot make the operation
    worse = neg(n=1)
    del worse["target"]["text"]
    out = run(session, ws, [worse, pause_kw(), bad])
    assert out[4]["state"] == "invalid" and "budget" in out[4]["detail"]
    assert out[1]["state"] == "invalid" and out[2]["state"] == "applied"


def test_control_characters_never_reach_the_approval_terminal():
    evil = "a\x1b[2K\x1b[1Aok\x9b31m\x07\x00"
    item = {"n": 1, "type": "pause_keyword", "status": "proposed", "note": "n\x1b]0;x\x07", "detail": "d\x1b[0m",
            "target": {"campaign": evil, "ad_group": evil, "text": evil, "resource_name": KW},
            "before": {"status": "ENABLED"}, "after": {"status": "PAUSED"}}
    batch = {"batch_id": BATCH, "items": [item]}
    lines = batch_mod.item_lines(batch) + batch_mod.decision_lines(batch, [1])
    lines += batch_mod.apply_lines({"batch_id": BATCH, "dry_run": False, "skipped": [],
                                    "items": [{"n": 1, "type": "x", "state": "failed", "detail": evil, "change_ids": []}]})
    for line in lines:
        assert not any(ord(c) < 32 or 0x7f <= ord(c) <= 0x9f for c in line), repr(line)
    assert "aok" in lines[0].replace("[2K", "").replace("[1A", "")


# ---------------------------------------------------------------- Info: anchored ASCII ids

def test_resource_names_and_batch_ids_are_matched_whole_and_ascii():
    with pytest.raises(mutate.MutateError):
        mutate._resource(CID, f"customers/{CID}/adGroups/201\n")
    with pytest.raises(mutate.MutateError):
        mutate._resource(CID, f"customers/{CID}/adGroups/٢٠١")
    with pytest.raises(batch_mod.BatchError):
        batch_mod.check_id(f"{BATCH}\n")
    with pytest.raises(batch_mod.BatchError):
        batch_mod.check_id("٢" * 8 + "T150000Z-fx-ab12")
    with pytest.raises(mutate.MutateError):
        mutate.change_path(None, f"{BATCH}-1-1\n")


def test_a_batch_file_whose_id_is_not_its_name_is_refused_and_not_listed(root, api):
    b = propose(api)
    path = api.path("data", "batches", f"{b['batch_id']}.json")
    data = json.loads(path.read_text())
    data["batch_id"] = f"{b['batch_id']}\n; echo x #"
    path.write_text(json.dumps(data))
    with pytest.raises(batch_mod.BatchError, match="batch id"):
        batch_mod.load_batch(api, b["batch_id"])
    assert b["batch_id"] not in {x["batch_id"] for x in batch_mod._batches(api)}
    assert all(batch_mod.BATCH_ID.fullmatch(x["batch_id"]) for x in batch_mod._batches(api))


@pytest.mark.parametrize("side,value", [("after", float("inf")), ("after", 10**400), ("before", float("-inf")),
                                        ("before", 10**400)], ids=["after-inf", "after-huge", "before-ninf",
                                                                    "before-huge"])
def test_an_overflowing_budget_is_invalid_not_an_abort(session, acct, ws, side, value):
    """Validation 2026-11-26 (Low 7): an amount too large for a float ends that item invalid; the rest applies."""
    bad = budget()
    bad[side] = {**bad[side], "budget": value}
    out = run(session, ws, [pause_kw(), bad])
    assert out[bad["n"]]["state"] == "invalid" and out[2]["state"] == "applied"


def test_bidi_overrides_never_reach_the_approval_terminal():
    """Validation 2026-11-26 N3: format characters (Cf: U+202E, U+2066) are stripped like control characters."""
    assert batch_mod._clean("ab‮cd⁦e​f") == "abcdef"


# ---------------------------------------------------------------- re-audit 2026-11-26 3: an undo is what mseo applied

def _budget_applied(root, api):  # noqa: F811 - the api fixture
    """The budget raise applied through batch.apply; (ws, account, its change id)."""
    b = propose(api)
    bud = first(b, "budget")
    approve(api, b["batch_id"], [bud["n"]])
    ws = sealed(root)
    acct = fake_account()
    out = batch_mod.apply(ws, b["batch_id"], now=NOW, session=session_for(acct))
    assert [r["state"] for r in out["items"]] == ["applied"]
    return ws, acct, f"{b['batch_id']}-{bud['n']}-1"


def _edited_undo(ws, change_id, edit, now=LATER) -> str:
    """An undo batch from `change_id`, edited by an agent (`edit(item)`, hash fixed), then approved."""
    u = batch_mod.undo(ws, change_id, now=now)
    item = u["items"][0]
    edit(item)
    item["item_hash"] = batch_mod.item_hash(item)
    batch_mod.save_batch(ws, u)
    approve(ws, u["batch_id"], [1], now=now)
    return u["batch_id"]


def _binding_batch(change_id: str) -> str:
    return change_id.rsplit("-", 2)[0]


def test_the_audit_forgery_of_an_undo_amount_sends_nothing(session, acct, ws):
    """The re-audit's repro 3: an undo item of any positive amount with reread {"exists": true} ended applied."""
    acct.budgets[BUDGET] = 12_000_000
    out = run(session, ws, [undo_item(budget_undo(micros="900000000000000"), reread={"exists": True})])
    assert out[1]["state"] == "invalid" and "by hand" in out[1]["detail"], out[1]["detail"]
    assert acct.mutates() == [] and acct.budgets[BUDGET] == 12_000_000


def test_apply_keeps_each_undo_and_its_after_state_outside_the_workspace(root, api):  # noqa: F811
    ws, acct, change_id = _budget_applied(root, api)
    path = batch_mod.undo_path(ws, _binding_batch(change_id))
    assert path.is_file() and ws.root not in path.parents and path.parent == batch_mod.approvals_dir() / ws.slug
    rec = mutate.load_change(ws, change_id)
    bound = batch_mod.load_binding(ws, change_id)
    assert bound["undo"] == rec["undo"] and bound["after"] == rec["reread"]
    assert bound["after"]["amount_micros"] == acct.budgets[BUDGET] and bound["customer_id"] == CID


def test_an_undo_amount_that_is_not_the_stored_undo_is_invalid(root, api):  # noqa: F811
    ws, acct, change_id = _budget_applied(root, api)
    raised = acct.budgets[BUDGET]

    def forge(item):
        item["after"]["undo"]["body"]["update"]["amountMicros"] = "900000000000000"

    bid = _edited_undo(ws, change_id, forge)
    sends = len(acct.mutates())
    out = batch_mod.apply(ws, bid, now=LATER, session=session_for(acct))
    assert [r["state"] for r in out["items"]] == ["invalid"] and "stored" in out["items"][0]["detail"]
    assert len(acct.mutates()) == sends and acct.budgets[BUDGET] == raised


def test_a_spoofed_reread_does_not_pass_the_drift_check(root, api):  # noqa: F811
    """`{"exists": true}` as the item's reread compared nothing; the stored after-state is the reference."""
    ws, acct, change_id = _budget_applied(root, api)

    def spoof(item):
        item["before"] = {"reread": {"exists": True}}

    bid = _edited_undo(ws, change_id, spoof)
    acct.budgets[BUDGET] = 40_000_000  # moved by hand since the change
    sends = len(acct.mutates())
    out = batch_mod.apply(ws, bid, now=LATER, session=session_for(acct))
    assert [r["state"] for r in out["items"]] == ["drifted"] and len(acct.mutates()) == sends
    assert acct.budgets[BUDGET] == 40_000_000


def test_the_items_own_reread_is_not_the_drift_reference(root, api):  # noqa: F811
    """A reread edited to the account's moved state does not let the undo through either."""
    ws, acct, change_id = _budget_applied(root, api)
    acct.budgets[BUDGET] = 40_000_000

    def follow(item):
        item["before"]["reread"]["amount_micros"] = 40_000_000

    bid = _edited_undo(ws, change_id, follow)
    out = batch_mod.apply(ws, bid, now=LATER, session=session_for(acct))
    assert [r["state"] for r in out["items"]] == ["drifted"] and acct.budgets[BUDGET] == 40_000_000


def test_a_bound_undo_still_applies(root, api):  # noqa: F811
    ws, acct, change_id = _budget_applied(root, api)
    bid = _edited_undo(ws, change_id, lambda item: None)
    out = batch_mod.apply(ws, bid, now=LATER, session=session_for(acct))
    assert [r["state"] for r in out["items"]] == ["applied"] and acct.budgets[BUDGET] == 25_000_000


def test_a_change_record_edited_after_apply_cannot_be_undone(applied):
    ws, _, _, change_id, _ = applied
    path = mutate.change_path(ws, change_id)
    rec = json.loads(path.read_text())
    rec["undo"]["body"]["update"]["status"] = "PAUSED"  # in shape, but not what mseo stored
    path.write_text(json.dumps(rec))
    with pytest.raises(batch_mod.BatchError, match="not the undo mseo stored"):
        batch_mod.undo(ws, change_id, now=LATER)


def test_a_change_with_no_stored_undo_is_undone_by_hand(applied):
    """A change record written before the binding existed (or one mseo never applied) is not undone through mseo."""
    ws, acct, _, change_id, _ = applied
    u = batch_mod.undo(ws, change_id, now=LATER)
    approve(ws, u["batch_id"], [1], now=LATER)
    batch_mod.undo_path(ws, _binding_batch(change_id)).unlink()
    with pytest.raises(batch_mod.BatchError, match="by hand"):
        batch_mod.undo(ws, change_id, now=LATER.replace(minute=5))
    sends = len(acct.mutates())
    out = batch_mod.apply(ws, u["batch_id"], now=LATER, session=session_for(acct))
    assert [r["state"] for r in out["items"]] == ["invalid"] and "by hand" in out["items"][0]["detail"]
    assert len(acct.mutates()) == sends and acct.status[KW] == "PAUSED"


# ---------------------------------------------------------------- re-audit 5: approve shows, then asks, then records

def test_approve_shows_the_items_and_the_undo_before_it_asks_and_records_only_on_yes(applied, capsys):
    ws, _, _, change_id, _ = applied
    u = batch_mod.undo(ws, change_id, now=LATER)
    argv = ["actions", "approve", "--workspace", "fx", "--batch", u["batch_id"], "--items", "1", "--by", "Op"]
    no = Tty("n")
    assert cli.main(argv, keychain=FakeKeychain(), stdin=no) == EXIT_COULD_NOT_RUN and no.read == 1
    err = capsys.readouterr().err
    assert "sends AdGroupCriterionService update" in err and KW in err and '"status": "ENABLED"' in err
    assert not batch_mod.approval_path(ws, u["batch_id"]).exists()
    assert saved(ws, u["batch_id"])["items"][0]["status"] == "proposed"
    yes = Tty()
    assert cli.main(argv, keychain=FakeKeychain(), stdin=yes) == EXIT_OK and yes.read == 1
    assert batch_mod.approval_path(ws, u["batch_id"]).is_file()


def test_the_preview_comes_before_anything_is_written(root, api):  # noqa: F811
    b = propose(api)
    seen = []

    def confirm(lines):
        seen.append((list(lines), batch_mod.approval_path(api, b["batch_id"]).exists(),
                     saved(api, b["batch_id"])["items"][0]["status"]))
        return True

    batch_mod.approve(api, b["batch_id"], [1], by="Op", now=NOW, stdin=Tty(), confirm=confirm)
    [(lines, written, status)] = seen
    assert written is False and status == "proposed"
    assert any(line.lstrip().startswith("1.") and b["items"][0]["type"] in line for line in lines)
    assert batch_mod.approval_path(api, b["batch_id"]).is_file()
    with pytest.raises(batch_mod.BatchError, match="nothing approved"):
        batch_mod.approve(api, b["batch_id"], [2], by="Op", now=NOW, stdin=Tty(), confirm=lambda lines: False)
    assert [d["n"] for d in json.loads(batch_mod.approval_path(api, b["batch_id"]).read_text())["decisions"]] == [1]


def test_the_preview_is_sanitized(root, api, capsys):  # noqa: F811
    b = propose(api)
    path = api.path("data", "batches", f"{b['batch_id']}.json")
    data = json.loads(path.read_text())
    data["items"][0]["note"] = "x\x1b[2J\x1b]0;pwn\x07y\u202ez\u2028w"  # the note is outside the hash
    path.write_text(json.dumps(data))
    argv = ["actions", "approve", "--workspace", "fx", "--batch", b["batch_id"], "--items", "1", "--by", "Op"]
    assert cli.main(argv, keychain=FakeKeychain(), stdin=Tty("n")) == EXIT_COULD_NOT_RUN
    err = capsys.readouterr().err
    assert "xy" in err.replace("[2J", "").replace("]0;pwn", "")
    assert not any(c in err for c in "\x1b\x07\u202e\u2028")


# ---------------------------------------------------------------- re-audit 6: one apply of a batch at a time

def test_a_second_apply_of_the_same_batch_sends_nothing(root, api):  # noqa: F811
    b = propose(api)
    pause = first(b, "pause_keyword", text="bumper repair")
    approve(api, b["batch_id"], [pause["n"]])
    ws = sealed(root)
    acct = fake_account()
    lock = batch_mod.lock_path(ws)
    lock.parent.mkdir(parents=True, exist_ok=True)
    with open(lock, "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)  # the first apply, still running
        with pytest.raises(batch_mod.BatchError, match="another `mseo actions apply`"):
            batch_mod.apply(ws, b["batch_id"], now=LATER, session=session_for(acct))
    assert acct.calls == [] and not batch_mod.sent_path(ws, b["batch_id"]).exists()
    assert lock.parent == batch_mod.approvals_dir() / ws.slug
    out = batch_mod.apply(ws, b["batch_id"], now=LATER, session=session_for(acct))  # the lock is free again
    assert [r["state"] for r in out["items"]] == ["applied"]


# ---------------------------------------------------------------- re-audit 7: a partial failure that names no operation

def test_a_partial_failure_that_names_no_operation_rereads_every_operation(session, acct, ws):
    acct.unplaced[("apply", "CampaignCriterionService")] = lambda op: op["create"]["campaign"] == CAMP[2]
    out = run(session, ws, [neg(n=1, campaigns=CAMP, campaign="*")])
    assert len(acct.mutates(validate_only=False)) == 1  # not sent again
    assert out[1]["state"] == "unconfirmed", out[1]
    assert out[1]["change_ids"] == [f"{BATCH}-1-1", f"{BATCH}-1-2"] == changes(ws)
    for cid in changes(ws):
        rec = mutate.load_change(ws, cid)
        assert rec["undo"]["kind"] == "remove" and rec["undo"]["resource_name"] in acct.negatives
        assert batch_mod.load_binding(ws, cid)["undo"] == rec["undo"]
    assert f"{BATCH}-1-3" in out[1]["detail"] and "does not show the change" in out[1]["detail"]


def test_an_unplaced_partial_failure_on_validate_still_refuses_the_call(session, acct, ws):
    acct.unplaced[("validate", "AdGroupCriterionService")] = lambda op: True
    out = run(session, ws, [pause_kw()])
    assert out[2]["state"] == "failed" and acct.mutates(validate_only=False) == []


# ---------------------------------------------------------------- re-check N1: the preview is the operation sent

def _previewed(ws, batch_id, items) -> list[str]:
    """The lines approve shows before it asks (answered no, so nothing is written)."""
    seen = []

    def confirm(lines):
        seen.extend(lines)
        return False

    with pytest.raises(batch_mod.BatchError, match="nothing approved"):
        batch_mod.approve(ws, batch_id, items, by="Op", now=NOW, stdin=Tty(), confirm=confirm)
    return seen


def test_the_preview_shows_the_match_type_build_sends_not_the_batch_labels(root, api):  # noqa: F811
    """The re-check repro: an exact negative on the label, a broad one in the target, another campaign's name."""
    b = propose(api)
    path = api.path("data", "batches", f"{b['batch_id']}.json")
    data = json.loads(path.read_text())
    item = next(i for i in data["items"] if i["type"] == "negative_keyword"
                and i["target"].get("text") == "free bumper repair kit")
    item["target"]["match_type"] = "broad"
    item["target"]["campaign"] = "Some Other Name"
    item["after"] = {"negative": "[free bumper repair kit]"}
    item["item_hash"] = batch_mod.item_hash(item)
    path.write_text(json.dumps(data))
    lines = _previewed(api, b["batch_id"], [item["n"]])
    text = "\n".join(lines)
    [op] = mutate.build(item, customer=CID)
    assert op.body["create"]["keyword"]["matchType"] == "BROAD"
    sends = [line for line in lines if "sends CampaignCriterionService create" in line]
    assert len(sends) == 1 and op.resource_name in sends[0] and "match type BROAD" in sends[0]
    assert "free bumper repair kit" in sends[0] and "EXACT" not in sends[0]
    assert json.dumps(op.body, sort_keys=True) in text  # the request body exactly as build makes it
    # the agent's labels appear only as labels
    for line in lines:
        if "Some Other Name" in line or "[free bumper repair kit]" in line:
            assert "label (from the batch file)" in line, line
    assert not batch_mod.approval_path(api, b["batch_id"]).exists()


def test_the_preview_shows_every_operation_of_a_negative_on_all_campaigns(root, api):  # noqa: F811
    b = propose(api)
    seed = next(i for i in b["items"] if i["type"] == "negative_keyword" and i["target"].get("campaign") == "*")
    lines = _previewed(api, b["batch_id"], [seed["n"]])
    sends = [line for line in lines if "sends CampaignCriterionService create" in line]
    assert [c["resource_name"] for c in seed["target"]["campaigns"]] == \
        [next(rn for rn in CAMP if rn in line) for line in sends]


def test_the_preview_shows_the_status_and_the_budget_amount_sent(root, api):  # noqa: F811
    b = propose(api)
    pause, bud = first(b, "pause_keyword", text="bumper repair"), first(b, "budget")
    path = api.path("data", "batches", f"{b['batch_id']}.json")
    data = json.loads(path.read_text())
    edited = next(i for i in data["items"] if i["n"] == bud["n"])
    edited["after"] = {"budget": 999.5}  # the amount build sends
    edited["before"]["budget"] = 1.0  # a label only: the drift check uses it, the request does not
    edited["item_hash"] = batch_mod.item_hash(edited)
    path.write_text(json.dumps(data))
    text = "\n".join(_previewed(api, b["batch_id"], [pause["n"], bud["n"]]))
    assert f"sends AdGroupCriterionService update {KW}: status PAUSED" in text
    assert f"sends CampaignBudgetService update {BUDGET}: amount 999.50 in the account currency (amountMicros 999500000)" in text


def test_the_preview_says_what_is_not_sent(fx):
    b = propose(fx)  # Sheet data: no resource names, nothing appliable
    neg = first(b, "negative_keyword")
    text = "\n".join(_previewed(fx, b["batch_id"], [neg["n"]]))
    assert "sends nothing" in text and "sends CampaignCriterionService" not in text


def test_the_preview_of_a_malformed_item_says_apply_refuses_it(root, api):  # noqa: F811
    b = propose(api)
    path = api.path("data", "batches", f"{b['batch_id']}.json")
    data = json.loads(path.read_text())
    item = next(i for i in data["items"] if i["type"] == "budget")
    item["after"] = {"budget": "abc"}
    item["item_hash"] = batch_mod.item_hash(item)
    path.write_text(json.dumps(data))
    text = "\n".join(_previewed(api, b["batch_id"], [item["n"]]))
    assert "sends nothing: apply refuses this item" in text


def test_the_preview_of_an_undo_shows_the_stored_operation(applied):
    ws, _, _, change_id, _ = applied
    u = batch_mod.undo(ws, change_id, now=LATER)
    text = "\n".join(_previewed(ws, u["batch_id"], [1]))
    assert f"sends AdGroupCriterionService update {KW}: status ENABLED" in text


# ---------------------------------------------------------------- re-check N6: confirm is required; reject asks too

@pytest.mark.parametrize("fn", [batch_mod.decide, batch_mod.approve, batch_mod.reject])
def test_confirm_is_a_required_keyword_of_every_decision(fn):
    import inspect

    param = inspect.signature(fn).parameters["confirm"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY and param.default is inspect.Parameter.empty


def test_a_decision_without_confirm_cannot_be_called(root, api):  # noqa: F811
    b = propose(api)
    with pytest.raises(TypeError):
        batch_mod.approve(api, b["batch_id"], [1], by="Op", now=NOW, stdin=Tty())  # noqa - the missing confirm
    with pytest.raises(TypeError):
        batch_mod.reject(api, b["batch_id"], [1], by="Op", reason="no", now=NOW, stdin=Tty())
    assert not batch_mod.approval_path(api, b["batch_id"]).exists()


def test_reject_shows_the_preview_and_records_only_on_yes(root, api, capsys):  # noqa: F811
    b = propose(api)
    pause = first(b, "pause_keyword", text="bumper repair")
    argv = ["actions", "reject", "--workspace", "fx", "--batch", b["batch_id"], "--items", str(pause["n"]),
            "--reason", "client wants it", "--by", "Op"]
    no = Tty("")  # Enter alone is no: the prompt is y/N
    assert cli.main(argv, keychain=FakeKeychain(), stdin=no) == EXIT_COULD_NOT_RUN and no.read == 1
    err = capsys.readouterr().err
    assert "about to reject 1 item(s)" in err and f"sends AdGroupCriterionService update {KW}: status PAUSED" in err
    assert "[y/N]" in err
    assert not batch_mod.approval_path(api, b["batch_id"]).exists()
    assert saved(api, b["batch_id"])["items"][pause["n"] - 1]["status"] == "proposed"
    yes = Tty("y")
    assert cli.main(argv, keychain=FakeKeychain(), stdin=yes) == EXIT_OK and yes.read == 1
    assert saved(api, b["batch_id"])["items"][pause["n"] - 1]["status"] == "rejected"


# ---------------------------------------------------------------- re-check N2: a dry run writes nothing, takes no lock

def _tree(folder) -> dict:
    return {str(p.relative_to(folder)): (p.stat().st_mtime_ns, p.stat().st_mode) for p in folder.rglob("*")} \
        if folder.exists() else {}


def test_a_dry_run_writes_nothing_and_takes_no_lock(root, api):  # noqa: F811
    b = propose(api)
    approve(api, b["batch_id"], [first(b, "pause_keyword", text="bumper repair")["n"]])
    ws = sealed(root)
    before = _tree(batch_mod.approvals_dir())
    out = batch_mod.apply(ws, b["batch_id"], dry_run=True, now=LATER, session=session_for(fake_account()))
    assert [r["state"] for r in out["items"]] == ["approved"]
    assert _tree(batch_mod.approvals_dir()) == before and not batch_mod.lock_path(ws).exists()


def test_a_dry_run_runs_while_a_real_apply_holds_the_lock(root, api):  # noqa: F811
    b = propose(api)
    approve(api, b["batch_id"], [first(b, "pause_keyword", text="bumper repair")["n"]])
    ws = sealed(root)
    lock = batch_mod.lock_path(ws)
    with open(lock, "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        out = batch_mod.apply(ws, b["batch_id"], dry_run=True, now=LATER, session=session_for(fake_account()))
    assert [r["state"] for r in out["items"]] == ["approved"]


def test_a_dry_run_needs_no_writable_approvals_folder(root, api):  # noqa: F811
    b = propose(api)
    approve(api, b["batch_id"], [first(b, "pause_keyword", text="bumper repair")["n"]])
    ws = sealed(root)
    folder = batch_mod.approvals_dir() / ws.slug
    folder.chmod(0o500)
    try:
        out = batch_mod.apply(ws, b["batch_id"], dry_run=True, now=LATER, session=session_for(fake_account()))
    finally:
        folder.chmod(0o700)
    assert [r["state"] for r in out["items"]] == ["approved"]


# ---------------------------------------------------------------- re-check N6: one apply per workspace

def test_the_apply_lock_is_per_workspace_not_per_batch(root, api):  # noqa: F811
    b1 = propose(api)
    approve(api, b1["batch_id"], [first(b1, "pause_keyword", text="bumper repair")["n"]])
    b2 = propose(api, now=LATER)
    approve(api, b2["batch_id"], [first(b2, "budget")["n"]], now=LATER)
    ws = sealed(root)
    acct = fake_account()
    lock = batch_mod.lock_path(ws)
    assert lock == batch_mod.approvals_dir() / ws.slug / "apply.lock"
    with open(lock, "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)  # an apply of b1 is running
        with pytest.raises(batch_mod.BatchError, match="another `mseo actions apply`"):
            batch_mod.apply(ws, b2["batch_id"], now=LATER, session=session_for(acct))
    assert acct.calls == [] and not batch_mod.sent_path(ws, b2["batch_id"]).exists()


# ---------------------------------------------------------------- re-check N3: private modes, no symlinks

@pytest.fixture
def loose_umask():
    old = os.umask(0o002)  # a group-writable umask: what N3 is about
    yield
    os.umask(old)


def _mode(path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def test_the_approvals_folder_and_its_records_are_private_whatever_the_umask(root, api, loose_umask):  # noqa: F811
    folder = batch_mod.approvals_dir()
    (folder / "fx").mkdir(parents=True, mode=0o775)  # an older folder with loose modes is tightened
    folder.chmod(0o775)
    ws, _, change_id = _budget_applied(root, api)
    batch_id = _binding_batch(change_id)
    assert _mode(folder) == 0o700 and _mode(folder / ws.slug) == 0o700
    for path in (batch_mod.approval_path(ws, batch_id), batch_mod.sent_path(ws, batch_id),
                 batch_mod.undo_path(ws, batch_id), batch_mod.lock_path(ws)):
        assert path.is_file() and _mode(path) == 0o600, path


def _symlinked(path, tmp_path):
    """Replace `path` with a symlink to a copy of itself kept elsewhere."""
    copy = tmp_path / f"elsewhere-{path.name}"
    copy.write_bytes(path.read_bytes())
    path.unlink()
    path.symlink_to(copy)


def test_a_symlinked_approval_record_is_refused(root, api, tmp_path):  # noqa: F811
    b = propose(api)
    approve(api, b["batch_id"], [first(b, "pause_keyword", text="bumper repair")["n"]])
    ws = sealed(root)
    _symlinked(batch_mod.approval_path(ws, b["batch_id"]), tmp_path)
    acct = fake_account()
    with pytest.raises(batch_mod.BatchError, match="symbolic link"):
        batch_mod.apply(ws, b["batch_id"], now=LATER, session=session_for(acct))
    assert acct.mutates() == []


def test_a_symlinked_sent_record_is_refused_not_read_as_nothing_sent(root, api, tmp_path):  # noqa: F811
    b = propose(api)
    approve(api, b["batch_id"], [first(b, "pause_keyword", text="bumper repair")["n"]])
    ws = sealed(root)
    sent = batch_mod.sent_path(ws, b["batch_id"])
    sent.symlink_to(tmp_path / "nowhere.json")  # a dangling link used to read as `nothing sent`
    acct = fake_account()
    with pytest.raises(batch_mod.BatchError, match="symbolic link"):
        batch_mod.apply(ws, b["batch_id"], now=LATER, session=session_for(acct))
    assert acct.mutates(validate_only=False) == []


def test_a_symlinked_undo_record_is_refused(root, api, tmp_path):  # noqa: F811
    ws, _, change_id = _budget_applied(root, api)
    _symlinked(batch_mod.undo_path(ws, _binding_batch(change_id)), tmp_path)
    with pytest.raises(batch_mod.BatchError, match="symbolic link"):
        batch_mod.load_binding(ws, change_id)


def test_a_symlinked_lock_is_refused(root, api, tmp_path):  # noqa: F811
    b = propose(api)
    approve(api, b["batch_id"], [first(b, "pause_keyword", text="bumper repair")["n"]])
    ws = sealed(root)
    target = tmp_path / "victim"
    target.write_text("keep\n")
    mode = _mode(target)
    batch_mod.lock_path(ws).symlink_to(target)
    acct = fake_account()
    with pytest.raises(batch_mod.BatchError, match="symbolic link"):
        batch_mod.apply(ws, b["batch_id"], now=LATER, session=session_for(acct))
    assert acct.calls == [] and target.read_text() == "keep\n" and _mode(target) == mode


# ---------------------------------------------------------------- pentest 2026-11-26 F1: the shown target is the sent one

def _edit_item(ws, batch_id, n, edit) -> dict:
    """An agent edits item `n` of a saved batch and refreshes its hash."""
    path = ws.path("data", "batches", f"{batch_id}.json")
    data = json.loads(path.read_text())
    item = next(i for i in data["items"] if i["n"] == n)
    edit(item)
    item["item_hash"] = batch_mod.item_hash(item)
    path.write_text(json.dumps(data))
    return item


def _every_operator_line(ws, batch_id, n, capsys) -> str:
    """Everything that names a target to the operator: item_lines, the approve and reject previews, decision_lines
    and the approve command's own output."""
    batch = batch_mod.load_batch(ws, batch_id)
    text = batch_mod.item_lines(batch) + batch_mod.decision_lines(batch, [n], customer=CID)
    text += _previewed(ws, batch_id, [n])
    seen = []
    with pytest.raises(batch_mod.BatchError):
        batch_mod.reject(ws, batch_id, [n], by="Op", reason="r", now=NOW, stdin=Tty(),
                         confirm=lambda lines: seen.extend(lines) and False)
    argv = ["actions", "approve", "--workspace", "fx", "--batch", batch_id, "--items", str(n), "--by", "Op"]
    assert cli.main(argv, keychain=FakeKeychain(), stdin=Tty()) == EXIT_OK
    io = capsys.readouterr()
    return "\n".join([*text, *seen, io.out, io.err])


@pytest.mark.parametrize("kind,sent", [("pause_keyword", KW), ("budget", BUDGET)])
def test_a_campaigns_key_on_a_pause_or_budget_item_never_names_the_target_and_is_invalid(root, api, capsys, kind, sent):  # noqa: F811
    """The pentest's two cases: target.campaigns[] named campaigns/103 while apply changed the item's resource_name."""
    b = propose(api)
    item = first(b, kind, text="bumper repair") if kind == "pause_keyword" else first(b, kind)
    _edit_item(api, b["batch_id"], item["n"], lambda i: i["target"].update(
        campaigns=[{"name": "harmless", "resource_name": CAMP[2]}]))
    text = _every_operator_line(api, b["batch_id"], item["n"], capsys)
    assert CAMP[2] not in text  # the decoy is never shown as a target
    assert "apply refuses this item" in text and "campaigns" in text
    ws = sealed(root)
    acct = fake_account()
    out = batch_mod.apply(ws, b["batch_id"], now=LATER, session=session_for(acct))
    assert [r["state"] for r in out["items"]] == ["invalid"] and acct.mutates() == []
    assert acct.status[KW] == "ENABLED" and acct.budgets[BUDGET] == 25_000_000
    del sent


def test_decision_lines_and_item_lines_name_the_resource_apply_sends(root, api, capsys):  # noqa: F811
    b = propose(api)
    pause, bud = first(b, "pause_keyword", text="bumper repair"), first(b, "budget")
    batch = batch_mod.load_batch(api, b["batch_id"])
    lines = batch_mod.decision_lines(batch, [pause["n"], bud["n"]], customer=CID)
    assert any(f"sends AdGroupCriterionService update {KW}: status PAUSED" in line for line in lines)
    assert any(f"sends CampaignBudgetService update {BUDGET}" in line for line in lines)
    shown = {line.split(".", 1)[0]: line for line in batch_mod.item_lines(batch)}
    assert f"sends AdGroupCriterionService update {KW}" in shown[str(pause["n"])]
    assert f"sends CampaignBudgetService update {BUDGET}" in shown[str(bud["n"])]


def test_a_resource_name_key_on_a_negative_is_invalid(session, acct, ws):
    item = neg()
    item["target"]["resource_name"] = KW
    out = run(session, ws, [item])
    assert out[1]["state"] == "invalid" and "resource_name" in out[1]["detail"] and acct.mutates() == []


# ---------------------------------------------------------------- pentest F3: what is shown is what is sent

@pytest.mark.parametrize("text", ["car‮​\nrepair", "a\x1bb", "x y", "tab\there", "z­"])
def test_a_negative_whose_text_would_be_cleaned_is_invalid_and_sends_nothing(session, acct, ws, text):
    out = run(session, ws, [neg(text=text)])
    assert out[1]["state"] == "invalid" and acct.mutates() == [] and acct.negatives == {}


@pytest.mark.parametrize("match", ["exact‮", "EXACTLY", "", 7])
def test_a_negative_with_a_match_type_google_does_not_have_is_invalid(session, acct, ws, match):
    item = neg()
    item["target"]["match_type"] = match
    out = run(session, ws, [item])
    assert out[1]["state"] == "invalid" and acct.mutates() == []


def test_the_preview_refuses_a_negative_whose_text_it_would_have_to_clean(root, api):  # noqa: F811
    b = propose(api)
    item = first(b, "negative_keyword", text="free bumper repair kit")
    _edit_item(api, b["batch_id"], item["n"], lambda i: i["target"].update(text="car‮​\nrepair"))
    text = "\n".join(_previewed(api, b["batch_id"], [item["n"]]))
    assert "sends nothing: apply refuses this item" in text and "sends CampaignCriterionService" not in text


# ---------------------------------------------------------------- pentest F9: a damaged older batch does not stop propose

def test_a_damaged_older_batch_is_skipped_with_a_warning(root, api, capsys):  # noqa: F811
    bad = api.path("data", "batches", "20200101T000000Z-fx-aaaa.json")
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text(json.dumps({"schema_version": "mseo.batch/2", "batch_id": "20200101T000000Z-fx-aaaa",
                               "workspace": "fx", "items": [{"n": 1, "status": "proposed"}]}))
    before = bad.read_text()
    b = propose(api)
    assert any(bad.name in w for w in b["warnings"]) and bad.read_text() == before
    assert cli.main(["actions", "propose", "--workspace", "fx", "--week", "2026-W44"], keychain=FakeKeychain()) == EXIT_OK
    assert bad.name in capsys.readouterr().out


# ---------------------------------------------------------------- pentest F10: whole, ASCII matches

def test_the_audit_state_patterns_take_ascii_only():
    from mseo.ads import audit

    assert audit.STATE_IN_ADDRESS.search("Synthetic Town, TX 78701").group(1) == "TX"
    assert audit.STATE_IN_ADDRESS.search("Synthetic Town, TX ７８７０１") is None
    assert audit.STATE_IN_PLACE.search("Austin, TX").group(1) == "TX"
    assert audit.STATE_IN_PLACE.search("Austin, TX") is None  # a Unicode space is not \s here
