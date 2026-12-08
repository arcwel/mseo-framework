"""mseo doctor: is this workspace ready to run? Lists every failed check; never invents a value.

The weekly doctor's checks (no placeholders, an ID per source, writable data folder, tools installed)
and adds the workspace checks: schema valid (open() already did it), seal current, sibling set unchanged, a Keychain
item for each credential the config needs, each Chrome profile present, and no sibling sharing this identity's Chrome
profile or email (refused with exit 1). Then the setup checks (`_setup_items`: the seal's config rules, heartbeat_url,
the PageSpeed Keychain item, the weekly and monthly plists and no test plist) and, when a Keychain is in reach, the
run-start API checks (`api_checks`: credential refreshes, consent email, account proof; live calls). Writes
data/weekly/<period>/preflight.run.json.
Exit 0 all checks pass, 1 any failed, 3 the workspace could not be opened or the pull seal is stale.

`blocking_checks` is the read-only subset that stops a weekly run or skips a source; the watchdog runs it on every
pass. `--live` (the identity check) and `--sign-in` (one sign-in check per identity, the day-before job) run agents
under the browser lock; a stale pull seal or a held lock exits 3 with no record.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from mseo import seal as seal_mod
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_FAIL, EXIT_OK
from mseo.fsutil import write_json_atomic
from mseo.run import classes
from mseo.run import record as run_record
from mseo.runner import lock, power

CHROME_LOCAL_STATE = seal_mod.CHROME_LOCAL_STATE
TOOLS = ("deslop", "uv", "git")


def today() -> dt.date:
    env = os.environ.get("MSEO_TODAY")
    return dt.date.fromisoformat(env) if env else dt.date.today()


def period(on: dt.date | None = None) -> str:
    return run_record.week_label(on or today())


def tool_path(name: str) -> str | None:
    return shutil.which(name)


def _placeholders(value, path="") -> list:
    found = []
    if isinstance(value, dict):
        for k, v in value.items():
            if not str(k).startswith("_"):
                found += _placeholders(v, f"{path}.{k}" if path else k)
    elif isinstance(value, (list, tuple)):
        for i, v in enumerate(value):
            found += _placeholders(v, f"{path}[{i}]")
    elif isinstance(value, str) and ("TO CONFIRM" in value or re.search(r"<[^<>]+>", value)):
        found.append(path)
    return found


PROBE_PREFIX = ".mseo-write-test-"


def _writable(folder: Path) -> tuple[bool, str]:
    """Create, write and remove one probe file in `folder`. The folder is agent-writable, so the probe has a name
    nobody can predict and is opened exclusively (tempfile.mkstemp: O_CREAT|O_EXCL|O_NOFOLLOW): a link planted in
    the folder is never written through, and only the file made here is removed (audit 2026-12-06 coverage, N6)."""
    try:
        folder.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=PROBE_PREFIX, dir=folder)
        try:
            os.write(fd, b"ok")
        finally:
            os.close(fd)
            os.unlink(name)
        return True, str(folder)
    except OSError as exc:
        return False, f"{folder}: {exc}"


def _writable_readonly(folder: Path) -> tuple[bool, str]:
    """The same answer without creating anything: the nearest folder that exists must be writable by this user."""
    probe = folder
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    if os.access(probe, os.W_OK):
        return True, f"{folder} (not created: read-only check)"
    return False, f"{folder}: {probe} is not writable"


@dataclass
class Report:
    checks: list[dict] = field(default_factory=list)
    period: str = ""

    @property
    def code(self) -> int:
        if any(c["check"] == "seal current" and not c["ok"] for c in self.checks):
            return EXIT_COULD_NOT_RUN  # no current seal: the workspace is not safe to run, not merely misconfigured
        return EXIT_OK if all(c["ok"] for c in self.checks) else EXIT_FAIL


def _add(report: Report, check: str, ok: bool, detail: str) -> None:
    report.checks.append({"check": check, "ok": bool(ok), "detail": detail})


def _item(check: str, ok: bool, detail: str, skips: list[str] | None = None) -> dict:
    """A check line. `skips` names the sources a failure leaves out of the run; without it a failure stops the run."""
    item = {"check": check, "ok": bool(ok), "detail": detail}
    if skips is not None:
        item["skips"] = skips
    return item


DOWNLOADS = "Chrome downloads go to data/inbox"
SHEET_ID = "Google Ads Sheet ID set"
ADS = "google_ads"


NO_BROWSER_IDENTITY = "no browser identity"
UNCHECKED = "unchecked: no lister; set adapter: api and run mseo auth, or add a lister"


def signs_in_by_browser(ws, source: str) -> bool:
    """True when `source` signs in through the browser: a Google source the account keeps off the API (`api: false`).
    An API source, OpenSEO (a local server) and a companion have no browser identity to check."""
    from mseo import sources

    return source in sources.browser_sources(ws)


def _source_items(ws) -> list[dict]:
    """An account ID per enabled source, and for each source that signs in through the browser a lister or
    check: manual. Every other source passes with "no browser identity"."""
    from mseo.identity import LISTERS

    items = []
    for source in ws.enabled_sources():
        acct = ws.config["accounts"][source]
        items.append(_item(f"{source} ID set", bool(acct.get("id")), acct.get("id") or "missing", [source]))
    for source in ws.enabled_sources():
        acct = ws.config["accounts"][source]
        if not signs_in_by_browser(ws, source):
            items.append(_item(f"{source} identity check", True, NO_BROWSER_IDENTITY))
        elif source in LISTERS:
            items.append(_item(f"{source} identity check", True, "lister available: mseo identity check"))
        else:
            manual = acct.get("check") == "manual"
            items.append(_item(f"{source} identity check", manual,
                               "check: manual (verified by hand)" if manual else UNCHECKED, [source]))
    return items


def _browser_profiles(ws) -> dict[str, list[str]]:
    """Each Chrome profile an enabled browser source runs in, with its sources (as `seal.chrome_checks` sees them)."""
    from mseo import sources

    out: dict[str, list[str]] = {}
    for source in sources.browser_sources(ws):
        out.setdefault(ws.identity_for(source)["chrome_profile"], []).append(source)
    return out


def _downloads_item(ws, chrome_state: Path, profile: str, sources: list[str]) -> dict:
    """One profile saves downloads to data/inbox, where the pulls look for them."""
    from mseo import identity

    check = f"{DOWNLOADS} ({profile})"
    inbox = str(ws.path("data", "inbox"))
    fix = f"run mseo identity profile --workspace {ws.slug} (with Chrome quit)"
    try:
        got = identity.profile_download_dir(ws, chrome_state.parent, profile=profile)
    except identity.ChromeDataRefused as exc:  # a launchd job: the seal and an interactive doctor checked it
        return _item(check, True, f"not checked here: {exc} (a background job); run mseo doctor from a terminal",
                     sources)
    except identity.ProfileMissing as exc:
        return _item(check, False, str(exc), sources)
    if got is None:
        return _fallback_only(ws, check, f"no download folder set; {fix}", sources)
    ok = os.path.normpath(got) == os.path.normpath(inbox)
    return _item(check, True, inbox, sources) if ok else _fallback_only(
        ws, check, f"downloads go to {got}, not {inbox}; {fix}", sources)


def _fallback_only(ws, check: str, problem: str, sources: list[str]) -> dict:
    """A download-folder problem skips only the sources the browser pulls first. A source that goes by API first
    (api_pull.uses_api) reaches the browser only as its fallback, so for it the problem is a note, not a skip."""
    from mseo.adapters import api_pull

    first = [s for s in sources if not api_pull.uses_api(ws, s)]
    if first:
        return _item(check, False, problem, first)
    return _item(check, True, f"only the browser fallback of {', '.join(sources)} uses it: {problem}")


def _sheet_item(ws) -> list[dict]:
    """The Scripts Sheet ID, when Google Ads is enabled and not pulled by the Google Ads API (which reads no sheet)."""
    from mseo import sources

    if ADS not in sources.browser_sources(ws):
        return []
    sheet = ws.config["accounts"][ADS].get("scripts_sheet_id")
    return [_item(SHEET_ID, bool(sheet), sheet or f"missing: set accounts.{ADS}.scripts_sheet_id in customer.json",
                  [ADS])]


def _blocking_items(ws, chrome_state: Path) -> list[dict]:
    """Every check that stops a weekly run or skips one of its sources, passing or not. No Keychain, no writes."""
    items = _source_items(ws)
    budget = (ws.config.get("budget") or {}).get("weekly_tokens")
    items.append(_item("weekly token budget", bool(budget), f"{budget} tokens per weekly job" if budget else
                       "missing: set budget.weekly_tokens in customer.json"))
    present = set()
    for c in seal_mod.chrome_checks(ws, chrome_state):
        why = c["detail"] if str(c["detail"]).startswith("cannot read") else f"not in {chrome_state}"
        found = c["detail"] if str(c["detail"]).startswith("not checked here") else "found in Chrome's Local State"
        items.append(_item(c["check"], c["ok"], found if c["ok"] else why))
        if c["ok"]:
            present.add(c["check"])
    for profile, sources in _browser_profiles(ws).items():
        if f"Chrome profile {profile}" in present:  # a missing profile is already one failed check, not two
            items.append(_downloads_item(ws, chrome_state, profile, sources))
    items += _sheet_item(ws)
    problems = seal_mod.check_seal(ws, scope=seal_mod.PULL)
    items.append(_item("seal current", not problems, "; ".join(problems) or "current"))
    return items


def blocking_checks(ws, *, chrome_state: Path | None = None) -> list[dict]:
    """The failing pre-run checks (section 6): what would stop the next weekly run or skip a source. Read-only and
    without the Keychain, so the watchdog can run it."""
    return [c for c in _blocking_items(ws, chrome_state or CHROME_LOCAL_STATE) if not c["ok"]]


def _publishing_item(ws) -> dict:
    """The strict seal is a warning here: it blocks publish, wp and ads batch, never the weekly run (D3)."""
    problems = seal_mod.check_seal(ws, scope=seal_mod.STRICT)
    detail = (f"publishing is blocked until mseo workspace seal --workspace {ws.slug} --approve: "
              + "; ".join(problems)) if problems else "current"
    return _item("publishing seal", True, detail)


READ_SCOPE = "sandbox read scope"


def _read_scope_item(ws) -> dict:
    """A warning, never a failure (sandbox-allowlist.md, Migration and decision 7): a deny-list (/2) seal still on
    disk, or a Claude Code version that changed since the allow-list seal. Both keep running; the operator re-seals."""
    record = seal_mod._read_record(ws)
    if record is None:
        return _item(READ_SCOPE, True, "no seal yet")
    warnings = [w for w in (seal_mod.deny_list_warning(ws),
                            seal_mod.version_changed(record, seal_mod.claude_version())) if w]
    if warnings:
        return _item(READ_SCOPE, True, "warning: " + "; ".join(warnings))
    if seal_mod.is_allow_list(record):
        return _item(READ_SCOPE, True, f"allow-list seal (Claude Code {record.get('claude_version') or 'unknown'})")
    return _item(READ_SCOPE, True, "an older seal format: the next seal writes the allow-list")


def _signing_item(ws) -> dict:
    """Seal signing: the mode, this workspace's decision and why, the key, row 13's last result (signing.py). Fails
    when a signed workspace's key is missing or wrong, or the setting or marker cannot be used."""
    from mseo import signing

    return signing.doctor_item(ws)


def _ledger_item(ws) -> dict:
    """The record ledger (docs/designs/record-signing.md, point 9): started or not, unverified files and gaps, and
    whether entries are MACed. Not started yet is not a failure: the next weekly job starts it."""
    from mseo import ledger

    return ledger.doctor_item(ws)


def _google_api_items(ws) -> list[dict]:
    """One check per Google API credential an enabled API source signs in with (mseo auth google for Search Console
    and GA4, mseo auth google-ads for Google Ads); none when no source pulls by API. API first is the default
    (api_pull.uses_api: every source without `api: false`), so a missing credential fails the check with the
    sign-in that stores it. These run only in `mseo doctor`, not in `_blocking_items`: the watchdog never reports
    them and they never stop a run (the run-start API checks do that, with their own classes)."""
    from mseo.adapters import api_pull
    from mseo.secrets import service_name

    by_cred: dict[str, list[str]] = {}
    for source in sorted(api_pull.api_sources(ws) & set(ws.enabled_sources())):
        by_cred.setdefault(api_pull.credential(source), []).append(source)
    items = []
    for cred, sources in by_cred.items():
        service = shown = service_name(ws.slug, cred)
        try:
            ok = ws.keychain.exists(service, ws.slug)
        except Exception as exc:  # noqa: BLE001 - a broken keychain is a failed check, not a crash
            ok, shown = False, f"{service} ({type(exc).__name__})"
        hint = api_pull.relogin_hint(sources[0], ws.slug).removeprefix("run `").removesuffix("`")
        detail = (f"present ({', '.join(sources)} pull by API)" if ok
                  else f"missing: {shown}; run {hint} ({', '.join(sources)} pull by API)")
        items.append(_item(f"Google API credential {service}", bool(ok), detail, sources))
    return items


AGENT_LOGIN = "agent login (Claude)"


def _agent_login_items(ws) -> list[dict]:
    """Audit 2026-11-22 H3: every agent pull and sign-in check runs on the operator's Claude login. Asks
    `claude auth status` (no agent run); nothing to check for a workspace pulled only by API."""
    from mseo import agent_login, identity

    sources = [s for group in identity.groups(ws, ws.enabled_sources()).values() for s in group]
    if not sources:
        return []
    got = agent_login.probe()
    bad = got["state"] in (agent_login.SIGNED_OUT, agent_login.MISSING)
    detail = got["detail"].replace("SLUG", ws.slug) + (
        "; the day-before sign-in check is the test" if got["state"] == agent_login.UNKNOWN else "")
    return [_item(AGENT_LOGIN, not bad, detail, sources if bad else None)]


HEARTBEAT = "heartbeat configured"


def heartbeat_item() -> dict:
    """Audit 2026-11-22 H4: the dead-man's switch is the only thing that reports this Mac being off, so a missing
    one fails the doctor. Only the host is shown: the URL's path is usually a token."""
    from mseo import watchdog

    try:
        cfg = watchdog.load_config()
    except watchdog.AlertsNotConfigured as exc:
        return _item(HEARTBEAT, False, f"alerts are not configured ({exc}), so no alert or heartbeat can be sent")
    missing = watchdog.heartbeat_missing(cfg)
    return _item(HEARTBEAT, missing is None, missing or
                 f"the watchdog pings {watchdog.heartbeat_host(str(cfg['heartbeat_url']))} after every pass")


# ---------------------------------------------------------------- setup checks (design api-first-automation §2)

SEAL_RULES = "sources pass the seal's config rules"
PAGESPEED = "PageSpeed key"
PLIST_INSTALLED = "{kind} launchd job installed"
NO_TEST_PLIST = "no test launchd job installed"


def _config_items(ws) -> list[dict]:
    """The seal's refusals (sources.check_config) as doctor lines: one per problem, naming the field and the edit."""
    from mseo import sources

    problems = sources.check_config(ws)
    if not problems:
        return [_item(SEAL_RULES, True, "every enabled source passes")]
    return [_item(f"seal rule {p.field}", False, f"{p.problem}; {p.fix}, then mseo workspace seal --workspace "
                                                 f"{ws.slug}") for p in problems]


def site_audit_on(ws) -> bool:
    """The weekly after step audits the workspace's site whenever it has one (business.site)."""
    return bool((ws.config.get("business") or {}).get("site"))


def _pagespeed_item(ws) -> list[dict]:
    """The PageSpeed Insights key the job wrapper hands the site audit, from Keychain item mseo.<slug>.pagespeed."""
    from mseo.secrets import service_name

    if not site_audit_on(ws):
        return []
    service = service_name(ws.slug, "pagespeed")
    try:
        ok, shown = ws.keychain.exists(service, ws.slug), service
    except Exception as exc:  # noqa: BLE001 - a broken keychain is a failed check, not a crash
        ok, shown = False, f"{service} ({type(exc).__name__})"
    return [_item(f"{PAGESPEED} {service}", bool(ok), "present" if ok else
                  f"missing: {shown}; run mseo secret set --workspace {ws.slug} --source pagespeed (the site audit "
                  "calls PageSpeed Insights without a key otherwise)")]


def _plist_items(ws) -> list[dict]:
    """The weekly and monthly LaunchAgents are written, and no test-run one is (a leftover trial runs every day)."""
    from mseo.runner import schedule

    def path(kind: str):
        return schedule.agents_dir() / f"{schedule.label(ws.slug, kind)}.plist"

    items = []
    for kind, flag in (("weekly", ""), ("monthly", " --monthly")):
        found = path(kind).is_file()
        items.append(_item(PLIST_INSTALLED.format(kind=kind), found, str(path(kind)) if found else
                           f"missing: {path(kind)}; run mseo schedule generate --workspace {ws.slug}{flag} --load"))
    test = path("test")
    items.append(_item(NO_TEST_PLIST, not test.is_file(), "none" if not test.is_file() else
                       f"{test} is installed; run mseo schedule generate --workspace {ws.slug} --test --unload"))
    return items


def _setup_items(ws) -> list[dict]:
    """The setup checks of design §2: the seal's config rules, heartbeat_url, the PageSpeed Keychain item (when the
    site audit is on), and the weekly and monthly plists with no test plist. They fail `mseo doctor` with their fix;
    they are not in `_blocking_items`, so the watchdog never reports them and they never stop a run."""
    return _config_items(ws) + [heartbeat_item()] + _pagespeed_item(ws) + _plist_items(ws)


# ---------------------------------------------------------------- run-start API checks (design §2 and §4)

TRANSPORT = None  # the transport doctor.run's api_checks use; None is urllib (tests set a fake)
API_CREDENTIAL = "{source} API credential"
API_CONSENT = "{source} API consent email"
API_PROOF = "{source} API account proof"


def keychain_available(ws) -> bool:
    """False for the watchdog's workspace, which is opened without any credential store."""
    try:
        return callable(getattr(ws.keychain, "exists", None))
    except Exception:  # noqa: BLE001 - a store that refuses the lookup is no store
        return False


def api_check_sources(ws) -> list[str]:
    """The enabled sources pulled by a Google API (registry order): each gets the run-start API checks."""
    from mseo import sources
    from mseo.adapters import api_pull

    enabled = set(ws.enabled_sources())
    return [s for s in sources.REGISTRY if s in enabled and sources.has_api(s) and api_pull.uses_api(ws, s)]


def _api_item(ws, source: str, check: str, cls: str | None, detail: str, fix: str | None = None) -> dict:
    """One API check line: `cls` None passes. A failure on an optional source skips it (`skips`); on a required one
    it stops the run."""
    from mseo import sources

    report = sources.REGISTRY[source].report
    item = _item(check.format(source=source), cls is None, detail,
                 [source] if cls is not None and report == "optional" else None)
    return {**item, "source": source, "report": report, "cls": cls,
            "fix": None if cls is None else (fix or classes.fix_text(cls, source=source, ws=ws))}


def _precheck_fix(ws, source: str, detail: str, relogin: str) -> str:
    return classes.fix_text("precheck_failed", source=source, ws=ws, detail=detail, relogin=relogin)


def _consent_problem(ws, credential: str, stored: dict) -> str | None:
    """Why the stored consent is not the expected Google account, or None when it is (design §4)."""
    from mseo import auth_cli
    from mseo.secrets import service_name

    service = service_name(ws.slug, credential)
    try:
        want, field = auth_cli.expected_email(ws, credential)
    except auth_cli.IdentityConflict as exc:
        return str(exc)
    got = stored.get("consent_email")
    if not isinstance(got, str) or not got.strip():
        return (f"{service} has no consent email recorded (it was stored before mseo recorded who gave consent); "
                f"re-run mseo auth signed in as {want} ({field})")
    if not auth_cli.same_email(got, want):
        return f"{service} was authorized as {got}, but it must be authorized as {want} ({field})"
    return None


def _session(ws, source: str, transport):
    """(session with a refreshed access token, None) or (None, ApiError) for `source`'s credential."""
    from mseo import google_api
    from mseo.adapters import api_pull

    kw = {} if transport is None else {"transport": transport}
    try:
        session = google_api.Session.from_workspace(ws, credential=api_pull.credential(source),
                                                    relogin_hint=api_pull.relogin_hint(source, ws.slug), **kw)
        session.token()
    except google_api.ApiError as exc:
        return None, exc
    except Exception as exc:  # noqa: BLE001 - a broken keychain is a failed check, not a crash
        return None, google_api.ApiError(google_api.AUTH_FAILED, f"the Keychain could not be read "
                                                                 f"({type(exc).__name__})", google_api.AUTH)
    return session, None


def _proof_failure(ws, source: str, exc) -> dict:
    """The failed account proof of `exc`. A disabled API or a spent quota (sources.UNAVAILABLE_REASONS) is the class
    api_unavailable: the source fails, with no browser fallback (sealed workspaces are API-only, 2026-11-28). A
    reason in a registry `fallback` set (none now) would add `fallback_reason`. Credential and consent failures never
    reach here."""
    from mseo import sources
    from mseo.adapters import api_pull

    cls = classes.classify("pull", exc.status, adapter=api_pull.API)
    if exc.reason in sources.UNAVAILABLE_REASONS:
        cls = "api_unavailable"
    reason = api_pull.fallback_reason(source, exc.reason)
    if reason is None:
        return _api_item(ws, source, API_PROOF, cls, str(exc))
    note = f"the {source} pull will fall back to the browser ({reason})"
    fix = f"{classes.fix_text(cls, source=source, ws=ws)} Until then {note}."
    return {**_api_item(ws, source, API_PROOF, cls, f"{exc}; {note}", fix), "fallback_reason": reason}


def api_checks(ws, *, transport=None) -> list[dict]:
    """The run-start API checks (needs the Keychain; makes live calls through `transport`). For each enabled API
    source, in order, stopping at its first failure: the credential is present and refreshes (else api_auth_failed,
    or the class PULL_API gives a non-auth error), its consent_email is the expected identity (else
    config_mismatch; a credential stored before consent emails were recorded fails here too), and the adapter's
    prove() answers for the configured account (else the class PULL_API gives the ApiError's status).

    Each item: check, ok, detail, source, report (required|optional), cls (None when ok), fix (None when ok), and
    skips [source] on a failed optional source. A proof that fails with a disabled API or a spent quota is class
    api_unavailable: the source fails, with no browser fallback (API-only, 2026-11-28). Sources sharing a credential
    refresh it once."""
    from mseo import google_api
    from mseo.adapters import api_pull
    from mseo.capture.account import normalize
    from mseo.secrets import service_name

    items: list[dict] = []
    sessions: dict[str, tuple] = {}
    for source in api_check_sources(ws):
        credential = api_pull.credential(source)
        relogin = api_pull.relogin_hint(source, ws.slug).removeprefix("run `").removesuffix("`")
        service = service_name(ws.slug, credential)
        if credential not in sessions:
            sessions[credential] = _session(ws, source, transport)
        session, error = sessions[credential]
        if error is not None:
            cls = "api_auth_failed" if error.reason == google_api.AUTH else classes.classify(
                "pull", error.status, adapter=api_pull.API)
            hint = api_pull.relogin_hint(source, ws.slug)
            fix = _precheck_fix(ws, source, str(error).removesuffix(f"; {hint}"), relogin) \
                if cls == "api_auth_failed" else None
            items.append(_api_item(ws, source, API_CREDENTIAL, cls, str(error), fix))
            continue
        items.append(_api_item(ws, source, API_CREDENTIAL, None, f"{service} refreshes"))
        problem = _consent_problem(ws, credential, session.credential)
        if problem:
            items.append(_api_item(ws, source, API_CONSENT, "config_mismatch", problem,
                                   _precheck_fix(ws, source, problem, relogin)))
            continue
        items.append(_api_item(ws, source, API_CONSENT, None, f"authorized as {session.credential['consent_email']}"))
        expected = ws.account(source)
        try:
            seen = api_pull.ADAPTERS[source].prove(session, expected)
        except google_api.ApiError as exc:
            items.append(_proof_failure(ws, source, exc))
            continue
        except (KeyError, TypeError, ValueError, IndexError) as exc:  # an answer of a shape the adapter does not know
            items.append(_api_item(ws, source, API_PROOF, "agent_error",
                                   f"the API answered in an unexpected shape ({type(exc).__name__}: {exc})"))
            continue
        if normalize(seen) != normalize(expected):
            items.append(_api_item(ws, source, API_PROOF, "config_mismatch",
                                   f"the API answered for {seen}, expected {expected}"))
            continue
        items.append(_api_item(ws, source, API_PROOF, None, f"answers for {expected}"))
    return items


JOBS_PINNED = "scheduled jobs run a pinned release"
GUARD_PINNED = "Chrome guard runs from the pinned release"


def _job_interpreters(ws) -> dict[str, str]:
    """{launchd label: the program it runs} for this workspace's plists and the watchdog's, as written on disk."""
    import plistlib

    from mseo.runner import schedule

    out = {}
    for name in [schedule.label(ws.slug, kind) for kind in schedule.KINDS] + [schedule.WATCHDOG_LABEL]:
        path = schedule.agents_dir() / f"{name}.plist"
        if not path.is_file():
            continue
        try:
            out[name] = str(plistlib.loads(path.read_bytes())["ProgramArguments"][0])
        except (OSError, ValueError, KeyError, IndexError, TypeError) as exc:  # plistlib raises ValueError subclasses
            out[name] = f"unreadable plist ({type(exc).__name__})"
    return out


STATE_MATCH = "scheduled jobs use the sealed state folder"


def _job_state_dirs(ws) -> dict[str, str]:
    """{launchd label: the state folder its job resolves} for this workspace's plists and the watchdog's, as written
    on disk: the plist's MSEO_STATE_DIR, else the default (lock.state_dir() with the variable unset)."""
    import plistlib

    from mseo.runner import schedule

    out = {}
    for name in [schedule.label(ws.slug, kind) for kind in schedule.KINDS] + [schedule.WATCHDOG_LABEL]:
        path = schedule.agents_dir() / f"{name}.plist"
        if not path.is_file():
            continue
        try:
            env = plistlib.loads(path.read_bytes()).get("EnvironmentVariables") or {}
            out[name] = str(Path(env.get("MSEO_STATE_DIR") or lock.DEFAULT_STATE).expanduser())
        except (OSError, ValueError, AttributeError, TypeError) as exc:  # plistlib raises ValueError subclasses
            out[name] = f"unreadable plist ({type(exc).__name__})"
    return out


def _state_items(ws) -> list[dict]:
    """The sealed settings deny the state folder this process resolves (the seal check holds that to the record);
    a launchd job that writes its logs and alerts somewhere else would leave them readable. Reads the plists only."""
    jobs = _job_state_dirs(ws)
    if not jobs:
        return [_item(STATE_MATCH, True, "no launchd job is written for this workspace yet")]
    here = seal_mod.state_spellings()
    wrong = {name: folder for name, folder in jobs.items()
             if folder.startswith("unreadable") or not set(seal_mod.state_spellings(Path(folder))) & set(here)}
    if not wrong:
        return [_item(STATE_MATCH, True, f"{len(jobs)} job(s) use {here[0]}")]
    return [_item(STATE_MATCH, False, "; ".join(f"{n} uses {f}" for n, f in sorted(wrong.items()))
                  + f", not {here[0]}: with MSEO_STATE_DIR set as for the seal, run mseo schedule generate "
                    f"--workspace {ws.slug} --load (and mseo schedule watchdog --load)")]


def _release_items(ws) -> list[dict]:
    """Audit 2026-11-22 H6: a job that runs from a working checkout executes whatever is on disk at that minute.
    Fails while a plist written for this workspace (or the watchdog's), or the sealed Chrome guard, runs anything
    but the current release. Reads the plists; never loads or changes one."""
    from mseo import release

    jobs, pinned = _job_interpreters(ws), release.job_python()
    if not jobs:
        return [_item(JOBS_PINNED, True, "no launchd job is written for this workspace yet")]
    again = f"mseo schedule generate --workspace {ws.slug} --load (and mseo schedule watchdog --load)"
    if pinned is None:
        return [_item(JOBS_PINNED, False, f"no release is installed, so {len(jobs)} job(s) run from a checkout or "
                                          f"another install ({sorted(set(jobs.values()))[0]}): run mseo release "
                                          f"install, then {again}")]
    wrong = {name: python for name, python in jobs.items() if python != str(pinned)}
    items = [_item(JOBS_PINNED, not wrong, "; ".join(f"{n} runs {p}" for n, p in sorted(wrong.items()))
                   + f": run {again}" if wrong else f"{len(jobs)} job(s) run {pinned}")]
    guard = seal_mod.guard_interpreter(ws)
    if guard is not None:
        fix = f"{pinned.parent / 'mseo'} workspace seal --workspace {ws.slug}"
        items.append(_item(GUARD_PINNED, guard == str(pinned), str(pinned) if guard == str(pinned) else
                           f"the guard runs {guard}: seal again from the release ({fix})"))
    return items


BROWSER_LANE = "browser lane load"


STORED_SLOT = "stored schedule slot"


def browser_lane_item() -> dict:
    """Capacity A: how many workspaces still take a browser slot (the browser exceptions), so the load on the one
    browser lane is visible. A count only: this line is written into the workspace's own preflight record, so it never
    names another customer (`mseo schedule status` does, for the operator). Informational."""
    from mseo.runner import schedule

    count = len(schedule.browser_lane())
    return _item(BROWSER_LANE, True, f"{count} workspace(s) take a browser slot on this Mac"
                 + ("; mseo schedule status names them" if count else ": every workspace is pulled by API"))


WAKE = "Mac wake scheduled"
SCHEDULE_VALID = "schedule valid"


def wake_item() -> dict:
    """The Mac's repeating wake covers every scheduled job (docs/designs/schedule-wake.md, section 7). Machine-wide: it
    never skips a source. Its detail gives the expected and current wake and a count, never another workspace's slug
    (doctor writes it into this workspace's own record)."""
    from mseo.runner import wake

    try:
        why = wake.missing_wake()
    except Exception as exc:  # noqa: BLE001 - a failed check is a failed item, not a crash
        return _item(WAKE, False, f"the wake check failed: {type(exc).__name__}: {exc}; fix: mseo wake set")
    if why is None:
        return _item(WAKE, True, "the repeating wake covers every scheduled job")
    return _item(WAKE, why == wake.NO_JOBS, why)


def schedule_valid_item(ws) -> dict:
    """schedule.monthly.days.first is not after its last (only possible by editing customer.json by hand)."""
    from mseo.runner import schedule

    problem = schedule.monthly_problem(ws)
    return _item(SCHEDULE_VALID, problem is None, problem or "the monthly window is valid")


def stored_slot_item(ws) -> dict:
    """The workspace's stored weekly slot (runner/slots.py): ignored when malformed or out of range (H1), stale when
    its lane or weekday changed since generate (M2). Names no other workspace."""
    from mseo.runner import schedule

    again = f"mseo schedule generate --workspace {ws.slug} --load"
    why = schedule.slot_problem(ws)
    if why:
        return _item(STORED_SLOT, False, f"ignored ({why}); the computed slot is used: run {again}")
    changed = schedule.stale(ws)
    if changed:
        return _item(STORED_SLOT, False, f"{changed}: the job keeps its stored timing until you run {again}")
    got = schedule.stored(ws)
    if got is None:
        return _item(STORED_SLOT, True, f"none stored: the folder-order slot is used until {again} stores one")
    return _item(STORED_SLOT, True, f"the {got['lane']} lane, {got['weekday']} slot {got['slot']}")


def _live_api_checks(ws) -> list[dict]:
    return api_checks(ws, transport=TRANSPORT)


def run(ws, *, chrome_state: Path | None = None, api_checks: bool = True, create_folders: bool = True) -> Report:
    """Every check. `api_checks=False` skips the live Google calls; `create_folders=False` leaves the data folder
    uncreated (the setup page only reads)."""
    report = Report(period=period())
    chrome_state = chrome_state or CHROME_LOCAL_STATE
    _add(report, "customer.json valid", True, f"schema {ws.config['schema_version']}")
    holes = _placeholders(dict(ws.config))
    _add(report, "customer.json has no TO CONFIRM or <...> values", not holes, ", ".join(holes) or "clean")
    report.checks += _blocking_items(ws, chrome_state)
    report.checks.append(_publishing_item(ws))
    report.checks.append(_signing_item(ws))
    report.checks.append(_ledger_item(ws))
    report.checks.append(_read_scope_item(ws))
    for source in ws.enabled_sources():
        over = ws.config["accounts"][source].get("identity_override")
        if over:
            _add(report, f"{source} identity override", True,
                 f"temporary: runs as {over['email']} (shared) until {over['until']}")
    for c in seal_mod.keychain_checks(ws):
        source = c["check"].rsplit(".", 1)[-1]
        _add(report, f"{'WordPress' if source == 'wordpress' else source} credential mseo.{ws.slug}.{source}", c["ok"],
             "present" if c["ok"] else f"missing: mseo secret set --workspace {ws.slug} --source {source}")
    report.checks += _google_api_items(ws)
    report.checks += _release_items(ws)
    report.checks += _state_items(ws)
    report.checks += [browser_lane_item(), stored_slot_item(ws), wake_item(), schedule_valid_item(ws)]
    report.checks += _agent_login_items(ws)
    report.checks += _setup_items(ws)
    if api_checks and keychain_available(ws):
        report.checks += _live_api_checks(ws)
    clashes = seal_mod.identity_clashes(ws)  # read-only: the siblings' customer.json files
    _add(report, "identity unique across workspaces", not clashes,
         "; ".join(clashes) + "; give each workspace its own Chrome profile and identity" if clashes else "no sibling shares it")
    probe = _writable if create_folders else _writable_readonly
    ok, detail = probe(ws.path("data", "weekly", report.period))
    _add(report, "data folder writable", ok, detail)
    for tool in TOOLS:
        found = tool_path(tool)
        _add(report, f"{tool} installed", bool(found), found or "not on PATH")
    return report


def write_record(ws, report: Report) -> dict:
    failed = [c for c in report.checks if not c["ok"]]
    now = dt.datetime.now(dt.UTC)
    record = run_record.build(
        run_id=run_record.new_run_id("preflight", now=now), workspace=ws.slug, source="preflight",
        adapter="preflight", identity=None, period=run_record.week_period(report.period, "local"),
        account_id_expected=None, account_id_seen=None, seen_via="none", status="ok" if not failed else "error",
        complete={"value": False, "reason": "a preflight is not a data pull"}, files=[], started=now, finished=now,
        checks=report.checks, error="; ".join(f"{c['check']}: {c['detail']}" for c in failed) or None)
    try:
        write_json_atomic(ws.path("data", "weekly", report.period, "preflight.run.json"), record)
    except OSError:
        pass  # the writable check already reports why
    return record


# ---------------------------------------------------------------- --live and --sign-in (agent runs, on demand)

AGENT_RUNNER = None  # None: the real `claude -p` runner; tests put a fake here
BROWSER_WAIT_S = lock.BROWSER_WAIT_S


def _identity_check(ws, **kw) -> dict:
    from mseo import identity

    return identity.identity_check(ws, **kw)


def _runner_kw() -> dict:
    return {} if AGENT_RUNNER is None else {"runner": AGENT_RUNNER}


def _fix(cls: str | None, source: str, ws) -> str:
    return "ok" if cls is None else f"{cls} ({classes.fix_text(cls, source=source, ws=ws)})"


def live_lines(ws, period_: dict) -> tuple[dict, list[str]]:
    """The identity check for every enabled source: ({source: class or None}, one line per source with its fix)."""
    check = _identity_check(ws, sources=ws.enabled_sources(), period=period_, **_runner_kw())
    found = {s: (check.get("classes") or {}).get(s) for s in ws.enabled_sources()}
    return found, [f"{source}: {_fix(cls, source, ws)}" for source, cls in found.items()]


def sign_in_lines(ws, period_: dict) -> tuple[dict, list[str]]:
    """One sign-in check per Google identity (`identity.groups`): ({email: class or None}, one line per identity)."""
    from mseo import identity

    found, lines = {}, []
    for email, group in identity.groups(ws, ws.enabled_sources()).items():
        found[email] = identity.sign_in_check(ws, group[0], period=period_, **_runner_kw())["failure_class"]
        lines.append(f"{email}: {_fix(found[email], group[0], ws)}")
    return found, lines


def run_agent_checks(ws, check) -> tuple[int, dict, list[str]]:
    """Run `check(ws, period)` under the browser lock after the pull seal: (exit code, classes, lines). Exit 3 with no
    record when the seal is stale or the lock stays held; else 0 when nothing has a class, 1 when anything does."""
    problems = seal_mod.check_seal(ws, scope=seal_mod.PULL)
    if problems:
        return EXIT_COULD_NOT_RUN, {}, ["the seal is not current: " + "; ".join(problems)]
    period_ = run_record.week_period(period(), ws.config["timezone"])
    with lock.browser_lock(wait_s=BROWSER_WAIT_S) as held:
        if not held:
            return EXIT_COULD_NOT_RUN, {}, [f"the browser lock stayed held for {BROWSER_WAIT_S:.0f} s "
                                            f"(holder pid {lock.holder('browser')})"]
        try:
            found, lines = check(ws, period_)
        except seal_mod.StaleSeal as exc:  # the seal changed after the pre-check
            return EXIT_COULD_NOT_RUN, {}, [f"the seal is not current: {exc}"]
    return (EXIT_FAIL if any(found.values()) else EXIT_OK), found, lines


def cmd_doctor(args, ctx) -> int:
    from mseo import sources

    ws = ctx.open(args.workspace)
    kind = "live" if args.live else "sign-in"
    if (args.live or args.sign_in) and not sources.browser_sources(ws):
        # these checks start a Chrome agent, which an API-only workspace never starts: refused before anything runs
        why = (f"doctor --{kind} drives Chrome, and {ws.slug} has no browser source (sealed workspaces are "
               "API-only); run mseo doctor without it for the API checks")
        ctx.emit({"status": "error", "check": kind, "classes": {}, "error": why, "messages": [why]})
        return EXIT_COULD_NOT_RUN
    if args.sign_in:
        power.hold_awake()  # the day-before sign-in job: the Mac stays awake until it exits
    if args.live or args.sign_in:
        code, found, lines = run_agent_checks(ws, live_lines if args.live else sign_in_lines)
        status = {EXIT_OK: "ok", EXIT_FAIL: "fail"}.get(code, "error")
        ctx.emit({"status": status, "check": kind, "classes": found,
                  "error": "; ".join(lines) if code == EXIT_COULD_NOT_RUN else None,
                  "messages": lines + [f"{kind} {ws.slug}: {status}"]})
        return code
    report = run(ws, chrome_state=CHROME_LOCAL_STATE)
    record = write_record(ws, report)
    msgs = [f"{'ok ' if c['ok'] else 'NO '} {c['check']} ({c['detail']})"
            + (f" fix: {c['fix']}" if not c["ok"] and c.get("fix") else "") for c in report.checks]
    msgs.append(f"preflight {report.period}: {record['status']}")
    ctx.emit({**record, "messages": msgs})
    return report.code


def register(sub, parents) -> None:
    p = sub.add_parser("doctor", parents=[parents.workspace, parents.json], help="Check a workspace is ready to run")
    agent = p.add_mutually_exclusive_group()
    agent.add_argument("--live", action="store_true",
                       help="Run the identity check now: one line per source with its class and fix")
    agent.add_argument("--sign-in", action="store_true",
                       help="Run one sign-in check per Google identity (what the day-before job runs)")
    p.set_defaults(func=cmd_doctor, command_id="doctor")
