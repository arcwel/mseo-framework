"""`mseo setup show | page | apply | handler install | handler uninstall` (docs/designs/setup-page.md)."""

from __future__ import annotations

import json

from mseo.exits import EXIT_OK


def cmd_show(args, ctx) -> int:
    from mseo.secrets import Keychain
    from mseo.setup import state

    got = state.setup_state(state.ExistsOnlyKeychain(ctx.keychain or Keychain()))
    if args.json:
        print(json.dumps({"workspaces": [{"slug": w["slug"], "steps": [
            {"step": sid, "state": w["steps"][sid][0], "reason": w["steps"][sid][1]} for sid, _ in state.STEPS]}
            for w in got["workspaces"]], "machine": got["machine"]}, indent=2, default=str))
        return EXIT_OK
    names = dict(state.STEPS)
    for w in got["workspaces"]:
        print(w["slug"])
        for sid, _ in state.STEPS:
            s, why = w["steps"][sid]
            print(f"  {s:<8} {names[sid]}: {why}")
    m = got["machine"]
    print(f"this Mac: release {m['release']}, handler {m['handler']}, wake {m['wake'] or 'none'}")
    return EXIT_OK


def cmd_apply(args, ctx) -> int:
    from mseo.secrets import Keychain
    from mseo.setup import apply

    return apply.apply_link(args.link, keychain=ctx.keychain or Keychain(), stdin=ctx.stdin)


def register(sub, parents) -> None:
    from mseo.setup import handler, page

    p = sub.add_parser("setup", help="The setup page: set up a customer from one page, apply it in Terminal")
    ssub = p.add_subparsers(dest="setup_command", required=True, parser_class=type(p))
    s = ssub.add_parser("show", parents=[parents.json], help="Every workspace's ten setup steps and the machine's state")
    s.set_defaults(func=cmd_show, command_id="setup show")
    g = ssub.add_parser("page", parents=[parents.json], help="Write the setup page (new plan key each time)")
    g.add_argument("--out", metavar="PATH", help="Write here instead of <state>/setup/setup.html (inside the state folder)")
    g.add_argument("--open", action="store_true", help="Open the page in the browser")
    g.set_defaults(func=page.cmd_page, command_id="setup page")
    a = ssub.add_parser("apply", parents=[parents.json], help="Check a signed plan link, show its commands, ask, run them")
    a.add_argument("--link", required=True, metavar="URL", help="The mseo://apply link from the setup page")
    a.set_defaults(func=cmd_apply, command_id="setup apply")
    h = ssub.add_parser("handler", help="The one-click link handler (MseoLink.app)")
    handler.register(h.add_subparsers(dest="handler_command", required=True, parser_class=type(h)), parents)
