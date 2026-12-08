"""conversion_setting: the batch item that repairs conversion tracking through ConversionActionService (primary for
goal, counting type, call length), from build and drift check through apply, re-read and undo. Synthetic names only."""

from __future__ import annotations

import json

import pytest

from mseo.ads import mutate
from tests.test_mutate import APPROVALS, BATCH, CID, FakeAccount, changes, run  # noqa: F401  (fixtures below)
from tests.test_mutate import acct as _acct_unused  # noqa: F401
from tests.test_mutate import session, ws  # noqa: F401  (pytest fixtures)

CA = f"customers/{CID}/conversionActions/501"
CALLS = f"customers/{CID}/conversionActions/502"


class ConvAccount(FakeAccount):
    """FakeAccount plus conversion actions: resource -> {status, primary, counting_type, call_seconds}."""

    def __init__(self):
        super().__init__()
        self.conv = {CA: {"status": "ENABLED", "primary": True, "counting_type": "MANY_PER_CLICK", "call_seconds": None},
                     CALLS: {"status": "ENABLED", "primary": True, "counting_type": "MANY_PER_CLICK",
                             "call_seconds": 0}}

    def change(self, service, op, *, dry):
        if service != "ConversionActionService":
            return super().change(service, op, dry=dry)
        if dry:
            return {}
        upd = op["update"]
        if service not in self.frozen:
            row = self.conv[upd["resourceName"]]
            if "primaryForGoal" in upd:
                row["primary"] = upd["primaryForGoal"]
            if "countingType" in upd:
                row["counting_type"] = upd["countingType"]
            if "phoneCallDurationSeconds" in upd:
                row["call_seconds"] = int(upd["phoneCallDurationSeconds"])
        return {"resourceName": upd["resourceName"]}

    def search(self, query):
        if " FROM conversion_action " in f"{query} ":
            rn = query.split("resource_name = '")[1].split("'")[0]
            row = self.conv.get(rn)
            if not row:
                return {}
            out = {"resourceName": rn, "status": row["status"], "primaryForGoal": row["primary"],
                   "countingType": row["counting_type"]}
            if row["call_seconds"] is not None:
                out["phoneCallDurationSeconds"] = str(row["call_seconds"])
            return {"results": [{"conversionAction": out}]}
        return super().search(query)


@pytest.fixture
def acct():
    return ConvAccount()


def conv(n=5, rn=CA, before=None, after=None):
    return {"n": n, "type": "conversion_setting", "status": "approved",
            "target": {"name": "GA4 phone_call_click", "resource_name": rn},
            "before": before if before is not None else {"primary": True},
            "after": after if after is not None else {"primary": False}}


# ---------------------------------------------------------------- build

def test_build_sends_one_conversion_action_update_with_only_the_changed_fields():
    [op] = mutate.build(conv())
    assert (op.service, op.kind, op.resource_name, op.update_mask) == ("ConversionActionService", "update", CA,
                                                                       "primaryForGoal")
    assert op.body == {"update": {"resourceName": CA, "primaryForGoal": False}, "updateMask": "primaryForGoal"}
    [op] = mutate.build(conv(rn=CALLS, before={"counting_type": "MANY_PER_CLICK", "call_seconds": 0},
                             after={"call_seconds": 60, "counting_type": "ONE_PER_CLICK"}))
    assert op.update_mask == "countingType,phoneCallDurationSeconds"  # fixed order, whatever the item's order
    assert op.body["update"] == {"resourceName": CALLS, "countingType": "ONE_PER_CLICK", "phoneCallDurationSeconds": "60"}


@pytest.mark.parametrize("after", [{}, {"status": "REMOVED"}, {"primary": "no"}, {"counting_type": "EVERY"},
                                   {"call_seconds": 10001}, {"call_seconds": -1}, {"call_seconds": True},
                                   {"call_seconds": 60.5}])
def test_an_after_state_mseo_does_not_send_is_refused(after):
    with pytest.raises(mutate.MutateError):
        mutate.build(conv(after=after, before={"primary": True, "counting_type": "ONE_PER_CLICK", "call_seconds": 0,
                                               "status": "ENABLED"}))


def test_a_field_without_its_before_value_is_refused():
    with pytest.raises(mutate.MutateError, match="before"):
        mutate.build(conv(before={}, after={"primary": False}))


def test_a_conversion_action_of_another_customer_is_refused(session, acct):
    with pytest.raises(mutate.MutateError, match="belongs to customer"):
        mutate.read(session, CID, "customers/9999999999/conversionActions/1")
    assert acct.calls == []


# ---------------------------------------------------------------- drift, apply, re-read

def test_read_and_drift(session, acct):
    state = mutate.read(session, CID, CA)
    assert state == {"resource_name": CA, "exists": True, "status": "ENABLED", "primary": True,
                     "counting_type": "MANY_PER_CLICK", "call_seconds": None}
    item = conv()
    assert not mutate.drifted(item, item["target"], state)
    acct.conv[CA]["primary"] = False  # someone made it secondary already
    assert mutate.drifted(item, item["target"], mutate.read(session, CID, CA))
    acct.conv[CA].update(primary=True, status="HIDDEN")
    assert mutate.drifted(item, item["target"], mutate.read(session, CID, CA))
    assert mutate.drifted(item, item["target"], mutate.read(session, CID, f"customers/{CID}/conversionActions/999"))


def test_apply_changes_the_action_writes_a_change_record_and_an_undo(session, acct, ws):
    item = conv(n=6, rn=CALLS, before={"counting_type": "MANY_PER_CLICK", "call_seconds": 0},
                after={"counting_type": "ONE_PER_CLICK", "call_seconds": 60})
    out = run(session, ws, [conv(), item])
    assert out[5]["state"] == out[6]["state"] == "applied", out
    assert acct.conv[CA]["primary"] is False
    assert (acct.conv[CALLS]["counting_type"], acct.conv[CALLS]["call_seconds"]) == ("ONE_PER_CLICK", 60)
    rec = mutate.load_change(ws, f"{BATCH}-6-1")
    assert rec["undo"]["body"] == {"update": {"resourceName": CALLS, "countingType": "MANY_PER_CLICK",
                                              "phoneCallDurationSeconds": "0"},
                                   "updateMask": "countingType,phoneCallDurationSeconds"}
    assert changes(ws) == [f"{BATCH}-5-1", f"{BATCH}-6-1"]


def test_a_reread_mismatch_ends_unconfirmed(session, acct, ws):
    acct.frozen.add("ConversionActionService")
    out = run(session, ws, [conv()])
    assert out[5]["state"] == "unconfirmed"


def test_an_undo_puts_the_action_back(session, acct, ws):
    run(session, ws, [conv()])
    rec = mutate.load_change(ws, f"{BATCH}-5-1")
    undo = {"n": 1, "type": "undo", "status": "approved",
            "target": {"resource_name": CA, "change_id": rec["change_id"]},
            "before": {"reread": rec["reread"]}, "after": {"undo": rec["undo"]}}
    out = {r["n"]: r for r in mutate.run_items(session, CID, ws, {"batch_id": "20261201T090000Z-fx-cd34"}, [undo],
                                               APPROVALS)}
    assert out[1]["state"] == "applied" and acct.conv[CA]["primary"] is True


def test_an_undo_that_sets_a_field_mseo_never_changes_is_refused():
    bad = {"service": "ConversionActionService", "kind": "update", "resource_name": CA,
           "body": {"update": {"resourceName": CA, "status": "REMOVED"}, "updateMask": "status"},
           "update_mask": "status", "change_id": None}
    item = {"n": 1, "type": "undo", "target": {"resource_name": CA, "change_id": "x"}, "after": {"undo": bad}}
    with pytest.raises(mutate.MutateError):
        mutate.build(item, customer=CID)


# ---------------------------------------------------------------- propose: repairs from the tracking gate

GA4_CALL, AD_CALL, SMART_TAP, SMART_CALLS, FORM = (f"customers/{CID}/conversionActions/{n}" for n in range(601, 606))
REAL_SHAPE = [  # the shape a real account had in November 2026, with synthetic names
    {"name": "Site phone_call_click", "type": "GOOGLE_ANALYTICS_4_CUSTOM", "category": "PHONE_CALL_LEAD",
     "status": "ENABLED", "primary": "true", "counting_type": "MANY_PER_CLICK", "origin": "WEBSITE",
     "in_conversions": "true", "resource_name": GA4_CALL, "call_seconds": ""},
    {"name": "Calls from ads", "type": "AD_CALL", "category": "PHONE_CALL_LEAD", "status": "ENABLED", "primary": "true",
     "counting_type": "MANY_PER_CLICK", "origin": "CALL_FROM_ADS", "in_conversions": "true", "resource_name": AD_CALL,
     "call_seconds": "0"},
    {"name": "Smart campaign ad clicks to call", "type": "SMART_CAMPAIGN_AD_CLICKS_TO_CALL", "category": "CONTACT",
     "status": "ENABLED", "primary": "true", "counting_type": "MANY_PER_CLICK", "origin": "CALL_FROM_ADS",
     "in_conversions": "true", "resource_name": SMART_TAP, "call_seconds": ""},
    {"name": "Calls from Smart Campaign Ads", "type": "SMART_CAMPAIGN_TRACKED_CALLS", "category": "PHONE_CALL_LEAD",
     "status": "ENABLED", "primary": "true", "counting_type": "ONE_PER_CLICK", "origin": "CALL_FROM_ADS",
     "in_conversions": "true", "resource_name": SMART_CALLS, "call_seconds": "60"},
    {"name": "Website form", "type": "WEBPAGE", "category": "SUBMIT_LEAD_FORM", "status": "ENABLED", "primary": "true",
     "counting_type": "ONE_PER_CLICK", "origin": "WEBSITE", "in_conversions": "true", "resource_name": FORM,
     "call_seconds": ""},
]


def _with_actions(ws, rows):
    from tests.test_ads_actions import RUNS, _extra, rewrite_table
    rewrite_table(ws, RUNS[ws.slug], "conversion_actions", rows, _extra("conversion_actions"))


@pytest.fixture
def api_ws(root):
    from tests.test_ads_actions import api_workspace
    return api_workspace(root)


def _conv_items(b):
    return {i["target"]["resource_name"]: i for i in b["items"] if i["type"] == "conversion_setting"}


def test_a_failing_gate_proposes_a_repair_batch_of_conversion_settings_only(api_ws):
    from mseo.ads import batch as batch_mod
    from mseo.run import record
    from tests.test_ads_actions import NOW, W
    _with_actions(api_ws, REAL_SHAPE)
    b = batch_mod.propose(api_ws, W, now=NOW)
    record.check_schema("batch.v2.json", json.loads(api_ws.path("data", "batches", f"{b['batch_id']}.json").read_text()))
    assert b["tracking_repair"] is True and "tracking_overridden" not in b
    assert {i["type"] for i in b["items"]} == {"conversion_setting"}  # nothing else until the tracking is fixed
    by_rn = _conv_items(b)
    assert by_rn[GA4_CALL]["before"] == {"primary": True} and by_rn[GA4_CALL]["after"] == {"primary": False}
    assert by_rn[SMART_TAP]["after"] == {"primary": False}  # a tap on the call button, counted again as the call
    assert by_rn[AD_CALL]["before"] == {"counting_type": "MANY_PER_CLICK", "call_seconds": 0}
    assert by_rn[AD_CALL]["after"] == {"counting_type": "ONE_PER_CLICK", "call_seconds": 60}
    assert SMART_CALLS not in by_rn and FORM not in by_rn  # already right
    assert all(i["appliable"] and i["evidence"] and i["target"]["name"] for i in by_rn.values())


def test_with_the_override_the_repairs_come_first_and_the_rest_follows(api_ws):
    from mseo.ads import batch as batch_mod
    from tests.test_ads_actions import NOW, W
    _with_actions(api_ws, REAL_SHAPE)
    b = batch_mod.propose(api_ws, W, now=NOW, ignore_tracking=True)
    kinds = [i["type"] for i in b["items"]]
    assert b["tracking_overridden"] is True and "tracking_repair" not in b
    assert kinds[:3] == ["conversion_setting"] * 3 and len(set(kinds)) > 1


def test_rows_without_resource_names_still_refuse(api_ws):
    from mseo.ads import batch as batch_mod
    from tests.test_ads_actions import NOW, W
    _with_actions(api_ws, [{**r, "resource_name": ""} for r in REAL_SHAPE])
    with pytest.raises(batch_mod.BatchError, match="tracking gate"):
        batch_mod.propose(api_ws, W, now=NOW)


def test_an_unknown_call_length_is_left_alone(api_ws):
    from mseo.ads import batch as batch_mod
    from tests.test_ads_actions import NOW, W
    rows = [dict(r) for r in REAL_SHAPE]
    rows[1]["call_seconds"] = ""
    _with_actions(api_ws, rows)
    item = _conv_items(batch_mod.propose(api_ws, W, now=NOW))[AD_CALL]
    assert item["after"] == {"counting_type": "ONE_PER_CLICK"}


def test_the_preview_shows_the_conversion_fields_apply_sends(api_ws):
    from mseo.ads import batch as batch_mod
    from tests.test_ads_actions import NOW, W
    _with_actions(api_ws, REAL_SHAPE)
    b = batch_mod.propose(api_ws, W, now=NOW)
    item = _conv_items(b)[AD_CALL]
    [sends, body, label] = batch_mod.item_block(item, CID)
    assert sends == (f"sends ConversionActionService update {AD_CALL}: counting type ONE_PER_CLICK, "
                     "call length 60 seconds")
    assert '"phoneCallDurationSeconds": "60"' in body and "Calls from ads" in label


def test_a_repair_batch_round_trips_through_approve_and_apply(root, api_ws):
    from mseo.ads import batch as batch_mod
    from tests.test_ads_actions import LATER, NOW, W, approve, sealed, session_for
    _with_actions(api_ws, REAL_SHAPE)
    b = batch_mod.propose(api_ws, W, now=NOW)
    approve(api_ws, b["batch_id"], [i["n"] for i in b["items"]])
    acct = ConvAccount()
    acct.conv = {GA4_CALL: {"status": "ENABLED", "primary": True, "counting_type": "MANY_PER_CLICK", "call_seconds": None},
                 AD_CALL: {"status": "ENABLED", "primary": True, "counting_type": "MANY_PER_CLICK", "call_seconds": 0},
                 SMART_TAP: {"status": "ENABLED", "primary": True, "counting_type": "MANY_PER_CLICK",
                             "call_seconds": None}}
    out = batch_mod.apply(sealed(root), b["batch_id"], now=LATER, session=session_for(acct))
    assert {r["state"] for r in out["items"]} == {"applied"} and len(out["items"]) == 3
    assert acct.conv[GA4_CALL]["primary"] is False and acct.conv[SMART_TAP]["primary"] is False
    assert (acct.conv[AD_CALL]["counting_type"], acct.conv[AD_CALL]["call_seconds"]) == ("ONE_PER_CLICK", 60)


def test_the_monthly_report_words_a_conversion_setting():
    from mseo import report, week_report
    item = conv(rn=CALLS, before={"counting_type": "MANY_PER_CLICK", "call_seconds": 0},
                after={"counting_type": "ONE_PER_CLICK", "call_seconds": 60})
    item["target"]["name"] = "Calls from ads"
    assert report.item_words(item) == ("Changed how 'Calls from ads' counts leads: one lead per click, calls of at "
                                       "least 60 seconds")
    assert report.item_words(conv(), plan=True) == ("Change how 'GA4 phone_call_click' counts leads: secondary, no "
                                                   "longer counted as a lead")
    assert "conversion_setting" in week_report.API_TYPES


def test_every_worded_change_type_has_a_customer_sentence():
    """A type added to the wording must not stop the customer report, whatever its item holds."""
    from mseo import report
    from mseo.delivery import customer
    assert set(report.ITEM_WORDS) == set(report.PLAN_WORDS)
    for kind in report.ITEM_WORDS:
        assert customer.item_sentence({"type": kind}).startswith("We ")


# ---------------------------------------------------------------- review findings (2026-12-05)

def test_an_unknown_before_call_length_is_refused():
    with pytest.raises(mutate.MutateError, match="call_seconds"):
        mutate.build(conv(rn=CALLS, before={"call_seconds": None}, after={"call_seconds": 60}))


def test_an_undo_that_changes_nothing_is_refused():
    empty = {"service": "ConversionActionService", "kind": "update", "resource_name": CA,
             "body": {"update": {"resourceName": CA}, "updateMask": ""}, "update_mask": "", "change_id": None}
    item = {"n": 1, "type": "undo", "target": {"resource_name": CA, "change_id": "x"}, "after": {"undo": empty}}
    with pytest.raises(mutate.MutateError):
        mutate.build(item, customer=CID)


def test_a_ga4_import_that_is_the_only_lead_action_of_its_kind_stays_primary():
    from mseo.ads import tracking
    cfg = {"ga4_import": True, "primary_actions": []}
    forms = [{"name": "GA4 form", "type": "GOOGLE_ANALYTICS_4_CUSTOM", "category": "SUBMIT_LEAD_FORM",
              "status": "ENABLED", "primary": "true", "counting_type": "ONE_PER_CLICK", "in_conversions": "true",
              "resource_name": FORM}]
    assert tracking.repairs(forms, cfg) == []
    named = [dict(r) for r in REAL_SHAPE]
    assert {r["resource_name"] for r in tracking.repairs(named, {**cfg, "primary_actions": ["Site phone_call_click"]})
            } == {AD_CALL, SMART_TAP}


def test_a_gate_that_fails_only_on_what_mseo_cannot_repair_still_refuses(api_ws):
    from mseo.ads import batch as batch_mod
    from tests.test_ads_actions import NOW, W
    rows = [dict(r) for r in REAL_SHAPE if r["resource_name"] in (AD_CALL, FORM)]
    rows.append({"name": "GA4 form", "type": "GOOGLE_ANALYTICS_4_CUSTOM", "category": "SUBMIT_LEAD_FORM",
                 "status": "ENABLED", "primary": "true", "counting_type": "ONE_PER_CLICK", "origin": "WEBSITE",
                 "in_conversions": "true", "resource_name": f"customers/{CID}/conversionActions/699",
                 "call_seconds": ""})
    _with_actions(api_ws, rows)  # GA4 form beside an Ads form: repairable; drop the Ads form and it is not
    assert batch_mod.propose(api_ws, W, now=NOW)["tracking_repair"] is True
    _with_actions(api_ws, [r for r in rows if r["resource_name"] != FORM])
    with pytest.raises(batch_mod.BatchError, match="ga4_imports_secondary"):
        batch_mod.propose(api_ws, W, now=NOW)  # only the call hygiene item could be built: not a repair of the gate


def test_a_repair_batch_names_the_failed_checks(api_ws):
    from mseo.ads import batch as batch_mod
    from tests.test_ads_actions import NOW, W
    _with_actions(api_ws, REAL_SHAPE)
    b = batch_mod.propose(api_ws, W, now=NOW)
    assert "ga4_imports_secondary" in b["tracking_failed"]
