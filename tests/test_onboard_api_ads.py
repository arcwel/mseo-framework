"""`mseo workspace init` agrees with doctor on the Ads Scripts Sheet ID: an API Ads account reads no Sheet, so it is
neither asked for nor named as a blocker; a browser or Sheet Ads account still is."""

from __future__ import annotations

import pytest

from mseo import onboard
from tests.fakes import FakeKeychain
from tests.test_workspace_init import CREDS, SKIPS, Scripted, _raw, fresh, fx_answers  # noqa: F401 - fresh is a fixture

ADAPTER = "$.accounts.google_ads.adapter"


def _run(sets):
    p = Scripted(fx_answers() + CREDS + SKIPS)
    result = onboard.run("fz", p, FakeKeychain(), sets=sets, out=lambda *_: None)
    asked = any("scripts_sheet_id" in a for a, _ in p.asked)
    blocked = any("scripts_sheet_id" in n and "Google Ads pull" in n for n in result["notes"])
    return result, asked, blocked


def test_an_api_ads_account_is_not_asked_for_the_sheet_and_not_blocked(fresh):
    result, asked, blocked = _run([f"{ADAPTER}=api"])
    assert _raw(fresh)["accounts"]["google_ads"]["adapter"] == "api"
    assert not asked, "the Google Ads API reads no Sheet: onboard must not ask for its ID"
    assert not blocked, result["notes"]
    assert "$.accounts.google_ads.scripts_sheet_id" not in result["needed"]


@pytest.mark.parametrize("sets", [[], [f"{ADAPTER}=browser"]], ids=["no adapter", "browser adapter"])
def test_a_non_api_ads_account_is_still_asked_and_a_skip_still_blocks(fresh, sets):
    _, asked, blocked = _run(sets)
    assert asked and blocked


def test_a_disabled_ads_account_is_not_asked_for_the_sheet(fresh):
    """doctor skips a disabled source's Sheet check, so the wizard does not ask or block on it either."""
    import json
    raw = _raw(fresh)
    raw["accounts"]["google_ads"]["enabled"] = False
    (fresh / "customer.json").write_text(json.dumps(raw, indent=2))
    result, asked, blocked = _run([])
    assert not asked and not blocked, result["notes"]
