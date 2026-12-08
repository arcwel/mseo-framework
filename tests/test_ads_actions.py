"""Design §7 / plan items 22-23: `mseo actions propose | apply` on mseo.batch/2. Proposals from Google Ads API tables
carry the resource names apply targets; proposals from Sheet tables are `appliable: false` with the §7 note. apply
runs the five steps through mseo.ads.mutate against a fake account (the recorded REST shapes; no network), writes
each item's end state and one change record per operation, and refuses a v1 batch. Approving, applying and measure
never change the batch content hash. Decisions are covered in tests/test_approval_v2.py, undo in tests/test_undo.py."""

from __future__ import annotations

import csv
import datetime as dt
import json

import pytest

from mseo import cli, google_api, loop, workspace
from mseo.adapters import google_ads_api
from mseo.adapters import google_ads_sheet as sheet
from mseo.ads import batch as batch_mod
from mseo.ads import mutate
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_FAIL, EXIT_OK
from mseo.fsutil import write_json_atomic
from mseo.run import record
from tests.conftest import edit_config, seal_for_tests
from tests.fakes import FakeKeychain
from tests.test_ads_sheet import W, seed_tables, with_sheet
from tests.test_mutate import AG, BUDGET, CAMP, CID, CRED, KW, FakeAccount

NOW = dt.datetime(2026, 11, 9, 15, 0, tzinfo=dt.timezone.utc)
LATER = dt.datetime(2026, 11, 16, 15, 0, tzinfo=dt.timezone.utc)
REPAIRS, PAINT = "Synthetic Repairs", "Synthetic Paint"  # the fx fixture's two enabled campaigns
# the fake account's resources, by the fixture's names (tests/test_mutate.FakeAccount)
CAMPAIGN_RN = {REPAIRS: CAMP[0], PAINT: CAMP[1], "Synthetic Brand": CAMP[2]}
BUDGET_RN = {REPAIRS: BUDGET}
KEYWORD_RN = {"bumper repair": KW}
AD_GROUP_RN = {"Bumper Repair": AG}

RUNS: dict[str, str] = {}  # slug -> the seeded run id of the fixture workspace


class Tty:
    """stdin that says it is a terminal (a decision is typed by a person). answer: what the person types at the
    approve prompt; `read` lists the prompts it answered."""

    def __init__(self, answer: str = "yes"):
        self.answer, self.read = answer, 0

    def isatty(self):
        return True

    def readline(self):
        self.read += 1
        return self.answer + "\n"


def yes(lines) -> bool:
    """The person's answer at the approve or reject prompt: yes (confirm is a required argument of decide)."""
    return True


def approve(ws, batch_id, items, by="Operator", now=NOW):
    return batch_mod.approve(ws, batch_id, items, by=by, now=now, stdin=Tty(), confirm=yes)


def rewrite_table(ws, run_id: str, name: str, rows: list[dict], fields: list[str] | None = None) -> None:
    """Replace one table of a seeded run (adding it when absent) and fix the record's hash, as the pull would have."""
    run_dir = ws.path("data", "runs", run_id)
    entry = sheet.write_table(run_dir, f"{name}.csv", fields or sheet.fields(name), rows)
    rec = json.loads((run_dir / "record.json").read_text())
    rec["files"] = [f for f in rec["files"] if f["path"] != entry["path"]] + [entry]
    write_json_atomic(run_dir / "record.json", rec)


def read_rows(ws, run_id: str, name: str) -> list[dict]:
    with ws.path("data", "runs", run_id, f"{name}.csv").open(newline="") as fh:
        return list(csv.DictReader(fh))


def _extra(name: str) -> list[str]:
    return sheet.fields(name) + [col for _, col, _ in google_ads_api.API_EXTRA[name]]


def as_api_run(ws, run_id: str) -> None:
    """Give the seeded run the API_EXTRA columns an API pull writes: the resource names of the fake account."""
    rows = read_rows(ws, run_id, "campaigns")
    for r in rows:
        r.update(resource_name=CAMPAIGN_RN.get(r["campaign"], ""), budget_resource_name=BUDGET_RN.get(r["campaign"], ""))
    rewrite_table(ws, run_id, "campaigns", rows, _extra("campaigns"))
    rows = read_rows(ws, run_id, "keywords")
    for k, r in enumerate(rows):
        r["resource_name"] = KEYWORD_RN.get(r["keyword"], f"customers/{CID}/adGroupCriteria/209~{k}")
    rewrite_table(ws, run_id, "keywords", rows, _extra("keywords"))
    rows = read_rows(ws, run_id, "ad_groups")
    for r in rows:
        r["resource_name"] = AD_GROUP_RN.get(r["ad_group"], "")
    rewrite_table(ws, run_id, "ad_groups", rows, _extra("ad_groups"))


def api_workspace(root, slug="fx"):
    """fx with the fake account's customer ID and an Ads run that carries resource names."""
    with_sheet(root, slug)
    edit_config(root, slug, lambda c: c["accounts"]["google_ads"].__setitem__("id", CID))
    ws = workspace.open(slug, keychain=FakeKeychain())
    RUNS[slug] = seed_tables(ws, slug)
    as_api_run(ws, RUNS[slug])
    return ws


def fake_account() -> FakeAccount:
    acct = FakeAccount()
    acct.budgets[BUDGET] = 25_000_000  # the fixture's Synthetic Repairs budget
    return acct


def session_for(acct) -> google_api.Session:
    return google_api.Session(CRED, transport=acct, sleep=lambda s: None)


def sealed(root, slug="fx"):
    seal_for_tests(root, (slug,))
    return workspace.open(slug, keychain=FakeKeychain())


@pytest.fixture
def fx(root):
    with_sheet(root, "fx")
    ws = workspace.open("fx", keychain=FakeKeychain())
    RUNS["fx"] = seed_tables(ws, "fx")
    return ws


@pytest.fixture
def api(root):
    return api_workspace(root)


@pytest.fixture
def fy(root):
    with_sheet(root, "fy")
    ws = workspace.open("fy", keychain=FakeKeychain())
    seed_tables(ws, "fy")
    return ws


def propose(ws, now=NOW):
    return batch_mod.propose(ws, W, now=now)


def types(b):
    return {i["type"] for i in b["items"]}


def saved(ws, batch_id):
    return json.loads(ws.path("data", "batches", f"{batch_id}.json").read_text())


def first(b, type_, **target):
    return next(i for i in b["items"] if i["type"] == type_ and all(i["target"].get(k) == v for k, v in target.items()))


# ------------------------------------------------------------------ propose

def test_propose_writes_a_valid_numbered_v2_batch(fx):
    b = propose(fx)
    record.check_schema("batch.v2.json", saved(fx, b["batch_id"]))
    assert b["schema_version"] == "mseo.batch/2" == batch_mod.BATCH_SCHEMA
    assert b["batch_id"].split("-")[1:-1] == ["fx"] and b["week"] == W and b["workspace"] == "fx"
    assert [i["n"] for i in b["items"]] == list(range(1, len(b["items"]) + 1))
    assert types(b) >= {"negative_keyword", "pause_keyword", "budget", "ad_schedule"}
    for item in b["items"]:
        assert item["status"] == "proposed" and item["evidence"] is not None
        assert item["item_hash"] == batch_mod.item_hash(item)


def test_sheet_proposals_are_not_appliable_and_say_why(fx):
    """Sheet tables carry no resource names: §7 writes those items appliable false with the note."""
    b = propose(fx)
    for item in b["items"]:
        assert item["appliable"] is False
        assert "resource_name" not in item["target"] and not item["target"].get("campaigns")
        if item["type"] in batch_mod.API_TYPES:
            assert batch_mod.SHEET_NOTE in item["note"]
    sched = first(b, "ad_schedule")
    assert set(sched["target"]) == {"hour", "campaign_names"} and batch_mod.WRITTEN_NOTE in sched["note"]


def test_api_proposals_carry_the_resource_names_apply_targets(api):
    b = propose(api)
    neg = first(b, "negative_keyword", text="free bumper repair kit")
    assert neg["target"]["campaigns"] == [{"name": REPAIRS, "resource_name": CAMP[0]}] and neg["appliable"] is True
    assert "note" not in neg
    pause = first(b, "pause_keyword", text="bumper repair")
    assert pause["target"]["resource_name"] == KW and pause["appliable"] is True
    budget = first(b, "budget")
    assert budget["target"] == {"campaign": REPAIRS, "resource_name": BUDGET} and budget["appliable"] is True
    seed = first(b, "negative_keyword", campaign="*")
    assert seed["target"]["campaigns"] == [{"name": PAINT, "resource_name": CAMP[1]}, {"name": REPAIRS, "resource_name": CAMP[0]}]
    assert seed["appliable"] is True and batch_mod.SEEDS_NOTE in seed["note"]
    assert first(b, "ad_schedule")["appliable"] is False  # a written recommendation, never applied
    record.check_schema("batch.v2.json", saved(api, b["batch_id"]))


def test_a_campaign_without_a_resource_name_leaves_its_items_not_appliable(api):
    rows = read_rows(api, RUNS["fx"], "campaigns")
    for r in rows:
        if r["campaign"] == PAINT:
            r["resource_name"] = ""
    rewrite_table(api, RUNS["fx"], "campaigns", rows, _extra("campaigns"))
    b = propose(api)
    assert first(b, "negative_keyword", text="paint shop jobs")["appliable"] is False
    assert first(b, "negative_keyword", campaign="*")["appliable"] is False  # one campaign of the seed has none
    assert first(b, "negative_keyword", text="free bumper repair kit")["appliable"] is True


def test_propose_items_carry_evidence_and_before_after(fx):
    b = propose(fx)
    negs = [i for i in b["items"] if i["type"] == "negative_keyword" and i["target"].get("campaign") != "*"]
    assert sorted(i["target"]["text"] for i in negs) == ["free bumper repair kit", "paint shop jobs"]
    assert all(i["target"]["match_type"] == "exact" and i["before"]["conversions"] == 0 and i["evidence"] for i in negs)
    pause = first(b, "pause_keyword")
    assert pause["target"]["text"] == "bumper repair" and pause["before"]["clicks"] >= 30 and pause["after"]["status"] == "PAUSED"
    budget = first(b, "budget")
    assert budget["target"]["campaign"] == REPAIRS and budget["before"]["budget"] == 25.0 and budget["after"]["budget"] == 30.0
    sched = first(b, "ad_schedule")
    assert sched["target"]["hour"] == 3 and sched["after"]["exclude_hour"] == 3
    seed_texts = {i["target"]["text"] for i in b["items"] if i["target"].get("campaign") == "*"}
    assert {"free", "jobs"} <= seed_texts  # from the generic list the fixture's default config selects


def test_seed_list_follows_the_configured_name_and_its_extends(root, fx):
    edit_config(root, "fx", lambda c: c.setdefault("ads", {}).update(negative_seed_list="auto-body"))
    b = propose(workspace.open("fx", keychain=FakeKeychain()))
    seed_texts = {i["target"]["text"] for i in b["items"] if i["target"].get("campaign") == "*"}
    assert {"free", "jobs", "parts", "wrap"} <= seed_texts


def test_propose_cli_prints_the_numbered_list_and_the_commands(fx, capsys):
    assert cli.main(["actions", "propose", "--workspace", "fx", "--week", W], keychain=FakeKeychain()) == EXIT_OK
    out = capsys.readouterr().out
    assert any(line.startswith("1.") for line in out.splitlines())
    assert "mseo actions approve --workspace fx" in out and "mseo actions reject --workspace fx" in out
    assert "mseo actions apply --workspace fx" in out
    assert cli.main(["actions", "propose", "--workspace", "fx", "--week", W, "--json"], keychain=FakeKeychain()) == EXIT_OK
    data = json.loads(capsys.readouterr().out)
    assert data["items"] and "messages" not in data


def test_parse_items():
    assert batch_mod.parse_items("1,3-5,9") == [1, 3, 4, 5, 9]
    with pytest.raises(ValueError):
        batch_mod.parse_items("1,x")


def test_shared_budget_is_not_proposed(fx):
    rows = read_rows(fx, RUNS["fx"], "budgets")
    for r in rows:
        if r["campaign"] == REPAIRS:
            r["shared"] = "true"
    rewrite_table(fx, RUNS["fx"], "budgets", rows)
    assert not [i for i in propose(fx)["items"] if i["type"] == "budget"]  # L8


def test_propose_refuses_when_the_tracking_gate_fails_unless_overridden(fy, capsys):
    with pytest.raises(batch_mod.BatchError, match="tracking gate"):
        batch_mod.propose(fy, W, now=NOW)
    assert not list(fy.path("data", "batches").glob("*.json")) if fy.path("data", "batches").is_dir() else True
    code = cli.main(["actions", "propose", "--workspace", "fy", "--week", W], keychain=FakeKeychain())
    assert code == EXIT_COULD_NOT_RUN and "tracking gate" in capsys.readouterr().err
    code = cli.main(["actions", "propose", "--workspace", "fy", "--week", W, "--ignore-tracking", "--json"], keychain=FakeKeychain())
    assert code == EXIT_OK
    data = json.loads(capsys.readouterr().out)
    assert data["tracking_overridden"] is True and saved(fy, data["batch_id"])["tracking_overridden"] is True


def test_propose_records_no_override_when_the_gate_passes(fx):
    assert "tracking_overridden" not in propose(fx)
    assert "tracking_overridden" not in batch_mod.propose(fx, W, now=LATER, ignore_tracking=True)


def test_a_new_proposal_expires_what_older_batches_still_propose(fx):
    old = propose(fx)
    approve(fx, old["batch_id"], [1])
    v1 = {"schema_version": "mseo.batch/1", "batch_id": "20261101T000000Z-fx-0001", "workspace": "fx", "week": W,
          "created": "2026-11-01T00:00:00Z", "items": [{k: v for k, v in old["items"][1].items() if k != "appliable"}]}
    batch_mod.save_batch(fx, v1)
    new = propose(fx, now=LATER)
    assert sorted(e["n"] for e in new["expired"]) == [i["n"] for i in old["items"][1:]]
    states = [i["status"] for i in saved(fx, old["batch_id"])["items"]]
    assert states[0] == "approved" and set(states[1:]) == {"expired"}
    assert {i["status"] for i in saved(fx, new["batch_id"])["items"]} == {"proposed"}
    assert saved(fx, v1["batch_id"])["items"][0]["status"] == "proposed"  # v1: history, no expired state
    assert batch_mod.batch_content_sha256(saved(fx, old["batch_id"])) == batch_mod.load_approval(fx, old["batch_id"])["batch_sha256"]
    assert batch_mod.expire_older(fx, old["batch_id"]) == []  # nothing is older than the oldest


# ------------------------------------------------------------------ apply

def test_dry_run_validates_and_writes_nothing(api):
    b = propose(api)
    ns = [i["n"] for i in b["items"] if i["appliable"]]
    approve(api, b["batch_id"], ns)
    acct = fake_account()
    before = saved(api, b["batch_id"])
    out = batch_mod.apply(api, b["batch_id"], dry_run=True, session=session_for(acct))  # no seal needed
    assert out["dry_run"] and {r["state"] for r in out["items"]} == {"approved"} and len(out["items"]) == len(ns)
    assert acct.mutates(validate_only=False) == [] and acct.mutates(validate_only=True)
    assert saved(api, b["batch_id"]) == before and not api.path("data", "changes").exists()
    assert not batch_mod.apply_failed(out)


def test_apply_round_trip_through_the_api(root, api):
    b = propose(api)
    neg = first(b, "negative_keyword", text="free bumper repair kit")
    seed = first(b, "negative_keyword", campaign="*", text="free")
    pause, budget, sched = first(b, "pause_keyword", text="bumper repair"), first(b, "budget"), first(b, "ad_schedule")
    rec = approve(api, b["batch_id"], [neg["n"], seed["n"], pause["n"], budget["n"], sched["n"]])
    ws = sealed(root)
    acct = fake_account()
    out = batch_mod.apply(ws, b["batch_id"], now=LATER, session=session_for(acct))
    states = {r["n"]: r["state"] for r in out["items"]}
    assert states == {neg["n"]: "applied", seed["n"]: "applied", pause["n"]: "applied", budget["n"]: "applied"}
    assert [s["n"] for s in out["skipped"]] == [sched["n"]] and batch_mod.WRITTEN_NOTE in out["skipped"][0]["why"]
    assert acct.status[KW] == "PAUSED" and acct.budgets[BUDGET] == 30_000_000
    assert sorted((v["campaign"], v["text"]) for v in acct.negatives.values()) == sorted([
        (CAMP[0], "free bumper repair kit"), (CAMP[0], "free"), (CAMP[1], "free")])
    after = saved(ws, b["batch_id"])
    by_n = {i["n"]: i for i in after["items"]}
    assert sorted(by_n[seed["n"]]["change_ids"]) == [f"{b['batch_id']}-{seed['n']}-1", f"{b['batch_id']}-{seed['n']}-2"]
    assert all(by_n[n]["status"] == "applied" and by_n[n]["applied_at"] == "2026-11-16T15:00:00Z" for n in states)
    assert by_n[sched["n"]]["status"] == "approved"
    changes = sorted(ws.path("data", "changes").glob("*.json"))
    assert len(changes) == 5  # one per operation: the seed made two
    for path in changes:
        change = mutate.load_change(ws, path.stem)
        assert change["approved_by"] == "Operator" and change["state"] == "applied" and change["undo"]
        assert "refresh_token" not in path.read_text() and "access_token" not in path.read_text()
    assert batch_mod.batch_content_sha256(after) == rec["batch_sha256"]  # states and change ids are outside the hash
    again = batch_mod.apply(ws, b["batch_id"], session=session_for(acct))  # nothing is retried
    assert again["items"] == [] and "already applied" in {s["why"] for s in again["skipped"]}
    measured = loop.measure_batches(ws, "2026-W50")  # loop measures batch/2 items too
    assert sorted(m["n"] for m in measured) == sorted(states)
    assert next(m for m in measured if m["n"] == neg["n"])["measured"]["campaigns"] == [REPAIRS]


def test_each_item_ends_in_its_own_state(root, api):
    """drifted (read), invalid (validate refused), unconfirmed (re-read differs)."""
    b = propose(api)
    neg = first(b, "negative_keyword", text="free bumper repair kit")
    paint = first(b, "negative_keyword", text="paint shop jobs")
    pause, budget = first(b, "pause_keyword", text="bumper repair"), first(b, "budget")
    approve(api, b["batch_id"], [neg["n"], paint["n"], pause["n"], budget["n"]])
    ws = sealed(root)
    acct = fake_account()
    acct.status[KW] = "PAUSED"  # someone paused it by hand: drifted
    acct.refuse[("validate", "CampaignCriterionService")] = lambda op: op["create"]["keyword"]["text"] == "paint shop jobs"
    acct.frozen.add("CampaignBudgetService")  # answers ok, changes nothing: unconfirmed
    out = batch_mod.apply(ws, b["batch_id"], session=session_for(acct))
    states = {r["n"]: r["state"] for r in out["items"]}
    assert states == {neg["n"]: "applied", paint["n"]: "invalid", pause["n"]: "drifted", budget["n"]: "unconfirmed"}
    by_n = {i["n"]: i for i in saved(ws, b["batch_id"])["items"]}
    assert "changed since the proposal" in by_n[pause["n"]]["detail"] and "change_ids" not in by_n[pause["n"]]
    assert by_n[paint["n"]]["detail"] and "change_ids" not in by_n[paint["n"]]
    assert by_n[budget["n"]]["change_ids"] and "applied_at" not in by_n[budget["n"]]
    assert batch_mod.apply_failed(out)
    record.check_schema("batch.v2.json", saved(ws, b["batch_id"]))


def test_a_refused_apply_ends_the_item_failed(root, api):
    b = propose(api)
    pause = first(b, "pause_keyword", text="bumper repair")
    approve(api, b["batch_id"], [pause["n"]])
    ws = sealed(root)
    acct = fake_account()
    acct.refuse[("apply", "AdGroupCriterionService")] = lambda op: True
    out = batch_mod.apply(ws, b["batch_id"], session=session_for(acct))
    assert [r["state"] for r in out["items"]] == ["failed"] and acct.status[KW] == "ENABLED"


def test_sheet_items_are_skipped_with_the_note_and_need_no_credential(root, fx):
    b = propose(fx)
    approve(fx, b["batch_id"], [1, 2])
    ws = sealed(root)
    out = batch_mod.apply(ws, b["batch_id"])  # no session, no Keychain item: nothing is sent
    assert out["items"] == [] and [s["n"] for s in out["skipped"]] == [1, 2]
    assert all(batch_mod.SHEET_NOTE in s["why"] for s in out["skipped"])
    assert [i["status"] for i in saved(ws, b["batch_id"])["items"][:2]] == ["approved", "approved"]


def test_apply_cli_exits_1_when_an_item_did_not_apply(root, api, monkeypatch, capsys):
    b = propose(api)
    pause = first(b, "pause_keyword", text="bumper repair")
    approve(api, b["batch_id"], [pause["n"]])
    sealed(root)
    acct = fake_account()
    acct.status[KW] = "PAUSED"
    monkeypatch.setattr(batch_mod, "_session", lambda ws: session_for(acct))
    code = cli.main(["actions", "apply", "--workspace", "fx", "--batch", b["batch_id"]], keychain=FakeKeychain())
    assert code == EXIT_FAIL and "drifted" in capsys.readouterr().out


def test_the_session_comes_from_the_google_ads_credential(root, api):
    item = {**CRED, "customer_id": CID, "login_customer_id": "42"}
    ws = workspace.open("fx", keychain=FakeKeychain({("mseo.fx.google_ads_api", "fx"): item}))
    session = batch_mod._session(ws)
    assert session.credential["refresh_token"] == "rt" and session.headers["login-customer-id"] == "42"


def test_a_missing_credential_is_could_not_run(root, api, capsys):
    b = propose(api)
    approve(api, b["batch_id"], [first(b, "pause_keyword")["n"]])
    code = cli.main(["actions", "apply", "--workspace", "fx", "--batch", b["batch_id"], "--dry-run"], keychain=FakeKeychain())
    assert code == EXIT_COULD_NOT_RUN and "mseo auth google-ads" in capsys.readouterr().err


def test_apply_refuses_a_v1_batch(fx):
    item = {"n": 1, "type": "pause_keyword", "target": {"campaign": "A", "text": "x"}, "before": {}, "after": {},
            "evidence": [], "expected_metric": "x", "status": "approved", "item_hash": ""}
    item["item_hash"] = batch_mod.item_hash(item)
    batch_id = "20261102T090000Z-fx-ab13"
    batch_mod.save_batch(fx, {"schema_version": "mseo.batch/1", "batch_id": batch_id, "workspace": "fx", "week": W,
                              "created": "2026-11-02T09:00:00Z", "items": [item]})
    with pytest.raises(batch_mod.BatchError, match="re-propose this batch"):
        batch_mod.apply(fx, batch_id, dry_run=True)
    assert batch_mod.load_batch(fx, batch_id)["schema_version"] == "mseo.batch/1"  # still readable as history


def test_apply_without_a_current_seal_exits_3(fx, capsys):
    b = propose(fx)
    approve(fx, b["batch_id"], [1])
    code = cli.main(["actions", "apply", "--workspace", "fx", "--batch", b["batch_id"]], keychain=FakeKeychain())
    assert code == EXIT_COULD_NOT_RUN and "seal" in capsys.readouterr().err
    code = cli.main(["actions", "apply", "--workspace", "fx", "--batch", b["batch_id"], "--dry-run", "--json"],
                    keychain=FakeKeychain())
    assert code == EXIT_OK and json.loads(capsys.readouterr().out)["skipped"][0]["n"] == 1


def test_apply_refuses_an_item_changed_after_approval(fx, monkeypatch):
    b = propose(fx)
    approve(fx, b["batch_id"], [1])
    path = fx.path("data", "batches", f"{b['batch_id']}.json")
    data = json.loads(path.read_text())
    data["items"][0]["after"] = {"tampered": True}
    data["items"][0]["item_hash"] = batch_mod.item_hash(data["items"][0])  # even a recomputed hash is refused
    path.write_text(json.dumps(data))
    with pytest.raises(batch_mod.BatchError, match="changed after its approval"):
        batch_mod.apply(fx, b["batch_id"], dry_run=True)
    monkeypatch.setattr(batch_mod, "batch_content_sha256", lambda batch: batch_mod.load_approval(fx, b["batch_id"])["batch_sha256"])
    with pytest.raises(batch_mod.BatchError, match="item 1 differs from its approval record"):
        batch_mod.apply(fx, b["batch_id"], dry_run=True)


def test_a_status_edited_to_approved_without_a_decision_applies_nothing(root, api):
    b = propose(api)
    pause = first(b, "pause_keyword", text="bumper repair")
    approve(api, b["batch_id"], [1])
    path = api.path("data", "batches", f"{b['batch_id']}.json")
    data = json.loads(path.read_text())
    data["items"][pause["n"] - 1]["status"] = "approved"  # status is outside the hash; the record is the authority
    path.write_text(json.dumps(data))
    ws = sealed(root)
    acct = fake_account()
    out = batch_mod.apply(ws, b["batch_id"], session=session_for(acct))
    assert pause["n"] not in {r["n"] for r in out["items"]} and acct.status[KW] == "ENABLED"


def test_apply_without_an_approval_is_refused(fx):
    b = propose(fx)
    with pytest.raises(batch_mod.BatchError, match="no approval"):
        batch_mod.apply(fx, b["batch_id"], dry_run=True)


def test_approval_sha_covers_the_batch_file_not_its_statuses(fx):
    b = propose(fx)
    rec = approve(fx, b["batch_id"], [1])
    path = fx.path("data", "batches", f"{b['batch_id']}.json")
    data = json.loads(path.read_text())
    assert batch_mod.batch_content_sha256(data) == rec["batch_sha256"]
    for item in data["items"]:
        item.update(status="applied", note="x", detail="y", change_ids=["c"], applied_at="2026-11-10T00:00:00Z",
                    measured={"before": {}})
    assert batch_mod.batch_content_sha256(data) == rec["batch_sha256"]
    data["week"] = "2026-W01"
    assert batch_mod.batch_content_sha256(data) != rec["batch_sha256"]
    path.write_text(json.dumps(data))
    with pytest.raises(batch_mod.BatchError, match="changed"):
        batch_mod.apply(fx, b["batch_id"], dry_run=True)


def test_approvals_dir_inside_the_workspaces_root_is_refused(fx, root, monkeypatch):
    b = propose(fx)
    for inside in (root / "fx" / ".a", root / "approvals", root):
        assert "workspaces root" in batch_mod.unsafe_location(inside)
        monkeypatch.setattr(batch_mod, "approvals_dir", lambda inside=inside: _refuse(inside))
        with pytest.raises(batch_mod.BatchError, match="workspaces root"):
            approve(fx, b["batch_id"], [1])
        with pytest.raises(batch_mod.BatchError, match="workspaces root"):
            batch_mod.apply(fx, b["batch_id"], dry_run=True)
    assert not any("approvals" in p.parts or ".a" in p.parts for p in root.rglob("*.json"))


def _refuse(folder):
    """What the real approvals_dir does with an unsafe home (tests/test_approvals_location.py covers the real one)."""
    raise batch_mod.BatchError(f"approval records cannot be kept there: {batch_mod.unsafe_location(folder)}")


def test_the_sheet_apply_path_is_gone(fx, capsys):
    """§7 Removed: the CSV writer, --confirm-pasted, `actions status` and its applied_log reading."""
    for name in ("SHEET_TAB", "CSV_COLUMNS", "guard_cell", "status", "status_lines", "script_rows", "rows_sha256",
                 "_rows", "ApprovalExists", "log_campaign", "SCRIPT_TYPES"):
        assert not hasattr(batch_mod, name), name
    code = cli.main(["actions", "apply", "--workspace", "fx", "--batch", "20260101T000000Z-fx-dead", "--confirm-pasted"],
                    keychain=FakeKeychain())
    assert code == EXIT_COULD_NOT_RUN and "confirm-pasted" in capsys.readouterr().err
    assert cli.main(["actions", "status", "--workspace", "fx", "--week", W], keychain=FakeKeychain()) == EXIT_COULD_NOT_RUN


# ------------------------------------------------------------------ only changes that can apply

def negatives_in_place(ws, *rows) -> None:
    cols = google_ads_api.fields(google_ads_api.NEGATIVES_TABLE)
    rewrite_table(ws, RUNS["fx"], google_ads_api.NEGATIVES_TABLE, [dict(zip(cols, r, strict=True)) for r in rows], cols)


def set_status(ws, batch_id, n, **fields) -> None:
    b = saved(ws, batch_id)
    next(i for i in b["items"] if i["n"] == n).update(fields)
    batch_mod.save_batch(ws, b)


@pytest.mark.parametrize("kind", ["SMART", "LOCAL_SERVICES"])
def test_no_negative_is_proposed_on_a_campaign_type_google_refuses_it_on(api, kind):
    rows = read_rows(api, RUNS["fx"], "campaigns")
    for r in rows:
        if r["campaign"] == PAINT:
            r["campaign_type"] = kind
    rewrite_table(api, RUNS["fx"], "campaigns", rows, _extra("campaigns"))
    negs = [i for i in propose(api)["items"] if i["type"] == "negative_keyword"]
    assert negs and all([c["name"] for c in i["target"]["campaigns"]] == [REPAIRS] for i in negs)
    assert {i["target"]["campaign"] for i in negs} == {REPAIRS}  # never called "all campaigns"


def test_a_seed_goes_only_to_the_campaigns_that_lack_it(api):
    negatives_in_place(api, (CAMP[0], "Free", "BROAD"), (CAMP[0], "jobs", "BROAD"), (CAMP[1], "jobs", "BROAD"),
                       (CAMP[0], "free bumper repair kit", "EXACT"))
    b = propose(api)
    negs = {i["target"]["text"]: i for i in b["items"] if i["type"] == "negative_keyword"}
    assert [c["name"] for c in negs["free"]["target"]["campaigns"]] == [PAINT]
    assert negs["free"]["before"] == {"present": False} and "note" not in negs["free"]
    assert "jobs" not in negs and "free bumper repair kit" not in negs
    assert [i["n"] for i in b["items"]] == list(range(1, len(b["items"]) + 1))


def test_a_change_google_refused_is_not_proposed_again_but_one_that_drifted_is(api):
    b = propose(api)
    refused, moved = first(b, "pause_keyword"), first(b, "negative_keyword", text="free")
    approve(api, b["batch_id"], [refused["n"], moved["n"]])
    set_status(api, b["batch_id"], refused["n"], status="invalid", detail="immutable")
    set_status(api, b["batch_id"], moved["n"], status="drifted")
    rows = read_rows(api, RUNS["fx"], "keywords")
    for r in rows:
        r["cost"] = str(float(r["cost"] or 0) + 1)  # another week's figures: still the same change
    rewrite_table(api, RUNS["fx"], "keywords", rows, _extra("keywords"))
    again = propose(api, now=LATER)["items"]
    assert refused["target"] not in [i["target"] for i in again if i["type"] == "pause_keyword"]
    assert moved["target"] in [i["target"] for i in again if i["type"] == "negative_keyword"]


def test_a_paused_campaign_with_the_same_name_changes_nothing_for_the_enabled_one(api):
    before = propose(api)["items"]
    rows = read_rows(api, RUNS["fx"], "campaigns")
    twin = {**next(r for r in rows if r["campaign"] == PAINT), "status": "PAUSED", "campaign_type": "SMART",
            "resource_name": "customers/1/campaigns/999"}
    rewrite_table(api, RUNS["fx"], "campaigns", [*rows, twin], _extra("campaigns"))
    after = propose(api, now=LATER)["items"]
    assert [(i["type"], i["target"]) for i in after] == [(i["type"], i["target"]) for i in before]


@pytest.mark.parametrize("applied,again", [("2026-10-25T12:00:00Z", True), ("2026-10-28T12:00:00Z", False), ("not a time", True),
                                           ("2026-11-09T16:00:00Z", False)])
def test_a_budget_is_raised_again_only_on_a_full_week_after_the_last_raise(api, applied, again):
    b = propose(api)
    approve(api, b["batch_id"], [first(b, "budget")["n"]])
    set_status(api, b["batch_id"], first(b, "budget")["n"], status="applied", applied_at=applied)
    assert ("budget" in types(propose(api, now=LATER))) is again


def test_a_batch_file_nobody_approved_holds_back_no_proposal(api):
    b = propose(api)
    for i in b["items"]:
        set_status(api, b["batch_id"], i["n"], status="invalid")
    set_status(api, b["batch_id"], first(b, "budget")["n"], status="applied", applied_at="2026-11-09T16:00:00Z")
    assert len(propose(api, now=LATER)["items"]) == len(b["items"])
