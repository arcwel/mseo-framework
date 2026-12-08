"""The correction send (docs/designs/report-delivery.md, "Correction send"): a month already sent can be sent again
only through `report approve --correction --reason TEXT`, which a person approves at the terminal. The customer sees
"Corrected: " in the subject and one line under the period line naming the day of the send it replaces; the reason
stays in the operator's records. sent.json keeps every earlier delivered send in `history`.
"""

from __future__ import annotations

import datetime as dt
import json
from zoneinfo import ZoneInfo

from tests.conftest import FX

from tests.test_report_delivery_acceptance import (MONTH, SUBJECT, after_test_send, approval, approve,
                                                   delivery_outcomes, ready, send)

REASON = "Lead figures were double counted by the ads tracking"


def sent_json(env) -> dict:
    return json.loads((env.report_dir / "sent.json").read_text())


def first_send(env) -> str:
    assert approve()[0] == 0
    after_test_send(env)
    code, out = send()
    assert code == 0, out
    (msg,) = env.smtp.sent
    env.smtp.sent.clear()
    return str(msg["Message-ID"])


def correct(*more: str) -> tuple[int, str]:
    return approve("--correction", "--reason", REASON, *more)


def test_a_correction_needs_a_reason(root, tmp_path, monkeypatch):
    env = ready(root, tmp_path, monkeypatch)
    first_send(env)
    code, out = approve("--correction")
    assert code == 3 and "--reason" in out
    code, out = approve("--correction", "--reason", "   ")
    assert code == 3 and "--reason" in out
    code, out = approve("--correction", "--reason", "x" * 301)
    assert code == 3 and "300" in out
    code, out = approve("--correction", "--reason", "fixed\x1b[31m figures")
    assert code == 3 and "control" in out


def test_a_correction_of_a_month_never_sent_is_refused(root, tmp_path, monkeypatch):
    env = ready(root, tmp_path, monkeypatch)
    code, out = correct()
    assert code == 1 and "nothing was sent" in out
    assert not (env.report_dir / "approval.json").exists()


def test_a_reason_without_correction_is_refused(root, tmp_path, monkeypatch):
    ready(root, tmp_path, monkeypatch)
    code, out = approve("--reason", REASON)
    assert code == 3 and "--correction" in out


def test_a_plain_approve_of_a_sent_month_points_at_the_correction(root, tmp_path, monkeypatch):
    env = ready(root, tmp_path, monkeypatch)
    first_send(env)
    code, out = approve()
    assert code == 2 and "already sent" in out and "--correction --reason" in out


def test_a_correction_is_approved_sent_and_marked_to_the_customer(root, tmp_path, monkeypatch):
    env = ready(root, tmp_path, monkeypatch)
    first_id = first_send(env)
    at = dt.datetime.fromisoformat(sent_json(env)["sent_at"].replace("Z", "+00:00"))
    sent_day = at.astimezone(ZoneInfo(FX["timezone"])).date()
    code, out = correct()
    assert code == 0, out
    assert "Correction of the report sent on" in out and REASON in out
    rec = approval(env)
    assert rec["correction"]["reason"] == REASON
    assert rec["correction"]["replaces_message_id"] == first_id
    assert rec["subject"] == "Corrected: " + SUBJECT
    after_test_send(env)
    code, out = send()
    assert code == 0, out
    (msg,) = env.smtp.sent
    assert msg["Subject"] == "Corrected: " + SUBJECT
    text = msg.get_body(("plain",)).get_content()
    html = msg.get_body(("html",)).get_content()
    line = f"This corrects the report we sent on {sent_day.day} {sent_day.strftime('%B')} {sent_day.year}."
    assert line in text and line in html
    assert REASON not in text and REASON not in html
    sent = sent_json(env)
    assert sent["state"] == "sent" and sent["message_id"] == msg["Message-ID"]
    assert sent["correction"] == {"reason": REASON, "replaces_message_id": first_id}
    assert [h["message_id"] for h in sent["history"]] == [first_id]
    last = delivery_outcomes(env)[-1]["delivery"]
    assert last["status"] == "sent" and last["corrects"] == first_id


def test_a_sent_correction_is_not_sent_twice(root, tmp_path, monkeypatch):
    env = ready(root, tmp_path, monkeypatch)
    first_send(env)
    assert correct()[0] == 0
    after_test_send(env)
    assert send()[0] == 0
    made = env.smtp.created
    code, out = send()
    assert code == 2 and "already sent" in out
    assert env.smtp.created == made


def test_a_second_correction_replaces_the_first_correction(root, tmp_path, monkeypatch):
    env = ready(root, tmp_path, monkeypatch)
    first_id = first_send(env)
    assert correct()[0] == 0
    after_test_send(env)
    assert send()[0] == 0
    second_id = str(env.smtp.sent[-1]["Message-ID"])
    code, out = approve("--correction", "--reason", "The plan section named the wrong page")
    assert code == 0, out
    assert approval(env)["correction"]["replaces_message_id"] == second_id
    after_test_send(env)
    assert send()[0] == 0
    assert [h["message_id"] for h in sent_json(env)["history"]] == [first_id, second_id]


def test_a_failed_correction_keeps_the_month_sent_and_can_be_sent_again(root, tmp_path, monkeypatch):
    env = ready(root, tmp_path, monkeypatch)
    from mseo import watchdog

    first_id = first_send(env)
    assert correct()[0] == 0
    after_test_send(env)
    env.smtp.fail = watchdog.MailNotSent("login refused")
    assert send()[0] == 3
    sent = sent_json(env)
    assert sent["state"] == "failed" and [h["message_id"] for h in sent["history"]] == [first_id]
    code, out = approve()
    assert code == 2 and "already sent" in out  # a plain approval cannot slip in after a failed correction
    env.smtp.fail = None
    code, out = send()
    assert code == 0, out
    assert [h["message_id"] for h in sent_json(env)["history"]] == [first_id]


def test_a_correction_approved_before_another_send_is_refused(root, tmp_path, monkeypatch):
    """The approval names the send it replaces; when sent.json says another message went since, it is stale."""
    env = ready(root, tmp_path, monkeypatch)
    first_send(env)
    assert correct()[0] == 0
    after_test_send(env)
    path = env.report_dir / "sent.json"
    sent = sent_json(env)
    sent["message_id"] = "<other@example.com>"
    path.write_text(json.dumps(sent))
    code, out = send()
    assert code == 1 and "approve" in out and "--correction" in out
    assert env.smtp.sent == []


def test_status_names_the_correction(root, tmp_path, monkeypatch):
    env = ready(root, tmp_path, monkeypatch)
    from tests.test_report_delivery_acceptance import mseo

    first_send(env)
    assert correct()[0] == 0
    after_test_send(env)
    assert send()[0] == 0
    code, out = mseo(["report", "status", "--workspace", "fx", "--month", MONTH])
    assert code == 0, out
    assert "correction of the send on" in out


def test_a_correction_needs_a_test_send_of_its_own(root, tmp_path, monkeypatch):
    env = ready(root, tmp_path, monkeypatch)
    first_send(env)
    assert correct()[0] == 0
    made = env.smtp.created
    code, out = send()
    assert code == 1 and "--to-operator" in out
    assert env.smtp.created == made
    after_test_send(env)
    code, out = send()
    assert code == 0, out
    assert env.smtp.sent[-1]["Subject"] == "Corrected: " + SUBJECT


def test_after_a_failed_correction_the_month_still_counts_as_sent(root, tmp_path, monkeypatch):
    """The watchdog does not call the month late and the monthly job does not call it not_sent: the customer has the
    earlier send."""
    env = ready(root, tmp_path, monkeypatch)
    from mseo import watchdog, workspace
    from mseo.delivery import monthly
    from tests.fakes import FakeKeychain

    first_send(env)
    assert correct()[0] == 0
    after_test_send(env)
    env.smtp.fail = watchdog.MailNotSent("login refused")
    assert send()[0] == 3
    ws = workspace.open("fx", keychain=FakeKeychain())
    now = dt.datetime.now(dt.timezone.utc)
    assert monthly.latest_state(ws, MONTH, now) == "sent"
    from mseo.report import month_period

    late = dt.datetime.combine(month_period(MONTH)[1] + dt.timedelta(days=15), dt.time(18), tzinfo=dt.timezone.utc)
    assert watchdog._delivery_findings(ws, late, []) == []
