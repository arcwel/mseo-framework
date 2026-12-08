"""mseo client validate: is this customer ready for API-first weekly runs? (design api-first-automation §2)

Three sections, in order, each line a check with its fix on failure:
  config     the seal's config rules (sources.check_config), checked without writing a seal
  doctor     `doctor.run`: the workspace checks, the setup checks and, with a Keychain in reach, the run-start API
             checks (live calls through doctor.TRANSPORT); no preflight record is written
  ads_write  when google_ads is enabled, the Ads write probe: a validate_only CampaignBudgetService update that sets
             an enabled budget to its current amount, so nothing changes

Safe to run any time. Exit 0 when every check passes, 1 when any fails, 3 when a workspace could not be opened (bad
customer.json, no such workspace, cwd inside another workspace). `--all` validates every workspace under the root,
the way `mseo workspace seal --all` walks it, and exits with the worst code.
"""

from __future__ import annotations

import sys
from pathlib import Path

from mseo import workspace as workspace_mod
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_FAIL, EXIT_OK

SCHEMA = "mseo.client-validate/1"
CONFIG, DOCTOR, ADS_WRITE = "config", "doctor", "ads_write"
PROBE = "Google Ads write probe"
STATUS = {EXIT_OK: "ok", EXIT_FAIL: "failed", EXIT_COULD_NOT_RUN: "error"}


def _check(section: str, check: str, ok: bool, detail: str, fix: str | None) -> dict:
    return {"section": section, "check": check, "ok": bool(ok), "detail": detail, "fix": None if ok else fix}


def _again(ws) -> str:
    return f"mseo client validate --workspace {ws.slug}"


def config_checks(ws) -> list[dict]:
    """The seal's refusals as check lines, one per problem naming the field and the edit. Nothing is written."""
    from mseo import doctor, sources

    problems = sources.check_config(ws)
    if not problems:
        return [_check(CONFIG, doctor.SEAL_RULES, True, "every enabled source passes", None)]
    return [_check(CONFIG, f"seal rule {p.field}", False, p.problem,
                   f"{p.fix}, then mseo workspace seal --workspace {ws.slug}") for p in problems]


def _is_seal_rule(item: dict) -> bool:
    from mseo import doctor

    return item["check"] == doctor.SEAL_RULES or item["check"].startswith("seal rule ")


def doctor_checks(ws) -> list[dict]:
    """doctor.run's lines, less its copy of the seal's config rules (the config section reports those)."""
    from mseo import doctor

    report = doctor.run(ws, chrome_state=doctor.CHROME_LOCAL_STATE)
    out = []
    for c in report.checks:
        if _is_seal_rule(c):
            continue
        fix = c.get("fix") or f"see the detail, fix it, then run {_again(ws)} again"
        out.append(_check(DOCTOR, c["check"], c["ok"], str(c.get("detail", "")), fix))
    return out


def probe_checks(ws, *, transport=None) -> list[dict]:
    """The Ads write probe (google_ads_api.write_probe) on the configured account, when google_ads is enabled."""
    from mseo import google_api
    from mseo.adapters import google_ads_api

    if "google_ads" not in ws.enabled_sources():
        return []
    relogin = google_ads_api.RELOGIN.format(slug=ws.slug)
    fix = (f"give the Google account behind mseo.{ws.slug}.{google_ads_api.CREDENTIAL} standard or admin access to "
           f"the Ads account, or {relogin}; then run {_again(ws)} again")
    kw = {} if transport is None else {"transport": transport}
    try:
        session = google_api.Session.from_workspace(ws, credential=google_ads_api.CREDENTIAL, relogin_hint=relogin,
                                                    **kw)
        result = google_ads_api.write_probe(session, ws.account("google_ads"))
    except google_api.ApiError as exc:
        result = {"ok": False, "detail": str(exc)}
    except Exception as exc:  # noqa: BLE001 - a broken keychain or odd answer is a failed check, not a crash
        result = {"ok": False, "detail": f"the write probe could not run ({type(exc).__name__}: {exc})"}
    return [_check(ADS_WRITE, PROBE, result["ok"], result["detail"], fix)]


def validate(ws, *, transport=None) -> list[dict]:
    """Every check of `mseo client validate` for one opened workspace, in section order."""
    return config_checks(ws) + doctor_checks(ws) + probe_checks(ws, transport=transport)


def _result(slug: str, code: int, checks: list[dict], error: str | None) -> dict:
    return {"workspace": slug, "status": STATUS[code], "code": code, "error": error, "checks": checks}


def validate_slug(slug: str, *, keychain=None, cwd: Path | None = None) -> dict:
    """One workspace's result. A workspace that cannot be opened, or a check that crashes, is code 3 with its error."""
    from mseo import doctor

    try:
        ws = workspace_mod.open(slug, cwd=cwd, keychain=keychain)
    except workspace_mod.WorkspaceError as exc:
        return _result(slug, EXIT_COULD_NOT_RUN, [], str(exc))
    try:
        checks = validate(ws, transport=doctor.TRANSPORT)
    except Exception as exc:  # noqa: BLE001 - reported for this workspace; --all still validates the rest
        return _result(slug, EXIT_COULD_NOT_RUN, [], f"{type(exc).__name__}: {exc}")
    return _result(slug, EXIT_OK if all(c["ok"] for c in checks) else EXIT_FAIL, checks, None)


def all_slugs(root: Path) -> list[str]:
    """Every folder under the root but the seal's canary: the set `mseo workspace seal --all` walks."""
    from mseo import seal

    return [s for s in seal.siblings("", root) if s != seal.CANARY_DIR]


def _lines(result: dict) -> list[str]:
    out = []
    for c in result["checks"]:
        out.append(f"{'ok ' if c['ok'] else 'NO '} {c['section']}: {c['check']} ({c['detail']})")
        if not c["ok"]:
            out.append(f"    fix: {c['fix']}")
    tail = f"could not run ({result['error']})" if result["error"] else result["status"]
    out.append(f"validate {result['workspace']}: {tail}")
    return out


def _overall(results: list[dict]) -> int:
    codes = {r["code"] for r in results}
    if not results or EXIT_COULD_NOT_RUN in codes:
        return EXIT_COULD_NOT_RUN
    return EXIT_FAIL if EXIT_FAIL in codes else EXIT_OK


def cmd_validate(args, ctx) -> int:
    messages: list[str] = []
    if args.all:
        root = workspace_mod.workspaces_root()
        inside = workspace_mod.workspace_containing(Path.cwd(), root)
        if inside is not None:  # the cwd guard: an --all run never starts from inside one customer's folder
            raise workspace_mod.WorkspaceMismatch(f"workspace_mismatch: cwd is inside {inside}; run --all from "
                                                  "outside every workspace")
        results = [validate_slug(slug, keychain=ctx.keychain, cwd=root) for slug in all_slugs(root)]
        if not results:
            messages.append(f"no workspaces to validate under {root}")
    else:
        results = [validate_slug(args.workspace, keychain=ctx.keychain)]
    for r in results:
        messages += _lines(r)
        if r["error"]:
            print(f"error: {r['workspace']}: {r['error']}", file=sys.stderr)
    code = _overall(results)
    ctx.emit({"schema": SCHEMA, "status": STATUS[code], "code": code, "workspaces": results, "messages": messages})
    return code


def register(sub, parents) -> None:
    p = sub.add_parser("client", help="Customer-level gates: is a customer ready for API-first runs")
    csub = p.add_subparsers(dest="client_command", required=True, parser_class=type(p))
    v = csub.add_parser("validate", parents=[parents.json],
                        help="Seal config rules, doctor (with the API checks) and the Ads write probe; writes no seal or record")
    which = v.add_mutually_exclusive_group(required=True)
    which.add_argument("--workspace", metavar="SLUG", help="The one workspace to validate")
    which.add_argument("--all", action="store_true", help="Validate every workspace under the root, one by one")
    v.set_defaults(func=cmd_validate, command_id="client validate")
