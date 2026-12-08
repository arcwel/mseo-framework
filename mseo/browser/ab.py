"""The deterministic browser driver: agent-browser (vercel-labs) over CDP, attached to the operator's running Chrome.

Python chooses every URL and every step, so a run's evidence is this driver's own trail of commands, not an LLM's
tool output to attest. Nothing here reads a password or types into a sign-in form: a profile that is signed out is
reported, never fixed. A Chrome that cannot be reached raises `Unavailable` (the caller may fall back to the agent
path); a step that fails after attaching raises `StepFailed`. A guard on PATH that refuses the attach (it would
show Chrome's Allow prompt to an unattended run) counts as unreachable too, so the agent tier pulls instead.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable

BIN = "agent-browser"
ATTACH_ENV = "MSEO_AB_ATTACH"
CONNECT = ("--auto-connect",)  # reuse the running Chrome and its sign-ins
STEP_TIMEOUT_S = 90  # one command, including its own waits
WAIT_MS = 30_000  # the page-level wait for a URL or a text
ERROR_CHARS = 300
TAB = "mseo-run"  # the label of the one tab a run opens and closes
UNREACHABLE = ("no running chrome", "remote-debugging approval", "auto-launch failed", "could not connect",
               "connection refused", "devtoolsactiveport",
               "blocked: attaching")  # a local guard on PATH refused --auto-connect: the agent tier pulls instead
GLOBAL_WITH_VALUE = {"--session", "--cdp", "--profile", "--download-path", "--max-output", "--idle-timeout"}


class Unavailable(Exception):
    """agent-browser is missing or cannot attach to Chrome."""


class StepFailed(Exception):
    """A command failed after attaching."""


def subprocess_runner(argv: list[str], *, timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False,
                          stdin=subprocess.DEVNULL)


def command_of(argv: list[str]) -> list[str]:
    """The command words of an argv, without the binary and the global flags."""
    out, skip = [], False
    for a in argv[1:]:
        if skip:
            skip = False
            continue
        if a in GLOBAL_WITH_VALUE:
            skip = True
            continue
        if a in ("--json", *CONNECT):
            continue
        out.append(a)
    return out


def snapshot_text(page: dict) -> str:
    """The `URL: ...\\n---\\n<text>` form the extractors in mseo.browser.extract read."""
    return f"URL: {page['url']}\n---\n{page['text']}"


class Driver:
    def __init__(self, session: str, *, runner: Callable | None = None, connect: tuple[str, ...] = CONNECT):
        self.session = session
        self.runner = runner
        self.connect = connect
        self.trail: list[dict] = []

    def call(self, *args: str) -> dict:
        """Run one command; its `data` on success."""
        argv = [BIN, "--session", self.session, *self.connect, *args, "--json"]
        try:
            proc = (self.runner or subprocess_runner)(argv, timeout=STEP_TIMEOUT_S)
        except FileNotFoundError as exc:
            raise Unavailable(f"agent-browser is not installed ({exc})") from exc
        except subprocess.TimeoutExpired as exc:
            self._log(args, f"no answer in {STEP_TIMEOUT_S}s")
            raise StepFailed(f"{' '.join(args[:2])}: no answer in {STEP_TIMEOUT_S}s") from exc
        try:
            env = json.loads(proc.stdout or proc.stderr or "{}")  # a wrapper may answer on stderr only
        except json.JSONDecodeError:
            env = {"success": False, "error": (proc.stdout or proc.stderr or "no output").strip()}
        if env.get("success"):
            self._log(args, None)
            return env.get("data") or {}
        error = " ".join(str(env.get("error") or proc.stderr or "failed").split())[:ERROR_CHARS]
        self._log(args, error)
        if any(s in error.lower() for s in UNREACHABLE):
            raise Unavailable(error)
        raise StepFailed(f"{' '.join(args[:2])}: {error}")

    def _log(self, args, error) -> None:
        self.trail.append({"command": list(args), "ok": error is None, "error": error})

    def page(self, url: str, *, wait_url: str | None = None, wait_text: str | None = None) -> dict:
        """Open `url` in the run's own tab, wait, read {url, text}, and always close the tab."""
        self.close_tab()  # a tab left by a crashed run would hold the label
        self.call("tab", "new", "--label", TAB, url)
        try:
            if wait_url:
                self.call("wait", "--url", wait_url, "--timeout", str(WAIT_MS))
            if wait_text:
                self.call("wait", "--text", wait_text, "--timeout", str(WAIT_MS))
            here = self.call("get", "url").get("url") or ""
            text = self.call("read").get("content") or ""
            return {"url": here, "text": text}
        finally:
            self.close_tab()

    def open_download(self, url: str) -> None:
        """Open a URL that answers with an attachment; Chrome saves it in the profile's download folder. The tab is
        left for close_tab after the file arrives (an attachment can abort the navigation; that is not a failure)."""
        self.close_tab()  # a tab left by a crashed run would hold the label
        try:
            self.call("tab", "new", "--label", TAB, url)
        except StepFailed:
            pass  # judged by the file arriving, not by the navigation

    def close_tab(self) -> None:
        try:
            self.call("tab", "close", TAB)
        except (StepFailed, Unavailable):
            pass  # already gone


def for_run(ws, source: str) -> Driver:
    """One session per workspace and source, so two runs never share a tab.

    Attaching to the operator's running Chrome makes Chrome ask for an Allow click each time, which blocks an
    unattended run. It is off unless MSEO_AB_ATTACH=1; otherwise the caller takes its `Unavailable` path (the agent
    driving Claude in Chrome)."""
    if os.environ.get(ATTACH_ENV) != "1":
        raise Unavailable(f"attaching to Chrome is off (it asks for an Allow click); set {ATTACH_ENV}=1 to turn it on")
    return Driver(f"mseo-{ws.slug}-{source}")
