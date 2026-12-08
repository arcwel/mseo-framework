"""A macOS notification that needs no Keychain: the alert of a job that met a locked login Keychain, whose SMTP
password is in that same Keychain (docs/egm/sealed-agent-api-only, "Locked Keychain").

The text names the workspace slug and the failure class only, never a customer's name, figures or ids. `osascript` is
called with a list argv, never through a shell. The watchdog emails the outcome once the Keychain is unlocked.
"""

from __future__ import annotations

import subprocess
from typing import Callable

OSASCRIPT = "/usr/bin/osascript"
TIMEOUT_S = 15
KEYCHAIN_LOCKED = "keychain_locked"


def _quoted(text: str) -> str:
    """An AppleScript string literal: backslash and double quote escaped, line breaks flattened."""
    flat = " ".join(str(text).split())
    return '"' + flat.replace("\\", "\\\\").replace('"', '\\"') + '"'


def locked_notice(slug: str, kind: str) -> tuple[str, str]:
    """(title, text) for a job that could not run because the login Keychain was locked: slug and class only."""
    return (f"mseo: {slug} {kind} job could not run",
            f"{KEYCHAIN_LOCKED}: unlock the login Keychain, then run the job again. The alert email follows once it "
            "is unlocked.")


def post(title: str, text: str, *, run: Callable | None = None) -> str | None:
    """Post one notification through `osascript -e 'display notification ...'`: None when posted, else why not, as
    text. Never raises: the caller records the answer in the job's outcome."""
    script = f"display notification {_quoted(text)} with title {_quoted(title)}"
    try:
        proc = (run or _run)([OSASCRIPT, "-e", script], capture_output=True, text=True, timeout=TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 - returned to the job, which adds it to the outcome's error
        return f"notification not posted: {type(exc).__name__}: {exc}"[:300]
    if proc.returncode != 0:
        return f"notification not posted: osascript exited {proc.returncode}"
    return None


def _run(argv, **kw):
    """The real runner (tests replace it in conftest, so a test never reaches osascript)."""
    return subprocess.run(argv, **kw)


def with_notice(ws, out: dict, kind: str, notify: Callable | None = None) -> dict:
    """Post the locked-Keychain notification for `out`; a failure to post joins the outcome's error."""
    title, text = locked_notice(ws.slug, kind)
    failed = (notify or post)(title, text)
    return {**out, "error": "; ".join(e for e in (out.get("error"), failed) if e)} if failed else out
