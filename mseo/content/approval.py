"""`mseo content approve DRAFT`: the operator's approval of one draft, which `mseo publish` requires.

    mseo content approve drafts/post.md --workspace S --kind article --slug my-post --by NAME

The record (mseo.content-approval/1) is written OUTSIDE the workspaces root, beside the Ads approvals
(the operator's ~/.config/mseo/approvals/<slug>/content/, one file per draft hash, kind and slug; no variable moves it), from a terminal. A sealed
agent can write only inside its workspace and has no terminal, so it cannot make one. The record binds the approval
to the draft's exact bytes (their SHA-256, which is also the content check's hash), the workspace, the kind, the slug
and, for an article, the site it will be posted to. It expires after VALID_DAYS days. A publish that began while
the record was live marks it (`publish_started_at`) and may finish after the expiry; the content log's `publishing`
status does not count for that, because an agent can write the log.

`publish` calls `matching`: any difference (an edited draft, another site, a record copied from another draft) is a
refusal that names the command to run. A record is written once while it is live; an expired one, or one bound to
another site, may be replaced, and the same bytes under a corrected slug or kind get their own record.

Exit codes: 0 approved · 2 an approval for these bytes exists · 3 could not run (no terminal, no name, bad draft).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import sys
from pathlib import Path

from mseo.ads import batch as batch_mod
from mseo.content import check as check_mod
from mseo.exits import EXIT_EXISTS, EXIT_OK
from mseo.fsutil import sha256_file
from mseo.run import record as record_mod

SCHEMA = "mseo.content-approval/1"
VALID_DAYS = 14
FOLDER = "content"
PIECE_CHARS = 12  # of the kind-and-slug hash in a record's file name
BOUND = ("workspace", "kind", "slug", "draft_sha256", "site")  # what must equal the publish being asked for


class ApprovalError(Exception):
    """The approval cannot be written or read as asked. Maps to exit 3."""


class ApprovalExists(ApprovalError):
    """A live approval for these exact bytes exists. Maps to exit 2."""


def sha_of(path: Path) -> str | None:
    return sha256_file(path)


def target_site(ws, kind: str) -> str | None:
    """Where the piece goes: an article to cms.site; a Business Profile post is scheduled by hand, so no site."""
    if kind != "article":
        return None
    from mseo.cms import wordpress

    return wordpress.site_of(ws)


def record_path(ws, kind: str, slug: str, draft_sha256: str) -> Path:
    """One record per (draft bytes, kind, slug), so a wrong slug or kind is corrected by approving again."""
    piece = hashlib.sha256(f"{kind}\n{slug or ''}".encode("utf-8")).hexdigest()[:PIECE_CHARS]
    try:
        return batch_mod.approvals_dir() / ws.slug / FOLDER / f"{draft_sha256}-{kind}-{piece}.json"
    except batch_mod.BatchError as exc:
        raise ApprovalError(str(exc)) from None


def _now(now: dt.datetime | None) -> dt.datetime:
    return now or dt.datetime.now(dt.timezone.utc)


def _expired(rec: dict, now: dt.datetime) -> bool:
    try:
        return dt.datetime.fromisoformat(str(rec["expires_at"]).replace("Z", "+00:00")) <= now
    except (KeyError, ValueError):
        return True  # a record with no readable expiry is not a live approval


def _read(path: Path) -> dict | None:
    """The record, or None when there is none or it is not a JSON object. Read like the Ads approvals
    (batch._read_private): a symbolic link at the record or its folder, or a FIFO, raises ApprovalError."""
    try:
        text = batch_mod._read_private(path)
    except FileNotFoundError:
        return None
    except batch_mod.BatchError as exc:
        raise ApprovalError(str(exc)) from None
    except (OSError, ValueError):  # unreadable, or not UTF-8
        return None
    try:
        rec = json.loads(text)
    except ValueError:
        return None
    return rec if isinstance(rec, dict) else None


def _write(path: Path, rec: dict) -> None:
    """Write the record like the Ads approvals (batch._write_private): every folder from the approvals root down is
    0o700 and the file 0o600 whatever the umask, and a symbolic link on the way is refused (ApprovalError)."""
    try:
        batch_mod._write_private(path, rec)
    except batch_mod.BatchError as exc:
        raise ApprovalError(str(exc)) from None


def _expected(ws, draft, kind: str, slug: str) -> dict:
    return {"workspace": ws.slug, "kind": kind, "slug": slug or "", "draft_sha256": draft.sha,
            "site": target_site(ws, kind)}


def hint(ws, draft, kind: str, slug: str) -> str:
    rel = draft.path.relative_to(ws.root)
    return (f"mseo content approve {rel} --workspace {ws.slug} --kind {kind}"
            + (f" --slug {slug}" if slug else "") + " --by NAME")


def approve(ws, draft_path, kind: str, slug: str, *, by: str, stdin=None, require_tty: bool = True,
            now: dt.datetime | None = None, days: int = VALID_DAYS) -> dict:
    """Write the approval record for the draft's bytes as they are now. Written once while it is live."""
    if not (by or "").strip():
        raise ApprovalError("--by needs a name")
    if kind == "article" and not slug:
        raise ApprovalError("an article needs --slug (its WordPress slug and log entry)")
    tty = bool(getattr(stdin or sys.stdin, "isatty", lambda: False)())
    if require_tty and not tty:
        raise ApprovalError("content approve needs a terminal on stdin: an approval is typed by a person, not piped "
                            "or scripted")
    try:
        draft = check_mod.Draft.load(ws, draft_path, kind, slug)
    except check_mod.CouldNotRun as exc:
        raise ApprovalError(str(exc)) from None
    moment = _now(now)
    path = record_path(ws, kind, slug, draft.sha)
    want = _expected(ws, draft, kind, slug)
    existing = _read(path)
    # written once while it is live and says the same thing; an expired record, or one bound to another site, is replaced
    same = existing is None or all(existing.get(k) == want[k] for k in BOUND)
    if path.exists() and same and not (existing is not None and _expired(existing, moment)):
        raise ApprovalExists(f"an approval record for this draft exists ({path}); approvals are written once")
    rec = {"schema_version": SCHEMA, **want, "draft": str(draft.path.relative_to(ws.root)),
           "approved_by": by.strip(), "approved_at": record_mod.utc(moment),
           "expires_at": record_mod.utc(moment + dt.timedelta(days=days)), "tty": tty}
    _write(path, rec)
    return rec


STARTED = "publish_started_at"


def mark_started(ws, rec: dict, *, now: dt.datetime | None = None) -> dict:
    """Note on the record that a publish began while it was live. The record is the operator's and outside every
    workspace, so unlike the content log's `publishing` an agent cannot write this."""
    if rec.get(STARTED):
        return rec
    marked = {**rec, STARTED: record_mod.utc(_now(now))}
    _write(record_path(ws, rec["kind"], rec["slug"], rec["draft_sha256"]), marked)
    return marked


def matching(ws, draft, kind: str, slug: str, *, now: dt.datetime | None = None) -> tuple[dict | None, str | None]:
    """(record, None) when an approval covers exactly this publish, else (None, why). An expired record still counts
    when it carries `publish_started_at`: the publish began in time and is being resumed on the approved bytes."""
    run = f"run {hint(ws, draft, kind, slug)}"
    try:
        path = record_path(ws, kind, slug, draft.sha)
        rec = _read(path)
    except ApprovalError as exc:
        return None, str(exc)
    if rec is None:
        return None, f"no approval record for this draft ({draft.sha[:12]}): {run}"
    if rec.get("schema_version") != SCHEMA or not str(rec.get("approved_by") or "").strip():
        return None, f"the approval record {path} is not a {SCHEMA} record: {run}"
    want = _expected(ws, draft, kind, slug)
    wrong = [k for k in BOUND if rec.get(k) != want[k]]
    if wrong:
        return None, (f"the approval record is for another {' and '.join(wrong).replace('_', ' ')} "
                      f"({', '.join(str(rec.get(k)) for k in wrong)}): {run}")
    if not rec.get(STARTED) and _expired(rec, _now(now)):
        return None, f"the approval by {rec['approved_by']} expired on {str(rec.get('expires_at'))[:10]}: {run}"
    return rec, None


def label(rec: dict) -> str:
    """What the content log keeps: who and when, as the old free-text flag did."""
    return f"{rec['approved_by']} {str(rec['approved_at'])[:10]}"


def cmd_approve(args, ctx) -> int:
    from mseo.cli import CouldNotRun

    ws = ctx.open(args.workspace)
    try:
        rec = approve(ws, args.draft, args.kind, args.slug, by=args.by, stdin=ctx.stdin, days=args.days)
    except ApprovalExists as exc:
        ctx.emit({"status": "exists", "messages": [f"exists: {exc}"]})
        return EXIT_EXISTS
    except ApprovalError as exc:
        raise CouldNotRun(str(exc)) from None
    path = record_path(ws, rec["kind"], rec["slug"], rec["draft_sha256"])
    where = f" for {rec['site']}" if rec["site"] else ""
    ctx.emit({**rec, "status": "ok", "path": str(path), "messages": [
        f"approved {rec['draft']} ({rec['draft_sha256'][:12]}){where} by {rec['approved_by']}, until "
        f"{rec['expires_at'][:10]}", "any edit to the draft needs a new approval", f"record: {path}"]})
    return EXIT_OK


def _days(text: str) -> int:
    days = int(text)
    if not 1 <= days <= VALID_DAYS:
        raise ValueError(f"--days must be 1 to {VALID_DAYS}")
    return days


def register(csub, parents) -> None:
    a = csub.add_parser("approve", parents=[parents.workspace, parents.json],
                        help="Approve one draft for publishing (operator only, from a terminal)")
    a.add_argument("draft", help="Article (.md) or Business Profile post (.txt), inside the workspace")
    a.add_argument("--kind", required=True, choices=["article", "gbp"])
    a.add_argument("--slug", default="", help="Article slug (WordPress and the content log)")
    a.add_argument("--by", required=True, metavar="NAME", help="Who approves it")
    a.add_argument("--days", type=_days, default=VALID_DAYS, metavar="N",
                   help=f"How long the approval lasts (default and most: {VALID_DAYS})")
    a.set_defaults(func=cmd_approve, command_id="content approve")
