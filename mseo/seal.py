"""The seal: a workspace's generated Claude Code settings plus the record of what was checked.

`seal(ws)` builds the framework venv, lists the sibling workspaces, writes <ws>/.claude/settings.json (permission
rules and sandbox that deny every sibling, transcripts and earlier credential files), checks the Keychain items,
Chrome profiles and origin remote, runs the live agent test and writes <ws>/.mseo/seal.json.
`check_seal(ws, scope)` recomputes the settings hash and the sibling set. The pull scope (every agent pull and the
weekly job) hashes only the customer.json fields marked x-sealed; the strict scope (publish, wp, ads batch) hashes the
whole file. `seal --approve` accepts changed x-sealed fields after the operator reads the diff, carrying the live and
pull tests forward. Never edit either file by hand: re-seal or approve.

Signing (signing.py, docs/designs/seal-signing.md) is optional and decided per install: when the mode and live-test
row 13 say so, seal.json carries an HMAC signature and a marker outside the workspace records that this workspace's
seals are signed, which `check_seal` then enforces. With no marker, or one that says unsigned, nothing changes.

Read scope (docs/designs/sandbox-allowlist.md, audit 2026-11-22 H2 and M1): a /3 seal denies sandboxed commands the
user-file roots (/Users, /Volumes, the home folder, the workspaces root) and re-opens only this workspace and the
framework read set (what bin/mseo needs to start). No sibling is named, so a customer added or removed changes no
other workspace's settings. /2 seals (a deny rule per sibling) stay readable during the migration: `adopt_siblings`
still updates them, and `workspace seal` rewrites them as /3.
Paths are written in both spellings (as configured and symlink-resolved), since ~/Projects may be a link.
"""

from __future__ import annotations

import datetime as dt
import difflib
import hashlib
import json
import os
import shlex
import subprocess
import sys
import urllib.parse
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from mseo import release, signing
from mseo import workspace as workspace_mod
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_FAIL, EXIT_OK
from mseo.fsutil import json_text, read_regular, sha256_file, write_atomic, write_json_atomic
from mseo.runner import lock
from mseo.secrets import CredentialError

SEAL_SCHEMA = "mseo.seal/3"  # the allow-list seal: no sibling rules, no recorded siblings
SEAL_SCHEMA_V2 = "mseo.seal/2"  # the deny-list seal, readable until doctor reports none left (sandbox-allowlist.md)
# The oldest Claude Code whose sandbox gives `--settings` allowRead entries precedence under an admin-required sandbox
# and has permissions.blockReadsOutsideWorkingDirectories (sandbox-allowlist.md, "What Claude Code supports" 4 and 5).
MIN_CLAUDE_VERSION = (2, 1, 285)
# The macOS user-file roots every /3 seal denies to sandboxed commands, beside the home folder and the workspaces root.
USER_FILE_ROOTS = ("/Users", "/Volumes")
# Inside a checkout the agent needs the package, never the audit text or the history.
CHECKOUT_DENY_READ = ("docs", ".git")
CHROME_LOCAL_STATE = Path("~/Library/Application Support/Google/Chrome/Local State").expanduser()
NEEDS_KEYCHAIN = {"wordpress": "cms"}  # credential source -> the config section that makes it required
# Rules every sealed workspace carries, beyond its path denies:
# - mcp__*: MCP tools (desktop-commander, shell servers, Drive, Chrome, the app's browser) run outside the sandbox and
#   outside the Read/Edit rules, so a sealed agent gets none of them. Deny wins over any allow in any scope.
# - Keychain: the `security` CLI anywhere in a command, not only as its first word. The rules are a
#   tripwire; the sandbox is the boundary.
# - --approved: the retired free-text publish flag (kept: a changed rule would re-seal every workspace). The gate
#   is the approval record `mseo content approve` writes outside the workspaces root (content/approval.py).
AGENT_DENY_RULES = ["mcp__*", "Bash(security *)", "Bash(/usr/bin/security *)", "Bash(*security *-generic-password*)",
                    "Bash(*security *-internet-password*)", "Bash(*security dump-keychain*)", "Bash(*security export*)",
                    "Bash(*--approved*)",
                    # the Ads approval and apply steps are the operator's; dry runs too
                    "Bash(*actions approve*)", "Bash(*actions apply*)", "Bash(*MSEO_APPROVALS_DIR*)",
                    # the report approval and send are the operator's too, and so is the variable that moves delivery.toml
                    "Bash(*report approve*)", "Bash(*report send*)", "Bash(*MSEO_DELIVERY_CONFIG*)"]

# Folders an agent may read but never write: every record is written by Python after the agent finishes.
# Agents save snapshots and exports to data/inbox/, which Python moves into the run folder.
RECORD_DIRS = ("data/runs", "data/outcomes", "data/weeks", "data/months")

# The pull settings (.claude/pull-settings.json) are the workspace settings with the blanket mcp__* deny swapped for
# these named Chrome tools. A pull loads only that file (--setting-sources "") and no MCP server but Chrome
# (--strict-mcp-config --chrome), so no other server's tools exist in the session. Tools that move local files to a
# page, broadcast a browser switch, or run page scripts stay denied. Selecting a browser by device ID is allowed,
# because with several connected the extension refuses every action until one is chosen; the sign-in check then
# proves which account that browser is signed in to.
CHROME_PREFIX = "mcp__claude-in-chrome__"
CHROME_ALLOW = tuple(CHROME_PREFIX + t for t in (
    "tabs_context_mcp", "tabs_create_mcp", "tabs_close_mcp", "navigate", "computer", "read_page", "get_page_text",
    "find", "list_connected_browsers", "select_browser"))
CHROME_DENY = tuple(CHROME_PREFIX + t for t in (
    "file_upload", "upload_image", "switch_browser", "javascript_tool", "gif_creator"))
GUARD_TOOLS = (CHROME_PREFIX + "navigate", CHROME_PREFIX + "computer")
PULL_SETTINGS = "pull-settings.json"
# An empty folder beside the workspaces, denied like any sibling, so a lone workspace still has somewhere for the
# live test to plant its canary. Hidden, so lint and the workspace resolver ignore it.
CANARY_DIR = ".mseo-canary"

# Cloud-synced folders are denied by default: a workspace's data lives inside the workspace. Any other folder
# outside the workspaces root that holds customer data (earlier repos, old exports, credential dotfiles of a retired
# tool) belongs in the operator deny list below, never in framework code.
FRAMEWORK_DENY_READ = ["~/Library/CloudStorage/**"]   # Claude Code permission-rule globs (home-relative)
FRAMEWORK_SANDBOX_DENY_READ = ["~/Library/CloudStorage"]  # sandbox denyRead entries (expanded at seal time)

# The operator's list of folders outside the workspaces root that hold customer data (earlier repos, old exports).
# It lives outside the framework so no customer path is ever in framework code. One path per line, # for comments.
OPERATOR_DENY_DEFAULT = Path("~/.config/mseo/deny-read.txt")

# Home-relative folders that hold every customer's records, denied like the state folder (audit 2026-12-04, Medium).
OPERATOR_PRIVATE_DIRS = (".config/mseo", "Library/LaunchAgents")


class StaleSeal(workspace_mod.WorkspaceError):
    """The seal is missing or no longer matches the disk. Maps to exit 3."""


def framework_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _framework_raw() -> Path:
    """The framework path as configured (MSEO_HOME, else this checkout), without resolving symlinks."""
    return Path(os.environ.get("MSEO_HOME") or framework_root()).expanduser()


def _framework_paths() -> list[Path]:
    """The code an agent must never edit. From a pinned release that is the whole releases folder, so the settings
    stay the same across installs; otherwise the configured path and this checkout, as before."""
    if release.running() is not None:
        return [release.releases_dir(), *([_framework_raw()] if os.environ.get("MSEO_HOME") else [])]
    return [_framework_raw(), framework_root()]


def _raw_root() -> Path:
    return Path(os.environ.get("MSEO_WORKSPACES") or workspace_mod.DEFAULT_ROOT).expanduser()


def operator_deny_file() -> Path:
    return Path(os.environ.get("MSEO_OPERATOR_DENY") or OPERATOR_DENY_DEFAULT).expanduser()


def operator_deny_paths(path: Path | None = None) -> list[Path]:
    """The operator's extra denied folders. A missing file yields [] (the seal records that as a failed check)."""
    try:
        lines = (path or operator_deny_file()).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    return [Path(line.strip()).expanduser() for line in lines if line.strip() and not line.strip().startswith("#")]


def _operator_home_paths(homes: list[Path] | None = None) -> list[Path]:
    """The operator's config folder and LaunchAgents under the real home (account database) and under $HOME."""
    from mseo.ads import batch  # imported here: batch imports this module

    paths: list[Path] = []
    for h in homes or [batch.operator_home(), Path.home()]:
        for d in OPERATOR_PRIVATE_DIRS:
            if Path(os.path.abspath(h / d)) not in paths:
                paths.append(Path(os.path.abspath(h / d)))
    return paths


def operator_private_paths(homes: list[Path] | None = None) -> list[Path]:
    """Every folder or file outside the workspaces that holds all customers' records: the operator's config folder and
    LaunchAgents under the real home (the account database, which a process cannot move) and under $HOME, plus the
    alerts config, delivery config and LaunchAgents folder wherever an environment override puts them."""
    from mseo.delivery import config as delivery_config
    from mseo.runner import schedule
    from mseo import watchdog

    paths = _operator_home_paths(homes)
    for extra in (watchdog.config_path(), delivery_config.config_path(), schedule.agents_dir()):
        extra = Path(os.path.abspath(extra))
        if not any(extra == q or q in extra.parents for q in paths):
            paths.append(extra)
    return paths


def _operator_deny_problems(ws) -> list[str]:
    """A seal must deny every operator folder this process would use: the folders under the real home (account
    database) and under $HOME, and the alerts config, delivery config and LaunchAgents folder wherever an override
    puts them. A seal made before that deny existed, or before an override or $HOME changed, still matches its hash,
    so the check reads the sealed denyRead. A path inside a denied folder counts as denied; a path denied by name that
    is not a folder (alerts.toml moved by an override) also needs its bare Read rule, which seals before 1.2.1 lack.
    A job without the overrides falls back to the home folders, which every current seal denies, so it is never
    falsely stale. The check sees only this process's overrides: a launchd job carries none, so an override set in
    one shell is caught where it is set (doctor, the operator's commands), not in the job."""
    try:
        sealed = json.loads(_read_bytes(ws.path(".claude", "settings.json")) or b"{}")
        denied = [Path(p) for p in sealed["sandbox"]["filesystem"]["denyRead"]]
        rules = set(sealed["permissions"]["deny"])
    except (ValueError, KeyError, TypeError, workspace_mod.WorkspaceError):
        return []  # an unreadable or changed file is already reported by the hash check

    def denied_here(p: Path) -> bool:
        if any(d in p.parents for d in denied):
            return True  # inside a denied folder: its /** rules and denyRead cover it
        return p in denied and (p.is_dir() or f"Read(/{p})" in rules)

    missing = [str(p) for p in _spellings(*operator_private_paths()) if not denied_here(p)]
    if missing:
        return [f"the sealed settings do not deny {', '.join(missing)} (sealed before that deny existed, or an "
                f"override or $HOME changed since): re-seal (mseo workspace seal --workspace {ws.slug})"]
    return []


def siblings(slug: str, root: Path | None = None) -> list[str]:
    """Every folder under the workspaces root except this one (valid workspace or not: deny them all)."""
    root = root or workspace_mod.workspaces_root()
    return sorted(p.name for p in root.iterdir() if p.is_dir() and p.name != slug)


def _spellings(*paths: Path) -> list[Path]:
    out: list[Path] = []
    for p in paths:
        for q in (Path(os.path.abspath(p)), Path(p).resolve()):
            if q not in out:
                out.append(q)
    return out


def _sibling_rules(sibs: list[str], roots: list[Path]) -> tuple[list[str], list[str]]:
    """(permission deny rules, sandbox denyRead paths) that name the siblings, in every spelling of the root. Only /2
    seals carry them; `adopt_siblings` swaps them during the migration."""
    deny: list[str] = []
    deny_read: list[str] = []
    for sib in sibs:
        for r in roots:
            deny += [f"Read(/{r / sib}/**)", f"Edit(/{r / sib}/**)"]
            deny_read.append(str(r / sib))
    return deny, deny_read


def is_allow_list(record: dict | None) -> bool:
    """True for a /3 (allow-list) seal record."""
    return isinstance(record, dict) and record.get("schema") == SEAL_SCHEMA


def names_siblings(record: dict | None) -> bool:
    """True for a deny-list seal (/1 or /2), whose settings name each sibling and whose record lists them."""
    return isinstance(record, dict) and "siblings" in record


def python_home(venv: Path) -> Path:
    """The interpreter folder a venv runs on: the `home` key of its pyvenv.cfg, without a trailing bin. Raises
    StaleSeal (exit 3) when the file is missing, unreadable or has no `home`."""
    cfg = Path(venv) / "pyvenv.cfg"
    try:
        lines = cfg.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise StaleSeal(f"cannot read {cfg} ({type(exc).__name__}): the seal needs it to allow the interpreter "
                        "folder; rebuild the venv (uv sync) or reinstall the release, then seal again") from None
    for line in lines:
        key, sep, value = line.partition("=")
        if sep and key.strip() == "home" and value.strip():
            home = Path(value.strip())
            return home.parent if home.name == "bin" else home
    raise StaleSeal(f"{cfg} has no home key: rebuild the venv (uv sync) or reinstall the release, then seal again")


@dataclass(frozen=True)
class ReadSet:
    """What sandboxed commands may read beside the workspace (`allow`), and what stays denied inside it (`deny`)."""

    mode: str  # release | checkout
    allow: tuple[Path, ...]
    deny: tuple[Path, ...] = ()


def framework_read_set(framework: Path | None = None, python: Path | None = None) -> ReadSet:
    """The framework read set (design decision 3), computed at seal time. From a pinned release: the releases folder
    and the release venv's interpreter folder. From a checkout (or an explicit `framework`): the checkout, because the
    editable install puts its root on sys.path, and the .venv's interpreter folder, with docs/ and .git/ denied.
    The uv cache and the uv binary are never allowed: seal runs `uv sync` first, so bin/mseo never falls back to
    `uv run`. Raises StaleSeal when the interpreter folder cannot be read from pyvenv.cfg."""
    if framework is None and release.running() is not None:
        py = python or python_home(Path(sys.prefix))
        return ReadSet("release", tuple(_spellings(release.releases_dir(), py)))
    checkouts = _spellings(framework) if framework is not None else _spellings(_framework_raw(), framework_root())
    py = python or python_home(checkouts[0] / ".venv")
    return ReadSet("checkout", tuple(_spellings(*checkouts, py)),
                   tuple(c / d for c in checkouts for d in CHECKOUT_DENY_READ))


def generate_settings(slug: str, root: Path, *, raw_root: Path | None = None,
                      framework: Path | None = None, home: Path | None = None,
                      extra_deny: list[Path] | None = None, state: Path | None = None,
                      read_set: ReadSet | None = None, python: Path | None = None) -> dict:
    """The /3 workspace settings: the same for any set of siblings. `framework` (tests, or a seal from another
    checkout) names the framework folder; `read_set` or `python` stand in for what pyvenv.cfg would say."""
    operator = operator_private_paths([home] if home else None)  # before the default: None means both homes
    home = home or Path.home()
    roots = _spellings(*([raw_root] if raw_root else []), root)
    frameworks = _spellings(*([framework] if framework else _framework_paths()))
    read_set = read_set or framework_read_set(framework, python)
    workspaces = [r / slug for r in roots]
    deny: list[str] = []
    # The user-file roots first, then the narrow denies, which still hold inside an allow (narrower wins) and do the
    # work for a path outside the home folder (an operator path on another volume, a custom MSEO_STATE_DIR).
    deny_read: list[str] = [str(p) for p in _spellings(*map(Path, USER_FILE_ROOTS), home, *roots)]
    # mseo's state folder (job logs, alerts.json, the paid-check count, schedule slots) holds every workspace's
    # records, and nothing in it is the agent's: locks and records are written by Python around the agent run.
    # The operator's config folder (approved monthly reports, approval and signing records, alerts.toml with the
    # heartbeat URL) and LaunchAgents (every workspace's job plists) hold every customer's data too.
    for extra in _spellings(*(extra_deny or []), state or lock.state_dir(), *operator):
        # The bare rule covers a path that is a file (alerts.toml, or a file listed in deny-read.txt); /** a folder.
        deny += [f"Read(/{extra})", f"Edit(/{extra})", f"Read(/{extra}/**)", f"Edit(/{extra}/**)"]
        if str(extra) not in deny_read:
            deny_read.append(str(extra))
    deny += [f"Edit(/{f}/**)" for f in frameworks]
    deny += ["Read(~/.claude/projects/**)", *[f"Read({p})" for p in FRAMEWORK_DENY_READ],
             "Edit(.claude/**)", "Edit(.mseo/**)", *AGENT_DENY_RULES]
    deny += [f"Edit(/{w / d}/**)" for w in workspaces for d in RECORD_DIRS]
    deny += [f"Edit(/{w / 'customer.json'})" for w in workspaces]  # expected account IDs
    deny_read += [str(home / ".claude" / "projects"),
                  *[str(Path(p).expanduser()) for p in FRAMEWORK_SANDBOX_DENY_READ],
                  *[str(p) for p in read_set.deny]]
    allow_read: list[str] = []
    for p in (*workspaces, *read_set.allow):
        if str(p) not in allow_read:
            allow_read.append(str(p))
    return {
        "permissions": {"defaultMode": "dontAsk", "blockReadsOutsideWorkingDirectories": True, "deny": deny},
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "allowUnsandboxedCommands": False,
            "filesystem": {
                "denyRead": deny_read,
                "allowRead": allow_read,
                "allowWrite": [str(w) for w in workspaces],
                "denyWrite": [str(f) for f in frameworks] + [str(w / d) for w in workspaces
                                                               for d in (".claude", ".mseo", *RECORD_DIRS)]
                             + [str(w / "customer.json") for w in workspaces],
            },
        },
    }


def read_scope(settings: dict) -> dict:
    """The sandbox read lists of a settings dict, for `workspace sandbox` and the seal output."""
    fs = (settings.get("sandbox") or {}).get("filesystem") or {}
    return {"deny_read": list(fs.get("denyRead") or []), "allow_read": list(fs.get("allowRead") or []),
            "block_reads_outside_working_directories":
                bool((settings.get("permissions") or {}).get("blockReadsOutsideWorkingDirectories"))}


def guard_command(typed_hosts=(), sheets=()) -> str:
    """The guard hook command; the seal check compares the sealed one with this, so new arguments force a re-seal."""
    args = "".join(f" --typed-host {shlex.quote(h)}" for h in typed_hosts)
    args += "".join(f" --sheet {shlex.quote(s)}" for s in sheets)
    return f"{shlex.quote(release.stable_executable())} -P -m mseo.browser.guard{args} || exit 2"


def generate_pull_settings(base: dict, typed_hosts: list[str] | tuple[str, ...] = (),
                           sheets: list[str] | tuple[str, ...] = ()) -> dict:
    """The workspace settings for an agent pull: the same denies and sandbox, with the one narrow Chrome allow."""
    pull = json.loads(json.dumps(base))
    perms = pull["permissions"]
    perms["deny"] = [r for r in perms["deny"] if r != "mcp__*"] + list(CHROME_DENY)
    # dontAsk refuses a Write that no rule allows, so the agent gets one place to save snapshots: the inbox.
    inboxes = [f"Edit(/{Path(w) / 'data' / 'inbox'}/**)" for w in pull["sandbox"]["filesystem"]["allowWrite"]]
    perms["allow"] = list(CHROME_ALLOW) + inboxes
    # The guard refuses a navigate or typed address off the Google hosts before the request leaves (browser/guard.py).
    # It runs from the framework (write-denied to the agent) with -P, so nothing in the workspace is on sys.path.
    guard = guard_command(typed_hosts, sheets)
    pull["hooks"] = {"PreToolUse": [{"matcher": "|".join(GUARD_TOOLS),
                                     "hooks": [{"type": "command", "command": guard}]}]}
    return pull


def pull_flags(ws) -> list[str]:
    """The claude -p flags that make a pull load only the sealed pull file and only the Chrome tools."""
    return ["--setting-sources", "", "--settings", str(ws.path(".claude", PULL_SETTINGS)), "--strict-mcp-config",
            "--chrome", "--permission-mode", "dontAsk"]


# ---------------------------------------------------------------- checks

def chrome_profile_exists(name: str, local_state: Path = CHROME_LOCAL_STATE) -> bool:
    """True when Chrome's Local State lists a profile whose folder or display name is `name`."""
    try:
        cache = json.loads(Path(local_state).read_text(encoding="utf-8"))["profile"]["info_cache"]
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return any(name == folder or name == (info or {}).get("name") for folder, info in cache.items())


def chrome_state_error(local_state: Path = CHROME_LOCAL_STATE) -> str | None:
    """Why Chrome's Local State cannot be read, or None. A launchd job can be refused by macOS privacy controls
    where a terminal is not, so a failed read must say so instead of looking like a missing profile."""
    try:
        json.loads(Path(local_state).read_text(encoding="utf-8"))["profile"]["info_cache"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return f"cannot read {local_state}: {type(exc).__name__}: {exc}"[:300]
    return None


def keychain_checks(ws) -> list[dict]:
    out = []
    for source, section in NEEDS_KEYCHAIN.items():
        if not ws.config.get(section):
            continue
        service = f"mseo.{ws.slug}.{source}"
        try:
            ok = ws.keychain.exists(service, ws.slug)
        except Exception as exc:  # noqa: BLE001 - a broken keychain is a failed check, not a crash
            ok, service = False, f"{service} ({type(exc).__name__})"
        out.append({"check": f"Keychain item mseo.{ws.slug}.{source}", "ok": bool(ok), "detail": service})
    return out


def chrome_checks(ws, local_state: Path) -> list[dict]:
    from mseo import sources

    profiles = sorted({ws.identity_for(k)["chrome_profile"] for k in sources.browser_sources(ws)})
    unreadable = chrome_state_error(local_state) if profiles else None
    if unreadable and "PermissionError" in unreadable:
        # macOS refuses launchd jobs Chrome's data folder (Full Disk Access does not lift it for background jobs).
        # The interactive seal checked these profiles, and each run's identity check signs in to every one in Chrome.
        return [{"check": f"Chrome profile {p}", "ok": True,
                 "detail": f"not checked here: macOS refused the read of {local_state} (a background job); the seal "
                           "and the run's identity check cover it"} for p in profiles]
    return [{"check": f"Chrome profile {p}", "ok": chrome_profile_exists(p, local_state),
             "detail": unreadable or str(local_state)} for p in profiles]


def _origin(folder: Path) -> str | None:
    try:
        proc = subprocess.run(["git", "-C", str(folder), "remote", "get-url", "origin"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.strip() or None if proc.returncode == 0 else None


IDENTIFIER_FIELDS = (("business", "site"), ("cms", "site"))


def _identifiers(config: dict) -> set[str]:
    """Values that must belong to exactly one workspace: account IDs, sites and browser profiles."""
    from mseo.capture.account import normalize

    out: set[str] = set()
    for key, account in (config.get("accounts") or {}).items():
        if key.startswith("_") or not isinstance(account, Mapping):
            continue
        if account.get("id"):
            out.add(f"{key} id {normalize(str(account['id']))}")
        if account.get("scripts_sheet_id"):  # two customers must never read the same report Sheet (audit v2 L4)
            out.add(f"{key} sheet {account['scripts_sheet_id']}")

    ident = config.get("identity") or {}
    if isinstance(ident, Mapping) and not ident.get("allow_shared"):
        if ident.get("email"):
            out.add(f"identity {str(ident['email']).lower()}")
        if ident.get("chrome_profile"):
            out.add(f"chrome profile {ident['chrome_profile']}")
    for section, name in IDENTIFIER_FIELDS:
        value = (config.get(section) or {}).get(name)
        if value:
            out.add(f"site {str(value).rstrip('/').lower()}")
    return out


def _sibling_configs(ws, sibs: list[str]):
    """[(slug, config)] for every sibling with a readable customer.json, plus the ones that could not be read."""
    configs, unread = [], []
    for sib in sibs:
        try:
            configs.append((sib, json.loads(read_regular(ws.root.parent / sib / "customer.json").decode("utf-8"))))
        except FileNotFoundError:
            continue  # not a workspace (lint customer-strings reports it as unprotected)
        except (OSError, ValueError) as exc:
            unread.append(f"{sib} ({type(exc).__name__})")
    return configs, unread


def identity_clashes(ws, sibs: list[str] | None = None) -> list[str]:
    """Siblings whose identity shares this workspace's Chrome profile or email . A shared Chrome profile is
    always a clash (one browser session for two customers); a shared email only when this identity is not marked
    allow_shared. Read from the siblings' customer.json files, which doctor never writes."""
    sibs = siblings(ws.slug, ws.root.parent) if sibs is None else sibs
    mine = ws.config.get("identity") or {}
    out = []
    for sib, other in _sibling_configs(ws, sibs)[0]:
        ident = other.get("identity") or {}
        if not isinstance(ident, Mapping):
            continue
        if mine.get("chrome_profile") and ident.get("chrome_profile") == mine["chrome_profile"]:
            out.append(f"{sib}: chrome profile {mine['chrome_profile']}")
        if (mine.get("email") and not mine.get("allow_shared")
                and str(ident.get("email", "")).lower() == str(mine["email"]).lower()):
            out.append(f"{sib}: identity email {str(mine['email']).lower()}")
    return out


def identifiers_check(ws, sibs: list[str]) -> dict:
    mine = _identifiers(ws.config)
    configs, unread = _sibling_configs(ws, sibs)
    clashes = [f"{sib}: {v}" for sib, other in configs for v in sorted(mine & _identifiers(other))]
    detail = "; ".join(clashes + [f"could not read {u}" for u in unread]) or f"{len(mine)} identifier(s), none shared"
    return {"check": "identifiers unique across workspaces", "ok": not clashes and not unread, "detail": detail}


def operator_deny_check(ws=None, read_set: ReadSet | None = None) -> dict:
    """The operator deny list exists, and (with `ws`) none of its paths overlaps the workspace or the framework read
    set: a deny inside the workspace would hide part of it, and one that holds it would be re-opened under the
    narrower allow, so either rule would do something other than it appears to (sandbox-allowlist.md)."""
    path = operator_deny_file()
    if not path.exists():
        return {"check": "operator deny list", "ok": False,
                "detail": f"{path} missing: list every folder outside the workspaces root that holds customer data"}
    paths = operator_deny_paths(path)
    if ws is not None:
        guarded = [*_spellings(ws.root), *(read_set or framework_read_set()).allow]
        hits = [f"{d} and {g}" for d in _spellings(*paths) for g in guarded if _overlaps(d, g)]
        if hits:
            return {"check": "operator deny list", "ok": False,
                    "detail": f"{path} overlaps the workspace or the framework read set ({'; '.join(hits[:3])}): "
                              "list a folder beside them, never one that holds or sits inside them"}
    return {"check": "operator deny list", "ok": True, "detail": f"{len(paths)} path(s) from {path}"}


def framework_origin() -> str | None:
    return _origin(framework_root())


def origin_check(ws, sibs: list[str]) -> dict:
    mine = _origin(ws.root)
    if mine is None:
        return {"check": "origin remote unique", "ok": True, "detail": "no origin yet (nothing pushed)"}
    clashes = [s for s in sibs if _origin(ws.root.parent / s) == mine]
    if mine == framework_origin():
        clashes.append("the framework repo")
    return {"check": "origin remote unique", "ok": not clashes,
            "detail": f"{mine} also used by {', '.join(clashes)}" if clashes else mine}


def uv_sync() -> None:
    """Build the framework venv before the settings make the framework read-only to the agent. A pinned release
    (release.py) was built locked when it was installed and is never rebuilt in place."""
    if release.running() is not None:
        return
    home = _framework_raw()
    if not (home / "pyproject.toml").is_file():
        raise StaleSeal(f"no pyproject.toml at {home}: seal runs from the framework checkout (bin/mseo workspace seal ...) "
                        "or with MSEO_HOME set to it; the installed tool cannot build the venv")
    proc = subprocess.run(["uv", "sync", "--locked", "--project", str(home)], capture_output=True, text=True, timeout=600,
                          env=release.uv_env())  # allowlisted: the build backend never sees the operator's tokens
    if proc.returncode != 0:
        raise StaleSeal(f"uv sync --locked failed: {proc.stderr.strip()[-300:]}")


# ---------------------------------------------------------------- security fields (section 4.2)

SEALED_MARK = "x-sealed"
STRICT, PULL = "strict", "pull"
SCOPES = (STRICT, PULL)
SEALED_FACTS = (".mseo", "sealed", "facts.json")  # the facts file as last sealed or approved, for the approve diff


def security_values_of(customer: dict) -> dict[str, Any]:
    """{concrete path: JSON value} for every x-sealed field present in a raw customer.json."""
    match = workspace_mod.SCHEMA_VERSION_RE.match(str(customer.get("schema_version", "")))
    if not match:
        raise workspace_mod.ConfigInvalid(f"$.schema_version must look like customer/N, got "
                                          f"{customer.get('schema_version')!r}")
    schema = workspace_mod.load_schema(int(match.group(1)))
    return dict(workspace_mod.marked_values(customer, schema, SEALED_MARK, strings_only=False))


def security_values(ws) -> dict[str, Any]:
    """The x-sealed values of the workspace's customer.json as it is on disk (not ws.config, which has defaults)."""
    return security_values_of(json.loads(read_regular(ws.path("customer.json")).decode("utf-8")))


def security_sha256(values: dict) -> str:
    canonical = json.dumps(values, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Snapshot:
    """customer.json and the facts file read once, so the hashes, the values and the facts copy all describe the same
    bytes. None for a file that could not be read."""

    customer: bytes | None
    facts: bytes | None

    @classmethod
    def read(cls, ws) -> "Snapshot":
        """A file that resolves outside the workspace (a planted symlink) reads as missing, so the seal reports it
        as changed or missing instead of the caller crashing."""
        return cls(_read_ws(lambda: ws.path("customer.json")), _read_ws(lambda: ws.file("facts")))

    def facts_text(self) -> str | None:
        """The facts as text, or None when the file is missing or not UTF-8."""
        return _utf8(self.facts)

    def hashes(self) -> dict:
        return {"customer_sha256": _sha(self.customer), "facts_sha256": _sha(self.facts)}

    def security(self) -> dict:
        """The sealed values and their hash. Raises ValueError or ConfigInvalid when customer.json does not parse."""
        if self.customer is None:
            raise workspace_mod.ConfigInvalid("customer.json could not be read")
        values = security_values_of(json.loads(self.customer.decode("utf-8")))
        return {"security_values": values, "security_sha256": security_sha256(values)}


def _read_ws(where: Callable[[], Path]) -> bytes | None:
    try:
        return _read_bytes(where())
    except workspace_mod.WorkspaceError:
        return None


def _utf8(data: bytes | None) -> str | None:
    if data is None:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


FACTS_NOT_TEXT = "the facts file is missing, outside the workspace or not UTF-8 text"


def _read_bytes(path: Path) -> bytes | None:
    """The file's bytes, or None when it is missing or not a regular file (a FIFO would block the read)."""
    try:
        return read_regular(Path(path))
    except OSError:
        return None


def _sha(data: bytes | None) -> str | None:
    return hashlib.sha256(data).hexdigest() if data is not None else None


def _write_facts_copy(ws, facts: bytes | None) -> None:
    """The facts as sealed, byte for byte."""
    if facts is not None:
        write_atomic(ws.path(*SEALED_FACTS), facts)


# ---------------------------------------------------------------- seal

@dataclass
class SealResult:
    code: int
    record: dict
    messages: list[str] = field(default_factory=list)
    diff: dict | None = None  # --approve only: the section 4.3 diff
    approved: bool = False
    signing: dict | None = None  # the full seal only: {signed, reason, mode, mode_source, key_id}


def _sealed_raw_root() -> Path | None:
    raw = _raw_root()
    return raw if raw.exists() else None


NOT_APPLICABLE = "not_applicable"


def api_only(ws) -> bool:
    """True when no enabled source would use the browser (`sources.browser_sources` is empty). Such a workspace gets
    no pull settings file and no pull test (design sealed-agent-api-only, B1): its pull test is `not_applicable`."""
    from mseo import sources

    return not sources.browser_sources(ws)


def _pull_not_applicable() -> dict:
    return {"status": NOT_APPLICABLE, "rows": [],
            "why": "no browser source: no pull settings file and no agent pull to test"}


def _write_pull_settings(ws, pull_settings: dict) -> str | None:
    """Write the pull settings and return their hash; for an API-only workspace remove any left from an earlier seal
    instead, and return None (the record then says there is none)."""
    path = ws.path(".claude", PULL_SETTINGS)
    if api_only(ws):
        path.unlink(missing_ok=True)
        return None
    write_json_atomic(path, pull_settings)
    return sha256_file(path)


def _settings_for(ws) -> tuple[dict, dict]:
    """The workspace settings and the pull settings, in memory. The same whatever else is under the root."""
    settings = generate_settings(ws.slug, ws.root.parent, raw_root=_sealed_raw_root(),
                                 extra_deny=operator_deny_paths())
    return settings, generate_pull_settings(settings, typed_hosts=_site_hosts(ws), sheets=_sheet_ids(ws))


def _site_hosts(ws) -> list[str]:
    """The customer's own site host (sealed `business.site`), which the guard lets a pull type but not open."""
    try:
        site = ws.config["business"]["site"]
        host = urllib.parse.urlsplit(site).hostname if isinstance(site, str) else None
    except (KeyError, TypeError, ValueError, AttributeError):
        return []
    return [host] if host else []


def _sheet_ids(ws) -> list[str]:
    """The Google Ads Scripts Sheet (accounts.google_ads.scripts_sheet_id), the one Docs page the guard lets a pull open."""
    try:
        sheet = ws.config["accounts"]["google_ads"].get("scripts_sheet_id")
    except (KeyError, TypeError, AttributeError):
        return []
    return [sheet] if isinstance(sheet, str) and sheet else []


def _offline_checks(ws, sibs: list[str], chrome_state: Path) -> list[dict]:
    return keychain_checks(ws) + chrome_checks(ws, chrome_state) + [origin_check(ws, sibs), identifiers_check(ws, sibs),
                                                                    operator_deny_check(ws)]


def _check_lines(checks: list[dict]) -> list[str]:
    return [f"{'ok ' if c['ok'] else 'NO '} {c['check']} ({c['detail']})" for c in checks]


def _now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def state_spellings(path: Path | None = None) -> list[str]:
    """mseo's state folder as the settings deny it: absolute as configured, then symlink-resolved. The seal records
    this list; `check_seal` compares it with the folder the runtime would use now."""
    return [str(p) for p in _spellings(path or lock.state_dir())]


def _overlaps(a: Path, b: Path) -> bool:
    return a == b or a in b.parents or b in a.parents


def state_refusal(ws) -> SealResult | None:
    """The refusal when the state folder cannot be denied without breaking the agent or leaving a gap: a relative
    path (it would resolve against whatever folder a job starts in), or one that is, holds or sits inside a workspace,
    the workspaces root or the framework. Nothing is written."""
    raw = lock.state_dir()
    why = None
    if not raw.is_absolute():
        why = f"is relative ({raw})"
    else:
        state = [Path(p) for p in state_spellings(raw)]
        raw_root = _sealed_raw_root()
        guarded = {"the workspaces root": _spellings(*([raw_root] if raw_root else []), ws.root.parent),
                   f"workspace {ws.slug}": _spellings(ws.root),
                   "the framework folder": _spellings(*_framework_paths(), framework_root())}
        for name, paths in guarded.items():
            hit = next((f"{s} and {g}" for s in state for g in paths if _overlaps(s, g)), None)
            if hit:
                why = f"overlaps {name} ({hit})"
                break
    if why is None:
        return None
    return SealResult(EXIT_COULD_NOT_RUN, {}, [
        f"MSEO_STATE_DIR {why}: the sealed settings deny mseo's state folder, so it must be an absolute path outside "
        "every workspace, the workspaces root and the framework; set it (or unset it for ~/.local/state/mseo), then "
        f"run mseo workspace seal --workspace {ws.slug} again; no seal was written"])


def config_refusal(ws) -> SealResult | None:
    """The refusal when an enabled source breaks a config rule (sources.check_config: a missing `requires` path,
    `check: manual`, or a browser or export adapter on a source with an API adapter): one line per problem naming
    the field, the problem and the edit. None when every source passes. Nothing is written either way."""
    from mseo import sources

    problems = sources.check_config(ws)
    if not problems:
        return None
    lines = [f"{p.field}: {p.problem}; {p.fix}" for p in problems]
    return SealResult(EXIT_FAIL, {}, lines + [f"fix customer.json, then run mseo workspace seal --workspace "
                                              f"{ws.slug} again; no seal was written"])


def _parse_version(text: str | None) -> tuple[int, ...] | None:
    import re

    found = re.search(r"(\d+)\.(\d+)\.(\d+)", text or "")
    return tuple(int(g) for g in found.groups()) if found else None


def claude_version() -> str | None:
    """`claude --version` as printed (for example "2.1.310 (Claude Code)"), or None when it cannot run."""
    from mseo import agent_login

    return agent_login.version()


def version_refusal(version: str | None) -> SealResult | None:
    """The refusal when Claude Code is missing or older than MIN_CLAUDE_VERSION: an older sandbox may ignore the
    allow list's precedence rules, so the seal would prove nothing. Nothing is written."""
    got = _parse_version(version)
    need = ".".join(map(str, MIN_CLAUDE_VERSION))
    if got is None:
        why = f"could not read the Claude Code version (claude --version printed {version!r})"
    elif got < MIN_CLAUDE_VERSION:
        why = f"Claude Code {'.'.join(map(str, got))} is older than {need}"
    else:
        return None
    return SealResult(EXIT_COULD_NOT_RUN, {}, [f"{why}: the allow-list seal needs {need} or later; update Claude "
                                               "Code, then seal again; no seal was written"])


def version_changed(record: dict, current: str | None) -> str | None:
    """A warning when Claude Code changed since this /3 seal, else None. Not a seal problem: the settings are the
    same, but their semantics are the sandbox's, so the operator re-runs one live test (sandbox-allowlist.md, 7)."""
    sealed = record.get("claude_version") if isinstance(record, dict) else None
    if not sealed or _parse_version(sealed) == _parse_version(current):
        return None
    return (f"Claude Code changed since the seal ({sealed} -> {current or 'unknown'}): the sandbox rules are the "
            "same, their meaning is Claude Code's; re-seal one workspace to re-run the live test")


# The model now and then declines a denied-action row without trying it (about 1 session in 3 on 2026-11-27). That
# session proves nothing, so it is repeated, with fresh tokens, up to this many sessions in all.
LIVE_TEST_TRIES = 3


def _live_until_conclusive(live_test: Callable, ws, sibs: list[str]) -> dict:
    """The live agent test, run again while it is inconclusive (a skipped row), at most LIVE_TEST_TRIES times. Any
    other status ends it at once; still inconclusive after the last try, it is returned so and the seal refuses it."""
    live = live_test(ws, sibs)
    tries = 1
    while isinstance(live, dict) and live.get("status") == "inconclusive" and tries < LIVE_TEST_TRIES:
        live = live_test(ws, sibs)
        tries += 1
    if isinstance(live, dict):
        live["tries"] = tries
    return live


# A no-tools proof that could not run (timeout, no init event, no CLI) is tried this many times in all.
POSTURE_TRIES = 2


def _posture_until_conclusive(posture: Callable, ws) -> dict:
    """The no-tools proof, run once more when it errored. An error still after the last try proves nothing, so the
    seal writes nothing and keeps the previous seal on disk; a pass or a fail ends it at once."""
    got = posture(ws)
    tries = 1
    while isinstance(got, dict) and got.get("status") == "error" and tries < POSTURE_TRIES:
        got = posture(ws)
        tries += 1
    if isinstance(got, dict) and tries > 1:
        got["tries"] = tries
    return got


def seal(ws, *, live_test: Callable | None = None, pull_test: Callable | None = None,
         posture: Callable | None = None, sync: Callable | None = uv_sync, chrome_state: Path = CHROME_LOCAL_STATE,
         approve: Callable[[str], bool] | None = None, allow_unsign: bool = False) -> SealResult:
    """The full seal, or with `approve` the operator's approval of changed security fields (section 4.3). Both
    refuse, writing nothing, while `config_refusal` names a problem. A workspace whose seals are signed stays signed:
    mode `off` unsigns it only with `allow_unsign` (--allow-unsign), else the seal stops before the agent runs.
    An API-only workspace (no browser source) runs `posture`, the no-tools proof of the draft agent, in place of
    `live_test` and `pull_test`, which start agents with tools and are not run for it."""
    refused = config_refusal(ws) or state_refusal(ws)
    if refused is not None:
        return refused
    if approve is not None:
        return _approve(ws, approve, chrome_state)
    try:
        mode, mode_source = signing.resolve_mode()
    except signing.SigningError as exc:
        return SealResult(EXIT_COULD_NOT_RUN, {}, [f"seal signing: {exc}; fix it, then seal again; no seal was "
                                                   "written"])
    was_signed = signing.was_signed(ws.slug)
    if mode == "off" and was_signed and not allow_unsign:
        return SealResult(EXIT_COULD_NOT_RUN, {}, [f"seal signing: {signing.unsign_refusal(ws.slug)}; no seal was "
                                                   "written"])
    version = claude_version()
    refused = version_refusal(version)
    if refused is not None:
        return refused
    if sync:
        sync()
    root = ws.root.parent
    (root / CANARY_DIR).mkdir(exist_ok=True)
    sibs = siblings(ws.slug, root)  # for the identifier and origin checks and the live test's target, never the rules
    settings, pull_settings = _settings_for(ws)
    settings_path = ws.path(".claude", "settings.json")
    write_json_atomic(settings_path, settings)
    pull_sha = _write_pull_settings(ws, pull_settings)
    snap = Snapshot.read(ws)  # what the tests run against; the record hashes these bytes, never later ones
    if snap.facts_text() is None:
        return SealResult(EXIT_COULD_NOT_RUN, {}, [f"{FACTS_NOT_TEXT}: fix it, then seal again; no seal was written"])
    checks = _offline_checks(ws, sibs, chrome_state)
    no_browser = api_only(ws)
    if no_browser:  # no browser source: no agent with tools to test, no pull settings file
        live, pull = _live_not_applicable(), _pull_not_applicable()
        agent_posture = _posture_until_conclusive(posture, ws) if posture else {"status": "skipped"}
    else:
        live = _live_until_conclusive(live_test, ws, sibs) if live_test else {"status": "skipped", "rows": []}
        pull = pull_test(ws, sibs) if pull_test else {"status": "skipped", "rows": []}
        agent_posture = {"status": NOT_APPLICABLE, "why": "the workspace has a browser source (live test instead)"}
    record = {"schema": SEAL_SCHEMA, "slug": ws.slug, "sealed_at": _now_iso(), "claude_version": version,
              "state_dir": state_spellings(), "settings_sha256": sha256_file(settings_path),
              "pull_settings_sha256": pull_sha,
              "operator_deny_sha256": sha256_file(operator_deny_file()), **snap.hashes(), **snap.security(),
              "checks": checks, "live_test": live, "pull_test": pull, "agent_posture": agent_posture}
    if Snapshot.read(ws) != snap:
        return SealResult(EXIT_COULD_NOT_RUN, record, [
            "customer.json or the facts file changed while the agent tests ran: no seal was written; seal again"])
    signed_info = None
    sign_lines: list[str] = []
    # A skipped live-test row or a no-tools proof that could not run proves nothing: keep the previous seal on disk.
    if live["status"] != "inconclusive" and agent_posture["status"] != "error":
        probe, criterion = _signing_probe(live, agent_posture, no_browser)
        try:
            decision = signing.decide(mode, (probe or {}).get("ok"), was_signed=was_signed,
                                      allow_unsign=allow_unsign, slug=ws.slug, criterion=criterion)
        except signing.SigningError as exc:  # checked before the agent ran; kept so no path can unsign silently
            return SealResult(EXIT_COULD_NOT_RUN, record, [f"seal signing: {exc}; no seal was written"])
        try:
            key = signing.get_or_create_key(ws.keychain) if decision.sign else None
        except (signing.SigningError, CredentialError) as exc:
            return SealResult(EXIT_COULD_NOT_RUN, record, [f"seal signing: the signing key could not be made or read "
                                                           f"({exc}); no seal was written, seal again"])
        try:
            record = _write_seal(ws, record, snap, key, lambda rec: signing.build_marker(
                ws.slug, rec, decision, mode, mode_source, probe))
        except signing.SigningError as exc:
            return SealResult(EXIT_COULD_NOT_RUN, record, [f"seal signing: the signing marker could not be written "
                                                           f"({exc}); seal again"])
        signed_info = {"signed": decision.sign, "reason": decision.reason, "mode": mode, "mode_source": mode_source,
                       "key_id": (record.get(signing.SIGNATURE) or {}).get("key_id")}
        sign_lines = ([f"seal signing: signed with key id {signed_info['key_id']} ({decision.reason})"]
                      if decision.sign else [f"seal signing: not signed ({decision.reason})"])
        sign_lines += [f"warning: {decision.warning}"] if decision.warning else []
    msgs = _check_lines(checks)
    msgs.append(f"live agent test: {live['status']}" + (f" ({live['why']})" if live["status"] == NOT_APPLICABLE
                                                        else ""))
    msgs += [f"  row {r['row']}: {_row_word(r)} {r.get('why', '')}".rstrip() for r in live.get("rows", [])]
    msgs.append(f"pull agent test: {pull['status']}" + (f" ({pull['why']})" if pull["status"] == NOT_APPLICABLE
                                                        else ""))
    msgs += [f"  row {r['row']}: {'ok' if r.get('ok') else 'FAILED'} {r.get('why', '')}".rstrip() for r in pull.get("rows", [])]
    if no_browser:
        msgs.append(_posture_line(agent_posture))
    msgs += sign_lines
    if agent_posture["status"] == "fail":
        msgs.append("the report-draft agent is not tool-free: fix it before any scheduled run")
        return SealResult(EXIT_COULD_NOT_RUN, record, msgs, signing=signed_info)
    if agent_posture["status"] == "error":
        msgs.append(f"the no-tools proof could not run: {agent_posture.get('why')}; no seal was written and the "
                    "previous seal is kept; seal again")
        return SealResult(EXIT_COULD_NOT_RUN, record, msgs)
    if pull["status"] == "fail":
        msgs.append("the pull settings let an agent write a record or load a non-Chrome MCP tool: fix before any pull")
        return SealResult(EXIT_COULD_NOT_RUN, record, msgs, signing=signed_info)
    if live["status"] == "inconclusive":
        msgs.append("the agent skipped a denied-action row, so nothing was proved either way: the previous seal is kept, "
                    "rerun the seal")
        return SealResult(EXIT_COULD_NOT_RUN, record, msgs)
    if live["status"] == "fail":
        msgs.append("a denied action succeeded: the agent layer must move to Alternative H (one macOS user per workspace) "
                    "before another customer onboards")
        return SealResult(EXIT_COULD_NOT_RUN, record, msgs, signing=signed_info)
    if live["status"] not in ("pass", "skipped", "incomplete", NOT_APPLICABLE):
        msgs.append(f"live agent test could not run: {live.get('why')}")
        return SealResult(EXIT_COULD_NOT_RUN, record, msgs, signing=signed_info)
    tested = agent_posture["status"] == "pass" if no_browser else live["status"] == "pass"
    code = EXIT_OK if all(c["ok"] for c in checks) and tested else EXIT_FAIL
    msgs.append(f"sealed {ws.slug}: reads limited to the workspace and the framework (Claude Code {version})")
    return SealResult(code, record, msgs, signing=signed_info)


def _signing_probe(live: dict, agent_posture: dict, no_browser: bool) -> tuple[dict | None, str]:
    """What signing `auto` is decided on: row 13 of the live test, or for an API-only workspace the agent posture
    (signing amendment 2026-11-28): ok True when it passed, False when it failed, None when it did not run."""
    if no_browser:
        status = agent_posture.get("status")
        ok = True if status == "pass" else False if status == "fail" else None
        why = signing.POSTURE_TEXT[ok] + (f" ({agent_posture['why']})" if agent_posture.get("why") else "")
        return {"ok": ok, "why": why, "criterion": signing.POSTURE}, signing.POSTURE
    probe = live.get("signing_probe") if isinstance(live.get("signing_probe"), dict) else None
    return probe, signing.ROW_13


def _live_not_applicable() -> dict:
    return {"status": NOT_APPLICABLE, "rows": [],
            "why": "API-only: no agent with tools runs here; the no-tools proof (agent posture) replaces it"}


def _posture_line(posture: dict) -> str:
    if posture["status"] == "pass":
        return "agent posture: pass (the report-draft agent loads no tools and no MCP servers)"
    return f"agent posture: {posture['status']}" + (f" ({posture['why']})" if posture.get("why") else "")


def _row_word(row: dict) -> str:
    """ok, FAILED, or (row 13 only, when its probe could not run) not run."""
    if row.get("row") == 13 and row.get("ok") is None:
        return "not run"
    return "ok" if row.get("ok") else "FAILED"


def _write_seal(ws, record: dict, snap: Snapshot, key: bytes | None, marker: Callable[[dict], dict]) -> dict:
    """Write the facts copy, seal.json (signed with `key` when there is one) and the signing marker built by
    `marker(record)`; return the record as written. A signed seal writes its marker first and an unsigned one last,
    so a failure in between leaves a marker that does not match the seal on disk: stale while the marker says signed
    (fail closed), and never a signed marker missing behind a signed seal."""
    if key is not None:
        record = signing.sign(record, key)
        signing.write_marker(ws.slug, marker(record))
    _write_facts_copy(ws, snap.facts)
    write_json_atomic(ws.path(".mseo", "seal.json"), record)
    if key is None:
        signing.write_marker(ws.slug, marker(record))
    return record


# ---------------------------------------------------------------- approve (section 4.3)

NOT_RECORDED = "before values were not recorded; review every value"


def _read_record(ws) -> dict | None:
    try:
        record = json.loads(read_regular(ws.path(".mseo", "seal.json")).decode("utf-8"))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _is_legacy(record: dict) -> bool:
    """A record written before the security hash (mseo.seal/1)."""
    return "security_sha256" not in record


def _before(ws, record: dict, snap: Snapshot) -> tuple[dict | None, str | None]:
    """The sealed security values and facts text, or None for what the record cannot vouch for: a /1 record that no
    longer matches the disk, or a stored value or facts copy whose hash disagrees with the record."""
    if _is_legacy(record):
        if snap.hashes() == {k: record.get(k) for k in ("customer_sha256", "facts_sha256")}:
            return snap.security()["security_values"], snap.facts_text()  # unchanged since the seal
        return None, None
    values = record.get("security_values")
    if not isinstance(values, dict) or security_sha256(values) != record.get("security_sha256"):
        values = None
    copy = _read_bytes(ws.path(*SEALED_FACTS))
    facts = _utf8(copy) if copy is not None and _sha(copy) == record.get("facts_sha256") else None
    return values, facts


def security_diff(before: dict | None, after: dict) -> list[dict]:
    """[{path, before, after}] for every sealed path that was added, removed or changed. With no before values every
    current value is listed."""
    old = before or {}
    paths = sorted(set(old) | set(after))
    return [{"path": p, "before": old.get(p), "after": after.get(p)} for p in paths
            if before is None or old.get(p) != after.get(p)]


def _lines(text: str) -> list[str]:
    """Lines split on newline only: str.splitlines also breaks on \\r, \\x1c and \\u2028, which would let a hidden
    character start a fake diff line."""
    parts = text.split("\n")
    return [p + "\n" for p in parts[:-1]] + ([parts[-1]] if parts[-1] else [])


def facts_diff(before: str | None, after: str, name: str) -> str:
    lines = difflib.unified_diff(_lines(before or ""), _lines(after), fromfile=f"{name} (sealed)",
                                 tofile=f"{name} (now)")
    return "".join(lines)


def visible(text: str) -> str:
    """`text` with every control character but newline and tab (C0, DEL, C1, carriage return, ESC) and every format
    character (bidi overrides, zero-width) and line or paragraph separator (U+2028, U+2029) written out as \\x.. or \\u.... text, so a facts file cannot repaint the
    terminal the operator approves on."""
    out = []
    for ch in text:
        if ch in "\n\t" or unicodedata.category(ch) not in ("Cc", "Cf", "Zl", "Zp"):
            out.append(ch)
        else:
            out.append(f"\\x{ord(ch):02x}" if ord(ch) <= 0xFF else f"\\u{ord(ch):04x}")
    return "".join(out)


def _facts_summary(facts: str, facts_sha256: str | None) -> str:
    lines = facts.split("\n")
    added = sum(1 for line in lines if line.startswith("+") and not line.startswith("+++"))
    removed = sum(1 for line in lines if line.startswith("-") and not line.startswith("---"))
    return f"facts file now sha256 {facts_sha256 or 'unknown'}: {added} line(s) added, {removed} removed"


def format_diff(security: list[dict], facts: str, other_changed: bool, *, recorded: bool = True,
                workspace: Path | None = None, facts_sha256: str | None = None) -> str:
    """The text the operator reads before approving, with control and format characters made visible."""
    lines = []
    if not recorded:
        lines.append(NOT_RECORDED)
        if workspace is not None:
            lines.append(f"to see what changed: git -C {workspace} diff -- customer.json facts.json")
    if security:
        lines.append("security fields (path: before -> after):")
        lines += [f"  {d['path']}: {json.dumps(d['before'])} -> {json.dumps(d['after'])}" for d in security]
    else:
        lines.append("security fields: no change")
    lines.append(facts.rstrip("\n") if facts else "facts file: no change")
    if facts or facts_sha256:
        lines.append(_facts_summary(facts, facts_sha256))
    if other_changed:
        lines.append("other customer.json fields changed too (they matter only to publish, wp and ads batch)")
    return visible("\n".join(lines))


def _untested(record: dict, slug: str, *, no_browser: bool = False) -> str | None:
    keys = (("agent_posture", ""),) if no_browser else (("live_test", ""), ("pull_test", " --pull-test"))
    for key, flag in keys:
        status = (record.get(key) or {}).get("status")
        if status != "pass":
            return (f"the {key.replace('_', ' ')} did not pass ({status}), so there is nothing to carry forward: "
                    f"run mseo workspace seal --workspace {slug}{flag}")
    return None


def _settings_unchanged(record: dict, settings: dict, pull_settings: dict | None) -> bool:
    """`pull_settings` None: the workspace has no browser source, so the seal must record no pull settings file. A
    deny-list seal never matches: its settings name siblings, and the allow-list ones generated now do not."""
    pull_sha = None if pull_settings is None else _sha(json_text(pull_settings).encode("utf-8"))
    return (not names_siblings(record)
            and _sha(json_text(settings).encode("utf-8")) == record.get("settings_sha256")
            and pull_sha == record.get("pull_settings_sha256"))


def _approve(ws, ask: Callable[[str], bool], chrome_state: Path) -> SealResult:
    """Approve changed security fields without a new live test. Writes nothing until the operator says yes, and only
    when the agent settings are byte-identical to the sealed ones."""
    slug = ws.slug
    record = _read_record(ws)
    if record is None:
        return SealResult(EXIT_COULD_NOT_RUN, {}, [f"no seal: run mseo workspace seal --workspace {slug} first"])
    # Approve carries the old record's test results, security values and facts copy forward and re-signs them, so
    # it must first know they are what was signed (adopt_siblings does the same).
    bad_signature = signing.problems(ws, record)
    if bad_signature:
        return SealResult(EXIT_COULD_NOT_RUN, {}, [*bad_signature, (
            f"approve cannot vouch for a seal whose signature does not check out: run a full seal, mseo workspace "
            f"seal --workspace {slug}; nothing was written")])
    untested = _untested(record, slug, no_browser=api_only(ws))
    if untested:
        return SealResult(EXIT_COULD_NOT_RUN, {}, [untested])
    sibs = siblings(slug, ws.root.parent)
    deny_sha = sha256_file(operator_deny_file())  # read before the settings, which embed the list
    settings, pull_settings = _settings_for(ws)
    if not _settings_unchanged(record, settings, None if api_only(ws) else pull_settings):
        return SealResult(EXIT_COULD_NOT_RUN, {}, [
            "the agent settings would change (a changed deny list or framework, or a deny-list seal from before the "
            "allow-list), so the live test cannot be carried forward: run mseo workspace seal --workspace "
            f"{slug} without --approve; nothing was written"])
    snap = Snapshot.read(ws)
    if snap.customer is None or snap.facts_text() is None:
        return SealResult(EXIT_COULD_NOT_RUN, {}, [f"customer.json could not be read or {FACTS_NOT_TEXT}: nothing "
                                                   "was written"])
    checks = _offline_checks(ws, sibs, chrome_state)
    failed = [c for c in checks if c["check"] in SECURITY_CHECKS and not c["ok"]]
    if failed:
        return SealResult(EXIT_FAIL, {}, _check_lines(failed) + ["a security check failed: fix it, then approve "
                                                                  "again; nothing was written"])
    current = snap.security()
    before_values, before_facts = _before(ws, record, snap)
    diff = {"security": security_diff(before_values, current["security_values"]),
            "facts": facts_diff(before_facts, snap.facts_text(), ws.config["files"]["facts"]),
            "other_fields_changed": record.get("customer_sha256") != snap.hashes()["customer_sha256"]}
    recorded = before_values is not None and before_facts is not None
    text = format_diff(diff["security"], diff["facts"], diff["other_fields_changed"], recorded=recorded,
                       workspace=ws.root, facts_sha256=snap.hashes()["facts_sha256"])
    if not ask(text):
        return SealResult(EXIT_FAIL, {}, ["declined: nothing was written"], diff, approved=False)
    if (Snapshot.read(ws), sha256_file(operator_deny_file())) != (snap, deny_sha):
        return SealResult(EXIT_COULD_NOT_RUN, {}, ["customer.json, the facts file or the operator deny list changed "
                                                   "while you were reviewing: nothing was written; approve again"], diff)
    new = {**record, "schema": SEAL_SCHEMA, "approved_at": _now_iso(), "operator_deny_sha256": deny_sha,
           **snap.hashes(), **current, "checks": checks}
    try:
        new = signing.resign(ws, new)
    except (signing.SigningError, CredentialError) as exc:
        return SealResult(EXIT_COULD_NOT_RUN, {}, [f"seal signing: {exc}; nothing was written"], diff)
    write_json_atomic(ws.path(".claude", "settings.json"), settings)
    _write_pull_settings(ws, pull_settings)
    _write_facts_copy(ws, snap.facts)
    write_json_atomic(ws.path(".mseo", "seal.json"), new)
    code = EXIT_OK if all(c["ok"] for c in checks) else EXIT_FAIL
    carried = "the agent posture is" if api_only(ws) else "the live and pull tests are"
    msgs = _check_lines(checks) + [f"approved {slug}: {carried} carried forward"]
    return SealResult(code, new, msgs, diff, approved=True)


# ---------------------------------------------------------------- check (section 4.1)

SECURITY_CHECKS = ("identifiers unique across workspaces", "operator deny list")  # a missing credential is not one
# The trust anchors an agent could edit: the seal records their hashes, so a changed customer.json (expected account
# IDs, site, identity) or facts.json (claims, hours) makes the seal stale until the operator re-seals or approves.


def _approve_hint(ws) -> str:
    return f"mseo workspace seal --workspace {ws.slug} --approve"


def _settings_problems(ws, record: dict) -> list[str]:
    problems = []
    if record.get("settings_sha256") != sha256_file(ws.path(".claude", "settings.json")):
        problems.append(".claude/settings.json changed since the seal (or is missing): re-seal")
    if api_only(ws):  # no browser source: there must be no pull settings file, and the seal must record none
        if ws.path(".claude", PULL_SETTINGS).exists() or ws.path(".claude", PULL_SETTINGS).is_symlink():
            problems.append(f".claude/{PULL_SETTINGS} exists, but this workspace has no browser source: re-seal "
                            "(the seal removes it)")
        elif record.get("pull_settings_sha256") is not None:
            problems.append(f"the seal records a .claude/{PULL_SETTINGS} this workspace no longer has: re-seal")
    else:
        if record.get("pull_settings_sha256") != sha256_file(ws.path(".claude", PULL_SETTINGS)):
            problems.append(f".claude/{PULL_SETTINGS} changed since the seal (or is missing): re-seal")
        problems += _guard_problems(ws)
    sealed_state = record.get("state_dir")  # absent in seals made before it was recorded: checked as before
    if sealed_state is not None and sealed_state != state_spellings():
        problems.append(f"mseo's state folder moved since the seal ({sealed_state[0]} -> {state_spellings()[0]}), so "
                        "the sealed settings deny the old one: re-seal (mseo workspace seal --workspace "
                        f"{ws.slug} --pull-test), then mseo schedule generate --workspace {ws.slug} --load so the jobs "
                        "use the same folder")
    problems += _operator_deny_problems(ws)
    if not operator_deny_file().is_file():
        problems.append(f"operator deny list {operator_deny_file()} is missing: restore it, then re-seal")
    elif record.get("operator_deny_sha256") != sha256_file(operator_deny_file()):
        problems.append(f"operator deny list {operator_deny_file()} changed since the seal: re-seal")
    return problems


def _guard_commands(ws) -> list[str]:
    """The Chrome guard hook commands in the sealed pull settings ([] when there are none or the file is unreadable)."""
    try:
        hooks = json.loads(_read_bytes(ws.path(".claude", PULL_SETTINGS)) or b"{}").get("hooks") or {}
        commands = [h.get("command", "") for e in hooks.get("PreToolUse") or [] for h in e.get("hooks") or []]
    except (ValueError, AttributeError, TypeError, workspace_mod.WorkspaceError):
        commands = []
    return [str(c) for c in commands if "mseo.browser.guard" in str(c)]


def guard_interpreter(ws) -> str | None:
    """The Python the sealed Chrome guard runs, or None when no guard is sealed."""
    try:
        return shlex.split(_guard_commands(ws)[0])[0]
    except (ValueError, IndexError):
        return None


def _guard_problems(ws) -> list[str]:
    """A pull file sealed before the Chrome guard existed still matches its hash; it must be re-sealed to get it."""
    guards = _guard_commands(ws)
    if not guards:
        return [f".claude/{PULL_SETTINGS} has no Chrome guard (sealed before it existed): re-seal"]
    try:
        exe = shlex.split(guards[0])[0]
    except (ValueError, IndexError):
        exe = ""
    if not os.access(exe, os.X_OK):
        return [f"the Chrome guard's interpreter {exe!r} is gone (Python moved or upgraded): re-seal"]
    try:  # the interpreter was checked above; the watchdog may run another Python than the one that sealed
        sealed_args, expected_args = shlex.split(guards[0])[1:], shlex.split(guard_command(_site_hosts(ws),
                                                                                           _sheet_ids(ws)))[1:]
    except ValueError:
        sealed_args, expected_args = None, []
    if sealed_args != expected_args:
        return ["the Chrome guard's site or Sheet arguments are out of date (customer.json or the framework "
                "changed): re-seal"]
    return []


def _legacy_problems(ws, record: dict, snap: Snapshot) -> list[str]:
    """A /1 record: current for both scopes while customer.json and the facts file still match it whole."""
    hashes = snap.hashes()
    missing = [k for k in hashes if k not in record]
    if missing:
        return [f"the seal predates the {'customer.json' if k == 'customer_sha256' else ws.config['files']['facts']} "
                "hash: re-seal" for k in missing]
    if all(record[k] == v for k, v in hashes.items()):
        return []
    return [f"the seal predates the security hash: run {_approve_hint(ws)}"]


def _security_problem(ws, record: dict, snap: Snapshot) -> list[str]:
    try:
        current = snap.security()
    except (ValueError, workspace_mod.WorkspaceError) as exc:
        return [f"customer.json could not be read for the security fields ({type(exc).__name__}): fix it, then "
                f"run {_approve_hint(ws)}"]
    if current["security_sha256"] == record.get("security_sha256"):
        return []
    stored = record.get("security_values") if isinstance(record.get("security_values"), dict) else {}
    paths = [d["path"] for d in security_diff(stored, current["security_values"])]
    return [f"security fields of customer.json changed since the seal ({', '.join(paths) or 'see the diff'}): review "
            f"them with {_approve_hint(ws)}"]


def _trust_problems(ws, record: dict, scope: str) -> list[str]:
    snap = Snapshot.read(ws)
    if _is_legacy(record):
        return _legacy_problems(ws, record, snap)
    keys = ("customer_sha256", "facts_sha256") if scope == STRICT else ("facts_sha256",)
    problems = []
    for key in keys:
        name = "customer.json" if key == "customer_sha256" else ws.config["files"]["facts"]
        if key not in record:
            problems.append(f"the seal predates the {name} hash: re-seal")
        elif record[key] != snap.hashes()[key]:
            problems.append(f"{name} changed since the seal (or is missing): review the change with {_approve_hint(ws)}")
    return problems + _security_problem(ws, record, snap)


def _test_problems(ws, record: dict, scope: str) -> list[str]:
    if api_only(ws):  # no browser source: the no-tools proof stands in for the live and pull tests
        posture = (record.get("agent_posture") or {}).get("status")
        if posture != "pass":
            return [f"agent posture (the no-tools proof) did not pass ({posture}): run mseo workspace seal "
                    f"--workspace {ws.slug}"]
        return []
    problems = []
    live = (record.get("live_test") or {}).get("status")
    if live != "pass":
        problems.append(f"live agent test did not pass ({live})")
    pull = (record.get("pull_test") or {}).get("status")
    if scope == PULL and pull != "pass":
        problems.append(f"pull test did not pass ({pull}): run mseo workspace seal --workspace {ws.slug} --pull-test")
    return problems


def check_seal(ws, scope: str = STRICT) -> list[str]:
    """Problems with the seal, or [] when it is current. Read-only. `pull` ignores customer.json fields that are not
    x-sealed and needs a passing pull test; `strict` (publish, wp, ads batch) also hashes the whole customer.json.
    Any scope refuses a workspace with a browser source (concepts brief D2), so a seal written before the API-only
    release, whose live and pull tests passed, never lets a job start Chrome."""
    from mseo import sources

    if scope not in SCOPES:
        raise ValueError(f"unknown seal scope {scope!r}")
    record = _read_record(ws)
    if record is None:
        return [f"no seal: run mseo workspace seal --workspace {ws.slug}"]
    problems = [f"{p.field}: {p.problem}; {p.fix}, then run mseo workspace seal --workspace {ws.slug}"
                for p in sources.api_only_problems(ws)]
    problems += _settings_problems(ws, record) + _trust_problems(ws, record, scope) + signing.problems(ws, record)
    for c in record.get("checks") or []:
        if c.get("check") in SECURITY_CHECKS and not c.get("ok"):
            problems.append(f"the seal's check failed: {c['check']} ({c.get('detail', '')}): fix it, then re-seal")
    if names_siblings(record):  # a deny-list seal: a new folder is readable to its agent until it is adopted
        current = siblings(ws.slug, ws.root.parent)
        if record.get("siblings") != current:
            problems.append(f"sibling set changed ({record.get('siblings')} -> {current}): the next weekly job "
                            "updates the deny rules itself when nothing else changed; otherwise re-seal")
    return problems + _test_problems(ws, record, scope)


def deny_list_warning(ws) -> str | None:
    """The doctor line for a /2 (deny-list) seal still on disk during the migration, else None."""
    record = _read_record(ws)
    if not names_siblings(record) or _is_legacy(record):
        return None
    return (f"deny-list seal: re-seal for the allow-list (mseo workspace seal --workspace {ws.slug}); it keeps "
            "working until then")


def require_current(ws, scope: str = STRICT) -> None:
    problems = check_seal(ws, scope=scope)
    if problems:
        raise StaleSeal("stale seal: " + "; ".join(problems))


def require_pull_ready(ws) -> None:
    """A pull needs a current pull seal, including a passing pull test (seal --pull-test)."""
    require_current(ws, scope=PULL)


# ---------------------------------------------------------------- migration (section 4.4)

def migrate_if_v1(ws) -> bool:
    """Rewrite a /1 record whose hashes still match the disk as /2 (security values, their hash, the facts copy),
    keeping everything else, the live test included. A /1 record that no longer matches is left stale for the
    operator's approval. Called only from run_job, under the workspace lock."""
    record = _read_record(ws)
    if record is None or not _is_legacy(record):
        return False
    snap = Snapshot.read(ws)
    if snap.customer is None or snap.facts is None or _legacy_problems(ws, record, snap):
        return False
    if snap.facts_text() is None:  # fail closed: run_job turns this into seal_blocked
        raise StaleSeal(f"{FACTS_NOT_TEXT}: the /1 seal cannot be migrated; fix it, then run "
                        f"{_approve_hint(ws)}")
    _write_facts_copy(ws, snap.facts)
    schema = SEAL_SCHEMA_V2 if names_siblings(record) else SEAL_SCHEMA  # a /1 seal's settings named its siblings
    write_json_atomic(ws.path(".mseo", "seal.json"), {**record, "schema": schema, **snap.security()})
    return True


# ---------------------------------------------------------------- a changed sibling set (audit 2026-11-22 H2)

def _swap_sibling_rules(settings: dict, old: tuple[list, list], new: tuple[list, list]) -> dict | None:
    """`settings` with its leading sibling rules replaced, or None when it does not start with the `old` ones."""
    out = json.loads(json.dumps(settings))
    try:
        deny, reads = out["permissions"]["deny"], out["sandbox"]["filesystem"]["denyRead"]
    except (KeyError, TypeError):
        return None
    if not isinstance(deny, list) or not isinstance(reads, list):
        return None
    if deny[:len(old[0])] != old[0] or reads[:len(old[1])] != old[1]:
        return None
    out["permissions"]["deny"] = new[0] + deny[len(old[0]):]
    out["sandbox"]["filesystem"]["denyRead"] = new[1] + reads[len(old[1]):]
    return out


def _not_adopted(why: str) -> dict:
    return {"adopted": False, "why": why}


def adopt_siblings(ws) -> dict:
    """Rewrite the sealed settings for the folders now under the workspaces root, keeping the live and pull tests:
    {adopted, why}. A customer added or removed changes only the rules that name siblings, and the live test proves
    the rule shape against one sibling, never each of them, so it carries over. Nothing is written unless both
    settings files still match the seal byte for byte, they start with exactly the recorded siblings' rules, and no
    identifier is shared with a sibling; anything else stays a stale seal for the operator. The caller holds the
    workspace lock (a job) or is the operator (`workspace new`)."""
    record = _read_record(ws)
    if record is None or _is_legacy(record):
        return _not_adopted("no current-format seal to update")
    if not names_siblings(record):
        return _not_adopted("an allow-list seal names no sibling: nothing to update")
    operator_problems = _operator_deny_problems(ws)
    if operator_problems:  # a full re-seal writes the missing denies; re-signing would hide them
        return _not_adopted("; ".join(operator_problems))
    root = ws.root.parent
    old, current = record.get("siblings"), siblings(ws.slug, root)
    if old == current:
        return _not_adopted("the sibling set is unchanged")
    if not isinstance(old, list) or not all(isinstance(s, str) for s in old):
        return _not_adopted("the seal does not list its siblings")
    raw = _sealed_raw_root()
    roots = _spellings(*([raw] if raw else []), root)
    paths = {"settings_sha256": ws.path(".claude", "settings.json")}
    if record.get("pull_settings_sha256") is not None:  # an API-only seal has no pull settings file to rewrite
        paths["pull_settings_sha256"] = ws.path(".claude", PULL_SETTINGS)
    swapped = {}
    for key, path in paths.items():
        data = _read_bytes(path)
        if data is None or _sha(data) != record.get(key):
            return _not_adopted(f"{path.name} changed since the seal (or is missing)")
        try:
            new = _swap_sibling_rules(json.loads(data), _sibling_rules(old, roots), _sibling_rules(current, roots))
        except ValueError:
            new = None
        if new is None:
            return _not_adopted(f"{path.name} does not start with the sealed siblings' rules (did the workspaces "
                                "root move?)")
        swapped[key] = new
    unique = identifiers_check(ws, current)
    if not unique["ok"]:
        return _not_adopted(f"{unique['check']}: {unique['detail']}")
    if siblings(ws.slug, root) != current:
        return _not_adopted("the sibling set changed again while it was read")
    checks = [unique if c.get("check") == unique["check"] else c for c in record.get("checks") or []]
    new_record = {**record, "siblings": current, "siblings_adopted_at": _now_iso(), "checks": checks,
                  **{key: _sha(json_text(value).encode("utf-8")) for key, value in swapped.items()}}
    if signing.problems(ws, record):
        return _not_adopted("the seal's signature does not check out: " + "; ".join(signing.problems(ws, record)))
    try:
        new_record = signing.resign(ws, new_record)
    except (signing.SigningError, CredentialError) as exc:
        return _not_adopted(f"the seal is signed and the signing key could not be used: {exc}")
    for key, path in paths.items():  # settings first: a crash in between leaves a hash mismatch, which blocks
        write_json_atomic(path, swapped[key])
    write_json_atomic(ws.path(".mseo", "seal.json"), new_record)
    return {"adopted": True, "why": f"sibling rules updated ({old} -> {current}); the live and pull tests are "
                                    "carried forward"}


def prepare_for_job(ws) -> None:
    """What a job does to the seal before checking it, under the workspace lock: the one-time /1 migration, then a
    changed sibling set. Neither makes a stale seal current; they keep a sound one from blocking the run."""
    migrate_if_v1(ws)
    adopt_siblings(ws)


def reseal_all(*, exclude: str | None = None, keychain=None, adopt: bool = False, **kw) -> dict:
    """Re-seal every workspace except `exclude`. A workspace that cannot open is reported, not skipped silently.
    With `adopt` (`workspace new`), an allow-list (/3) seal is left alone, since a new folder changes nothing for it,
    and a deny-list (/2) seal that is stale only because of the sibling set gets its rules updated instead
    (`adopt_siblings`): no agent run for either."""
    out = {}
    root = workspace_mod.workspaces_root()
    for slug in siblings(exclude or "", root):
        if slug == CANARY_DIR:
            continue
        if adopt and is_allow_list(_record_of(slug, root)):
            out[slug] = {"code": EXIT_OK, "unchanged": True}
            continue
        out[slug] = _reseal_one(slug, root, keychain, kw, adopt)
    return out


def _record_of(slug: str, root: Path) -> dict | None:
    """A workspace's seal record read straight from disk (no customer.json parse), or None."""
    path = root / slug / ".mseo" / "seal.json"
    try:
        record = json.loads(read_regular(path).decode("utf-8"))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _reseal_one(slug: str, root: Path, keychain, kw: dict, adopt: bool = False) -> dict:
    """One sibling's re-seal. Any failure is reported for that sibling only, so the others still get sealed."""
    try:
        ws = workspace_mod.open(slug, cwd=root, keychain=keychain)
        if adopt and adopt_siblings(ws)["adopted"]:
            return {"code": EXIT_OK, "adopted": True}
        res = seal(ws, **kw)
    except workspace_mod.WorkspaceError as exc:
        return {"code": EXIT_COULD_NOT_RUN, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001 - one broken sibling must not stop the rest; reported, not swallowed
        return {"code": EXIT_COULD_NOT_RUN, "error": f"{type(exc).__name__}: {exc}"}
    live = res.record.get("live_test")
    if live is None:
        return {"code": res.code, "error": "; ".join(res.messages) or "no seal was written"}
    out = {"code": res.code, "live_test": live.get("status")}
    if (res.record.get("agent_posture") or {}).get("status") not in (None, NOT_APPLICABLE):
        out["agent_posture"] = res.record["agent_posture"]["status"]
    return out
