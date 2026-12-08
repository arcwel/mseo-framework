"""Audit 1.3.0 follow-ups that cross two fixes: the operator's report email knows the workspace's own site, and the
customer schema refuses an encoded-word address as early as the delivery settings do."""
import types

import jsonschema
import pytest

from mseo import watchdog, workspace

CFG = {"from": "ops@example.com", "to": "ops@example.com", "host": "smtp.example.com", "port": 587}
OUT = {"job_id": "20261102T060000Z-fx-weekly", "status": "ok"}


def _ws(site):
    return types.SimpleNamespace(slug="fx", test_day=None, config={"business": {"site": site}})


def _html(msg):
    return msg.get_body(("html",)).get_content()


def test_the_operators_report_email_keeps_the_short_label_for_the_workspaces_own_pages():
    text = "See https://body-shop.example/services/dent-repair and https://evil.example/fx/monthly-report today."
    html = _html(watchdog.compose_report(CFG, _ws("https://body-shop.example/"), OUT, "2026-W45", text))
    assert ">dent-repair</a>" in html
    assert "evil.example" in html.split('href="https://evil.example/fx/monthly-report"', 1)[1].split("</a>", 1)[0]


def test_the_operators_report_email_shows_every_host_when_the_workspace_has_no_site():
    text = "See https://body-shop.example/services/dent-repair today."
    html = _html(watchdog.compose_report(CFG, _ws(""), OUT, "2026-W45", text))
    assert ">dent-repair</a>" not in html
    assert "body-shop.example" in html.split('href="https://body-shop.example/services/dent-repair"', 1)[1].split("</a>", 1)[0]


@pytest.mark.parametrize("address", ["=?utf-8?q?thief=40evil.example=2c?=@example.com", "a=?b@example.com"])
def test_the_customer_schema_refuses_an_encoded_word_address(address):
    schema = workspace.load_schema(2)
    rule = {"$ref": "#/$defs/email", "$defs": schema["$defs"]}
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(address, rule)


@pytest.mark.parametrize("address", ["owner@example.com", "first.last+tag@mail.example.com", "a=b@example.com"])
def test_the_customer_schema_still_accepts_a_plain_address(address):
    schema = workspace.load_schema(2)
    jsonschema.validate(address, {"$ref": "#/$defs/email", "$defs": schema["$defs"]})
