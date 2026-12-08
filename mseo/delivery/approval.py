"""`mseo report approve`: what the customer will get, shown to the operator, then bound by hash (design section 8).

The operator types the workspace slug at a terminal. The approval records the hashes of the approved text, HTML and
PDF, the subject, the From name and address, the Reply-To, the recipients and the seal's security hash; `send` re-checks
every bound value and sends exactly those bytes. Everything is written outside the workspaces root.
"""

from __future__ import annotations

import datetime as dt
import hashlib
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

from mseo import report, seal, watchdog, workspace
from mseo.delivery import config, customer, draft, gate, recipients, render, store
from mseo.delivery import month as month_mod
from mseo.run import record as run_record

SCHEMA = store.APPROVAL_SCHEMA
VALID_DAYS = 7
MAX_AS_OF_AGE = 7
BOUND = ("workspace", "month", "text_sha256", "html_sha256", "pdf_sha256", "subject", "from_name", "from_address",
         "reply_to", "recipients", "seal_security_sha256", "correction")
REASON_MAX = 300
CORRECTED = "Corrected: "
EXIT_OK, EXIT_FAIL, EXIT_EXISTS, EXIT_COULD_NOT_RUN = 0, 1, 2, 3


class Refused(Exception):
    """approve (or send) stops with `code` and `lines`."""

    def __init__(self, code: int, *lines: str):
        super().__init__(lines[0] if lines else "")
        self.code, self.lines = code, list(lines)


@dataclass
class Inputs:
    """Everything an approval binds, gathered and checked before anything is rendered."""

    cfg: config.DeliveryConfig
    from_address: str
    to: str
    recipients: list[str]
    report: customer.CustomerReport
    text: str
    subject: str
    seal_sha: str
    slots: dict
    correction: dict | None = None


@dataclass
class Result:
    code: int
    lines: list[str] = field(default_factory=list)
    record: dict | None = None


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def terminal_or_refuse(stdin, stdout, what: str) -> None:
    if not (getattr(stdin, "isatty", lambda: False)() and getattr(stdout, "isatty", lambda: False)()):
        raise Refused(EXIT_COULD_NOT_RUN, f"{what} needs a terminal on stdin and stdout: it is done by a person, never "
                                          "piped or scripted")


def current_seal_sha(ws) -> str:
    record = seal._read_record(ws) or {}
    return str(record.get("security_sha256") or "")


def check_seal(ws, *, code: int) -> str:
    """The seal's security hash; Refused(code) when the strict seal is not current."""
    problems = seal.check_seal(ws, seal.STRICT)
    if problems:
        raise Refused(code, "the seal is not current: " + "; ".join(problems),
                      f"fix it with `mseo workspace seal --workspace {ws.slug}` (add --approve after a sealed edit)")
    return current_seal_sha(ws)


def settings() -> tuple[config.DeliveryConfig, str, str]:
    """(delivery.toml, the alerts From address, the alerts To address), or Refused(3) with the line to set."""
    try:
        cfg = config.load()
    except config.DeliveryNotConfigured as exc:
        raise Refused(EXIT_COULD_NOT_RUN, str(exc)) from None
    try:
        alerts = watchdog.load_config()
    except watchdog.AlertsNotConfigured as exc:
        raise Refused(EXIT_COULD_NOT_RUN, f"alerts are not set up ({exc}); the report is sent from the alerts "
                                          "account") from None
    return cfg, str(alerts["from"]).strip(), str(alerts["to"]).strip()


def recipients_or_refuse(ws) -> list[str]:
    try:
        found = recipients.of(ws)
    except workspace.WorkspaceError as exc:
        raise Refused(EXIT_COULD_NOT_RUN, str(exc)) from None
    if not found:
        raise Refused(EXIT_COULD_NOT_RUN, f"{ws.slug} has no report recipients: set them on the setup page (Report "
                                          "delivery) or with `workspace init --set`")
    return found


def subject_of(ws, month: str) -> str:
    return f"{report.one_line(ws.config['business']['name'])}: your report for {customer.month_label(month)}"


def local_today(ws, now: dt.datetime) -> dt.date:
    return now.astimezone(ZoneInfo(ws.config["timezone"])).date()


def load_slots(ws, month: str) -> dict:
    data = draft.load_sentences(ws, month)
    return dict(data["slots"]) if data else {}


def sentence_problems(ws, rep: customer.CustomerReport, slots: dict) -> list[str]:
    """The sentence-rule problems of the slots that have a sentence (a slot with none is left to the gate: its line is
    `TODO: <slot>`)."""
    slots = customer.settled_slots(slots, rep.slot_facts)  # judge what the report prints, not a replaced sentence
    return [p for slot in customer.SLOTS if slot in slots for p in gate.sentence_problems(ws, rep, slot, slots[slot])]


def text_problems(ws, text: str) -> list[str]:
    return [p.text() for p in gate.text_problems(ws, text)]


def problems_of(ws, rep: customer.CustomerReport, slots: dict, text: str) -> list[str]:
    """Every sentence-rule and customer-text-gate problem, one line each."""
    return sentence_problems(ws, rep, slots) + text_problems(ws, text)


def build_checked(ws, month: str, today: dt.date, *, correction_line: str = "") -> tuple[customer.CustomerReport, str,
                                                                                         dict]:
    """The customer version built in memory from the month files and sentences.json (never from the preview), and its
    text. Refused(3) without a month file, Refused(1) when the pull is stale or a gate refuses it."""
    slots = load_slots(ws, month)
    try:
        rep = customer.build(ws, month, sentences=slots, today=today)
    except month_mod.MonthInvalid as exc:
        raise Refused(EXIT_COULD_NOT_RUN, str(exc)) from None
    rep.correction_line = correction_line
    age = (today - dt.date.fromisoformat(rep.as_of)).days
    if age > MAX_AS_OF_AGE:
        raise Refused(EXIT_FAIL, f"the {month} figures were pulled on {rep.as_of}, {age} days ago; pull again with "
                                 f"`mseo report pull --workspace {ws.slug} --month {month}`")
    text = render.text(rep)
    bad = problems_of(ws, rep, slots, text)
    if bad:
        raise Refused(EXIT_FAIL, *bad, f"{len(bad)} problem(s); nothing was approved")
    return rep, text, slots


def sent_day(ws, sent: dict) -> dt.date | None:
    """The day, in the workspace's zone, a delivered send went (None when its record has no readable time)."""
    try:
        at = dt.datetime.fromisoformat(str(sent.get("sent_at") or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return at.astimezone(ZoneInfo(ws.config["timezone"])).date()


def correction_line(ws, delivered: dict) -> str:
    day = sent_day(ws, delivered)
    return (f"This corrects the report we sent on {customer.day_words(day)}." if day
            else "This corrects the report we sent earlier this month.")


def correction_of(ws, month: str, sent: dict | None, reason: str | None) -> dict | None:
    """None for a first send (refused when the month was already sent); for --correction, what the new approval
    replaces (refused when nothing was sent)."""
    delivered = store.last_delivered(sent)
    if reason is None:
        if delivered:
            raise Refused(EXIT_EXISTS, already_sent_line(delivered),
                          f"to send a corrected report, run `mseo report approve --workspace {ws.slug} --month {month} "
                          "--by NAME --correction --reason TEXT`")
        return None
    if not delivered:
        raise Refused(EXIT_FAIL, f"nothing was sent for {month}, so there is nothing to correct; approve without "
                                 "--correction")
    return {"reason": reason, "replaces_message_id": delivered.get("message_id"),
            "replaces_sent_at": delivered.get("sent_at")}


def gather(ws, month: str, *, today: dt.date, missing_ok: bool = False, reason: str | None = None) -> Inputs:
    """Steps 2 to 9 of approve. A required source with no month figures refuses unless `missing_ok`: the report then
    says so in its own words. `reason` makes it a correction of the month's last delivered send."""
    seal_sha = check_seal(ws, code=EXIT_COULD_NOT_RUN)
    cfg, from_address, to = settings()
    found = recipients_or_refuse(ws)
    sent = store_sent(ws, month)
    if sent and sent.get("state") in ("sending", "unknown"):
        raise Refused(EXIT_EXISTS, already_sent_line(sent))
    correction = correction_of(ws, month, sent, reason)
    line = correction_line(ws, store.last_delivered(sent)) if correction else ""
    rep, text, slots = build_checked(ws, month, today, correction_line=line)
    if rep.missing and not missing_ok:
        raise Refused(EXIT_FAIL, *(f"{s} has no month figures for {month}; fix it and run `mseo report pull "
                                   f"--workspace {ws.slug} --month {month}`, or approve with --missing-ok to send a "
                                   "report that says so" for s in rep.missing))
    subject = (CORRECTED if correction else "") + subject_of(ws, month)
    return Inputs(cfg, from_address, to, found, rep, text, subject, seal_sha, slots, correction)


def store_sent(ws, month: str) -> dict | None:
    try:
        return store.load_sent(ws, month)
    except store.StoreError as exc:
        raise Refused(EXIT_COULD_NOT_RUN, str(exc)) from None


def already_sent_line(sent: dict) -> str:
    if sent.get("state") == "sent":
        return f"already sent on {str(sent.get('sent_at') or '')[:10]} to {sent.get('recipients')} recipient(s)"
    return (f"an earlier send of this report is {sent.get('state')}: check the Sent folder of the alerts account, then "
            "`mseo report send ... --resend-unknown` if it is not there")


def bound_values(inp: Inputs, ws, month: str, html_sha: str, pdf_sha: str | None) -> dict:
    return {"workspace": ws.slug, "month": month, "text_sha256": sha(inp.text.encode("utf-8")), "html_sha256": html_sha,
            "pdf_sha256": pdf_sha, "subject": inp.subject, "from_name": inp.cfg.agency_name,
            "from_address": inp.from_address, "reply_to": inp.cfg.reply_to, "recipients": inp.recipients,
            "seal_security_sha256": inp.seal_sha, "correction": inp.correction}


def live(record: dict | None, now: dt.datetime) -> bool:
    try:
        return bool(record) and dt.datetime.fromisoformat(str(record["expires_at"]).replace("Z", "+00:00")) > now
    except (KeyError, ValueError):
        return False


def same_binding(old: dict | None, new: dict) -> bool:
    """Every BOUND field except the PDF hash equals what this run would bind."""
    return bool(old) and all(old.get(k) == new[k] for k in BOUND if k != "pdf_sha256")


def preview_lines(ws, inp: Inputs, month: str, html: str, info: render.PdfInfo, pdf_path, html_path, old) -> list[str]:
    rep = inp.report
    lines = [f"Subject:  {inp.subject}", f"From:     {inp.cfg.agency_name} <{inp.from_address}>",
             f"Reply-To: {inp.cfg.reply_to}", *[f"To:       {r}" for r in inp.recipients],
             f"Figures:  {customer.period_words(rep.figures[0].period) if rep.figures else month}, read on {rep.as_of}"]
    if rep.missing:
        lines.append("Missing:  " + ", ".join(rep.missing) + " (the text says so)")
    if rep.used_files:
        lines.append("Also from files in the workspace (not Google figures): " + ", ".join(rep.used_files))
    if inp.correction:
        day = sent_day(ws, {"sent_at": inp.correction.get("replaces_sent_at")})
        lines.append(f"Correction of the report sent on {customer.day_words(day) if day else 'an unknown day'}; reason "
                     "(not shown to the customer): "
                     f"{inp.correction['reason']}")
    if old:
        lines.append(f"This replaces the approval of {old.get('approved_at')}")
    lines += ["", "----- the report the customer will get -----", inp.text.rstrip("\n"), "----- end of report -----", "",
              f"PDF:  {pdf_path}  ({info.pages} page(s), sha256 {info.sha256[:12]})", f"HTML: {html_path}"]
    return lines


def checked_reason(correction: bool, reason: str | None) -> str | None:
    """The correction's reason (None for a first send), or Refused(3) when the two flags do not go together."""
    if not correction:
        if reason is not None:
            raise Refused(EXIT_COULD_NOT_RUN, "--reason goes with --correction")
        return None
    text = (reason or "").strip()
    if not text:
        raise Refused(EXIT_COULD_NOT_RUN, "--correction needs --reason TEXT: why the report is sent again (kept in the "
                                          "records, never shown to the customer)")
    if len(text) > REASON_MAX or any(ord(c) < 32 or ord(c) == 127 for c in text):
        raise Refused(EXIT_COULD_NOT_RUN, f"--reason is one line of at most {REASON_MAX} characters, with no control "
                                          "characters")
    return text


def approve(ws, month: str, *, by: str, missing_ok: bool, stdin, stdout, now: dt.datetime | None = None,
            correction: bool = False, reason: str | None = None) -> Result:
    """The whole of `report approve` (steps 1 to 13; --send is the CLI's step 14). Never raises Refused: a refusal is a
    Result with its exit code and lines. `correction` (with `reason`) approves a second send of a month already
    sent."""
    now = now or dt.datetime.now(dt.timezone.utc)
    try:
        return _approve(ws, month, by=by, missing_ok=missing_ok, stdin=stdin, stdout=stdout, now=now,
                        reason=checked_reason(correction, reason))
    except Refused as exc:
        return Result(exc.code, exc.lines)
    except store.StoreError as exc:
        return Result(EXIT_COULD_NOT_RUN, [str(exc)])
    except month_mod.MonthInvalid as exc:
        return Result(EXIT_COULD_NOT_RUN, [str(exc)])
    except render.RenderError as exc:
        return Result(EXIT_COULD_NOT_RUN, [f"the PDF could not be made: {exc}"])


def _approve(ws, month: str, *, by: str, missing_ok: bool, stdin, stdout, now: dt.datetime,
             reason: str | None = None) -> Result:
    terminal_or_refuse(stdin, stdout, "report approve")
    if not by.strip():
        raise Refused(EXIT_COULD_NOT_RUN, "--by needs a name")
    inp = gather(ws, month, today=local_today(ws, now), missing_ok=missing_ok, reason=reason)
    html = render.html(inp.report)
    old = store.load_approval(ws, month)
    bound = bound_values(inp, ws, month, sha(html.encode("utf-8")), None)
    if live(old, now) and same_binding(old, bound):
        raise Refused(EXIT_EXISTS, f"already approved on {old['approved_at']} for these bytes; run `mseo report send "
                                   f"--workspace {ws.slug} --month {month}`")
    pdf_bytes, info = render.pdf(html)
    folder = store.report_dir(ws, month)
    t12 = bound["text_sha256"][:12]
    pdf_path, html_path = folder / f"{t12}.pdf", folder / f"{t12}.html"
    print("\n".join(preview_lines(ws, inp, month, html, info, pdf_path, html_path, old)), file=stdout, flush=True)
    what = "this correction" if inp.correction else "this"
    print(f"\nType the workspace slug ({ws.slug}) to approve sending {what} to {len(inp.recipients)} recipient(s): ",
          end="", file=stdout, flush=True)
    answer = (stdin.readline() or "").strip()
    if answer != ws.slug:
        raise Refused(EXIT_FAIL, "that is not the workspace slug; nothing was approved")
    store.write_bytes(folder / f"{t12}.txt", inp.text.encode("utf-8"))
    store.write_bytes(html_path, html.encode("utf-8"))
    store.write_bytes(pdf_path, pdf_bytes)
    record = {"schema_version": SCHEMA, **bound, "pdf_sha256": info.sha256, "approved_by": by.strip(),
              "approved_at": run_record.utc(now), "expires_at": run_record.utc(now + dt.timedelta(days=VALID_DAYS)),
              "as_of": inp.report.as_of, "period": {"start": inp.report.figures[0].period["start"],
                                                    "end": inp.report.figures[0].period["end"]} if inp.report.figures
              else None, "missing": list(inp.report.missing)}
    store.write_json(folder / store.APPROVAL_FILE, record)
    return Result(EXIT_OK, [f"approved by {by.strip()}; valid until {record['expires_at']}"], record)
