"""The two seal scopes (weekly resilience, Stage B, section 4.1-4.2 and 4.4): an unsealed customer.json edit leaves the
pull seal current and makes the strict seal stale (CUJ 3); an x-sealed edit or a facts edit makes both stale (CUJ 4)."""

from __future__ import annotations

import inspect
import json
import shutil

import pytest

from mseo import seal, workspace
from tests.conftest import FX, FY, edit_config
from tests.fakes import FakeKeychain
from tests.test_seal import WP_ITEM, passing_live_test

PASS = {"status": "pass", "rows": []}
SCHEMA = workspace.load_schema(2)


@pytest.fixture
def chrome_state(tmp_path):
    path = tmp_path / "Local State"
    path.write_text(json.dumps({"profile": {"info_cache": {"Profile 3": {"name": "mseo-fx"}}}}))
    return path


def _open():
    return workspace.open("fx", keychain=FakeKeychain({WP_ITEM: {"site": FX["cms"]["site"], "user": "u",
                                                                 "app_password": "p"}}))


def sealed(root, chrome_state):
    ws = _open()
    res = seal.seal(ws, live_test=passing_live_test, pull_test=lambda *_: PASS, sync=None, chrome_state=chrome_state)
    assert res.code == 0, res.messages
    return ws


def both(ws=None):
    ws = ws or _open()
    return seal.check_seal(ws, scope="pull"), seal.check_seal(ws, scope="strict")


# ------------------------------------------------------------------ the walker (file 9)

def test_marked_paths_stop_at_a_marked_object():
    paths = workspace.marked_paths(SCHEMA, "x-sealed", stop_at_mark=True)
    assert "accounts.*.identity_override" in paths
    assert not any(p.startswith("accounts.*.identity_override.") for p in paths)


def test_marked_values_take_any_type_and_expand_star_to_present_keys():
    config = {"accounts": {"ga4": {"id": "1", "enabled": False, "identity_override": {"email": "a@b.example"}},
                           "_note": {"id": "comment"}},
              "identity": {"email": "x@y.example", "allow_shared": False}}
    values = dict(workspace.marked_values(config, SCHEMA, "x-sealed", strings_only=False))
    assert values["accounts.ga4.id"] == "1" and values["accounts.ga4.enabled"] is False
    assert values["accounts.ga4.identity_override"] == {"email": "a@b.example"}
    assert values["identity.allow_shared"] is False
    assert not any(k.startswith("accounts._note") for k in values)
    assert "accounts.ga4.adapter" not in values  # absent from the file: left out, not defaulted


def test_the_identifying_wrappers_keep_todays_behavior():
    assert workspace.identifying_paths(SCHEMA) == workspace.marked_paths(SCHEMA, "x-identifying", stop_at_mark=False)
    assert ("identity.email", FX["identity"]["email"]) in workspace.identifying_values(FX, SCHEMA)
    assert all(isinstance(v, str) for _, v in workspace.identifying_values(FX, SCHEMA))


# Every field identity_for, _identifiers and ws.account read (section 4.2). Kept as a literal list on purpose: a new
# read in those functions must be added here and marked x-sealed in the schema.
READ_BY_IDENTITY_FUNCTIONS = (
    "identity.email", "identity.chrome_profile", "identity.chrome_device", "identity.allow_shared",
    "accounts.*.id", "accounts.*.scripts_sheet_id", "accounts.*.identity_override", "business.site", "cms.site",
)
SEALED = READ_BY_IDENTITY_FUNCTIONS + ("accounts.*.check", "accounts.*.enabled", "accounts.*.adapter", "accounts.*.api",
                                           "files.facts", "delivery.recipients")


def test_every_field_the_identity_functions_read_is_sealed():
    paths = workspace.marked_paths(SCHEMA, "x-sealed", stop_at_mark=True)
    assert set(SEALED) <= set(paths), sorted(set(SEALED) - set(paths))
    assert set(paths) == set(SEALED), "a newly sealed field also belongs in this test's list"


def test_security_values_come_from_the_raw_file_not_the_filled_config(root):
    values = seal.security_values(_open())
    assert values["accounts.ga4.id"] == FX["accounts"]["ga4"]["id"]
    assert "accounts.ga4.enabled" not in values  # filled in as a default by ws.config, absent from customer.json
    assert values["accounts.open_seo.adapter"] == "api"
    assert len(seal.security_sha256(values)) == 64


# ------------------------------------------------------------------ CUJ 3: unsealed edits

@pytest.mark.parametrize("change", [
    lambda c: c["schedule"]["weekly"].update(time="07:30"),
    lambda c: c["content"]["wording"]["never"].append(r"\bcheapest\b"),
    lambda c: c["business"].update(name=FX["business"]["name"] + " West"),
], ids=["schedule", "wording rule", "business name"])
def test_an_unsealed_edit_keeps_the_pull_seal_and_stales_the_strict_one(root, chrome_state, change):
    sealed(root, chrome_state)
    edit_config(root, "fx", change)
    pull, strict = both()
    assert pull == []
    assert any("customer.json changed" in p for p in strict), strict


# ------------------------------------------------------------------ CUJ 4: sealed edits

def _override(c):
    c["accounts"]["business_profile"]["identity_override"] = {
        "email": "operator@agency.example", "chrome_profile": "Default", "allow_shared": True, "temporary": True,
        "until": "2026-12-31"}


SEALED_EDITS = {
    "identity.email": lambda c: c["identity"].update(email="agent-fx2@agency.example"),
    "identity.chrome_profile": lambda c: c["identity"].update(chrome_profile="mseo-fx-2"),
    "identity.chrome_device": lambda c: c["identity"].update(chrome_device="0f0f0f0f-1111-4222-8333-444455556677"),
    "identity.allow_shared": lambda c: c["identity"].update(allow_shared=True),
    "accounts.*.id": lambda c: c["accounts"]["ga4"].update(id=FY["accounts"]["ga4"]["id"]),
    "accounts.*.scripts_sheet_id": lambda c: c["accounts"]["google_ads"].update(scripts_sheet_id="S" * 30),
    "accounts.*.identity_override": _override,
    "accounts.*.check": lambda c: c["accounts"]["ga4"].update(check="manual"),
    "accounts.*.enabled": lambda c: c["accounts"]["ga4"].update(enabled=False),
    "accounts.*.adapter": lambda c: c["accounts"]["ga4"].update(adapter="browser"),
    "accounts.*.api": lambda c: c["accounts"]["ga4"].update(api=False),
    "business.site": lambda c: (c["business"].update(site="https://other-shop.test"),
                                c["cms"].update(allow_other_site=True)),
    "cms.site": lambda c: c["cms"].update(site="https://other-shop.test", allow_other_site=True),
    "files.facts": lambda c: c["files"].update(facts="facts-2.json"),
    "delivery.recipients": lambda c: c.__setitem__("delivery", {"recipients": ["owner@example.com"]}),
}


def test_the_sealed_edits_cover_every_sealed_field():
    assert set(SEALED_EDITS) == set(SEALED)


@pytest.mark.parametrize("field", sorted(SEALED_EDITS))
def test_a_sealed_edit_stales_both_scopes(root, chrome_state, field):
    sealed(root, chrome_state)
    shutil.copy(root / "fx" / "facts.json", root / "fx" / "facts-2.json")  # same content: only the path differs
    edit_config(root, "fx", SEALED_EDITS[field])
    pull, strict = both()
    assert any("security fields" in p for p in pull), pull
    assert any("security fields" in p for p in strict), strict


def test_the_problem_names_the_changed_path_but_not_its_value(root, chrome_state):
    sealed(root, chrome_state)
    edit_config(root, "fx", SEALED_EDITS["accounts.*.id"])
    pull, _ = both()
    line = next(p for p in pull if "security fields" in p)
    assert "accounts.ga4.id" in line and FY["accounts"]["ga4"]["id"] not in line
    assert "--approve" in line


def test_a_facts_edit_stales_both_scopes(root, chrome_state):
    sealed(root, chrome_state)
    facts = root / "fx" / FX["files"]["facts"]
    data = json.loads(facts.read_text())
    data["claims"].append("a claim the agent added")
    facts.write_text(json.dumps(data))
    for problems in both():
        assert any(FX["files"]["facts"] in p and "changed" in p for p in problems), problems


def test_the_pull_scope_needs_a_passing_pull_test(dormant_browser, root, chrome_state):
    """A browser workspace (dormant code: no seal reaches one since 2026-11-28); an API-only one has no pull test."""
    from tests.conftest import browser_only

    edit_config(root, "fx", browser_only)
    ws = _open()
    seal.seal(ws, live_test=passing_live_test, sync=None, chrome_state=chrome_state)  # pull test skipped
    pull, strict = both(ws)
    assert any("pull test did not pass" in p and "--pull-test" in p for p in pull), pull
    assert strict == []
    with pytest.raises(seal.StaleSeal, match="pull test"):
        seal.require_pull_ready(ws)


def test_the_seal_copies_the_facts_and_records_the_security_values(root, chrome_state):
    ws = sealed(root, chrome_state)
    record = json.loads(ws.path(".mseo", "seal.json").read_text())
    assert record["schema"] == "mseo.seal/3"
    assert record["security_values"] == seal.security_values(ws)
    assert record["security_sha256"] == seal.security_sha256(record["security_values"])
    assert ws.path(".mseo", "sealed", "facts.json").read_bytes() == ws.file("facts").read_bytes()


# ------------------------------------------------------------------ the strict callers (file 11)

def test_publish_wordpress_and_ads_batch_stay_on_the_strict_scope(root, chrome_state):
    from mseo import publish
    from mseo.ads import batch
    from mseo.cms import wordpress

    for module in (publish, wordpress, batch):
        calls = [line for line in inspect.getsource(module).splitlines() if "require_current(" in line]
        assert calls and all("require_current(ws)" in line for line in calls), (module.__name__, calls)
    sealed(root, chrome_state)
    edit_config(root, "fx", lambda c: c["schedule"]["weekly"].update(time="07:30"))
    with pytest.raises(seal.StaleSeal, match="customer.json changed"):
        seal.require_current(_open())
    seal.require_pull_ready(_open())  # the same edit leaves a pull free to run


# ------------------------------------------------------------------ a /1 record (section 4.4)

def as_v1(ws) -> dict:
    path = ws.path(".mseo", "seal.json")
    record = json.loads(path.read_text())
    record["schema"] = "mseo.seal/1"
    for key in ("security_values", "security_sha256", "approved_at"):
        record.pop(key, None)
    path.write_text(json.dumps(record))
    ws.path(".mseo", "sealed", "facts.json").unlink()
    return record


def test_a_matching_v1_record_is_current_for_both_scopes(root, chrome_state):
    ws = sealed(root, chrome_state)
    as_v1(ws)
    assert both() == ([], [])


@pytest.mark.parametrize("change", [lambda c: c["schedule"]["weekly"].update(time="07:30"),
                                    SEALED_EDITS["accounts.*.id"]], ids=["unsealed", "sealed"])
def test_a_v1_record_that_no_longer_matches_predates_the_security_hash(root, chrome_state, change):
    ws = sealed(root, chrome_state)
    as_v1(ws)
    edit_config(root, "fx", change)
    for problems in both():
        assert any("the seal predates the security hash: run mseo workspace seal" in p and "--approve" in p
                   for p in problems), problems


def test_check_seal_never_writes(root, chrome_state):
    ws = sealed(root, chrome_state)
    record = as_v1(ws)
    both()
    assert json.loads(ws.path(".mseo", "seal.json").read_text()) == record
    assert not ws.path(".mseo", "sealed", "facts.json").exists()


# ------------------------------------------------------------------ a facts file outside the workspace

def test_a_symlinked_facts_file_reads_as_missing(root, chrome_state, tmp_path):
    ws = sealed(root, chrome_state)
    outside = tmp_path / "outside-facts.json"
    outside.write_bytes(ws.file("facts").read_bytes())
    ws.file("facts").unlink()
    (root / "fx" / "facts.json").symlink_to(outside)
    for problems in both():
        assert any("changed since the seal (or is missing)" in p for p in problems), problems
    with pytest.raises(seal.StaleSeal):
        seal.require_pull_ready(_open())


def test_pull_reports_a_symlinked_facts_file_without_a_traceback(root, chrome_state, tmp_path, capsys):
    from mseo import cli

    ws = sealed(root, chrome_state)
    outside = tmp_path / "outside-facts.json"
    outside.write_bytes(ws.file("facts").read_bytes())
    ws.file("facts").unlink()
    (root / "fx" / "facts.json").symlink_to(outside)
    code = cli.main(["pull", "--workspace", "fx", "--source", "ga4", "--week", "2026-W44"], keychain=FakeKeychain())
    captured = capsys.readouterr()
    assert code == 3 and "Traceback" not in captured.out + captured.err
    assert "missing" in captured.out + captured.err or "outside" in captured.out + captured.err
