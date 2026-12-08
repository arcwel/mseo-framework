"""Is the agent's own Claude login usable? (audit 2026-11-22 H3)

Every agent pull and sign-in check runs `claude -p` on the operator's Claude subscription login, which expires and
can only be renewed by a person (`claude /login`). Two code-side checks, neither of which starts an agent:

- `looks_signed_out(text)`: the error text of a failed `claude -p` run says the login is expired or signed out.
  `browser.run.run_agent` turns that into `agent_auth`, so the run is classed `agent_login` (a person runs
  `claude /login`) instead of a parser or prompt fault for mseo to fix.
- `probe()`: `claude auth status --json`, with the agent's own environment (no API keys). `mseo doctor` fails and the
  watchdog alerts when it reports signed out. It reads only `loggedIn`; the account's address is never kept.

Limit: `claude auth status` reads the stored login. A session the server has ended but the CLI has not yet tried to
refresh can still read as logged in; the day-before sign-in check, through the class above, is what catches that.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable

from mseo import agentenv

PROBE_ARGV = ["claude", "auth", "status", "--json"]
PROBE_TIMEOUT_S = 30
# What Claude Code prints when its own login cannot be used. Matched only against a failed run's error text, never
# against a page or the agent's reply, so "please log in to Google" on a page is not one of these.
SIGNS = ("oauth session expired", "oauth token has expired", "please run /login", "authentication_error")
OK, SIGNED_OUT, MISSING, UNKNOWN = "ok", "signed_out", "missing", "unknown"
FIX = "run `claude /login` as the operator, then `mseo doctor --workspace SLUG --sign-in`"


def looks_signed_out(text: str | None) -> bool:
    low = (text or "").lower()
    return any(sign in low for sign in SIGNS)


def _runner(argv: list[str], *, env: dict, timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(argv, env=env, timeout=timeout, capture_output=True, text=True, check=False,
                          stdin=subprocess.DEVNULL)


RUNNER: Callable = _runner  # tests put a fake here; the real one never starts an agent


def probe(*, runner: Callable | None = None) -> dict:
    """{state, detail}: ok, signed_out, missing (no `claude` on PATH) or unknown (the status could not be read).
    Never raises."""
    try:
        proc = (runner or RUNNER)(PROBE_ARGV, env=agentenv.agent_env(), timeout=PROBE_TIMEOUT_S)
    except FileNotFoundError:
        return {"state": MISSING, "detail": "`claude` is not on PATH, so no agent pull or sign-in check can run"}
    except (OSError, subprocess.SubprocessError) as exc:
        return {"state": UNKNOWN, "detail": f"claude auth status could not run ({type(exc).__name__})"}
    try:
        status = json.loads(proc.stdout or "")
    except ValueError:
        status = None
    logged_in = status.get("loggedIn") if isinstance(status, dict) else None
    if logged_in is True:
        method = status.get("authMethod")
        return {"state": OK, "detail": "signed in" + (f" ({method})" if isinstance(method, str) else "")}
    if logged_in is False:
        return {"state": SIGNED_OUT, "detail": f"the agent's Claude login is signed out: {FIX}"}
    return {"state": UNKNOWN, "detail": f"claude auth status could not be read (exit {proc.returncode})"}


VERSION_ARGV = ["claude", "--version"]


def version(*, runner: Callable | None = None) -> str | None:
    """`claude --version` as printed (for example "2.1.310 (Claude Code)"), or None when it cannot run. The seal
    records it and refuses a Claude Code older than seal.MIN_CLAUDE_VERSION (sandbox-allowlist.md, decision 7)."""
    try:
        proc = (runner or RUNNER)(VERSION_ARGV, env=agentenv.agent_env(), timeout=PROBE_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        return None
    out = (proc.stdout or "").strip()
    return out or None if proc.returncode == 0 else None
