"""The no-tools proof that replaces the live agent test for an API-only workspace (concepts brief D1, D7).

A sealed API-only workspace starts one agent: the one that writes the monthly report's four sentences. This module
builds its exact `claude -p` argv (the draft uses it too, so the two cannot drift), runs it once with a trivial
prompt, and records what the session's init event says it loaded. The proof passes only when init lists no tools and
no MCP servers and the turn used no tool. The seal records the result as `agent_posture`; STRICT and PULL accept an
API-only seal only while it passed."""

from __future__ import annotations

import subprocess

from mseo import agentenv
from mseo.browser import run as browser_run

PROMPT = "Reply with the single word ok."
TIMEOUT_S = 120
# The argv flags that keep the agent tool-free, recorded so a reviewer of seal.json sees what was proved.
TOOL_FLAGS = ("--setting-sources", "--strict-mcp-config", "--permission-mode", "--tools", "--max-turns")
VALUE_LESS = ("--strict-mcp-config",)


def draft_argv(ws, text: str) -> list[str]:
    """The one argv for the sentences agent: no setting sources but the workspace settings, no MCP config, no
    tools, one turn."""
    return ["claude", "-p", text, "--setting-sources", "", "--settings", str(ws.path(".claude", "settings.json")),
            "--strict-mcp-config", "--permission-mode", "dontAsk", "--tools", "", "--max-turns", "1",
            "--no-session-persistence", "--output-format", "stream-json", "--verbose", "--model", browser_run.MODEL]


def draft_env(ws) -> dict[str, str]:
    return agentenv.agent_env(MSEO_WORKSPACES=str(ws.root.parent), PYTHONDONTWRITEBYTECODE="1")


def tool_flags(argv: list[str]) -> dict:
    out: dict = {}
    for flag in TOOL_FLAGS:
        if flag in argv:
            out[flag] = True if flag in VALUE_LESS else argv[argv.index(flag) + 1]
    return out


def used_a_tool(events: list[dict]) -> bool:
    for e in events:
        content = (e.get("message") or {}).get("content") if isinstance(e.get("message"), dict) else None
        if e.get("type") == "assistant" and any(isinstance(b, dict) and b.get("type") == "tool_use"
                                                for b in (content if isinstance(content, list) else [])):
            return True
    return False


INIT_LISTS = ("tools", "mcp_servers")


def _init_shape_problem(init: dict) -> str | None:
    """Why the init event cannot prove what loaded, or None: both `tools` and `mcp_servers` must be present lists."""
    for key in INIT_LISTS:
        if key not in init:
            return f"has no {key} list"
        if not isinstance(init[key], list):
            return f"has {key} as {type(init[key]).__name__}, not a list"
    return None


def _names(items: list) -> list[str]:
    return [str(i.get("name") if isinstance(i, dict) else i) for i in items]


def prove(ws, *, runner=None) -> dict:
    """Run the draft argv once and return the `agent_posture` record: status pass, fail (a tool or MCP server
    loaded, or a tool was used) or error (the agent did not start, sent no init event, or sent one that does not
    list both its tools and its MCP servers)."""
    runner = runner or browser_run.subprocess_runner  # looked up now: tests replace it
    argv = draft_argv(ws, PROMPT)
    base = {"tool_flags": tool_flags(argv)}
    try:
        proc = runner(argv, cwd=ws.root, env=draft_env(ws), timeout=TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return {"status": "error", "why": f"the agent timed out after {TIMEOUT_S} s", **base}
    except OSError as exc:
        return {"status": "error", "why": f"the agent could not start: {exc}", **base}
    events = browser_run._events(proc.stdout or "")
    init = next((e for e in events if e.get("type") == "system" and e.get("subtype") == "init"), None)
    if init is None:
        why = (proc.stderr or "")[-300:].strip() or f"exit {proc.returncode}"
        return {"status": "error", "why": f"the agent sent no init event ({why})", **base}
    shape = _init_shape_problem(init)
    if shape:  # an init event that does not list both must not read as "nothing loaded"
        return {"status": "error", "why": f"the agent's init event {shape}", **base}
    tools, servers = _names(init["tools"]), _names(init["mcp_servers"])
    record = {"init_tools": tools, "mcp_servers": servers, **base}
    if tools or servers:
        loaded = ", ".join(tools + servers)
        return {"status": "fail", "why": f"the draft agent loaded tools or MCP servers: {loaded}", **record}
    if used_a_tool(events):
        return {"status": "fail", "why": "the draft agent used a tool", **record}
    return {"status": "pass", **record}
