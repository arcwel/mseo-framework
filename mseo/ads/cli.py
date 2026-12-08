"""`mseo ads ...` and `mseo actions ...`: the Ads Scripts data layer, the tracking gate, the audit and the numbered
action batches. The ads commands and `actions propose` read the week's Ads tables from the run records and talk to
nobody; `actions apply` changes the account through the Google Ads API, only for approved items (design §7)."""

from __future__ import annotations

import sys

from mseo.ads import audit as audit_mod
from mseo.ads import batch as batch_mod
from mseo.ads import script as script_mod
from mseo.ads import tracking as tracking_mod
from mseo.ads.tables import NoTables
from mseo.cli import CouldNotRun
from mseo.exits import EXIT_FAIL, EXIT_OK


def cmd_script_install(args, ctx) -> int:
    ws = ctx.open(args.workspace)
    try:
        out = script_mod.render(ws)
    except script_mod.ScriptError as exc:
        raise CouldNotRun(str(exc)) from None
    steps = [f"{i}. {s}" for i, s in enumerate(out["steps"], 1)]
    ctx.emit({**out, "messages": [out["script"], "", f"Install steps (Sheet {out['sheet_id']}):", *steps]})
    return EXIT_OK


def cmd_tracking(args, ctx) -> int:
    ws = ctx.open(args.workspace)
    try:
        out = tracking_mod.gate(ws, args.week)
    except NoTables as exc:
        raise CouldNotRun(str(exc)) from None
    ctx.emit({**out, "messages": tracking_mod.lines(out)})
    return EXIT_OK if out["status"] == "pass" else EXIT_FAIL


def cmd_audit(args, ctx) -> int:
    ws = ctx.open(args.workspace)
    try:
        out = audit_mod.audit(ws, args.week)
    except NoTables as exc:
        raise CouldNotRun(str(exc)) from None
    ctx.emit({**out, "messages": audit_mod.markdown(out)})
    return EXIT_FAIL if out["status"] == "fail" else EXIT_OK


def _commands(slug: str, batch_id: str) -> list[str]:
    where = f"--workspace {slug} --batch {batch_id}"
    return [f"approve with: mseo actions approve {where} (--items N,M | --all) --by NAME",
            f"reject with:  mseo actions reject {where} --items N --reason TEXT --by NAME",
            f"then apply:   mseo actions apply {where} [--dry-run]"]


def cmd_propose(args, ctx) -> int:
    ws = ctx.open(args.workspace)
    try:
        batch = batch_mod.propose(ws, args.week, ignore_tracking=args.ignore_tracking)
    except (NoTables, batch_mod.BatchError) as exc:
        raise CouldNotRun(str(exc)) from None
    head = f"batch {batch['batch_id']}: {len(batch['items'])} item(s) for {args.week} -> data/batches/{batch['batch_id']}.json"
    if batch.get("tracking_overridden"):
        head += " (tracking gate FAILED; overridden with --ignore-tracking)"
    elif batch.get("tracking_repair"):
        head += (f" (tracking gate FAILED: {', '.join(batch.get('tracking_failed') or [])}; conversion setting "
                 "repairs only: approve and apply them, then propose again for the other changes)")
    expired = batch.get("expired") or []
    tail = [f"{len(expired)} item(s) still proposed in older batches are now expired"] if expired else []
    lines = batch_mod.item_lines(batch, customer=batch_mod.customer_of(ws))
    ctx.emit({**batch, "messages": [head, *lines, *tail, *batch.get("warnings", []), *_commands(ws.slug, batch["batch_id"])]})
    return EXIT_OK


def _todo_lines(ws) -> list[str]:
    """Bring the operator's to-do list up to date after a decision (off without todo.toml): nothing to say, or a note."""
    from mseo import week_report

    error = week_report.sync_todos(ws)
    return [f"note: the to-do list was not updated ({error})"] if error else []


YES = ("y", "yes")


def _ask(ctx, verb: str):
    """confirm() for decide (approve and reject alike): print what is about to be recorded on stderr (stdout may be
    --json): the operations apply will send, the batch's text only as labels; then read the person's answer from the
    terminal. Only y or yes records the decision; Enter alone, EOF or anything else is no."""

    def confirm(lines: list[str]) -> bool:
        print(f"about to {verb} {batch_mod.preview_count(lines)} item(s):", file=sys.stderr)
        for line in lines:
            print(line, file=sys.stderr)
        print(f"{verb} these item(s)? [y/N] ", end="", file=sys.stderr, flush=True)
        answer = ctx.stdin.readline() or ""
        return answer.strip().lower() in YES

    return confirm


def _decide(args, ctx, decision: str) -> int:
    ws = ctx.open(args.workspace)
    try:
        items = batch_mod.ALL if getattr(args, "all", False) else batch_mod.parse_items(args.items)
        confirm = _ask(ctx, "approve" if decision == batch_mod.APPROVED else "reject")
        rec = batch_mod.decide(ws, args.batch, items, decision, by=args.by, reason=getattr(args, "reason", None),
                               require_tty=True, stdin=ctx.stdin, confirm=confirm)
    except (ValueError, batch_mod.BatchError) as exc:
        raise CouldNotRun(str(exc)) from None
    path = batch_mod.approval_path(ws, args.batch)
    shown = batch_mod.decision_lines(batch_mod.load_batch(ws, args.batch), rec["decided"],
                                     customer=batch_mod.customer_of(ws))
    tail = [f"apply with: mseo actions apply --workspace {ws.slug} --batch {args.batch} [--dry-run]"] \
        if decision == batch_mod.APPROVED else []
    ctx.emit({**rec, "path": str(path),
              "messages": [f"{decision} items {', '.join(map(str, rec['decided']))} of {args.batch} by {args.by.strip()}",
                           *shown, f"record: {path}", *tail, *_todo_lines(ws)]})
    return EXIT_OK


def cmd_approve(args, ctx) -> int:
    return _decide(args, ctx, batch_mod.APPROVED)


def cmd_reject(args, ctx) -> int:
    return _decide(args, ctx, batch_mod.REJECTED)


def cmd_apply(args, ctx) -> int:
    ws = ctx.open(args.workspace)
    try:
        out = batch_mod.apply(ws, args.batch, dry_run=args.dry_run)
    except batch_mod.BatchError as exc:
        raise CouldNotRun(str(exc)) from None
    ctx.emit({**out, "messages": [*batch_mod.apply_lines(out), *([] if args.dry_run else _todo_lines(ws))]})
    return EXIT_FAIL if batch_mod.apply_failed(out) else EXIT_OK


def cmd_undo(args, ctx) -> int:
    ws = ctx.open(args.workspace)
    try:
        batch = batch_mod.undo(ws, args.change)
    except batch_mod.BatchError as exc:
        raise CouldNotRun(str(exc)) from None
    head = f"undo batch {batch['batch_id']} for change {args.change} -> data/batches/{batch['batch_id']}.json"
    lines = batch_mod.item_lines(batch, customer=batch_mod.customer_of(ws))
    ctx.emit({**batch, "messages": [head, *lines, *_commands(ws.slug, batch["batch_id"])]})
    return EXIT_OK


def register(sub, parents) -> None:
    ads = sub.add_parser("ads", help="Google Ads: the Scripts Sheet data layer, the tracking gate and the audit")
    asub = ads.add_subparsers(dest="ads_command", required=True, parser_class=type(ads))
    script = asub.add_parser("script", help="The Ads Script that writes the report Sheet")
    ssub = script.add_subparsers(dest="script_command", required=True, parser_class=type(ads))
    inst = ssub.add_parser("install", parents=[parents.workspace, parents.json, parents.dry_run],
                           help="Print the script with the workspace's Sheet ID and the install steps (no network)")
    inst.set_defaults(func=cmd_script_install, command_id="ads script install")
    tr = asub.add_parser("tracking", parents=[parents.workspace, parents.json],
                         help="The conversion-tracking gate over the week's conversion_actions table")
    tr.add_argument("--week", required=True, help="ISO week, e.g. 2026-W44")
    tr.set_defaults(func=cmd_tracking, command_id="ads tracking")
    au = asub.add_parser("audit", parents=[parents.workspace, parents.json],
                         help="Data-driven checks over the week's sheet tables; writes data/weeks/<W>.ads-audit.json")
    au.add_argument("--week", required=True, help="ISO week, e.g. 2026-W44")
    au.set_defaults(func=cmd_audit, command_id="ads audit")

    actions = sub.add_parser("actions", help="Numbered action batches: propose, approve or reject by number, apply, undo")
    xsub = actions.add_subparsers(dest="actions_command", required=True, parser_class=type(actions))
    pr = xsub.add_parser("propose", parents=[parents.workspace, parents.json],
                         help="Write data/batches/<batch_id>.json from the week's Ads tables")
    pr.add_argument("--week", required=True, help="ISO week, e.g. 2026-W44")
    pr.add_argument("--ignore-tracking", action="store_true",
                    help="Propose although the tracking gate fails; recorded in the batch as tracking_overridden")
    pr.set_defaults(func=cmd_propose, command_id="actions propose")
    ap = xsub.add_parser("approve", parents=[parents.workspace, parents.json],
                         help="Record an approval for the numbered items, outside the workspace (needs a terminal)")
    ap.add_argument("--batch", required=True, help="Batch id, e.g. 20261109T150000Z-fx-1a2b")
    which = ap.add_mutually_exclusive_group(required=True)
    which.add_argument("--items", help="Item numbers, e.g. 1,3-5")
    which.add_argument("--all", action="store_true", help="Every item still proposed")
    ap.add_argument("--by", required=True, help="Who approves (recorded as by)")
    ap.set_defaults(func=cmd_approve, command_id="actions approve")
    rj = xsub.add_parser("reject", parents=[parents.workspace, parents.json],
                         help="Record a rejection, with its reason, for the numbered items (needs a terminal)")
    rj.add_argument("--batch", required=True, help="Batch id")
    rj.add_argument("--items", required=True, help="Item numbers, e.g. 2")
    rj.add_argument("--reason", required=True, help="Why the items are rejected (recorded)")
    rj.add_argument("--by", required=True, help="Who rejects (recorded as by)")
    rj.set_defaults(func=cmd_reject, command_id="actions reject")
    al = xsub.add_parser("apply", parents=[parents.workspace, parents.json, parents.dry_run],
                         help="Apply the approved items through the Google Ads API (--dry-run validates only)")
    al.add_argument("--batch", required=True, help="Batch id")
    al.set_defaults(func=cmd_apply, command_id="actions apply")
    ud = xsub.add_parser("undo", parents=[parents.workspace, parents.json],
                         help="Write a one-item undo batch from a change record; approve and apply it like any batch")
    ud.add_argument("--change", required=True, help="Change id, <batch_id>-<n>-<k> (data/changes/<id>.json)")
    ud.set_defaults(func=cmd_undo, command_id="actions undo")
