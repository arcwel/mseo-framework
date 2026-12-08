"""AI visibility from OpenSEO's AI tracker (the same local OpenSEO project as `accounts.open_seo.id`).

OpenSEO checks the tracker's prompts on its own schedule, which costs credits on OpenSEO's side. This adapter only
reads, through the local server's free MCP tools: get_ai_visibility_tracker for the project and its recent runs, and
get_ai_visibility_results for the week's latest scheduled (or baseline) check. Manual checks are left out, so a
one-off test never changes a week's figures.

Files: answers.csv (prompt, engine, answer status, whether the business was named or its site cited, the competitors
named) and summary.csv (metric,value: answers, mentions, citations, the two rates, and each engine's answers and
mentions). An answer counts only when the engine answered; a page with no AI answer is coverage, not a miss.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

from mseo.adapters import export
from mseo.run import record as run_record

SOURCE = "ai_visibility"
ACCOUNT = "open_seo"  # the OpenSEO project the tracker belongs to
URL_ENV = "MSEO_OPENSEO_MCP_URL"
DEFAULT_URL = "http://localhost:3417/mcp"
START_CMD = ("openseo-up", "--json")
TIMEOUT_S = 120
START_TIMEOUT_S = 180
PAGE = 50
MAX_PAGES = 40
FREE_TOOLS = ("get_ai_visibility_tracker", "get_ai_visibility_results")
COUNTED = ("baseline", "scheduled")  # run triggers that describe a week; manual checks never do
ANSWERED = "answered"
ANSWER_FIELDS = ["prompt", "engine", "answer_status", "mentioned", "cited", "position", "competitors"]
SUMMARY_FIELDS = ["metric", "value"]
RATE_DECIMALS = 4


class OpenSeoUnavailable(Exception):
    """The local OpenSEO server could not be reached or answered with an error."""


def _post(url: str, tool: str, args: dict) -> dict:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": tool, "arguments": args}}).encode()
    req = urllib.request.Request(url, data=body, headers={"content-type": "application/json",
                                                          "accept": "application/json, text/event-stream"})
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:  # noqa: S310 - a local URL the operator sets
        raw = resp.read().decode("utf-8", "replace")
    data_lines = [line[5:] for line in raw.splitlines() if line.startswith("data:")]
    msg = json.loads(data_lines[-1] if data_lines else raw)
    if msg.get("error"):
        raise OpenSeoUnavailable(f"{tool}: {msg['error'].get('message') or msg['error']}")
    result = msg.get("result") or {}
    if result.get("isError"):
        text = " ".join(c.get("text", "") for c in result.get("content") or [])
        raise OpenSeoUnavailable(f"{tool}: {text[:300] or 'error'}")
    if not isinstance(result.get("structuredContent"), dict):
        raise OpenSeoUnavailable(f"{tool}: the answer has no structured content")
    return result["structuredContent"]


def local_call(tool: str, args: dict) -> dict:
    """One free tool on the local OpenSEO server; starts the server once (openseo-up) when it is not running."""
    if tool not in FREE_TOOLS:
        raise ValueError(f"{tool} is not one of the free read-only tools")
    url = os.environ.get(URL_ENV) or DEFAULT_URL
    try:
        return _post(url, tool, args)
    except urllib.error.URLError:
        try:
            subprocess.run(START_CMD, capture_output=True, timeout=START_TIMEOUT_S, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise OpenSeoUnavailable(f"OpenSEO is not running and openseo-up failed ({type(exc).__name__})") from None
        try:
            return _post(url, tool, args)
        except urllib.error.URLError as exc:
            raise OpenSeoUnavailable(f"OpenSEO at {url} is not reachable ({exc.reason})") from None
    except (OSError, ValueError) as exc:
        raise OpenSeoUnavailable(f"{tool}: {type(exc).__name__}: {exc}") from None


def _local_day(stamp: str, tz: str) -> str:
    when = dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return when.astimezone(ZoneInfo(tz)).date().isoformat()


def week_run(runs: list[dict], period: dict, tz: str) -> dict | None:
    """The latest completed scheduled or baseline check whose start falls in the period (workspace time zone)."""
    mine = [r for r in runs or [] if r.get("status") == "completed" and r.get("trigger") in COUNTED
            and r.get("createdAt") and period["start"] <= _local_day(r["createdAt"], tz) <= period["end"]]
    return max(mine, key=lambda r: r["createdAt"], default=None)


def _results(call, project: str, run_id: str) -> tuple[list[dict], dict]:
    rows, cursor, coverage = [], None, {}
    for _ in range(MAX_PAGES):
        args = {"projectId": project, "runId": run_id, "branded": "neutral", "limit": PAGE}
        if cursor:
            args["cursor"] = cursor
        data = call("get_ai_visibility_results", args)["data"]
        rows += data.get("rows") or []
        coverage = data.get("coverage") or coverage
        cursor = data.get("nextCursor")
        if not cursor:
            return rows, coverage
    raise OpenSeoUnavailable(f"run {run_id} has more than {MAX_PAGES * PAGE} answers")


def _answer_row(r: dict) -> dict:
    own = next((b for b in r.get("brands") or [] if b.get("own")), {})
    rivals = [b.get("domain") or b.get("name") for b in r.get("brands") or [] if not b.get("own") and b.get("mentioned")]
    return {"prompt": r.get("prompt"), "engine": r.get("engine"), "answer_status": r.get("answerStatus"),
            "mentioned": bool(own.get("mentioned")), "cited": bool(own.get("cited")),
            "position": own.get("firstMention"), "competitors": "; ".join(x for x in rivals if x)}


def summarise(answers: list[dict]) -> dict:
    counted = [a for a in answers if a["answer_status"] == ANSWERED]
    n = len(counted)
    out = {"answers": n, "mentions": sum(a["mentioned"] for a in counted),
           "citations": sum(a["cited"] for a in counted)}
    out["mention_rate"] = round(out["mentions"] / n, RATE_DECIMALS) if n else None
    out["citation_rate"] = round(out["citations"] / n, RATE_DECIMALS) if n else None
    for engine in sorted({a["engine"] for a in answers if a["engine"]}):
        mine = [a for a in counted if a["engine"] == engine]
        out[f"answers_{engine}"] = len(mine)
        out[f"mentions_{engine}"] = sum(a["mentioned"] for a in mine)
    return out


def pull(ws, period: dict, *, call=None, force: bool = False, job_id: str | None = None,
         now: dt.datetime | None = None, **_ignored):
    """(exit code, record or None, one line). Takes and ignores the browser pulls' keywords (runner, signed_in)."""
    call = call or local_call
    started = now or dt.datetime.now(dt.timezone.utc)
    dup = export.existing(ws, SOURCE, period)
    if dup and not force:
        return export.already_recorded(SOURCE, period, dup)
    expected = ws.account(ACCOUNT)
    run_id = run_record.new_run_id(SOURCE, now=started)
    run_dir = ws.path("data", "runs", run_id)
    base = dict(run_id=run_id, job_id=job_id, workspace=ws.slug, source=SOURCE, adapter="api", identity=None,
                identity_shared=False, period=period, account_id_expected=expected,
                seen_via="api:openseo.get_ai_visibility_tracker", started=started)

    def finish(status, error, *, seen=None, **kw):
        code, rec, status = export.close_run(base, run_dir, status, error, now=now, ws=ws, api=True, account_id_seen=seen, **kw)
        return code, rec, f"{status}: {SOURCE} {period['start']}..{period['end']} -> {run_dir}"

    try:
        state = call("get_ai_visibility_tracker", {"projectId": expected})["data"]
        tracker = state.get("tracker")
        if not state.get("configured") or not tracker:
            return finish("empty", None, seen=expected,
                          complete={"value": True, "reason": "no AI visibility tracker in this OpenSEO project"})
        seen = tracker.get("projectId")
        if seen != expected:
            return finish("wrong_account", f"the tracker belongs to project {seen}, expected {expected}; nothing "
                                           "was kept", seen=seen)
        run = week_run(state.get("recentRuns") or [], period, ws.config["timezone"])
        if run is None:
            return finish("empty", None, seen=seen, complete={
                "value": True, "reason": f"no scheduled AI check ran {period['start']} to {period['end']}"})
        rows, coverage = _results(call, expected, run["id"])
    except OpenSeoUnavailable as exc:
        return finish("error", str(exc))
    except (KeyError, TypeError, ValueError) as exc:
        return finish("error", f"OpenSEO answered in an unexpected shape ({type(exc).__name__}: {exc}); nothing "
                               "was kept")
    answers = [_answer_row(r) for r in rows]
    if not answers:
        return finish("empty", None, seen=seen, complete={"value": True, "reason": f"check {run['id']} has no answers"})
    run_dir.mkdir(parents=True, exist_ok=True)
    summary = summarise(answers)
    files = [export.write_table(run_dir, "answers.csv", ANSWER_FIELDS, answers),
             export.write_table(run_dir, "summary.csv", SUMMARY_FIELDS,
                                [{"metric": k, "value": v} for k, v in summary.items()])]
    pending = (coverage.get("pending") or 0) + (coverage.get("failed") or 0)
    complete = {"value": not pending, "reason": f"{pending} answer(s) failed or still pending" if pending else None}
    return finish("ok", None, seen=seen, files=files, complete=complete)
