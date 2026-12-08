"""mseo.ads.mutate: Ads changes through the Google Ads API (design §7), against a fake account that answers with the
recorded REST shapes under tests/recorded/google_ads. No network; synthetic customer and resource names only."""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path

import pytest

from mseo import google_api, workspace
from mseo.ads import mutate
from mseo.run import record as record_mod
from tests.fakes import FakeKeychain

REC = Path(__file__).parent / "recorded" / "google_ads"
CID = "1234567890"
BATCH = "20261130T150000Z-fx-ab12"
CRED = {"client_id": "cid", "client_secret": "cs", "refresh_token": "rt"}
CAMP = [f"customers/{CID}/campaigns/{n}" for n in (101, 102, 103)]
KW = f"customers/{CID}/adGroupCriteria/201~301"
AG = f"customers/{CID}/adGroups/201"
BUDGET = f"customers/{CID}/campaignBudgets/401"
APPROVALS = {n: {"by": "Operator", "at": "2026-11-30T15:02:00Z"} for n in range(1, 10)}


def recorded(name: str) -> dict:
    return json.loads((REC / name).read_text())


class FakeAccount:
    """googleAds:search and the four :mutate methods over an in-memory account. refuse: (mode, service) -> a
    predicate on an operation body; a refused operation is answered as Google does with partialFailure (the
    recorded partialFailureError, at its index). frozen: services whose apply answers ok but changes nothing."""

    def __init__(self):
        self.negatives: dict[str, dict] = {}  # criterion resource -> {campaign, text, match_type}
        self.status = {KW: "ENABLED", AG: "ENABLED"}
        self.budgets = {BUDGET: 10_000_000}
        self.campaigns = set(CAMP)
        self.refuse: dict[tuple[str, str], callable] = {}
        self.frozen: set[str] = set()
        self.request_error: set[str] = set()  # services whose mutate answers the recorded 400
        self.shared: set[str] = set()  # budgets that answer explicitlyShared true
        # (mode, service) -> a predicate: a refused operation is answered with a partialFailureError whose error
        # names no operation (no location), as Google may; the other operations of the call still apply
        self.unplaced: dict[tuple[str, str], callable] = {}
        # (mode, service) -> a queue of (http status, apply first?) answered before the normal answer: a 503 after
        # the change applied is an answer lost on the way back; a 401 without applying is a refused credential
        self.script: dict[tuple[str, str], list[tuple[int, bool]]] = {}
        self.calls: list[tuple[str, dict]] = []
        self._next = 900

    def mutates(self, validate_only=None):
        return [(u, p) for u, p in self.calls if u.endswith(":mutate")
                and (validate_only is None or bool(p.get("validateOnly")) == validate_only)]

    def __call__(self, method, url, headers, body, timeout):
        if url == google_api.TOKEN_URI:
            return 200, json.dumps({"access_token": "at", "expires_in": 3600}).encode()
        payload = json.loads(body)
        self.calls.append((url, payload))
        assert "Authorization" in headers and "refresh_token" not in json.dumps(payload)
        if url.endswith("googleAds:search"):
            return 200, json.dumps(self.search(payload["query"])).encode()
        collection = url.rsplit("/", 1)[1].split(":")[0]
        service = {v: k for k, v in mutate.SERVICES.items()}[collection]
        if service in self.request_error:
            return 400, json.dumps(recorded("mutate_request_error.json")).encode()
        assert payload["partialFailure"] is True
        mode = "validate" if payload.get("validateOnly") else "apply"
        queue = self.script.get((mode, service))
        if queue:
            status, apply_first = queue.pop(0)
            if apply_first:
                for op in payload["operations"]:
                    self.change(service, op, dry=mode == "validate")
            return status, json.dumps({"error": {"code": status, "message": f"recorded {status}"}}).encode()
        results, failure = [], None
        for i, op in enumerate(payload["operations"]):
            hidden = self.unplaced.get((mode, service))
            if hidden and hidden(op):
                results.append({})
                if failure is None:
                    failure = copy.deepcopy(recorded("mutate_partial_failure.json")["partialFailureError"])
                    failure["details"][0]["errors"] = []
                err = copy.deepcopy(recorded("mutate_partial_failure.json")["partialFailureError"]["details"][0]["errors"][0])
                err.pop("location", None)
                failure["details"][0]["errors"].append(err)
                continue
            pred = self.refuse.get((mode, service))
            if pred and pred(op):
                results.append({})
                if failure is None:
                    failure = copy.deepcopy(recorded("mutate_partial_failure.json")["partialFailureError"])
                    failure["details"][0]["errors"] = []
                err = copy.deepcopy(recorded("mutate_partial_failure.json")["partialFailureError"]["details"][0]["errors"][0])
                err["location"]["fieldPathElements"][0]["index"] = i
                failure["details"][0]["errors"].append(err)
                continue
            results.append(self.change(service, op, dry=mode == "validate"))
        if mode == "validate" and failure is None:
            return 200, json.dumps(recorded("mutate_validate_only_ok.json")).encode()
        out = {"results": results, **({"partialFailureError": failure} if failure else {})}
        return 200, json.dumps(out).encode()

    def change(self, service, op, *, dry):
        if dry:
            return {}
        frozen = service in self.frozen
        if "create" in op:
            self._next += 1
            camp = op["create"]["campaign"]
            rn = f"{camp.replace('/campaigns/', '/campaignCriteria/')}~{self._next}"
            if not frozen:
                self.negatives[rn] = {"campaign": camp, "text": op["create"]["keyword"]["text"],
                                      "match_type": op["create"]["keyword"]["matchType"]}
            tpl = recorded("mutate_campaign_criteria_ok.json")["results"][0]
            return {**tpl, "resourceName": rn}
        if "remove" in op:
            if not frozen:
                self.negatives.pop(op["remove"], None)
            return {"resourceName": op["remove"]}
        upd = op["update"]
        if not frozen:
            if "status" in upd:
                self.status[upd["resourceName"]] = upd["status"]
            if "amountMicros" in upd:
                self.budgets[upd["resourceName"]] = int(upd["amountMicros"])
        return {**recorded("mutate_update_ok.json")["results"][0], "resourceName": upd["resourceName"]}

    def search(self, query: str) -> dict:
        where = re.search(r"resource_name = '([^']+)'", query)
        rn = where.group(1) if where else None
        frm = query.split(" FROM ")[1].split()[0]
        rows = []
        if frm == "campaign" and rn in self.campaigns:
            rows = [{"campaign": {"resourceName": rn}}]
        elif frm == "campaign_criterion" and "campaign.resource_name" in query:
            rows = [{"campaignCriterion": {"resourceName": k, "keyword": {"text": v["text"], "matchType": v["match_type"]}}}
                    for k, v in self.negatives.items() if v["campaign"] == rn]
        elif frm == "campaign_criterion" and rn in self.negatives:
            v = self.negatives[rn]
            rows = [{"campaignCriterion": {"resourceName": rn, "negative": True,
                                           "keyword": {"text": v["text"], "matchType": v["match_type"]}}}]
        elif frm in ("ad_group_criterion", "ad_group") and rn in self.status:
            key = "adGroupCriterion" if frm == "ad_group_criterion" else "adGroup"
            rows = [{key: {"resourceName": rn, "status": self.status[rn]}}]
        elif frm == "campaign_budget" and rn in self.budgets:
            rows = [{"campaignBudget": {"resourceName": rn, "amountMicros": str(self.budgets[rn]),
                                        "explicitlyShared": rn in self.shared}}]
        return {"results": rows} if rows else {}


@pytest.fixture
def acct():
    return FakeAccount()


@pytest.fixture
def session(acct):
    return google_api.Session(CRED, transport=acct, sleep=lambda s: None)


@pytest.fixture
def ws(root):
    return workspace.open("fx", keychain=FakeKeychain())


def neg(n=1, campaigns=CAMP[:1], text="free estimate", match="exact", campaign=None):
    return {"n": n, "type": "negative_keyword", "status": "approved",
            "target": {"campaign": campaign or "Search", "text": text, "match_type": match,
                       "campaigns": [{"name": f"C{i}", "resource_name": rn} for i, rn in enumerate(campaigns)]},
            "before": {"cost": 12.0}, "after": {"negative": f"[{text}]"}}


def pause_kw(n=2):
    return {"n": n, "type": "pause_keyword", "status": "approved", "target": {"resource_name": KW},
            "before": {"status": "ENABLED", "clicks": 40}, "after": {"status": "PAUSED"}}


def pause_ag(n=3):
    return {"n": n, "type": "pause_ad_group", "status": "approved", "target": {"resource_name": AG},
            "before": {"status": "ENABLED"}, "after": {"status": "PAUSED"}}


def budget(n=4, before=10.0, after=12.0):
    return {"n": n, "type": "budget", "status": "approved", "target": {"campaign": "Search", "resource_name": BUDGET},
            "before": {"budget": before, "lost_is_budget": 0.3}, "after": {"budget": after}}


def run(session, ws, items, **kw):
    out = mutate.run_items(session, CID, ws, {"batch_id": BATCH}, items, APPROVALS, **kw)
    return {r["n"]: r for r in out}


def changes(ws):
    folder = ws.path("data", "changes")
    return sorted(p.stem for p in folder.glob("*.json")) if folder.is_dir() else []


# ---------------------------------------------------------------- build

def test_build_makes_the_rest_operation_of_each_type():
    [n] = mutate.build(neg())
    assert (n.service, n.kind, n.resource_name) == ("CampaignCriterionService", "create", CAMP[0])
    assert n.body == {"create": {"campaign": CAMP[0], "negative": True,
                                 "keyword": {"text": "free estimate", "matchType": "EXACT"}}}
    [k] = mutate.build(pause_kw())
    assert (k.service, k.update_mask) == ("AdGroupCriterionService", "status")
    assert k.body == {"update": {"resourceName": KW, "status": "PAUSED"}, "updateMask": "status"}
    [a] = mutate.build(pause_ag())
    assert a.service == "AdGroupService" and a.body["update"] == {"resourceName": AG, "status": "PAUSED"}
    [b] = mutate.build(budget(after=12.34))
    assert b.service == "CampaignBudgetService" and b.update_mask == "amountMicros"
    assert b.body == {"update": {"resourceName": BUDGET, "amountMicros": "12340000"}, "updateMask": "amountMicros"}


def test_star_negatives_build_one_operation_per_campaign_each_with_its_own_change_id():
    ops = mutate.build(neg(n=7, campaigns=CAMP, campaign="*"), batch_id=BATCH)
    assert [o.resource_name for o in ops] == CAMP
    assert [o.change_id for o in ops] == [f"{BATCH}-7-1", f"{BATCH}-7-2", f"{BATCH}-7-3"]


def test_a_negative_without_campaign_resource_names_is_refused():
    item = neg()
    item["target"]["campaigns"] = ["Search"]  # a v1 batch's list of names
    with pytest.raises(mutate.MutateError, match="resource names"):
        mutate.build(item)


def test_a_resource_of_another_customer_is_refused_before_any_query(session, acct):
    with pytest.raises(mutate.MutateError, match="belongs to customer"):
        mutate.read(session, CID, "customers/9999999999/adGroups/1")
    with pytest.raises(mutate.MutateError, match="not a Google Ads resource name"):
        mutate.read(session, CID, f"customers/{CID}/adGroups/1' OR 1=1 --")
    assert acct.calls == []


# ---------------------------------------------------------------- drift

def test_the_drift_check_of_each_type(session, acct):
    item = neg()
    state = mutate.read(session, CID, CAMP[0])
    assert not mutate.drifted(item, item["target"]["campaigns"][0], state)
    acct.negatives[f"{CAMP[0].replace('campaigns', 'campaignCriteria')}~1"] = {
        "campaign": CAMP[0], "text": "Free Estimate", "match_type": "EXACT"}
    assert mutate.drifted(item, item["target"]["campaigns"][0], mutate.read(session, CID, CAMP[0]))
    assert not mutate.drifted(neg(match="phrase"), {}, mutate.read(session, CID, CAMP[0]))  # another match type

    for item, rn in ((pause_kw(), KW), (pause_ag(), AG)):
        assert not mutate.drifted(item, item["target"], mutate.read(session, CID, rn))
        acct.status[rn] = "PAUSED"
        assert mutate.drifted(item, item["target"], mutate.read(session, CID, rn))

    b = budget()
    assert not mutate.drifted(b, b["target"], mutate.read(session, CID, BUDGET))
    acct.budgets[BUDGET] = 11_000_000
    assert mutate.drifted(b, b["target"], mutate.read(session, CID, BUDGET))

    gone = mutate.read(session, CID, f"customers/{CID}/adGroups/999")
    assert gone == {"resource_name": f"customers/{CID}/adGroups/999", "exists": False}
    assert mutate.drifted(pause_ag(), {}, gone)


def test_a_drifted_item_sends_nothing(session, acct, ws):
    acct.status[KW] = "PAUSED"
    out = run(session, ws, [pause_kw()])
    assert out[2]["state"] == "drifted" and KW in out[2]["detail"]
    assert acct.mutates() == [] and changes(ws) == []


# ---------------------------------------------------------------- the five steps

def test_every_type_applies_with_a_change_record_per_operation(session, acct, ws):
    out = run(session, ws, [neg(n=1, campaigns=CAMP, campaign="*"), pause_kw(), pause_ag(), budget()])
    assert {n: r["state"] for n, r in out.items()} == {1: "applied", 2: "applied", 3: "applied", 4: "applied"}
    assert (acct.status[KW], acct.status[AG], acct.budgets[BUDGET]) == ("PAUSED", "PAUSED", 12_000_000)
    assert sorted(v["campaign"] for v in acct.negatives.values()) == CAMP
    assert changes(ws) == sorted([f"{BATCH}-1-1", f"{BATCH}-1-2", f"{BATCH}-1-3", f"{BATCH}-2-1", f"{BATCH}-3-1",
                                  f"{BATCH}-4-1"])
    assert out[1]["change_ids"] == [f"{BATCH}-1-1", f"{BATCH}-1-2", f"{BATCH}-1-3"]
    # one validate and one apply mutate per service, both with partialFailure
    assert len(acct.mutates(validate_only=True)) == 4 and len(acct.mutates(validate_only=False)) == 4
    rec = mutate.load_change(ws, f"{BATCH}-4-1")
    assert (rec["state"], rec["approved_by"], rec["n"], rec["k"]) == ("applied", "Operator", 4, 1)
    assert rec["reread"]["amount_micros"] == 12_000_000
    assert rec["undo"]["body"] == {"update": {"resourceName": BUDGET, "amountMicros": "10000000"},
                                   "updateMask": "amountMicros"}
    text = json.dumps([mutate.load_change(ws, c) for c in changes(ws)])
    assert "refresh_token" not in text and '"rt"' not in text and "Bearer" not in text


def test_a_validate_only_refusal_makes_the_item_invalid_and_sends_none_of_its_operations(session, acct, ws):
    acct.refuse[("validate", "CampaignCriterionService")] = lambda op: op["create"]["campaign"] == CAMP[1]
    out = run(session, ws, [neg(n=1, campaigns=CAMP, campaign="*"), neg(n=2, campaigns=CAMP[:1], text="jobs")])
    assert out[1]["state"] == "invalid" and "keyword text is too long" in out[1]["detail"]
    assert f"{BATCH}-1-2" in out[1]["detail"]
    assert out[2]["state"] == "applied"
    [(_, sent)] = acct.mutates(validate_only=False)
    assert [o["create"]["keyword"]["text"] for o in sent["operations"]] == ["jobs"]
    assert changes(ws) == [f"{BATCH}-2-1"]


def test_a_request_error_on_validate_refuses_every_operation_of_that_service(session, acct, ws):
    acct.request_error.add("AdGroupService")
    out = run(session, ws, [pause_ag(), pause_kw()])
    assert out[3]["state"] == "failed" and "invalid argument" in out[3]["detail"]
    assert out[2]["state"] == "applied" and acct.status[AG] == "ENABLED"


def test_a_partial_failure_on_apply_fails_the_item_and_keeps_the_applied_records(session, acct, ws):
    acct.refuse[("apply", "CampaignCriterionService")] = lambda op: op["create"]["campaign"] == CAMP[2]
    out = run(session, ws, [neg(n=1, campaigns=CAMP, campaign="*")])
    assert out[1]["state"] == "failed" and f"{BATCH}-1-3" in out[1]["detail"]
    assert out[1]["change_ids"] == [f"{BATCH}-1-1", f"{BATCH}-1-2"]
    assert changes(ws) == [f"{BATCH}-1-1", f"{BATCH}-1-2"]
    assert sorted(v["campaign"] for v in acct.negatives.values()) == CAMP[:2]


def test_a_reread_mismatch_ends_unconfirmed(session, acct, ws):
    acct.frozen.add("CampaignBudgetService")  # Google answers ok, the budget does not move
    out = run(session, ws, [budget()])
    assert out[4]["state"] == "unconfirmed" and "re-read" in out[4]["detail"]
    rec = mutate.load_change(ws, f"{BATCH}-4-1")
    assert rec["state"] == "unconfirmed" and rec["reread"]["amount_micros"] == 10_000_000


def test_a_dry_run_validates_and_writes_nothing(session, acct, ws):
    out = run(session, ws, [pause_kw(), budget()], dry_run=True)
    assert {r["state"] for r in out.values()} == {"approved"} and all("dry run" in r["detail"] for r in out.values())
    assert acct.mutates(validate_only=False) == [] and len(acct.mutates(validate_only=True)) == 2
    assert changes(ws) == [] and acct.status[KW] == "ENABLED"


def test_items_without_an_approval_are_refused_before_anything_is_read(session, acct, ws):
    with pytest.raises(mutate.MutateError, match="no approval"):
        mutate.run_items(session, CID, ws, {"batch_id": BATCH}, [pause_kw()], {})
    assert acct.calls == []


# ---------------------------------------------------------------- undo

def test_undo_for_each_kind():
    [create] = mutate.build(neg(), batch_id=BATCH)
    crit = f"customers/{CID}/campaignCriteria/101~5"
    assert mutate.undo_for(create, {}, {"resourceName": crit}).body == {"remove": crit}
    [kw] = mutate.build(pause_kw())
    assert mutate.undo_for(kw, {"status": "ENABLED"}, {}).body["update"] == {"resourceName": KW, "status": "ENABLED"}
    [b] = mutate.build(budget())
    assert mutate.undo_for(b, {"amount_micros": 10_000_000}, {}).body["update"]["amountMicros"] == "10000000"
    with pytest.raises(mutate.MutateError):
        mutate.undo_for(create, {}, {})


def _undo_item(rec, n=1):
    return {"n": n, "type": "undo", "status": "approved",
            "target": {"resource_name": rec["undo"]["resource_name"], "change_id": rec["change_id"]},
            "before": {"reread": rec["reread"]}, "after": {"undo": rec["undo"]}}


def test_an_undo_item_puts_the_change_back_and_checks_its_drift(session, acct, ws):
    run(session, ws, [neg(n=1), pause_kw()])
    neg_rec, kw_rec = mutate.load_change(ws, f"{BATCH}-1-1"), mutate.load_change(ws, f"{BATCH}-2-1")
    undo_batch = "20261201T090000Z-fx-cd34"
    out = {r["n"]: r for r in mutate.run_items(session, CID, ws, {"batch_id": undo_batch},
                                               [_undo_item(neg_rec, 1), _undo_item(kw_rec, 2)], APPROVALS)}
    assert out[1]["state"] == out[2]["state"] == "applied"
    assert acct.negatives == {} and acct.status[KW] == "ENABLED"
    assert mutate.load_change(ws, f"{undo_batch}-1-1")["undo"] is None  # an undo of an undo is a new proposal
    # the keyword moved since the change: its undo is drifted
    acct.status[KW] = "PAUSED"
    run(session, ws, [pause_ag()])
    acct.status[AG] = "ENABLED"
    ag_rec = mutate.load_change(ws, f"{BATCH}-3-1")
    out = {r["n"]: r for r in mutate.run_items(session, CID, ws, {"batch_id": "20261202T090000Z-fx-ef56"},
                                               [_undo_item(ag_rec, 1)], APPROVALS)}
    assert out[1]["state"] == "drifted"


# ---------------------------------------------------------------- change records

def _record(**over):
    op = mutate.build(pause_kw(), batch_id=BATCH)[0]
    rec = {"change_id": op.change_id, "batch_id": BATCH, "n": 2, "k": 1, "approved_by": "Operator",
           "approved_at": "2026-11-30T15:02:00Z", "applied_at": "2026-11-30T15:10:00Z", "request": op.to_dict(),
           "response": {"resourceName": KW}, "reread": {"resource_name": KW, "exists": True, "status": "PAUSED"},
           "state": "applied", "undo": mutate.undo_for(op, {"status": "ENABLED"}, {}).to_dict()}
    rec.update(over)
    return rec


def test_write_change_writes_once_under_data_changes(ws):
    path = mutate.write_change(ws, _record())
    assert path == ws.path("data", "changes", f"{BATCH}-2-1.json")
    assert json.loads(path.read_text())["schema_version"] == "mseo.change/1"
    with pytest.raises(mutate.MutateError, match="written once"):
        mutate.write_change(ws, _record())


def test_write_change_refuses_a_credential_field_and_a_bad_record(ws):
    with pytest.raises(mutate.MutateError, match="credential"):
        mutate.write_change(ws, _record(response={"resourceName": KW, "access_token": "x"}))
    with pytest.raises(record_mod.RecordInvalid):
        mutate.write_change(ws, _record(state="exploded"))
    with pytest.raises(record_mod.RecordInvalid):
        mutate.write_change(ws, _record(change_id="../../evil"))
    with pytest.raises(mutate.MutateError, match="change id"):
        mutate.change_path(ws, "../../evil")
    assert not ws.path("data", "changes").exists() or not list(ws.path("data", "changes").iterdir())


# ---------------------------------------------------------------- budget ceiling (pentest 2026-11-26 N2)

@pytest.mark.parametrize("amount", [1e300, float("inf"), float("nan"), 0, -5.0, 0.001, "1e300", True,
                                    100_000.01])
def test_an_unbounded_budget_is_invalid_and_sends_nothing(session, acct, ws, amount):
    with pytest.raises(mutate.MutateError, match="budget"):
        mutate.build(budget(after=amount))
    out = run(session, ws, [budget(after=amount)])
    assert out[4]["state"] == "invalid" and "budget" in out[4]["detail"]
    assert acct.mutates() == [] and acct.budgets[BUDGET] == 10_000_000 and changes(ws) == []


@pytest.mark.parametrize("amount", [1e300, float("inf"), 0])
def test_an_unbounded_before_budget_is_invalid_in_the_drift_check(session, acct, ws, amount):
    b = budget(before=amount)
    with pytest.raises(mutate.MutateError, match="budget"):
        mutate.drifted(b, b["target"], mutate.read(session, CID, BUDGET))
    out = run(session, ws, [b])
    assert out[4]["state"] == "invalid" and acct.mutates() == []


def test_a_normal_budget_up_to_the_ceiling_still_applies(session, acct, ws):
    assert mutate.MAX_DAILY_BUDGET == 100_000
    acct.budgets[BUDGET] = 90_000 * mutate.MICROS
    out = run(session, ws, [budget(before=90_000, after=mutate.MAX_DAILY_BUDGET)])
    assert out[4]["state"] == "applied"
    assert acct.budgets[BUDGET] == mutate.MAX_DAILY_BUDGET * mutate.MICROS



@pytest.mark.parametrize("index", [5, -1])
def test_an_error_that_names_no_operation_of_the_request_refuses_them_all(index):
    err = {"details": [{"errors": [{"message": "no", "location": {"fieldPathElements": [
        {"fieldName": "operations", "index": index}]}}]}]}
    assert mutate._errors_by_index(err, 1) == {0: "no"} and mutate._partial_errors(err, 1) == ({}, "no")
