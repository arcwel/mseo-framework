"""Security audit of release 1.3.0 (docs/security/2026-12-06-release-1.3.0.md and its coverage pass): the build, the
watchdog, doctor's write probe, the state folder and the Keychain command. Each section names the finding it pins.
git, tar, uv, the mail server and `security` are faked: nothing is built, sent or stored."""

from __future__ import annotations

import datetime as dt
import io
import json
import os
import plistlib
import re
import shlex
import stat
import subprocess
import tomllib

import pytest

from mseo import cli, doctor, release, report, seal, secrets, watchdog, workspace
from mseo.exits import EXIT_COULD_NOT_RUN
from mseo.fsutil import write_json_atomic
from mseo.run import classes, outcome
from mseo.runner import lock, schedule
from tests.conftest import FRAMEWORK, edit_config
from tests.fakes import FakeKeychain
from tests.test_heartbeat import BATCH, HB_URL, Fetch, _cfg, _v2_item
from tests.test_release import FakeTools, checkout, releases  # noqa: F401 - checkout and releases are fixtures
from tests.test_watchdog import NOW, Outbox, _outcome, _summary, _ws, env  # noqa: F401 - env is a fixture

# ---------------------------------------------------------------- release.py:unlocked-build-backend

EXACT_PIN = re.compile(r"([a-z0-9][a-z0-9-]*)==\d+(?:\.\d+)+")
BACKEND = "hatchling==1.33.0"
BACKEND_PACKAGES = {"hatchling", "packaging", "pathspec", "pluggy", "tomlkit", "trove-classifiers"}  # hatchling and all it needs
CANARY = "OPERATOR_TOKEN"


def _pyproject() -> dict:
    return tomllib.loads((FRAMEWORK / "pyproject.toml").read_text(encoding="utf-8"))


def test_the_build_backend_is_required_at_one_exact_version():
    assert _pyproject()["build-system"]["requires"] == [BACKEND]


def test_the_backend_and_each_package_it_needs_is_constrained_to_an_exact_version():
    pins = _pyproject()["tool"]["uv"]["build-constraint-dependencies"]
    assert all(EXACT_PIN.fullmatch(p) for p in pins), pins
    assert {EXACT_PIN.fullmatch(p).group(1) for p in pins} == BACKEND_PACKAGES and len(pins) == len(BACKEND_PACKAGES)
    assert BACKEND in pins


def test_the_lock_records_the_build_constraints_so_a_locked_sync_refuses_a_change_to_them():
    lock = tomllib.loads((FRAMEWORK / "uv.lock").read_text(encoding="utf-8"))
    recorded = {f"{c['name']}{c['specifier']}" for c in lock["manifest"]["build-constraints"]}
    assert recorded == set(_pyproject()["tool"]["uv"]["build-constraint-dependencies"])


def _operator_environment(monkeypatch) -> None:
    for name, value in {CANARY: "canary-value", "UV_PUBLISH_TOKEN": "canary-publish", "VIRTUAL_ENV": "/opt/other-venv",
                        "HTTPS_PROXY": "http://proxy.example:3128", "SSL_CERT_FILE": "/etc/ssl/corp.pem",
                        "UV_CACHE_DIR": "/var/cache/uv-fx", "UV_INDEX_URL": "https://mirror.example/simple",
                        "LC_ALL": "en_US.UTF-8", "HOME": "/Users/operator", "PATH": "/opt/tools/bin:/usr/bin"}.items():
        monkeypatch.setenv(name, value)


def test_the_release_build_gives_uv_an_allowlisted_environment_without_the_operators_tokens(
        releases, checkout, monkeypatch):
    _operator_environment(monkeypatch)
    tools = FakeTools()
    release.install(checkout, run=tools)
    (env,) = [e for argv, e in tools.calls if argv[0] == "uv"]
    assert CANARY not in env and "UV_PUBLISH_TOKEN" not in env and "VIRTUAL_ENV" not in env
    assert env["PATH"] == "/opt/tools/bin:/usr/bin" and env["HOME"] == "/Users/operator"
    assert env["HTTPS_PROXY"] == "http://proxy.example:3128" and env["SSL_CERT_FILE"] == "/etc/ssl/corp.pem"
    assert env["UV_CACHE_DIR"] == "/var/cache/uv-fx" and env["UV_INDEX_URL"] == "https://mirror.example/simple"
    assert env["LC_ALL"] == "en_US.UTF-8"
    assert env["UV_PROJECT_ENVIRONMENT"] == str(releases / f"9.9.9-{'a' * 12}")


def test_the_seal_build_gives_uv_the_same_allowlisted_environment(tmp_path, monkeypatch):
    _operator_environment(monkeypatch)
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "mseo"\nversion = "9.9.9"\n')
    monkeypatch.setenv("MSEO_HOME", str(tmp_path))
    calls = []

    def fake_run(argv, **kw):
        calls.append((list(argv), kw.get("env")))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(seal.subprocess, "run", fake_run)
    seal.uv_sync()
    ((argv, env),) = calls
    assert argv[:3] == ["uv", "sync", "--locked"]
    assert env is not None and CANARY not in env and "UV_PUBLISH_TOKEN" not in env
    assert env["PATH"] == "/opt/tools/bin:/usr/bin" and env["UV_CACHE_DIR"] == "/var/cache/uv-fx"


# ---------------------------------------------------------------- watchdog.py:lone-surrogate-aborts-pass

HIGH, LOW = "\ud800", "\udc00"  # half of a UTF-16 pair each: JSON may carry one, UTF-8 cannot encode it
SUMMARY_DAY = dt.date(2026, 11, 10)
HELD_MONTH = "2026-10"
OLD_DROPPED = ("Cc", "Cf", "Zl", "Zp")  # the sanitizer's list before the fix


def _after_the_summary_hour() -> dt.datetime:
    return dt.datetime.combine(SUMMARY_DAY, dt.time(9, 30), tzinfo=watchdog.operator_tz())


def _batch_with_surrogate_states(ws) -> None:
    write_json_atomic(ws.path("data", "batches", f"{BATCH}.json"), {
        "schema_version": "mseo.batch/2", "batch_id": BATCH, "workspace": "fx", "week": "2026-W45",
        "created": "2026-11-09T12:00:00Z",
        "items": [_v2_item(1, "proposed"), _v2_item(2, HIGH), _v2_item(3, LOW)]})


def _held_delivery(env, why: str) -> None:
    """fx with a report recipient and a held delivery outcome for last month whose reason is `why`."""
    edit_config(env["root"], "fx", lambda c: c.__setitem__("delivery", {"recipients": ["owner@fx.example"]}))
    at = dt.datetime(2026, 11, 5, 15, 0, tzinfo=dt.timezone.utc)
    ws = _ws()
    out = outcome.build(job_id=outcome.new_job_id(kind="delivery", now=at), workspace=ws.slug, status="partial",
                        scheduled_for=None, started=at, finished=at, run_ids=[], identity_check={},
                        identity_shared=False, usage=None, error=None, month=HELD_MONTH,
                        sources={classes.JOB_KEY: "report_held"},
                        delivery={"status": "held", "held_for": "gate_refused", "at": "2026-11-05T15:00:00Z",
                                  "as_of": "2026-11-05", "why": why, "recipients": None, "approval": None,
                                  "message_id": None})
    outcome.write(ws.path("data", "outcomes"), out)


def test_one_line_drops_a_lone_surrogate_and_keeps_a_whole_emoji():
    assert report.one_line(f"a{HIGH}b{LOW}c") == "abc"
    assert report.one_line(json.loads('"ok \\ud83d\\ude00"')) == "ok \U0001f600"  # a full pair is one character


def test_a_lone_surrogate_in_a_batch_state_and_a_held_reason_does_not_stop_the_pass(env):
    _cfg(env, heartbeat_url=HB_URL)
    _batch_with_surrogate_states(_ws())
    _held_delivery(env, f"a sentence {HIGH}names{LOW} a figure")
    _outcome(_ws("fy"), "failed", started=NOW - dt.timedelta(hours=3))  # the other workspace's alert
    box, fetch = Outbox(), Fetch()
    result = watchdog.run(_after_the_summary_hour(), sender=box, fetcher=fetch)
    (alert,) = box
    assert "fy" in alert["Subject"] and "a sentence names a figure" in alert.get_content()
    assert alert.as_bytes()  # what SMTP sends: it encodes
    assert "summary_error" not in result
    (summary,) = _summary()
    assert f"batch {BATCH}: 1 proposed, 1 , 1 " in summary  # each lone surrogate is dropped from its state
    assert watchdog.load_state()["summary_sent"] == "2026-11-10"
    assert fetch.calls == [(HB_URL, 10)] and result["heartbeat"]["status"] == "ok"
    watchdog.run(_after_the_summary_hour() + dt.timedelta(hours=1), sender=box, fetcher=fetch)
    assert len(box) == 1 and len(fetch.calls) == 2  # the saved state stops a second alert; the heartbeat pings again


def test_text_that_reaches_a_message_with_a_lone_surrogate_is_replaced_never_raised(env, monkeypatch):
    monkeypatch.setattr(report, "DROPPED", OLD_DROPPED)  # as if some text reached the message past the sanitizer
    finding = {"workspace": "fx", "condition": f"fail{LOW}ed", "source": None, "detail": f"disk {HIGH} full",
               "alert": True}
    msg = watchdog.compose_alert(watchdog.load_config(), [finding])
    assert "fail?ed" in msg["Subject"] and "disk ? full" in msg.get_content()
    assert msg.as_bytes()
    assert "disk ? full" in watchdog.record_summary(msg, SUMMARY_DAY).read_text(encoding="utf-8")


def test_a_summary_step_that_raises_a_value_error_loses_neither_state_nor_heartbeat(env, monkeypatch):
    _cfg(env, heartbeat_url=HB_URL)

    def cannot_encode(*args, **kwargs):
        raise UnicodeEncodeError("utf-8", HIGH, 0, 1, "surrogates not allowed")

    monkeypatch.setattr(watchdog, "record_summary", cannot_encode)
    fetch = Fetch()
    result = watchdog.run(_after_the_summary_hour(), sender=Outbox(), fetcher=fetch)
    assert "surrogates not allowed" in result["summary_error"]
    assert watchdog.load_state()["summary_sent"] == "2026-11-10" and fetch.calls == [(HB_URL, 10)]


# ---------------------------------------------------------------- doctor.py:write-probe-follows-symlink (coverage N6)

OLD_PROBE = ".mseo-write-test"  # the fixed name the probe used: an agent could plant a link there
OTHER_CUSTOMERS_BYTES = b'{"articles": [], "gbp": []}\n'


def _doctor_writable_check(root, monkeypatch) -> dict:
    from mseo.runner import wake

    monkeypatch.setattr(wake, "_read_sched", lambda: "Repeating power events:\n  wakepoweron at 12:00AM every day\n")
    monkeypatch.setenv("MSEO_TODAY", "2026-11-10")
    report = doctor.run(workspace.open("fx", keychain=FakeKeychain()), chrome_state=root / "none", api_checks=False)
    return next(c for c in report.checks if c["check"] == "data folder writable")


def test_a_link_planted_at_the_old_probe_name_never_redirects_the_write_probe(root, monkeypatch):
    target = root / "fy" / "data" / "other-customers-file.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(OTHER_CUSTOMERS_BYTES)
    week = root / "fx" / "data" / "weekly" / "2026-W46"
    week.mkdir(parents=True)
    (week / OLD_PROBE).symlink_to(target)
    check = _doctor_writable_check(root, monkeypatch)
    assert check["ok"] and check["detail"] == str(week)
    assert target.read_bytes() == OTHER_CUSTOMERS_BYTES
    assert [p.name for p in week.iterdir()] == [OLD_PROBE]  # the probe removed its own file and nothing else


def test_a_dangling_link_at_the_old_probe_name_creates_nothing(root, monkeypatch):
    target = root / "fy" / "data" / "never-created.txt"
    week = root / "fx" / "data" / "weekly" / "2026-W46"
    week.mkdir(parents=True)
    (week / OLD_PROBE).symlink_to(target)
    assert _doctor_writable_check(root, monkeypatch)["ok"]
    assert not target.exists()


def test_a_folder_that_cannot_be_written_is_still_reported(root, monkeypatch):
    week = root / "fx" / "data" / "weekly" / "2026-W46"
    week.mkdir(parents=True)
    week.chmod(0o500)
    try:
        check = _doctor_writable_check(root, monkeypatch)
    finally:
        week.chmod(0o700)
    assert not check["ok"] and str(week) in check["detail"]
    assert list(week.iterdir()) == []


# ---------------------------------------------------------------- runner/lock.py:state-dir-default-modes

ALERT_STATE = {"keys": {}, "cleared": [], "summary_sent": "2026-11-10", "sent_jobs": {}}


@pytest.fixture
def umask_022():
    """The usual umask: a folder made without a mode is 0755 and a file 0644, readable by every local account."""
    old = os.umask(0o022)
    yield
    os.umask(old)


@pytest.fixture
def state(tmp_path, monkeypatch, umask_022):
    """A state folder that does not exist yet, and a LaunchAgents folder for the plists."""
    folder = tmp_path / "home" / "state" / "mseo"
    monkeypatch.setenv("MSEO_STATE_DIR", str(folder))
    monkeypatch.setenv("MSEO_LAUNCH_AGENTS", str(tmp_path / "home" / "LaunchAgents"))
    return folder


def _mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def test_taking_a_lock_makes_the_state_and_locks_folders_private(state):
    with lock.workspace_lock("fx") as held:
        assert held
    assert _mode(state) == 0o700 and _mode(state / "locks") == 0o700
    assert _mode(state / "locks" / "ws-fx.lock") == 0o600


def test_the_alert_state_is_written_private(state):
    watchdog.save_state(ALERT_STATE)
    assert _mode(state) == 0o700 and _mode(state / "alerts.json") == 0o600
    assert watchdog.load_state() == ALERT_STATE


def test_the_daily_summary_leaves_the_state_folder_private(state):
    msg = watchdog.compose_alert({"from": "alerts@ops.example", "to": "operator@ops.example"}, [])
    path = watchdog.record_summary(msg, SUMMARY_DAY)
    assert _mode(state) == 0o700 and _mode(path.parent) == 0o700 and _mode(path) == 0o600


def test_a_plist_and_the_logs_folder_are_written_private_and_the_plist_is_whole_and_owned_by_the_operator(state):
    plist = schedule.watchdog_plist()
    path, _ = schedule.apply(plist, mode="write")
    assert _mode(path) == 0o600 and _mode(state / "logs") == 0o700 and _mode(state) == 0o700
    assert plistlib.loads(path.read_bytes()) == plist
    assert os.stat(path).st_uid == os.getuid()  # launchd runs the job as this user, who can read a 0600 file
    assert [p.name for p in path.parent.iterdir()] == [path.name]  # no temp file is left beside it for launchd to see


def test_folders_and_files_an_older_release_left_open_are_corrected_when_next_written(state):
    for folder in (state, state / "locks", state / "logs"):
        folder.mkdir(parents=True)  # 0755 at this umask, as 1.3.0 made them
    (state / "alerts.json").write_text("{}")
    plist = schedule.watchdog_plist()
    old_plist = schedule.agents_dir() / f"{plist['Label']}.plist"
    old_plist.parent.mkdir(parents=True)
    old_plist.write_bytes(b"<plist/>")
    assert {_mode(p) for p in (state, state / "locks", state / "logs")} == {0o755}
    assert _mode(state / "alerts.json") == 0o644 and _mode(old_plist) == 0o644
    with lock.workspace_lock("fx"):
        pass
    watchdog.save_state(ALERT_STATE)
    schedule.apply(plist, mode="write")
    assert {_mode(p) for p in (state, state / "locks", state / "logs")} == {0o700}
    assert _mode(state / "alerts.json") == 0o600 and _mode(old_plist) == 0o600


def test_a_state_folder_reached_through_a_link_is_still_used_and_made_private(tmp_path, monkeypatch, umask_022):
    real = tmp_path / "real-state"
    real.mkdir()
    link = tmp_path / "state-link"
    link.symlink_to(real)
    monkeypatch.setenv("MSEO_STATE_DIR", str(link))
    with lock.workspace_lock("fx") as held:
        assert held
    assert link.is_symlink() and _mode(real) == 0o700 and _mode(real / "locks") == 0o700


# ---------------------------------------------------------------- secrets.py:security-i-unquoted-service-account

SERVICE = "mseo.alerts.smtp"
SECRET = {"app_password": "abcd efgh ijkl mnop"}
SECOND_COMMAND = "a@example.com -A\ndelete-generic-password -s mseo.alerts.smtp"  # the audit's payload: two lines


class FakeSecurity:
    """Stands in for /usr/bin/security: records each call, says "no item" to the first lookup and answers the
    read-back with the payload."""

    def __init__(self):
        self.calls: list[tuple[list[str], str | None]] = []

    def __call__(self, argv, **kw):
        self.calls.append((list(argv), kw.get("input")))
        if "-i" in argv:
            return subprocess.CompletedProcess(argv, 0, "", "")
        found = any("-i" in a for a, _ in self.calls)  # before the write there is no item; after it, the read-back
        return subprocess.CompletedProcess(argv, 0 if found else 44, json.dumps(SECRET) + "\n" if found else "", "")

    def command_lines(self) -> list[str]:
        """Every line `security -i` was given on stdin: it runs one command per line."""
        return [line for argv, text in self.calls if "-i" in argv for line in (text or "").splitlines()]


@pytest.fixture
def security(monkeypatch):
    fake = FakeSecurity()
    monkeypatch.setattr(secrets.subprocess, "run", fake)
    return fake


def test_one_keychain_write_is_one_command_line_whose_service_and_account_are_single_arguments(security):
    account = 'ops "alerts" -A x\\y@example.com'  # spaces, a flag, quotes and a backslash: all one argument
    secrets.Keychain().set(SERVICE, account, SECRET)
    (line,) = security.command_lines()
    assert shlex.split(line) == ["add-generic-password", "-s", "mseo.alerts.smtp", "-a",
                                 'ops "alerts" -A x\\y@example.com', "-U", "-w", '{"app_password": "abcd efgh ijkl mnop"}']
    assert line.startswith('add-generic-password -s "mseo.alerts.smtp" -a "ops \\"alerts\\" -A x\\\\y@example.com" -U -w ')


@pytest.mark.parametrize("bad", [SECOND_COMMAND, "a@example.com\r", "a\x00b", "a b", ""])
def test_a_keychain_write_refuses_a_control_character_in_the_account_before_it_runs_anything(security, bad):
    with pytest.raises(secrets.CredentialError, match="account"):
        secrets.Keychain().set(SERVICE, bad, SECRET)
    assert security.calls == []


def test_a_keychain_write_refuses_a_control_character_in_the_service(security):
    with pytest.raises(secrets.CredentialError, match="service"):
        secrets.Keychain().set("mseo.alerts.smtp\ndelete-generic-password -s mseo.fx.wordpress", "fx", SECRET)
    assert security.calls == []


def _alerts_toml(tmp_path, monkeypatch, sender: str):
    cfg = tmp_path / "alerts.toml"
    cfg.write_text(f'to = "operator@ops.example"\nfrom = {json.dumps(sender)}\n')
    monkeypatch.setenv("MSEO_ALERTS_CONFIG", str(cfg))
    return cfg


@pytest.mark.parametrize("sender", [SECOND_COMMAND, "a@example.com -A", "Alerts <a@example.com>", "a@example.com\n",
                                    "a@localhost"])
def test_the_alerts_config_refuses_a_from_that_is_not_one_plain_address(tmp_path, monkeypatch, sender):
    _alerts_toml(tmp_path, monkeypatch, sender)
    with pytest.raises(watchdog.AlertsNotConfigured, match="`from`"):
        watchdog.load_config()


def test_alerts_password_stores_nothing_when_from_would_start_a_second_command(tmp_path, monkeypatch, capsys):
    _alerts_toml(tmp_path, monkeypatch, SECOND_COMMAND)
    keychain = FakeKeychain()
    code = cli.main(["alerts", "password"], keychain=keychain, stdin=io.StringIO("abcd efgh ijkl mnop\n"))
    assert code == EXIT_COULD_NOT_RUN and keychain.calls == []
    assert "delete-generic-password" not in capsys.readouterr().err.split("\n", 1)[-1]  # never a line of its own


def test_a_plain_from_address_still_loads(tmp_path, monkeypatch):
    _alerts_toml(tmp_path, monkeypatch, "alerts@ops.example")
    assert watchdog.load_config()["from"] == "alerts@ops.example"
