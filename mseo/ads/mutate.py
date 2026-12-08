"""Ads changes applied through the Google Ads API (design §7): read, drift check, build, validate, apply, re-read.

Five change types plus `undo`, each with one service and one drift check:

    negative_keyword  CampaignCriterionService create, one operation per entry of target.campaigns[]
                      drifted when the campaign already has a negative with the same text and match type
    pause_keyword     AdGroupCriterionService update status=PAUSED      drifted unless status == ENABLED
    pause_ad_group    AdGroupService update status=PAUSED                drifted unless status == ENABLED
    budget            CampaignBudgetService update amount_micros         drifted unless amount_micros ==
                                                                          round(before.budget * 1_000_000), and
                                                                          always when the budget is explicitly shared
    conversion_setting ConversionActionService update primaryForGoal,   drifted unless the action is ENABLED and
                      countingType, phoneCallDurationSeconds (only the   each changed field still reads its
                      fields the item's after sets)                      `before` value
    undo              the stored undo operation of one change            drifted unless a fresh read of the target
                                                                          equals the after-state mseo stored when it
                                                                          applied the change; invalid unless the
                                                                          operation is an inverse mseo builds
                                                                          (UNDO_SHAPES) of the target itself AND
                                                                          equals the undo mseo stored for that change

`run_items` is the five apply steps over a batch's approved items: (1) read each target and check drift, (2) build
the operations (change_id `<batch_id>-<n>-<k>`, k counting the item's operations from 1), (3) send them per service
with validateOnly and partialFailure (an item with any refused operation ends `invalid` and none of its operations
is sent), (4) send the rest per service with partialFailure (an item with any refused operation ends `failed`; its
operations that applied keep their change records), (5) re-read each applied target (`unconfirmed` on a mismatch,
else `applied`). A dry run stops after step 3 and writes nothing. The change records hold the request, the response,
the re-read and the undo operation, never a credential.

After the send nothing is lost: each operation the answer says applied gets its change record from that answer
before any re-read (state `unconfirmed`, PENDING), and the re-read completes it. A failure after the send (a record
that cannot be written, a re-read that fails) ends the item `unconfirmed` with the reason; it never raises. A real
mutate is sent once (google_api retry=False): an answer lost on the way back (5xx, timeout, network) ends its items
`unconfirmed`, and a re-read says whether the change is in the account (a change record is written when it is). An
auth failure on one service group fails that group's items only. Reads, searches and validate_only keep retries.
A partialFailureError that names no operation says nothing about which operations applied: on a real send every
operation of that call is treated like a lost answer and re-read.

Undo bindings (re-audit 2026-11-26 Medium 3): the change records are agent-writable, so every change record written
here also stores its undo operation and, once re-read, the after-state outside the workspace
(batch.write_binding, beside the approval record). An undo item is applied only when its operation equals that
stored undo; its drift reference is the stored after-state, never the item's own `reread`. A change with no stored
undo (one applied before the binding existed) is not undone through mseo.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import math
import re
import unicodedata
from dataclasses import dataclass

from mseo.adapters import google_ads_api as ads
from mseo.fsutil import write_json_atomic
from mseo.run import record as record_mod
from mseo import fsutil

CHANGE_SCHEMA = "mseo.change/1"
CHANGE_FILE = "change.v1.json"
APPLY_TYPES = ("negative_keyword", "pause_keyword", "pause_ad_group", "budget", "conversion_setting", "undo")
SERVICES = {  # service -> the REST collection of its customers/{id}/<collection>:mutate method
    "CampaignCriterionService": "campaignCriteria",
    "AdGroupCriterionService": "adGroupCriteria",
    "AdGroupService": "adGroups",
    "CampaignBudgetService": "campaignBudgets",
    "ConversionActionService": "conversionActions",
}
KINDS = ("create", "update", "remove")
ENABLED, PAUSED = "ENABLED", "PAUSED"
MICROS = 1_000_000
CENT_MICROS = 10_000  # Google Ads budgets are a whole number of the currency's minor unit
# the largest daily budget apply sends, in the account currency (pentest 2026-11-26 N2): neither customer.json nor
# the batch holds a per-customer cap, so this one ceiling refuses an absurd amount (1e300, inf) before it is sent
MAX_DAILY_BUDGET = 100_000
# matched whole (fullmatch) with ASCII digits only: no trailing newline, no other script's digits
RESOURCE = re.compile(r"customers/([0-9]{10})/(campaigns|campaignCriteria|adGroupCriteria|adGroups|campaignBudgets|conversionActions)"
                      r"/([0-9]+(?:~[0-9]+)?)")
CHANGE_ID = re.compile(r"[0-9]{8}T[0-9]{6}Z-[a-z0-9-]+-[0-9a-f]{4}-[0-9]+-[0-9]+")
# the undo operations mseo itself builds (undo_for): (kind, update mask) -> the service that may send it
UNDO_SHAPES = {("remove", None): ("CampaignCriterionService",),
               ("update", "status"): ("AdGroupCriterionService", "AdGroupService"),
               ("update", "amountMicros"): ("CampaignBudgetService",)}
UNDO_STATUSES = ("ENABLED", "PAUSED")
# conversion_setting: item field -> (REST field, the values mseo sends). The update mask lists the fields in this order.
CONVERSION_FIELDS = {"primary": "primaryForGoal", "counting_type": "countingType",
                     "call_seconds": "phoneCallDurationSeconds"}
COUNTING_TYPES = ("ONE_PER_CLICK", "MANY_PER_CLICK")
MAX_CALL_SECONDS = 10_000  # Google's limit for phone_call_duration_seconds
PENDING = "applied; the re-read has not finished"  # the detail of a record written before its re-read
# a key naming a credential anywhere in a change record refuses the write (the schema says the same)
SECRET_KEY = re.compile(r"(?i)(token|secret|password|passwd|authorization|credential|api[-_]?key|cookie)")
# item end states set by run_items; a dry run leaves a valid item `approved`
APPLIED, DRIFTED, INVALID, FAILED, UNCONFIRMED, APPROVED = (
    "applied", "drifted", "invalid", "failed", "unconfirmed", "approved")


class MutateError(Exception):
    """An item or a change record that cannot be used as asked. Maps to exit 3."""


@dataclass
class Operation:
    """One REST mutate operation. resource_name: the resource changed (update, remove) or, for a create, the parent
    it is created under (the campaign of a negative). body: the operation JSON as sent ({create|update|remove,
    updateMask})."""

    service: str
    kind: str
    resource_name: str
    body: dict
    update_mask: str | None = None
    change_id: str | None = None

    def __post_init__(self):
        if self.service not in SERVICES:
            raise MutateError(f"unknown service {self.service!r}")
        if self.kind not in KINDS:
            raise MutateError(f"unknown operation kind {self.kind!r}")

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Operation":
        return cls(**{f.name: data.get(f.name) for f in dataclasses.fields(cls)})


# ---------------------------------------------------------------- read

def _resource(customer: str, resource_name: str) -> tuple[str, str]:
    """(collection, id) of a resource name this customer owns; anything else is refused before it reaches GAQL."""
    m = RESOURCE.fullmatch(resource_name or "") if isinstance(resource_name, str) else None
    if not m:
        raise MutateError(f"{resource_name!r} is not a Google Ads resource name mseo changes")
    if m.group(1) != ads._digits(customer):
        raise MutateError(f"{resource_name} belongs to customer {m.group(1)}, not {ads._digits(customer)}")
    return m.group(2), m.group(3)


def _one(session, customer: str, query: str) -> dict | None:
    rows = ads.search(session, ads._digits(customer), query)
    return rows[0] if rows else None


def read(session, customer, resource_name: str) -> dict:
    """The current state of one target, by GAQL. Every state has resource_name and exists; then per resource:
    campaigns: negatives [{resource_name, text, match_type}]; campaignCriteria: text, match_type, negative;
    adGroupCriteria and adGroups: status; campaignBudgets: amount_micros (int), explicitly_shared (bool);
    conversionActions: status, primary (bool), counting_type, call_seconds (int, None when unset)."""
    collection, _ = _resource(customer, resource_name)
    rn = resource_name
    if collection == "campaigns":
        exists = _one(session, customer, f"SELECT campaign.resource_name FROM campaign "
                                          f"WHERE campaign.resource_name = '{rn}'") is not None
        rows = ads.search(session, ads._digits(customer),
                          "SELECT campaign_criterion.resource_name, campaign_criterion.keyword.text, "
                          "campaign_criterion.keyword.match_type FROM campaign_criterion "
                          f"WHERE campaign.resource_name = '{rn}' AND campaign_criterion.type = 'KEYWORD' "
                          "AND campaign_criterion.negative = TRUE") if exists else []
        return {"resource_name": rn, "exists": exists,
                "negatives": [{"resource_name": ads.field(r, "campaign_criterion.resource_name") or "",
                               "text": ads.field(r, "campaign_criterion.keyword.text") or "",
                               "match_type": ads.field(r, "campaign_criterion.keyword.match_type") or ""}
                              for r in rows]}
    if collection == "campaignCriteria":
        row = _one(session, customer, "SELECT campaign_criterion.resource_name, campaign_criterion.keyword.text, "
                                      "campaign_criterion.keyword.match_type, campaign_criterion.negative "
                                      f"FROM campaign_criterion WHERE campaign_criterion.resource_name = '{rn}'")
        if row is None:
            return {"resource_name": rn, "exists": False}
        return {"resource_name": rn, "exists": True, "text": ads.field(row, "campaign_criterion.keyword.text") or "",
                "match_type": ads.field(row, "campaign_criterion.keyword.match_type") or "",
                "negative": bool(ads.field(row, "campaign_criterion.negative"))}
    if collection == "conversionActions":
        row = _one(session, customer, "SELECT conversion_action.resource_name, conversion_action.status, "
                                      "conversion_action.primary_for_goal, conversion_action.counting_type, "
                                      "conversion_action.phone_call_duration_seconds FROM conversion_action "
                                      f"WHERE conversion_action.resource_name = '{rn}'")
        if row is None:
            return {"resource_name": rn, "exists": False}
        seconds = ads.field(row, "conversion_action.phone_call_duration_seconds")
        return {"resource_name": rn, "exists": True, "status": ads.field(row, "conversion_action.status") or "",
                "primary": bool(ads.field(row, "conversion_action.primary_for_goal")),
                "counting_type": ads.field(row, "conversion_action.counting_type") or "",
                "call_seconds": None if seconds in (None, "") else int(seconds)}
    if collection in ("adGroupCriteria", "adGroups"):
        res = "ad_group_criterion" if collection == "adGroupCriteria" else "ad_group"
        row = _one(session, customer, f"SELECT {res}.resource_name, {res}.status FROM {res} "
                                      f"WHERE {res}.resource_name = '{rn}'")
        if row is None:
            return {"resource_name": rn, "exists": False}
        return {"resource_name": rn, "exists": True, "status": ads.field(row, f"{res}.status") or ""}
    row = _one(session, customer, "SELECT campaign_budget.resource_name, campaign_budget.amount_micros, "
                                  "campaign_budget.explicitly_shared "
                                  f"FROM campaign_budget WHERE campaign_budget.resource_name = '{rn}'")
    if row is None:
        return {"resource_name": rn, "exists": False}
    return {"resource_name": rn, "exists": True,
            "amount_micros": int(ads.field(row, "campaign_budget.amount_micros") or 0),
            "explicitly_shared": bool(ads.field(row, "campaign_budget.explicitly_shared"))}


# ---------------------------------------------------------------- targets and drift

MATCH_TYPES = ("EXACT", "PHRASE", "BROAD")  # Google's KeywordMatchType values a negative is created with
HIDDEN = ("Cc", "Cf", "Zl", "Zp")  # what the operator's terminal strips (batch._clean): never sent either


def _match(item: dict) -> str:
    raw = item["target"].get("match_type")
    match = raw.upper() if isinstance(raw, str) else None
    if match not in MATCH_TYPES:
        raise MutateError(f"item {item.get('n')}: target.match_type {str(raw)[:40]!r} is not one of "
                          f"{', '.join(m.lower() for m in MATCH_TYPES)}")
    return match


def sent_text(item: dict, value, field: str) -> str:
    """A text field apply sends, refused when the approval terminal would show it differently: not a string, empty,
    or holding control, format (bidi, zero-width, soft hyphen), line or paragraph separator characters (pentest
    2026-11-26 F3: what is shown is what is sent)."""
    if not isinstance(value, str) or not value.strip():
        raise MutateError(f"item {item.get('n')}: {field} is not a text")
    hidden = sorted({f"U+{ord(c):04X}" for c in value if unicodedata.category(c) in HIDDEN})
    if hidden:
        raise MutateError(f"item {item.get('n')}: {field} holds characters the approval terminal cannot show "
                          f"({', '.join(hidden[:5])}); nothing sent")
    return value


def conversion_value(item: dict, field: str, value, where: str):
    """One conversion_setting value, refused unless it is one mseo sends: primary a bool, counting_type one of
    COUNTING_TYPES, call_seconds a whole number from 0 to MAX_CALL_SECONDS."""
    n = item.get("n")
    if field == "primary" and isinstance(value, bool):
        return value
    if field == "counting_type" and value in COUNTING_TYPES:
        return value
    if field == "call_seconds" and isinstance(value, int) and not isinstance(value, bool) \
            and 0 <= value <= MAX_CALL_SECONDS:
        return value
    if field not in CONVERSION_FIELDS:
        raise MutateError(f"item {n}: {where}.{str(field)[:40]} is not a conversion setting mseo changes "
                          f"({', '.join(CONVERSION_FIELDS)})")
    raise MutateError(f"item {n}: {where}.{field} {str(value)[:40]!r} is not a value mseo sends")


def conversion_change(item: dict) -> dict:
    """The fields a conversion_setting item changes, checked: a non-empty after of known fields with valid values,
    and a valid before value for each (the drift check compares it)."""
    after, before = item.get("after"), item.get("before")
    if not isinstance(after, dict) or not after:
        raise MutateError(f"item {item.get('n')}: a conversion_setting needs after with the fields it sets")
    out = {}
    for field in CONVERSION_FIELDS:  # fixed order
        if field in after:
            out[field] = conversion_value(item, field, after[field], "after")
            if not isinstance(before, dict) or field not in before:
                raise MutateError(f"item {item.get('n')}: before has no {field}, so the drift check cannot run")
            if before[field] is None:
                raise MutateError(f"item {item.get('n')}: before.{field} is unknown, so neither the drift check nor "
                                  "the undo can run")
            conversion_value(item, field, before[field], "before")
    for field in after:
        if field not in CONVERSION_FIELDS:
            conversion_value(item, field, after[field], "after")  # raises
    return out


def _conversion_update(rn: str, values: dict) -> Operation:
    """values: item field -> value, sent in CONVERSION_FIELDS order (int64 as a string, as REST writes it)."""
    update, mask = {"resourceName": rn}, []
    for field, rest in CONVERSION_FIELDS.items():
        if field in values:
            v = values[field]
            update[rest] = str(v) if field == "call_seconds" else v
            mask.append(rest)
    return Operation("ConversionActionService", "update", rn, {"update": update, "updateMask": ",".join(mask)},
                     ",".join(mask))


def targets(item: dict) -> list[dict]:
    """The item's targets, each with a resource_name: target.campaigns[] for a negative, else the target itself. A
    target key the type does not send (campaigns on any other item, resource_name on a negative) refuses the item:
    an operator must never be shown a resource apply does not change (pentest 2026-11-26 F1). A negative's text and
    match type are checked here, before the drift check reads them."""
    t = item.get("target") or {}
    if not isinstance(t, dict):
        raise MutateError(f"item {item.get('n')}: target is not an object")
    if item["type"] == "negative_keyword":
        if "resource_name" in t:
            raise MutateError(f"item {item.get('n')}: a negative's target holds resource_name, which apply does not "
                              "use (it creates the negative under target.campaigns[])")
        campaigns = t.get("campaigns") or []
        if not isinstance(campaigns, list) or not campaigns or \
                not all(isinstance(c, dict) and c.get("resource_name") for c in campaigns):
            raise MutateError(f"item {item.get('n')}: a negative needs target.campaigns[] with resource names")
        sent_text(item, t.get("text"), "target.text")
        _match(item)
        return campaigns
    if item["type"] not in APPLY_TYPES:
        raise MutateError(f"item {item.get('n')}: {item['type']} is not applied through the API")
    if "campaigns" in t:
        raise MutateError(f"item {item.get('n')}: a {item['type']} target holds campaigns, which apply does not use "
                          "(it changes target.resource_name)")
    if not t.get("resource_name"):
        raise MutateError(f"item {item.get('n')}: target.resource_name is missing")
    return [t]


def budget_amount(item: dict, value, field: str) -> float:
    """A budget amount from the item, refused (MutateError: the item is invalid, nothing sent) unless it is a finite
    number above zero, at least one cent, and at most MAX_DAILY_BUDGET."""
    if isinstance(value, bool):
        raise MutateError(f"item {item.get('n')}: {field} budget {value!r} is not a number")
    try:
        amount = float(value)
    except (TypeError, ValueError):
        raise MutateError(f"item {item.get('n')}: {field} budget {value!r} is not a number") from None
    if not math.isfinite(amount) or round(amount * 100) <= 0 or amount > MAX_DAILY_BUDGET:
        raise MutateError(f"item {item.get('n')}: {field} budget {str(value)[:40]} is not between 0.01 and "
                          f"{MAX_DAILY_BUDGET} (the daily ceiling); nothing sent")
    return amount


SHARED_DETAIL = ("the budget {rn} is shared by several campaigns (explicitly_shared); changing it changes every "
                 "campaign on it, so mseo does not")


def shared_budget(state: dict) -> bool:
    return bool(state.get("explicitly_shared"))


def drifted(item: dict, target: dict, state: dict, after: dict | None = None) -> bool:
    """The per-type check of §7: True when the target is no longer in the state the item was proposed against. A
    shared budget is always drifted: the old Ads Script's guard (review Medium 7). For an undo, `after` is the
    after-state mseo stored when it applied the change (bound_after); the item's own `reread` is never used, and an
    undo with no stored after-state is always drifted."""
    kind = item["type"]
    if shared_budget(state):
        return True
    if kind == "undo":
        if not (isinstance(after, dict) and after):
            return True
        return {k: state.get(k) for k in after} != after
    if not state.get("exists"):
        return True
    if kind == "negative_keyword":
        text, match = item["target"]["text"].strip().lower(), _match(item)
        return any(n["text"].strip().lower() == text and n["match_type"].upper() == match
                   for n in state.get("negatives") or [])
    if kind in ("pause_keyword", "pause_ad_group"):
        return (state.get("status") or "").upper() != ENABLED
    if kind == "budget":
        return state.get("amount_micros") != round(budget_amount(item, item["before"]["budget"], "before") * MICROS)
    if kind == "conversion_setting":
        if (state.get("status") or "").upper() != ENABLED:
            return True
        return any(state.get(f) != item["before"][f] for f in conversion_change(item))
    raise MutateError(f"item {item.get('n')}: no drift check for {kind}")


# ---------------------------------------------------------------- build and undo

def _status_update(service: str, rn: str, status: str) -> Operation:
    return Operation(service, "update", rn, {"update": {"resourceName": rn, "status": status}, "updateMask": "status"},
                     "status")


def _budget_update(rn: str, micros: int) -> Operation:
    return Operation("CampaignBudgetService", "update", rn,
                     {"update": {"resourceName": rn, "amountMicros": str(int(micros))}, "updateMask": "amountMicros"},
                     "amountMicros")


def _remove(service: str, rn: str) -> Operation:
    return Operation(service, "remove", rn, {"remove": rn})


def undo_operation(item: dict, rn: str, customer=None) -> Operation:
    """The stored undo operation of an undo item, accepted only when it is one mseo builds (undo_for) for the item's
    own target: same resource, a resource of `customer` (when given), the service of its collection, and exactly the
    body undo_for would write. Returned rebuilt, so nothing but the checked fields is sent (review High 2)."""
    raw = (item.get("after") or {}).get("undo")
    if not isinstance(raw, dict):
        raise MutateError(f"item {item.get('n')}: the undo item holds no undo operation")
    op = Operation.from_dict(raw)
    if op.resource_name != rn:
        raise MutateError(f"item {item.get('n')}: the undo operation changes {op.resource_name!r}, not the approved "
                          f"target {rn}")
    collection, _ = _resource(customer, rn) if customer is not None else _resource_any(rn)
    if SERVICES[op.service] != collection:
        raise MutateError(f"item {item.get('n')}: the undo operation's service {op.service} does not change "
                          f"{collection}")
    mask = op.update_mask if op.kind == "update" else None
    if op.service == "ConversionActionService":
        return _conversion_undo(item, op, rn)
    allowed = UNDO_SHAPES.get((op.kind, mask))
    if allowed is None:
        raise MutateError(f"item {item.get('n')}: an undo may only remove a created criterion or update status or "
                          f"amountMicros, not {op.kind} {mask or ''}".rstrip())
    if op.service not in allowed:
        raise MutateError(f"item {item.get('n')}: the undo service {op.service} does not send {op.kind} {mask}")
    body = op.body if isinstance(op.body, dict) else {}
    if op.kind == "remove":
        canon = _remove(op.service, rn)
    elif mask == "status":
        status = ((body.get("update") or {}) if isinstance(body.get("update"), dict) else {}).get("status")
        if status not in UNDO_STATUSES:
            raise MutateError(f"item {item.get('n')}: the undo status {status!r} is not one of {UNDO_STATUSES}")
        canon = _status_update(op.service, rn, status)
    else:
        micros = ((body.get("update") or {}) if isinstance(body.get("update"), dict) else {}).get("amountMicros")
        if not (isinstance(micros, str) and re.fullmatch(r"[0-9]{1,15}", micros) and int(micros) > 0):
            raise MutateError(f"item {item.get('n')}: the undo amount {micros!r} is not a positive whole amountMicros")
        canon = _budget_update(rn, int(micros))
    if canon.body != body:
        raise MutateError(f"item {item.get('n')}: the undo operation's shape is not the inverse mseo writes: "
                          f"{json.dumps(body, sort_keys=True, default=str)[:200]}")
    return canon


def _conversion_undo(item: dict, op: Operation, rn: str) -> Operation:
    """A stored conversion_setting undo, rebuilt from its checked values: an update of known fields only."""
    body = op.body if isinstance(op.body, dict) else {}
    update = body.get("update") if isinstance(body.get("update"), dict) else {}
    if op.kind != "update" or not update:
        raise MutateError(f"item {item.get('n')}: a conversion undo may only update {', '.join(CONVERSION_FIELDS)}")
    rest_to_field = {rest: f for f, rest in CONVERSION_FIELDS.items()}
    values = {}
    for key, v in update.items():
        if key == "resourceName":
            continue
        if key not in rest_to_field:
            raise MutateError(f"item {item.get('n')}: a conversion undo sets {str(key)[:40]}, which mseo never changes")
        field = rest_to_field[key]
        if field == "call_seconds":
            if not (isinstance(v, str) and re.fullmatch(r"[0-9]{1,5}", v)):
                raise MutateError(f"item {item.get('n')}: the undo call length {v!r} is not a whole number")
            v = int(v)
        values[field] = conversion_value(item, field, v, "undo")
    if not values:
        raise MutateError(f"item {item.get('n')}: the conversion undo changes no field")
    canon = _conversion_update(rn, values)
    if canon.body != body:
        raise MutateError(f"item {item.get('n')}: the undo operation's shape is not the inverse mseo writes: "
                          f"{json.dumps(body, sort_keys=True, default=str)[:200]}")
    return canon


def op_key(op: dict) -> dict:
    """An operation dict as compared with a stored undo: everything but its change_id."""
    return {k: v for k, v in (op or {}).items() if k != "change_id"}


BY_HAND = "undo it by hand in Google Ads"


def bound_after(ws, item: dict, op: Operation, customer) -> dict:
    """The after-state mseo stored for the change an undo item undoes, once its operation is checked to be the undo
    mseo stored for that change, for this customer. Raises MutateError (the item is invalid) otherwise."""
    from mseo.ads import batch as batch_mod

    n, change_id = item.get("n"), (item.get("target") or {}).get("change_id")
    try:
        stored = batch_mod.load_binding(ws, change_id)
    except batch_mod.BatchError as exc:
        raise MutateError(f"item {n}: {exc}; {BY_HAND}") from None
    if stored is None or not isinstance(stored.get("undo"), dict):
        raise MutateError(f"item {n}: mseo holds no stored undo for change {change_id} (a change applied before undo "
                          f"records were kept, or one mseo did not apply); {BY_HAND}")
    if stored["customer_id"] != ads._digits(customer):
        raise MutateError(f"item {n}: change {change_id} was made in customer {stored['customer_id']}, not "
                          f"{ads._digits(customer)}; nothing sent")
    if op_key(op.to_dict()) != op_key(stored["undo"]):
        raise MutateError(f"item {n}: the undo operation is not the one mseo stored when it applied change "
                          f"{change_id}; nothing sent ({BY_HAND} if it is needed)")
    if not (isinstance(stored.get("after"), dict) and stored["after"]):
        raise MutateError(f"item {n}: the state change {change_id} left is unknown (never re-read); {BY_HAND}")
    return stored["after"]


def _resource_any(resource_name: str) -> tuple[str, str]:
    m = RESOURCE.fullmatch(resource_name or "") if isinstance(resource_name, str) else None
    if not m:
        raise MutateError(f"{resource_name!r} is not a Google Ads resource name mseo changes")
    return m.group(2), m.group(3)


def build(item: dict, state: dict | None = None, *, batch_id: str | None = None, customer=None) -> list[Operation]:
    """One operation per target. state: target resource_name -> its read (not needed to build; kept for symmetry with
    undo_for). With batch_id, each operation gets change_id <batch_id>-<n>-<k>. customer: checks an undo
    operation's resource belongs to it (run_items always passes it)."""
    kind, out = item["type"], []
    for target in targets(item):
        rn = target["resource_name"]
        if kind == "negative_keyword":
            body = {"create": {"campaign": rn, "negative": True,
                               "keyword": {"text": item["target"]["text"], "matchType": _match(item)}}}
            out.append(Operation("CampaignCriterionService", "create", rn, body))
        elif kind == "pause_keyword":
            out.append(_status_update("AdGroupCriterionService", rn, PAUSED))
        elif kind == "pause_ad_group":
            out.append(_status_update("AdGroupService", rn, PAUSED))
        elif kind == "budget":
            cents = round(budget_amount(item, item["after"]["budget"], "after") * 100)
            out.append(_budget_update(rn, cents * CENT_MICROS))
        elif kind == "conversion_setting":
            out.append(_conversion_update(rn, conversion_change(item)))
        elif kind == "undo":
            out.append(undo_operation(item, rn, customer))
    if batch_id:
        for k, op in enumerate(out, 1):
            op.change_id = f"{batch_id}-{item['n']}-{k}"
    return out


def undo_for(op: Operation, state: dict, response: dict) -> Operation:
    """The operation that puts the target back: remove a created criterion (by the resource name in the response),
    or restore the status or amount read before the change."""
    if op.kind == "create":
        rn = (response or {}).get("resourceName")
        if not rn:
            raise MutateError(f"{op.change_id}: the response names no created resource to undo")
        return _remove(op.service, rn)
    if op.kind == "remove":
        raise MutateError(f"{op.change_id}: a removal is not undone by mseo; propose the change again")
    if op.update_mask == "status":
        return _status_update(op.service, op.resource_name, state["status"])
    if op.update_mask == "amountMicros":
        return _budget_update(op.resource_name, state["amount_micros"])
    if op.service == "ConversionActionService":
        fields = [f for f, rest in CONVERSION_FIELDS.items() if rest in (op.update_mask or "").split(",")]
        if any(state.get(f) is None for f in fields):
            raise MutateError(f"{op.change_id}: the state before the change is unknown for "
                              f"{', '.join(f for f in fields if state.get(f) is None)}; undo it by hand in Google Ads")
        return _conversion_update(op.resource_name, {f: state[f] for f in fields})
    raise MutateError(f"{op.change_id}: no undo for update mask {op.update_mask!r}")


def reread_target(op: Operation, response: dict) -> str:
    """The resource re-read after apply: the created criterion for a create, else the resource changed."""
    return (response or {}).get("resourceName") if op.kind == "create" else op.resource_name


def confirmed(op: Operation, state: dict) -> bool:
    """Does the re-read show what the operation asked for?"""
    if op.kind == "remove":
        return not state.get("exists")
    if not state.get("exists"):
        return False
    if op.kind == "create":
        kw = op.body["create"]["keyword"]
        return bool(state.get("negative")) and state.get("text", "").strip().lower() == kw["text"].strip().lower() \
            and (state.get("match_type") or "").upper() == kw["matchType"]
    update = op.body["update"]
    if op.update_mask == "status":
        return (state.get("status") or "").upper() == update["status"]
    if op.update_mask == "amountMicros":
        return state.get("amount_micros") == int(update["amountMicros"])
    if op.service == "ConversionActionService":
        want = {f: update[rest] for f, rest in CONVERSION_FIELDS.items() if rest in update}
        if "call_seconds" in want:
            want["call_seconds"] = int(want["call_seconds"])
        return all(state.get(f) == v for f, v in want.items())
    return False


# ---------------------------------------------------------------- validate and apply

def _errors_by_index(err: dict, count: int) -> dict[int, str]:
    """operation index -> Google's message, from a partialFailureError (GoogleAdsFailure details). An error with no
    operation location refuses every operation (validate only; a real send treats it as unknown, see _mutate)."""
    out, unplaced = _partial_errors(err, count)
    if unplaced is not None:
        for i in range(count):
            out.setdefault(i, unplaced)
    return out


def _partial_errors(err: dict, count: int) -> tuple[dict[int, str], str | None]:
    """(operation index -> message, the message of the errors that name none of the `count` operations or None)."""
    out: dict[int, str] = {}
    unplaced = []
    for detail in err.get("details") or []:
        for e in (detail or {}).get("errors") or []:
            path = ((e.get("location") or {}).get("fieldPathElements")) or []
            first = path[0] if path else {}
            msg = e.get("message") or err.get("message") or "refused"
            i = int(first.get("index") or 0) if first.get("fieldName") == "operations" else -1
            if 0 <= i < count:
                out[i] = f"{out[i]}; {msg}" if i in out else msg
            else:
                unplaced.append(msg)
    if unplaced or not out:
        return out, "; ".join(unplaced) or err.get("message") or "refused"
    return out, None


def _lost_answer(exc) -> bool:
    """Did the mutate maybe reach Google and apply? A 5xx, a timeout or a network failure, or a 2xx whose body could
    not be read. A 4xx (401 included) is Google refusing the request: nothing applied."""
    from mseo.google_api import TRANSIENT

    status = getattr(exc, "http_status", None)
    return exc.reason == TRANSIENT or (status is not None and 200 <= status < 300)


def _mutate(session, customer, ops: list[Operation], *, validate_only: bool) -> list[dict]:
    """One mutate per service, in first-seen order. Results line up with ops: {ok, error, response, lost, refused}.
    `refused` marks an error Google gave for that very operation, not for the request (a quota, a 5xx). A real
    mutate is sent once (retry=False); `lost` marks an answer that never arrived (the change may have applied). An
    auth failure stops a validate_only pass (nothing was sent); on a real send it fails only its own group, so the
    groups already applied keep their results."""
    from mseo.google_api import AUTH_FAILED, ApiError

    cid = ads._digits(customer)
    results: list[dict | None] = [None] * len(ops)
    groups: dict[str, list[int]] = {}
    for i, op in enumerate(ops):
        groups.setdefault(op.service, []).append(i)
    for service, idx in groups.items():
        payload = {"operations": [ops[i].body for i in idx], "partialFailure": True}
        if validate_only:
            payload["validateOnly"] = True
        try:
            got = session.request("POST", f"{ads.BASE}/customers/{cid}/{SERVICES[service]}:mutate", payload,
                                  retry=validate_only)
        except ApiError as exc:
            if exc.status == AUTH_FAILED and validate_only:
                raise
            lost = not validate_only and _lost_answer(exc)
            for i in idx:
                results[i] = {"ok": False, "error": str(exc), "response": {}, "lost": lost, "refused": False}
            continue
        failure = got.get("partialFailureError")
        named = _partial_errors(failure, len(idx))[0] if failure else {}
        if failure and validate_only:
            errors, unknown = _errors_by_index(failure, len(idx)), None
        else:
            errors, unknown = _partial_errors(failure, len(idx)) if failure else ({}, None)
        answers = got.get("results") or []
        for j, i in enumerate(idx):
            response = answers[j] if j < len(answers) and isinstance(answers[j], dict) else {}
            if j not in errors and unknown is not None:
                # Google refused something but did not say which operation: this one may or may not have applied
                results[i] = {"ok": False, "error": f"a partial failure that names no operation: {unknown}",
                              "response": {}, "lost": True, "refused": False}
                continue
            results[i] = {"ok": j not in errors, "error": errors.get(j), "response": response, "lost": False,
                          "refused": j in named}
    return results  # type: ignore[return-value]


def validate(session, customer, ops: list[Operation]) -> list[dict]:
    """Step 3: one mutate per service with validateOnly and partialFailure; nothing changes in the account."""
    return _mutate(session, customer, ops, validate_only=True)


def apply(session, customer, ops: list[Operation]) -> list[dict]:
    """Step 4: one mutate per service with partialFailure; valid operations apply, refused ones carry the error."""
    return _mutate(session, customer, ops, validate_only=False)


# ---------------------------------------------------------------- change records

def _secret_keys(obj, where: str = "") -> list[str]:
    found = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            path = f"{where}/{k}"
            if SECRET_KEY.search(str(k)):
                found.append(path)
            found += _secret_keys(v, path)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            found += _secret_keys(v, f"{where}/{i}")
    return found


def change_path(ws, change_id: str):
    if not (isinstance(change_id, str) and CHANGE_ID.fullmatch(change_id)):
        raise MutateError(f"{change_id!r} is not a change id (<batch_id>-<n>-<k>)")
    return ws.path("data", "changes", f"{change_id}.json")


def write_change(ws, record: dict):
    """data/changes/<change_id>.json, checked against change.v1.json. A record is written once; one naming a
    credential anywhere is refused."""
    record = {"schema_version": CHANGE_SCHEMA, **record}
    secret = _secret_keys(record)
    if secret:
        raise MutateError(f"change record {record.get('change_id')} names a credential at {', '.join(secret)}; "
                          "nothing was written")
    record_mod.check_schema(CHANGE_FILE, record)
    path = change_path(ws, record["change_id"])
    if path.exists():
        raise MutateError(f"change record {record['change_id']} exists ({path}); a change is written once")
    write_json_atomic(path, record)
    return path


def finish_change(ws, change_id: str, *, reread, state: str, detail: str | None) -> None:
    """Complete a record written before its re-read (detail PENDING): the re-read, the state and why. Only a pending
    record is completed; a finished one stays as written."""
    rec = load_change(ws, change_id)
    if rec.get("detail") != PENDING or rec.get("reread") is not None:
        raise MutateError(f"change record {change_id} is already complete; a change is written once")
    rec = {**rec, "reread": reread, "state": state}
    rec.pop("detail", None)
    if detail:
        rec["detail"] = detail
    secret = _secret_keys(rec)
    if secret:
        raise MutateError(f"change record {change_id} names a credential at {', '.join(secret)}; not completed")
    record_mod.check_schema(CHANGE_FILE, rec)
    write_json_atomic(change_path(ws, change_id), rec)


def load_change(ws, change_id: str) -> dict:
    path = change_path(ws, change_id)
    try:
        rec = fsutil.read_regular_json(path)
    except FileNotFoundError:
        raise MutateError(f"no change record {change_id} in {ws.slug} ({path})") from None
    except OSError as exc:  # a FIFO, a link or a device planted at the record: refused at once, never waited on
        raise MutateError(f"change record {change_id} in {ws.slug} could not be read ({exc})") from None
    except ValueError as exc:
        raise MutateError(f"change record {change_id} is not JSON ({exc})") from None
    record_mod.check_schema(CHANGE_FILE, rec)
    return rec


# ---------------------------------------------------------------- the five steps

AFTER_SEND = (OSError, MutateError, ValueError, KeyError, TypeError)  # + ApiError, added where it is imported
BAD_ITEM = (MutateError, KeyError, ValueError, TypeError, OverflowError)  # malformed item data: that item is invalid, not the batch
_RANK = {None: -1, APPLIED: 0, UNCONFIRMED: 1, FAILED: 2}


def _end(res: dict, state: str, why: str | None = None) -> None:
    """Move an item to `state` unless it already ended worse (failed > unconfirmed > applied), adding why."""
    if _RANK[state] > _RANK.get(res["state"], -1):
        res["state"] = state
    if why:
        res["detail"] = "; ".join(filter(None, [res["detail"], why]))


def _found_created(session, customer, op: Operation) -> dict | None:
    """After a lost answer to a create: the response it would have carried, when the campaign now has the negative
    (the drift check proved it had none before)."""
    kw = op.body["create"]["keyword"]
    for n in read(session, customer, op.resource_name).get("negatives") or []:
        if n["text"].strip().lower() == kw["text"].strip().lower() and n["match_type"].upper() == kw["matchType"]:
            return {"resourceName": n["resource_name"]}
    return None


def run_items(session, customer, ws, batch: dict, items: list[dict], approvals: dict[int, dict], *,
              dry_run: bool = False, now: dt.datetime | None = None, on_send=None,
              progress: dict | None = None) -> list[dict]:
    """The five apply steps of §7 over approved, appliable items. approvals: n -> {by, at} from the approval record.
    Returns one result per item: {n, state, detail, change_ids, operations}. The caller writes the item states into
    the batch; this writes one change record per applied operation (none on a dry run).

    on_send(ns): called with the item numbers about to be sent, after validation and before the real mutate; if it
    raises, nothing is sent. progress: a dict the results are kept in as they are made (n -> result), so a caller can
    save what is known even if something unexpected raises. Nothing raises once the mutate was sent."""
    from mseo.google_api import ApiError

    after_send = (*AFTER_SEND, ApiError)
    missing = [i["n"] for i in items if not ((approvals.get(i["n"]) or {}).get("by") and approvals[i["n"]].get("at"))]
    if missing:
        raise MutateError(f"items {', '.join(map(str, missing))} have no approval (by, at); nothing applied")
    batch_id = batch["batch_id"]
    stamp = record_mod.utc(now or dt.datetime.now(dt.timezone.utc))
    out = progress if progress is not None else {}
    out.update({i["n"]: {"n": i["n"], "state": None, "detail": "", "change_ids": [], "operations": []} for i in items})
    # 1. read each target and check drift; 2. build its operations
    plan: list[tuple[dict, Operation, dict]] = []  # (item, op, state read in step 1)
    for item in items:
        res = out[item["n"]]
        try:
            tgts = targets(item)
            states = {t["resource_name"]: read(session, customer, t["resource_name"]) for t in tgts}
            shared = [rn for rn, st in states.items() if shared_budget(st)]
            if shared:
                res.update(state=DRIFTED, detail="; ".join(SHARED_DETAIL.format(rn=rn) for rn in shared))
                continue
            if item["type"] == "undo":
                ops = build(item, states, batch_id=batch_id, customer=customer)  # the shape check
                after = bound_after(ws, item, ops[0], customer)  # the stored undo and the state it is checked against
                moved = [t["resource_name"] for t in tgts if drifted(item, t, states[t["resource_name"]], after)]
            else:
                moved = [t["resource_name"] for t in tgts if drifted(item, t, states[t["resource_name"]])]
            if moved:
                res.update(state=DRIFTED, detail="changed since the change was made: " + ", ".join(moved)
                           if item["type"] == "undo" else "changed since the proposal: " + ", ".join(moved))
                continue
            if item["type"] != "undo":
                ops = build(item, states, batch_id=batch_id, customer=customer)
        except BAD_ITEM as exc:
            what = str(exc) if isinstance(exc, MutateError) else f"malformed item data ({type(exc).__name__}: {exc})"
            res.update(state=INVALID, detail=what)
            continue
        for op in ops:
            plan.append((item, op, states[op.resource_name] if op.resource_name in states else
                         states[next(iter(states))]))
            res["operations"].append(op.to_dict())
    # 3. validate every planned operation; an item with any refusal sends none
    if plan:
        checked = validate(session, customer, [op for _, op, _ in plan])
        for (item, op, _), r in zip(plan, checked, strict=True):
            if not r["ok"]:
                res = out[item["n"]]
                # only Google's answer about this operation makes the item invalid (batch.py never asks for it again)
                res["state"] = INVALID if r["refused"] or res["state"] == INVALID else FAILED
                res["detail"] = "; ".join(filter(None, [res["detail"], f"{op.change_id}: {r['error']}"]))
    plan = [p for p in plan if out[p[0]["n"]]["state"] is None]
    if dry_run:
        for item, _, _ in plan:
            out[item["n"]].update(state=APPROVED, detail="valid (dry run: nothing sent)")
        return list(out.values())
    if not plan:
        return list(out.values())
    # 4. apply: sent once, never retried
    if on_send is not None:
        on_send(sorted({item["n"] for item, _, _ in plan}))
    try:
        sent = apply(session, customer, [op for _, op, _ in plan])
    except Exception as exc:  # noqa: BLE001 - after the send nothing raises; every planned item is unconfirmed
        for item, _, _ in plan:
            _end(out[item["n"]], UNCONFIRMED, f"the apply stopped after it was sent ({type(exc).__name__}: {exc}); "
                                              "check the account before proposing it again")
        return list(out.values())
    # 5a. a change record from each answer that says applied, before any re-read
    pending: list[tuple[dict, Operation, dict, dict, str | None]] = []  # (item, op, state, response, lost error)
    for (item, op, state), r in zip(plan, sent, strict=True):
        res = out[item["n"]]
        if r.get("lost"):
            pending.append((item, op, state, {}, r["error"] or "no answer"))
            continue
        if not r["ok"]:
            _end(res, FAILED, f"{op.change_id}: {r['error']}")
            continue
        try:
            undo = _record(ws, item, op, state, r["response"], batch_id, customer, approvals, stamp, PENDING)
        except after_send as exc:
            _end(res, UNCONFIRMED, f"{op.change_id}: applied, but its change record was not written "
                                   f"({type(exc).__name__}: {exc}); undo it by hand")
            continue
        res["change_ids"].append(op.change_id)
        _bind(ws, op, customer, res, undo=undo)
        pending.append((item, op, state, r["response"], None))
    # 5b. re-read each target and finish its record; a lost answer is re-read to see whether it applied
    for item, op, state, response, lost in pending:
        res = out[item["n"]]
        try:
            if lost is None:
                _reread_and_finish(session, customer, ws, op, response, res)
            else:
                _after_lost_answer(session, customer, ws, item, op, state, batch_id, approvals, stamp, res, lost)
        except after_send as exc:
            _end(res, UNCONFIRMED, f"{op.change_id}: the re-read failed ({type(exc).__name__}: {exc})")
    for item, _, _ in plan:
        res = out[item["n"]]
        if res["state"] is None:
            res["state"] = APPLIED
    return list(out.values())


def _bind(ws, op: Operation, customer, res: dict, *, undo=None, after=None) -> None:
    """Store the change's undo (or its after-state) outside the workspace. After the send nothing raises: a binding
    that cannot be written ends the item unconfirmed, and that change can only be undone by hand."""
    from mseo.ads import batch as batch_mod

    try:
        batch_mod.write_binding(ws, op.change_id, customer_id=ads._digits(customer), undo=undo, after=after)
    except (OSError, ValueError, TypeError, batch_mod.BatchError) as exc:
        _end(res, UNCONFIRMED, f"{op.change_id}: applied, but its undo could not be stored outside the workspace "
                               f"({type(exc).__name__}: {exc}); undo it by hand")


def _record(ws, item, op: Operation, state: dict, response: dict, batch_id: str, customer, approvals, stamp: str,
            detail: str) -> dict | None:
    """Write the change record (unconfirmed, before its re-read). Returns its undo operation (None for an undo)."""
    try:
        undo = undo_for(op, state, response).to_dict() if item["type"] != "undo" else None
    except (MutateError, KeyError):
        undo = None
    decision = approvals[item["n"]]
    k = int(op.change_id.rsplit("-", 1)[1])
    write_change(ws, {"change_id": op.change_id, "batch_id": batch_id, "workspace": ws.slug, "type": item["type"],
                      "customer_id": ads._digits(customer), "n": item["n"], "k": k, "approved_by": decision["by"],
                      "approved_at": decision["at"], "applied_at": stamp, "request": op.to_dict(),
                      "response": response or {}, "reread": None, "state": UNCONFIRMED, "undo": undo,
                      "detail": detail})
    return undo


def _reread_and_finish(session, customer, ws, op: Operation, response: dict, res: dict) -> None:
    from mseo.google_api import ApiError

    try:
        reread = read(session, customer, reread_target(op, response))
    except (MutateError, ApiError) as exc:  # the change applied; its record is kept, unconfirmed
        reread, why = None, f"re-read failed: {type(exc).__name__}: {exc}"
    else:
        why = "" if confirmed(op, reread) else "the re-read does not show the change"
    finish_change(ws, op.change_id, reread=reread, state=UNCONFIRMED if why else APPLIED, detail=why or None)
    if reread is not None:
        _bind(ws, op, customer, res, after=reread)
    if why:
        _end(res, UNCONFIRMED, f"{op.change_id}: {why}")


def _after_lost_answer(session, customer, ws, item, op: Operation, state: dict, batch_id: str, approvals, stamp: str,
                       res: dict, error: str) -> None:
    """The mutate's answer was lost: never sent again. Re-read; when the change is in the account, write its change
    record (unconfirmed) so it can be undone."""
    head = f"{op.change_id}: no answer to the mutate that says whether it applied ({error}); not retried"
    response = _found_created(session, customer, op) if op.kind == "create" else {"resourceName": op.resource_name}
    reread = read(session, customer, reread_target(op, response)) if response else None
    if reread is None or not confirmed(op, reread):
        _end(res, UNCONFIRMED, f"{head}; the re-read does not show the change; check the account before proposing "
                               "it again")
        return
    why = f"{head}; the re-read shows the change"
    undo = _record(ws, item, op, state, response, batch_id, customer, approvals, stamp, PENDING)
    res["change_ids"].append(op.change_id)
    _bind(ws, op, customer, res, undo=undo)
    finish_change(ws, op.change_id, reread=reread, state=UNCONFIRMED, detail=why)
    _bind(ws, op, customer, res, after=reread)
    _end(res, UNCONFIRMED, why)
