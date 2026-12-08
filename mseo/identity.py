"""The agent identity in the browser: the sign-in check and `mseo identity profile`.

Sign-in check: an agent opens the Google Account page and saves its text; Python reads the signed-in email. Anything
other than the identity's email is `wrong_account` and the snapshot is deleted, so a foreign account's page is never
kept. `identity profile` points the workspace's Chrome profile's downloads at <ws>/data/inbox/.
"""

from __future__ import annotations

import datetime as dt
import json
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from mseo import seal
from mseo.browser import attest, extract
from mseo.browser import run as browser_run
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_FAIL, EXIT_OK
from mseo.fsutil import sha256_file, write_json_atomic
from mseo.run import classes, record
from mseo import fsutil

SIGN_IN_SNAPSHOT = "snapshot-account.txt"
CHROME_DIR = Path("~/Library/Application Support/Google/Chrome").expanduser()


class ProfileMissing(Exception):
    """The workspace's Chrome profile is not in Chrome's Local State."""


def _now(now: dt.datetime | None) -> dt.datetime:
    return now or dt.datetime.now(dt.UTC)


REPLY_CHARS = 300  # the agent's reply kept in a record's error
SIGN_IN_TRIES = 2  # a sign-in refused for an agent slip is run once more
SLIPS = {"two_tabs", "no_page_url"}  # rule slips, not integrity signals (off_site, acted_after_read: no retry)


def _replied(res) -> str:
    """The agent's own reply, when it said more than the expected word: why it saved nothing."""
    reply = " ".join(str(res.reply or "").split())
    return f"; the agent replied: {reply[:REPLY_CHARS]}" if reply and reply.lower() != "saved" else ""


def _not_connected(res) -> bool:
    """The agent stopped with the reply its prompt gives when the configured browser is not listed (SELECT_DEVICE).
    The reply is the agent's word, so this only picks the fix text; the effect is the same as any unread sign-in."""
    return " ".join(str(res.reply or "").split()).lower().rstrip(".") == "failed: browser not connected"


def sign_in_check(ws, source: str, *, period: dict, runner: Callable = browser_run.subprocess_runner,
                  now: dt.datetime | None = None, job_id: str | None = None, require_seal: bool = True) -> dict:
    """Run the sign-in check for the identity `source` runs as, once more after an agent slip (a second tab, say:
    not a sign-in problem). Each try writes its own `sign_in` run record; returns the last one's summary."""
    for _ in range(SIGN_IN_TRIES):
        sign = _sign_in_once(ws, source, period=period, runner=runner, now=now, job_id=job_id,
                             require_seal=require_seal)
        if sign["reason"] not in SLIPS:
            break
    return sign


def _account_page_by_driver(ws, source: str, *, require_seal: bool) -> tuple[str, str | None] | None:
    """(page text, None) or ("", error) when agent-browser drove Chrome to the Google Account page; None when Chrome
    cannot be reached that way (the agent path runs instead)."""
    from mseo.browser import ab

    if require_seal:  # the same gate the agent path passes before it may drive Chrome
        seal.require_pull_ready(ws)
    try:
        page = ab.for_run(ws, source).page(ACCOUNT_PAGE_URL)
    except ab.Unavailable:
        return None
    except ab.StepFailed as exc:
        return "", f"agent-browser: {exc}"
    return ab.snapshot_text(page), None


ACCOUNT_PAGE_URL = "https://myaccount.google.com/"


def _sign_in_once(ws, source: str, *, period: dict, runner: Callable, now: dt.datetime | None, job_id: str | None,
                  require_seal: bool) -> dict:
    ident = ws.identity_for(source)
    started = _now(now)
    run_id = record.new_run_id("sign_in", now=started)
    run_dir = ws.path("data", "runs", run_id)
    inbox = ws.path("data", "inbox")
    inbox.mkdir(parents=True, exist_ok=True)
    snap = inbox / SIGN_IN_SNAPSHOT
    snap.unlink(missing_ok=True)
    seen, files, why, usage, judged = None, [], None, None, False
    driven = _account_page_by_driver(ws, source, require_seal=require_seal)
    if driven is not None:  # agent-browser answered: Python chose the URL, so there is nothing to attest
        page, error = driven
        if error:
            status = "error"
        else:
            snap.write_text(page, encoding="utf-8")
            seen, reason = extract.signed_in_email(page)
            why, judged = reason, True
    else:
        res = browser_run.run_agent(ws, browser_run.prompt("sign_in", ws, source=source, snapshot=SIGN_IN_SNAPSHOT),
                                    runner=runner, require_seal=require_seal)
        usage, error = res.usage, res.error
        if not res.ok:
            status = res.status
        elif not snap.is_file():
            status = classes.BROWSER_NOT_CONNECTED if _not_connected(res) else "error"
            error = f"the agent saved no {SIGN_IN_SNAPSHOT}" + _replied(res)
        else:
            page = fsutil.read_regular_text(snap, errors="replace")
            seen, reason = attest.attested(extract.signed_in_email, page, res)
            why, judged = reason, True
    if judged:
        expected = ident["email"].lower()
        if reason in attest.REASONS:
            status, error = "unverified_account", attest.why(reason, "signed-in account")
            if reason == "two_tabs":
                error += f"; tab trail: {attest.tab_trail(res.calls)}"
        elif seen == expected:
            status, error = "ok", None
        elif reason == "signed_out":
            status, error = "auth_failed", "the profile is signed out of Google"
        elif reason:
            status, error = "layout_changed", f"account page not recognised ({reason}; {extract.page_header(page)})"
        else:
            status, error = "wrong_account", f"signed in as {seen}, expected {expected}"
    if status == "ok":
        run_dir.mkdir(parents=True, exist_ok=True)
        shutil.move(str(snap), run_dir / SIGN_IN_SNAPSHOT)
        files = [{"path": SIGN_IN_SNAPSHOT, "sha256": sha256_file(run_dir / SIGN_IN_SNAPSHOT), "rows": None,
                  "truncated": False}]
    snap.unlink(missing_ok=True)  # a foreign account's page is never kept
    cls = classes.classify("sign_in", status)
    rec = record.build(run_id=run_id, job_id=job_id, workspace=ws.slug, source="sign_in", adapter="browser",
                       identity=ident["email"], identity_shared=bool(ident["allow_shared"]), period=period,
                       account_id_expected=ident["email"].lower(), account_id_seen=seen,
                       seen_via="page:google_account", status=classes.record_status(cls, status),
                       complete={"value": status == "ok", "reason": None if status == "ok" else status},
                       files=files, started=started, finished=_now(None) if now is None else now, usage=usage,
                       error=error, failure_class=cls)
    record.write(run_dir, rec, ws=ws)
    return {"status": status, "failure_class": cls, "run_id": run_id, "identity": ident["email"], "seen": seen,
            "error": error, "reason": why}


# ---------------------------------------------------------------- mseo identity check

def _ga4_properties(text: str):
    ids, reason = extract.ga4_ids(text)
    return (ids["properties"] if ids else None), reason


# source -> (prompt name, extractor returning (ids, reason)). Sources without a lister are `unchecked`.
LISTERS = {"search_console": ("list_search_console", extract.sc_properties),
           "ga4": ("list_ga4", _ga4_properties),
           "google_ads": ("list_google_ads", extract.ads_customer_ids),
           "business_profile": ("list_business_profile", extract.bp_location_ids)}
DEFAULT_RUNNER = browser_run.subprocess_runner
API = "api"  # the result for a source pulled by API: it has no identity to sign in as


def _list_one(ws, source: str, email: str, runner: Callable, run_dir: Path, require_seal: bool) -> tuple[str, str, dict | None, dict | None]:
    """(result, detail, file entry or None, usage) for one lister run. A list with foreign IDs is never kept."""
    from mseo.capture.account import normalize

    prompt_name, extractor = LISTERS[source]
    snap_name = f"snapshot-{source}-list.txt"
    snap = ws.path("data", "inbox", snap_name)
    snap.unlink(missing_ok=True)
    res = browser_run.run_agent(ws, browser_run.prompt(prompt_name, ws, source=source, snapshot=snap_name,
                                                   email=email),
                                runner=runner, require_seal=require_seal)
    try:
        if not res.ok:
            return res.status, res.error or "", None, res.usage
        if not snap.is_file():
            return "error", f"the agent saved no {snap_name}" + _replied(res), None, res.usage
        ids, reason = attest.attested(extractor, fsutil.read_regular_text(snap, errors="replace"), res)
        if reason in attest.REASONS:
            return "unverified_account", attest.why(reason, "account list"), None, res.usage
        if reason == "signed_out":
            return "auth_failed", "the list page asked to sign in", None, res.usage
        if reason:
            return "layout_changed", f"account list not recognised ({reason})", None, res.usage
        expected = normalize(ws.account(source))
        seen = {normalize(i) for i in ids}
        others = len(seen - {expected})
        if expected not in seen:
            return "no_access", f"{ws.account(source)} not in the list ({others} other account(s))", None, res.usage
        if others:
            return "foreign", f"{others} other account(s) visible besides {ws.account(source)}", None, res.usage
        run_dir.mkdir(parents=True, exist_ok=True)
        shutil.move(str(snap), run_dir / snap_name)
        entry = {"path": snap_name, "sha256": sha256_file(run_dir / snap_name), "rows": len(ids), "truncated": False}
        return "ok", f"only {ws.account(source)}", entry, res.usage
    finally:
        snap.unlink(missing_ok=True)


def _clear_snapshots(ws, since: float) -> None:
    """Agents write only snapshot-*.txt to the inbox; any left behind from this check (an extra page, a foreign
    list) is deleted rather than kept. Export files are not snapshot-* and are left for their pull."""
    folder = ws.path("data", "inbox")
    for p in folder.glob("snapshot-*.txt") if folder.exists() else []:
        if p.stat().st_mtime >= since - 1:
            p.unlink()


def _sum_usage(usages: list[dict | None]) -> dict | None:
    got = [u for u in usages if u]
    if not got:
        return None
    total = {k: sum(u[k] for u in got) for k in ("tokens_in", "tokens_out", "cache_read", "cache_write", "turns")}
    return {**total, "minutes": round(sum(u["minutes"] for u in got), 2), "model": got[-1]["model"]}


def _by_api(ws, sources: list[str], api) -> set[str]:
    """The sources pulled by API: `api` when the caller knows (the weekly job, which falls back to the browser), else
    every source that is not a browser source (`sources.browser_sources`, the one predicate)."""
    if api is not None:
        return set(api)
    from mseo import sources as sources_mod

    browser = set(sources_mod.browser_sources(ws))
    return {s for s in sources if s not in browser}


def groups(ws, sources: list[str], api=None) -> dict[str, list[str]]:
    """Sources by the email they sign in as, in the given order. API sources belong to no identity."""
    out: dict[str, list[str]] = {}
    by_api = _by_api(ws, sources, api)
    for src in sources:
        if src not in by_api:
            out.setdefault(ws.identity_for(src)["email"], []).append(src)
    return out


def _status(found: dict[str, str | None], shared_ok: bool) -> str:
    stop = classes.stop_class(found.values())
    if stop:
        return "refused" if classes.CLASSES[stop].effect == classes.STOP_RUN else "failed"
    return "shared" if shared_ok else "ok"


def identity_check(ws, *, sources: list[str] | None = None, runner: Callable | None = None,
                   now: dt.datetime | None = None, period: dict | None = None, require_seal: bool = True,
                   job_id: str | None = None, api=None) -> dict:
    """Sign in, then list what the identity can see per source; one class per source (None when it may be pulled).
    Status: refused (a stop_run class), failed (a stop_identity class), shared (foreign but allow_shared), else ok.
    `not_pulled` lists every source the job must not pull; an ok status can still come with some. `api` names the
    sources that go by API (default: adapter: api); every other source is checked."""
    runner = runner or DEFAULT_RUNNER
    wall_start = time.time()
    started = _now(now)
    period = period or record.week_period(started.astimezone().strftime("%G-W%V"), ws.config["timezone"])
    run_id = record.new_run_id("identity_check", now=started)
    run_dir = ws.path("data", "runs", run_id)
    srcs = sources or ws.enabled_sources()
    results, details, found, files, usages, sign_ins, shared_ok = {}, {}, {}, [], [], {}, False
    blocked: list[str] = []
    by_api = _by_api(ws, srcs, api)
    for src in srcs:
        if src in by_api:
            results[src], details[src], found[src] = API, "pulled by API; no identity to check", None
    for email, group in groups(ws, srcs, api=by_api).items():
        ident = ws.identity_for(group[0])
        manual_srcs = {s for s in group if ws.config["accounts"][s].get("check") == "manual"}
        listed = [s for s in group if s in LISTERS and s not in manual_srcs]
        for s in group:
            if s not in listed:
                manual = s in manual_srcs
                results[s], details[s] = ("manual", "checked by hand (check: manual)") if manual else (
                    "unchecked", "no lister for this source; set adapter: api and run mseo auth, or add a lister")
                found[s] = classes.classify("lister", results[s])
        if not listed:
            continue
        sign = sign_in_check(ws, listed[0], period=period, runner=runner, now=now, job_id=job_id,
                             require_seal=require_seal)
        sign_ins[email] = sign["status"]
        if sign["failure_class"]:  # nobody confirmed the identity: every source of it carries the sign-in's class
            for s in group:
                if s in listed:
                    results[s] = sign["status"]
                details[s] = f"sign-in check: {sign['status']} ({sign['error']})"
                found[s] = sign["failure_class"]
            blocked += group
            continue
        for s in listed:
            results[s], details[s], entry, usage = _list_one(ws, s, email, runner, run_dir, require_seal)
            found[s] = classes.classify("lister", results[s], allow_shared=bool(ident["allow_shared"]))
            usages.append(usage)
            if entry:
                files.append(entry)
            if results[s] == "foreign" and ident["allow_shared"]:
                shared_ok = True
    _clear_snapshots(ws, wall_start)
    status = _status(found, shared_ok)
    stop = classes.stop_class(found.values())
    rec_status = classes.record_status(stop, "ok")
    if rec_status != "ok":
        files = []  # only ok keeps files
        for p in (run_dir.glob("snapshot-*-list.txt") if run_dir.exists() else []):
            p.unlink()
    checks = [{"check": s, "ok": found[s] is None, "detail": f"{results[s]}: {details[s]}"} for s in srcs]
    identity_shared = any(ws.identity_for(s)["allow_shared"] for s in srcs)
    rec = record.build(run_id=run_id, job_id=job_id, workspace=ws.slug, source="identity_check", adapter="browser",
                       identity=ws.config["identity"]["email"], identity_shared=identity_shared, period=period,
                       account_id_expected=None, account_id_seen=None, seen_via="page:account_lists",
                       status=rec_status, complete={"value": False, "reason": "an identity check is not a data pull"},
                       files=files, started=started, finished=_now(None) if now is None else now,
                       usage=_sum_usage(usages), checks=checks, failure_class=stop,
                       error=None if rec_status == "ok" else "; ".join(c["detail"] for c in checks if not c["ok"]))
    record.write(run_dir, rec, ws=ws)
    not_pulled = [s for s in srcs if found[s] is not None or s in blocked]
    return {"status": status, "run_id": run_id, "results": results, "details": details, "classes": found,
            "not_pulled": not_pulled,
            "sign_in": next(iter(sign_ins.values()), None) if len(sign_ins) == 1 else sign_ins}


def cmd_check(args, ctx) -> int:
    ws = ctx.open(args.workspace)
    sources = [args.source] if args.source else None
    try:
        out = identity_check(ws, sources=sources)
    except seal.StaleSeal as exc:
        ctx.emit({"status": "error", "messages": [f"error: {exc}"]})
        return EXIT_COULD_NOT_RUN
    msgs = [f"{s}: {r} ({out['details'][s]})" for s, r in out["results"].items()]
    msgs.append(f"identity check {ws.slug}: {out['status']}")
    ctx.emit({**out, "messages": msgs})
    return EXIT_OK if out["status"] in ("ok", "shared") and not out["not_pulled"] else EXIT_FAIL


# ---------------------------------------------------------------- mseo identity profile

def chrome_running() -> bool:
    proc = subprocess.run(["pgrep", "-x", "Google Chrome"], capture_output=True, text=True, check=False)
    return proc.returncode == 0


class ChromeDataRefused(ProfileMissing):
    """macOS refused this process Chrome's data folder (a launchd job): nothing can be checked from here."""


def _profile_folder(name: str, chrome_dir: Path) -> str:
    try:
        cache = json.loads((chrome_dir / "Local State").read_text(encoding="utf-8"))["profile"]["info_cache"]
    except PermissionError as exc:
        raise ChromeDataRefused(f"macOS refused the read of Chrome's Local State in {chrome_dir}") from exc
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ProfileMissing(f"cannot read Chrome's Local State in {chrome_dir}: {type(exc).__name__}") from exc
    for folder, info in cache.items():
        if name in (folder, (info or {}).get("name")):
            return folder
    raise ProfileMissing(f"Chrome has no profile named {name!r}: create it in Chrome, then run this again")


def profile_download_dir(ws, chrome_dir: Path, *, profile: str | None = None) -> str | None:
    """A profile's download folder (`download.default_directory` in its Preferences), or None when the profile has not
    set one. `profile` defaults to the workspace profile. Read-only. Raises ProfileMissing as `set_profile_downloads`
    does."""
    folder = _profile_folder(profile or ws.config["identity"]["chrome_profile"], chrome_dir)
    prefs_path = chrome_dir / folder / "Preferences"
    try:
        if not prefs_path.is_file():
            return None  # Chrome writes Preferences once the profile is used; until then no folder is set
        prefs = json.loads(prefs_path.read_text(encoding="utf-8"))
    except PermissionError as exc:
        raise ChromeDataRefused(f"macOS refused the read of {prefs_path}") from exc
    except (OSError, ValueError) as exc:
        raise ProfileMissing(f"cannot read {prefs_path}: {type(exc).__name__}") from exc
    download = prefs.get("download") if isinstance(prefs, dict) else None
    value = download.get("default_directory") if isinstance(download, dict) else None
    return value if isinstance(value, str) and value else None


def set_profile_downloads(ws, *, chrome_dir: Path | None = None, chrome_running: Callable[[], bool] | None = None,
                          dry_run: bool = False, profile: str | None = None) -> dict:
    """Point one profile's downloads (default: the workspace identity's) at <ws>/data/inbox."""
    chrome_dir = chrome_dir or CHROME_DIR
    running = chrome_running or globals()["chrome_running"]
    name = profile or ws.config["identity"]["chrome_profile"]
    folder = _profile_folder(name, chrome_dir)
    inbox = ws.path("data", "inbox")
    prefs_path = chrome_dir / folder / "Preferences"
    out = {"profile": name, "profile_folder": folder, "download_folder": str(inbox), "changed": False}
    manual = (f"in the {name} profile: Settings > Downloads > Location = {inbox}, and turn off "
              "'Ask where to save each file'")
    if dry_run:
        return {**out, "message": f"would set {name}'s download folder to {inbox}"}
    if running():
        return {**out, "message": f"quit Chrome and run this again, or set it by hand {manual}"}
    prefs = json.loads(prefs_path.read_text(encoding="utf-8"))
    download = prefs.setdefault("download", {})
    download.update(default_directory=str(inbox), prompt_for_download=False)
    inbox.mkdir(parents=True, exist_ok=True)
    write_json_atomic(prefs_path, prefs, indent=None)
    return {**out, "changed": True, "message": f"set {name}'s download folder to {inbox}"}


def profiles_to_set(ws) -> list[str]:
    """Every Chrome profile an enabled browser source runs in (the workspace identity's first)."""
    from mseo import doctor

    main = ws.config["identity"]["chrome_profile"]
    found = list(doctor._browser_profiles(ws))
    return [main, *[p for p in found if p != main]] if main in found or not found else found


def cmd_profile(args, ctx) -> int:
    ws = ctx.open(args.workspace)
    results, messages = [], []
    try:
        for name in profiles_to_set(ws):
            out = set_profile_downloads(ws, dry_run=args.dry_run, profile=name)
            results.append(out)
            messages.append(out["message"])
    except ProfileMissing as exc:
        ctx.emit({"status": "error", "messages": [*messages, f"error: {exc}"]})
        return EXIT_COULD_NOT_RUN
    main = ws.config["identity"]["chrome_profile"]
    once = [f"once by hand: sign the {main} profile in to {ws.config['identity']['email']}",
            f"once by hand: install Claude in Chrome in the {main} profile and connect it"]
    ok = args.dry_run or all(r["changed"] for r in results)
    ctx.emit({"status": "ok" if ok else "pending", "profiles": results, "messages": [*messages, *once]})
    return EXIT_OK if ok else EXIT_FAIL


def register(sub, parents) -> None:
    p = sub.add_parser("identity", help="The workspace's agent identity in Chrome")
    isub = p.add_subparsers(dest="identity_command", required=True, parser_class=type(p))
    prof = isub.add_parser("profile", parents=[parents.workspace, parents.json],
                           help="Point the identity's Chrome profile downloads at <ws>/data/inbox/")
    prof.add_argument("--dry-run", action="store_true", help="Print what would change")
    prof.set_defaults(func=cmd_profile, command_id="identity profile")
    chk = isub.add_parser("check", parents=[parents.workspace, parents.json],
                          help="Sign in, then list what the identity can see per source (ok, foreign, no_access, ...)")
    chk.add_argument("--source", help="Check one source only")
    chk.set_defaults(func=cmd_check, command_id="identity check")
