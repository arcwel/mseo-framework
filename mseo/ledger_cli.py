"""`mseo ledger`: the record ledger's start, check, reconcile and accept (docs/designs/record-signing.md, point 9).

    start      write the baseline: every record and outcome already in the workspace is grandfathered
    check      list every finding: unverified files, gaps, unreadable ledger files
    reconcile  what the runner wrapper does after a job: void the job's entries whose file was never written
    accept     add an entry (accepted_by: operator) for a file the operator has looked at

There is no command that rebuilds the ledger from the workspace: it would make every forged file count.
Exit codes: 0 done or no findings, 1 findings (check), 3 could not run.
"""

from __future__ import annotations

from mseo import ledger
from mseo.cli import CouldNotRun
from mseo.exits import EXIT_FAIL, EXIT_OK
from mseo.run import outcome
from mseo.workspace import WorkspaceError


def _guard(fn):
    def run(args, ctx):
        try:
            return fn(args, ctx)
        except ledger.LedgerError as exc:
            raise CouldNotRun(str(exc)) from None
    return run


@_guard
def cmd_start(args, ctx) -> int:
    ws = ctx.open(args.workspace)
    r = ledger.start(ws, dry_run=args.dry_run)
    if r["already"]:
        lines = [f"the record ledger of {ws.slug} started {r['cut_over']}; nothing to do"]
    else:
        verb = "would grandfather" if args.dry_run else "grandfathered"
        lines = [f"{verb} {len(r['files'])} file(s) as of {r['cut_over']}:"] + [f"  {f['path']}" for f in r["files"]]
        lines += [f"  skipped {s['path']}: {s['why']}" for s in r["skipped"]]
        if args.dry_run:
            lines.append("nothing written (--dry-run); look through the list for any file mseo did not write")
    ctx.emit({"workspace": ws.slug, "dry_run": args.dry_run, **r, "messages": lines})
    return EXIT_OK


@_guard
def cmd_check(args, ctx) -> int:
    ws = ctx.open(args.workspace)
    try:
        r = ledger.check(ws, keyed=True)
    except ledger.LedgerLocked as exc:
        raise CouldNotRun(str(exc)) from None
    lines = [f"{f['condition']}" + (f" ({f['source']})" if f["source"] else "") + f": {f['detail']}"
             for f in r["findings"]]
    if r["started"]:
        signed = (f"{r['maced']} of {r['entries']} entries MACed" if r["signed"] else
                  "hash only (the workspace is not signed)")
        lines.append(f"{len(r['findings'])} finding(s); started {r['cut_over']}; {r['baseline']} file(s) "
                     f"grandfathered; {signed}")
    ctx.emit({"workspace": ws.slug, **r, "messages": lines})
    return EXIT_FAIL if r["findings"] else EXIT_OK


@_guard
def cmd_reconcile(args, ctx) -> int:
    if not outcome.KIND_IN_ID.fullmatch(args.job):
        raise CouldNotRun(f"--job must be a job id like 20261114T174203Z-weekly-2502, got {args.job!r}")
    ws = ctx.open(args.workspace)
    voids = ledger.reconcile(ws, args.job, dry_run=args.dry_run)
    verb = "would void" if args.dry_run else "voided"
    lines = [f"{verb} {v['path']} (entry {v['void']}): {v['reason']}" for v in voids] or [
        f"nothing to reconcile for job {args.job}"]
    ctx.emit({"workspace": ws.slug, "job": args.job, "dry_run": args.dry_run, "voids": voids, "messages": lines})
    return EXIT_OK


@_guard
def cmd_accept(args, ctx) -> int:
    ws = ctx.open(args.workspace)
    try:
        r = ledger.accept(ws, args.path, dry_run=args.dry_run)
    except (OSError, ValueError, WorkspaceError) as exc:
        raise CouldNotRun(f"{args.path} cannot be accepted: {exc}") from None
    verb = "would accept" if args.dry_run else "accepted"
    ctx.emit({"workspace": ws.slug, "dry_run": args.dry_run, **r,
              "messages": [f"{verb} {r['path']} ({r['kind']}, sha256 {r['sha256'][:16]}...)"]})
    return EXIT_OK


def register(sub, parents) -> None:
    p = sub.add_parser("ledger", help="The record ledger: which run records and outcomes mseo wrote")
    lsub = p.add_subparsers(dest="ledger_command", required=True, parser_class=type(p))
    s = lsub.add_parser("start", parents=[parents.workspace, parents.json, parents.dry_run],
                        help="Start the ledger: grandfather every record and outcome already in the workspace")
    s.set_defaults(func=cmd_start, command_id="ledger start")
    c = lsub.add_parser("check", parents=[parents.workspace, parents.json],
                        help="List unverified records and outcomes, gaps and unreadable ledger files")
    c.set_defaults(func=cmd_check, command_id="ledger check")
    r = lsub.add_parser("reconcile", parents=[parents.workspace, parents.json, parents.dry_run],
                        help="After a crash: void the job's entries whose file was never written")
    r.add_argument("--job", required=True, metavar="JOB_ID", help="The job id")
    r.set_defaults(func=cmd_reconcile, command_id="ledger reconcile")
    a = lsub.add_parser("accept", parents=[parents.workspace, parents.json, parents.dry_run],
                        help="Add a ledger entry for a file the operator has looked at")
    a.add_argument("--path", required=True, metavar="PATH",
                   help="The file, relative to the workspace (data/runs/<run_id>/record.json or data/outcomes/...)")
    a.set_defaults(func=cmd_accept, command_id="ledger accept")
