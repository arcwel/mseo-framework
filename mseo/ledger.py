"""The record ledger: which run records and outcomes mseo wrote, kept outside the workspace (pentest 2026-11-26 F5
and F6; docs/designs/record-signing.md).

One file per job at ~/.config/mseo/ledger/<slug>/<job_id>.json; a record written outside a job (a hand pull, a
sign-in check: job_id null) goes in <slug>/hand/<run_id>.json. Each file is {"schema": "mseo.ledger/1", "slug",
"job_id", "entries": [...]}, entries only ever appended. An entry is {seq, path, kind, id, job_id, slug, sha256,
started, finished, written_at, key_id, mac}: `path` is relative to the workspace, `sha256` is taken over
signing.canonical of the parsed file, and `mac` is signing.mac over the entry without `mac`. A rewrite appends a new
entry for the same path; the latest entry for a path is the one that counts. A `void` entry ({..., void: <seq>,
reason}) cancels an earlier entry of the same file whose file was never written, or a rewrite cut short.

The hash ledger is always on. The MAC is added only when the workspace's seal marker says signed, with the seal's
key (signing.KEY_SERVICE); a signed workspace whose Keychain is locked at write time gets `mac: null, unsigned:
"keychain locked"`. Ledger files are written with private_files (0o700 folders, 0o600 files, no symlinks) and read
with read_private (a symlink, FIFO or non-regular file is refused at once).

`mseo ledger start` writes <slug>/_baseline.json: the cut-over time and every record and outcome already there with
its hash. Until then a workspace is checked as before the ledger existed. After it, a file counts only when its hash
matches the latest ledger entry for its path or, with no entry, the baseline's line for it. The first weekly or
monthly job after the upgrade starts the ledger itself, after the seal check and before any agent runs.

The entry is written before the file (as the seal marker is written before seal.json), so a crash in between leaves
an entry with no file, or with an older file: reported as a gap, never passed. The runner wrapper reconciles after
the child exits; `mseo ledger reconcile` does the same by hand. If the ledger cannot be written at all, the file is
still written (the job must always leave its outcome) and the watchdog reports it as not in the ledger.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path

from mseo import private_files, signing

SCHEMA = "mseo.ledger/1"
BASELINE_SCHEMA = "mseo.ledger-baseline/1"
BASELINE_FILE = "_baseline.json"
HAND = "hand"
WHAT = "record ledgers"
RECORD, OUTCOME = "record", "outcome"
KINDS = (RECORD, OUTCOME)
RUNS, OUTCOMES = ("data", "runs"), ("data", "outcomes")
RECORD_FILE = "record.json"
OPERATOR = "operator"
DOCTOR_CHECK = "record ledger"

NOT_IN = "not in the ledger"
CHANGED = "changed after mseo wrote it"
VOID_MISSING = "the job ended before the file was written"
VOID_ROLLBACK = "a rewrite was cut short: the file still holds the earlier version"
KEYCHAIN_LOCKED = "keychain locked"

# Conditions (watchdog findings, `mseo ledger check`)
UNVERIFIED_OUTCOME, UNVERIFIED_RECORD = "unverified_outcome", "unverified_record"
GAP, UNREADABLE, NOT_STARTED = "ledger_gap", "ledger_unreadable", "ledger_not_started"

NAME = re.compile(r"[0-9A-Za-z][0-9A-Za-z_.-]{0,127}")  # a job or run id used as a file name; always fullmatch


class LedgerError(Exception):
    """The ledger cannot be used: its folder is unsafe, a ledger file cannot be written, or a path is not a record
    or outcome of the workspace."""


class LedgerLocked(LedgerError):
    """A keyed reader of a signed workspace could not read the signing key (a locked Keychain): undecided, never
    pass."""


# ---------------------------------------------------------------- where

def root() -> Path:
    """~/.config/mseo/ledger of the operator's account, next to the approvals and the signing markers. Nothing in
    the environment moves it, and a folder an agent can write (the workspaces root, scratch space) is refused."""
    from mseo.ads import batch

    folder = batch.operator_home() / ".config" / "mseo" / "ledger"
    unsafe = batch.unsafe_location(folder)
    if unsafe:
        raise LedgerError(f"the record ledger cannot be kept there: {unsafe}")
    return folder


def slug_dir(slug: str) -> Path:
    from mseo import workspace

    if not isinstance(slug, str) or not workspace.SLUG_RE.fullmatch(slug):
        raise LedgerError(f"bad workspace slug {slug!r}")
    return root() / slug


def _name(value, what: str) -> str:
    if not isinstance(value, str) or not NAME.fullmatch(value):
        raise LedgerError(f"{what} {value!r} cannot name a ledger file")
    return value


def job_file(slug: str, job_id: str | None, run_id: str | None = None) -> Path:
    """<slug>/<job_id>.json, or <slug>/hand/<run_id>.json for a record written outside a job."""
    if job_id is not None:
        return slug_dir(slug) / f"{_name(job_id, 'job id')}.json"
    return slug_dir(slug) / HAND / f"{_name(run_id, 'run id')}.json"


def baseline_file(slug: str) -> Path:
    return slug_dir(slug) / BASELINE_FILE


# ---------------------------------------------------------------- hashes and MACs

def sha256(data) -> str:
    """SHA-256 of signing.canonical(data): the object a reader parsed is the object it hashes. ValueError or
    TypeError for data JSON cannot hold."""
    return hashlib.sha256(signing.canonical(data)).hexdigest()


def _body(entry: dict) -> dict:
    return {k: v for k, v in entry.items() if k != "mac"}


def entry_mac(entry: dict, key: bytes) -> str:
    return signing.mac(_body(entry), key)


def mac_ok(entry: dict, key: bytes) -> bool:
    try:
        return signing._same(entry.get("mac"), entry_mac(entry, key))
    except (ValueError, TypeError, RecursionError):
        return False


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class Signer:
    """How this workspace's entries are signed now: `signed` from the seal marker; `key` when the key could be read
    and is the marker's; `unsigned` says why a signed workspace's entry carries no MAC."""
    signed: bool
    key: bytes | None = None
    key_id: str | None = None
    unsigned: str | None = None


def signer(slug: str, keychain=None) -> Signer:
    """The signing state of `slug` for a writer. Never raises: a reason goes in `unsigned` instead."""
    try:
        marker = signing.read_marker(slug)
    except signing.SigningError as exc:
        return Signer(True, unsigned=f"signing marker unreadable ({exc})"[:200])
    if not signing.is_signed(marker):
        return Signer(False)
    want = marker.get("key_id")
    if not signing.keychain_usable(keychain):
        from mseo.secrets import Keychain

        keychain = Keychain()
    try:
        key = signing.get_key(keychain)
    except signing.SigningError as exc:
        return Signer(True, key_id=want, unsigned=str(exc)[:200])
    except Exception:  # noqa: BLE001 - CredentialError or a Keychain that refuses: the entry says so, unsigned
        return Signer(True, key_id=want, unsigned=KEYCHAIN_LOCKED)
    if key is None:
        return Signer(True, key_id=want, unsigned="the signing key is missing from the Keychain")
    if signing.key_id(key) != want:
        return Signer(True, key_id=want, unsigned=f"the Keychain key (key id {signing.key_id(key)}) is not the "
                                                  f"marker's (key id {want})")
    return Signer(True, key=key, key_id=want)


def _seal(entry: dict, sig: Signer) -> dict:
    entry["key_id"] = sig.key_id
    if sig.unsigned:
        entry["unsigned"] = sig.unsigned
    entry["mac"] = None
    if sig.key is not None:
        entry["mac"] = entry_mac(entry, sig.key)
    return entry


# ---------------------------------------------------------------- ledger files

def _new_doc(slug: str, job_id: str | None) -> dict:
    return {"schema": SCHEMA, "slug": slug, "job_id": job_id, "entries": []}


def _read_json_private(path: Path) -> object:
    text = private_files.read_private(path, what=WHAT)
    return json.loads(text)


def read_doc(path: Path) -> dict | None:
    """A ledger file, or None when there is none. LedgerError when it is a link, a FIFO, not regular or not a
    ledger."""
    try:
        doc = _read_json_private(path)
    except FileNotFoundError:
        return None
    except private_files.PrivateFileError as exc:
        raise LedgerError(str(exc)) from None
    except (OSError, ValueError) as exc:
        raise LedgerError(f"{path} could not be read ({type(exc).__name__})") from None
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA or not isinstance(doc.get("entries"), list):
        raise LedgerError(f"{path} is not a {SCHEMA} file")
    return doc


def _write_doc(path: Path, doc: dict) -> None:
    try:
        private_files.write_private(path, doc, root(), what=WHAT)
    except private_files.PrivateFileError as exc:
        raise LedgerError(str(exc)) from None
    except OSError as exc:
        raise LedgerError(f"the ledger file {path} could not be written ({type(exc).__name__}: {exc})") from None


def rel_path(ws_root: Path, path: Path) -> str:
    """`path` relative to the workspace, as a POSIX string under data/runs or data/outcomes. LedgerError otherwise."""
    base = Path(ws_root).resolve()
    full = Path(path).parent.resolve() / Path(path).name
    try:
        rel = full.relative_to(base)
    except ValueError:
        raise LedgerError(f"{path} is not inside the workspace {base}") from None
    if rel.parts[:2] not in (RUNS, OUTCOMES) or ".." in rel.parts:
        raise LedgerError(f"{rel} is not a run record or outcome path")
    return rel.as_posix()


def _identity(kind: str, data: dict) -> tuple[str, str | None, str | None]:
    """(slug, job_id, id) of a record or outcome."""
    if kind not in KINDS:
        raise LedgerError(f"unknown ledger kind {kind!r}")
    slug = data.get("workspace")
    job_id = data.get("job_id")
    ident = data.get("run_id") if kind == RECORD else job_id
    return slug, job_id, ident


def _resolve(ws, slug: str) -> tuple[Path, object]:
    """(workspace root, keychain) from `ws`, or from the slug when the caller has no Workspace."""
    if ws is not None:
        if ws.slug != slug:
            raise LedgerError(f"the file names workspace {slug!r}, not {ws.slug!r}")
        return ws.root, ws.keychain
    from mseo import workspace

    try:
        return workspace.workspace_dir(slug), None
    except workspace.WorkspaceError as exc:
        raise LedgerError(str(exc)) from None


def append(path: Path, data: dict, kind: str, *, ws=None, accepted_by: str | None = None) -> dict:
    """Append the entry for `data`, about to be written at `path`, to its job's ledger file and return it.
    LedgerError when the ledger cannot be written; the caller decides what that means."""
    slug, job_id, ident = _identity(kind, data)
    ws_root, keychain = _resolve(ws, slug)
    rel = rel_path(ws_root, path)
    target = _file_for(slug, rel, job_id, ident)
    doc = read_doc(target) or _new_doc(slug, job_id)
    entries = doc["entries"]
    entry = {"seq": _next_seq(entries), "path": rel, "kind": kind, "id": ident, "job_id": job_id, "slug": slug,
             "sha256": sha256(data), "started": data.get("started"), "finished": data.get("finished"),
             "written_at": _now()}
    if accepted_by:
        entry["accepted_by"] = accepted_by
    entry = _seal(entry, signer(slug, keychain))
    doc["entries"] = [*entries, entry]
    _write_doc(target, doc)
    return entry


def _next_seq(entries: list) -> int:
    seqs = [e.get("seq") for e in entries if isinstance(e, dict) and isinstance(e.get("seq"), int)]
    return max(seqs, default=0) + 1


def _file_for(slug: str, rel: str, job_id, ident) -> Path:
    """The ledger file a new entry for `rel` goes in: the one that already holds entries for the path (a rewrite
    stays with its first entry), else the job's (or the hand record's)."""
    try:
        index = load_index(slug, keyed=False)
    except LedgerError:
        index = None
    if index is not None and rel in index.files_by_path:
        return index.files_by_path[rel]
    return job_file(slug, job_id, ident)


def write_guarded(path: Path, data: dict, kind: str, *, ws=None) -> dict | None:
    """The writers' ledger step (record.write, outcome.write): the entry, or None with a warning on stderr when the
    ledger cannot be written. The file is written either way, and the watchdog then reports it as not in the
    ledger: a job must always leave its outcome."""
    try:
        return append(path, data, kind, ws=ws)
    except (LedgerError, ValueError, TypeError, OSError) as exc:
        print(f"warning: the record ledger was not written for {Path(path).name}: {exc}", file=sys.stderr)
        return None


# ---------------------------------------------------------------- the index (readers)

@dataclass
class Index:
    """Every ledger file of one workspace, read once."""
    slug: str
    started: bool = False
    cut_over: str | None = None
    baseline: dict = field(default_factory=dict)  # path -> sha256
    current: dict = field(default_factory=dict)  # path -> the entry that counts
    files_by_path: dict = field(default_factory=dict)  # path -> the ledger file that holds its entries
    docs: dict = field(default_factory=dict)  # ledger file -> its doc
    problems: list = field(default_factory=list)  # (condition, detail): ledger_unreadable
    signed: bool = False
    marker_key_id: str | None = None
    key: bytes | None = None
    key_error: str | None = None  # why a keyed reader could not read the key (LedgerLocked)
    keyed: bool = False

    # ------------------------------------------------ checks

    def verify(self, rel: str, data, *, keyed: bool | None = None) -> str | None:
        """None when `data` at `rel` is what mseo wrote, else why not. Before the ledger started everything passes.
        Keyed (a usable Keychain in a signed workspace) also checks the entry's MAC; LedgerLocked when the key
        could not be read."""
        if not self.started:
            return None
        try:
            digest = sha256(data)
        except (ValueError, TypeError, RecursionError):
            return CHANGED
        entry = self.current.get(rel)
        if entry is None:
            if rel not in self.baseline:
                return NOT_IN
            return None if self.baseline[rel] == digest else CHANGED
        if entry.get("sha256") != digest:
            return CHANGED
        if not self.signed:
            return None
        if not isinstance(entry.get("mac"), str) and not isinstance(entry.get("unsigned"), str):
            return "its ledger entry carries no MAC in a signed workspace"
        if not (self.keyed if keyed is None else keyed):
            return None
        return self._mac_problem(entry)

    def _mac_problem(self, entry: dict) -> str | None:
        if self.key_error:
            raise LedgerLocked(self.key_error)
        if not isinstance(entry.get("mac"), str):
            return f"its ledger entry was written without a MAC ({entry.get('unsigned') or 'no reason given'})"
        if entry.get("key_id") != self.marker_key_id or self.key is None:
            return (f"its ledger entry is signed with key id {entry.get('key_id')}, which no key on this install can "
                    "check")
        if not mac_ok(entry, self.key):
            return "its ledger entry's MAC does not verify"
        return None

    def gaps(self, ws_root: Path) -> list[dict]:
        """Entries that count whose file is not there (and was not voided)."""
        base = Path(ws_root)
        out = []
        for rel, entry in sorted(self.current.items()):
            p = base / rel
            if not p.exists() and not p.is_symlink():
                out.append(entry)
        return out

    def job_entries(self, job_id: str) -> tuple[Path, list[dict]]:
        target = job_file(self.slug, job_id)
        return target, list((self.docs.get(target) or {}).get("entries") or [])


def _usable(entry) -> bool:
    return (isinstance(entry, dict) and isinstance(entry.get("seq"), int) and isinstance(entry.get("path"), str)
            and entry.get("kind") in (*KINDS, "void"))


def current_of(entries: list[dict]) -> dict[str, dict]:
    """path -> the entry that counts in one file's entries: the latest one neither void nor voided."""
    voided = {e.get("void") for e in entries if isinstance(e, dict) and e.get("kind") == "void"}
    out: dict[str, dict] = {}
    for e in sorted((e for e in entries if _usable(e)), key=lambda e: e["seq"]):
        if e["kind"] == "void" or e["seq"] in voided:
            continue
        out[e["path"]] = e
    return out


def _ledger_files(folder: Path, problems: list) -> list[Path]:
    """The job files and hand files of one slug folder, without following a link; a link or a non-regular file is a
    problem (read_private refuses it again on the read)."""
    out = []
    for sub in (folder, folder / HAND):
        try:
            st = os.lstat(sub)
        except FileNotFoundError:
            continue
        except OSError as exc:
            problems.append((UNREADABLE, f"{sub}: {exc}"))
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            problems.append((UNREADABLE, f"{sub}: a symbolic link or not a folder"))
            continue
        try:
            names = sorted(os.listdir(sub))
        except OSError as exc:
            problems.append((UNREADABLE, f"{sub}: {exc}"))
            continue
        for name in names:
            p = sub / name
            if name == BASELINE_FILE or name == HAND or not name.endswith(".json"):
                if name not in (BASELINE_FILE, HAND) and not name.endswith(".tmp"):
                    problems.append((UNREADABLE, f"{p}: not a ledger file"))
                continue
            out.append(p)
    return out


def load_index(slug: str, *, keychain=None, keyed: bool | None = None) -> Index:
    """Every ledger file of `slug`. A file that cannot be read is a ledger_unreadable problem and its entries are
    lost (the files it listed become unverified). `keyed` (default: whether `keychain` is usable) reads the signing
    key for MAC checks; a key that cannot be read is kept as `key_error`, raised by the first keyed check."""
    index = Index(slug)
    folder = slug_dir(slug)
    try:
        doc = _read_json_private(baseline_file(slug))
    except FileNotFoundError:
        doc = None
    except (OSError, ValueError, private_files.PrivateFileError) as exc:
        index.started = True  # fail closed: a damaged baseline grandfathers nothing
        index.problems.append((UNREADABLE, f"{baseline_file(slug)}: {type(exc).__name__}: {exc}"))
        doc = None
    if doc is not None:
        if isinstance(doc, dict) and doc.get("schema") == BASELINE_SCHEMA and isinstance(doc.get("files"), dict):
            index.started, index.cut_over = True, doc.get("cut_over")
            index.baseline = {k: v for k, v in doc["files"].items() if isinstance(k, str) and isinstance(v, str)}
        else:
            index.started = True
            index.problems.append((UNREADABLE, f"{baseline_file(slug)}: not a {BASELINE_SCHEMA} file"))
    every: list[tuple[str, Path, dict]] = []
    for path in _ledger_files(folder, index.problems):
        try:
            d = read_doc(path)
        except LedgerError as exc:
            index.problems.append((UNREADABLE, str(exc)))
            continue
        if d is None:
            continue
        index.docs[path] = d
        for entry in current_of(d["entries"]).values():
            every.append((str(entry.get("written_at") or ""), path, entry))
        for e in d["entries"]:
            if _usable(e) and e["kind"] != "void":
                index.files_by_path.setdefault(e["path"], path)
    for _, _path, entry in sorted(every, key=lambda t: (t[0], t[2]["seq"])):
        index.current[entry["path"]] = entry  # the latest across files wins
    try:
        marker = signing.read_marker(slug)
    except signing.SigningError as exc:
        marker = None
        index.problems.append((UNREADABLE, f"the signing marker cannot be used: {exc}"))
    index.signed = signing.is_signed(marker)
    index.marker_key_id = marker.get("key_id") if index.signed else None
    index.keyed = signing.keychain_usable(keychain) if keyed is None else keyed
    if index.signed and index.keyed:
        try:
            index.key = signing.get_key(keychain)
        except signing.SigningError as exc:
            index.key_error = None
            index.problems.append((UNREADABLE, str(exc)))
        except Exception as exc:  # noqa: BLE001 - CredentialError: a locked Keychain is undecided, never pass
            index.key_error = f"the Keychain could not be read to check the record ledger's MACs ({exc})"
    return index


def index_for(ws, *, keyed: bool | None = None) -> Index:
    return load_index(ws.slug, keychain=ws.keychain, keyed=keyed)


# ---------------------------------------------------------------- the workspace's files

def workspace_files(ws_root: Path) -> list[tuple[str, str, Path]]:
    """(kind, relative path, path) of every run record and outcome in the workspace, test runs included, without
    following a link."""
    base = Path(ws_root)
    out = []
    for kind, parts, match in ((RECORD, RUNS, lambda n: n == RECORD_FILE), (OUTCOME, OUTCOMES, lambda n: n.endswith(".json"))):
        top = base.joinpath(*parts)
        if top.is_symlink() or not top.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(top, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if not (Path(dirpath) / d).is_symlink())
            for name in sorted(filenames):
                if match(name):
                    p = Path(dirpath) / name
                    out.append((kind, p.relative_to(base).as_posix(), p))
    return out


def _read_ws_json(path: Path):
    from mseo.fsutil import read_regular

    return json.loads(read_regular(path).decode("utf-8"))


# ---------------------------------------------------------------- start (baseline)

def start(ws, *, dry_run: bool = False) -> dict:
    """Write the baseline: the cut-over time and every record and outcome already in the workspace with its hash.
    Nothing is written when the ledger has started already or with `dry_run`."""
    path = baseline_file(ws.slug)
    index = load_index(ws.slug, keyed=False)
    if index.started:
        return {"started": True, "already": True, "cut_over": index.cut_over, "files": [], "skipped": [],
                "written": False}
    files, skipped = {}, []
    for _, rel, p in workspace_files(ws.root):
        try:
            files[rel] = sha256(_read_ws_json(p))
        except (OSError, ValueError, TypeError) as exc:
            skipped.append({"path": rel, "why": f"{type(exc).__name__}: {exc}"[:200]})
    doc = {"schema": BASELINE_SCHEMA, "slug": ws.slug, "cut_over": _now(), "files": files}
    if not dry_run:
        _write_doc(path, doc)
    return {"started": not dry_run, "already": False, "cut_over": doc["cut_over"],
            "files": [{"path": k, "sha256": v} for k, v in sorted(files.items())], "skipped": skipped,
            "written": not dry_run}


def ensure_started(ws) -> dict | None:
    """The jobs' automatic start: the baseline when there is none yet, else nothing. Never raises: a ledger that
    cannot be started is reported by the watchdog (ledger_not_started) and doctor."""
    try:
        if load_index(ws.slug, keyed=False).started:
            return None
        return start(ws)
    except (LedgerError, OSError) as exc:
        print(f"warning: the record ledger could not be started for {ws.slug}: {exc}", file=sys.stderr)
        return None


# ---------------------------------------------------------------- reconcile

def reconcile(ws, job_id: str, *, dry_run: bool = False) -> list[dict]:
    """After a job: void each entry of the job whose file is missing, and each newer entry of a rewrite cut short
    (the file still holds an earlier entry's hash). Returns the voids appended (or that would be)."""
    target = job_file(ws.slug, job_id)
    doc = read_doc(target)
    if doc is None:
        return []
    entries = list(doc["entries"])
    voids = []
    sig = signer(ws.slug, ws.keychain)
    for rel, entry in sorted(current_of(entries).items()):
        p = Path(ws.root) / rel
        reason = None
        if not p.exists() and not p.is_symlink():
            reason = VOID_MISSING
        else:
            try:
                digest = sha256(_read_ws_json(p))
            except (OSError, ValueError, TypeError):
                continue
            earlier = {e.get("sha256") for e in entries if _usable(e) and e["kind"] != "void" and e["path"] == rel
                       and e["seq"] < entry["seq"] and e["seq"] not in {v.get("void") for v in entries
                                                                       if isinstance(v, dict)}}
            if digest != entry.get("sha256") and digest in earlier:
                reason = VOID_ROLLBACK
        if reason is None:
            continue
        void = {"seq": _next_seq(entries), "path": rel, "kind": "void", "void": entry["seq"], "id": entry.get("id"),
                "job_id": entry.get("job_id"), "slug": ws.slug, "sha256": None, "reason": reason,
                "written_at": _now()}
        void = _seal(void, sig)
        entries.append(void)
        voids.append(void)
    if voids and not dry_run:
        _write_doc(target, {**doc, "entries": entries})
    return voids


def job_run_ids(ws, job_id: str) -> list[str]:
    """The run ids of the records this job wrote, from its ledger file: the entries that count and whose file is
    there. The wrapper names these in the outcome, never what a folder scan finds."""
    try:
        doc = read_doc(job_file(ws.slug, job_id))
    except LedgerError:
        return []
    out = []
    for rel, entry in current_of((doc or {}).get("entries") or []).items():
        p = Path(ws.root) / rel
        if entry["kind"] == RECORD and isinstance(entry.get("id"), str) and not p.parent.is_symlink() and p.is_file():
            out.append(entry["id"])
    return sorted(set(out))


# ---------------------------------------------------------------- accept

def accept(ws, rel: str, *, dry_run: bool = False) -> dict:
    """Append an entry with accepted_by: operator for the file now at `rel`, which the operator has looked at."""
    rel = Path(rel).as_posix()
    p = Path(ws.path(*Path(rel).parts))
    rel = rel_path(ws.root, p)
    data = _read_ws_json(p)
    if not isinstance(data, dict):
        raise LedgerError(f"{rel} is not a JSON object")
    kind = RECORD if rel.startswith("/".join(RUNS) + "/") else OUTCOME
    if data.get("workspace") != ws.slug:
        raise LedgerError(f"{rel} names workspace {data.get('workspace')!r}, not {ws.slug!r}")
    if dry_run:
        return {"path": rel, "kind": kind, "sha256": sha256(data), "written": False}
    entry = append(p, data, kind, ws=ws, accepted_by=OPERATOR)
    return {**entry, "written": True}


# ---------------------------------------------------------------- check (CLI, doctor)

def _source(kind: str, data) -> str | None:
    if kind == RECORD and isinstance(data, dict) and isinstance(data.get("source"), str):
        return data["source"]
    return None


def check(ws, *, keyed: bool = False) -> dict:
    """Every finding of the workspace's ledger: unverified files, gaps and unreadable ledger files."""
    index = index_for(ws, keyed=keyed)
    findings = [{"condition": c, "source": None, "detail": d} for c, d in index.problems]
    if not index.started:
        findings.append({"condition": NOT_STARTED, "source": None,
                         "detail": f"the record ledger has not started: run mseo ledger start --workspace {ws.slug}"})
        return {"started": False, "signed": index.signed, "findings": findings, "entries": len(index.current)}
    for kind, rel, p in workspace_files(ws.root):
        try:
            data = _read_ws_json(p)
        except (OSError, ValueError):
            continue  # the watchdog reports an unreadable workspace file on its own
        why = index.verify(rel, data, keyed=keyed)
        if why:
            findings.append({"condition": UNVERIFIED_RECORD if kind == RECORD else UNVERIFIED_OUTCOME,
                             "source": _source(kind, data), "detail": f"{rel}: {why}"})
    for entry in index.gaps(ws.root):
        findings.append({"condition": GAP, "source": None,
                         "detail": f"{entry['path']}: in the ledger (job {entry.get('job_id') or 'none'}) but not in "
                                   f"the workspace; run mseo ledger reconcile --workspace {ws.slug} --job "
                                   f"{entry.get('job_id')}" if entry.get("job_id") else
                                   f"{entry['path']}: in the ledger but not in the workspace"})
    macs = [e for e in index.current.values() if isinstance(e.get("mac"), str)]
    return {"started": True, "signed": index.signed, "cut_over": index.cut_over, "findings": findings,
            "entries": len(index.current), "maced": len(macs), "baseline": len(index.baseline)}


def doctor_item(ws) -> dict:
    try:
        r = check(ws)
    except LedgerError as exc:
        return {"check": DOCTOR_CHECK, "ok": False, "detail": str(exc)}
    if not r["started"]:
        return {"check": DOCTOR_CHECK, "ok": True,
                "detail": f"not started; the next job starts it, or run mseo ledger start --workspace {ws.slug}"}
    unverified = sum(f["condition"] in (UNVERIFIED_RECORD, UNVERIFIED_OUTCOME) for f in r["findings"])
    gaps = sum(f["condition"] == GAP for f in r["findings"])
    unreadable = sum(f["condition"] == UNREADABLE for f in r["findings"])
    macs = (f"{r['maced']} of {r['entries']} entries MACed" if r["signed"] else "hash only (workspace not signed)")
    detail = (f"started {r['cut_over']}; {unverified} unverified file(s), {gaps} gap(s)"
              + (f", {unreadable} unreadable ledger file(s)" if unreadable else "") + f"; {macs}")
    if r["findings"]:
        detail += f"; see mseo ledger check --workspace {ws.slug}"
    return {"check": DOCTOR_CHECK, "ok": not r["findings"], "detail": detail}
