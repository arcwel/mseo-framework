"""`mseo watchdog`: plain Python, three times a day (03:00, 09:00, 21:00), reads only each workspace's files
(customer.json, the seal, `data/outcomes/`, `data/runs/*/record.json`) and emails the operator over SMTP
(alerts only; the daily summary is written to `<state dir>/daily-summaries/<date>.txt`, never emailed).

For a scheduled workspace it also runs `doctor.blocking_checks` (no Keychain, no writes): each problem is a
`would_block` finding naming the next weekly run (D6). A job that ends failed or refused alerts at once through
`send_now`, which records its keys and job id in the state file so the next pass does not repeat them. Every load,
plan and save of the state file holds the `alerts` lock.

A finding is {workspace, condition, source, detail, alert}. Its key is (workspace, condition, source): emailed the
first time, then at most once a day while it stays; when a pass no longer finds it, a "cleared" line goes into the
next daily summary. The summary goes once a day, from the first pass at or after 09:00 operator time, even when
nothing is wrong: its absence is the Mac-off signal. It also says how long each open finding has been open.

Once the workspace's record ledger has started (mseo/ledger.py), an outcome or record whose hash does not match its
ledger entry (or its baseline line) is left out of "latest" and of freshness and is an `unverified_*` finding; a
ledger entry with no file is `ledger_gap`, a damaged ledger file `ledger_unreadable` (which withholds the heartbeat
like `unreadable`), and a ledger not started yet a summary-only `ledger_not_started`.

A source is stale when its newest ok record ends before today minus its registry `fresh_days` (`mseo.sources`).
After a successful pass the watchdog, the only conditional pinger, GETs `heartbeat_url`, unless a scheduled
workspace has a `not_run` finding, a `stale` finding on a required source, or an `unreadable` finding: then the
ping is withheld (`heartbeat: {status: withheld, reason}`) so the push monitor off this Mac alerts.

Every command line it prints for the operator to paste carries only values that pass `report.PRINTED`; a batch or
job id from a damaged file gets a warning line instead (security review 2026-11-26, High 1).

Exit codes: a real pass exits 0 when it ran and sent what was due, findings or not, and 3 when it could not (no
alerts config, SMTP down, the state lock held). `--dry-run` sends nothing and exits 1 when there are findings.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import smtplib
import stat
import ssl
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo

from mseo import doctor, ledger, report, sources
from mseo import workspace as workspace_mod
from mseo.delivery.config import EMAIL
from mseo.fsutil import json_text, read_regular, write_atomic
from mseo.private_files import FILE_MODE as PRIVATE_FILE
from mseo.run import classes
from mseo.run import outcome as outcome_mod
from mseo.run import record as record_mod
from mseo.runner import lock, power, schedule, weekly

NOT_RUN_AFTER = dt.timedelta(hours=6)
LATE_AFTER = dt.timedelta(hours=1)
DEFAULT_FRESH_DAYS = 8  # a scheduled source missing from the registry (none today) gets the registry's usual window
RESEND_AFTER = dt.timedelta(days=1)
SUMMARY_AT = dt.time(9, 0)
BAD_OUTCOMES = ("refused", "killed", "failed", "partial")
FAILURE_CHARS = 300  # one failed source's line in an alert
BAD_RECORDS = ("auth_failed", "wrong_account", "unverified_account", "layout_changed", "budget_exceeded", "no_access",
               "error")
SUMMARY_ONLY = ("late", "shared_identity", "sign_in_not_run")
HEARTBEAT_WITHHELD_BY = ("not_run", "stale", "unreadable", ledger.UNREADABLE)  # a scheduled workspace with one stops
# the pings (_withholds)
REQUIRED = "required"  # sources.REGISTRY report value: only a stale required source withholds the heartbeat
SMTP_HOST, SMTP_PORT = "smtp.gmail.com", 465  # defaults; alerts.toml may set smtp_host, smtp_port, smtp_starttls
STARTTLS_PORT = 587  # the submission port: plain SMTP, upgraded with STARTTLS
MAX_PORT = 65535
KEYCHAIN_SERVICE = "mseo.alerts.smtp"
HEARTBEAT_TIMEOUT_S = 10
MEASURED_WITHIN = dt.timedelta(days=7)
SIGN_IN_AHEAD = dt.timedelta(hours=24)  # a weekly slot this close should have had its day-before sign-in check
SIGN_IN_WITHIN = dt.timedelta(hours=30)  # how far back a sign-in record counts for it
WARN_CLASSES = ("login_expired", "identity_mismatch", "agent_login", "browser_not_connected")  # sign-in classes whose line names the next run
ALERTS_LOCK = "alerts"
ALERTS_WAIT_S = 5 * 60.0  # longer than one pass's SMTP sends (60 s timeout each)
ALERTS_POLL_S = 0.1
SLOT_FORMAT = "%a %Y-%m-%d %H:%M"
TODO_MARK = "TODO:"
TEST_PREFIX = "test_"  # test-job conditions: test_failed, test_refused, ...


class AlertsNotConfigured(Exception):
    pass


class MailNotSent(Exception):
    """The mail server did not take the message: the connection, STARTTLS or login failed before the message was
    sent, or the server refused the sender, every recipient or the message. Nothing was delivered, so a later send may
    try again."""


class MailUncertain(Exception):
    """The connection failed after the message was handed over, so it may or may not have been delivered. A caller that
    must not send twice stops and asks a person to look in the Sent folder."""


class _NoKeychain:
    """The watchdog opens workspaces without any credential store: a pull credential is never in reach."""

    def __getattr__(self, name):
        raise AttributeError("the watchdog holds no customer credentials")


# ------------------------------------------------------------------ config and state

def config_path() -> Path:
    return Path(os.environ.get("MSEO_ALERTS_CONFIG") or "~/.config/mseo/alerts.toml").expanduser()


def load_config() -> dict:
    path = config_path()
    try:
        cfg = tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise AlertsNotConfigured(f"{path} is missing; it needs `to` and `from` addresses") from exc
    except tomllib.TOMLDecodeError as exc:
        raise AlertsNotConfigured(f"{path} is not valid TOML ({exc})") from exc
    for key in ("to", "from"):
        if not cfg.get(key):
            raise AlertsNotConfigured(f"{path} has no `{key}` address")
    # `from` is the SMTP login, the From header and the account of the Keychain item: one plain address and nothing
    # else, so it can never add a flag or a line to a command (audit 2026-12-06, security-i-unquoted-service-account)
    if not isinstance(cfg["from"], str) or not EMAIL.fullmatch(cfg["from"]):
        raise AlertsNotConfigured(f"{path}: `from` must be one plain email address (name@host.tld) with no display "
                                  "name, space or line break")
    mail_server(cfg, where=f"{path}: ")  # a server that cannot work is refused here, so doctor sees it too
    return cfg


def mail_server(cfg: dict, *, where: str = "") -> tuple[str, int, bool]:
    """(host, port, starttls) from the alerts config, or AlertsNotConfigured. Port 465 is TLS from the first byte;
    587 is plain SMTP upgraded with STARTTLS before the login. Any other port must say which it speaks with
    `smtp_starttls`: guessing wrong fails every send."""
    host, port, starttls = cfg.get("smtp_host", SMTP_HOST), cfg.get("smtp_port", SMTP_PORT), cfg.get("smtp_starttls")
    if not isinstance(host, str) or not host.strip():
        raise AlertsNotConfigured(f"{where}smtp_host must be a host name, got {host!r}")
    if isinstance(port, bool) or not isinstance(port, int) or not 0 < port <= MAX_PORT:
        raise AlertsNotConfigured(f"{where}smtp_port must be a port number (1 to {MAX_PORT}), got {port!r}")
    if starttls is None:
        if port not in (SMTP_PORT, STARTTLS_PORT):
            raise AlertsNotConfigured(f"{where}smtp_port {port} is neither {SMTP_PORT} (TLS from the start) nor "
                                      f"{STARTTLS_PORT} (STARTTLS): set smtp_starttls = true or false to say which "
                                      "this server speaks")
        starttls = port == STARTTLS_PORT
    elif not isinstance(starttls, bool):
        raise AlertsNotConfigured(f"{where}smtp_starttls must be true or false, got {starttls!r}")
    return host.strip(), port, starttls


def operator_tz() -> dt.tzinfo:
    try:
        name = load_config().get("timezone")
    except AlertsNotConfigured:
        name = None
    return ZoneInfo(name) if name else dt.datetime.now().astimezone().tzinfo


def _state_path() -> Path:
    return lock.state_dir() / "alerts.json"


def load_state() -> dict:
    empty = {"keys": {}, "cleared": [], "summary_sent": None, "sent_jobs": {}}
    try:
        state = json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return empty
    if not (isinstance(state, dict) and isinstance(state.get("keys", {}), dict)
            and isinstance(state.get("cleared", []), list)):
        return empty  # a damaged state file must never stop the alerts
    if not isinstance(state.get("sent_jobs", {}), dict):
        state = {**state, "sent_jobs": {}}
    return {**empty, **state}


def save_state(state: dict) -> None:
    """alerts.json names every workspace and what failed in it: 0o600 in a 0o700 state folder whatever the umask; a
    file an older release left 0o644 is replaced by a private one (audit 2026-12-06, state-dir-default-modes)."""
    lock.private_dir()
    write_atomic(_state_path(), json_text(state), mode=PRIVATE_FILE)


class AlertsLockHeld(Exception):
    """Another pass or job held the alert state for longer than ALERTS_WAIT_S."""


def alerts_lock():
    """Held around every load, plan and save of the state file. The file itself is replaced atomically, so the lock is
    on a file of its own."""
    return lock._flock(ALERTS_LOCK, ALERTS_WAIT_S, ALERTS_POLL_S)


def live_sent_jobs(state: dict, now: dt.datetime) -> dict:
    """The jobs that alerted from the job less than RESEND_AFTER ago (job id -> when)."""
    def live(sent) -> bool:
        t = _ts(sent)
        return t is not None and now - t < RESEND_AFTER

    return {j: t for j, t in (state.get("sent_jobs") or {}).items() if live(t)}


# ------------------------------------------------------------------ the table

def scheduled_sources(ws) -> list[str]:
    from mseo import week as week_mod
    return week_mod.week_sources(ws)


def fresh_window(source: str) -> dt.timedelta:
    """How old a source's newest ok data may be before it is stale: its registry fresh_days (design section 6)."""
    entry = sources.REGISTRY.get(source)
    return dt.timedelta(days=entry.fresh_days if entry is not None else DEFAULT_FRESH_DAYS)


def _is_scheduled(slug: str) -> bool:
    return (schedule.agents_dir() / f"{schedule.label(slug)}.plist").is_file()


def _ts(value) -> dt.datetime | None:
    """An aware time, or None for anything else (an impossible date, a number, a naive time): the watchdog must
    keep alerting whatever a file holds."""
    if not isinstance(value, str) or not value:
        return None
    try:
        t = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo is not None else None


FUTURE_SKEW = dt.timedelta(hours=1)  # a file that starts or ends later than now plus this is from the future
UNREADABLE_NAMED = 5  # files named in one unreadable finding


class Problems(list):
    """What a read of a workspace's outcomes and records refused: ("unreadable", source, detail) for a file that is
    not a regular file (a FIFO, a link, a device), ("future_dated", source, detail) for one dated after now, and the
    record ledger's conditions (unverified_outcome, unverified_record, ledger_gap, ledger_unreadable,
    ledger_not_started; docs/designs/record-signing.md)."""


def _ledger_index(ws, problems: Problems | None):
    """The workspace's record ledger, read without a key (hashes only; the watchdog holds no Keychain). None, and
    a ledger_unreadable problem, when its folder cannot be used: nothing is then checked against it."""
    try:
        index = ledger.index_for(ws, keyed=False)
    except ledger.LedgerError as exc:
        if problems is not None:
            problems.append((ledger.UNREADABLE, None, _flat(str(exc))))
        return None
    return index


def _unverified(ws, index, path: Path, item: dict, problems: Problems | None, condition: str,
                source: str | None) -> bool:
    """True (and a problem) when the ledger has started and `item` at `path` is not what mseo wrote: it is left out
    of "latest" and out of freshness (pentest 2026-11-26 F5)."""
    if index is None:
        return False
    try:
        why = index.verify(ledger.rel_path(ws.root, path), item, keyed=False)
    except ledger.LedgerError as exc:
        why = str(exc)
    if why and problems is not None:
        problems.append((condition, source, _flat(f"{_rel(ws, path)}: {why}")))
    return bool(why)


def _read(path: Path, problems: Problems | None, ws) -> object | None:
    """A JSON file of the workspace through report.load_json (never blocks); None when it is gone or not JSON. One
    that is not a regular file goes into `problems`: the scan reports it instead of waiting on it (pentest F2)."""
    try:
        return report.load_json(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if problems is not None:
            problems.append(("unreadable", None, _flat(f"{_rel(ws, path)}: {exc}")))
        return None
    except ValueError:
        return None


def _rel(ws, path: Path) -> str:
    try:
        return str(Path(path).relative_to(ws.root))
    except ValueError:
        return Path(path).name


def _from_the_future(ws, path: Path, item: dict, now: dt.datetime | None, problems: Problems | None,
                     source: str | None) -> bool:
    """True (and a future_dated problem) when the file starts or finishes after now plus FUTURE_SKEW: it must never
    count as the newest outcome or record, or one forged file hides every real failure (pentest 2026-11-26 F5)."""
    if now is None:
        return False
    late = [(f, t) for f in ("started", "finished") if (t := _ts(item.get(f))) is not None and t > now + FUTURE_SKEW]
    if late and problems is not None:
        field, when = late[0]
        problems.append(("future_dated", source, _flat(f"{_rel(ws, path)}: {field} {when.isoformat()} is after now; "
                                                         "it is ignored")))
    return bool(late)


def _load_outcome(path: Path, data) -> dict:
    """outcome.load's checks on JSON already read through report.load_json."""
    if not isinstance(data, dict) or data.get("schema_version") != outcome_mod.SCHEMA_VERSION:
        raise record_mod.RecordInvalid(f"{path} is not {outcome_mod.SCHEMA_VERSION}")
    record_mod.check_schema("outcome.v1.json", data)
    outcome_mod._check_times(data, str(path))
    return data


def _outcomes(ws, *, now: dt.datetime | None = None, problems: Problems | None = None, index=None) -> list[dict]:
    folder = ws.path("data", "outcomes")
    index = _ledger_index(ws, None) if index is None else index
    out = []
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        data = _read(path, problems, ws)
        if data is None:
            continue
        try:
            o = _load_outcome(path, data)
        except (ValueError, record_mod.RecordInvalid):
            continue
        if _unverified(ws, index, path, o, problems, ledger.UNVERIFIED_OUTCOME, None):
            continue
        if not _from_the_future(ws, path, o, now, problems, None):
            out.append(o)
    return sorted(out, key=lambda o: o["started"])


def _records(ws, *, now: dt.datetime | None = None, problems: Problems | None = None, index=None) -> list[dict]:
    folder = ws.path("data", "runs")
    index = _ledger_index(ws, None) if index is None else index
    out = []
    for path in sorted(folder.glob("*/record.json")) if folder.is_dir() else []:
        if path.parent.is_symlink():  # a linked run folder is another workspace's evidence (pentest F8)
            if problems is not None:
                problems.append(("unreadable", None, _flat(f"{_rel(ws, path.parent)}: a symbolic link")))
            continue
        rec = _read(path, problems, ws)
        if rec is None:
            continue
        try:  # a damaged record is skipped, never fatal: the watchdog must keep alerting
            record_mod.validate(rec)
        except (record_mod.RecordInvalid, AttributeError, TypeError):
            continue
        source = rec.get("source") if isinstance(rec.get("source"), str) else None
        if _unverified(ws, index, path, rec, problems, ledger.UNVERIFIED_RECORD, source):
            continue
        if not _from_the_future(ws, path, rec, now, problems, source):
            out.append(rec)
    return sorted(out, key=lambda r: r["started"])


PLANTABLE = (("data", "weeks"), ("data", "batches"))  # agent-writable JSON folders the jobs and reports read


def _planted(ws, problems: Problems) -> None:
    """Note every week or batch file that is not a regular file (a FIFO, a link, a device), from lstat alone. The
    readers already refuse them without blocking (fsutil.read_regular); this makes the refusal a finding instead of a
    silently missing week or batch (pentest 2026-11-26 F2)."""
    for parts in PLANTABLE:
        folder = ws.path(*parts)
        try:
            names = sorted(folder.glob("*.json")) if folder.is_dir() else []
        except OSError:
            continue
        for path in names:
            try:
                mode = os.lstat(path).st_mode
            except OSError:
                continue
            if not stat.S_ISREG(mode):
                problems.append(("unreadable", None, _flat(f"{_rel(ws, path)}: not a regular file")))


def _ledger_problems(ws, index, problems: Problems) -> None:
    """The ledger's own conditions: not started (summary only), unreadable ledger files, and gaps (an entry with no
    file and no void)."""
    if index is None:
        return
    for condition, detail in index.problems:
        problems.append((condition, None, _flat(detail)))
    if not index.started:
        problems.append((ledger.NOT_STARTED, None, f"the record ledger has not started; the next job starts it, or run "
                                                   f"mseo ledger start --workspace {ws.slug}"))
        return
    for entry in index.gaps(ws.root):
        job = entry.get("job_id")
        fix = (f"; run mseo ledger reconcile --workspace {ws.slug} --job {job}"
               if report.printable("job", job) and report.printable("workspace", ws.slug) else "")
        problems.append((ledger.GAP, None, _flat(f"{entry['path']}: in the ledger but not in the workspace{fix}")))


LEDGER_ONE = (ledger.GAP, ledger.UNREADABLE, ledger.NOT_STARTED)  # one finding each, naming its files
LEDGER_BY_SOURCE = (ledger.UNVERIFIED_OUTCOME, ledger.UNVERIFIED_RECORD)  # one finding per source


def _problem_findings(ws, problems: Problems) -> list[dict]:
    """One unreadable finding naming the refused files; one future_dated finding per source; the ledger's findings
    (unverified_* per source, one each for gaps, unreadable ledger files and a ledger not started)."""
    found = []
    bad = [d for c, _, d in problems if c == "unreadable"]
    if bad:
        more = f" and {len(bad) - UNREADABLE_NAMED} more" if len(bad) > UNREADABLE_NAMED else ""
        found.append(_finding(ws, "unreadable", None, "refused (not a regular file): "
                              + "; ".join(bad[:UNREADABLE_NAMED]) + more))
    future: dict[str | None, list[str]] = {}
    for c, source, d in problems:
        if c == "future_dated":
            future.setdefault(source, []).append(d)
    for source, details in future.items():
        found.append(_finding(ws, "future_dated", source, "; ".join(details[:UNREADABLE_NAMED])))
    for condition in LEDGER_ONE:
        details = [d for c, _, d in problems if c == condition]
        if details:
            more = f" and {len(details) - UNREADABLE_NAMED} more" if len(details) > UNREADABLE_NAMED else ""
            found.append(_finding(ws, condition, None, "; ".join(details[:UNREADABLE_NAMED]) + more,
                                  summary_only=condition == ledger.NOT_STARTED))
    for condition in LEDGER_BY_SOURCE:
        split: dict[str | None, list[str]] = {}
        for c, source, d in problems:
            if c == condition:
                split.setdefault(source, []).append(d)
        for source, details in split.items():
            more = f" and {len(details) - UNREADABLE_NAMED} more" if len(details) > UNREADABLE_NAMED else ""
            found.append(_finding(ws, condition, source, "; ".join(details[:UNREADABLE_NAMED]) + more))
    return found


def _finding(ws, condition: str, source: str | None, detail: str, *, summary_only: bool = False) -> dict:
    return {"workspace": ws.slug, "condition": condition, "source": source, "detail": detail,
            "alert": condition not in SUMMARY_ONLY and not summary_only}


def _by_kind(outs: list[dict]) -> dict[str, list[dict]]:
    """Outcomes split by the job kind in their id, each list oldest first."""
    split: dict[str, list[dict]] = {}
    for o in outs:
        split.setdefault(outcome_mod.job_of(o), []).append(o)
    return split


def _when(ws, slot: dt.datetime) -> str:
    return slot.astimezone(ZoneInfo(ws.config["timezone"])).strftime(SLOT_FORMAT)


def _condition(out: dict, condition: str) -> str:
    """A test job's conditions carry the test_ prefix, so its alert keys never match production's: a test alert
    cannot hold back a production one."""
    return f"{TEST_PREFIX}{condition}" if outcome_mod.job_of(out) == "test" else condition


def status_condition(out: dict) -> str:
    """The condition of an outcome's status finding (failed, refused, ..., or test_failed for a test job)."""
    return _condition(out, out["status"])


def _flat(text) -> str:
    """Record text is agent-influenced: report.one_line, capped (re-audit 2026-11-26, finding 1)."""
    return report.one_line(text, FAILURE_CHARS)


def _bad_check(rec: dict) -> dict | None:
    """The first report-table check that did not pass: the step where the source failed."""
    checks = [c for c in rec.get("checks") or [] if isinstance(c, dict) and "table" in c]  # identity checks have none
    return next((c for c in checks if c.get("status") not in weekly.DONE), None)


SOURCE_NAMES = {"search_console": "Search Console", "ga4": "Google Analytics (GA4)", "google_ads": "Google Ads",
                "business_profile": "Business Profile", "open_seo": "OpenSEO", "ai_visibility": "AI visibility (OpenSEO)",
                "sign_in": "Chrome sign-in check"}
AGENT_SAID = ("the agent replied: failed:", "the agent replied:", "sign-in check:", "identity check:")
SAID_CHARS = 600  # the agent's own words in an alert: enough to act on, still one paragraph


def _said(text) -> str:
    """The failure in the agent's or mseo's own words, without the wrapper prefix."""
    flat = report.one_line(text, limit=None)
    for prefix in AGENT_SAID:
        if flat.lower().startswith(prefix):
            flat = flat[len(prefix):].strip()
            break
    return flat[:SAID_CHARS]


def _step(rec: dict, check: dict | None) -> str:
    """Where in the pull it failed, in words."""
    if check is not None:
        return f"exporting the report table {_flat(check.get('table') or '?')}"
    error = str(rec.get("error") or "").lower()
    if error.startswith("sign-in check"):
        return "the sign-in check (reading which Google account Chrome is signed in as)"
    if error.startswith("identity check"):
        return "the identity check before the pull"
    if "not pulled" in error:
        return "not started (an earlier step stopped the run)"
    return "the pull (the agent driving Chrome)"


def failure(ws, rec: dict) -> dict:
    """What failed and where, for one run record: the source, its class, the step, the words, the fix."""
    check = _bad_check(rec)
    extra_only = rec["status"] in weekly.DONE
    cls = (check.get("status") if extra_only else rec.get("failure_class")) or rec["status"]
    words = (check.get("detail") if check is not None else None) or rec.get("error") \
        or (rec.get("complete") or {}).get("reason") or rec["status"]
    known = cls in classes.CLASSES
    return {"source": rec["source"], "name": SOURCE_NAMES.get(rec["source"]) or _flat(rec["source"]), "class": _flat(cls),
            "step": _step(rec, check) + (" (the main pull itself worked)" if extra_only else ""),
            "said": _said(words), "fix": _flat(_fix(ws, rec, cls)) if known else None,
            "who": (classes.CLASSES[cls].fixed_by if known else None), "run_id": _flat(rec["run_id"])}


def failure_text(f: dict) -> str:
    """One line for the CLI: source, class, step and words."""
    return f"{_flat(f['source'])} {f['class']} at {f['step']}: {f['said']}"


def job_failures(ws, job_id: str, recs: list[dict] | None = None) -> list[dict]:
    """One entry per source the job did not pull cleanly, or whose extra table failed: what failed and where.
    `recs` are the workspace's run records when the caller has already read them."""
    found = [failure(ws, rec) for rec in (_records(ws) if recs is None else recs) if rec.get("job_id") == job_id
             and (rec["status"] not in weekly.DONE or _bad_check(rec) is not None)]
    sign_in_named = any(f["source"] != "sign_in" and f["step"].startswith("the sign-in check") for f in found)
    return [f for f in found if not (sign_in_named and f["source"] == "sign_in")]  # one sign-in failure, not two


def _job_findings(ws, out: dict, recs: list[dict] | None = None) -> list[dict]:
    """A weekly (or test) outcome's own findings: its status, a late start, a shared identity."""
    found = []
    status = out["status"]

    def add(condition: str, detail: str) -> None:
        found.append(_finding(ws, _condition(out, condition), None, detail, summary_only=condition in SUMMARY_ONLY))

    if status == "not_run":
        add("not_run", out.get("error") or "the job did not run")
    elif status in BAD_OUTCOMES:
        add(status, f"{out['job_id']}: {out.get('error') or status}")
        failures = job_failures(ws, out["job_id"], recs)
        if failures:
            found[-1].update(failures=failures, job_id=out["job_id"])
    sched, started = _ts(out.get("scheduled_for")), _ts(out["started"])
    if sched and started and started - sched > LATE_AFTER:
        add("late", f"{out['job_id']} started {started - sched} after its slot")
    if out.get("identity_shared"):
        add("shared_identity", f"{out['job_id']} ran on a shared identity")
    return found


def _has_recipients(ws) -> bool:
    from mseo.delivery import recipients

    try:
        return bool(recipients.of(ws))
    except (workspace_mod.WorkspaceError, OSError, ValueError):
        return False


def _open_todos(ws, month: str) -> int:
    try:  # agent-writable: a FIFO, a link or bad bytes must not stall or end the scan
        text = read_regular(ws.path("data", "reports", f"{month}.md")).decode("utf-8", errors="replace")
    except OSError:
        return 0
    return sum(1 for line in text.splitlines() if TODO_MARK in line)


def _partial_resolved(ws, out: dict) -> bool:
    """A draft that was partial only for missing weeks or sources is resolved once every week has since arrived (a
    backfill) and the report was rebuilt with no notes left: the outcome is history, not the month's state now."""
    from mseo.runner import monthly

    error, month = out.get("error") or "", out["month"]
    if not month or "banned wording" in error or monthly.ALREADY_THERE in error:
        return False
    if not ws.path("data", "reports", f"{month}.md").is_file() or _open_todos(ws, month):
        return False
    return not monthly.gaps(ws, report.load_weeks(ws, month))


def _is_locked(out: dict) -> bool:
    return (out.get("sources") or {}).get(classes.JOB_KEY) == "keychain_locked"


def _lock_resolved(ws, out: dict, outs: list[dict], now: dt.datetime) -> bool:
    """A `keychain_locked` monthly outcome stays the month's newest, because a later firing that finds nothing to write
    writes nothing. It is resolved (history, not the month's state) when either holds:
    - a newer outcome of any job is not `keychain_locked`: the Keychain was readable since, so later firings ran as
      usual and report their own failures;
    - the month has no work left that the lock blocked (`runner.monthly.has_work` is False: the draft is written and
      the delivery part is done, or has no recipients). The delivery part's own state is reported by the report
      findings (held, late, send unknown), which never read monthly outcomes."""
    from mseo.runner import monthly

    if outcome_mod.job_of(out) != "monthly" or not _is_locked(out) or not out.get("month"):
        return False
    if any(o["started"] > out["started"] and not _is_locked(o) for o in outs):
        return True
    try:
        return not monthly.has_work(ws, out["month"], now)
    except Exception:  # noqa: BLE001 - a state that cannot be read keeps the alert
        return False


def _monthly_findings(ws, out: dict) -> list[dict]:
    """A monthly outcome's findings: failed or partial, and a draft with TODO: notes still to fill (section 10)."""
    if out.get("month") and report.before_start(ws, out["month"]):
        return []  # before the data starts it can never be complete, so its TODO notes are not chased
    found = []
    if out["status"] == "partial" and _partial_resolved(ws, out):
        return []
    if out["status"] in ("failed", "partial"):
        found.append(_finding(ws, f"monthly_{out['status']}", None, f"{out['job_id']}: {out.get('error') or out['status']}"))
    month = out.get("month")
    if month and (out.get("todo") or 0) > 0 and not _has_recipients(ws):  # its customer version has its own slots
        left = _open_todos(ws, month)
        if left:
            found.append(_finding(ws, "monthly_draft", None, f"{left} notes to fill in data/reports/{month}.md"))
    return found


def outcome_findings(ws, out: dict, recs: list[dict] | None = None) -> list[dict]:
    """The findings one outcome gives: the scan runs it on the latest outcome of each kind, and a job runs it on its
    own outcome before it exits (send_now), so both compute the same keys. The scan passes the run records it has
    already read (`recs`), so a failed job's records are not read a second time."""
    return _monthly_findings(ws, out) if outcome_mod.job_of(out) == "monthly" else _job_findings(ws, out, recs)


def _delivery_findings(ws, now: dt.datetime, delivery_outs: list[dict]) -> list[dict]:
    """At most one finding about the previous month's customer report, the first that holds: its send result is
    unknown (or its record cannot be read), it is held, or it is late. Only for a workspace with recipients."""
    from mseo.delivery import store

    if not _has_recipients(ws):
        return []
    local = now.astimezone(ZoneInfo(ws.config["timezone"]))
    month = report.previous_month(local.strftime("%Y-%m"))
    try:
        sent = store.load_sent(ws, month)
    except (store.StoreError, OSError, ValueError) as exc:
        return [_finding(ws, "report_send_unknown", None,
                         f"the send record of the {month} report cannot be read ({type(exc).__name__}); check the Sent "
                         "folder of the alerts account before sending again")]
    if sent and sent.get("state") == "unknown":
        resend = (f"mseo report send --workspace {ws.slug} --month {month} --resend-unknown"
                  if report.printable("workspace", ws.slug) else "mseo report send ... --resend-unknown")
        return [_finding(ws, "report_send_unknown", None,
                         f"the send of the {month} report ended unclear; check the Sent folder of the alerts account, "
                         f"then run `{resend}` if it is not there")]
    mine = [o for o in delivery_outs if o.get("month") == month]
    if mine and (mine[-1].get("delivery") or {}).get("status") == "held":
        return [_finding(ws, "report_held", None, f"the {month} report is held: {report.one_line(mine[-1]['delivery'].get('why'))}")]
    deliver_by = report.month_period(month)[1] + dt.timedelta(days=10)
    if local.date() >= deliver_by and not store.last_delivered(sent):
        return [_finding(ws, "report_late", None, f"the {month} report has not been sent")]
    return []


def _record_key(rec: dict) -> str:
    """Sign-in records are one per identity, every other record one per source."""
    return f"sign_in:{rec['identity']}" if rec["source"] == "sign_in" else rec["source"]


def _identities_in_use(ws) -> set[str]:
    """The emails (lower case) an enabled source signs in as today, its temporary override included."""
    return {str(ws.identity_for(s)["email"]).lower() for s in ws.enabled_sources()}


def _fix(ws, rec: dict, cls: str) -> str:
    """The class's fix text. A sign-in record names an identity, not a source: any source of that identity fills
    the email and profile."""
    source = rec["source"]
    if source not in ws.config["accounts"]:
        source = next((s for s in sources.browser_sources(ws)
                       if str(ws.identity_for(s)["email"]).lower() == str(rec.get("identity") or "").lower()), None)
    if source is None:  # an identity no enabled source uses any more: name the email the record carries
        return classes.CLASSES[cls].fix.format_map({"slug": ws.slug, "source": rec["source"],
                                                   "email": rec.get("identity") or "", "profile": "its profile"})
    return classes.fix_text(cls, source=source, ws=ws)


def _record_findings(ws, recs: list[dict], next_run: dt.datetime | None, sent_jobs) -> list[dict]:
    """The latest record per key, when bad. The condition is its class when it has one; a record of a job that
    already alerted from the job is summary-only."""
    latest: dict[str, dict] = {}
    in_use = _identities_in_use(ws)
    for rec in recs:
        if rec["source"] == "sign_in" and str(rec.get("identity") or "").lower() not in in_use:
            continue  # an identity the workspace no longer signs in as: its old failure describes nothing now
        latest[_record_key(rec)] = rec
    found = []
    for k, rec in sorted(latest.items()):
        if rec["status"] not in BAD_RECORDS:
            continue
        cls = rec.get("failure_class")
        detail = f"{rec['run_id']}: {rec.get('error') or rec['status']}"
        if cls in classes.CLASSES:
            detail = f"{cls.replace('_', ' ')}. {_fix(ws, rec, cls)} ({detail})"
        if cls in WARN_CLASSES and rec["source"] == "sign_in" and next_run is not None:
            detail += f"; would stop the {_when(ws, next_run)} weekly run"
        sent = sent_jobs.get(rec.get("job_id")) if rec.get("job_id") else None
        f = _finding(ws, cls or rec["status"], k, detail, summary_only=sent is not None)
        if sent is not None:
            f["sent"] = sent  # when the job's own alert went out (see plan)
        found.append(f)
    return found


def _would_block(ws, next_run: dt.datetime) -> list[dict]:
    """The file-only checks that would stop the next weekly run or skip one of its sources (D6). The condition is
    would_block for both; the line says which."""
    when = _when(ws, next_run)

    def line(c: dict) -> str:
        verb = f"would skip {', '.join(c['skips'])} in" if c.get("skips") else "would block"
        return f"{verb} the {when} weekly run: {c['detail']}"

    return [_finding(ws, "would_block", c["check"], line(c)) for c in doctor.blocking_checks(ws)]


def _sign_in_not_run(ws, now: dt.datetime, next_run: dt.datetime, recs: list[dict]) -> list[dict]:
    from mseo import identity

    if next_run - now >= SIGN_IN_AHEAD or not identity.groups(ws, ws.enabled_sources()):
        return []  # too early, or no identity to sign in (every source pulled by API)
    def recent(rec) -> bool:
        t = _ts(rec["started"])
        return rec["source"] == "sign_in" and t is not None and now - t <= SIGN_IN_WITHIN

    if any(recent(r) for r in recs):
        return []
    hours = int(SIGN_IN_WITHIN.total_seconds() // 3600)
    return [_finding(ws, "sign_in_not_run", None, f"no sign-in check in the last {hours} hours before the "
                     f"{_when(ws, next_run)} weekly run; the run's own sign-in still checks")]


def scan_workspace(ws, now: dt.datetime, *, scheduled: bool, sent_jobs: dict | None = None) -> list[dict]:
    sent_jobs = sent_jobs or {}
    found: list[dict] = []
    problems = Problems()
    index = _ledger_index(ws, problems)
    _ledger_problems(ws, index, problems)
    by_kind = _by_kind(_outcomes(ws, now=now, problems=problems, index=index))  # test outcomes: under _test/
    weekly_outs, monthly_outs = by_kind.get("weekly", []), by_kind.get("monthly", [])
    next_run = schedule.next_slot(ws, now) if scheduled else None
    if scheduled:
        slot = schedule.last_slot(ws, now)
        ran = [o for o in weekly_outs if (_ts(o["started"]) or now) >= slot - LATE_AFTER]
        if not ran and now - slot >= NOT_RUN_AFTER:
            found.append(_finding(ws, "not_run", None, f"no outcome for the job scheduled {slot.isoformat()}"))
    recs = [r for r in _records(ws, now=now, problems=problems, index=index)
            if not outcome_mod.is_delivery_job(r.get("job_id"))]  # a month pull's failures reach us as report findings
    _planted(ws, problems)
    found += _problem_findings(ws, problems)
    for outs in (weekly_outs, monthly_outs):
        if outs and not _lock_resolved(ws, outs[-1], [o for kind in by_kind.values() for o in kind], now):
            found += outcome_findings(ws, outs[-1], recs)
    found += _record_findings(ws, recs, next_run, sent_jobs)
    found += _delivery_findings(ws, now, by_kind.get("delivery", []))
    if scheduled:
        for source in scheduled_sources(ws):
            cutoff = (now - fresh_window(source)).date().isoformat()
            ok = [r for r in recs if r["source"] == source and r["status"] == "ok"
                  and (r.get("period") or {}).get("end", "") >= cutoff]
            ends = [(r.get("period") or {}).get("end", "") for r in recs if r["source"] == source]
            if ends and min(ends) >= cutoff:
                continue  # first pulled for a period inside the window: a new source has not had a full cycle yet
            if not ok:
                found.append(_finding(ws, "stale", source, f"no ok record ending on or after {cutoff}"))
        found += _would_block(ws, next_run) + _sign_in_not_run(ws, now, next_run, recs)
    return found


def scan(now: dt.datetime, *, sent_jobs: dict | None = None) -> list[dict]:
    root = workspace_mod.workspaces_root()
    found: list[dict] = []
    for folder in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")):
        try:
            ws = workspace_mod.open(folder.name, cwd=root, keychain=_NoKeychain())
        except workspace_mod.WorkspaceError as exc:
            found.append({"workspace": folder.name, "condition": "unreadable", "source": None,
                          "detail": str(exc), "alert": True})
            continue
        try:  # one workspace's bad files must never silence the others' alerts
            found.extend(scan_workspace(ws, now, scheduled=_is_scheduled(ws.slug), sent_jobs=sent_jobs))
        except Exception as exc:  # noqa: BLE001 - reported as a finding, not swallowed
            found.append({"workspace": folder.name, "condition": "unreadable", "source": None,
                          "detail": f"the scan failed: {type(exc).__name__}: {exc}", "alert": True})
    return found


# ------------------------------------------------------------------ alert keys, summary, email

def key(f: dict) -> str:
    return f"{f['workspace']}|{f['condition']}|{f['source'] or '-'}"


def _what(f: dict, sep: str = ": ") -> str:
    """'fx: stale (ga4)': a finding's workspace, condition and source, each report.one_line (a folder name, a record's
    class or source can come from a file)."""
    one = report.one_line
    return f"{one(f['workspace'])}{sep}{one(f['condition'])}" + (f" ({one(f['source'])})" if f["source"] else "")


def _line(f: dict) -> str:
    detail = report.one_line(f["detail"], limit=None)  # record text is agent-influenced: one finding, one line
    return f"{_what(f)}: {detail}"


WHO = {classes.PERSON: "you (a sign-in, access grant or setting)", classes.SYSTEM: "mseo (a code or prompt fix)"}


def _section(f: dict) -> str:
    """A finding as a block a person can read: the headline, then one numbered part per failed source."""
    title = _what({**f, "condition": str(f["condition"]).replace("_", " ")})
    lines = [title, "=" * len(title), report.one_line(f["detail"], limit=None)]
    for i, x in enumerate(f.get("failures") or [], 1):
        lines += ["", f"{i}. {x['name']}: {x['class']}",
                  f"   Where it failed: {x['step']}",
                  f"   What happened:   {x['said']}"]
        if x.get("fix"):
            lines.append(f"   What to do:      {x['fix']}")
        if x.get("who"):
            lines.append(f"   Who fixes it:    {WHO.get(x['who'], x['who'])}")
        lines.append(f"   Run record:      {x['run_id']}")
    if f.get("job_id"):
        lines += ["", _details_line(f["workspace"], f["job_id"])]
    return "\n".join(lines)


def _details_line(slug, job_id) -> str:
    """The `runs show` command for a job, only for ids in their own shape (report.PRINTED)."""
    if report.printable("workspace", slug) and report.printable("job", job_id):
        return f"Full details: mseo runs show --workspace {slug} --job {job_id}"
    return "Full details: " + report.damaged_line("the outcome", "its job id")


def _body(findings: list[dict]) -> str:
    detailed = [f for f in findings if f.get("failures")]
    plain = [f for f in findings if not f.get("failures")]
    parts = [_section(f) for f in detailed]
    if plain:
        parts.append("Other findings\n==============\n" + "\n".join(_line(f) for f in plain))
    return "\n\n".join(parts)


def plan(findings: list[dict], state: dict, now: dt.datetime, tz: dt.tzinfo) -> dict:
    keys = dict(state.get("keys") or {})
    alerting = {key(f): f for f in findings if f["alert"]}
    quiet = {key(f): f for f in findings if not f["alert"]}
    for k, f in quiet.items():  # a job's own alert covered it: open since the job sent, not new and not cleared
        if f.get("sent") and k not in keys:
            keys[k] = {"first": f["sent"], "last_sent": f["sent"]}
    send = []
    for k, f in alerting.items():
        prior = keys.get(k) if isinstance(keys.get(k), dict) else {}
        last = _ts(prior.get("last_sent"))
        if last is None or now - last >= RESEND_AFTER:
            send.append(f)
            keys[k] = {"first": prior.get("first") or now.isoformat(), "last_sent": now.isoformat()}
    unread = {f["workspace"] for f in findings if f["condition"] == "unreadable"}
    held = {k for k in keys if k.split("|", 1)[0] in unread}  # not scanned this pass: unknown, so not cleared
    still_open = alerting.keys() | quiet.keys() | held  # a summary-only finding keeps its key and its last_sent
    cleared = list(state.get("cleared") or []) + sorted(k for k in keys if k not in still_open)
    keys = {k: v for k, v in keys.items() if k in still_open}
    local = now.astimezone(tz)
    summary = local.time() >= SUMMARY_AT and state.get("summary_sent") != local.date().isoformat()
    new_state = {"keys": keys, "cleared": [] if summary else cleared,
                 "summary_sent": local.date().isoformat() if summary else state.get("summary_sent")}
    return {"send": send, "cleared": cleared, "summary": summary, "state": new_state}


def _encodable(text: str) -> str:
    """`text` with every character UTF-8 cannot encode (a lone surrogate) replaced by "?". report.one_line already
    drops them from file text; this is the last step before a message, so no text at all can make one raise."""
    return text.encode("utf-8", errors="replace").decode("utf-8")


def _message(cfg: dict, subject: str, body: str) -> EmailMessage:
    """An alert or summary message. The subject and body can hold workspace file text: neither can raise here
    (audit 2026-12-06, watchdog.py:lone-surrogate-aborts-pass)."""
    msg = EmailMessage()
    msg["From"], msg["To"] = cfg["from"], cfg["to"]
    msg["Subject"] = _encodable(report.one_line(subject, limit=None))
    msg.set_content(_encodable(body))
    return msg


def record_summary(msg: EmailMessage, day: dt.date) -> Path:
    """Write the daily summary to <state dir>/daily-summaries/<day>.txt: the check is recorded, nobody is emailed."""
    path = _state_path().parent / "daily-summaries" / f"{day.isoformat()}.txt"
    lock.private_dir(path.parent)
    write_atomic(path, f"{msg['Subject']}\n\n{msg.get_content()}", mode=PRIVATE_FILE)
    return path


def compose_alert(cfg: dict, findings: list[dict]) -> EmailMessage:
    slugs = sorted({f["workspace"] for f in findings})
    what = sorted({f["condition"].replace("_", " ") for f in findings})
    hint = "Each section says where the run failed, what happened, and what to do."
    return _message(cfg, f"mseo ALERT: {', '.join(slugs)}: {', '.join(what)}", f"{hint}\n\n{_body(findings)}\n")


def _ages(findings: list[dict], opened: dict, day: dt.date, tz: dt.tzinfo) -> list[str]:
    """One line per finding that has been open a day or more: how long, and since when (the key's first alert).
    `day` is the operator's date, so the first alert is placed on the operator's calendar too: 01:00 UTC is the
    evening before in Chicago."""
    lines = []
    for f in findings:
        entry = opened.get(key(f))
        first = _ts(entry.get("first")) if isinstance(entry, dict) else None
        since = first.astimezone(tz).date() if first else day
        days = (day - since).days
        if days >= 1:
            what = _what({**f, "condition": str(f["condition"]).replace("_", " ")}, sep=" ")
            lines.append(f"{what}: open {days} day{'s' if days != 1 else ''}, since {since.isoformat()}")
    return lines


def compose_summary(cfg: dict, findings: list[dict], cleared: list[str], day: dt.date,
                    opened: dict | None = None, tz: dt.tzinfo = dt.timezone.utc) -> EmailMessage:
    """`opened` is the alert state's keys ({key: {first, last_sent}}): with it the summary says how old each open
    finding is, so a problem that has sat for a week does not read like one from this morning."""
    parts = [f"mseo watchdog, {day.isoformat()}"]
    open_ = [f for f in findings if f["alert"]]
    parts.append("Open\n====\n" + (_body(open_) if open_ else "nothing wrong"))
    ages = _ages(open_, opened or {}, day, tz)
    if ages:
        parts.append("How long these have been open:\n" + "\n".join(ages))
    notes = [f for f in findings if not f["alert"]]
    if notes:
        parts.append("Notes:\n" + "\n".join(_line(f) for f in notes))
    if cleared:
        parts.append("cleared since the last summary:\n" + "\n".join(report.one_line(k.replace("|", " "), limit=None)
                                                                      for k in cleared))
    parts += weekly_sections(day)
    return _message(cfg, f"mseo daily summary {day.isoformat()}", "\n\n".join(parts) + "\n")


# ------------------------------------------------------------------ weekly sections of the summary

def last_complete_week(day: dt.date) -> str:
    """The ISO week before the one holding `day`: the last week whose data can be complete."""
    return record_mod.week_label(day - dt.timedelta(days=7))


def _read_json(path: Path):
    """The file's JSON, or None: the summary tolerates every missing or damaged file, and never waits on a FIFO or
    follows a link (report.load_json)."""
    try:
        return report.load_json(path)
    except (OSError, ValueError):
        return None


def _statuses(data) -> list[str]:
    """The status values of a check list, whatever the file calls the list (checks, findings, or the file itself)."""
    items = data
    if isinstance(data, dict):
        items = next((data[k] for k in ("checks", "findings", "items", "rows") if isinstance(data.get(k), list)), [])
    return [str(i.get("status", "")) for i in items if isinstance(i, dict)] if isinstance(items, list) else []


def _within(value, day: dt.date, span: dt.timedelta) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        when = dt.date.fromisoformat(value[:10])
    except ValueError:
        return False
    return day - span <= when <= day


def _measured_at(entry: dict):
    m = entry.get("measured_28d")
    if not isinstance(m, dict):
        return None
    return next((m[k] for k in ("updated", "at", "measured_at", "date") if isinstance(m.get(k), str)), None)


def _draft_slugs_passing(ws) -> set[str]:
    """Slugs of drafts whose <draft>.check.json result is pass."""
    out = set()
    for path in sorted(ws.root.glob("drafts/*.check.json")):
        data = _read_json(path)
        if isinstance(data, dict) and data.get("result") == "pass" and data.get("slug"):
            out.add(str(data["slug"]))
    return out


BATCH_V2 = "mseo.batch/2"
ITEM_STATES = ("proposed", "approved", "rejected", "expired", "applied", "drifted", "invalid", "failed",
               "unconfirmed")  # batch.v2.json's item status enum, in the order the summary counts them


def _item_state(item: dict) -> str:
    """An item's state. A v1 item may carry no status: approved when its `approved` flag is set, else proposed."""
    status = item.get("status")
    if isinstance(status, str) and status:
        return status
    return "approved" if item.get("approved") else "proposed"


def _numbers(items: list[dict]) -> str:
    """The items' numbers as command text: only positive whole numbers (report.item_number); any other `n` is left
    out of the command."""
    return ",".join(n for n in (report.item_number(i) for i in items) if n)


def _batch_v2_lines(ws, batch_id: str, items: list[dict], file_name: str = "") -> list[str]:
    """One count line for a mseo.batch/2 batch with work left, then the commands that do it: decide (approve the
    proposed appliable items, or reject any proposed one), apply the approved appliable ones. The approval record lives outside the workspace;
    apply writes each item's state into the batch, so the batch alone says what is left.

    The batch id comes from a file an agent can write: one that is not a batch id (report.PRINTED) gets a single
    damaged-file warning and no command (security review 2026-11-26, High 1). No file text goes through
    str.format."""
    by_state: dict[str, list[dict]] = {}
    for item in items:
        by_state.setdefault(_item_state(item), []).append(item)
    proposed = by_state.get("proposed", [])
    approved = by_state.get("approved", [])
    to_apply = [i for i in approved if i.get("appliable") is not False]
    to_approve = [i for i in proposed if i.get("appliable") is not False]  # apply refuses the others: never approve
    if not proposed and not to_apply:
        return []
    held_back = {"proposed": len(proposed) - len(to_approve), "approved": len(approved) - len(to_apply)}
    counts = []
    for state in ITEM_STATES + tuple(sorted(set(by_state) - set(ITEM_STATES))):
        n = len(by_state.get(state, []))
        if n:
            held = held_back.get(state, 0)
            counts.append(f"{n} {_flat(state)}" + (f" ({held} not appliable)" if held else ""))
    if not (report.printable("batch", batch_id) and report.printable("workspace", ws.slug)):
        return [report.damaged_line(file_name) + f" ({', '.join(counts)})"]

    def head(verb: str) -> str:
        return f"mseo actions {verb} --workspace {ws.slug} --batch {batch_id}"

    out = [f"batch {batch_id}: {', '.join(counts)}"]
    nums, approvable = _numbers(proposed), _numbers(to_approve)
    if approvable:
        out.append(f"  decide: {head('approve')} --items {approvable} --by <name>")
    if nums:
        out.append(f"  {'        ' if approvable else 'decide: '}{head('reject')} --items {nums} --reason <text> --by <name>")
    if any(report.item_number(i) is None for i in proposed):
        out.append("  " + report.damaged_line(file_name, "an item number"))
    if to_apply:
        out.append(f"  apply:  {head('apply')}")
    return out


def batch_lines(ws) -> list[str]:
    """The Ads action batches with work left. A v2 batch gets its item states and the approve, reject and apply
    commands; a v1 batch is history, counted when it still has proposed items but offered no command, since apply
    refuses it (re-propose). Read by the schema, never through ads/batch.py; every damaged file is skipped."""
    folder = ws.path("data", "batches")
    if not folder.is_dir():
        return []
    open_items, detail = 0, []
    for path in sorted(folder.glob("*.json")):
        data = _read_json(path)
        items = data.get("items") if isinstance(data, dict) else data
        items = [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []
        open_items += sum(1 for i in items if _item_state(i) == "proposed")
        if isinstance(data, dict) and data.get("schema_version") == BATCH_V2:
            batch_id = data.get("batch_id") if isinstance(data.get("batch_id"), str) else path.stem
            detail += _batch_v2_lines(ws, batch_id, items, path.name)  # checked there, never flattened into shape
    head = [f"open action batch: {open_items} item(s) proposed and not approved"] if open_items else []
    return head + detail


def workspace_sections(ws, day: dt.date) -> list[str]:
    """One line per section for one workspace, from files that exist for the last complete ISO week. Read-only."""
    week = last_complete_week(day)
    lines: list[str] = []
    shadow = _read_json(ws.path("data", "weeks", f"{week}.shadow.json"))
    if isinstance(shadow, dict):
        lines.append(f"shadow verdict {week}: {_flat(shadow.get('status', 'unknown'))}")
    wk = _read_json(ws.path("data", "weeks", f"{week}.json"))
    if isinstance(wk, dict) and isinstance(wk.get("sources"), dict):
        lines.append(f"week metrics {week}:")
        for source, entry in sorted(wk["sources"].items()):
            entry = entry if isinstance(entry, dict) else {}
            if entry.get("status") == "ok" and isinstance(entry.get("metrics"), dict):
                metrics = ", ".join(f"{_flat(k)} {_flat(v)}" for k, v in entry["metrics"].items() if v is not None)
                via = report.fallback_words(report.run_record(ws, entry.get("run_id")))  # CUJ 4: name the fallback
                lines.append(f"  {_flat(source)}: {metrics or 'no metrics'}" + (f" ({via})" if via else ""))
            else:
                lines.append(f"  {_flat(source)}: {_flat(entry.get('status', 'not available'))}")
    audit = _read_json(ws.path("data", "weeks", f"{week}.ads-audit.json"))
    if audit is not None:
        st = _statuses(audit)
        lines.append(f"Ads audit {week}: {st.count('fail')} fail, {st.count('warn')} warn ({len(st)} checks)")
    lines += batch_lines(ws)
    log = _read_json(ws.file("content_log")) if ws.config["files"].get("content_log") else None
    if isinstance(log, dict):
        entries = [e for k in ("articles", "gbp") for e in (log.get(k) or []) if isinstance(e, dict)]
        passing = _draft_slugs_passing(ws)
        drafts = [e for e in entries if e.get("status") == "draft" and e.get("slug") in passing]
        if drafts:
            lines.append("drafts awaiting approval: " + ", ".join(_flat(e["slug"]) for e in drafts))
        measured = [e for e in entries if _within(_measured_at(e), day, MEASURED_WITHIN)]
        if measured:
            lines.append(f"measured items (last 7 days): {len(measured)}")
    audits = sorted(ws.path("data", "audits").glob("*-site.json")) if ws.path("data", "audits").is_dir() else []
    if audits:
        latest = _read_json(audits[-1])
        counts = (latest or {}).get("counts") if isinstance(latest, dict) else None
        if isinstance(counts, dict):
            lines.append(f"site audit {_flat(audits[-1].name[:10])}: {_flat(counts.get('fail', 0))} fail, "
                         f"{_flat(counts.get('warn', 0))} warn")
    return lines


def weekly_sections(day: dt.date) -> list[str]:
    """The weekly sections for every workspace under the root, each led by its slug. Nothing here can raise."""
    try:
        root = workspace_mod.workspaces_root()
        folders = sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith("."))
    except OSError:
        return []
    parts: list[str] = []
    for folder in folders:
        try:
            ws = workspace_mod.open(folder.name, cwd=root, keychain=_NoKeychain())
            lines = workspace_sections(ws, day)
        except Exception:  # noqa: BLE001 - an unreadable workspace is already a finding; the summary still goes
            continue
        if lines:
            parts.append(f"{ws.slug}, week {last_complete_week(day)}:\n" + "\n".join(lines))
    return parts


# ------------------------------------------------------------------ log rotation

LOG_MAX_BYTES = 5 * 1024 * 1024  # a launchd log past this is set aside; one earlier generation is kept
LOG_SUFFIX = ".log"


def rotate_logs(folder: Path | None = None) -> list[str]:
    """Set aside every launchd log in the state folder that has outgrown LOG_MAX_BYTES: NAME.log becomes NAME.log.1
    (replacing the one before it). launchd appends to StandardOutPath forever and nothing else trims it (audit
    2026-11-22 L6). A job that is running keeps writing to the file it has open, now named .1; its next start makes
    a fresh one. Only regular *.log files are touched, never a link. Returns the names rotated; never raises."""
    folder = folder or lock.state_dir() / "logs"
    rotated = []
    try:
        candidates = sorted(p for p in folder.iterdir() if p.name.endswith(LOG_SUFFIX))
    except OSError:
        return rotated
    for path in candidates:
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size <= LOG_MAX_BYTES:
                continue
            os.replace(path, path.with_name(path.name + ".1"))
            rotated.append(path.name)
        except OSError:
            continue  # a log that cannot be moved is left as it is; the next pass tries again
    return rotated


# ------------------------------------------------------------------ heartbeat

def urllib_fetch(url: str, timeout: int = HEARTBEAT_TIMEOUT_S) -> int:
    """GET `url`; the HTTP status. Any failure raises (the caller turns it into a logged line)."""
    req = urllib.request.Request(url, headers={"User-Agent": "mseo watchdog heartbeat"})
    with urllib.request.urlopen(req, timeout=timeout, context=ssl.create_default_context()) as resp:
        return resp.status


def heartbeat_host(url: str) -> str:
    return urllib.parse.urlparse(url).hostname or "(no host)"


def heartbeat(cfg: dict, *, fetcher=urllib_fetch, dry_run: bool = False) -> dict:
    """Ping the dead-man's switch named by `heartbeat_url` in the alerts config. Never raises; the full URL (often a
    token) is kept out of the status line: only its host is named."""
    url = cfg.get("heartbeat_url")
    if not url:
        return {"status": "not configured", "host": None}
    host = heartbeat_host(str(url))
    if dry_run:
        return {"status": "dry-run", "host": host}
    try:
        code = fetcher(str(url), HEARTBEAT_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 - a failed ping is logged, never fatal
        detail = str(exc).replace(str(url), "<heartbeat url>")  # a malformed URL error would echo the token
        return {"status": "failed", "host": host, "error": f"{type(exc).__name__}: {detail}"[:200]}
    ok = isinstance(code, int) and 200 <= code < 300
    return {"status": "ok" if ok else "failed", "host": host, "http": code}


OPERATOR = "operator"  # the `workspace` of a finding about this machine's setup, not a customer


def heartbeat_missing(cfg: dict) -> str | None:
    """Why the dead-man's switch cannot fire, or None when `heartbeat_url` is set."""
    if cfg.get("heartbeat_url"):
        return None
    return (f"no heartbeat_url in {config_path()}: if this Mac is off, asleep or logged out, the watchdog, the jobs "
            "and this email all stop together and nobody is told. Set it to a dead-man's-switch URL from any ping "
            "service; the watchdog GETs it after every pass")


def _operator_finding(condition: str, detail: str) -> dict:
    return {"workspace": OPERATOR, "condition": condition, "source": None, "detail": detail, "alert": True}


def _agent_in_use() -> bool:
    """Whether any scheduled workspace has a source that signs in through the agent (an API-only one has none)."""
    from mseo import identity

    root = workspace_mod.workspaces_root()
    if not root.is_dir():
        return False
    for folder in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")):
        try:
            ws = workspace_mod.open(folder.name, cwd=root, keychain=_NoKeychain())
            if _is_scheduled(ws.slug) and identity.groups(ws, ws.enabled_sources()):
                return True
        except Exception:  # noqa: BLE001 - scan() reports an unreadable workspace; here it only means "not known"
            continue
    return False


def agent_login_finding() -> list[dict]:
    """Audit 2026-11-22 H3: the agent's own Claude login is signed out. Asked on every pass (three a day) with
    `claude auth status`, which starts no agent, so the operator hears before the day-before sign-in check."""
    from mseo import agent_login

    if not _agent_in_use():
        return []
    got = agent_login.probe()
    if got["state"] != agent_login.SIGNED_OUT:
        return []  # ok, or not readable from here: the sign-in check's agent_login class covers the rest
    return [_operator_finding("agent_login", got["detail"].replace("--workspace SLUG", "--workspace <slug>")
                              + "; every agent pull and sign-in check fails until then")]


def wake_findings() -> list[dict]:
    """The Mac's repeating wake does not cover the schedule (or cannot be read): the jobs would run whenever the Mac
    next wakes. Needs no keychain and no alerts config. A check that raises becomes a finding with the exception in
    its detail. Operator-level, so the detail may name the fix command."""
    from mseo.runner import wake

    try:
        why = wake.missing_wake()
    except Exception as exc:  # noqa: BLE001 - reported as a finding, not swallowed
        return [_operator_finding("wake_missing", f"the wake check failed: {type(exc).__name__}: {exc}; "
                                  "fix: mseo wake set")]
    return [_operator_finding("wake_missing", why)] if why and why != wake.NO_JOBS else []


def operator_findings() -> list[dict]:
    """Findings about the operator's own setup, not a customer: a missing heartbeat (audit 2026-11-22 H4), a
    signed-out agent login (H3), an ignored stored schedule slot (capacity H1) and a Mac wake that does not cover the
    schedule. Without an alerts config there is nobody to tell, so only the wake check (which needs none) is asked and
    `run` reports the config itself. Each check fails soft on its own: one that raises becomes a finding and never
    silences the others or the customer scan."""
    found = wake_findings()
    try:
        why = heartbeat_missing(load_config())
    except AlertsNotConfigured:
        return found
    found += [_operator_finding("heartbeat_missing", why)] if why else []
    for name, check in (("agent_login", agent_login_finding), ("schedule_slot", slot_findings)):
        try:
            found += check()
        except Exception as exc:  # noqa: BLE001 - reported as a finding, not swallowed
            found.append(_operator_finding(name, f"the {name} check failed: {type(exc).__name__}: {exc}"))
    return found


def slot_findings() -> list[dict]:
    """Stored weekly slots that are ignored (malformed, out of range or past the week's end, capacity H1): each
    workspace named runs on its computed slot until `schedule generate` stores a sound one. Operator-level, so slugs
    may be named."""
    from mseo.runner import schedule

    return [_operator_finding("schedule_slot", f"stored schedule slot ignored, the computed slot is used: {why}; run "
                              "mseo schedule generate --workspace <slug> --load") for why in schedule.slot_problems()]


def withhold_reason(findings: list[dict]) -> str | None:
    """Why this pass must not ping the dead-man's switch, or None. Only a scheduled workspace raises not_run or
    stale (scan_workspace adds them under `scheduled`): a job that did not run, or a required source gone stale,
    means the schedule itself has stopped, and the push monitor off this Mac should say so (design sections 6 and
    8). A scheduled workspace that no longer opens withholds too (review 2026-11-26, Low)."""
    hits = sorted({f"{f['workspace']}: {f['condition']}" + (f" ({f['source']})" if f.get("source") else "")
                   for f in findings if _withholds(f)})
    return "; ".join(hits) if hits else None


def _withholds(f: dict) -> bool:
    """not_run, a stale REQUIRED source (registry `report`; an optional one still alerts by email, but its schedule
    is running), or a scheduled workspace whose files no longer open (`unreadable`: its scan saw nothing, so it
    cannot say the schedule is alive)."""
    if f["condition"] not in HEARTBEAT_WITHHELD_BY:
        return False
    if f["condition"] == "not_run":
        return True
    if f["condition"] == "stale":
        entry = sources.REGISTRY.get(f.get("source"))
        return entry is None or entry.report == REQUIRED  # a source the registry does not know is held as required
    if f["condition"] in ("unreadable", ledger.UNREADABLE):
        try:
            return _is_scheduled(f["workspace"])
        except ValueError:  # a folder name that is no slug has no plist
            return False
    return False


def heartbeat_line(hb: dict) -> str:
    why = hb.get("error") or hb.get("reason")
    return f"heartbeat {hb['status']}" + (f" ({hb['host']})" if hb.get("host") else "") + (f": {why}" if why else "")


def smtp_sender(*, keychain=None, cfg: dict | None = None):
    """A callable that sends one EmailMessage over SMTP SSL as the mseo-alerts user."""
    cfg = cfg or load_config()
    if keychain is None:
        from mseo.secrets import Keychain

        keychain = Keychain()
    try:
        password = keychain.get(KEYCHAIN_SERVICE, cfg["from"])["app_password"]
    except Exception as exc:  # noqa: BLE001 - any missing or malformed item means alerts are not set up
        raise AlertsNotConfigured(f"no Keychain item {KEYCHAIN_SERVICE} for {cfg['from']} ({exc}); "
                                  "store the alert user's app password first") from exc

    host, port, starttls = mail_server(cfg)

    def deliver(smtp, msg: EmailMessage) -> dict:
        """login (before the message), then send_message: what goes wrong before the message is handed over is
        MailNotSent, and so is a refusal by the server; any other error from send_message is MailUncertain."""
        try:
            smtp.login(cfg["from"], password)
        except Exception as exc:  # noqa: BLE001 - nothing was sent yet
            raise MailNotSent(f"{type(exc).__name__}: {exc}") from exc
        try:
            return smtp.send_message(msg)
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError) as exc:
            raise MailNotSent(f"{type(exc).__name__}: {exc}") from exc
        except Exception as exc:  # noqa: BLE001 - the message may have gone
            raise MailUncertain(f"{type(exc).__name__}: {exc}") from exc

    def send(msg: EmailMessage) -> dict:
        """Send one message. Returns send_message's dict of refused recipients (empty when all were accepted)."""
        context = ssl.create_default_context()
        try:
            if starttls:  # the password is never sent before the connection is encrypted
                with smtplib.SMTP(host, port, timeout=60) as smtp:
                    smtp.starttls(context=context)
                    return deliver(smtp, msg)
            with smtplib.SMTP_SSL(host, port, timeout=60, context=context) as smtp:
                return deliver(smtp, msg)
        except (MailNotSent, MailUncertain):
            raise
        except (OSError, smtplib.SMTPException) as exc:  # connecting or STARTTLS failed: nothing was sent
            raise MailNotSent(f"{type(exc).__name__}: {exc}") from exc

    return send


def run(now: dt.datetime, *, sender, dry_run: bool = False, fetcher=urllib_fetch) -> dict:
    tz = operator_tz()
    with alerts_lock() as held:
        if not held:
            raise AlertsLockHeld(f"the alert state stayed locked for {ALERTS_WAIT_S:.0f} s "
                                 f"(holder pid {lock.holder(ALERTS_LOCK)})")
        state = load_state()
        sent_jobs = live_sent_jobs(state, now)
        findings = scan(now, sent_jobs=sent_jobs) + operator_findings()
        p = plan(findings, state, now, tz)
        result = {"findings": findings, "alerts": p["send"], "summary": p["summary"], "cleared": p["cleared"]}
        if dry_run:
            return result
        cfg = load_config()
        if p["send"]:
            sender(compose_alert(cfg, p["send"]))
        if p["summary"]:  # recorded on disk, never emailed (operator decision 2026-12-05); alerts still email
            day = now.astimezone(tz).date()
            try:
                record_summary(compose_summary(cfg, findings, p["cleared"], day, opened=p["state"]["keys"], tz=tz), day)
            except (OSError, ValueError) as exc:  # a disk problem, or text that cannot be encoded (UnicodeEncodeError
                result["summary_error"] = _flat(str(exc))  # is a ValueError), must not lose the state or the heartbeat
        save_state({**p["state"], "sent_jobs": sent_jobs})
    # after a successful pass only, and only when no scheduled workspace has stopped: the switch stays quiet otherwise.
    # The watchdog is the one conditional pinger; jobs never ping.
    why = withhold_reason(findings)
    if why and cfg.get("heartbeat_url"):
        result["heartbeat"] = {"status": "withheld", "host": heartbeat_host(str(cfg["heartbeat_url"])),
                               "reason": _flat(why)}
    else:
        result["heartbeat"] = heartbeat(cfg, fetcher=fetcher)
    result["rotated"] = rotate_logs()
    return result


def _record_sent(state: dict, findings: list[dict], job_id: str, now: dt.datetime) -> dict:
    """The state after a job sent `findings`: each key's last_sent, and the job in sent_jobs."""
    keys = dict(state.get("keys") or {})
    for f in findings:
        prior = keys.get(key(f)) if isinstance(keys.get(key(f)), dict) else {}
        keys[key(f)] = {"first": prior.get("first") or now.isoformat(), "last_sent": now.isoformat()}
    return {**state, "keys": keys, "sent_jobs": {**live_sent_jobs(state, now), job_id: now.isoformat()}}


def _source_lines(ws, out: dict) -> list[str]:
    """One line per source the job did not pull cleanly (and the job-level class), with its class and fix text."""
    lines = []
    for source, cls in sorted((out.get("sources") or {}).items()):
        if cls not in classes.CLASSES:
            continue
        if source == classes.JOB_KEY:  # the outcome's job_detail names the source behind a job-level class
            lines.append(f"job: {cls}. {job_fix_text(ws, cls, out.get('job_detail'))}")
        elif source in ws.config["accounts"]:
            reason = _fallback_reason(ws, out, source) if cls == "fallback_used" else None
            lines.append(f"{source}: {cls}. {classes.fix_text(cls, source=source, ws=ws, reason=reason)}")
    return lines


def job_fix_text(ws, cls: str, jd) -> str:
    """A job-level class's fix text from the outcome's job_detail ({source, detail, relogin, newest}; any may be
    missing). The file is agent-writable: the re-auth command is printed only in its own shape for this workspace
    (report.printed_relogin, else the class default), and the other values lose backticks and newlines."""
    jd = jd if isinstance(jd, dict) else {}
    source = jd.get("source") if jd.get("source") in ws.config["accounts"] else report.printed_text(jd.get("source"))
    return classes.fix_text(cls, source=source, ws=ws, detail=report.printed_text(jd.get("detail")),
                            relogin=report.printed_relogin(jd.get("relogin"), ws.slug),
                            newest=report.printed_text(jd.get("newest")))


def _fallback_reason(ws, out: dict, source: str) -> str | None:
    """The fallback_reason of the job's browser pull of `source`, or None."""
    for rec in _records(ws):
        if rec.get("job_id") == out.get("job_id") and rec["source"] == source and report.fallback_words(rec):
            reason = rec.get("fallback_reason")
            return reason if report.printable_reason(reason) else None
    return None


def send_now(ws, out: dict, *, sender=None, now: dt.datetime | None = None) -> str | None:
    """Alert for a job's own outcome before the job exits (D4): the same findings the next pass computes, sent at once
    and recorded so the pass does not repeat them. Never raises: a failure comes back as the error string."""
    now = now or dt.datetime.now(dt.timezone.utc)
    try:
        findings = [f for f in outcome_findings(ws, out) if f["alert"]]
        if not findings:
            return None
        covered = {x["source"] for f in findings for x in f.get("failures") or []}  # their sections carry the fix
        lines = [x for x in _source_lines(ws, out) if x.split(":", 1)[0] not in covered]
        sent_findings = [{**f, "detail": f["detail"] + "".join(f"\n  {x}" for x in lines)}
                         if f["source"] is None and f["condition"] == status_condition(out) else f for f in findings]
        cfg = load_config()
        if sender is None:
            sender = smtp_sender(keychain=ws.keychain, cfg=cfg)
        with alerts_lock() as held:
            if not held:
                return f"alert not sent: the alert state stayed locked for {ALERTS_WAIT_S:.0f} s"
            state = load_state()
            sender(compose_alert(cfg, sent_findings))
            save_state(_record_sent(state, findings, out["job_id"], now))
    except Exception as exc:  # noqa: BLE001 - returned to the job, which adds it to the outcome's error
        return f"alert not sent: {type(exc).__name__}: {exc}"[:300]
    return None


def compose_report(cfg: dict, ws, out: dict, week: str, text: str) -> EmailMessage:
    test = f" (test {ws.test_day})" if ws.test_day else ""
    from mseo import report_html

    head = f"Job {_flat(out['job_id'])}: {_flat(out['status'])}. {_details_line(ws.slug, out['job_id'])}"
    text = report.printed_block(text)  # the same character rule as every other printed line
    msg = _message(cfg, f"mseo report: {ws.slug} {_flat(week)}{test}: {_flat(out['status'])}", f"{head}\n\n{text}")
    site = (ws.config.get("business") or {}).get("site") or ""  # own-site links keep their short label
    msg.add_alternative(report_html.render(text, footer=head, site=site), subtype="html")
    return msg


def send_report(ws, out: dict, week: str, path: Path | None = None, *, sender=None, text: str | None = None) -> str:
    """Email a job's report to the operator: 'sent', or 'not sent: <why>'. Never raises; the job records the answer
    in its outcome and its status and error stay as they were.

    The body is `text`, the report the job built in memory, when the caller has it; else the report rebuilt in memory
    from the week's data (`week_report.report`). The written file at `path` is never read: an agent can rewrite it
    whole, forged `mseo ...` command lines included (re-audit 2026-11-26 N5). With no week data to rebuild from,
    nothing is sent and the answer says so."""
    try:
        cfg = load_config()
        if sender is None:
            sender = smtp_sender(keychain=ws.keychain, cfg=cfg)
        if text is None:
            from mseo import week as week_mod, week_report

            try:
                text = week_report.report(ws, week)
            except (week_mod.WeekError, record_mod.RecordInvalid) as exc:
                return (f"not sent: the week report could not be rebuilt from the week's data ({type(exc).__name__}); "
                        "the written file is never sent")
        sender(compose_report(cfg, ws, out, week, text))
    except Exception as exc:  # noqa: BLE001 - returned to the job, which records it in the outcome
        return f"not sent: {type(exc).__name__}: {exc}"[:300]
    return "sent"


# ------------------------------------------------------------------ CLI

def cmd_watchdog(args, ctx) -> int:
    power.hold_awake()
    fixed = os.environ.get("MSEO_NOW")
    now = dt.datetime.fromisoformat(fixed) if fixed else dt.datetime.now(dt.timezone.utc)
    sender = None if args.dry_run else smtp_sender(keychain=ctx.keychain)
    result = run(now, sender=sender, dry_run=args.dry_run)
    lines = [_line(f) for f in result["findings"]] or ["nothing wrong"]
    if result.get("heartbeat"):
        lines.append(heartbeat_line(result["heartbeat"]))
    if result.get("rotated"):
        lines.append(f"rotated {len(result['rotated'])} log(s) over {LOG_MAX_BYTES // (1024 * 1024)} MB: "
                     + ", ".join(result["rotated"]))
    ctx.emit({**result, "messages": lines})
    if not args.dry_run:
        # the pass ran and sent what was due: that is success, whatever it found. launchd and any outside monitor
        # read a non-zero exit as "the watchdog failed", which is what an exception (exit 3) is for
        return 0
    return 1 if any(f["alert"] for f in result["findings"]) else 0  # a dry run is a check: 1 says "there are findings"


def cmd_heartbeat(args, ctx) -> int:
    """Ping the dead-man's switch by hand, or show (--dry-run) which host would be pinged. Text output never shows
    the full URL; --json may, since the operator asked for the machine form."""
    cfg = load_config()
    hb = heartbeat(cfg, dry_run=args.dry_run)
    if hb["status"] == "not configured":
        ctx.emit({**hb, "messages": [f"heartbeat not configured: set heartbeat_url in {config_path()}"]})
        return 3
    payload = {**hb, "messages": [heartbeat_line(hb)]}
    if getattr(args, "json", False):
        payload["url"] = cfg["heartbeat_url"]
    ctx.emit(payload)
    return 0 if hb["status"] in ("ok", "dry-run") else 1


def _needs_terminal(ctx, what: str) -> bool:
    """True (after printing why) when stdin is not a terminal: a secret typed with --prompt is never read from a pipe."""
    from mseo.secrets import is_terminal

    if is_terminal(ctx.stdin):
        return False
    print(f"error: {what} needs a terminal: run it yourself, not from a script or an agent", file=sys.stderr)
    return True


def cmd_alerts_password(args, ctx) -> int:
    """Store the alert user's app password as the Keychain item mseo.alerts.smtp: read from stdin (never argv), or with
    --prompt typed at a hidden prompt."""
    import getpass

    from mseo.exits import EXIT_EXISTS
    from mseo.secrets import Keychain, SecretExists

    if args.prompt and _needs_terminal(ctx, "alerts password --prompt"):
        return 3
    cfg = load_config()
    keychain = ctx.keychain or Keychain()
    if args.prompt:
        if not args.replace and keychain.exists(KEYCHAIN_SERVICE, cfg["from"]):
            print(f"error: Keychain item {KEYCHAIN_SERVICE} exists; pass --replace to overwrite it", file=sys.stderr)
            return EXIT_EXISTS
        try:
            password = getpass.getpass("alerts app password: ").strip()
        except EOFError:
            password = ""
    else:
        password = ctx.stdin.read().strip()
    if not password:
        print("error: " + ("no password typed" if args.prompt else "pipe the app password on stdin"), file=sys.stderr)
        return 3
    try:
        keychain.set(KEYCHAIN_SERVICE, cfg["from"], {"app_password": password}, replace=args.replace)
    except SecretExists as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_EXISTS
    ctx.emit({"status": "ok", "messages": [f"stored {KEYCHAIN_SERVICE} for {cfg['from']}"]})
    return 0


HEARTBEAT_LINE = re.compile(r"^heartbeat_url\s*=.*$", re.MULTILINE)


def heartbeat_text(current: str, url: str) -> str:
    """alerts.toml text with the heartbeat_url line replaced by `url` (quoted with json.dumps, valid TOML), or one
    appended; every other line is kept. ValueError when the result is not valid TOML."""
    line = f"heartbeat_url = {json.dumps(url)}"
    text = HEARTBEAT_LINE.sub(lambda _m: line, current, count=1) if HEARTBEAT_LINE.search(current) else \
        current + ("" if current.endswith("\n") or not current else "\n") + line + "\n"
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"the result would not be valid TOML ({exc})") from None
    return text


def cmd_alerts_heartbeat_url(args, ctx) -> int:
    """Set heartbeat_url in alerts.toml from a hidden prompt. Never prints the URL (its path is usually a token)."""
    import getpass
    from urllib.parse import urlsplit

    from mseo.exits import EXIT_EXISTS

    if _needs_terminal(ctx, "alerts heartbeat-url"):
        return 3
    try:
        cfg = load_config()
    except AlertsNotConfigured as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 3
    if cfg.get("heartbeat_url") and not args.replace:
        print(f"error: heartbeat_url is already set in {config_path()}; pass --replace to change it", file=sys.stderr)
        return EXIT_EXISTS
    try:
        url = getpass.getpass("heartbeat URL (https): ").strip()
    except EOFError:
        url = ""
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        print("error: the heartbeat URL must start with https://", file=sys.stderr)
        return 3
    try:
        write_atomic(config_path(), heartbeat_text(config_path().read_text(encoding="utf-8"), url), mode=0o600)
    except (OSError, ValueError) as exc:
        print(f"error: {config_path()} was not changed ({type(exc).__name__}: {str(exc).replace(url, '<url>')})",
              file=sys.stderr)
        return 3
    ctx.emit({"status": "ok", "messages": [f"stored heartbeat_url in {config_path()} (host {parts.hostname})"]})
    return 0


def register(sub, parents) -> None:
    p = sub.add_parser("watchdog", parents=[parents.json],
                       help="Check every workspace's outcomes and records; email alerts, record the daily summary")
    p.add_argument("--dry-run", action="store_true", help="Print findings; send nothing, keep the alert state")
    p.set_defaults(func=cmd_watchdog, command_id="watchdog")
    hb = sub.add_parser("heartbeat", parents=[parents.json],
                        help="Ping the dead-man's switch from the alerts config (heartbeat_url)")
    hb.add_argument("--dry-run", action="store_true", help="Show the host that would be pinged; send nothing")
    hb.set_defaults(func=cmd_heartbeat, command_id="heartbeat")
    a = sub.add_parser("alerts", help="The alert email account")
    asub = a.add_subparsers(dest="alerts_command", required=True, parser_class=type(a))
    pw = asub.add_parser("password", parents=[parents.json],
                         help="Store the mseo-alerts app password (stdin, or --prompt) in the Keychain")
    pw.add_argument("--replace", action="store_true")
    pw.add_argument("--prompt", action="store_true", help="Type the password at a hidden prompt instead of piping it")
    pw.set_defaults(func=cmd_alerts_password, command_id="alerts password")
    hb_url = asub.add_parser("heartbeat-url", parents=[parents.json],
                             help="Set heartbeat_url in the alerts config from a hidden prompt")
    hb_url.add_argument("--replace", action="store_true", help="Change a heartbeat_url that is already set")
    hb_url.set_defaults(func=cmd_alerts_heartbeat_url, command_id="alerts heartbeat-url")
