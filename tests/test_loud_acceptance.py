"""Acceptance for docs/egm/sealed-agent-api-only (brainstorm M13, PR b): a sealed API-only workspace, the weekly job
through the launchd entry point with fake Google APIs and a fake SMTP sender, and the monthly delivery through
`mseo run monthly`, `report approve` and `report send`. The weekly report goes to the operator only and the monthly
report to the owner-only sealed recipients. Each failure path made loud in this PR is checked by its exit code,
its outcome class and its alert.

Reused, not rewritten: the `launchd` rehearsal (tests/test_launchd_rehearsal.py: the weekly plist's argv and env, the
wrapper, the child in process, FakeGoogle for the run-start check) and the delivery acceptance helpers
(tests/test_report_delivery_acceptance.py: `ready` with its fake month pull, fake agent, fake PDF and FakeSmtp).
The workspace is the synthetic API-only `fx`, sealed by `seal_for_tests` (the setup page's own apply is covered by
tests/test_setup_acceptance.py with a faked runner).

The draft part of the monthly job (data/reports/<month>.md, tests/test_runner_monthly.py) is replaced by a no-op here:
it keys off the real calendar and the weekly files, and this test is about the customer delivery.
"""

from __future__ import annotations

import email.utils

import pytest

from mseo import cli, notify, secrets, watchdog
from mseo.delivery import monthly as delivery_monthly
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_FAIL, EXIT_OK
from mseo.run import classes, outcome
from mseo.runner import monthly as runner_monthly
from tests.conftest import seal_for_tests
from tests.fakes import FakeKeychain
from tests.test_launchd_rehearsal import WEEK, Google, launchd  # noqa: F401 - launchd is a fixture
from tests.test_report_delivery_acceptance import (GOOD, MONTH, OPERATOR, after_test_send, agent, approve, send,
                                                   set_recipients)
from tests.test_report_delivery_acceptance import ready as delivery_ready

OWNER = "owner@example.com"
REAL_SEND_REPORT = watchdog.send_report  # the launchd fixture fakes it; this test sends through FakeSmtp instead


def addresses(header) -> list[str]:
    return sorted(a.lower() for _, a in email.utils.getaddresses([str(header or "")]))


@pytest.fixture
def scene(launchd, root, tmp_path, monkeypatch):
    """fx sealed API-only with owner-only recipients, the alerts account and FakeSmtp, the month pull, the drafting
    agent and the PDF faked (`ready`), and the weekly launchd rehearsal on top. The weekly run's pinned alerts file
    gets the same operator address as the delivery's."""
    ws, run, _ = launchd
    env = delivery_ready(root, tmp_path, monkeypatch, pull=False)
    set_recipients(root, [OWNER])
    (tmp_path / "no-alerts.toml").write_text(env.alerts.read_text())  # the file the weekly run's env points at
    env.alerts = tmp_path / "no-alerts.toml"  # one alerts file for both runs, so the seal denies the one in use
    monkeypatch.setenv("MSEO_ALERTS_CONFIG", str(env.alerts))
    seal_for_tests(root, ("fx",))
    monkeypatch.setattr(watchdog, "send_report", REAL_SEND_REPORT)
    monkeypatch.setattr(delivery_monthly, "PULL_FROM_DAY", 1)  # the delivery part runs on the real clock: any day
    monkeypatch.setattr(runner_monthly, "run_monthly", lambda ws, **kw: None)  # the draft part (see the docstring)
    notices: list[tuple[str, str]] = []
    monkeypatch.setattr(notify, "post", lambda title, text: notices.append((title, text)))
    env.ws, env.run, env.notices = ws, run, notices
    return env


def run_monthly(keychain=None) -> int:
    return cli.main(["run", "monthly", "--workspace", "fx", "--month", MONTH], keychain=keychain or FakeKeychain())


def latest(ws, kind: str) -> dict:
    return outcome.load(sorted(ws.path("data", "outcomes").glob(f"*-{kind}-*.json"))[-1])


def fail_first_send(monkeypatch, smtp) -> None:
    """The alerts account refuses the next message only (the report), then accepts the rest (the alert)."""
    failed = []

    def factory(**_kw):
        smtp.created += 1

        def send_once(msg):
            if not failed:
                failed.append(msg["Subject"])
                raise watchdog.MailNotSent("SMTPServerDisconnected: the server went away")
            return smtp.send(msg)
        return send_once

    monkeypatch.setattr(watchdog, "smtp_sender", factory)


# ---------------------------------------------------------------- the whole path

def test_the_monthly_and_weekly_reports_each_go_only_to_their_own_recipients(scene):
    """The monthly delivery runs first: a weekly file written before it would make the month "before the data
    starts" (report.before_start) on the real calendar, and the delivery part would then rightly do nothing."""
    assert run_monthly() == EXIT_OK  # ready: waiting for the operator's approval is not a failure
    assert latest(scene.ws, "delivery")["delivery"]["status"] == "ready" and len(scene.runner.calls) == 1
    (notice,) = scene.smtp.sent
    assert addresses(notice["To"]) == [OPERATOR] and "waiting for your approval" in notice["Subject"]
    scene.smtp.sent.clear()

    assert approve()[0] == EXIT_OK
    after_test_send(scene)
    code, said = send()
    assert code == EXIT_OK, said
    (monthly_mail,) = scene.smtp.sent
    assert addresses(monthly_mail["To"]) == [OWNER] and not monthly_mail["Cc"] and not monthly_mail["Bcc"]
    text = monthly_mail.get_body(("plain",)).get_content()
    assert all(sentence in text for sentence in GOOD.values())
    assert latest(scene.ws, "delivery")["delivery"]["status"] == "sent"
    assert run_monthly() == EXIT_OK  # sent: the next firing does nothing and exits 0
    scene.smtp.sent.clear()

    code, out = scene.run(Google())
    assert code == EXIT_OK and out["status"] == "ok" and out["report_email"] == "sent", out.get("error")
    assert scene.ws.path("data", "weeks", f"{WEEK}.report.md").is_file()
    (weekly_mail,) = scene.smtp.sent
    assert addresses(weekly_mail["To"]) == [OPERATOR] and not weekly_mail["Cc"] and not weekly_mail["Bcc"]
    assert weekly_mail["Subject"].startswith(f"mseo report: fx {WEEK}")
    assert scene.notices == []


# ---------------------------------------------------------------- each failure path is loud

def test_a_weekly_report_email_that_fails_alerts_at_once_and_exits_1(scene, monkeypatch):
    fail_first_send(monkeypatch, scene.smtp)
    code, out = scene.run(Google())
    assert code == EXIT_FAIL and out["sources"] == {classes.JOB_KEY: "report_email_failed"}, out
    assert out["report_email"].startswith("not sent: MailNotSent")
    assert scene.ws.path("data", "weeks", f"{WEEK}.report.md").is_file()  # the week stays written
    (alert,) = scene.smtp.sent
    assert addresses(alert["To"]) == [OPERATOR]
    assert "report_email_failed" in alert.get_body(("plain",)).get_content()


def test_a_weekly_alert_that_fails_with_the_email_is_recorded_and_still_exits_1(scene):
    scene.smtp.fail = watchdog.MailNotSent("SMTPAuthenticationError: the app password was revoked")
    code, out = scene.run(Google())
    assert code == EXIT_FAIL and out["sources"] == {classes.JOB_KEY: "report_email_failed"}
    assert "alert not sent" in out["error"] and scene.smtp.sent == []


def test_a_held_monthly_report_alerts_and_exits_1(scene, monkeypatch):
    from mseo.browser import run as browser_run

    monkeypatch.setattr(browser_run, "subprocess_runner",
                        agent({**GOOD, "summary.improved": "Calls rose 40% this month."}))  # a figure mseo never printed
    assert run_monthly() == EXIT_FAIL
    held = latest(scene.ws, "delivery")
    assert held["delivery"]["status"] == "held" and held["sources"] == {classes.JOB_KEY: "report_held"}
    (notice,) = scene.smtp.sent
    assert addresses(notice["To"]) == [OPERATOR] and "held" in notice["Subject"]
    assert run_monthly() == EXIT_FAIL and len(scene.smtp.sent) == 1  # still held: non-zero again, alerted once


def test_a_locked_keychain_stops_the_weekly_job_with_a_notification_and_exit_3(scene, monkeypatch):
    def locked(self, service, account):
        raise secrets.KeychainLocked(f"security could not read {service} (exit 36): the login Keychain is locked")

    monkeypatch.setattr(secrets.Keychain, "probe_read", locked)  # a locked Keychain is met by a read of a secret
    code, out = scene.run(Google())
    assert code == EXIT_COULD_NOT_RUN and out["sources"] == {classes.JOB_KEY: "keychain_locked"}
    assert out["run_ids"] == [] and scene.smtp.sent == [] and scene.smtp.created == 0
    (title, text), = scene.notices
    assert "fx" in title and "keychain_locked" in text


def test_a_locked_keychain_stops_the_monthly_job_with_a_notification_and_exit_3(scene):
    class Locked(FakeKeychain):
        def probe_read(self, service, account):
            raise secrets.KeychainLocked(f"security could not read {service} (exit 36)")

    assert run_monthly(Locked()) == EXIT_COULD_NOT_RUN
    out = latest(scene.ws, "monthly")
    assert out["sources"] == {classes.JOB_KEY: "keychain_locked"} and out["status"] == "failed"
    assert scene.smtp.sent == [] and len(scene.notices) == 1 and scene.runner.calls == []
