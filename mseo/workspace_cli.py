"""mseo workspace new | seal | sandbox | signing."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import termios

from mseo import seal as seal_mod
from mseo import workspace as workspace_mod
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_EXISTS, EXIT_FAIL, EXIT_OK

TEMPLATE = seal_mod.framework_root() / "workspace-template"


def _live_test(args):
    if getattr(args, "skip_live_test", False):
        return None
    from mseo import live_test

    return live_test.run


def _posture(args):
    """The no-tools proof an API-only seal runs in place of the live test; --skip-live-test records it skipped."""
    if getattr(args, "skip_live_test", False):
        return None
    from mseo import posture

    return posture.prove


def _pull_test(args):
    """The pull test needs Chrome connected in the workspace's profile, so it runs only when asked (--pull-test)."""
    if not getattr(args, "pull_test", False):
        return None
    from mseo import live_test

    return live_test.run_pull


def cmd_new(args, ctx) -> int:
    """Create <root>/<slug> from the template as a fresh git repo. An allow-list (/3) seal already denies it, since it
    re-opens only its own workspace under the root, so nothing in it is written. A deny-list (/2) seal still on disk
    gains the rules for the new folder (no agent run), and an unsealed workspace is sealed in full."""
    slug = args.slug
    if not workspace_mod.SLUG_RE.fullmatch(slug):
        raise workspace_mod.ConfigInvalid(f"bad workspace slug {slug!r}: must match {workspace_mod.SLUG_RE.pattern}")
    workspace_mod.cwd_guard(slug)
    root = workspace_mod.workspaces_root()
    target = root / slug
    if target.exists() or target.is_symlink():
        ctx.emit({"status": "exists", "path": str(target), "messages": [f"{target} already exists"]})
        return EXIT_EXISTS
    root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(TEMPLATE, target)
    cfg = target / workspace_mod.CONFIG_FILE
    data = json.loads(cfg.read_text(encoding="utf-8"))
    data["slug"] = slug
    cfg.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    proc = subprocess.run(["git", "init", "-q", "-b", "main", str(target)], capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        print(f"error: git init failed: {proc.stderr.strip()}", file=sys.stderr)
        return EXIT_COULD_NOT_RUN
    resealed = seal_mod.reseal_all(exclude=slug, keychain=ctx.keychain, live_test=_live_test(args),
                                   posture=_posture(args), adopt=True)
    msgs = [f"created {target} (next: mseo workspace init {slug})"]
    msgs += [f"  {s}: allow-list seal, nothing to change" if r.get("unchanged") else
             f"  {s}: now denies {slug}, tests carried forward" if r.get("adopted") else
             f"  re-sealed {s}: exit {r['code']}" + (f" ({r['error']})" if r.get("error") else "") for s, r in resealed.items()]
    # code 1 (a sibling not configured yet, or skipped) is tolerated; code 3 means a sealed sibling is now unsealed
    failed = sorted(s for s, r in resealed.items() if r.get("code") == EXIT_COULD_NOT_RUN)
    if failed:
        msgs.append(f"  could not re-seal {', '.join(failed)}: run mseo workspace seal --workspace <slug> for each")
    ctx.emit({"status": "failed" if failed else "ok", "path": str(target), "resealed": resealed, "messages": msgs})
    return EXIT_COULD_NOT_RUN if failed else EXIT_OK


APPROVE_PROMPT = "Approve these changes? Type yes to approve, anything else to stop: "


def _is_terminal(stream) -> bool:
    isatty = getattr(stream, "isatty", None)
    return bool(isatty and isatty())


def _flush_type_ahead(stdin) -> None:
    """Drop anything typed (or injected with TIOCSTI) before the diff was shown, so only an answer typed after reading
    it counts. A stream with no real terminal behind it has nothing to flush. Not done with new AGENT_DENY_RULES: those
    would change the settings hash and force a full re-seal of every live workspace."""
    try:
        fd = stdin.fileno()
    except (AttributeError, OSError, ValueError):
        return
    if os.isatty(fd):
        termios.tcflush(fd, termios.TCIFLUSH)


def _confirm(text: str, stdin, out) -> bool:
    """Show the diff and read one answer. Only `yes` approves; end of input is a no."""
    print(seal_mod.visible(text), file=out)
    _flush_type_ahead(stdin)
    print(APPROVE_PROMPT, end="", file=out, flush=True)
    return stdin.readline().strip().lower() == "yes"


def cmd_approve(args, ctx) -> int:
    """seal --approve: show the security-field and facts diff, ask on the terminal, then rewrite the seal."""
    if args.skip_live_test or args.pull_test:
        print("error: --approve cannot be combined with --skip-live-test or --pull-test", file=sys.stderr)
        return EXIT_COULD_NOT_RUN
    ws = ctx.open(args.workspace)
    if not _is_terminal(ctx.stdin):
        print("error: approve needs a terminal: run it yourself, not from a script or an agent", file=sys.stderr)
        return EXIT_COULD_NOT_RUN
    out = sys.stderr if args.json else sys.stdout  # with --json, stdout carries only the JSON
    result = seal_mod.seal(ws, approve=lambda text: _confirm(text, ctx.stdin, out),
                           chrome_state=seal_mod.CHROME_LOCAL_STATE)
    declined = not result.approved and result.diff is not None and result.code == EXIT_FAIL
    status = "ok" if result.approved else "declined" if declined else "failed"
    ctx.emit({"diff": result.diff, "approved": result.approved, "status": status, "messages": result.messages})
    return result.code


def cmd_seal_all(args, ctx) -> int:
    """Re-seal every workspace under the root, one by one; a failure in one is reported and the rest still run.
    Exit 0 when all sealed, 3 when any could not be sealed (an error), else 1 (a check or test failed)."""
    if args.approve:
        ctx.emit({"status": "error", "messages": ["error: --approve reviews one workspace at a time: "
                                                  "use --workspace SLUG --approve"]})
        return EXIT_COULD_NOT_RUN
    results = seal_mod.reseal_all(keychain=ctx.keychain, live_test=_live_test(args), pull_test=_pull_test(args),
                                   posture=_posture(args))
    msgs = [f"{slug}: exit {r['code']}" + (f", agent posture {r['agent_posture']}" if r.get("agent_posture") else
                                           f", live test {r['live_test']}" if r.get("live_test") else "")
            + (f" ({r['error']})" if r.get("error") else "") for slug, r in results.items()]
    codes = {r.get("code") for r in results.values()}
    code = EXIT_COULD_NOT_RUN if EXIT_COULD_NOT_RUN in codes else (EXIT_OK if codes <= {EXIT_OK} else EXIT_FAIL)
    if not results:
        msgs.append("no workspaces to seal")
    ctx.emit({"status": "ok" if code == EXIT_OK else "failed", "resealed": results,
              "messages": msgs + [f"sealed {sum(r.get('code') == EXIT_OK for r in results.values())} of {len(results)}"]})
    return code


def cmd_seal(args, ctx) -> int:
    if args.allow_unsign and (args.all or args.approve):
        ctx.emit({"status": "error", "messages": ["error: --allow-unsign turns signing off for one workspace at a time, "
                                                  "on a full seal: use --workspace SLUG --allow-unsign"]})
        return EXIT_COULD_NOT_RUN
    if args.all:
        return cmd_seal_all(args, ctx)
    if args.approve:
        return cmd_approve(args, ctx)
    ws = ctx.open(args.workspace)
    result = seal_mod.seal(ws, live_test=_live_test(args), pull_test=_pull_test(args), posture=_posture(args),
                           allow_unsign=args.allow_unsign)
    ctx.emit({"status": "ok" if result.code == EXIT_OK else "failed", **result.record, "signing": result.signing,
              "messages": result.messages})
    return result.code


def cmd_sandbox(args, ctx) -> int:
    """The sandbox read scope a seal of this workspace would write now: every denyRead and allowRead entry, each
    spelling on its own line, and the framework read set's mode. Read-only: nothing is written. Compare it with an
    "Operation not permitted" path from a failed live-test row 6 or 7 (sandbox-allowlist.md, Failure cases)."""
    ws = ctx.open(args.workspace)
    settings, _ = seal_mod._settings_for(ws)
    scope = seal_mod.read_scope(settings)
    read_set = seal_mod.framework_read_set()
    sealed = None
    try:
        sealed = seal_mod.read_scope(json.loads(ws.path(".claude", "settings.json").read_text(encoding="utf-8")))
    except (OSError, ValueError, workspace_mod.WorkspaceError):
        pass
    msgs = [f"sandbox read scope for {ws.slug} (framework read set from a {read_set.mode}):", "deny read:"]
    msgs += [f"  {p}" for p in scope["deny_read"]] + ["allow read (narrower than a deny, so it wins inside one):"]
    msgs += [f"  {p}" for p in scope["allow_read"]]
    msgs.append(f"file tools refuse reads outside the working directories: "
                f"{'yes' if scope['block_reads_outside_working_directories'] else 'no'}")
    if sealed is not None and sealed != scope:
        msgs.append(f"the sealed settings differ from these: re-seal (mseo workspace seal --workspace {ws.slug})")
    ctx.emit({"status": "ok", "slug": ws.slug, "framework_mode": read_set.mode, **scope,
              "matches_sealed": sealed == scope, "messages": msgs})
    return EXIT_OK


def cmd_signing(args, ctx) -> int:
    """Seal signing for one workspace: the mode, the decision and why, the key, row 13's last result (signing.py).
    Exit 0 ok, 1 a problem (a signed seal whose key is missing or wrong, a bad setting or marker), 3 could not run
    (the workspace or the Keychain could not be read). The key itself is never read out."""
    from mseo import signing

    ws = ctx.open(args.workspace)
    st = signing.status(ws)
    code = EXIT_COULD_NOT_RUN if st["error"] else (EXIT_FAIL if st["problems"] else EXIT_OK)
    status = {EXIT_OK: "ok", EXIT_FAIL: "problem"}.get(code, "error")
    ctx.emit({**st, "status": status, "messages": [f"seal signing {ws.slug}: {signing.summary(st)}",
                                                   f"status: {status}"]})
    return code


def register(sub, parents) -> None:
    p = sub.add_parser("workspace", help="Create and seal customer workspaces")
    wsub = p.add_subparsers(dest="workspace_command", required=True, parser_class=type(p))
    n = wsub.add_parser("new", parents=[parents.json], help="Create a workspace repo from the template (no --workspace)")
    n.add_argument("slug")
    n.add_argument("--skip-live-test", action="store_true", help="Re-seal the others without the live agent test (seal stays not current)")
    n.set_defaults(func=cmd_new, command_id="workspace new")
    from mseo.onboard import register_init

    register_init(wsub, parents)
    s = wsub.add_parser("seal", parents=[parents.json],
                        help="Write the agent settings, run the checks and the live agent test, record the seal")
    which = s.add_mutually_exclusive_group(required=True)
    which.add_argument("--workspace", metavar="SLUG", help="The one workspace this run may touch")
    which.add_argument("--all", action="store_true", help="Re-seal every workspace, one after another")
    s.add_argument("--skip-live-test", action="store_true", help="Record the live test as skipped (doctor will fail)")
    s.add_argument("--pull-test", action="store_true",
                   help="Also run the pull test with the pull settings (needs Chrome connected in this workspace's profile)")
    s.add_argument("--approve", action="store_true",
                   help="Review changed security fields and facts and approve them, carrying the live and pull tests "
                        "forward (asks on the terminal)")
    s.add_argument("--allow-unsign", action="store_true",
                   help="With [seal] signing = \"off\", let this seal drop the signature of a workspace whose seals are "
                        "signed (without it the seal stops with exit 3)")
    s.set_defaults(func=cmd_seal, command_id="workspace seal")
    b = wsub.add_parser("sandbox", parents=[parents.workspace, parents.json],
                        help="Show the sandbox read scope a seal would write: every denied and allowed path (read-only)")
    b.set_defaults(func=cmd_sandbox, command_id="workspace sandbox")
    g = wsub.add_parser("signing", parents=[parents.workspace, parents.json],
                        help="Show seal signing for one workspace: mode, decision and why, key, row 13's last result")
    g.set_defaults(func=cmd_signing, command_id="workspace signing")
