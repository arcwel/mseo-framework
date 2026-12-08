"""`mseo actions propose | approve | reject | apply | undo`: numbered action batches applied through the Google Ads API
(design §7).

propose  runs the tracking gate first. On a fail it writes a repair batch (tracking_repair: true) holding only the
         conversion_setting items tracking.repairs finds, so each lead counts once before anything is optimized on
         it; with no repair it can apply (a Sheet pull has no resource names) it refuses with exit 3.
         --ignore-tracking overrides: the repairs come first, the other items follow, and the batch records
         tracking_overridden. Then it reads the week's Ads tables and writes data/batches/<batch_id>.json
         (mseo.batch/2): every item carries its evidence rows, the before state, the after state, the Google Ads
         resource it changes (target.resource_name, or target.campaigns[] {name, resource_name} for a negative) and
         item_hash = sha256 of the canonical JSON of {type, target, before, after}. Tables from the Sheet path carry no
         resource names: those items are written `appliable: false` with the note SHEET_NOTE. A capped campaign whose
         budget is shared (budgets.shared) gets no budget item: raising it would raise every campaign on it. Nor does
         one whose budget mseo changed during or after the week. A negative is proposed only for campaigns that take
         one (NO_NEGATIVES) and, when the pull read them, do not have it yet. An item identical to one Google refused
         (apply ended it invalid) is not proposed again. Items
         still `proposed` in older batches become `expired`.
approve  appends one decision per item to the approval record OUTSIDE the workspace (always the operator's
reject   ~/.config/mseo/approvals/<slug>/<batch_id>.json, mseo.approval/2), the authoritative copy, and writes each
         item's status from it in the same call. A sealed agent cannot write there; that is the point: a directory
         inside the workspaces root is refused whatever the variable says, and the command needs a terminal on stdin
         (recorded as `tty: true`). One decision per item; a rejection needs a reason; an item whose hash no longer
         matches its content is refused.
apply    needs a current seal, verifies the record against the batch as it is now, and runs the five steps of §7
         through `mseo.ads.mutate` for every approved, appliable item: read and drift check, build, validate only,
         apply, re-read. Each item ends applied, drifted, invalid, failed or unconfirmed; each applied operation
         writes data/changes/<change_id>.json. --dry-run stops after the validation and writes nothing. A
         mseo.batch/1 batch is history only: apply refuses it.
undo     writes a one-item batch of type `undo` from a stored change record; it is approved and applied like any
         other batch. The change record is agent-writable, so the undo is bound to what mseo itself applied: when
         apply writes a change record it also writes the record's undo operation and the after-state the change set
         (its re-read) into <batch_id>.undo.json beside the approval record. An undo is proposed and applied only
         when its operation equals that stored undo, and its drift check compares a fresh read with the stored
         after-state, never the item's own `reread`. A change with no stored undo is undone by hand.

The batch content hash covers everything but each item's `status`, `note`, `detail`, `change_ids`, `applied_at` and
`measured`, so deciding, applying and loop measure never invalidate the record while any other edit to the file
does. Because `status` is outside the hash, apply also keeps a sent record next to the approval record
(<batch_id>.sent.json, written before the real mutate): an item in it, or one with change records or change_ids, is
never sent again from the same approval, whatever its status says (review Medium 5). One apply per workspace runs
at a time: a real apply holds an exclusive lock on apply.lock in the same folder, so two batches of one customer
never race on shared resources, and a second apply exits sending nothing. A dry run takes no lock and writes nothing.

The approvals folder and the folder of each workspace in it are mode 0o700, and every record written there
(approval, sent, undo, lock) 0o600, whatever the umask. Records and the lock are opened without following a symbolic
link: a symlinked record is refused, never read through.

approve and reject show what they will record and ask y/N before the decision is written (`confirm` is a required
argument). The preview is built from the operations apply will send (mutate.build): each operation's service, kind,
resource name and the fields it sets (match type and text, status, amount). The batch's own names, before/after and
notes are shown only on lines marked "label (from the batch file)": they are agent-writable and not checked against
anything apply sends.

Text from the account or the batch file (campaign, ad group and keyword names, notes, Google's errors) is printed
without control characters, so nothing can repaint the lines the operator approves."""

from __future__ import annotations

import contextlib
import copy
import datetime as dt
import errno
import fcntl
import hashlib
import json
import os
import pwd
import re
import secrets
import stat
import sys
import tempfile
import unicodedata
from pathlib import Path
from zoneinfo import ZoneInfo

from mseo import private_files, seal, workspace
from mseo.ads import TEMPLATES, tables
from mseo.ads import audit as audit_mod
from mseo.ads import tracking as tracking_mod
from mseo.adapters import google_ads_api
from mseo.fsutil import read_regular, write_json_atomic
from mseo.run import record as record_mod

BATCH_SCHEMA, BATCH_V1 = "mseo.batch/2", "mseo.batch/1"
APPROVAL_SCHEMA = "mseo.approval/2"
SCHEMA_FILES = {BATCH_SCHEMA: "batch.v2.json", BATCH_V1: "batch.v1.json"}
APPROVAL_FILE = "approval.v2.json"
BATCH_ID = re.compile(r"[0-9]{8}T[0-9]{6}Z-[a-z0-9-]+-[0-9a-f]{4}")  # always fullmatch: no trailing newline
SENT_SCHEMA = "mseo.approval-sent/1"
UNDO_SCHEMA = "mseo.approval-undo/1"  # <batch_id>.undo.json: change_id -> the undo mseo wrote and the state it set
API_TYPES = ("negative_keyword", "pause_keyword", "pause_ad_group", "budget", "conversion_setting", "undo")  # mseo.ads.mutate applies these
ALL_CAMPAIGNS = "*"
SHEET_NOTE = "proposed from Sheet data; re-propose after an API pull"
WRITTEN_NOTE = "a written recommendation; make this change by hand"
V1_REFUSED = "re-propose this batch"
SEEDS_NOTE = "a seed negative: apply first checks every campaign for it, and one that has it already ends the item drifted"
NO_NEGATIVES = ("SMART", "LOCAL_SERVICES")  # campaign types Google refuses a campaign negative keyword on
NEGATIVES = TEMPLATES / "negatives"
MATCH_WRAP = {"exact": "[{}]", "phrase": '"{}"', "broad": "{}"}
ENABLED = "ENABLED"
HASHED = ("type", "target", "before", "after")
UNHASHED_ITEM_KEYS = ("status", "note", "detail", "change_ids", "applied_at", "measured")
APPROVED, REJECTED, PROPOSED, EXPIRED = "approved", "rejected", "proposed", "expired"
DECISIONS = (APPROVED, REJECTED)
END_STATES = ("applied", "drifted", "invalid", "failed", "unconfirmed")
ALL = "all"  # decide every item still proposed (--all)


class BatchError(Exception):
    """The batch or the approval cannot be used as asked. Maps to exit 3."""


# ---------------------------------------------------------------- hashes and paths

def _canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def item_hash(item: dict) -> str:
    return hashlib.sha256(_canonical({k: item.get(k) for k in HASHED})).hexdigest()


def batch_content_sha256(batch: dict) -> str:
    """The batch without each item's state keys: stable across decide, apply and measure, changed by anything else."""
    body = copy.deepcopy(batch)
    body["items"] = [{k: v for k, v in item.items() if k not in UNHASHED_ITEM_KEYS} for item in body["items"]]
    return hashlib.sha256(_canonical(body)).hexdigest()


def operator_home() -> Path:
    """The operator's home from the account database. Never $HOME: a process can set that for itself."""
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def approvals_home() -> Path:
    return operator_home() / ".config" / "mseo" / "approvals"


SCRATCH = ("/tmp", "/private/tmp")  # world-writable on macOS, whatever TMPDIR says


def unsafe_location(folder: Path) -> str | None:
    """Why approval records must not live in `folder`, or None. A sealed agent can write inside its workspace and in
    scratch space, so a record found there proves nothing."""
    resolved = Path(folder).resolve()
    scratch = [(Path(p).resolve(), "scratch space") for p in (*SCRATCH, tempfile.gettempdir(),
                                                              os.environ.get("TMPDIR") or "/tmp")]
    for base, what in [(workspace.workspaces_root(), "the workspaces root"), *scratch]:
        if resolved == base or base in resolved.parents:
            return f"{folder} is inside {what} ({base}), which an agent can write"
    return None


def approvals_dir() -> Path:
    """Where approval records live: ~/.config/mseo/approvals of the operator's account, and nowhere else. Nothing in
    the environment moves it (review of the 2026-11-22 fixes, High 1): a sealed agent could set a variable inside its
    own script, forge a record in a folder it can write, and have `apply` or `publish` read it. The sandbox gives an
    agent no write access to the operator's ~/.config."""
    folder = approvals_home()
    unsafe = unsafe_location(folder)
    if unsafe:
        raise BatchError(f"approval records cannot be kept there: {unsafe}")
    return folder


DIR_MODE, FILE_MODE = private_files.DIR_MODE, private_files.FILE_MODE  # the approvals folder and its records
NOFOLLOW = private_files.NOFOLLOW
RECORDS = "approval records"


def _private_dir(folder: Path) -> None:
    """Create `folder` (the approvals folder or one inside it) and every folder between, mode 0o700; tighten one that
    exists with looser bits. A symbolic link or a non-folder on the way is refused (private_files.private_dir)."""
    try:
        private_files.private_dir(folder, approvals_dir(), what=RECORDS)
    except private_files.PrivateFileError as exc:
        raise BatchError(str(exc)) from None


def _linked(path: Path) -> BatchError:
    return BatchError(str(private_files.linked(path, RECORDS)))


def _write_private(path: Path, data: object) -> None:
    """Write JSON to `path` in the approvals folder, mode 0o600 whatever the umask (private_files.write_private). A
    symlink at the path or the temp path is refused (BatchError); other failures raise OSError."""
    try:
        private_files.write_private(path, data, approvals_dir(), what=RECORDS)
    except private_files.PrivateFileError as exc:
        raise BatchError(str(exc)) from None


def _read_private(path: Path) -> str:
    """The text of a record in the approvals folder, opened without following a symbolic link (a symlinked record or
    folder is refused with BatchError, a dangling one too: it is never read as missing). FileNotFoundError when there
    is no record; other OSError when it cannot be read."""
    try:
        return private_files.read_private(path, what=RECORDS)
    except private_files.PrivateFileError as exc:
        raise BatchError(str(exc)) from None


def approval_path(ws, batch_id: str) -> Path:
    return approvals_dir() / ws.slug / f"{check_id(batch_id)}.json"


def check_id(batch_id: str) -> str:
    if not (isinstance(batch_id, str) and BATCH_ID.fullmatch(batch_id)):
        raise BatchError(f"{batch_id!r} is not a batch id (<UTC stamp>-<slug>-<4 hex>)")
    return batch_id


def batch_path(ws, batch_id: str) -> Path:
    return ws.path("data", "batches", f"{check_id(batch_id)}.json")


def _schema_file(batch: dict) -> str:
    name = SCHEMA_FILES.get(batch.get("schema_version"))
    if name is None:
        raise BatchError(f"batch {batch.get('batch_id')} has schema {batch.get('schema_version')!r}, not "
                         f"{BATCH_SCHEMA} or {BATCH_V1}")
    return name


def load_batch(ws, batch_id: str) -> dict:
    """A batch of either version: mseo.batch/1 stays readable for history (loop measure, the reports)."""
    path = batch_path(ws, batch_id)
    try:
        batch = json.loads(read_regular(path).decode("utf-8"))
    except FileNotFoundError:
        raise BatchError(f"no batch {batch_id} in {ws.slug} ({path})") from None
    except OSError as exc:  # a FIFO, a device or a link planted at the batch path: refused, never waited on
        raise BatchError(f"batch {batch_id} could not be read ({exc})") from None
    except ValueError as exc:
        raise BatchError(f"batch {batch_id} is not JSON ({exc})") from None
    if not isinstance(batch, dict):
        raise BatchError(f"batch {batch_id} is not a JSON object")
    if batch.get("batch_id") != batch_id:
        raise BatchError(f"batch file {path.name} holds batch id {_clean(repr(batch.get('batch_id')))[:80]}, not "
                         f"{batch_id}; nothing read")
    record_mod.check_schema(_schema_file(batch), batch)
    if batch["workspace"] != ws.slug:
        raise BatchError(f"batch {batch_id} belongs to {batch['workspace']}, not {ws.slug}")
    return batch


def _current(batch: dict, verb: str) -> dict:
    if batch["schema_version"] != BATCH_SCHEMA:
        raise BatchError(f"batch {batch['batch_id']} is {batch['schema_version']}, history only: it cannot be {verb}; "
                         f"{V1_REFUSED} (`mseo actions propose`)")
    return batch


def save_batch(ws, batch: dict) -> None:
    record_mod.check_schema(_schema_file(batch), batch)
    write_json_atomic(batch_path(ws, batch["batch_id"]), batch)


def _batches(ws, versions: tuple[str, ...] = (BATCH_SCHEMA, BATCH_V1)) -> list[dict]:
    """The workspace's batches of the given versions, oldest first (batch ids start with their UTC stamp)."""
    folder = ws.path("data", "batches")
    out = []
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        try:
            batch = json.loads(read_regular(path).decode("utf-8"))
        except (OSError, ValueError):  # not a regular file (a FIFO, a link), or not JSON: never listed
            continue
        if not (isinstance(batch, dict) and isinstance(batch.get("batch_id"), str)
                and BATCH_ID.fullmatch(batch["batch_id"]) and batch["batch_id"] == path.stem):
            continue  # an id that is not a batch id, or not the file's name, is never listed (nor pasted)
        if batch.get("schema_version") in versions and batch.get("workspace") == ws.slug:
            out.append(batch)
    return out


MAX_ITEMS = 1000  # a batch never holds more; a huge --items range is a mistake, not a request


def parse_items(text: str) -> list[int]:
    """'1,3-5,9' -> [1, 3, 4, 5, 9]."""
    out: list[int] = []
    for part in (p.strip() for p in (text or "").split(",")):
        if not part:
            continue
        if "-" in part:
            a, _, b = part.partition("-")
            lo, hi = int(a), int(b)
            if hi < lo:
                raise ValueError(f"{part}: the range ends before it starts")
            if hi - lo >= MAX_ITEMS:
                raise ValueError(f"{part}: more than {MAX_ITEMS} items in one range")
            out += list(range(lo, hi + 1))
        else:
            out.append(int(part))
    if not out:
        raise ValueError("no item numbers given")
    return sorted(set(out))


# ---------------------------------------------------------------- seed negatives

def seed_list(name: str, _seen: tuple[str, ...] = ()) -> list[dict]:
    """The negatives of templates/ads/negatives/<name>.json, with the lists it extends first."""
    if name in _seen:
        raise BatchError(f"negative seed lists extend each other in a loop: {' -> '.join((*_seen, name))}")
    path = NEGATIVES / f"{name}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        raise BatchError(f"no negative seed list {name!r} under {NEGATIVES}") from None
    except ValueError as exc:
        raise BatchError(f"seed list {name} is not JSON ({exc})") from None
    base = seed_list(data["extends"], (*_seen, name)) if data.get("extends") else []
    own = [{"text": n["text"], "match": n.get("match", "broad"), "why": n.get("why", ""), "list": name}
           for n in data.get("negatives", [])]
    seen = {(n["text"].lower(), n["match"]) for n in base}
    return base + [n for n in own if (n["text"].lower(), n["match"]) not in seen]


def _negative(text: str, match: str) -> str:
    return MATCH_WRAP.get(match, "{}").format(text)


# ---------------------------------------------------------------- propose

def _join(*notes) -> str | None:
    return "; ".join(n for n in notes if n) or None


def _item(n: int, type_: str, target: dict, before, after, evidence: list[dict], expected: str, *, note: str | None = None,
          reversible: bool = True, appliable: bool = True) -> dict:
    item = {"n": n, "type": type_, "target": target, "before": before, "after": after, "evidence": evidence,
            "expected_metric": expected, "reversible": reversible, "status": PROPOSED, "appliable": appliable}
    note = _join(note, None if appliable else (SHEET_NOTE if type_ in API_TYPES else WRITTEN_NOTE))
    if note:
        item["note"] = note
    item["item_hash"] = item_hash(item)
    return item


def _known_negatives(ws, run_id: str) -> set[tuple[str, str, str]] | None:
    """{(campaign resource name, text, match type)} the Ads run found in place; None when the run did not read them
    (a Sheet run, or one from before the table existed)."""
    rows = tracking_mod.side_rows(ws, run_id, google_ads_api.NEGATIVES_FILE)
    return None if rows is None else {
        (r["campaign_resource_name"], r["text"].strip().lower(), r["match_type"].lower()) for r in rows}


def _past_items(ws) -> list[dict]:
    """The items of earlier v2 batches that the operator approved, by the approval record outside the workspace: a
    batch file is agent-writable, and a forged one must not hold back a proposal (audit 2026-12-07 finding 1). A file
    that does not validate is left out: expire_older names it in the new batch's warnings."""
    out = []
    for batch in _batches(ws, (BATCH_SCHEMA,)):
        try:
            record_mod.check_schema(_schema_file(batch), batch)
            rec = load_approval(ws, batch["batch_id"], missing_ok=True)
        except (record_mod.RecordInvalid, BatchError):
            continue
        approved = {(d["n"], d["item_hash"]) for d in rec["decisions"] if d["decision"] == APPROVED} if rec else set()
        out += [i for i in batch["items"] if (i["n"], item_hash(i)) in approved]
    return out


def _raised_since(ws, period: dict) -> set[str]:
    """The budgets mseo changed on or after the period's first day. That week ran, at least partly, on the old budget, so
    it cannot say whether the new one is too small."""
    tz = ZoneInfo(ws.config["timezone"])

    def day(stamp: str) -> str:
        try:
            return dt.datetime.fromisoformat(stamp).astimezone(tz).date().isoformat()
        except (ValueError, OverflowError):
            return ""  # not a time: the change cannot be placed, so it holds nothing back

    return {i["target"].get("resource_name") for i in _past_items(ws)
            if i["type"] == "budget" and i.get("status") == "applied" and i.get("applied_at")
            and day(i["applied_at"]) >= period["start"]}


def _same_change(item: dict) -> bytes:
    """What an item would change, whatever the week's figures: `before` holds that week's cost and clicks."""
    return _canonical({k: item.get(k) for k in ("type", "target", "after")})


def _refused_before(ws) -> set[bytes]:
    """The changes apply ended `invalid`: refused once, so asking again fails again. A different target or a different
    new value is another change and is proposed."""
    return {_same_change(i) for i in _past_items(ws) if i.get("status") == "invalid"}


def _rn(row: dict, key: str = "resource_name") -> str | None:
    return str(row.get(key) or "").strip() or None


def build_items(ws, data: dict, *, repairs_only: bool = False) -> list[dict]:
    """The week's proposals: the conversion tracking repairs first (tracking.repairs), then the rest. repairs_only:
    the tracking gate fails, so only the repairs are proposed; optimizing on miscounted leads waits for them."""
    t = audit_mod.active_only(data["tables"])
    cfg = ws.config["ads"]
    threshold = float(cfg["waste_threshold_usd"])
    min_clicks = int(cfg["min_clicks_before_pause"])
    # a paused campaign can share an enabled one's name: the enabled one is last, so it is the one the name means
    by_name = {c["campaign"]: c for c in sorted(t["campaigns"], key=lambda c: (c["status"] or "").upper() == ENABLED)}
    campaign_rn = {name: _rn(c) for name, c in by_name.items()}
    budget_rn = {name: _rn(c, "budget_resource_name") for name, c in by_name.items()}
    no_negatives = {name for name, c in by_name.items() if (c["campaign_type"] or "").upper() in NO_NEGATIVES}
    in_place = _known_negatives(ws, data["run_id"])
    refused = _refused_before(ws)
    items: list[dict] = []

    def add(*args, **kw):
        item = _item(len(items) + 1, *args, **kw)
        if _same_change(item) not in refused:
            items.append(item)

    def has_negative(campaign: str, text: str, match: str) -> bool:
        return (campaign_rn.get(campaign), text.strip().lower(), match) in (in_place or ())

    def with_campaigns(target: dict, names: list[str]) -> tuple[dict, bool]:
        """target plus campaigns[] {name, resource_name} when every campaign has its resource name."""
        refs = [{"name": name, "resource_name": campaign_rn.get(name)} for name in names]
        if refs and all(r["resource_name"] for r in refs):
            return {**target, "campaigns": refs}, True
        return target, False

    def with_resource(target: dict, rn: str | None) -> tuple[dict, bool]:
        return ({**target, "resource_name": rn}, True) if rn else (target, False)

    for r in tracking_mod.repairs(t["conversion_actions"], cfg["tracking"]):
        target, ok = with_resource({"name": r["name"]}, r["resource_name"])
        add("conversion_setting", target, r["before"], r["after"], r["evidence"], r["expected"], appliable=ok)
    if repairs_only:
        return items

    wasted = audit_mod.wasted_terms(t["search_terms"], threshold)
    for r in sorted(wasted, key=lambda r: -float(r["cost"] or 0)):
        if r["campaign"] in no_negatives or has_negative(r["campaign"], r["search_term"], "exact"):
            continue
        target, ok = with_campaigns({"campaign": r["campaign"], "text": r["search_term"], "match_type": "exact"},
                                    [r["campaign"]])
        add("negative_keyword", target,
            {"cost": r["cost"], "clicks": r["clicks"], "conversions": r["conversions"], "match_type": r["match_type"]},
            {"negative": _negative(r["search_term"], "exact")}, [r],
            f"cost on this term to 0 (was {r['cost']} over the search-term window)", appliable=ok)
    for k in t["keywords"]:
        if (k["status"] or "").upper() == ENABLED and float(k["clicks"] or 0) >= min_clicks and float(k["conversions"] or 0) == 0:
            target, ok = with_resource({"campaign": k["campaign"], "ad_group": k["ad_group"], "text": k["keyword"],
                                        "match_type": (k["match_type"] or "").lower()}, _rn(k))
            add("pause_keyword", target,
                {"status": k["status"], "clicks": k["clicks"], "cost": k["cost"], "conversions": k["conversions"]},
                {"status": "PAUSED"}, [k], f"cost on this keyword to 0 (was {k['cost']} for {int(float(k['clicks']))} clicks)",
                appliable=ok)
    shared = {b["campaign"] for b in t["budgets"] if str(b.get("shared") or "").strip().lower() in tracking_mod.TRUE_WORDS}
    raised = _raised_since(ws, data["period"])
    for c in audit_mod.capped_campaigns(t["campaigns"]):
        if c["campaign"] in shared:
            continue  # a shared budget raises every campaign on it; not proposed (audit L8)
        if budget_rn.get(c["campaign"]) in raised:
            continue  # judged again on the first full week after the change
        if float(c["conversions"] or 0) > 0 and c["budget"] is not None:
            before, after = float(c["budget"]), round(float(c["budget"]) * audit_mod.BUDGET_RAISE, 2)
            target, ok = with_resource({"campaign": c["campaign"]}, budget_rn.get(c["campaign"]))
            add("budget", target, {"budget": before, "lost_is_budget": c["lost_is_budget"], "conversions": c["conversions"]},
                {"budget": after}, [c], f"lost impression share (budget) below {audit_mod.LOST_IS_BUDGET:.0%}; conversions up",
                appliable=ok)
    for h in audit_mod.dead_hours(t["ad_schedule"], threshold, min_clicks):
        # campaign_names, not campaigns: batch.v2 types campaigns[] as {name, resource_name}, and this item is a
        # written recommendation that is never applied
        add("ad_schedule", {"hour": h["hour"], "campaign_names": h["campaigns"]},
            {"cost": h["cost"], "clicks": h["clicks"], "conversions": 0}, {"exclude_hour": h["hour"]}, [h],
            f"cost in hour {h['hour']} to 0 (was {h['cost']} over the week)", appliable=False)
    enabled = sorted(c["campaign"] for c in t["campaigns"]
                     if (c["status"] or "").upper() == ENABLED and c["campaign"] not in no_negatives)
    everywhere = not any((c["status"] or "").upper() == ENABLED and c["campaign"] in no_negatives for c in t["campaigns"])
    proposed = {i["target"]["text"].lower() for i in items if i["type"] == "negative_keyword"}
    for s in seed_list(cfg["negative_seed_list"]):
        missing = [name for name in enabled if not has_negative(name, s["text"], s["match"])]
        if s["text"].lower() in proposed or not missing:
            continue
        label = ALL_CAMPAIGNS if everywhere and missing == enabled else ", ".join(missing)
        target, ok = with_campaigns({"campaign": label, "text": s["text"], "match_type": s["match"]}, missing)
        add("negative_keyword", target, {"present": "unknown" if in_place is None else False},
            {"negative": _negative(s["text"], s["match"])}, [{"list": s["list"], "why": s["why"]}],
            "fewer off-intent clicks", note=SEEDS_NOTE if in_place is None else None, appliable=ok)
    return items


def new_batch_id(slug: str, now: dt.datetime | None = None, rand: str | None = None) -> str:
    stamp = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{stamp}-{slug}-{rand or secrets.token_hex(2)}"


def propose(ws, week: str, *, now: dt.datetime | None = None, ignore_tracking: bool = False) -> dict:
    """The tracking gate first: optimizing on bad conversion data is worse than not optimizing."""
    gate = tracking_mod.gate(ws, week, now=now)
    data = tables.load_week(ws, week)
    repair = gate["status"] == "fail" and not ignore_tracking
    failed = [c["name"] for c in gate["checks"] if c["status"] == "fail"]
    items = build_items(ws, data, repairs_only=repair)
    # a repair batch stands in for the refusal only when one of its appliable items repairs a failed check
    fixing = {r["resource_name"] for r in tracking_mod.repairs(data["tables"]["conversion_actions"],
                                                               ws.config["ads"]["tracking"])
              if r["fixes"] in failed and r["resource_name"]}
    if repair and not any(i["appliable"] and i["target"].get("resource_name") in fixing for i in items):
        raise BatchError(f"the tracking gate fails for {week} ({', '.join(failed)}) and mseo has no conversion setting "
                         "it can change to repair it (an API pull carries the resource names; a GA4 import that is "
                         "the only action counting its leads stays primary); fix the conversion setup (`mseo ads "
                         "tracking`) or run propose with --ignore-tracking to record the override in the batch")
    now = now or dt.datetime.now(dt.timezone.utc)
    batch = {"schema_version": BATCH_SCHEMA, "batch_id": new_batch_id(ws.slug, now), "workspace": ws.slug, "week": week,
             "created": record_mod.utc(now), "source_run_ids": [data["run_id"]], "items": items}
    if repair:
        batch["tracking_repair"] = True  # the gate fails: this batch holds only the conversion setting repairs
        batch["tracking_failed"] = failed
    elif gate["status"] == "fail":
        batch["tracking_overridden"] = True
    save_batch(ws, batch)
    warnings: list[str] = []
    batch["expired"] = expire_older(ws, batch["batch_id"], warnings=warnings)
    if warnings:
        batch["warnings"] = warnings
    return batch


def _stamp(batch_id: str) -> str:
    return batch_id.split("-", 1)[0]


def expire_older(ws, new_batch_id: str, *, warnings: list[str] | None = None) -> list[dict]:
    """Mark the items still `proposed` in v2 batches older than `new_batch_id` `expired`: the new batch asks again
    for whatever still fires. Returns [{batch_id, n}]. A v1 batch has no `expired` state and is history anyway.
    An older batch file that does not validate (agent-writable) is left as it is and named in `warnings`: one damaged
    file never stops a proposal (pentest 2026-11-26 F9)."""
    newer = _stamp(check_id(new_batch_id))
    out = []
    for batch in _batches(ws, (BATCH_SCHEMA,)):
        if batch["batch_id"] == new_batch_id or _stamp(batch["batch_id"]) >= newer:
            continue
        try:
            record_mod.check_schema(_schema_file(batch), batch)
        except (record_mod.RecordInvalid, BatchError) as exc:
            if warnings is not None:
                warnings.append(_clean(f"skipped data/batches/{batch['batch_id']}.json: it does not validate "
                                       f"({str(exc)[:200]}); its items were not expired"))
            continue
        hit = [i for i in batch["items"] if i.get("status", PROPOSED) == PROPOSED]
        for item in hit:
            item["status"] = EXPIRED
            out.append({"batch_id": batch["batch_id"], "n": item["n"]})
        if hit:
            save_batch(ws, batch)
    return out


def _clean(text) -> str:
    """Text for the terminal: no control characters (C0, DEL, C1, ESC), no format characters (bidi overrides,
    zero-width), no line or paragraph separators."""
    return "".join(c for c in str(text) if unicodedata.category(c) not in ("Cc", "Cf", "Zl", "Zp"))


def _target_text(item: dict) -> str:
    t = item["target"]
    parts = [t.get("name"), t.get("campaign"), t.get("ad_group"), t.get("text"), f"hour {t['hour']}" if "hour" in t else None,
             f"change {t['change_id']}" if t.get("change_id") else None]
    return _clean(" / ".join(str(p) for p in parts if p))


def item_lines(batch: dict, *, customer=None) -> list[str]:
    """One line per item: what apply will send for it (operation_lines, without the request bodies), then the batch
    file's own words as a label. The target named is always the one the operation changes (pentest 2026-11-26 F1)."""
    out = []
    for i in batch["items"]:
        sends = "; ".join(line for line in operation_lines(i, customer) if not line.startswith(BODY))
        out.append(_clean(f"{i['n']}. [{i.get('status', PROPOSED)}] {i['type']}: {sends} | {label_text(i)}"))
    return out


# ---------------------------------------------------------------- decide (approve, reject)

def load_approval(ws, batch_id: str, *, missing_ok: bool = False) -> dict | None:
    path = approval_path(ws, batch_id)
    try:
        rec = json.loads(_read_private(path))
    except FileNotFoundError:
        if missing_ok:
            return None
        raise BatchError(f"no approval record for {batch_id} ({path}); run `mseo actions approve` first") from None
    except OSError as exc:
        raise BatchError(f"approval record {path} could not be read ({exc})") from None
    except ValueError as exc:
        raise BatchError(f"approval record {path} is not JSON ({exc})") from None
    if not isinstance(rec, dict) or rec.get("schema_version") != APPROVAL_SCHEMA:
        raise BatchError(f"approval record {path} is not {APPROVAL_SCHEMA}; {V1_REFUSED}")
    record_mod.check_schema(APPROVAL_FILE, rec)
    if rec["batch_id"] != batch_id or rec["workspace"] != ws.slug:
        raise BatchError(f"approval record {path} is for {rec['workspace']}/{rec['batch_id']}, not {ws.slug}/{batch_id}")
    return rec


def decide(ws, batch_id: str, items, decision: str, *, by: str, confirm, reason: str | None = None,
           require_tty: bool = True, stdin=None, now: dt.datetime | None = None) -> dict:
    """Append one `decision` per item to the approval record and write each item's status from it. items: item
    numbers, or ALL for every item still proposed. Every check runs before anything is written.

    confirm(lines): required (re-check N6: no caller records a decision without a prompt). Called after every check
    and before anything is written, with preview_lines of the chosen items: the operations apply will send, the
    batch's own text only as labels (re-check N1); a false answer writes nothing (BatchError). `mseo actions approve`
    and `reject` pass one that prints the lines at the terminal and asks y/N (re-audit 2026-11-26 Low 5).

    A decision is a person's act: stdin must be a terminal. require_tty=False only skips the friendly refusal; the
    record's `tty` is still what stdin answers, and approval.v2 accepts only true."""
    if decision not in DECISIONS:
        raise BatchError(f"{decision!r} is not a decision ({' or '.join(DECISIONS)})")
    if not callable(confirm):
        raise BatchError("a decision needs confirm(lines): it is recorded only after the person says yes")
    if not (by or "").strip():
        raise BatchError("--by needs a name")
    reason = (reason or "").strip() or None
    if decision == REJECTED and not reason:
        raise BatchError("a rejection needs --reason: say why, so the next proposal can be judged against it")
    tty = bool((stdin or sys.stdin).isatty())
    verb = "approve" if decision == APPROVED else "reject"
    if not tty:
        why = (f"actions {verb} needs a terminal on stdin: a decision is typed by a person, not piped or scripted"
               if require_tty else "a decision record holds tty: true only; this stdin is not a terminal")
        raise BatchError(why)
    batch = _current(load_batch(ws, batch_id), "decided")
    rec = load_approval(ws, batch_id, missing_ok=True)
    sha = batch_content_sha256(batch)
    if rec is None:
        rec = {"schema_version": APPROVAL_SCHEMA, "batch_id": batch_id, "workspace": ws.slug, "batch_sha256": sha,
               "decisions": []}
    elif rec["batch_sha256"] != sha:
        raise BatchError(f"batch {batch_id} changed after its first decision; nothing decided ({V1_REFUSED})")
    by_n = {i["n"]: i for i in batch["items"]}
    decided = {d["n"]: d for d in rec["decisions"]}
    if items == ALL:
        chosen = [n for n, i in by_n.items() if i.get("status", PROPOSED) == PROPOSED and n not in decided]
        if not chosen:
            raise BatchError(f"no item of {batch_id} is still proposed; nothing to {verb}")
    else:
        chosen = list(items)
    for n in chosen:
        item = by_n.get(n)
        if item is None:
            raise BatchError(f"no item {n} in batch {batch_id} (items 1..{len(batch['items'])})")
        if n in decided:
            d = decided[n]
            raise BatchError(f"item {n} was already {d['decision']} by {d['by']} at {d['at']}; one decision per item")
        if item.get("status", PROPOSED) != PROPOSED:
            raise BatchError(f"item {n} is {item.get('status')}, not proposed; nothing decided")
        if item_hash(item) != item["item_hash"]:
            raise BatchError(f"item {n} hash differs from its content; the batch file was edited, nothing decided")
    if not confirm(preview_lines(batch, chosen, customer=customer_of(ws))):
        raise BatchError(f"nothing {decision}: the decision was not confirmed at the terminal")
    at = record_mod.utc(now or dt.datetime.now(dt.timezone.utc))
    new = []
    for n in chosen:
        d = {"n": n, "item_hash": by_n[n]["item_hash"], "decision": decision, "by": by.strip(), "at": at, "tty": tty}
        if reason:
            d["reason"] = reason
        new.append(d)
    rec = {**rec, "decisions": rec["decisions"] + new}
    record_mod.check_schema(APPROVAL_FILE, rec)
    try:
        _write_private(approval_path(ws, batch_id), rec)
    except OSError as exc:
        raise BatchError(f"the approval record of {batch_id} could not be written ({exc}); nothing decided") from None
    for n in chosen:
        by_n[n]["status"] = decision
    save_batch(ws, batch)
    return {**rec, "decided": chosen, "decision": decision}


def approve(ws, batch_id: str, items, *, by: str, confirm, now: dt.datetime | None = None, require_tty: bool = True,
            stdin=None) -> dict:
    return decide(ws, batch_id, items, APPROVED, by=by, confirm=confirm, require_tty=require_tty, stdin=stdin, now=now)


def reject(ws, batch_id: str, items, *, by: str, reason: str, confirm, now: dt.datetime | None = None,
           require_tty: bool = True, stdin=None) -> dict:
    return decide(ws, batch_id, items, REJECTED, by=by, confirm=confirm, reason=reason, require_tty=require_tty,
                  stdin=stdin, now=now)


def decision_lines(batch: dict, items: list[int], *, customer=None) -> list[str]:
    """What was decided, per item: its number, status and type, the operations apply will send (operation_lines:
    the resource each one changes, never a second key of the batch's), then the batch file's own words as a label."""
    by_n = {i["n"]: i for i in batch["items"]}
    out = []
    for n in items:
        item = by_n.get(n)
        if item is None:
            continue
        out.append(f"  {n}. [{item.get('status', PROPOSED)}] {item['type']}")
        out += [f"     {line}" for line in item_block(item, customer)]
    return [_clean(line) for line in out]


LABEL = "label (from the batch file)"
PREVIEW_NOTE = ("  (\"sends\" lines are the operations apply builds from the batch; names, before/after and notes on "
                f"\"{LABEL}\" lines are the batch file's own text, not read from the account or sent)")
ITEM_HEAD = re.compile(r"  [0-9]+\. \[")  # the first preview line of each item (a prefix: .match is meant)
BODY = "  request body "


def customer_of(ws) -> str | None:
    """The Google Ads customer apply sends to, for the preview's ownership check; None when none is configured."""
    try:
        return ws.account("google_ads")
    except (KeyError, TypeError, workspace.ConfigInvalid):
        return None


def _money(micros: str) -> str:
    return f"{int(micros) / 1_000_000:.2f}"


def operation_text(op) -> str:
    """One operation as apply sends it: service, kind, resource name and the fields it sets, from the body build
    made (never from the batch's labels)."""
    body = op.body if isinstance(op.body, dict) else {}
    if op.kind == "create":
        kw = (body.get("create") or {}).get("keyword") or {}
        neg = " negative" if (body.get("create") or {}).get("negative") else ""
        return (f"sends {op.service} create under {op.resource_name}:{neg} keyword {json.dumps(kw.get('text'))}, "
                f"match type {kw.get('matchType')}")
    if op.kind == "remove":
        return f"sends {op.service} remove {op.resource_name}: removes it"
    update = body.get("update") or {}
    if op.update_mask == "status":
        fields = f"status {update.get('status')}"
    elif op.update_mask == "amountMicros":
        micros = str(update.get("amountMicros"))
        fields = f"amount {_money(micros)} in the account currency (amountMicros {micros})" if micros.isascii() \
            and micros.isdigit() else f"amountMicros {micros}"
    elif op.service == "ConversionActionService":
        words = {"primaryForGoal": lambda v: f"primary for goal {json.dumps(v)}",
                 "countingType": lambda v: f"counting type {v}",
                 "phoneCallDurationSeconds": lambda v: f"call length {v} seconds"}
        fields = ", ".join(words[k](update[k]) if k in words else f"{k} (unknown field)"
                           for k in (op.update_mask or "").split(",") if k)
    else:
        fields = f"{op.update_mask} (unknown field)"
    return f"sends {op.service} update {op.resource_name}: {fields}"


def operation_lines(item: dict, customer=None) -> list[str]:
    """What apply will send for `item`, built the way apply builds it (mutate.build, no network): one "sends" line and
    the exact request body per operation, or why it sends nothing."""
    from mseo.ads import mutate

    if not item.get("appliable", True) or item["type"] not in API_TYPES:
        why = item.get("note") or (SHEET_NOTE if item["type"] in API_TYPES else WRITTEN_NOTE)
        return [f"sends nothing ({LABEL}: {why})"]
    try:
        ops = mutate.build(item, customer=customer)
        if customer is not None:
            for op in ops:
                mutate._resource(customer, op.resource_name)  # what apply's read refuses, refused here too
    except mutate.BAD_ITEM as exc:
        what = str(exc) if isinstance(exc, mutate.MutateError) else f"malformed item data ({type(exc).__name__}: {exc})"
        return [f"sends nothing: apply refuses this item ({what})"]
    out = []
    for op in ops:
        out += [operation_text(op), f"{BODY}{json.dumps(op.body, sort_keys=True, default=str)}"]
    return out


def item_block(item: dict, customer=None) -> list[str]:
    """An item as the operator reads it: what apply sends for it, then the batch's own words marked as a label."""
    return [*operation_lines(item, customer), label_text(item)]


def label_text(item: dict) -> str:
    """The batch file's own words for an item: agent-writable, shown only as a label."""
    extra = _join(item.get("note"), item.get("detail"))
    return (f"{LABEL}: {_target_text(item)}: {json.dumps(item.get('before'), default=str)} -> "
            f"{json.dumps(item.get('after'), default=str)}" + (f" ({extra})" if extra else ""))


def preview_lines(batch: dict, items: list[int], *, customer=None) -> list[str]:
    """What a decision is about to record, shown before it is written (re-check N1): per item its number, status and
    type, then the operations apply will send (operation_lines: built from the item as apply builds it, with the
    exact request body), then the batch file's labels on a line that says so. Cleaned like every terminal line."""
    by_n = {i["n"]: i for i in batch["items"]}
    out = []
    for n in items:
        item = by_n[n]
        out.append(f"  {n}. [{item.get('status', PROPOSED)}] {item['type']}")
        out += [f"     {line}" for line in item_block(item, customer)]
    out.append(PREVIEW_NOTE)
    return [_clean(line) for line in out]


def preview_count(lines: list[str]) -> int:
    """How many items a preview shows."""
    return sum(1 for line in lines if ITEM_HEAD.match(line))


# ---------------------------------------------------------------- apply

def _session(ws):
    """The Google Ads API session of mseo.<slug>.google_ads_api, as the API pulls open it."""
    from mseo import google_api
    from mseo.adapters import google_ads_api

    session = google_api.Session.from_workspace(ws, credential=google_ads_api.CREDENTIAL,
                                                relogin_hint=google_ads_api.RELOGIN.format(slug=ws.slug))
    google_ads_api._manager(session)
    return session


def _verified(ws, batch: dict) -> dict[int, dict]:
    """n -> its approved decision, after the record is checked against the batch as it is now."""
    batch_id = batch["batch_id"]
    rec = load_approval(ws, batch_id)
    if batch_content_sha256(batch) != rec["batch_sha256"]:
        raise BatchError(f"batch {batch_id} changed after its approval; nothing applied")
    by_n = {i["n"]: i for i in batch["items"]}
    approved = {}
    for d in rec["decisions"]:
        item = by_n.get(d["n"])
        if item is None or item["item_hash"] != d["item_hash"] or item_hash(item) != d["item_hash"]:
            raise BatchError(f"item {d['n']} differs from its approval record; nothing applied")
        if d["decision"] == APPROVED:
            approved[d["n"]] = d
    return approved


def sent_path(ws, batch_id: str) -> Path:
    """The sent record: the items of `batch_id` whose real mutate was sent, beside the approval record and as far out
    of an agent's reach."""
    return approvals_dir() / ws.slug / f"{check_id(batch_id)}.sent.json"


def load_sent(ws, batch_id: str) -> dict[int, dict]:
    """n -> {n, item_hash, at} for every item already sent from this approval. An unreadable record refuses the
    apply: it is not read as `nothing sent`."""
    path = sent_path(ws, batch_id)
    try:
        rec = json.loads(_read_private(path))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise BatchError(f"sent record {path} could not be read ({type(exc).__name__}); nothing applied") from None
    if not (isinstance(rec, dict) and rec.get("schema_version") == SENT_SCHEMA and rec.get("batch_id") == batch_id
            and rec.get("workspace") == ws.slug and isinstance(rec.get("sent"), list)
            and all(isinstance(e, dict) and isinstance(e.get("n"), int) for e in rec["sent"])):
        raise BatchError(f"sent record {path} is not a {SENT_SCHEMA} record for {ws.slug}/{batch_id}; nothing applied")
    return {e["n"]: e for e in rec["sent"]}


def mark_sent(ws, batch: dict, ns: list[int], at: str) -> None:
    """Add `ns` to the sent record before their mutate goes out. A failure here sends nothing."""
    batch_id = batch["batch_id"]
    by_n = {i["n"]: i for i in batch["items"]}
    sent = load_sent(ws, batch_id)
    for n in ns:
        sent[n] = {"n": n, "item_hash": by_n[n]["item_hash"], "at": at}
    rec = {"schema_version": SENT_SCHEMA, "batch_id": batch_id, "workspace": ws.slug,
           "sent": [sent[n] for n in sorted(sent)]}
    try:
        _write_private(sent_path(ws, batch_id), rec)
    except OSError as exc:
        raise BatchError(f"the sent record of {batch_id} could not be written ({exc}); nothing sent") from None


def _already_sent(ws, batch_id: str, item: dict, sent: dict[int, dict]) -> str | None:
    """Why `item` must not be sent again from this approval, or None."""
    n = item["n"]
    if n in sent:
        return f"already sent from this approval at {sent[n]['at']}; propose the change again"
    if item.get("change_ids"):
        return "already sent from this approval (it has change records); propose the change again"
    folder = ws.path("data", "changes")
    if folder.is_dir() and any(folder.glob(f"{batch_id}-{n}-*.json")):
        return "already sent from this approval (a change record exists); propose the change again"
    return None


LOCK_FILE = "apply.lock"  # never a batch id: those always fullmatch BATCH_ID


def lock_path(ws) -> Path:
    """The lock a real apply holds, one per workspace, beside the sent records (re-audit 2026-11-26 Low 6; re-check
    N6: two batches of one customer can touch the same resources, so they never apply at once)."""
    return approvals_dir() / ws.slug / LOCK_FILE


@contextlib.contextmanager
def apply_lock(ws):
    """An exclusive, non-blocking flock for the whole of one real apply in the workspace: the sent-record read, check
    and write, the mutate and the save. A second apply (of any batch of the workspace) that cannot take it raises
    BatchError before it reads or sends anything. The lock file is mode 0o600 and never opened through a symlink."""
    path = lock_path(ws)
    try:
        _private_dir(path.parent)
        fd = os.open(path, os.O_RDWR | os.O_CREAT | NOFOLLOW, FILE_MODE)
    except OSError as exc:
        if exc.errno == errno.ELOOP or path.is_symlink():
            raise _linked(path) from None
        raise BatchError(f"the apply lock {path} could not be opened ({exc}); nothing applied") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise BatchError(f"the apply lock {path} is not a regular file; nothing applied")
        os.fchmod(fd, FILE_MODE)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise BatchError(f"another `mseo actions apply` in workspace {ws.slug} is running (it holds {path}); "
                             "nothing sent. Let it finish, then run apply again: whatever it sent is skipped") from None
        yield
    finally:
        os.close(fd)  # closing the file releases the lock


# ---------------------------------------------------------------- undo bindings (re-audit 2026-11-26 Medium 3)

def undo_path(ws, batch_id: str) -> Path:
    """<batch_id>.undo.json beside the approval record: the undo operation and after-state of every change apply
    made from that batch. Out of an agent's reach, like the approval and sent records."""
    return approvals_dir() / ws.slug / f"{check_id(batch_id)}.undo.json"


def _change_batch(change_id: str) -> str:
    from mseo.ads import mutate

    if not (isinstance(change_id, str) and mutate.CHANGE_ID.fullmatch(change_id)):
        raise BatchError(f"{change_id!r} is not a change id (<batch_id>-<n>-<k>)")
    return check_id(change_id.rsplit("-", 2)[0])


def _binding_ok(entry) -> bool:
    return (isinstance(entry, dict) and isinstance(entry.get("customer_id"), str)
            and (entry.get("undo") is None or isinstance(entry.get("undo"), dict))
            and (entry.get("after") is None or isinstance(entry.get("after"), dict)))


def load_bindings(ws, batch_id: str) -> dict[str, dict]:
    """change_id -> {customer_id, undo, after} for the changes apply made from `batch_id`; {} when there are none.
    An unreadable or malformed file is refused, not read as `no bindings`."""
    path = undo_path(ws, batch_id)
    try:
        rec = json.loads(_read_private(path))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise BatchError(f"undo record {path} could not be read ({type(exc).__name__})") from None
    if not (isinstance(rec, dict) and rec.get("schema_version") == UNDO_SCHEMA and rec.get("batch_id") == batch_id
            and rec.get("workspace") == ws.slug and isinstance(rec.get("changes"), dict)
            and all(isinstance(k, str) and k.startswith(f"{batch_id}-") and _binding_ok(v)
                    for k, v in rec["changes"].items())):
        raise BatchError(f"undo record {path} is not a {UNDO_SCHEMA} record for {ws.slug}/{batch_id}")
    return rec["changes"]


def load_binding(ws, change_id: str) -> dict | None:
    """What mseo stored for `change_id` when it applied it, or None (a change from before bindings, or never
    applied by mseo)."""
    return load_bindings(ws, _change_batch(change_id)).get(change_id)


def write_binding(ws, change_id: str, *, customer_id: str, undo=None, after=None) -> None:
    """Store the undo operation of a change when its record is written, and the after-state when its re-read is
    known. The undo is written once: a second, different one is refused."""
    batch_id = _change_batch(change_id)
    changes = load_bindings(ws, batch_id)
    entry = dict(changes.get(change_id) or {"customer_id": customer_id, "undo": undo, "after": None})
    if entry["customer_id"] != customer_id or (change_id in changes and undo is not None and entry["undo"] != undo):
        raise BatchError(f"the stored undo of change {change_id} is written once; not replaced")
    if after is not None:
        entry["after"] = after
    changes[change_id] = entry
    _write_private(undo_path(ws, batch_id), {"schema_version": UNDO_SCHEMA, "batch_id": batch_id,
                                             "workspace": ws.slug, "changes": changes})


def apply(ws, batch_id: str, *, dry_run: bool = False, now: dt.datetime | None = None, session=None) -> dict:
    """The five steps of §7 for every approved, appliable item still `approved` in the batch (the record is the
    authority: a status edited to approved without a decision applies nothing) and never sent from this approval.
    session: tests pass a fake one. One real apply per workspace at a time (apply_lock); a dry run takes no lock
    and writes nothing (re-check N2).

    Once a mutate was sent the batch is saved whatever happens next (try/finally), so no applied item is left
    `approved` with its change records missing from the batch."""
    if dry_run:
        return _apply(ws, batch_id, dry_run=True, now=now, session=session)
    seal.require_current(ws)
    with apply_lock(ws):
        return _apply(ws, batch_id, dry_run=False, now=now, session=session)


def _apply(ws, batch_id: str, *, dry_run: bool, now: dt.datetime | None, session) -> dict:
    from mseo import google_api
    from mseo.ads import mutate

    batch = _current(load_batch(ws, batch_id), "applied")
    approved = _verified(ws, batch)
    sent = load_sent(ws, batch_id)
    by_n = {i["n"]: i for i in batch["items"]}
    todo, skipped = [], []
    for n in sorted(approved):
        item = by_n[n]
        if item.get("status") != APPROVED:
            skipped.append({"n": n, "type": item["type"], "why": f"already {item.get('status')}"})
        elif (why := _already_sent(ws, batch_id, item, sent)) is not None:
            skipped.append({"n": n, "type": item["type"], "why": why})
        elif not item.get("appliable", True) or item["type"] not in API_TYPES:
            skipped.append({"n": n, "type": item["type"], "why": item.get("note") or SHEET_NOTE})
        else:
            todo.append(item)
    stamp = record_mod.utc(now or dt.datetime.now(dt.timezone.utc))
    progress: dict[int, dict] = {}
    went_out: list[int] = []

    def on_send(ns: list[int]) -> None:
        mark_sent(ws, batch, ns, stamp)
        went_out.extend(ns)

    results = []
    if todo:
        approvals = {n: {"by": d["by"], "at": d["at"]} for n, d in approved.items()}
        try:
            session = session or _session(ws)
            results = mutate.run_items(session, ws.account("google_ads"), ws, batch, todo, approvals, dry_run=dry_run,
                                       now=now, on_send=None if dry_run else on_send, progress=progress)
        except (google_api.ApiError, mutate.MutateError) as exc:
            if not went_out:
                raise BatchError(f"batch {batch_id}: {exc}") from None
            results = _stopped(progress, went_out, exc)
        finally:
            if not dry_run and went_out:
                _save_states(ws, batch, by_n, results or _stopped(progress, went_out, None), stamp)
    out_items = [{"n": r["n"], "type": by_n[r["n"]]["type"], "state": r["state"], "detail": r["detail"],
                  "change_ids": r["change_ids"]} for r in results]
    if results and not dry_run and not went_out:
        _save_states(ws, batch, by_n, results, stamp)  # nothing was sent: drifted or invalid items only
    who = sorted({d["by"] for d in approved.values()})
    return {"batch_id": batch_id, "dry_run": dry_run, "items": out_items, "skipped": skipped,
            "approved_by": ", ".join(who)}


def _stopped(progress: dict[int, dict], went_out: list[int], exc) -> list[dict]:
    """The results known when run_items raised after sending: a sent item with no end state is unconfirmed."""
    why = f"the apply stopped after the send ({type(exc).__name__}: {exc})" if exc else "the apply stopped after the send"
    for n in went_out:
        r = progress.get(n)
        if r is not None and r["state"] is None:
            r["state"] = "unconfirmed"
            r["detail"] = "; ".join(filter(None, [r["detail"], f"{why}; check the account"]))
    return [r for r in progress.values() if r["state"] is not None]


def _save_states(ws, batch: dict, by_n: dict, results: list[dict], stamp: str) -> None:
    for r in results:
        item = by_n[r["n"]]
        item["status"] = r["state"]
        if r["detail"]:
            item["detail"] = r["detail"]
        if r["change_ids"]:
            item["change_ids"] = r["change_ids"]
        if r["state"] == "applied":
            item["applied_at"] = stamp
    save_batch(ws, batch)


def apply_lines(out: dict) -> list[str]:
    head = "dry run: validated only, nothing sent or written" if out["dry_run"] else "applied through the Google Ads API"
    lines = [f"batch {out['batch_id']}: {len(out['items'])} item(s) ({head})"]
    for r in out["items"]:
        lines.append(f"  {r['n']}. {r['type']}: {r['state']}" + (f" ({r['detail']})" if r["detail"] else "")
                     + (f"; change records {', '.join(r['change_ids'])}" if r["change_ids"] else ""))
    lines += [f"  {s['n']}. {s['type']}: skipped ({s['why']})" for s in out["skipped"]]
    return [_clean(line) for line in lines]


def apply_failed(out: dict) -> bool:
    """True when an item did not end where it was going (applied, or valid on a dry run)."""
    good = ("approved",) if out["dry_run"] else ("applied",)
    return any(r["state"] not in good for r in out["items"])


# ---------------------------------------------------------------- undo

def _undo_binding(rec: dict) -> str | None:
    """Why the record's undo operation is not the inverse of its own request, or None: an undo removes the criterion
    the request created (by the response's resource name), or updates the same field of the resource the request
    updated. apply checks the operation's shape again (mutate.undo_operation)."""
    op, req = rec.get("undo") or {}, rec.get("request") or {}
    if req.get("kind") == "create":
        created = (rec.get("response") or {}).get("resourceName")
        if op.get("kind") != "remove" or op.get("resource_name") != created:
            return f"a create is undone by removing {created!r}, not {op.get('kind')} {op.get('resource_name')!r}"
        return None
    if req.get("kind") == "update":
        if op.get("kind") != "update" or op.get("resource_name") != req.get("resource_name") \
                or op.get("update_mask") != req.get("update_mask") or op.get("service") != req.get("service"):
            return (f"an update of {req.get('resource_name')!r} ({req.get('update_mask')}) is undone by the same "
                    f"update, not {op.get('kind')} {op.get('resource_name')!r} ({op.get('update_mask')})")
        return None
    return f"a {req.get('kind')!r} request has no undo"


def undo(ws, change_id: str, *, now: dt.datetime | None = None) -> dict:
    """A one-item batch of type `undo` from the change record: target the changed resource, before = the re-read
    after the change (the drift check: the target must still be in that state), after = the stored undo operation.
    It is approved at the terminal and applied like any other batch."""
    from mseo.ads import mutate

    try:
        rec = mutate.load_change(ws, change_id)
    except mutate.MutateError as exc:
        raise BatchError(str(exc)) from None
    if rec.get("workspace") not in (None, ws.slug):
        raise BatchError(f"change {change_id} belongs to {rec['workspace']}, not {ws.slug}")
    if rec["undo"] is None:
        why = "an undo is not undone; propose the change again" if rec.get("type") == "undo" else \
            "it holds no undo operation"
        raise BatchError(f"change {change_id} cannot be undone: {why}")
    if rec["reread"] is None:
        raise BatchError(f"change {change_id} was never re-read, so the state to check before an undo is unknown; "
                         "check the account and propose the change by hand")
    now = now or dt.datetime.now(dt.timezone.utc)
    try:
        week = load_batch(ws, rec["batch_id"])["week"]
    except BatchError:
        week = record_mod.week_label(now.astimezone(dt.timezone.utc).date())
    op = rec["undo"]
    bound = _undo_binding(rec)
    if bound:
        raise BatchError(f"change {change_id} cannot be undone: its undo operation does not undo it ({bound}); check "
                         "the change record and the account, and propose the change by hand")
    stored = load_binding(ws, change_id)
    if stored is None or not isinstance(stored.get("undo"), dict) or not isinstance(stored.get("after"), dict):
        raise BatchError(f"change {change_id} cannot be undone through mseo: mseo holds no stored undo for it (a change "
                         "applied before undo records were kept, or one mseo did not apply); undo it by hand in "
                         "Google Ads")
    if mutate.op_key(op) != mutate.op_key(stored["undo"]) or stored["customer_id"] != rec.get("customer_id"):
        raise BatchError(f"change {change_id} cannot be undone: its change record's undo is not the undo mseo stored "
                         "when it applied the change (the record was edited); check the account and undo it by hand")
    op = stored["undo"]
    item = _item(1, "undo", {"resource_name": op["resource_name"], "change_id": change_id}, {"reread": stored["after"]},
                 {"undo": op}, [{"change_id": change_id, "batch_id": rec["batch_id"], "n": rec["n"],
                                 "type": rec.get("type", ""), "applied_at": rec["applied_at"]}],
                 f"puts back the state before change {change_id}")
    batch = {"schema_version": BATCH_SCHEMA, "batch_id": new_batch_id(ws.slug, now), "workspace": ws.slug, "week": week,
             "created": record_mod.utc(now), "source_run_ids": [], "items": [item]}
    save_batch(ws, batch)
    return batch
