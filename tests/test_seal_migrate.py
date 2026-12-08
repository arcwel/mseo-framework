"""The one-time /1 -> /2 seal migration (weekly resilience, Stage B, section 4.4)."""

from __future__ import annotations

import json

from mseo import seal
from tests.conftest import edit_config
from tests.test_seal_scope import SEALED_EDITS, _open, as_v1, chrome_state, sealed  # noqa: F401 - fixture


def _settings(ws) -> dict:
    return {name: ws.path(".claude", name).read_bytes() for name in ("settings.json", seal.PULL_SETTINGS)
            if ws.path(".claude", name).exists()}


def test_a_matching_v1_record_becomes_v2_and_keeps_the_live_test(root, chrome_state):
    ws = sealed(root, chrome_state)
    old = as_v1(ws)
    settings = _settings(ws)
    assert seal.migrate_if_v1(_open()) is True
    new = json.loads(ws.path(".mseo", "seal.json").read_text())
    assert new["schema"] == seal.SEAL_SCHEMA
    assert new["security_values"] == seal.security_values(ws)
    assert {k: v for k, v in new.items() if k not in ("schema", "security_values", "security_sha256")} == \
        {k: v for k, v in old.items() if k != "schema"}
    assert new["live_test"] == old["live_test"] and new["pull_test"] == old["pull_test"]
    assert _settings(ws) == settings
    assert ws.path(".mseo", "sealed", "facts.json").read_bytes() == ws.file("facts").read_bytes()
    assert seal.check_seal(_open(), scope="pull") == [] and seal.check_seal(_open(), scope="strict") == []


def test_a_mismatching_v1_record_is_left_alone_and_stays_stale(root, chrome_state):
    ws = sealed(root, chrome_state)
    old = as_v1(ws)
    edit_config(root, "fx", SEALED_EDITS["accounts.*.id"])
    assert seal.migrate_if_v1(_open()) is False
    assert json.loads(ws.path(".mseo", "seal.json").read_text()) == old
    assert not ws.path(".mseo", "sealed", "facts.json").exists()
    assert any("predates the security hash" in p for p in seal.check_seal(_open(), scope="pull"))


def test_an_unsealed_edit_also_blocks_the_migration(root, chrome_state):
    """A /1 record has no security values to compare, so only a whole-file match is safe to migrate."""
    ws = sealed(root, chrome_state)
    as_v1(ws)
    edit_config(root, "fx", lambda c: c["schedule"]["weekly"].update(time="07:30"))
    assert seal.migrate_if_v1(_open()) is False


def test_a_v2_record_and_a_missing_seal_are_not_migrated(root, chrome_state):
    assert seal.migrate_if_v1(_open()) is False
    ws = sealed(root, chrome_state)
    before = ws.path(".mseo", "seal.json").read_bytes()
    assert seal.migrate_if_v1(_open()) is False
    assert ws.path(".mseo", "seal.json").read_bytes() == before


def test_non_utf8_facts_refuse_the_migration(root, chrome_state):
    import pytest

    ws = sealed(root, chrome_state)
    record = as_v1(ws)
    facts = ws.file("facts")
    facts.write_bytes(b'{"claims": ["\xff"]}')
    record["facts_sha256"] = seal.sha256_file(facts)  # still matching: only the encoding is wrong
    ws.path(".mseo", "seal.json").write_text(json.dumps(record))
    with pytest.raises(seal.StaleSeal, match="UTF-8"):
        seal.migrate_if_v1(_open())
    assert json.loads(ws.path(".mseo", "seal.json").read_text()) == record
    assert not ws.path(".mseo", "sealed", "facts.json").exists()


def test_the_facts_copy_is_byte_for_byte(root, chrome_state):
    facts = root / "fx" / "facts.json"
    facts.write_bytes(facts.read_bytes().replace(b"\n", b"\r\n"))
    ws = sealed(root, chrome_state)
    assert ws.path(".mseo", "sealed", "facts.json").read_bytes() == facts.read_bytes()
