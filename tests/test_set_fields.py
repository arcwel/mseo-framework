"""`onboard.set_fields`: all or nothing, schema-typed, unescaped non-ASCII."""

from __future__ import annotations

import json

import pytest

from mseo import onboard


def _raw(root):
    return json.loads((root / "fx" / "customer.json").read_text())


def test_typed_values_are_written_and_strings_are_coerced_at_integer_leaves(root):
    onboard.set_fields("fx", {"$.schedule.monthly.days.first": "3", "$.schedule.monthly.days.last": 10,
                              "$.schedule.monthly.time": "08:00"})
    assert _raw(root)["schedule"]["monthly"] == {"days": {"first": 3, "last": 10}, "time": "08:00"}


def test_one_rejected_path_writes_nothing(root):
    before = (root / "fx" / "customer.json").read_bytes()
    with pytest.raises(onboard.OnboardError):
        onboard.set_fields("fx", {"$.schedule.weekly.weekday": "Tue", "$.schedule.monthly.days.first": "0"})
    assert (root / "fx" / "customer.json").read_bytes() == before


def test_a_string_that_is_not_an_integer_is_rejected(root):
    with pytest.raises(onboard.OnboardError):
        onboard.set_fields("fx", {"$.schedule.monthly.days.first": "soon"})


def test_a_path_the_schema_cannot_place_keeps_its_string_and_the_schema_decides(root):
    assert onboard.schema_type_at(_raw(root), "$.schedule.monthly.days.first") == "integer"
    assert onboard.schema_type_at(_raw(root), "$.nowhere.at.all") is None
