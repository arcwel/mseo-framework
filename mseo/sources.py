"""The source registry: one entry per source, the single list seal, doctor, the run-start checks, the freshness gate
and the watchdog read to decide what "ready" means (design api-first-automation section 1).

Every value is a literal and this module imports no other mseo module when it loads, so anything may import it
without an import cycle. `ConfigInvalid` is imported inside the one function that raises it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal, NamedTuple

_SCOPE = "https://www.googleapis.com/auth/"
_OPENID = ("openid", "email")  # every Google consent also asks for these, to learn which account signed in
# No API error sends a pull to the browser any more: sealed workspaces are API-only (operator decision 2026-11-28,
# docs/egm/sealed-agent-api-only). A disabled API or a spent quota is the stop class api_unavailable instead.
_API_FALLBACK: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Source:
    name: str
    requires: tuple[str, ...]  # dotted customer.json paths that must hold a value
    credential: str | None  # Keychain source name: item mseo.<slug>.<credential>; None for no Google API
    scopes: tuple[str, ...]
    fresh_days: int  # newest data older than this is stale (the watchdog reads fresh_days from here)
    report: Literal["required", "optional"]
    fallback: frozenset[str]  # API error reasons that send the pull to the browser
    parent: str | None  # a companion has no account of its own: it reads its parent's


REGISTRY: dict[str, Source] = {
    "google_ads": Source("google_ads", ("accounts.google_ads.id",), "google_ads_api",
                         (_SCOPE + "adwords", *_OPENID), 8, "required", _API_FALLBACK, None),
    "ga4": Source("ga4", ("accounts.ga4.id",), "google_oauth",
                  (_SCOPE + "analytics.readonly", *_OPENID), 8, "required", _API_FALLBACK, None),
    "search_console": Source("search_console", ("accounts.search_console.id",), "google_oauth",
                             (_SCOPE + "webmasters.readonly", *_OPENID), 8, "required", _API_FALLBACK, None),
    "business_profile": Source("business_profile", ("accounts.business_profile.id",), "google_business_api",
                               (_SCOPE + "business.manage", *_OPENID), 8, "optional", _API_FALLBACK, None),
    "open_seo": Source("open_seo", ("accounts.open_seo.id",), None, (), 8, "optional", frozenset(), None),
    "ai_visibility": Source("ai_visibility", ("accounts.open_seo.id",), None, (), 8, "optional", frozenset(),
                            "open_seo"),
}

# Sources with no account of their own: pulled whenever their parent account is enabled (the AI tracker lives in the
# OpenSEO project).
COMPANIONS = {"ai_visibility": "open_seo"}

API_ERROR_REASONS = ("api_disabled", "quota", "transient", "auth", "access", "wrong_account", "other")
UNAVAILABLE_REASONS = ("api_disabled", "quota")  # the API error reasons that are class api_unavailable
FALLBACK_REASONS: tuple[str, ...] = ()  # once api_disabled and quota; no reason falls back now

# Value rules beyond "present", keyed by requires path.
_VALUE_RULES = {"accounts.google_ads.id": (re.compile(r"^\d{3}-?\d{3}-?\d{4}$"), "is not 10 digits")}


class ConfigProblem(NamedTuple):
    source: str
    field: str  # dotted customer.json path
    problem: str
    fix: str


def has_api(source: str) -> bool:
    """True when `source` has a Google API adapter (it carries a credential)."""
    src = REGISTRY.get(source)
    return src is not None and src.credential is not None


def _get(config, path: str):
    node = config
    for part in path.split("."):
        if not hasattr(node, "get"):
            return None
        node = node.get(part)
        if node is None:
            return None
    return node


def account_for(ws, source: str) -> str:
    """The account ID `source` pulls, read through its parent for a companion. ConfigInvalid names the missing path."""
    owner = REGISTRY[source].parent if source in REGISTRY else None
    owner = owner or COMPANIONS.get(source, source)
    path = f"accounts.{owner}.id"
    value = _get(ws.config, path)
    if not isinstance(value, str) or not value.strip():
        from mseo.workspace import ConfigInvalid

        raise ConfigInvalid(f"workspace {getattr(ws, 'slug', '?')} has no {path} (needed by {source})")
    return value


def _checked_sources(ws) -> list[str]:
    """Registry sources the workspace pulls: its enabled accounts plus each companion of an enabled parent."""
    enabled = list(ws.enabled_sources())
    enabled += [c for c, parent in COMPANIONS.items() if parent in enabled and c not in enabled]
    return [s for s in REGISTRY if s in enabled]


BROWSER_ADAPTERS = ("browser", "export")
DEFAULT_ADAPTER = "browser"  # customer.v2.json: an account with no adapter is a browser one


def browser_sources(ws) -> list[str]:
    """The enabled sources (companions included) that would use the browser, in registry order: a source with a Google
    API adapter whose account says `api: false` or whose adapter is not `api` (a missing one is the schema default,
    `browser`). OpenSEO and its companion are a local CLI and never use the browser. The one answer to "is this
    workspace browser-based?" (design sealed-agent-api-only, M1): an API-only workspace returns []."""
    accounts = ws.config.get("accounts") or {}
    out = []
    for name in _checked_sources(ws):
        if not has_api(name) or REGISTRY[name].parent:
            continue
        acct = accounts.get(name) or {}
        if acct.get("api") is False or acct.get("adapter", DEFAULT_ADAPTER) != "api":
            out.append(name)
    return out


def check_config(ws) -> list[ConfigProblem]:
    """Every problem that stops a seal, in registry order: a missing (or malformed) `requires` path, `check: manual`,
    and any browser path (`browser_sources`): `api: false`, or an adapter other than `api`. Sealed workspaces are
    API-only (operator decision 2026-11-28, docs/egm/sealed-agent-api-only): there is no Chrome-enabled class, so this
    holds for every workspace on the install. The browser code stays, unreachable from a seal."""
    problems: list[ConfigProblem] = []
    accounts = ws.config.get("accounts") or {}
    api_only: dict[str, list[ConfigProblem]] = {}
    for p in api_only_problems(ws):
        api_only.setdefault(p.source, []).append(p)
    for name in _checked_sources(ws):
        src = REGISTRY[name]
        for path in src.requires:
            value = _get(ws.config, path)
            if not isinstance(value, str) or not value.strip():
                problems.append(ConfigProblem(name, path, "missing", f"set {path} in customer.json"))
                continue
            rule = _VALUE_RULES.get(path)
            if rule and not rule[0].fullmatch(value.strip()):
                problems.append(ConfigProblem(name, path, f"{value!r} {rule[1]}",
                                              f"set {path} to the 10-digit customer ID shown in Google Ads"))
        if src.parent:
            continue  # a companion has no account entry of its own: nothing else to check
        acct = accounts.get(name) or {}
        if acct.get("check") == "manual":
            problems.append(ConfigProblem(name, f"accounts.{name}.check", "check is manual",
                                          f"set accounts.{name}.check to auto"))
        problems += api_only.get(name, [])
    return problems


def api_only_problems(ws) -> list[ConfigProblem]:
    """One problem per browser path of each `browser_sources` entry: `api: false`, and an adapter other than `api`."""
    accounts = ws.config.get("accounts") or {}
    problems: list[ConfigProblem] = []
    for name in browser_sources(ws):
        acct = accounts.get(name) or {}
        if acct.get("api") is False:
            problems.append(ConfigProblem(
                name, f"accounts.{name}.api", "api is false, but sealed workspaces are API-only (no browser)",
                f"remove accounts.{name}.api (it defaults to true) and set accounts.{name}.adapter to api"))
        adapter = acct.get("adapter", DEFAULT_ADAPTER)
        if adapter != "api":
            problems.append(ConfigProblem(
                name, f"accounts.{name}.adapter", f"adapter is {adapter}, but sealed workspaces are API-only (no "
                "browser or export adapter)", f"set accounts.{name}.adapter to api"))
    return problems
