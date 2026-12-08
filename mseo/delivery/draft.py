"""`mseo report draft`: the four agent sentences of the customer report (docs/designs/report-delivery.md, section 4).

One `claude -p` turn with no tools. mseo prints every figure itself and the agent writes only four sentences around
them; each sentence must pass the sentence rules (gate.py) before anything is written. The agent never reads or writes
a file: it gets the facts in its prompt and replies with one JSON object that mseo parses.
"""

from __future__ import annotations

import datetime as dt
import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from mseo import agent_login, fsutil, posture, seal
from mseo.browser import run as browser_run
from mseo.delivery import customer, gate, render
from mseo.run import record as run_record

PROMPT = Path(__file__).resolve().parent / "prompts" / "sentences.md"
SENTENCES_SCHEMA = "mseo.report-sentences/1"
TIMEOUT_S = 10 * 60
NO_FACTS = "- (none)"

# status values of a DraftResult, and the held_for word the monthly job records for each refusal
OK, REFUSED, GATE_REFUSED, AGENT_FAILED, SEAL_BLOCKED, OPERATOR_FILE = (
    "ok", "sentences_refused", "gate_refused", "agent_failed", "seal_blocked", "operator_written")


class AgentFailed(Exception):
    """The sentences agent did not give four usable sentences. `message` says why in plain words."""


@dataclass
class DraftResult:
    status: str
    problems: list[str] = field(default_factory=list)
    usage: dict | None = None
    sentences: dict | None = None

    @property
    def ok(self) -> bool:
        return self.status == OK


def sentences_path(ws, month: str) -> Path:
    return ws.path("data", "reports", f"{month}.sentences.json")


def preview_path(ws, month: str) -> Path:
    return ws.path("data", "reports", f"{month}.customer.md")


def load_sentences(ws, month: str) -> dict | None:
    """The month's sentences.json, or None when there is none or it is not a sentences file. The file is
    agent-writable, so it is only ever used through the sentence rules."""
    try:
        data = json.loads(fsutil.read_regular(sentences_path(ws, month)).decode("utf-8"))
    except (OSError, ValueError):
        return None
    slots = data.get("slots") if isinstance(data, dict) else None
    ok = isinstance(slots, dict) and data.get("schema") == SENTENCES_SCHEMA and data.get("month") == month
    return data if ok else None


def _fact_lines(facts: list[str]) -> str:
    return "\n".join(f"- {f}" for f in facts) if facts else NO_FACTS


def prompt_for(rep: customer.CustomerReport) -> str:
    """The prompt: the slot facts, the house rules and the rule that page text is data."""
    return PROMPT.read_text(encoding="utf-8").format(
        improved=_fact_lines(rep.slot_facts["summary.improved"]), done=_fact_lines(rep.slot_facts["summary.done"]),
        next=_fact_lines(rep.slot_facts["summary.next"]), max_chars=gate.MAX_SENTENCE,
        untrusted=browser_run.UNTRUSTED)


def run_sentences_agent(ws, text: str, *, runner=None) -> tuple[str, dict | None]:
    """(the agent's reply, its usage). Raises AgentFailed for a run that is not one subscription turn with no tools."""
    runner = runner or browser_run.subprocess_runner  # looked up now: tests replace it
    try:
        proc = runner(posture.draft_argv(ws, text), cwd=ws.root, env=posture.draft_env(ws), timeout=TIMEOUT_S)
    except subprocess.TimeoutExpired:
        raise AgentFailed(f"the agent timed out after {TIMEOUT_S // 60} minutes") from None
    events = browser_run._events(proc.stdout or "")
    init = next((e for e in events if e.get("type") == "system" and e.get("subtype") == "init"), {})
    result = next((e for e in reversed(events) if e.get("type") == "result"), {})
    usage = browser_run._usage(result, init.get("model"))
    if init.get("apiKeySource") != browser_run.SUBSCRIPTION:
        raise AgentFailed(f"the agent did not run on the subscription login (apiKeySource={init.get('apiKeySource')!r})")
    if proc.returncode != 0 or result.get("is_error"):
        why = (proc.stderr or str(result.get("result") or ""))[-300:]
        if agent_login.looks_signed_out(f"{proc.stderr or ''}\n{result.get('result') or ''}"):
            raise AgentFailed(f"the agent's Claude login is expired or signed out: {why}".strip())
        raise AgentFailed(f"the agent exited {proc.returncode}: {why}".strip())
    if init.get("tools") or posture.used_a_tool(events):
        raise AgentFailed("the agent session had tools or used one; it must be one turn with no tools")
    return str(result.get("result") or "").strip(), usage


def parse_reply(reply: str) -> dict:
    """The four slots from the agent's reply, or AgentFailed: one JSON object, exactly the four keys, all text."""
    try:
        data = json.loads(reply)
    except ValueError:
        raise AgentFailed("the agent's reply was not the four sentences (not JSON)") from None
    if not (isinstance(data, dict) and set(data) == set(customer.SLOTS) and all(isinstance(v, str) for v in data.values())):
        raise AgentFailed("the agent's reply was not the four sentences (it needs exactly "
                          f"{', '.join(customer.SLOTS)}, each text)")
    return {slot: data[slot].strip() for slot in customer.SLOTS}


def refusals(ws, rep: customer.CustomerReport, slots: dict) -> list[str]:
    """Every sentence-rule problem across the four slots, one line each naming the slot and the sentence."""
    out = []
    for slot in customer.SLOTS:
        for problem in gate.sentence_problems(ws, rep, slot, slots.get(slot)):
            out.append(f"{problem} (sentence: {str(slots.get(slot))[:120]!r})")
    return out


def sentences_file(month: str, slots: dict, *, written_by: str, now: dt.datetime) -> dict:
    return {"schema": SENTENCES_SCHEMA, "month": month, "written_by": written_by, "at": run_record.utc(now),
            "slots": {s: slots[s] for s in customer.SLOTS}}


def write_sentences(ws, month: str, slots: dict, *, written_by: str, now: dt.datetime) -> None:
    fsutil.write_json_atomic(sentences_path(ws, month), sentences_file(month, slots, written_by=written_by, now=now))


def build_text(ws, month: str, sentences: dict | None, today: dt.date) -> tuple[customer.CustomerReport, str]:
    rep = customer.build(ws, month, sentences=sentences, today=today)
    return rep, render.text(rep)


def write_preview(ws, month: str, text: str) -> None:
    fsutil.write_atomic(preview_path(ws, month), text)


def draft(ws, month: str, *, replace: bool = False, runner=None, now: dt.datetime | None = None) -> DraftResult:
    """The whole of `report draft`. Nothing is written unless the agent's four sentences pass the sentence rules; after
    that the customer text is built, gated and written as a preview (a gate problem leaves the sentences in place)."""
    now = now or dt.datetime.now(dt.timezone.utc)
    problems = seal.check_seal(ws, scope=seal.STRICT)
    if problems:
        return DraftResult(SEAL_BLOCKED, ["stale seal: " + "; ".join(problems)])
    existing = load_sentences(ws, month)
    if existing and existing.get("written_by") == "operator" and not replace:
        return DraftResult(OPERATOR_FILE, [f"{sentences_path(ws, month).name} was written by the operator; "
                                           "use --replace to let the agent write it again"])
    today = _local_today(ws, now)
    rep = customer.build(ws, month, sentences=None, today=today)
    try:
        reply, usage = run_sentences_agent(ws, prompt_for(rep), runner=runner)
        slots = customer.settled_slots(parse_reply(reply), rep.slot_facts)
    except AgentFailed as exc:
        return DraftResult(AGENT_FAILED, [str(exc)])
    bad = refusals(ws, rep, slots)
    if bad:
        return DraftResult(REFUSED, bad, usage)
    write_sentences(ws, month, slots, written_by="agent", now=now)
    _, text = build_text(ws, month, {"slots": slots}, today)
    write_preview(ws, month, text)
    found = [p.text() for p in gate.text_problems(ws, text)]
    return DraftResult(GATE_REFUSED if found else OK, found, usage, slots)


def _local_today(ws, now: dt.datetime) -> dt.date:
    from zoneinfo import ZoneInfo

    return now.astimezone(ZoneInfo(ws.config["timezone"])).date()
