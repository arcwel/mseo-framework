"""mseo week analyze: the analysis steps of a week, run after its data is assembled.

Each step is the module its own CLI command runs (`mseo ads tracking`, `ads audit`, `actions propose`,
`content topics`, `site audit`, `loop measure`), and each writes the sidecar the weekly report reads. A step that
fails is recorded with its reason and the next one still runs, so the report always gets every analysis it can. The
outcome of every step is written to data/weeks/<W>.analysis.json.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable

from mseo.ads import batch as batch_mod
from mseo.ads import tables as tables_mod
from mseo.fsutil import write_json_atomic
from mseo.run import record as record_mod

STEP_NAMES = ("ads_tracking", "ads_audit", "ads_batch", "content_topics", "site_audit", "measure")
DETAIL_CHARS = 300


def _ads_run_id(ws, week: str) -> str:
    return tables_mod.load_week(ws, week)["run_id"]


def ads_tracking(ws, week: str, now) -> dict:
    from mseo.ads import tracking

    out = tracking.gate(ws, week, now=now)
    return {"status": out["status"]}


def ads_audit(ws, week: str, now) -> dict:
    from mseo.ads import audit

    out = audit.audit(ws, week, now=now)
    return {"status": out["status"]}


def ads_batch(ws, week: str, now) -> dict:
    """This week's batch for the latest Ads pull; a re-run reuses it instead of proposing another."""
    run_id = _ads_run_id(ws, week)
    mine = [b for b in batch_mod._batches(ws) if b.get("week") == week and b.get("source_run_ids") == [run_id]]
    if mine:
        batch = sorted(mine, key=lambda b: b["created"])[-1]
        return {"batch_id": batch["batch_id"], "items": len(batch["items"]), "reused": True}
    batch = batch_mod.propose(ws, week, now=now)
    return {"batch_id": batch["batch_id"], "items": len(batch["items"]), "reused": False}


def content_topics(ws, week: str, now) -> dict:
    from mseo.content import topics

    out = topics.shortlist(ws, week, on=topics.today())
    topics.write(ws, out)
    return {"topics": len(out.get("topics") or [])}


def site_audit(ws, week: str, now) -> dict:
    from mseo import site

    report = site.audit(ws)
    path = site.write_report(ws, report)
    return {"fail": report["counts"]["fail"], "path": str(path)}


def measure(ws, week: str, now) -> dict:
    from mseo import loop

    return {"articles": len(loop.measure(ws, week)), "items": len(loop.measure_batches(ws, week))}


STEPS: dict[str, Callable] = {"ads_tracking": ads_tracking, "ads_audit": ads_audit, "ads_batch": ads_batch,
                              "content_topics": content_topics, "site_audit": site_audit, "measure": measure}


def _outcome(fn: Callable, ws, week: str, now) -> dict:
    """ok with what the step returned; skipped (no Ads tables), blocked (the tracking gate) or error with why."""
    try:
        return {"result": "ok", **fn(ws, week, now)}
    except tables_mod.NoTables as exc:
        return {"result": "skipped", "detail": str(exc)[:DETAIL_CHARS]}
    except batch_mod.BatchError as exc:
        return {"result": "blocked", "detail": str(exc)[:DETAIL_CHARS]}
    except Exception as exc:  # noqa: BLE001 - one step failing must not stop the next; recorded, never swallowed
        return {"result": "error", "detail": f"{type(exc).__name__}: {exc}"[:DETAIL_CHARS]}


def run(ws, week: str, *, now: dt.datetime | None = None, steps: dict[str, Callable] | None = None) -> dict:
    now = now or dt.datetime.now(dt.timezone.utc)
    steps = steps or STEPS
    out = {"workspace": ws.slug, "week": week, "analysed": record_mod.utc(now),
           "steps": {name: _outcome(steps[name], ws, week, now) for name in STEP_NAMES}}
    write_json_atomic(ws.path("data", "weeks", f"{week}.analysis.json"), out)
    return out


def failed(out: dict) -> list[str]:
    """The steps that errored (a skip or a block is a known state, not a failure)."""
    return [n for n, s in (out.get("steps") or {}).items() if s.get("result") == "error"]


def lines(out: dict) -> list[str]:
    msgs = []
    for name, step in out["steps"].items():
        extra = step.get("detail") or ", ".join(f"{k} {v}" for k, v in step.items() if k != "result")
        msgs.append(f"{name:<15} {step['result']:<8} {extra}")
    return msgs
