"""`mseo report send`: one email to the sealed recipients with exactly the approved bytes (design section 9).

Every bound value is re-checked at send; the sent record outside the workspace is written as `sending` before the SMTP
call and refuses a second send; an unclear SMTP result is `unknown` and blocks a plain resend. The PDF attached is the
approved file, never made again.
"""

from __future__ import annotations

import datetime as dt
import email.utils
from dataclasses import dataclass, field
from email.message import EmailMessage

from mseo import private_files, report, watchdog
from mseo.delivery import approval, gate, store
from mseo.delivery.config import EMAIL
from mseo.run import outcome
from mseo.run.record import utc
from mseo.runner import lock

MAX_MESSAGE_BYTES = 5 * 1024 * 1024
EXIT_OK, EXIT_FAIL, EXIT_EXISTS, EXIT_COULD_NOT_RUN = 0, 1, 2, 3
Refused = approval.Refused


@dataclass
class Result:
    code: int
    lines: list[str] = field(default_factory=list)


@dataclass
class Approved:
    """The approval record with the stored copies that passed every re-check."""

    record: dict
    text: bytes
    html: bytes
    pdf: bytes

    @property
    def t12(self) -> str:
        return self.record["text_sha256"][:12]


def command_line(ws, month: str, *flags: str) -> str:
    return " ".join(["mseo report send --workspace", ws.slug, "--month", month, *flags])


# ---------------------------------------------------------------- the approval and its copies

def read_approval(ws, month: str, now: dt.datetime) -> dict:
    try:
        record = store.load_approval(ws, month)
    except store.StoreError as exc:
        raise Refused(EXIT_COULD_NOT_RUN, str(exc)) from None
    if record is None:
        raise Refused(EXIT_FAIL, f"no approval: run `mseo report approve --workspace {ws.slug} --month {month} --by "
                                 "NAME`")
    if not approval.live(record, now):
        raise Refused(EXIT_FAIL, f"the approval expired on {record.get('expires_at')}: run `mseo report approve "
                                 f"--workspace {ws.slug} --month {month} --by NAME` again")
    return record


def read_copies(ws, month: str, record: dict) -> Approved:
    folder, t12 = store.report_dir(ws, month), str(record.get("text_sha256", ""))[:12]
    got = {}
    for ext, field_name in (("txt", "text_sha256"), ("html", "html_sha256"), ("pdf", "pdf_sha256")):
        try:
            data = store.read_bytes(folder / f"{t12}.{ext}")
        except FileNotFoundError:
            raise Refused(EXIT_FAIL, f"the approved {ext} copy is missing; run `mseo report approve --workspace "
                                     f"{ws.slug} --month {month} --by NAME` again") from None
        except store.StoreError as exc:
            raise Refused(EXIT_COULD_NOT_RUN, str(exc)) from None
        if approval.sha(data) != record.get(field_name):
            raise Refused(EXIT_FAIL, f"the approved {ext} copy changed after approval ({field_name} differs); run "
                                     f"`mseo report approve --workspace {ws.slug} --month {month} --by NAME` again")
        got[ext] = data
    return Approved(record, got["txt"], got["html"], got["pdf"])


def recheck(ws, month: str, record: dict) -> None:
    """Section 9 step 3: each bound value as it is now; the first that differs is a refusal naming it and the fix."""
    again = f"run `mseo report approve --workspace {ws.slug} --month {month} --by NAME` again"
    seal_sha = approval.check_seal(ws, code=EXIT_FAIL)
    if seal_sha != record.get("seal_security_sha256"):
        raise Refused(EXIT_FAIL, f"the seal's security fields changed after approval (seal_security_sha256); {again}")
    found = approval.recipients_or_refuse(ws)
    if found != record.get("recipients"):
        raise Refused(EXIT_FAIL, f"the sealed recipients changed after approval (recipients); {again}")
    cfg, from_address, _ = approval.settings()
    for name, now_value, bound in (("agency_name", cfg.agency_name, record.get("from_name")),
                                   ("reply_to", cfg.reply_to, record.get("reply_to")),
                                   ("alerts from address", from_address, record.get("from_address"))):
        if now_value != bound:
            raise Refused(EXIT_FAIL, f"{name} changed after approval (the Reply-To, From name and From address are "
                                     f"bound); {again}")
    expected = (approval.CORRECTED if record.get("correction") else "") + approval.subject_of(ws, month)
    if expected != record.get("subject"):
        raise Refused(EXIT_FAIL, f"the business name changed after approval (subject); {again}")


def gate_stored_text(ws, approved: Approved) -> None:
    bad = [p.text() for p in gate.text_problems(ws, approved.text.decode("utf-8"))]
    if bad:
        raise Refused(EXIT_FAIL, *bad, "the approved text fails the customer-text gate")


# ---------------------------------------------------------------- the message

def attachment_name(ws, month: str) -> str:
    return report.SAFE_NAME.sub("-", report.one_line(ws.config["business"]["name"])) + f"-{month}-report.pdf"


def compose(ws, month: str, approved: Approved, *, to: list[str], subject: str, now: dt.datetime) -> EmailMessage:
    rec = approved.record
    if not to or not all(isinstance(a, str) and EMAIL.fullmatch(a) for a in to):
        raise Refused(EXIT_FAIL, "a recipient entry is not exactly one address; nothing was sent")
    msg = EmailMessage()
    msg["From"] = email.utils.formataddr((rec["from_name"], rec["from_address"]))
    msg["To"] = ", ".join(to)
    msg["Reply-To"] = rec["reply_to"]
    msg["Subject"] = subject
    msg["Date"] = email.utils.format_datetime(now)
    msg["Message-ID"] = email.utils.make_msgid(domain=rec["from_address"].rsplit("@", 1)[-1])
    msg.set_content(approved.text.decode("utf-8"))
    msg.add_alternative(approved.html.decode("utf-8"), subtype="html")
    msg.add_attachment(approved.pdf, maintype="application", subtype="pdf", filename=attachment_name(ws, month))
    if len(msg.as_bytes()) > MAX_MESSAGE_BYTES:
        raise Refused(EXIT_COULD_NOT_RUN, f"the email is over {MAX_MESSAGE_BYTES // (1024 * 1024)} MB; nothing was sent")
    return msg


# ---------------------------------------------------------------- records

def write_outcome(ws, month: str, *, status: str, when: dt.datetime, as_of: str | None, why: str | None,
                  count: int, t12: str, message_id: str | None, test: bool = False,
                  corrects: str | None = None) -> str | None:
    """The delivery outcome of a send. None when written, else a warning (sent.json stays the authoritative record).
    A test send's outcome carries `delivery.test: true`, so nothing reads it as the customer send's result."""
    folder = ws.path("data", "outcomes")
    try:
        names = [p.stem for p in folder.glob("*-delivery-*.json")] if folder.is_dir() else []
        job_id = outcome.next_delivery_job_id(names, now=when)
        block = delivery_block(status, when, as_of, why, count, t12, message_id)
        if corrects:
            block["corrects"] = corrects[:200]
        out = outcome.build(job_id=job_id, workspace=ws.slug, status="ok" if status in ("sent", "test_sent") else "failed",
                            scheduled_for=None, started=when, finished=when, run_ids=[], identity_check={},
                            identity_shared=False, usage=None, error=None if status in ("sent", "test_sent") else why,
                            month=month, delivery={**block, "test": True} if test else block)
        outcome.write(folder, out, ws=ws)
    except (OSError, ValueError) as exc:
        return f"warning: the delivery outcome could not be written ({type(exc).__name__}: {exc})"
    return None


def delivery_block(status, when, as_of, why, count, t12, message_id) -> dict:
    return {"status": status, "held_for": None, "at": utc(when), "as_of": as_of,
            "why": (why[:299] + "…") if why and len(why) > 300 else why, "recipients": count, "approval": t12,
            "message_id": message_id[:200] if message_id else None}


def _sent_record(ws, month: str, approved: Approved, state: str, message_id: str, started: dt.datetime, count: int,
                 **more) -> dict:
    return {"schema_version": store.SENT_SCHEMA, "workspace": ws.slug, "month": month,
            "approval_text_sha256": approved.record["text_sha256"], "state": state, "started_at": utc(started),
            "message_id": message_id, "recipients": count, **more}


# ---------------------------------------------------------------- the send

def real_send_allowed(ws, month: str, resend_unknown: bool, record: dict | None = None) -> None:
    """Section 9 step 4: a real send needs a test send, and the sent record must not say sending or unknown. A first
    send needs a month nothing reached yet; a correction needs the month's last delivered send to be the one it
    names."""
    try:
        tests = store.load_tests(ws)
        sent = store.load_sent(ws, month)
    except store.StoreError as exc:
        raise Refused(EXIT_COULD_NOT_RUN, str(exc)) from None
    if not tests:
        raise Refused(EXIT_FAIL, "send a test to the operator first: `" + command_line(ws, month, "--to-operator") + "`")
    if sent and sent.get("state") in ("sending", "unknown") and not resend_unknown:
        raise Refused(EXIT_EXISTS, approval.already_sent_line(sent))
    delivered = store.last_delivered(sent)
    correction = (record or {}).get("correction")
    if not correction:
        if delivered:
            raise Refused(EXIT_EXISTS, approval.already_sent_line(delivered))
        return
    replaces = correction.get("replaces_message_id")
    t12 = str(record.get("text_sha256", ""))[:12]
    if not any(t.get("month") == month and t.get("approval") == t12 for t in tests if isinstance(t, dict)):
        raise Refused(EXIT_FAIL, "send a test of the corrected report to the operator first: `"
                      + command_line(ws, month, "--to-operator") + "`")
    if delivered and delivered.get("message_id") == replaces:
        return
    if delivered and (delivered.get("correction") or {}).get("replaces_message_id") == replaces:
        raise Refused(EXIT_EXISTS, approval.already_sent_line(delivered))
    raise Refused(EXIT_FAIL, "the report was sent again after this correction was approved; run `mseo report approve "
                             f"--workspace {ws.slug} --month {month} --by NAME --correction --reason TEXT` again")


def send(ws, month: str, *, to_operator: bool = False, dry_run: bool = False, resend_unknown: bool = False,
         stdin=None, stdout=None, now: dt.datetime | None = None) -> Result:
    """The whole of `report send`. A refusal is a Result with its exit code and lines."""
    now = now or dt.datetime.now(dt.timezone.utc)
    try:
        return _send(ws, month, to_operator=to_operator, dry_run=dry_run, resend_unknown=resend_unknown, stdin=stdin,
                     stdout=stdout, now=now)
    except Refused as exc:
        return Result(exc.code, exc.lines)
    except store.StoreError as exc:
        return Result(EXIT_COULD_NOT_RUN, [str(exc)])


def _send(ws, month, *, to_operator, dry_run, resend_unknown, stdin, stdout, now) -> Result:
    if not dry_run:
        approval.terminal_or_refuse(stdin, stdout, "report send")
    record = read_approval(ws, month, now)
    recheck(ws, month, record)
    approved = read_copies(ws, month, record)
    gate_stored_text(ws, approved)
    _, _, operator_to = approval.settings()
    subject = ("TEST: " if to_operator else "") + record["subject"]
    to = [operator_to] if to_operator else list(record["recipients"])
    if dry_run:
        return dry_run_file(ws, month, compose(ws, month, approved, to=to, subject=subject, now=now))
    if to_operator:
        return deliver(ws, month, approved, compose(ws, month, approved, to=to, subject=subject, now=now), now, test=True)
    real_send_allowed(ws, month, resend_unknown, record)
    with lock.report_send_lock(ws.slug) as held:
        if not held:
            return Result(EXIT_COULD_NOT_RUN, [f"another send of {ws.slug} is running"])
        real_send_allowed(ws, month, resend_unknown, record)  # again, under the lock: two sends cannot both reach SMTP
        return deliver(ws, month, approved, compose(ws, month, approved, to=to, subject=subject, now=now), now, test=False)


def dry_run_file(ws, month: str, msg: EmailMessage) -> Result:
    root = lock.state_dir() / "delivery"
    path = root / f"{ws.slug}-{month}.eml"
    try:
        private_files.write_private_bytes(path, bytes(msg), root, what="delivery files")
    except (OSError, private_files.PrivateFileError) as exc:
        return Result(EXIT_COULD_NOT_RUN, [f"the .eml could not be written: {exc}"])
    return Result(EXIT_OK, [f"dry run: the message was written to {path}; nothing was sent"])


def kept_fields(ws, month: str, record: dict) -> dict:
    """What every sent.json write of this send carries over: `history` (each earlier delivered send, oldest first) and,
    for a correction, its reason and the send it replaces. {} for a first send, so its record keeps the old shape."""
    try:
        cur = store.load_sent(ws, month)
    except store.StoreError as exc:
        raise Refused(EXIT_COULD_NOT_RUN, str(exc)) from None
    history = list((cur or {}).get("history") or [])
    if cur and cur.get("state") == "sent":
        history.append({k: v for k, v in cur.items() if k != "history"})
    more: dict = {"history": history} if history else {}
    correction = record.get("correction")
    if correction:
        more["correction"] = {"reason": correction.get("reason"),
                              "replaces_message_id": correction.get("replaces_message_id")}
    return more


def deliver(ws, month: str, approved: Approved, msg: EmailMessage, now: dt.datetime, *, test: bool) -> Result:
    """Steps 8 to 11: the sender, `sending` on disk, the SMTP call, the records."""
    rec, folder = approved.record, store.report_dir(ws, month)
    try:
        kept = {} if test else kept_fields(ws, month, rec)
    except Refused as exc:
        return Result(exc.code, exc.lines)
    count = len(rec["recipients"]) if not test else 1
    message_id = str(msg["Message-ID"])
    try:
        sender = watchdog.smtp_sender(keychain=ws.keychain)
    except watchdog.AlertsNotConfigured as exc:
        return Result(EXIT_COULD_NOT_RUN, [f"the mail sender is not set up: {exc}"])
    if not test:
        try:
            store.write_json(folder / store.SENT_FILE,
                             _sent_record(ws, month, approved, "sending", message_id, now, count, **kept))
        except (store.StoreError, OSError) as exc:
            return Result(EXIT_COULD_NOT_RUN, [f"the send record could not be written ({exc}); nothing was sent"])
    try:
        refused = sender(msg) or {}
    except watchdog.MailNotSent as exc:
        return failed(ws, month, approved, now, count, message_id, "failed", str(exc), test, kept)
    except Exception as exc:  # noqa: BLE001 - MailUncertain, and any error nobody classified: it may have gone
        return failed(ws, month, approved, now, count, message_id, "unknown", f"{type(exc).__name__}: {exc}", test, kept)
    return succeeded(ws, month, approved, msg, now, count, message_id, sorted(refused), test, kept)


def _corrects(approved: Approved) -> str | None:
    return (approved.record.get("correction") or {}).get("replaces_message_id")


def failed(ws, month, approved, now, count, message_id, state: str, error: str, test: bool, kept: dict) -> Result:
    why = f"{'test ' if test else ''}send {'was not accepted' if state == 'failed' else 'ended unclear'}: {error}"
    if not test:
        store.write_json(store.report_dir(ws, month) / store.SENT_FILE,
                         _sent_record(ws, month, approved, state, message_id, now, count, error=error[:300], **kept))
    warn = write_outcome(ws, month, status="not_sent" if state == "failed" else "unknown", when=now,
                         as_of=approved.record.get("as_of"), why=why, count=count, t12=approved.t12,
                         message_id=message_id, test=test, corrects=None if test else _corrects(approved))
    lines = [why]
    if state == "unknown" and not test:
        lines.append(f"check the Sent folder of {approved.record['from_address']}; if the message is not there, run "
                     f"`{command_line(ws, month, '--resend-unknown')}`")
    elif state == "unknown":
        lines.append("check the Sent folder of the alerts account before sending a test again")
    return Result(EXIT_COULD_NOT_RUN, lines + ([warn] if warn else []))


def succeeded(ws, month, approved, msg, now, count, message_id, refused: list[str], test: bool, kept: dict) -> Result:
    t12, rec = approved.t12, approved.record
    if test:
        store.add_test(ws, {"month": month, "at": utc(now), "message_id": message_id, "approval": t12})
        status, line = "test_sent", f"test sent to {msg['To']}; the approval is not used up"
    else:
        accepted = [a for a in rec["recipients"] if a not in refused]
        store.write_json(store.report_dir(ws, month) / store.SENT_FILE,
                         _sent_record(ws, month, approved, "sent", message_id, now, count, sent_at=utc(now),
                                      accepted=accepted, refused=refused, **kept))
        status, line = "sent", f"sent to {len(accepted)} recipient(s)"
        if refused:
            line += f"; the server refused {len(refused)}: {', '.join(refused)}"
    warn = write_outcome(ws, month, status=status, when=now, as_of=rec.get("as_of"),
                         why=f"refused: {', '.join(refused)}" if refused else None, count=count, t12=t12,
                         message_id=message_id, test=test, corrects=None if test else _corrects(approved))
    return Result(EXIT_OK, [line] + ([warn] if warn else []))
