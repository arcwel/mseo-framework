"""The runner wrapper: holds the workspace lock, starts the job in its own process group,
kills the group at 12 hours, and writes the job's one outcome record whatever happened.

The wrapper is the parent and is not in the job's process group, so it survives the group kill and can still write
the `killed` outcome. The job runs as `python -m mseo.runner.child`, which writes the outcome itself when it finishes.

A process that calls setsid() leaves the group. Under launchd (the scheduled path) the wrapper also owns the job's
coalition, which such a process cannot leave, so at the deadline and when the job ends it kills every other member of
its coalition. Run from a terminal, the coalition is the terminal's, so only the group is killed.
"""

from __future__ import annotations

import datetime as dt
import errno
import os
import re
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

from mseo.fsutil import read_regular
from mseo.run import outcome
from mseo.run.classes import JOB_KEY
from mseo import agentenv, ledger, secrets
from mseo.runner import coalition, lock
from mseo.runner.weekly import with_alert

KILL_AFTER_S = 12 * 60 * 60
GRACE_S = 30.0
LOG_TAIL = 400
ALERT_AT_ONCE = ("failed", "killed")  # the outcomes the wrapper writes itself and alerts for at once


KEY_SETTING = "site_audit.psi_key_env"
# Names that mean something to Python, the loader, the shell, git, ssh, uv, claude or mseo itself. The setting's
# value is exported to the job under the name it gives, so none of these may be that name.
REFUSED_PREFIXES = ("PYTHON", "DYLD_", "LD_", "CLAUDE", "ANTHROPIC", "MSEO_", "UV_", "GIT_", "SSH_", "LC_", "NODE_", "XDG_",
                    "AWS_", "OPENAI_", "GITHUB_", "GH_")
REFUSED_NAMES = frozenset({"PATH", "HOME", "SHELL", "USER", "TMPDIR", "IFS", "ENV", "BASH_ENV"})
OWN_KEY_NAME = re.compile(r"^MSEO_[A-Z0-9_]*_KEY$")  # MSEO_PSI_KEY, the schema default: never passed to an agent
KEY_NAME = re.compile(r"^[A-Z][A-Z0-9_]*_KEY$")  # the only shape allowed: nothing an agent keeps ends in _KEY


class KeyNameRefused(ValueError):
    """`site_audit.psi_key_env` names a variable that is not a PageSpeed key variable."""


def check_key_name(name: str) -> None:
    """Refuse a variable name with a meaning of its own (audit 2026-12-06, psi-key-env-name). An `MSEO_..._KEY` name
    is the one `MSEO_` shape allowed: mseo reads no setting of that shape and `agentenv` keeps it from every agent."""
    if OWN_KEY_NAME.fullmatch(name):
        return
    kept = name in agentenv.KEEP or name.startswith(agentenv.PREFIXES)
    if not KEY_NAME.fullmatch(name) or kept or name in REFUSED_NAMES or name.startswith(REFUSED_PREFIXES):
        raise KeyNameRefused(f"{KEY_SETTING} in customer.json names {name}, which is not a name that only holds the "
                             "PageSpeed key; use a name that ends in _KEY and means nothing else (MSEO_PSI_KEY)")


def config_env_names(ws) -> tuple[str, ...]:
    """Env names the customer's config points at (the PageSpeed key), which the child must still get. KeyNameRefused
    for a name `check_key_name` refuses."""
    try:
        name = (ws.config.get("site_audit") or {}).get("psi_key_env")
    except AttributeError:
        return ()
    if not (isinstance(name, str) and name):
        return ()
    check_key_name(name)
    return (name,)


PAGESPEED = "pagespeed"  # Keychain item mseo.<slug>.pagespeed, payload {"key": ...}


def pagespeed_env(ws, env: dict) -> dict:
    """{name: key} for the variable `site_audit.psi_key_env` names, read from the workspace's Keychain item, when
    `env` does not already set it (section 8). A missing or unusable item gives {}: the variable stays unset and
    doctor reports it. No secret is ever written into a plist."""
    names = config_env_names(ws)
    if not names or env.get(names[0]):
        return {}
    try:
        key = secrets.workspace_secret(ws, PAGESPEED).get("key")
    except secrets.CredentialError:  # MissingCredential included; the message never carries the secret
        return {}
    return {names[0]: key} if isinstance(key, str) and key.strip() else {}


def child_env(env: dict | None = None, *, keep: tuple[str, ...] = ()) -> dict:
    src = os.environ if env is None else env
    out = agentenv.allowlisted(src, mseo_secrets=True)  # the framework's child: its own keys, no operator secrets
    out.update({k: src[k] for k in keep if k in src and k not in agentenv.NEVER})
    out["PYTHONSAFEPATH"] = "1"  # never put the (agent-writable) cwd on sys.path
    return out


def child_argv(ws, *, job_id: str, week: str | None, scheduled_for: dt.datetime | None,
               test_day: str | None = None) -> list[str]:
    argv = [sys.executable, "-P", "-m", "mseo.runner.child", "--workspace", ws.slug, "--job-id", job_id]
    if week:
        argv += ["--week", week]
    if scheduled_for is not None:
        argv += ["--scheduled-for", scheduled_for.isoformat()]
    if test_day is not None:
        argv += ["--test-day", test_day]
    return argv


def _job_run_ids(ws, job_id: str) -> list[str]:
    """The run records this job wrote, from its record-ledger file (docs/designs/record-signing.md, point 4), never
    from a folder scan: a record planted in data/runs naming this job is not the job's. Each must still be in the
    workspace as a run folder that is not a symbolic link (pentest F8)."""
    return ledger.job_run_ids(ws, job_id)


def _reconcile(ws, job_id: str) -> None:
    """After the child exits, however it ended: void the job's ledger entries whose file was never written, and a
    rewrite cut short (point 4). Never raises: what it cannot fix stays a ledger_gap for the watchdog."""
    try:
        ledger.reconcile(ws, job_id)
    except (ledger.LedgerError, OSError, ValueError) as exc:
        print(f"warning: the record ledger of job {job_id} could not be reconciled: {exc}", file=sys.stderr)


def _tail(path: Path) -> str:
    try:  # the job's log: a FIFO or a link planted there is refused, never waited on
        text = read_regular(path, cap=None).decode("utf-8", errors="replace").strip()
    except OSError:
        return ""
    return text[-LOG_TAIL:]


def _write(ws, job_id: str, status: str, error: str, started, scheduled_for, sources: dict | None = None,
           alert=None) -> dict:
    out = outcome.build(job_id=job_id, workspace=ws.slug, status=status, scheduled_for=scheduled_for,
                        started=started, finished=dt.datetime.now(dt.timezone.utc),
                        run_ids=_job_run_ids(ws, job_id), identity_check={}, identity_shared=False, usage=None,
                        error=error, sources=sources)
    out = with_alert(ws, out, ALERT_AT_ONCE, alert)  # build, send, then write once
    outcome.write(ws.path("data", "outcomes"), out, ws=ws)
    return out


def _group_alive(proc: subprocess.Popen) -> bool:
    proc.poll()  # reap the leader so it does not count as a member
    try:
        os.killpg(proc.pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _kill_group(proc: subprocess.Popen, grace_s: float) -> str:
    """SIGTERM to the job's group, then SIGKILL after grace_s. Returns what it took."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):  # macOS: EPERM for a group of zombies
        return "SIGTERM"
    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline and _group_alive(proc):  # the whole group gets the grace, not just the leader
        time.sleep(0.05)
    sent = "SIGTERM, then SIGKILL" if _group_alive(proc) else "SIGTERM"
    try:  # the job may be gone while its children (claude -p, a browser helper) are not
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):  # macOS: EPERM for a group of zombies
        pass
    proc.wait()
    return sent


JOB_PREFIX = "com.mseo."


def owns_coalition(*, ppid: int | None = None, env: dict | None = None, others=None) -> bool:
    """True only when launchd started this process as an mseo job and nothing else is in its coalition yet. Checked
    before the child starts. ppid 1 alone is not enough: a terminal run orphaned by `nohup` also has ppid 1 but keeps
    the terminal's coalition, which holds the operator's shells and editors. A second process already in the
    coalition (another wrapper in the same job) also means it is not ours to sweep."""
    env = os.environ if env is None else env
    if (os.getppid() if ppid is None else ppid) != 1:
        return False
    if not str(env.get("XPC_SERVICE_NAME") or "").startswith(JOB_PREFIX):
        return False
    if others is None:
        cid = coalition.coalition_id(os.getpid())
        if cid is None:
            return False
        others = lambda: coalition.members(cid, exclude={os.getpid()})  # noqa: E731
    return not others()


def _signal(pid: int, sig: int) -> None:
    try:
        os.kill(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def sweep(members, *, kill=_signal, grace_s: float = GRACE_S, still=lambda pid: True) -> int:
    """SIGTERM every process members() lists, SIGKILL whatever is left after grace_s. still(pid) is checked right
    before each signal, so a pid that left (and may have been reused) is skipped. Returns how many there were."""
    found = members()
    for pid in found:
        if still(pid):
            kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + grace_s
    while found and time.monotonic() < deadline and members():
        time.sleep(0.05)
    for pid in members():
        if still(pid):
            kill(pid, signal.SIGKILL)
    return len(found)


def coalition_sweeper():
    """Kills every other process in this launchd job's coalition (see `sweep`).

    Known gap (accepted): a process that launchd starts on request (`launchctl
    submit`, `open`, `at`) gets its own job and coalition, so it survives both the deadline kill and this sweep. Only an
    unsandboxed process can ask launchd for that; the agent's Bash runs in the sandbox with unsandboxed commands off,
    so keep that setting and the sandbox's deny on launchd access."""
    cid, me = coalition.coalition_id(os.getpid()), os.getpid()
    return lambda grace_s: sweep(lambda: coalition.members(cid, exclude={me}), grace_s=grace_s,
                                 still=lambda pid: coalition.coalition_id(pid) == cid)


class LogRefused(OSError):
    """The job's log path is not a plain file of the workspace's own (a link, a FIFO, a second name)."""


LOG_MODE = 0o600
LOG_FLAGS = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK  # NONBLOCK: a FIFO cannot hold us


def open_log(path: Path):
    """The job log, opened for append without following a link at its name, then checked on the open file: a regular
    file with one name. The path check (`ws.path`) happens earlier, so a symbolic link put there afterwards, or a
    hard link to a file outside the workspace, would otherwise take the job's output (audit 2026-12-06,
    log-append-no-nofollow). LogRefused when it is anything else; nothing is written then."""
    try:
        fd = os.open(path, LOG_FLAGS, LOG_MODE)
    except OSError as exc:
        why = "it is a symbolic link" if exc.errno == errno.ELOOP else exc.strerror or type(exc).__name__
        raise LogRefused(exc.errno, f"the job log {path} was not opened: {why}") from None
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        os.close(fd)
        what = f"it has {info.st_nlink} links" if stat.S_ISREG(info.st_mode) else "it is not a regular file"
        raise LogRefused(errno.EPERM, f"the job log {path} was not opened: {what}")
    return os.fdopen(fd, "ab")


def supervise(argv: list[str], *, log: Path, timeout_s: float, grace_s: float, env: dict | None,
              sweeper=None, keep: tuple[str, ...] = ()) -> tuple[int | None, str | None, int]:
    """Run argv in its own session; (exit code or None when killed, what was sent to the group, processes swept).
    LogRefused, before anything is started, when the log is not a plain file (see `open_log`)."""
    log.parent.mkdir(parents=True, exist_ok=True)
    with open_log(log) as fh:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
                                env=child_env(env, keep=keep), start_new_session=True)
        try:
            code, sent = proc.wait(timeout=timeout_s), None
        except subprocess.TimeoutExpired:
            code, sent = None, _kill_group(proc, grace_s)
    swept = sweeper(grace_s) if sweeper else 0  # a detached leftover dies with the job, killed or not
    return code, sent, swept


def run_wrapped(ws, *, job_id: str, argv: list[str], scheduled_for: dt.datetime | None = None,
                timeout_s: float = KILL_AFTER_S, grace_s: float = GRACE_S, env: dict | None = None,
                sweeper=None, alert=None) -> dict:
    """Run the job and return its one outcome. For a test job `ws` is the test view (`ws.with_test(day)`), so the
    child's outcome is looked for, and the wrapper's own outcomes are written, under data/outcomes/_test/<day>/."""
    started = dt.datetime.now(dt.timezone.utc)
    with lock.workspace_lock(ws.slug) as held:
        if not held:
            return _write(ws, job_id, "not_run", f"another job holds the workspace lock (pid {lock.holder(f'ws-{ws.slug}')})",
                          started, scheduled_for, {JOB_KEY: "not_run"})
        log = ws.path("data", "logs", f"{job_id}.log")
        own = owns_coalition() if sweeper is None else bool(sweeper)
        base = dict(os.environ if env is None else env)
        try:
            keep = config_env_names(ws)
            base.update(pagespeed_env(ws, base))
            code, sent, swept = supervise(argv, log=log, timeout_s=timeout_s, grace_s=grace_s, env=base,
                                          sweeper=(coalition_sweeper() if sweeper is None else sweeper) if own else None,
                                          keep=keep)
        except (KeyNameRefused, LogRefused) as exc:  # refused before the job starts: nothing ran, said at once
            why = exc.strerror if isinstance(exc, LogRefused) else str(exc)
            return _write(ws, job_id, "failed", f"the job was not started: {why}", started, scheduled_for,
                          {JOB_KEY: "not_run"}, alert)
        _reconcile(ws, job_id)
        if code is None:
            extra = (f" and {swept} detached process(es) in its coalition" if own and swept else
                     "" if own else "; not under launchd, so detached processes were not swept")
            return _write(ws, job_id, "killed", f"the job ran past {timeout_s:.0f} s; sent {sent} to its group{extra}",
                          started, scheduled_for, {JOB_KEY: "killed"}, alert)
        path = ws.path("data", "outcomes", f"{job_id}.json")
        if path.is_file():
            return outcome.load(path)
        tail = _tail(log)
        return _write(ws, job_id, "failed", f"the job exited with code {code} and wrote no outcome"
                      + (f": {tail}" if tail else ""), started, scheduled_for, {JOB_KEY: "child_crashed"}, alert)
