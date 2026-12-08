"""batch.v2, approval.v2 and change.v1 (design item 24): each validates a good document and rejects bad ones."""

from __future__ import annotations

import copy

import pytest

from mseo.run import record as record_mod

BATCH_ID = "20261130T150000Z-fx-ab12"
HASH = "a" * 64
CID = "1234567890"
CAMP = f"customers/{CID}/campaigns/101"


def errors(name, doc):
    return list(record_mod.validator(name).iter_errors(doc))


def batch():
    item = {"n": 1, "type": "negative_keyword", "target": {"campaign": "*", "text": "jobs", "match_type": "exact",
                                                           "campaigns": [{"name": "Search", "resource_name": CAMP}]},
            "before": {"present": "unknown"}, "after": {"negative": "[jobs]"}, "evidence": [{}],
            "expected_metric": "fewer off-intent clicks", "item_hash": HASH, "status": "proposed", "appliable": True}
    budget = {"n": 2, "type": "budget", "target": {"campaign": "Search",
                                                   "resource_name": f"customers/{CID}/campaignBudgets/401"},
              "before": {"budget": 10.0}, "after": {"budget": 12.0}, "evidence": [], "expected_metric": "x",
              "item_hash": HASH, "status": "unconfirmed", "change_ids": [f"{BATCH_ID}-2-1"], "detail": "re-read differs"}
    sheet = {"n": 3, "type": "pause_keyword", "target": {"campaign": "Search", "text": "kw"}, "before": {}, "after": {},
             "evidence": [], "expected_metric": "x", "item_hash": HASH, "status": "proposed", "appliable": False,
             "note": "proposed from Sheet data; re-propose after an API pull"}
    return {"schema_version": "mseo.batch/2", "batch_id": BATCH_ID, "workspace": "fx", "week": "2026-W48",
            "created": "2026-11-30T15:00:00Z", "source_run_ids": ["r"], "items": [item, budget, sheet]}


def approval():
    return {"schema_version": "mseo.approval/2", "batch_id": BATCH_ID, "workspace": "fx", "batch_sha256": HASH,
            "decisions": [{"n": 1, "item_hash": HASH, "decision": "approved", "by": "Operator",
                           "at": "2026-11-30T15:02:00Z", "tty": True},
                          {"n": 2, "item_hash": HASH, "decision": "rejected", "reason": "budget review with client",
                           "by": "Operator", "at": "2026-11-30T15:02:00Z", "tty": True}]}


def change():
    op = {"service": "AdGroupCriterionService", "kind": "update", "resource_name": f"customers/{CID}/adGroupCriteria/1~2",
          "body": {"update": {"resourceName": f"customers/{CID}/adGroupCriteria/1~2", "status": "PAUSED"},
                   "updateMask": "status"}, "update_mask": "status", "change_id": f"{BATCH_ID}-1-1"}
    undo = {**op, "body": {"update": {"resourceName": op["resource_name"], "status": "ENABLED"}, "updateMask": "status"},
            "change_id": None}
    return {"schema_version": "mseo.change/1", "change_id": f"{BATCH_ID}-1-1", "batch_id": BATCH_ID, "n": 1, "k": 1,
            "workspace": "fx", "type": "pause_keyword", "customer_id": CID, "approved_by": "Operator",
            "approved_at": "2026-11-30T15:02:00Z", "applied_at": "2026-11-30T15:10:00Z", "request": op,
            "response": {"resourceName": op["resource_name"]},
            "reread": {"resource_name": op["resource_name"], "exists": True, "status": "PAUSED"},
            "state": "applied", "undo": undo}


@pytest.mark.parametrize("name,doc", [("batch.v2.json", batch), ("approval.v2.json", approval),
                                      ("change.v1.json", change)])
def test_good_documents_validate(name, doc):
    assert errors(name, doc()) == []


def _bad(doc, edit):
    d = copy.deepcopy(doc)
    edit(d)
    return d


@pytest.mark.parametrize("edit", [
    lambda b: b.update(schema_version="mseo.batch/1"),
    lambda b: b["items"][0].update(status="measured"),  # v1 state, not in §7
    lambda b: b["items"][0].update(pasted_at="2026-11-30"),  # --confirm-pasted is gone
    lambda b: b["items"][0]["target"].update(campaigns=["Search"]),  # names without resource names
    lambda b: b["items"][0]["target"]["campaigns"][0].pop("resource_name"),
    lambda b: b["items"][1]["target"].update(resource_name="campaign budget 401"),
    lambda b: b["items"][0].update(appliable="yes"),
])
def test_bad_batches_are_rejected(edit):
    assert errors("batch.v2.json", _bad(batch(), edit))


def test_batch_v2_accepts_every_item_state_and_undo():
    for state in ("proposed", "approved", "rejected", "applied", "drifted", "invalid", "failed", "unconfirmed",
                  "expired"):
        assert errors("batch.v2.json", _bad(batch(), lambda b, s=state: b["items"][0].update(status=s))) == []
    assert errors("batch.v2.json", _bad(batch(), lambda b: b["items"][1].update(type="undo"))) == []


@pytest.mark.parametrize("edit", [
    lambda a: a["decisions"][1].pop("reason"),  # a rejection needs a reason
    lambda a: a["decisions"][0].update(tty=False),
    lambda a: a["decisions"][0].update(by=""),
    lambda a: a["decisions"][0].update(decision="maybe"),
    lambda a: a.update(rows=[]),  # v1's rows are removed
    lambda a: a.pop("batch_sha256"),
    lambda a: a.update(schema_version="mseo.approval/1"),
])
def test_bad_approvals_are_rejected(edit):
    assert errors("approval.v2.json", _bad(approval(), edit))


@pytest.mark.parametrize("edit", [
    lambda c: c["response"].update(access_token="x"),
    lambda c: c["request"]["body"].update(refresh_token="x"),
    lambda c: c["reread"].update(Authorization="Bearer x"),
    lambda c: c.update(client_secret="x"),
    lambda c: c.update(state="proposed"),
    lambda c: c.update(change_id="b-1-1"),
    lambda c: c["request"].update(service="CustomerService"),
    lambda c: c.pop("undo"),
    lambda c: c.update(k=0),
])
def test_bad_change_records_are_rejected(edit):
    assert errors("change.v1.json", _bad(change(), edit))


def test_v1_schemas_stay_for_reading_history():
    assert record_mod.validator("batch.v1.json") and record_mod.validator("approval.v1.json")
