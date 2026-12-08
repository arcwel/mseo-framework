"""`setup_state()`: for every workspace, the ten setup steps and whether each is done, to do or failing
(docs/designs/setup-page.md, section 1). Reads only: no secret value, no network call, no data folder.

Doctor runs with a Keychain that has `exists` and nothing else, so `signing.keychain_usable` treats it as no Keychain
and no credential is read. The run-start API checks (live Google calls) are switched off with `api_checks=False`, and
doctor's data-folder probe creates nothing (`create_folders=False`), so the page never writes into a workspace.
"""

from __future__ import annotations

import os
from typing import Any

from mseo import doctor, fsutil, onboard, release
from mseo import secrets as secrets_mod
from mseo import workspace as workspace_mod
from mseo.runner import schedule

STEPS = [("workspace", "Workspace"), ("details", "Customer details"), ("sources", "Accounts and data sources"),
         ("credentials", "Credentials"), ("google_api", "Google API connections"), ("identity", "Chrome identity"),
         ("schedule", "Schedule and wake"), ("delivery", "Report delivery"), ("alerts", "Alerts and heartbeat"),
         ("seal", "Seal and doctor")]
DONE, TODO, FAILING = "done", "todo", "failing"
VALUE_PATHS = ["$.business.name", "$.business.site", "$.business.phone", "$.timezone", "$.identity.email",
               "$.cms.site", "$.locations", "$.delivery.recipients"]
SOURCES = ("search_console", "ga4", "google_ads", "business_profile")
CREDENTIALS = ("wordpress", "google_oauth", "google_ads_api", "google_business_api")


class ExistsOnlyKeychain:
    """A Keychain that can only answer whether an item exists: no `get`, no `set`, no `delete` attribute at all."""

    def __init__(self, keychain):
        self.exists = keychain.exists


def _safe(fn, default):
    try:
        return fn()
    except Exception:  # noqa: BLE001 - one unreadable thing is one failing step, never a crashed page
        return default


def _checks(ws) -> list[dict]:
    return doctor.run(ws, api_checks=False, create_folders=False).checks


def _failing(checks: list[dict], *needles: str) -> list[dict]:
    return [c for c in checks if not c["ok"] and any(n.lower() in c["check"].lower() for n in needles)]


def _step(failed: list[dict], done: str, todo: str | None = None) -> list[str]:
    if failed:
        return [FAILING, "; ".join(f"{c['check']}: {c['detail']}" for c in failed)[:240]]
    return [TODO, todo] if todo else [DONE, done]


def _get(raw: dict, path: str) -> Any:
    try:
        return onboard.get_at(raw, path)
    except (KeyError, IndexError, TypeError):
        return None


def _enabled(raw: dict, source: str) -> bool:
    return bool(_get(raw, f"$.accounts.{source}.enabled"))


def _details(raw: dict) -> list[str]:
    missing = onboard.missing_fields(raw)
    if not missing:
        return [DONE, "No placeholders left"]
    placeholders = len(missing)
    return [TODO if placeholders >= 6 else FAILING, f"{placeholders} placeholder(s) left: "
            + ", ".join(p[2:] for p in missing[:6]) + (" ..." if placeholders > 6 else "")]


def _credentials(ws, keychain) -> tuple[list[str], dict]:
    have = {s: _safe(lambda s=s: keychain.exists(secrets_mod.service_name(ws.slug, s), ws.slug), False)
            for s in CREDENTIALS}
    wanted = ["wordpress"]
    missing = [s for s in wanted if not have[s]]
    if missing:
        return [FAILING if any(have.values()) else TODO, f"{', '.join(missing)}: Keychain item missing"], have
    return [DONE, "Every needed Keychain item exists"], have


def _schedule(ws, checks) -> list[str]:
    if not schedule.is_scheduled(ws.slug):
        return [TODO, "No weekly job scheduled"]
    bad = _failing(checks, "stored schedule slot", "wake", "launchd job")
    place = _safe(lambda: schedule.place(ws), None)
    where = f"{place.weekday} slot {place.slot}, {place.lane} lane" if place else "scheduled"
    return _step(bad, f"{where}; the wake covers it")


def _delivery(raw: dict, schema_has: bool) -> list[str]:
    if not schema_has:
        return [TODO, "needs report delivery"]
    return [DONE, "Report recipients are set"] if _get(raw, "$.delivery.recipients") else [TODO, "No report recipients yet"]


def _alerts(keychain) -> tuple[list[str], dict]:
    from mseo import watchdog

    have = {"password": False, "heartbeat": False}
    try:
        cfg = watchdog.load_config()
    except watchdog.AlertsNotConfigured as exc:
        return [TODO, f"Alerts are not configured ({str(exc)[:80]})"], have
    have["heartbeat"] = bool(cfg.get("heartbeat_url"))
    have["password"] = _safe(lambda: keychain.exists(watchdog.KEYCHAIN_SERVICE, cfg["from"]), False)
    if have["password"] and have["heartbeat"]:
        return [DONE, "Password stored and heartbeat URL set"], have
    return [FAILING, "the alert password is missing" if not have["password"] else "heartbeat_url is not set"], have


def workspace_view(slug: str, keychain, alerts_step: list[str]) -> dict:
    """One workspace's entry: its current values, the credentials it has, its schedule and its ten steps."""
    try:
        ws = workspace_mod.open(slug, keychain=ExistsOnlyKeychain(keychain))
        raw = fsutil.read_regular_json(ws.path(workspace_mod.CONFIG_FILE))
    except (workspace_mod.WorkspaceError, OSError, ValueError) as exc:
        reason = f"customer.json does not open: {str(exc)[:160]}"
        return {"slug": slug, "sealed": False, "values": {}, "credentials": {}, "schedule": {},
                "steps": {sid: [FAILING if sid == "workspace" else TODO, reason if sid == "workspace" else "Needs the workspace"]
                          for sid, _ in STEPS}}
    checks = _safe(lambda: _checks(ws), [])
    cred_step, have = _credentials(ws, keychain)
    sealed = (ws.path(".mseo", "seal.json")).is_file()
    sources_on = [s for s in SOURCES if _enabled(raw, s)]
    weekly = _get(raw, "$.schedule.weekly") or {}
    monthly = _get(raw, "$.schedule.monthly") or {}
    days = monthly.get("days") or {}
    steps = {
        "workspace": [DONE, "Folder opens; customer.json validates"],
        "details": _details(raw),
        "sources": _step(_failing(checks, "ID set"), f"{', '.join(sources_on)} have their ids",
                         None if sources_on else "No source enabled"),
        "credentials": cred_step,
        "google_api": _step(_failing(checks, "Google API credential"), "Google API credentials exist",
                            None if have["google_oauth"] else "No Google API connection yet; the account proof runs in mseo doctor"),
        "identity": _step(_failing(checks, "Chrome profile", "identity check"), "Chrome profile signed in",
                          None if _get(raw, "$.identity.email") else "No identity email yet"),
        "schedule": _schedule(ws, checks),
        "delivery": _delivery(raw, workspace_mod.load_schema(2)["properties"].get("delivery") is not None),
        "alerts": alerts_step,
        "seal": _step(_failing(checks, "seal"), "Sealed; every doctor item passes", None if sealed else "Never sealed"),
    }
    return {"slug": slug, "sealed": sealed, "values": {p: _get(raw, p) for p in VALUE_PATHS}
            | {f"$.accounts.{s}.{k}": _get(raw, f"$.accounts.{s}.{k}") for s in SOURCES for k in ("enabled", "id")},
            "credentials": have,
            "schedule": {"weekly": f"{weekly['weekday']}@{weekly['time']}" if weekly.get("weekday") and weekly.get("time") else "",
                         "monthly_days": f"{days['first']}-{days['last']}" if days.get("first") and days.get("last") else "",
                         "monthly_time": monthly.get("time", "")},
            "steps": steps}


def machine_view(alerts: dict) -> dict:
    from mseo.runner import wake
    from mseo.setup import handler

    cur = _safe(wake.current_wake, None)
    rel = _safe(release.current, None)
    return {"release": (rel or {}).get("name") or "none installed",
            "handler": "installed" if _safe(handler.installed, False) else "not installed",
            "wake": {"days": cur.days, "time": cur.time} if cur else None, "alerts": alerts,
            "delivery_supported": workspace_mod.load_schema(2)["properties"].get("delivery") is not None,
            "watchdog_times": [f"{h:02d}:{m:02d}" for h, m in schedule.WATCHDOG_TIMES]}


def workspace_slugs() -> list[str]:
    """The folders under the workspaces root whose name is a workspace slug. Any other folder name (an unpacked
    archive, a name with markup in it) is not a workspace and never reaches the page (audit 2026-12-06,
    unvalidated-folder-name-in-page)."""
    root = workspace_mod.workspaces_root()
    if not root.is_dir():
        return []
    return sorted(p.name for p in root.iterdir() if p.is_dir() and workspace_mod.SLUG_RE.fullmatch(p.name))


def setup_state(keychain) -> dict:
    """Everything the page and `setup show` report. `keychain` is only asked whether an item exists."""
    slugs = workspace_slugs()
    alerts_step, alerts = _alerts(keychain)
    return {"workspaces": [workspace_view(s, keychain, alerts_step) for s in slugs],
            "machine": machine_view(alerts), "mac_zone": os.environ.get("TZ") or _zone_name()}


def _zone_name() -> str:
    """The Mac's IANA zone from the /etc/localtime link, else the abbreviation."""
    import time

    target = os.path.realpath("/etc/localtime")
    return target.split("zoneinfo/", 1)[1] if "zoneinfo/" in target else time.tzname[0]
