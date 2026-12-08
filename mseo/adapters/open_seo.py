"""Open-SEO rank tracking through its own CLI: `openseo-client list --json` and `openseo-client track status
<project> --json` (both free), and, when the last rank check predates the week being pulled, one paid check
(`openseo-client track <project> --run`).

Spend has two limits. openseo-client keeps its own weekly budget, which lives outside this repo and cannot be read
from here. This module keeps its own count as well: at most MAX_PAID_CHECKS paid checks per workspace per ISO week,
recorded in the operator's state folder (outside every workspace) before each one starts. A count that cannot be
read or written stops paid checks; the rankings are then marked incomplete with the reason.

Project check before data: the project ID from customer.json must be listed exactly once by name, and the status the
CLI returns must name that same project. Other projects in the operator's Open-SEO install are never stored.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
from pathlib import Path

from mseo.adapters import export
from mseo.run import record as run_record

SOURCE = "open_seo"
FRESH_DAYS = 8  # a rank check further than this from the period's last day does not describe that week
TIMEOUT_S = 180
RUN_TIMEOUT_S = 150 * 60  # openseo-client waits up to 150 min; the job pulls OpenSEO after the browser lock
MAX_PAID_CHECKS = 2  # per workspace per ISO week: the week's check and one retry
PAID_LOCK_WAIT_S = 30.0  # the count is held for one small read and write; longer means a stuck holder
# map_pack: place in the 3-business box on the results page; maps: place in the Google Maps list
# (top 20, checked from the client's "maps:" point); maps_as_of: when that Maps check ran.
FIELDS = ["keyword", "position", "previous", "url", "local_pack", "map_pack", "maps", "as_of", "maps_as_of"]
SHORT = re.compile(r"Checked (\d+) of (\d+) keyword")
NOT_CHECKED = re.compile(r"Not checked: (.+?)\.?$")


def command() -> str:
    return os.environ.get("MSEO_OPENSEO_CMD", str(Path.home() / ".local/bin/openseo-client"))


def subprocess_runner(argv, **kw):
    timeout = RUN_TIMEOUT_S if "--run" in argv else TIMEOUT_S
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL, **kw)


DEFAULT_RUNNER = subprocess_runner


class CliError(Exception):
    pass


def _call(runner, *args) -> dict:
    """One openseo-client call. A free call that times out is tried once more (a short network or server stall); a
    paid one never is, because the first may still be running and spending."""
    argv = [command(), *args, "--json"]
    paid = "--run" in args
    for last in ((True,) if paid else (False, True)):
        try:
            proc = runner(argv)
            break
        except FileNotFoundError:
            raise CliError(f"openseo-client not found at {argv[0]} (set MSEO_OPENSEO_CMD)") from None
        except subprocess.TimeoutExpired:
            if last:
                name, limit = (f"{args[0]} --run", RUN_TIMEOUT_S) if paid else (args[0], TIMEOUT_S)
                raise CliError(f"openseo-client {name} timed out after {limit} s"
                               + ("" if paid else ", twice")) from None
    if proc.returncode != 0:
        raise CliError(f"openseo-client {args[0]} exited {proc.returncode}: "
                       f"{(proc.stderr or proc.stdout or '').strip()[:300]}")
    try:
        return json.loads(proc.stdout)
    except ValueError:
        raise CliError(f"openseo-client {args[0]} did not return JSON") from None


def _checked_before_end(stat: dict, period: dict) -> bool:
    """The freshness rule: a rank check from before the week's last day cannot describe that week."""
    checked = (stat.get("checkedAt") or "")[:10]
    return not checked or checked < period["end"]


def paid_checks_file() -> Path:
    from mseo.runner import lock

    return lock.state_dir() / "open_seo-paid-checks.json"


def _week() -> str:
    from mseo import doctor

    return doctor.period()


def _paid_counts() -> dict:
    """{slug: {ISO week: count}}. Raises CliError when the file exists and cannot be read as that."""
    try:
        data = json.loads(paid_checks_file().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise CliError(f"the paid-check count {paid_checks_file()} could not be read ({type(exc).__name__}); no "
                       "paid check was started") from None
    if not isinstance(data, dict) or not all(isinstance(v, dict) for v in data.values()):
        raise CliError(f"the paid-check count {paid_checks_file()} could not be read (not a count); no paid check "
                       "was started")
    return data


def paid_checks_this_week(slug: str) -> int:
    count = _paid_counts().get(slug, {}).get(_week(), 0)
    return count if isinstance(count, int) else MAX_PAID_CHECKS  # a damaged entry counts as used up


def _claim_paid_check(slug: str) -> None:
    """Count one paid check for `slug` this week before it starts, or raise CliError (cap reached, or the count
    cannot be read, locked or written). Only the current week is kept per workspace. The read, the check and the
    write happen under one machine-wide lock: two workspaces' jobs share the file, and an unlocked
    read-modify-write would let one job's write drop the other's claim."""
    from mseo import fsutil
    from mseo.runner import lock

    with lock.paid_checks_lock(wait_s=PAID_LOCK_WAIT_S) as held:
        if not held:
            raise CliError(f"the paid-check count stayed locked for {PAID_LOCK_WAIT_S:.0f} s (holder pid "
                           f"{lock.holder(lock.PAID_CHECKS)}); no paid check was started")
        used = paid_checks_this_week(slug)
        if used >= MAX_PAID_CHECKS:
            raise CliError(f"the weekly cap of {MAX_PAID_CHECKS} paid rank checks for {slug} is used up ({_week()})")
        counts = _paid_counts()
        counts[slug] = {_week(): used + 1}
        try:
            fsutil.write_json_atomic(paid_checks_file(), counts)
        except OSError as exc:
            raise CliError(f"the paid-check count could not be written ({type(exc).__name__}); no paid check was "
                           "started") from None


def _fresh_status(runner, project: str, stat: dict, period: dict, slug: str) -> tuple[dict, str | None]:
    """(status, why a new check could not run). A check from before the week ended starts a live one (paid: counted
    against this workspace's weekly cap here, and against openseo-client's own budget there) and reads the status
    again."""
    if not _checked_before_end(stat, period):
        return stat, None
    try:
        _claim_paid_check(slug)
        _call(runner, "track", project, "--run")
        return _call(runner, "track", "status", project), None
    except CliError as exc:
        return stat, str(exc)


def _completeness(stat: dict, period: dict, run_error: str | None = None) -> dict:
    checked = (stat.get("checkedAt") or "")[:10]
    if run_error:
        last = f"the last rank check was {checked}" if checked else "no rank check has run"
        return {"value": False, "reason": f"{last}, before {period['end']}; a new check could not run: {run_error}"}
    if not checked:
        return {"value": False, "reason": "no rank check has run"}
    if checked < period["end"]:  # the freshness rule holds even when a live check reported success
        return {"value": False, "reason": f"the last rank check was {checked}, before {period['end']}"}
    gap = abs((dt.date.fromisoformat(period["end"]) - dt.date.fromisoformat(checked)).days)
    if gap > FRESH_DAYS:
        return {"value": False, "reason": f"the last rank check was {checked}, {gap} days from {period['end']}"}
    error = stat.get("runError") or ""
    named = NOT_CHECKED.search(error)
    names = re.findall(r'"([^"]+)"', named.group(1)) if named else []
    if names:  # the latest run can be the retry of a few keywords: count against every tracked keyword
        total = len(stat.get("rows") or []) or len(names)
        return {"value": False, "reason": f"{len(names)} of {total} keywords not checked: {', '.join(names)}"}
    short = SHORT.search(error)
    if short and int(short.group(1)) < int(short.group(2)):
        missing = int(short.group(2)) - int(short.group(1))
        return {"value": False, "reason": f"{missing} of {short.group(2)} keywords not checked"}
    return {"value": True, "reason": None}


def pull(ws, period: dict, *, runner=None, force: bool = False, job_id: str | None = None,
         now: dt.datetime | None = None):
    """(exit code, record or None, one line)."""
    runner = runner or DEFAULT_RUNNER
    started = now or dt.datetime.now(dt.timezone.utc)
    dup = export.existing(ws, SOURCE, period)
    if dup and not force:
        return export.already_recorded(SOURCE, period, dup)
    expected = ws.account(SOURCE)
    run_id = run_record.new_run_id(SOURCE, now=started)
    run_dir = ws.path("data", "runs", run_id)
    base = dict(run_id=run_id, job_id=job_id, workspace=ws.slug, source=SOURCE, adapter="api", identity=None,
                identity_shared=False, period=period, account_id_expected=expected, seen_via="api:project",
                started=started)

    def finish(status, error, *, seen=None, **kw):
        code, rec, status = export.close_run(base, run_dir, status, error, now=now, ws=ws, api=True, account_id_seen=seen, **kw)
        return code, rec, f"{status}: {SOURCE} {period['start']}..{period['end']} -> {run_dir}"

    try:
        projects = _call(runner, "list").get("projects") or []
        mine = [p for p in projects if p.get("id") == expected]
        if not mine:
            return finish("wrong_account", f"project {expected} is not in this Open-SEO install")
        name = mine[0].get("name")
        if sum(1 for p in projects if p.get("name") == name) > 1:
            return finish("unverified_account", "two Open-SEO projects share this project's name, so the status "
                                                "output cannot be matched to it")
        stat = _call(runner, "track", "status", expected)
    except CliError as exc:
        return finish("error", str(exc))
    if stat.get("project") != name:
        return finish("wrong_account", "the status output names another project; nothing was saved")
    stat, run_error = _fresh_status(runner, expected, stat, period, ws.slug)
    if stat.get("project") != name:
        return finish("wrong_account", "the status output names another project; nothing was saved")
    as_of = (stat.get("checkedAt") or "")[:10] or None
    maps_as_of = (stat.get("mapsCheckedAt") or "")[:10] or None
    rows = [{"keyword": r.get("keyword"), "position": r.get("position"), "previous": r.get("previousPosition"),
             "url": r.get("url"), "local_pack": r.get("hasLocalPack"), "map_pack": r.get("mapPackPosition"),
             "maps": r.get("mapsPosition"), "as_of": as_of, "maps_as_of": maps_as_of}
            for r in stat.get("rows") or []]
    if not rows:
        return finish("empty", None, seen=expected, complete={"value": True, "reason": None})
    run_dir.mkdir(parents=True, exist_ok=True)
    table = export.write_table(run_dir, "rankings.csv", FIELDS, rows)
    return finish("ok", None, seen=expected, files=[table], complete=_completeness(stat, period, run_error))
