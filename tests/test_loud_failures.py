"""PR (b) of docs/egm/sealed-agent-api-only (D6, "Locked Keychain"): the failures that were quiet are loud.

A weekly job whose week landed but whose report email did not send is `report_email_failed`: it alerts at once and
exits non-zero, and the week stays written. A held monthly delivery exits non-zero; one ready for approval exits 0.
A locked login Keychain at run start is `keychain_locked`: an outcome, a macOS notification, exit 3.
"""

from __future__ import annotations

import datetime as dt

import pytest

from mseo import secrets
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_FAIL, EXIT_OK
from mseo.run import classes, outcome
from mseo.runner.cli import weekly_exit
from tests.fakes import FakeKeychain
from tests.test_runner import NOW, Pulls, _job, state, ws  # noqa: F401 - state and ws are fixtures

SMTP_DOWN = "not sent: OSError: smtp down"


def _fake_after(ws, week_name, *, job_id):
    path = ws.path("data", "weeks", f"{week_name}.report.md")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"# report for {week_name}\n")


class Alerts:
    """The job's alert sender: records each outcome it was asked to alert for and answers `answer`."""

    def __init__(self, answer: str | None = None):
        self.seen: list[dict] = []
        self.answer = answer

    def __call__(self, ws, out):
        self.seen.append(out)
        return self.answer


# ---------------------------------------------------------------- weekly report email

def test_a_report_email_that_did_not_send_is_report_email_failed_alerts_and_exits_non_zero(ws):
    alerts = Alerts()
    out = _job(ws, Pulls(ws), after=_fake_after, report=lambda *a, **kw: SMTP_DOWN, alert=alerts)
    assert out["sources"][classes.JOB_KEY] == "report_email_failed"
    assert out["status"] == "partial" and out["report_email"] == SMTP_DOWN
    assert "report email was not sent" in out["error"] and "smtp down" in out["error"]
    assert out["job_detail"] == {"source": "report_email", "detail": SMTP_DOWN}
    assert [o["sources"][classes.JOB_KEY] for o in alerts.seen] == ["report_email_failed"]
    assert ws.path("data", "weeks", "2026-W44.report.md").is_file()  # the week stays written
    assert weekly_exit(out) == EXIT_FAIL


def test_the_alert_is_sent_after_the_report_email_was_tried(ws):
    order: list[str] = []

    def report(*a, **kw):
        order.append("report")
        return SMTP_DOWN

    def alert(ws, out):
        order.append("alert")
        return None

    _job(ws, Pulls(ws), after=_fake_after, report=report, alert=alert)
    assert order == ["report", "alert"]


def test_an_alert_that_fails_for_the_same_reason_is_recorded_and_the_exit_stays_non_zero(ws):
    alerts = Alerts("alert not sent: OSError: smtp down")
    out = _job(ws, Pulls(ws), after=_fake_after, report=lambda *a, **kw: SMTP_DOWN, alert=alerts)
    assert "alert not sent: OSError: smtp down" in out["error"]
    assert out["sources"][classes.JOB_KEY] == "report_email_failed" and weekly_exit(out) == EXIT_FAIL


def test_a_sent_report_changes_nothing_and_alerts_no_one(ws):
    alerts = Alerts()
    out = _job(ws, Pulls(ws), after=_fake_after, report=lambda *a, **kw: "sent", alert=alerts)
    assert out["status"] == "ok" and "sources" not in out and alerts.seen == []
    assert weekly_exit(out) == EXIT_OK


def test_a_job_level_class_already_found_keeps_its_own_and_the_job_still_alerts(ws):
    def failing_after(ws, week_name, *, job_id):
        _fake_after(ws, week_name, job_id=job_id)
        raise RuntimeError("shadow broke")

    alerts = Alerts()
    out = _job(ws, Pulls(ws), after=failing_after, alert=alerts)
    # the after step failed before it reported the week: no report email is tried, the class is its own
    assert out["sources"][classes.JOB_KEY] == "after_step_failed" and "report_email" not in out


def test_report_email_failed_has_a_fix_text_a_person_acts_on(ws):
    info = classes.CLASSES["report_email_failed"]
    assert info.fixed_by == classes.PERSON and info.effect == classes.NONE
    text = classes.fix_text("report_email_failed", source=None, ws=ws, detail=SMTP_DOWN)
    assert "fx" in text and "smtp down" in text and "mseo run weekly --workspace fx" in text


# ---------------------------------------------------------------- monthly delivery

MONTH = "2026-10"
DELIVERY_AT = dt.datetime(2026, 11, 5, 15, 0, tzinfo=dt.timezone.utc)


def _delivery(ws, status: str, *, write: bool = False) -> dict:
    """A delivery outcome as `delivery.monthly.step` (waiting, ready, held) or `report send` (not_sent ...) writes."""
    held = status == "held"
    out = outcome.build(job_id=outcome.new_job_id(kind="delivery", now=DELIVERY_AT), workspace=ws.slug,
                        status="ok" if status == "ready" else "partial", scheduled_for=None, started=DELIVERY_AT,
                        finished=DELIVERY_AT, run_ids=[], identity_check={}, identity_shared=False, usage=None,
                        error=None, month=MONTH, sources={classes.JOB_KEY: "report_held"} if held else None,
                        delivery={"status": status, "held_for": "gate_refused" if held else None,
                                  "at": "2026-11-05T15:00:00Z", "as_of": "2026-11-05",
                                  "why": "a sentence names a figure mseo did not print" if held else None,
                                  "recipients": None, "approval": None, "message_id": None})
    if write:
        outcome.write(ws.path("data", "outcomes"), out)
    return out


def _run_monthly(ws, monkeypatch, delivery) -> int:
    from mseo import cli
    from mseo.runner import monthly
    from tests.fakes import FakeKeychain

    monkeypatch.setenv("MSEO_NOW", DELIVERY_AT.isoformat())
    monkeypatch.setattr(monthly, "run_monthly", lambda ws, **kw: None)  # the draft part: nothing to do
    monkeypatch.setattr(monthly, "run_delivery", lambda ws, **kw: delivery)
    return cli.main(["run", "monthly", "--workspace", ws.slug, "--month", MONTH], keychain=FakeKeychain())


def test_a_held_delivery_makes_the_monthly_job_exit_non_zero(ws, monkeypatch):
    assert _run_monthly(ws, monkeypatch, _delivery(ws, "held")) == EXIT_FAIL


def test_a_report_waiting_for_approval_exits_zero(ws, monkeypatch):
    assert _run_monthly(ws, monkeypatch, _delivery(ws, "ready")) == EXIT_OK


def test_a_delivery_waiting_for_a_source_exits_zero(ws, monkeypatch):
    assert _run_monthly(ws, monkeypatch, _delivery(ws, "waiting")) == EXIT_OK


def test_a_held_report_already_recorded_keeps_the_exit_non_zero_on_the_next_firing(ws, monkeypatch):
    """The step records a state once (no repeat alert), but every firing while the report is held exits non-zero."""
    _delivery(ws, "held", write=True)
    assert _run_monthly(ws, monkeypatch, None) == EXIT_FAIL


def _send(ws, monkeypatch, when: dt.datetime, *, test: bool, result: str = "sent"):
    """One `report send` (to the customer, or `--to-operator` with test=True) through `send.deliver`, its SMTP call
    answering `result`: sent, failed (MailNotSent) or unknown (MailUncertain)."""
    from email.message import EmailMessage

    from mseo import watchdog
    from mseo.delivery import send

    def sender(msg):
        if result == "failed":
            raise watchdog.MailNotSent("550 refused")
        if result == "unknown":
            raise watchdog.MailUncertain("connection dropped after DATA")
        return {}

    monkeypatch.setattr(watchdog, "smtp_sender", lambda keychain=None: sender)
    rec = {"recipients": ["owner@example.test"], "text_sha256": "a" * 64, "as_of": "2026-11-05",
           "from_address": "alerts@example.test"}
    msg = EmailMessage()
    msg["Message-ID"] = f"<{when:%H%M%S}@example.test>"
    return send.deliver(ws, MONTH, send.Approved(rec, b"", b"", b""), msg, when, test=test)


@pytest.mark.parametrize("result", ["failed", "unknown"])
def test_a_send_that_failed_keeps_the_monthly_job_non_zero(ws, monkeypatch, result):
    _send(ws, monkeypatch, DELIVERY_AT, test=False, result=result)
    assert _run_monthly(ws, monkeypatch, None) == EXIT_FAIL


def test_a_test_send_after_a_failed_customer_send_does_not_mask_it(ws, monkeypatch):
    _send(ws, monkeypatch, DELIVERY_AT, test=False, result="failed")
    _send(ws, monkeypatch, DELIVERY_AT + dt.timedelta(minutes=5), test=True)  # newest outcome: test_sent
    assert _run_monthly(ws, monkeypatch, None) == EXIT_FAIL


def test_a_failed_test_send_after_ready_does_not_fail_the_monthly_job(ws, monkeypatch):
    _delivery(ws, "ready", write=True)
    _send(ws, monkeypatch, DELIVERY_AT + dt.timedelta(minutes=5), test=True, result="failed")  # newest: not_sent
    assert _run_monthly(ws, monkeypatch, None) == EXIT_OK


def test_a_sent_report_exits_zero_whatever_test_sends_came_after(ws, monkeypatch):
    _send(ws, monkeypatch, DELIVERY_AT, test=False)
    _send(ws, monkeypatch, DELIVERY_AT + dt.timedelta(minutes=5), test=True, result="failed")
    assert _run_monthly(ws, monkeypatch, None) == EXIT_OK


def test_a_test_send_outcome_is_marked_as_one(ws, monkeypatch):
    _send(ws, monkeypatch, DELIVERY_AT, test=True, result="failed")
    _send(ws, monkeypatch, DELIVERY_AT + dt.timedelta(minutes=5), test=False, result="failed")
    test_out, real_out = (outcome.load(p) for p in sorted(ws.path("data", "outcomes").glob("*-delivery-*.json")))
    assert test_out["delivery"]["test"] is True and test_out["delivery"]["status"] == "not_sent"
    assert "test" not in real_out["delivery"]


def test_no_delivery_state_exits_zero(ws, monkeypatch):
    assert _run_monthly(ws, monkeypatch, None) == EXIT_OK


def test_the_ready_alert_says_the_report_is_waiting_for_approval(ws, tmp_path, monkeypatch):
    from mseo.delivery import monthly as delivery_monthly

    cfg = tmp_path / "alerts.toml"
    cfg.write_text('to = "operator@example.test"\nfrom = "mseo-alerts@example.test"\n')
    monkeypatch.setenv("MSEO_ALERTS_CONFIG", str(cfg))
    msg = delivery_monthly.notice(ws, _delivery(ws, "ready"))
    body = msg.get_body(("plain",)).get_content()
    assert "waiting for your approval" in body and "waiting for your approval" in msg["Subject"]


# ---------------------------------------------------------------- locked login Keychain

class LockedAtStart(FakeKeychain):
    """The login Keychain under launchd while it is locked: `security` exits 36 (errSecInteractionNotAllowed)."""

    def probe_read(self, service: str, account: str) -> None:
        self.calls.append(("probe_read", service, account))
        raise secrets.KeychainLocked(f"security could not read {service} (exit 36): the login Keychain is locked")

    def exists(self, service: str, account: str) -> bool:
        self.calls.append(("exists", service, account))
        raise secrets.KeychainLocked(f"security could not read {service} (exit 36): the login Keychain is locked")

    get = exists


PROBE_SECRET = "s3cr3t-refresh-token-value"


class Answers(secrets.Keychain):
    """The real Keychain class with `security` replaced at the `_run` seam: every call answers `code` (with the secret
    on stdout, as `-w` prints it), or raises `raise_`. `argvs` records each argv and its timeout."""

    def __init__(self, code: int = 0, raise_: Exception | None = None):
        self.code, self.raise_ = code, raise_
        self.argvs: list[tuple[list[str], float]] = []

    def _run(self, argv, input=None, timeout=secrets.TIMEOUT):
        import subprocess

        self.argvs.append((argv, timeout))
        if self.raise_ is not None:
            raise self.raise_
        return subprocess.CompletedProcess(argv, self.code, PROBE_SECRET + "\n", "")


class Notices:
    def __init__(self, answer: str | None = None):
        self.seen: list[tuple[str, str]] = []
        self.answer = answer

    def __call__(self, title: str, text: str) -> str | None:
        self.seen.append((title, text))
        return self.answer


def test_security_exit_36_is_a_locked_keychain_and_44_is_still_no_item():
    import subprocess

    class Exits(secrets.Keychain):
        def __init__(self, code):
            self.code = code

        def _run(self, argv, input=None):
            return subprocess.CompletedProcess(argv, self.code, "", "")

    with pytest.raises(secrets.KeychainLocked, match="exit 36"):
        Exits(36).get("mseo.fx.google_oauth", "fx")
    with pytest.raises(secrets.KeychainLocked):
        Exits(36).exists("mseo.fx.google_oauth", "fx")
    assert Exits(44).exists("mseo.fx.google_oauth", "fx") is False
    with pytest.raises(secrets.CredentialError) as other:
        Exits(51).get("mseo.fx.google_oauth", "fx")
    assert not isinstance(other.value, secrets.KeychainLocked)


def test_the_probe_reads_the_google_item_through_its_own_method_and_says_why_when_locked():
    kc = LockedAtStart()
    assert "locked" in secrets.locked_reason_of(kc, "fx")
    assert kc.calls == [("probe_read", "mseo.fx.google_oauth", "fx")]  # never `get`: the value stays in probe_read
    assert secrets.locked_reason_of(FakeKeychain(), "fx") is None


def test_the_probe_reads_the_secret_with_w_and_a_short_timeout():
    """An attribute-only lookup answers while a file-based login Keychain is locked; only reading the secret meets
    the lock (36) or its unlock prompt (a timeout)."""
    kc = Answers(0)
    assert secrets.locked_reason_of(kc, "fx") is None
    ((argv, timeout),) = kc.argvs
    assert argv == [secrets.SECURITY, "find-generic-password", "-s", "mseo.fx.google_oauth", "-a", "fx", "-w"]
    assert timeout == secrets.PROBE_TIMEOUT <= 10


def test_exit_36_is_locked_and_44_and_0_are_not():
    assert "exit 36" in secrets.locked_reason_of(Answers(36), "fx")
    assert secrets.locked_reason_of(Answers(44), "fx") is None  # no Google item: not a lock
    assert secrets.locked_reason_of(Answers(0), "fx") is None
    assert secrets.locked_reason_of(Answers(51), "fx") is None  # left to the step that reads the credential


def test_a_probe_that_times_out_is_locked_and_says_so():
    """`_run` answers a timeout with KeychainTimeout; the probe calls that locked."""
    why = secrets.locked_reason_of(Answers(raise_=secrets.KeychainTimeout("security did not answer")), "fx")
    assert why == (f"the Keychain did not answer within {secrets.PROBE_TIMEOUT} s: locked or waiting for an unlock "
                   "prompt")


def test_a_timeout_below_the_seam_is_locked_and_drops_what_security_printed(monkeypatch):
    """subprocess.run itself times out (an unlock dialog nobody answers); its partial output never travels on."""
    import subprocess

    seen = []

    def slow(argv, **kw):
        seen.append((argv, kw["timeout"]))
        raise subprocess.TimeoutExpired(argv, kw["timeout"], output=PROBE_SECRET)

    monkeypatch.setattr(secrets.subprocess, "run", slow)
    with pytest.raises(secrets.KeychainLocked) as exc:
        secrets.Keychain().probe_read("mseo.fx.google_oauth", "fx")
    import traceback

    assert "did not answer within" in str(exc.value)
    assert PROBE_SECRET not in "".join(traceback.format_exception(exc.value))  # a logged traceback shows no output
    assert "-w" in seen[0][0] and seen[0][1] == secrets.PROBE_TIMEOUT
    assert "did not answer within" in secrets.locked_reason_of(secrets.Keychain(), "fx")


def test_a_timeout_of_an_ordinary_read_is_still_a_plain_credential_error(monkeypatch):
    import subprocess

    def slow(argv, **kw):
        raise subprocess.TimeoutExpired(argv, kw["timeout"])

    monkeypatch.setattr(secrets.subprocess, "run", slow)
    with pytest.raises(secrets.CredentialError) as exc:
        secrets.Keychain().get("mseo.fx.google_oauth", "fx")
    assert not isinstance(exc.value, secrets.KeychainLocked)


@pytest.mark.parametrize("code", [0, 36])
def test_the_secret_the_probe_reads_is_never_returned_written_or_logged(ws, code, capsys):
    from mseo import workspace
    from mseo.runner import monthly

    kc = Answers(code)
    probed = workspace.open("fx", keychain=kc)
    out = monthly.keychain_locked(probed, month=MONTH, now=DELIVERY_AT, notify=Notices())
    assert (out is None) == (code == 0)
    assert "-w" in kc.argvs[-1][0]
    assert PROBE_SECRET not in repr(out) and PROBE_SECRET not in repr(secrets.locked_reason(probed))
    for path in probed.path("data", "outcomes").glob("*.json"):
        assert PROBE_SECRET not in path.read_text()
    captured = capsys.readouterr()
    assert PROBE_SECRET not in captured.out + captured.err


def test_the_watchdog_workspace_has_no_keychain_to_probe(ws):
    from mseo import watchdog, workspace

    blind = workspace.open("fx", keychain=watchdog._NoKeychain())
    assert secrets.locked_reason(blind) is None


def test_a_locked_keychain_stops_the_weekly_job_before_anything_is_pulled(ws):
    from mseo import workspace

    locked = workspace.open("fx", keychain=LockedAtStart())
    p, alerts, notices = Pulls(locked), Alerts(), Notices()
    seal_checked = []
    out = _job(locked, p, alert=alerts, notify=notices,
               seal_check=lambda ws, scope: seal_checked.append(scope) or [])
    assert out["sources"] == {classes.JOB_KEY: "keychain_locked"} and out["status"] == "refused"
    assert p.calls == [] and seal_checked == [] and out["run_ids"] == []
    assert alerts.seen == []  # the SMTP password is in the locked Keychain too: no email is tried
    (title, text), = notices.seen
    assert "fx" in title + text and "keychain_locked" in text
    assert weekly_exit(out) == EXIT_COULD_NOT_RUN
    saved = outcome.load(locked.path("data", "outcomes", f"{out['job_id']}.json"))
    assert saved["sources"] == {classes.JOB_KEY: "keychain_locked"}


def test_the_notification_names_the_slug_and_class_only(ws):
    from mseo import notify

    title, text = notify.locked_notice("fx", "weekly")
    assert (title + text).count("fx") >= 1 and "keychain_locked" in text
    assert not any(ch.isdigit() for ch in title + text)  # no figures, ids or dates
    for value in (ws.config["business"]["name"], ws.config["identity"]["email"], ws.config["business"]["site"]):
        assert str(value) not in title + text


def test_a_notification_that_fails_is_recorded_and_the_exit_stays_could_not_run(ws):
    from mseo import workspace

    locked = workspace.open("fx", keychain=LockedAtStart())
    out = _job(locked, Pulls(locked), notify=Notices("notification not posted: OSError: no osascript"))
    assert "notification not posted" in out["error"] and weekly_exit(out) == EXIT_COULD_NOT_RUN


def test_the_notifier_runs_osascript_with_a_list_argv_and_never_raises():
    from mseo import notify

    seen = []

    def run(argv, **kw):
        import subprocess

        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    assert notify.post('mseo: fx', 'say "hi" \\ there', run=run) is None
    (argv,) = seen
    assert argv[:2] == [notify.OSASCRIPT, "-e"] and argv[2].startswith("display notification ")
    assert '\\"hi\\"' in argv[2] and "\\\\ there" in argv[2]

    def boom(argv, **kw):
        raise OSError("no osascript")

    assert notify.post("t", "x", run=boom).startswith("notification not posted: OSError")


def test_tests_never_reach_the_real_osascript():
    from mseo import notify

    assert notify.post("t", "x").startswith("notification not posted")  # conftest refuses the real runner


def test_a_locked_keychain_stops_the_monthly_job_before_any_draft_or_pull(ws, monkeypatch):
    from mseo import cli, notify
    from mseo.runner import monthly

    notices = Notices()
    monkeypatch.setattr(notify, "post", notices)
    monkeypatch.setenv("MSEO_NOW", DELIVERY_AT.isoformat())
    ran = []
    monkeypatch.setattr(monthly, "run_monthly", lambda ws, **kw: ran.append("draft"))
    monkeypatch.setattr(monthly, "run_delivery", lambda ws, **kw: ran.append("delivery"))
    code = cli.main(["run", "monthly", "--workspace", "fx", "--month", MONTH], keychain=LockedAtStart())
    assert code == EXIT_COULD_NOT_RUN and ran == []
    (path,) = ws.path("data", "outcomes").glob("*-monthly-*.json")
    out = outcome.load(path)
    assert out["sources"] == {classes.JOB_KEY: "keychain_locked"} and out["status"] == "failed"
    assert out["month"] == MONTH and len(notices.seen) == 1
    assert not monthly.already_written(ws, MONTH)  # the next firing, once unlocked, still drafts


def test_the_watchdog_emails_a_keychain_locked_outcome_once_it_can(ws):
    """The job could not email (the SMTP password is in the locked Keychain), so nothing marked it sent: the next
    watchdog pass, run with the Keychain unlocked, finds it and alerts."""
    from mseo import watchdog, workspace

    locked = workspace.open("fx", keychain=LockedAtStart())
    out = _job(locked, Pulls(locked), notify=Notices())
    blind = workspace.open("fx", keychain=watchdog._NoKeychain())
    found = [f for f in watchdog.scan_workspace(blind, NOW, scheduled=False) if f["alert"]]
    assert [f["condition"] for f in found] == ["refused"] and out["job_id"] in found[0]["detail"]
    assert "keychain" in found[0]["detail"].lower()
    lines = watchdog._source_lines(blind, out)
    assert any(x.startswith("job: keychain_locked.") and "Unlock" in x for x in lines)


# ---------------------------------------------------------------- a locked monthly firing with nothing to do

def _monthly_outcome(ws, when: dt.datetime, *, status: str, locked: bool = False) -> dict:
    out = outcome.build(job_id=outcome.new_job_id(kind="monthly", now=when), workspace=ws.slug, status=status,
                        scheduled_for=None, started=when, finished=when, run_ids=[], identity_check={},
                        identity_shared=False, usage=None, month=MONTH, todo=0 if status == "ok" else None,
                        error="the login Keychain is locked: exit 36" if locked else None,
                        sources={classes.JOB_KEY: "keychain_locked"} if locked else None)
    outcome.write(ws.path("data", "outcomes"), out)
    return out


def _fire_monthly(ws, monkeypatch, when: dt.datetime, keychain) -> int:
    from mseo import cli, notify

    monkeypatch.setattr(notify, "post", Notices())
    monkeypatch.setenv("MSEO_NOW", when.isoformat())
    return cli.main(["run", "monthly", "--workspace", "fx", "--month", MONTH], keychain=keychain)


def _monthly_alerts(ws, when: dt.datetime) -> list[str]:
    from mseo import watchdog, workspace

    blind = workspace.open("fx", keychain=watchdog._NoKeychain())
    return [f["condition"] for f in watchdog.scan_workspace(blind, when, scheduled=False)
            if f["alert"] and f["condition"].startswith("monthly_")]


def test_a_monthly_firing_with_nothing_to_do_does_not_probe_the_keychain(ws, monkeypatch):
    """The draft is written and the workspace has no recipients: the firing has no work, so a locked Keychain is not
    its failure. Nothing is written and it exits 0."""
    _monthly_outcome(ws, DELIVERY_AT - dt.timedelta(days=2), status="ok")
    kc = LockedAtStart()
    assert _fire_monthly(ws, monkeypatch, DELIVERY_AT, kc) == EXIT_OK
    assert ("probe_read", "mseo.fx.google_oauth", "fx") not in kc.calls
    (only,) = ws.path("data", "outcomes").glob("*-monthly-*.json")
    assert outcome.load(only)["status"] == "ok"


def test_a_monthly_firing_whose_delivery_has_work_still_probes(ws, monkeypatch):
    from mseo.delivery import recipients

    monkeypatch.setattr(recipients, "of", lambda ws: ["owner@example.test"])
    _monthly_outcome(ws, DELIVERY_AT - dt.timedelta(days=2), status="ok")
    assert _fire_monthly(ws, monkeypatch, DELIVERY_AT, LockedAtStart()) == EXIT_COULD_NOT_RUN
    locked = [outcome.load(p) for p in ws.path("data", "outcomes").glob("*-monthly-*.json")]
    assert [o["sources"] for o in locked if o["status"] == "failed"] == [{classes.JOB_KEY: "keychain_locked"}]


def test_a_locked_firing_after_the_draft_is_not_alerted_for_a_month(ws, monkeypatch):
    """The reviewer's probe: an ok draft, then a locked firing, then the Keychain is unlocked and a later firing has
    nothing to write. Five days on the watchdog no longer reports monthly_failed."""
    _monthly_outcome(ws, DELIVERY_AT - dt.timedelta(days=2), status="ok")
    _monthly_outcome(ws, DELIVERY_AT, status="failed", locked=True)  # as written before a firing skipped the probe
    assert _fire_monthly(ws, monkeypatch, DELIVERY_AT + dt.timedelta(days=1), FakeKeychain()) == EXIT_OK
    assert _monthly_alerts(ws, DELIVERY_AT + dt.timedelta(days=6)) == []


def test_a_locked_firing_before_the_draft_is_alerted_until_the_keychain_is_known_readable(ws):
    _monthly_outcome(ws, DELIVERY_AT, status="failed", locked=True)
    assert _monthly_alerts(ws, DELIVERY_AT + dt.timedelta(days=1)) == ["monthly_failed"]
    weekly = outcome.build(job_id=outcome.new_job_id(now=DELIVERY_AT + dt.timedelta(days=2)), workspace="fx",
                           status="ok", scheduled_for=None, started=DELIVERY_AT + dt.timedelta(days=2),
                           finished=DELIVERY_AT + dt.timedelta(days=2), run_ids=[], identity_check={},
                           identity_shared=False, usage=None, error=None)
    outcome.write(ws.path("data", "outcomes"), weekly)  # a later job read the Keychain: later firings run as usual
    assert _monthly_alerts(ws, DELIVERY_AT + dt.timedelta(days=3)) == []
