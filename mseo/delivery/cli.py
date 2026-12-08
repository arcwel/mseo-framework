"""The `report` leaves of report delivery: pull, draft, show, approve, send, status and evidence
(docs/designs/report-delivery.md). `mseo.report` registers the `report` group; this module adds the seven leaves to it.
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys

from mseo import fsutil, report, workspace
from mseo import secrets as secrets_mod
from mseo.delivery import approval, customer, draft, evidence, extras, render, send, store
from mseo.delivery import month as month_mod
from mseo.delivery import recipients as recipients_mod
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_EXISTS, EXIT_FAIL, EXIT_OK
from mseo.run import outcome
from mseo.runner import monthly as runner_monthly


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _today(ws) -> dt.date:
    return approval.local_today(ws, _now())


def _default_month(ws) -> str:
    return runner_monthly.default_month(ws, _now())


# ---------------------------------------------------------------- pull

def cmd_pull(args, ctx) -> int:
    ws = ctx.open(args.workspace)
    result = month_mod.pull_month(ws, args.month, now=_now())
    wanted = month_mod.required(ws)
    bad = month_mod.unusable(result.files[args.month], wanted)
    lines = list(result.lines) + [f"{args.month}: " + ("every required source is ok and complete" if not bad
                                                       else f"not usable: {', '.join(bad)}")]
    ctx.emit({"status": "ok" if not bad else "fail", "job_id": result.job_id, "month": args.month,
              "as_of": result.files[args.month]["as_of"], "not_usable": bad, "messages": lines})
    return EXIT_OK if not bad else EXIT_FAIL


# ---------------------------------------------------------------- draft and show

def cmd_draft(args, ctx) -> int:
    ws = ctx.open(args.workspace)
    try:
        result = draft.draft(ws, args.month, replace=args.replace)
    except month_mod.MonthInvalid as exc:
        ctx.emit({"status": "error", "messages": [f"error: {exc}"]})
        return EXIT_COULD_NOT_RUN
    code = {draft.OK: EXIT_OK, draft.REFUSED: EXIT_FAIL, draft.GATE_REFUSED: EXIT_FAIL,
            draft.OPERATOR_FILE: EXIT_EXISTS}.get(result.status, EXIT_COULD_NOT_RUN)
    if result.ok:
        lines = [f"written: data/reports/{args.month}.sentences.json and data/reports/{args.month}.customer.md"]
    else:
        lines = [*result.problems, f"{result.status}: " + ("the sentences were not written" if result.status in (
            draft.REFUSED, draft.AGENT_FAILED) else "see above")]
    ctx.emit({"status": result.status, "problems": result.problems, "usage": result.usage, "messages": lines})
    return code


def cmd_show(args, ctx) -> int:
    ws = ctx.open(args.workspace)
    try:
        rep = customer.build(ws, args.month, sentences=draft.load_sentences(ws, args.month), today=_today(ws))
    except month_mod.MonthInvalid as exc:
        ctx.emit({"status": "error", "messages": [f"error: {exc}"]})
        return EXIT_COULD_NOT_RUN
    text = render.text(rep)
    slots = approval.load_slots(ws, args.month)
    problems = approval.problems_of(ws, rep, slots, text)
    draft.write_preview(ws, args.month, text)
    messages = text.rstrip("\n").splitlines() + ["", f"preview written: data/reports/{args.month}.customer.md"]
    html = render.html(rep)
    if args.html:
        evidence.write_private_page(args.html, html)
        messages.append(f"html written: {args.html}")
    if args.pdf:
        try:
            data, info = render.pdf(html)
        except render.RenderError as exc:
            ctx.emit({"status": "error", "messages": [f"error: the PDF could not be made: {exc}"]})
            return EXIT_COULD_NOT_RUN
        fsutil.write_atomic(args.pdf, data, mode=0o600)
        messages.append(f"pdf written: {args.pdf} ({info.pages} page(s), sha256 {info.sha256[:12]})")
    if problems:
        messages += ["", *problems, f"{len(problems)} problem(s); this text would not be approved"]
    ctx.emit({"status": "fail" if problems else "ok", "problems": problems, "missing": rep.missing,
              "messages": messages})
    return EXIT_FAIL if problems else EXIT_OK


# ---------------------------------------------------------------- approve and send

def _print_result(ctx, status: str, lines: list[str], **more) -> None:
    ctx.emit({"status": status, **more, "messages": lines})


def cmd_approve(args, ctx) -> int:
    ws = ctx.open(args.workspace)
    result = approval.approve(ws, args.month, by=args.by, missing_ok=args.missing_ok, stdin=ctx.stdin, stdout=sys.stdout,
                              correction=args.correction, reason=args.reason)
    if result.code != EXIT_OK:
        _print_result(ctx, "refused", result.lines)
        return result.code
    _print_result(ctx, "approved", result.lines, approval=result.record)
    if not args.send:
        print(f"next: mseo report send --workspace {ws.slug} --month {args.month}")
        return EXIT_OK
    sent = send.send(ws, args.month, stdin=ctx.stdin, stdout=sys.stdout)
    _print_result(ctx, "sent" if sent.code == EXIT_OK else "not_sent", [f"approved; send: {line}" for line in sent.lines])
    return sent.code


def cmd_send(args, ctx) -> int:
    ws = ctx.open(args.workspace)
    result = send.send(ws, args.month, to_operator=args.to_operator, dry_run=args.dry_run,
                       resend_unknown=args.resend_unknown, stdin=ctx.stdin, stdout=sys.stdout)
    _print_result(ctx, "ok" if result.code == EXIT_OK else "refused", result.lines)
    return result.code


# ---------------------------------------------------------------- status and evidence

def _status_of(ws, month: str) -> dict:
    out: dict = {"workspace": ws.slug, "month": month}
    try:
        current = month_mod.load_month(ws, month)
    except month_mod.MonthInvalid as exc:
        current = None
        out["month_file"] = f"invalid: {exc}"
    if current:
        out["month_file"] = {"as_of": current["as_of"],
                             "sources": {s: ("ok" if month_mod.usable(e) else e.get("status") if e else "none")
                                         for s, e in current["sources"].items()}}
    elif "month_file" not in out:
        out["month_file"] = None
    outs = [o for o in _delivery_outcomes(ws) if o.get("month") == month]
    out["delivery"] = {k: outs[-1]["delivery"].get(k) for k in ("status", "why")} if outs else None
    try:
        record, sent, tests = store.load_approval(ws, month), store.load_sent(ws, month), store.load_tests(ws)
    except (store.StoreError, OSError, ValueError) as exc:
        out["records"] = f"unreadable: {exc}"
        return out
    out["approval"] = {"by": record["approved_by"], "expires": record["expires_at"], "missing": record["missing"]} \
        if record else None
    out["sent"] = {"state": sent["state"], "at": sent.get("sent_at") or sent.get("started_at"),
                   "recipients": sent.get("recipients"), "corrects": _corrected_send_at(sent)} if sent else None
    out["test_send"] = bool(tests)
    return out


def _corrected_send_at(sent: dict) -> str | None:
    """When the send this record corrects went (None for a first send)."""
    replaces = (sent.get("correction") or {}).get("replaces_message_id")
    if not replaces:
        return None
    found = [h for h in sent.get("history") or [] if isinstance(h, dict) and h.get("message_id") == replaces]
    return str(found[-1].get("sent_at") or "an earlier time") if found else "an earlier time"


def _delivery_outcomes(ws) -> list[dict]:
    folder = ws.path("data", "outcomes")
    found = []
    for path in sorted(folder.glob("*-delivery-*.json")) if folder.is_dir() else []:
        try:
            found.append(outcome.load(path))
        except (OSError, ValueError):
            continue
    return found


def _status_lines(st: dict) -> list[str]:
    mf = st.get("month_file")
    lines = [f"{st['workspace']} {st['month']}:",
             "  month file: " + ("none" if mf is None else mf if isinstance(mf, str)
                                 else f"read on {mf['as_of']}; " + ", ".join(f"{s} {v}" for s, v in mf["sources"].items())),
             "  delivery: " + (f"{st['delivery']['status']}" + (f" ({st['delivery']['why']})" if st["delivery"]["why"]
                                                              else "") if st["delivery"] else "no outcome yet")]
    if "records" in st:
        return lines + [f"  records: {st['records']}"]
    ap, sent = st["approval"], st["sent"]
    lines.append("  approval: " + (f"by {ap['by']}, expires {ap['expires']}"
                                   + (f", missing {', '.join(ap['missing'])}" if ap["missing"] else "")
                                   if ap else "none"))
    lines.append("  sent: " + (f"{sent['state']} at {sent['at']} to {sent['recipients']} recipient(s)"
                               + (f" (a correction of the send on {sent['corrects']})" if sent.get("corrects") else "")
                               if sent else "no"))
    lines.append(f"  test send: {'yes' if st['test_send'] else 'none yet'}")
    return lines


def cmd_status(args, ctx) -> int:
    if args.all:
        root = workspace.workspaces_root()
        slugs = sorted(p.name for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")) if root.is_dir() else []
    else:
        slugs = [args.workspace]
    found, messages = [], []
    for slug in slugs:
        try:
            ws = ctx.open(slug)
            if not recipients_mod.of(ws) and args.all:
                continue
            st = _status_of(ws, args.month or _default_month(ws))
        except (workspace.WorkspaceError, secrets_mod.CredentialError, OSError, ValueError) as exc:
            if not args.all:
                raise
            found.append({"workspace": slug, "error": str(exc)})
            messages.append(f"{slug}: {exc}")
            continue
        found.append(st)
        messages += _status_lines(st)
    ctx.emit({"status": "ok", "workspaces": found, "messages": messages or ["no workspace has report recipients"]})
    return EXIT_OK


def cmd_evidence(args, ctx) -> int:
    ws = ctx.open(args.workspace)
    try:
        found = evidence.rows(ws, args.month, today=_today(ws))
    except month_mod.MonthInvalid as exc:
        ctx.emit({"status": "error", "messages": [f"error: {exc}"]})
        return EXIT_COULD_NOT_RUN
    messages = [f"{r['label']}: {r['printed']} ({r['source_name']}, {r['start']} to {r['end']} {r['tz']}, read "
                f"{r['as_of']}, run {r['run_id'] or '-'})" for r in found]
    if args.html:
        evidence.write_private_page(args.html, evidence.page(found, title=f"Evidence: {ws.slug} {args.month}"))
        messages.append(f"evidence page written: {args.html}")
    ctx.emit({"status": "ok", "month": args.month, "rows": found, "messages": messages})
    return EXIT_OK


# ---------------------------------------------------------------- registration

def _report_leaves(sub) -> argparse._SubParsersAction:
    """The subparsers action of the `report` group that mseo.report registered."""
    group = sub.choices["report"]
    return next(a for a in group._actions if isinstance(a, argparse._SubParsersAction))


def _month_flag(p, *, required: bool = True) -> None:
    p.add_argument("--month", required=required, type=report.month_arg, help="Calendar month, e.g. 2026-10")


def register(sub, parents) -> None:
    """Add the seven leaves to the `report` group. A missing group fails here, at build_parser time."""
    leaves = _report_leaves(sub)
    base = [parents.workspace, parents.json]

    def leaf(name: str, func, help_: str, *, parent=None):
        p = leaves.add_parser(name, parents=parent or base, help=help_)
        p.set_defaults(func=func, command_id=f"report {name}")
        return p

    p = leaf("pull", cmd_pull, "Pull the calendar month (and the month before) from each required source's API")
    _month_flag(p)
    p = leaf("draft", cmd_draft, "Have the agent write the four sentences of the customer report")
    _month_flag(p)
    p.add_argument("--replace", action="store_true", help="Write over a sentences file the operator wrote")
    p = leaf("show", cmd_show, "Build, gate and print the customer report; write the preview")
    _month_flag(p)
    p.add_argument("--html", metavar="PATH", help="Also write the HTML email to PATH (mode 0600)")
    p.add_argument("--pdf", metavar="PATH", help="Also write the PDF to PATH (mode 0600; runs Chrome)")
    p = leaf("approve", cmd_approve, "Approve the customer report at a terminal (needs a person)")
    _month_flag(p)
    p.add_argument("--by", required=True, metavar="NAME", help="Who approves")
    p.add_argument("--missing-ok", action="store_true", help="Approve a report that says a source is missing")
    p.add_argument("--send", action="store_true", help="Send it as soon as it is approved")
    p.add_argument("--correction", action="store_true",
                   help="Approve a corrected report for a month already sent (needs --reason)")
    p.add_argument("--reason", metavar="TEXT",
                   help="With --correction: why it is sent again (kept in the records, never shown to the customer)")
    p = leaf("send", cmd_send, "Send the approved customer report (needs a person at a terminal)")
    _month_flag(p)
    p.add_argument("--to-operator", action="store_true", help="Send a test to the alerts address only")
    p.add_argument("--dry-run", action="store_true", help="Write the message as an .eml; send nothing")
    p.add_argument("--resend-unknown", action="store_true", help="Send again after an unclear result")
    status = leaves.add_parser("status", parents=[parents.json], help="Where each customer report stands")
    status.set_defaults(func=cmd_status, command_id="report status")
    group = status.add_mutually_exclusive_group(required=True)
    group.add_argument("--workspace", metavar="SLUG", help="One workspace")
    group.add_argument("--all", action="store_true", help="Every workspace that has recipients")
    status.add_argument("--month", type=report.month_arg, help="Calendar month (default: last month)")
    extras.register(leaf, _month_flag)
    p = leaf("evidence", cmd_evidence, "List every figure with its period and where Google shows it")
    _month_flag(p)
    p.add_argument("--html", metavar="PATH", help="Write the check page to PATH (mode 0600)")
