"""mseo.sources: the source registry, companions, account lookup through a parent, and the config checks seal and
doctor share."""

import subprocess
import sys

import pytest

from mseo import sources, workspace
from mseo.sources import COMPANIONS, REGISTRY, ConfigProblem, Source
from mseo.workspace import ConfigInvalid
from tests.conftest import FRAMEWORK, FX, edit_config

OPENID = ("openid", "email")


def test_registry_has_the_six_sources():
    assert set(REGISTRY) == {"google_ads", "ga4", "search_console", "business_profile", "open_seo", "ai_visibility"}
    for name, src in REGISTRY.items():
        assert isinstance(src, Source) and src.name == name


@pytest.mark.parametrize("name,requires,credential,scope,report,fallback,parent", [
    ("google_ads", ("accounts.google_ads.id",), "google_ads_api", "https://www.googleapis.com/auth/adwords",
     "required", set(), None),
    ("ga4", ("accounts.ga4.id",), "google_oauth", "https://www.googleapis.com/auth/analytics.readonly",
     "required", set(), None),
    ("search_console", ("accounts.search_console.id",), "google_oauth",
     "https://www.googleapis.com/auth/webmasters.readonly", "required", set(), None),
    ("business_profile", ("accounts.business_profile.id",), "google_business_api",
     "https://www.googleapis.com/auth/business.manage", "optional", set(), None),
    ("open_seo", ("accounts.open_seo.id",), None, None, "optional", set(), None),
    ("ai_visibility", ("accounts.open_seo.id",), None, None, "optional", set(), "open_seo"),
])
def test_registry_rows(name, requires, credential, scope, report, fallback, parent):
    src = REGISTRY[name]
    assert src.requires == requires
    assert src.credential == credential
    assert src.fresh_days == 8
    assert src.report == report
    assert src.fallback == frozenset(fallback)
    assert src.parent == parent
    if scope is None:
        assert src.scopes == ()
    else:
        assert src.scopes == (scope, *OPENID)


def test_registry_is_frozen():
    with pytest.raises(AttributeError):
        REGISTRY["ga4"].fresh_days = 1  # type: ignore[misc]


def test_ga4_and_search_console_share_one_credential():
    assert REGISTRY["ga4"].credential == REGISTRY["search_console"].credential


def test_reasons():
    assert sources.API_ERROR_REASONS == ("api_disabled", "quota", "transient", "auth", "access", "wrong_account",
                                         "other")
    assert sources.FALLBACK_REASONS == ()  # sealed workspaces are API-only (2026-11-28): nothing falls back
    assert sources.UNAVAILABLE_REASONS == ("api_disabled", "quota")
    for src in REGISTRY.values():
        assert src.fallback == frozenset()


def test_companions():
    assert COMPANIONS == {"ai_visibility": "open_seo"}
    for child, parent in COMPANIONS.items():
        assert REGISTRY[child].parent == parent


def test_week_reads_companions_from_sources():
    from mseo import week

    assert week.COMPANIONS is COMPANIONS


def test_has_api():
    assert {s for s in REGISTRY if sources.has_api(s)} == {"google_ads", "ga4", "search_console", "business_profile"}
    assert not sources.has_api("gmail")


def test_importing_sources_loads_no_other_mseo_module():
    code = ("import sys, mseo.sources; "
            "print(sorted(m for m in sys.modules if m.startswith('mseo') and m not in ('mseo', 'mseo.sources')))")
    out = subprocess.run([sys.executable, "-c", code], cwd=FRAMEWORK, capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"


# ---------------------------------------------------------------- account_for

def test_account_for_own_account(root):
    ws = workspace.open("fx")
    assert sources.account_for(ws, "ga4") == FX["accounts"]["ga4"]["id"]


def test_account_for_companion_goes_through_parent(root):
    ws = workspace.open("fx")
    assert "ai_visibility" not in FX["accounts"]
    assert sources.account_for(ws, "ai_visibility") == FX["accounts"]["open_seo"]["id"]


def test_account_for_missing_names_the_path(root):
    edit_config(root, "fx", lambda c: c["accounts"].pop("open_seo"))
    ws = workspace.open("fx")
    with pytest.raises(ConfigInvalid, match=r"accounts\.open_seo\.id"):
        sources.account_for(ws, "ai_visibility")
    with pytest.raises(ConfigInvalid, match=r"accounts\.open_seo\.id"):
        sources.account_for(ws, "open_seo")


# ---------------------------------------------------------------- check_config

def _clean(c):
    for name, acct in c["accounts"].items():
        if name.startswith("_"):
            continue
        acct["check"] = "auto"
        acct["adapter"] = "api" if sources.has_api(name) or name == "open_seo" else "browser"


def _problems(root, change=None):
    def both(c):
        _clean(c)
        if change:
            change(c)
    edit_config(root, "fx", both)
    return sources.check_config(workspace.open("fx"))


def test_check_config_clean(root):
    assert _problems(root) == []


def test_problem_shape(root):
    probs = _problems(root, lambda c: c["accounts"]["ga4"].update(check="manual"))
    assert len(probs) == 1
    p = probs[0]
    assert isinstance(p, ConfigProblem)
    assert p.source == "ga4" and p.field == "accounts.ga4.check"
    assert "manual" in p.problem and "auto" in p.fix


def test_check_config_flags_missing_requires(root):
    edit_config(root, "fx", _clean)
    ws = workspace.open("fx")
    accounts = {k: dict(v) for k, v in ws.config["accounts"].items()}
    accounts["search_console"].pop("id")  # the schema refuses this on open; check_config must still name it
    probs = sources.check_config(_FakeWs(accounts, enabled=["search_console"]))
    assert [(p.source, p.field) for p in probs] == [("search_console", "accounts.search_console.id")]
    assert "missing" in probs[0].problem


def test_check_config_flags_missing_parent_of_enabled_companion(root):
    edit_config(root, "fx", _clean)
    ws = workspace.open("fx")
    accounts = dict(ws.config["accounts"])
    accounts.pop("open_seo")
    fake = _FakeWs(accounts, enabled=["ai_visibility"])
    probs = sources.check_config(fake)
    assert [(p.source, p.field) for p in probs] == [("ai_visibility", "accounts.open_seo.id")]
    assert "accounts.open_seo.id" in probs[0].fix


class _FakeWs:
    def __init__(self, accounts, enabled):
        self.config = {"accounts": accounts}
        self._enabled = enabled

    def enabled_sources(self):
        return list(self._enabled)


def test_check_config_flags_empty_requires_value(root):
    edit_config(root, "fx", _clean)
    ws = workspace.open("fx")
    accounts = {k: dict(v) for k, v in ws.config["accounts"].items()}
    accounts["ga4"]["id"] = "  "
    probs = sources.check_config(_FakeWs(accounts, enabled=["ga4"]))
    assert [(p.source, p.field) for p in probs] == [("ga4", "accounts.ga4.id")]


def test_check_config_google_ads_id_must_be_ten_digits(root):
    probs = _problems(root, lambda c: c["accounts"]["google_ads"].update(id="123-456"))
    assert [(p.source, p.field) for p in probs] == [("google_ads", "accounts.google_ads.id")]
    assert "10 digits" in probs[0].problem


def test_check_config_flags_manual_check(root):
    probs = _problems(root, lambda c: c["accounts"]["open_seo"].update(check="manual"))
    assert [(p.source, p.field) for p in probs] == [("open_seo", "accounts.open_seo.check")]


@pytest.mark.parametrize("adapter", ["export", "browser"])
def test_check_config_flags_non_api_adapter_on_api_source(root, adapter):
    probs = _problems(root, lambda c: c["accounts"]["business_profile"].update(adapter=adapter))
    assert [(p.source, p.field) for p in probs] == [("business_profile", "accounts.business_profile.adapter")]
    assert probs[0].fix == "set accounts.business_profile.adapter to api"


def test_api_false_no_longer_exempts_the_adapter_check(root):
    """Sealed workspaces are API-only (2026-11-28): `api: false` is itself refused, and so is the browser adapter."""
    def change(c):
        c["accounts"]["business_profile"].update(adapter="browser", api=False)
    assert [p.field for p in _problems(root, change)] == ["accounts.business_profile.api",
                                                         "accounts.business_profile.adapter"]


def test_adapter_on_source_without_api_adapter_is_not_flagged(root):
    assert _problems(root, lambda c: c["accounts"]["open_seo"].update(adapter="browser")) == []


def test_disabled_source_is_not_checked(root):
    def change(c):
        c["accounts"]["ga4"].update(check="manual", enabled=False)
    assert _problems(root, change) == []


def test_unknown_source_is_not_checked(root):
    assert _problems(root, lambda c: c["accounts"].update(gmail={"id": "x", "check": "manual"})) == []


def test_fixture_as_shipped_has_no_problems(root):
    """fx ships every Google source on `adapter: api` with no manual check: seal has nothing to name."""
    assert sources.check_config(workspace.open("fx")) == []
