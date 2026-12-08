"""The environment a child process gets: an allowlist, never the operator's whole shell.

An operator-started run would otherwise hand every exported secret (cloud keys, tokens) to a `claude -p` agent that
browses the web. The subscription login lives in the macOS Keychain and `~/.claude`, so `claude` needs only the names
below. `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN` are never passed: pulls run on the subscription, never per-token
API billing.
"""

from __future__ import annotations

import os
import re
from typing import Mapping

KEEP = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG", "TZ", "TERM", "__CF_USER_TEXT_ENCODING",
    "CLAUDE_CONFIG_DIR", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE", "SSL_CERT_DIR",
    "PYTHONSAFEPATH", "PYTHONDONTWRITEBYTECODE", "PYTHONIOENCODING", "PYTHONUTF8",
})
PREFIXES = ("LC_", "MSEO_")
NEVER = frozenset({"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"})
SECRET_NAME = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASS)$")


def allowlisted(base: Mapping[str, str] | None = None, *, mseo_secrets: bool = False) -> dict[str, str]:
    """`base` (default os.environ) cut to the allowlist. `mseo_secrets` keeps `MSEO_*` names that look like secrets
    (`MSEO_PSI_KEY`) for the framework's own child; an agent never gets them."""
    src = os.environ if base is None else base
    out = {}
    for name, value in src.items():
        if name in NEVER:
            continue
        if name in KEEP or name.startswith(PREFIXES):
            if name.startswith("MSEO_") and not mseo_secrets and SECRET_NAME.search(name):
                continue
            out[name] = value
    return out


def agent_env(base: Mapping[str, str] | None = None, **extra: str) -> dict[str, str]:
    """The env for a `claude -p` agent: the allowlist, no secret-shaped `MSEO_*` names, plus `extra`."""
    env = allowlisted(base)
    env.update(extra)
    return env
