"""The operator's own lines in the customer report: plan items (what, why, how we will measure it) and notes, kept in
data/reports/<month>.extras.json and written only through `mseo report add-plan` / `add-note`. Each line passes the
customer text gate when it is added, so nothing internal waits for the show step to be caught.
"""

from __future__ import annotations

from mseo import fsutil, report
from mseo.delivery import gate
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_FAIL, EXIT_OK

MAX_TEXT = 200
KINDS = ("plan", "notes")


def path(ws, month: str):
    return ws.path("data", "reports", f"{month}.extras.json")


class ExtrasDamaged(ValueError):
    """The extras file is there but does not hold what add-plan and add-note write; nothing is written over it."""


def _read(ws, month: str) -> dict:
    """The file's lines, checked: ExtrasDamaged when it exists but is not that shape."""
    p = path(ws, month)
    if not p.exists():
        return {"plan": [], "notes": []}
    try:
        data = fsutil.read_regular_json(p)
    except (OSError, ValueError) as exc:
        raise ExtrasDamaged(f"{p} could not be read ({exc}); fix or remove it") from exc
    plan, notes = (data.get("plan"), data.get("notes")) if isinstance(data, dict) else (None, None)
    ok = (isinstance(data, dict) and set(data) <= set(KINDS) and isinstance(plan or [], list)
          and isinstance(notes or [], list)
          and all(isinstance(i, dict) and set(i) == {"what", "why", "measure"}
                  and all(isinstance(v, str) for v in i.values()) for i in plan or [])
          and all(isinstance(n, str) for n in notes or []))
    if not ok:
        raise ExtrasDamaged(f"{p} does not hold plan items and notes as mseo writes them; fix or remove it")
    one = lambda t: report.one_line(t, limit=None)  # noqa: E731
    return {"plan": [{k: one(v) for k, v in i.items()} for i in plan or []], "notes": [one(n) for n in notes or []]}


def load(ws, month: str) -> dict:
    """{plan: [{what, why, measure}], notes: [text]}, each one line; empty lists when there is no file or it is
    damaged (the report then builds without them; add-plan and add-note refuse to write over it)."""
    try:
        return _read(ws, month)
    except ExtrasDamaged:
        return {"plan": [], "notes": []}


def _sentence(text: str) -> str:
    text = report.one_line(text, limit=None).strip()
    return text if text.endswith((".", "!", "?")) else text + "."


def problems(ws, texts: dict[str, str]) -> list[str]:
    out = []
    for name, text in texts.items():
        flat = report.one_line(text or "", limit=None).strip()
        if not 1 <= len(flat) <= MAX_TEXT:
            out.append(f"--{name}: must be 1 to {MAX_TEXT} characters, got {len(flat)}")
            continue
        out += [f"--{name}: '{p.found}' {p.why}" for p in gate.text_problems(ws, flat)]
    return out


def _fail(ctx, code: int, problems: list[str]) -> int:
    ctx.emit({"status": "fail" if code == EXIT_FAIL else "error", "problems": problems,
              "messages": problems + ["nothing written"]})
    return code


def _write(ws, month: str, data: dict) -> None:
    where = path(ws, month)
    where.parent.mkdir(parents=True, exist_ok=True)
    fsutil.write_json_atomic(where, data, indent=1)


def _add(args, ctx, kind: str, item, texts: dict[str, str]) -> int:
    ws = ctx.open(args.workspace)
    bad = problems(ws, texts)
    if bad:
        return _fail(ctx, EXIT_FAIL, bad)
    try:
        data = _read(ws, args.month)
    except ExtrasDamaged as exc:
        return _fail(ctx, EXIT_COULD_NOT_RUN, [str(exc)])
    data[kind].append(item)
    where = path(ws, args.month)
    if args.dry_run:
        ctx.emit({"status": "dry-run", "kind": kind, "item": item, "path": str(where),
                  "messages": [f"would add to {kind}: {item}", "dry run: nothing written"]})
        return EXIT_OK
    try:
        _write(ws, args.month, data)
    except OSError as exc:
        return _fail(ctx, EXIT_COULD_NOT_RUN, [f"{where} could not be written ({exc})"])
    ctx.emit({"status": "added", "kind": kind, "item": item, "count": len(data[kind]), "path": str(where),
              "messages": [f"added to {kind} ({len(data[kind])} now): {item}"]})
    return EXIT_OK


def cmd_add_plan(args, ctx) -> int:
    item = {"what": _sentence(args.what), "why": _sentence(args.why), "measure": _sentence(args.measure)}
    return _add(args, ctx, "plan", item, {"what": args.what, "why": args.why, "measure": args.measure})


def cmd_add_note(args, ctx) -> int:
    return _add(args, ctx, "notes", _sentence(args.text), {"text": args.text})


def cmd_extras(args, ctx) -> int:
    ws = ctx.open(args.workspace)
    if args.dry_run and not args.clear:
        return _fail(ctx, EXIT_FAIL, ["--dry-run goes with --clear"])
    try:
        data = _read(ws, args.month)
    except ExtrasDamaged as exc:
        if not args.clear == "all":
            return _fail(ctx, EXIT_COULD_NOT_RUN, [str(exc) + " (or clear it with --clear all)"])
        data = {"plan": [], "notes": []}
    if args.clear:
        kinds = KINDS if args.clear == "all" else (args.clear,)
        gone = {k: len(data[k]) for k in kinds}
        if not args.dry_run:
            for k in kinds:
                data[k] = []
            try:
                if path(ws, args.month).exists():
                    _write(ws, args.month, data)
            except OSError as exc:
                return _fail(ctx, EXIT_COULD_NOT_RUN, [f"{path(ws, args.month)} could not be written ({exc})"])
        word = "would clear" if args.dry_run else "cleared"
        ctx.emit({"status": "dry-run" if args.dry_run else "cleared", "cleared": gone,
                  "messages": [f"{word} {n} {k} line(s)" for k, n in gone.items()]})
        return EXIT_OK
    lines = [f"plan {n}: {i['what']} Why: {i['why']} Measure: {i['measure']}" for n, i in enumerate(data["plan"], 1)]
    lines += [f"note {n}: {t}" for n, t in enumerate(data["notes"], 1)]
    ctx.emit({"status": "ok", **data, "messages": lines or ["no plan items or notes for this month"]})
    return EXIT_OK


def register(leaf, month_flag) -> None:
    p = leaf("add-plan", cmd_add_plan, "Add a next-month plan item to the customer report (what, why, measure)")
    month_flag(p)
    p.add_argument("--what", required=True, help="What we will do, one sentence")
    p.add_argument("--why", required=True, help="Why, from this month's figures")
    p.add_argument("--measure", required=True, help="How we will measure it")
    p.add_argument("--dry-run", action="store_true", help="Check and print the item; write nothing")
    p = leaf("add-note", cmd_add_note, "Add a note to the customer report")
    month_flag(p)
    p.add_argument("--text", required=True, help="The note, one sentence")
    p.add_argument("--dry-run", action="store_true", help="Check and print the note; write nothing")
    p = leaf("extras", cmd_extras, "List (or clear) the month's operator plan items and notes")
    month_flag(p)
    p.add_argument("--clear", choices=("plan", "notes", "all"), help="Remove the plan items, the notes, or both")
    p.add_argument("--dry-run", action="store_true", help="With --clear: say what would go; change nothing")
