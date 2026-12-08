"""`mseo release export`: the public copy of the framework, from one commit, refused while it names a customer.

    mseo release export --to PUBLIC_CHECKOUT [--ref REF] [--source CHECKOUT] [--deny-file FILE] [--commit] [--dry-run]

takes the commit `REF` (default HEAD; never the working tree) and keeps only EXPORT_PATHS: the package, templates,
the workspace template, tests, the runbook and the project files. Audits, pentest logs, design notes and history
stay private. Every kept file is searched for:

- each real workspace's identifying values (the same needles as `mseo lint customer-strings`),
- each workspace folder name under the workspaces root (a slug in a comment says who the customer is),
- each line of the deny file (MSEO_EXPORT_DENY, default ~/.config/mseo/export-deny.txt): short names, the
  operator's own name, anything the two above cannot know. A line is a literal phrase or `/regex/`; `#` comments.
  The file lives outside the repo because its contents are the secret.
- any US-phone-shaped number, where `mseo lint customer-strings` reports one (not in tests/workspaces/ or a
  validation/ folder, and not allowed in the commit's lint/allow.txt).

File paths and link targets are searched too, and each file's text again with its line breaks folded, so a name
wrapped across two lines is found. Letters around a value make it another word; `_` and digits do not.

Any hit blocks the export and the target is left as it was. The target must be a clean checkout of another repo
(never the private one or a worktree of it), and with --commit its git identity must not name anyone on the lists.
Otherwise the target's tracked files are replaced by the export (its .git and ignored files stay, files the
framework dropped are removed; a failed copy puts the checkout back) and, with --commit, committed there as
`mseo <version>` in one commit, so the public history never carries a private commit. Pushing stays a manual step.

Exit codes: 0 exported (or nothing changed) · 1 blocked by a hit · 3 could not run.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from pathlib import Path

from mseo import lint_strings, release
from mseo.exits import EXIT_FAIL, EXIT_OK

EXPORT_PATHS = (
    ".claude/settings.json", ".githooks/", ".github/", ".gitignore", ".gitleaks.toml", ".python-version",
    "CHANGELOG.md", "LICENSE", "README.md", "bin/", "docs/README.md", "docs/runbook/", "lint/", "mseo/",
    "pyproject.toml", "templates/", "tests/", "uv.lock", "workspace-template/",
)
DEFAULT_DENY = "~/.config/mseo/export-deny.txt"
MIN_SLUG_CHARS = 2


class ExportError(Exception):
    """The export cannot run (no deny file, the target is not a git checkout, git failed). Maps to exit 3."""


def workspace_roots() -> list[Path]:
    return [lint_strings.real_root()]


def deny_path() -> Path:
    return Path(os.environ.get("MSEO_EXPORT_DENY") or DEFAULT_DENY).expanduser()


def _bounded(phrase: str) -> re.Pattern:
    """Letters around the phrase make it another word; digits and `_` do not (`acme_url`, `acme2024` are hits)."""
    return re.compile(r"(?<![A-Za-z])" + re.escape(phrase) + r"(?![A-Za-z])", re.I)


def load_deny(path: Path) -> list[lint_strings.Needle]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise ExportError(f"the deny file {path} could not be read ({type(exc).__name__}): create it with one name "
                          "per line (see `mseo release export --help`)") from None
    out = []
    for n, raw in enumerate(lines, 1):
        term = raw.strip()
        if not term or term.startswith("#"):
            continue
        if len(term) > 2 and term.startswith("/") and term.endswith("/"):
            try:
                pattern = re.compile(term[1:-1], re.I)
            except re.error as exc:
                raise ExportError(f"{path}:{n}: bad regex ({exc})") from None
        else:
            pattern = _bounded(term)
        out.append(lint_strings.Needle(term, None, "deny-file", regex=pattern))
    return out


def slug_needles(roots: list[Path]) -> list[lint_strings.Needle]:
    return [lint_strings.Needle(p.name, p.name, "workspace-slug", regex=_bounded(p.name))
            for root in roots if root.is_dir() for p in sorted(root.iterdir())
            if p.is_dir() and not p.name.startswith(".") and len(p.name) >= MIN_SLUG_CHARS]


def _kept(paths: list[str]) -> list[str]:
    return [p for p in paths if any(p == k or (k.endswith("/") and p.startswith(k)) for k in EXPORT_PATHS)]


def _stage(source: Path, commit: str, staging: Path, run) -> list[str]:
    listed = release._step(run, ["git", "-C", str(source), "ls-tree", "-r", "-z", "--name-only", commit], "git ls-tree")
    files = _kept([p for p in listed.split("\0") if p])
    specs = [k.rstrip("/") for k in EXPORT_PATHS if any(f == k or f.startswith(k) for f in files)]
    tar = staging.parent / "export.tar"
    release._step(run, ["git", "-C", str(source), "archive", "--format=tar", "--output", str(tar), commit, "--",
                        *(f":(literal){s}" for s in specs)], "git archive")
    release._step(run, ["tar", "-xf", str(tar), "-C", str(staging)], "tar")
    return files


PHONE_SHAPE = "pattern:us_phone"


def _named(text: str, rel: str, items: list[lint_strings.Needle], allow=()) -> list[dict]:
    """Every hit on a customer value, a slug or a denied term, anywhere. A number that is only phone-shaped (no
    workspace's own) is kept where `mseo lint customer-strings` reports it: outside tests/workspaces/ and validation/
    folders, unless lint/allow.txt (`allow`) allows it. It may be the phone of a customer whose workspace is not on
    this Mac (audit 2026-12-06, e164-phone-missed-by-export). The street-address shape is not a hit here."""
    def kept(h: dict) -> bool:
        if not h["field"].startswith("pattern:"):
            return True
        return (h["field"] == PHONE_SHAPE and lint_strings._in_scope(rel)
                and not lint_strings._allowed(allow, rel, h["line"], h["value"]))

    return [h for h in lint_strings.scan_text(text, rel, items, []) if kept(h)]


def _content(path: Path) -> str:
    """A link's target, or the file's text. Bytes that are not UTF-8 are read one byte per character, so a name in
    a binary file's metadata is still found."""
    if path.is_symlink():
        return os.readlink(path)
    data = path.read_bytes()
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def scan(staging: Path, files: list[str], items: list[lint_strings.Needle]) -> list[dict]:
    """Hits in each file's path (line 0), its lines, and its text with line breaks folded (line None: a phrase
    wrapped across lines)."""
    hits = []
    allow_file = staging / lint_strings.ALLOW_FILE  # the exported commit's own, for phone-shaped numbers only
    allow = [] if allow_file.is_symlink() else lint_strings.load_allow(staging)
    for rel in files:
        path = staging / rel
        hits += [{**h, "line": 0} for h in _named(rel, rel, items)]
        if not (path.is_symlink() or path.is_file()):
            continue
        text = _content(path)
        found = _named(text, rel, items, allow)
        seen = {h["value"].lower() for h in found}
        folded = lint_strings.readings(re.sub(r"\s+", " ", text))
        found += [{"file": rel, "line": None, "value": nd.value, "workspace": nd.workspace, "field": nd.field}
                  for nd in items if nd.regex is not None and nd.value.lower() not in seen
                  and any(nd.regex.search(t) for t in folded)]
        hits += found
    return hits


def _check_target(source: Path, target: Path, run) -> None:
    """The target is a clean checkout of another repo: the sync deletes its tracked files."""
    def common(repo: Path) -> Path:
        out = release._step(run, ["git", "-C", str(repo), "rev-parse", "--git-common-dir"], f"git rev-parse in {repo}")
        return (repo / out.strip()).resolve()

    if target.resolve() == source.resolve() or common(target) == common(source):
        raise ExportError(f"{target} is the private framework repo (or one of its worktrees): give a checkout of the "
                          "public repo")
    if release._step(run, ["git", "-C", str(target), "status", "--porcelain"], "git status in the target").strip():
        raise ExportError(f"{target} has uncommitted or untracked files: commit or remove them, then export again")


def _identity(target: Path, items: list[lint_strings.Needle], run) -> None:
    for var in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"):
        ident = release._step(run, ["git", "-C", str(target), "var", var], f"git var {var} in the target")
        if _named(ident, var, items):
            raise ExportError(f"the target's git commit identity ({var}) names a customer or a denied term: set "
                              f"user.name and user.email in {target} first")


def _sync(staging: Path, target: Path, run) -> None:
    """Replace the target's tracked files with the export; on any failure put the checkout back as it was."""
    tracked = release._step(run, ["git", "-C", str(target), "ls-files", "-z"], "git ls-files in the target")
    try:
        for rel in filter(None, tracked.split("\0")):
            (target / rel).unlink(missing_ok=True)
        shutil.copytree(staging, target, symlinks=True, dirs_exist_ok=True)
    except BaseException:
        run(["git", "-C", str(target), "checkout", "-q", "--", "."])
        run(["git", "-C", str(target), "clean", "-fdq"])
        raise


def _commit(target: Path, plan: dict, run) -> bool:
    git = ["git", "-C", str(target)]
    release._step(run, [*git, "add", "-A"], "git add in the target")
    if not release._step(run, [*git, "status", "--porcelain"], "git status in the target").strip():
        return False
    release._step(run, [*git, "commit", "-q", "-m", f"mseo {plan['version']}",
                        "-m", f"Exported from framework commit {plan['commit'][:release.SHORT_SHA]}."], "git commit")
    return True


def export(source: Path, ref: str, target: Path, *, roots: list[Path], deny_file: Path, commit: bool = False,
           dry_run: bool = False, run=release._run) -> dict:
    source, target = Path(source), Path(target)
    if not (source / ".git").exists():
        raise ExportError(f"{source} is not a git checkout: run this from the framework checkout or give --source")
    if not (target / ".git").exists():
        raise ExportError(f"{target} is not a git checkout: clone the public repo there first")
    slugs = slug_needles(roots)
    if not slugs:
        raise ExportError(f"no workspace folder under {', '.join(map(str, roots))} to search for: the export would "
                          "check the deny file alone (set MSEO_WORKSPACES)")
    items = lint_strings.needles(roots) + slugs + load_deny(deny_file)
    try:
        _check_target(source, target, run)
        if commit:
            _identity(target, items, run)
        plan = release._plan(source, ref, run)
    except release.ReleaseError as exc:
        raise ExportError(str(exc)) from None
    out = {"version": plan["version"], "commit": plan["commit"], "ref": ref, "source": str(source),
           "target": str(target), "uncommitted_changes_left_out": plan["uncommitted_changes_left_out"]}
    work = Path(tempfile.mkdtemp(prefix="mseo-export-"))
    try:
        staging = work / "tree"
        staging.mkdir()
        try:
            files = _stage(source, plan["commit"], staging, run)
        except release.ReleaseError as exc:
            raise ExportError(str(exc)) from None
        out.update(files=len(files), hits=scan(staging, files, items))
        if out["hits"]:
            return {**out, "status": "blocked"}
        if dry_run:
            return {**out, "status": "dry-run"}
        _sync(staging, target, run)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    try:
        changed = bool(release._step(run, ["git", "-C", str(target), "status", "--porcelain"], "git status").strip())
        committed = _commit(target, plan, run) if commit else False
    except release.ReleaseError as exc:
        raise ExportError(str(exc)) from None
    return {**out, "status": "exported", "changed": changed, "committed": committed}


# ---------------------------------------------------------------- command

def _hit_line(h: dict) -> str:
    who = f"workspace {h['workspace']}, " if h.get("workspace") else ""
    return f"{h['file']}:{h['line']}: {h['value']} ({who}{h['field']})"


def cmd_export(args, ctx) -> int:
    from mseo.cli import CouldNotRun
    from mseo.seal import framework_root

    source = Path(args.source).expanduser() if args.source else framework_root()
    deny = Path(args.deny_file).expanduser() if args.deny_file else deny_path()
    try:
        out = export(source, args.ref, Path(args.to).expanduser(), roots=workspace_roots(), deny_file=deny,
                     commit=args.commit, dry_run=args.dry_run)
    except (ExportError, lint_strings.LintError) as exc:
        raise CouldNotRun(str(exc)) from None
    head = f"mseo {out['version']} (commit {out['commit'][:release.SHORT_SHA]} from {out['ref']}), {out['files']} files"
    if out["status"] == "blocked":
        lines = [f"blocked: {len(out['hits'])} hits in {head} name a customer or a denied term; nothing was written "
                 f"to {out['target']}",
                 *map(_hit_line, out["hits"])]
    elif out["status"] == "dry-run":
        lines = [f"[dry-run] would export {head} to {out['target']}: no customer names found"]
    else:
        lines = [f"exported {head} to {out['target']}"
                 + ("; committed" if out["committed"] else "; no change" if not out["changed"] else "; not committed"),
                 f"next: review, then push it yourself (git -C {out['target']} push)"]
    if out["uncommitted_changes_left_out"]:
        lines.append(f"note: {out['source']} has uncommitted changes; they are not in the export")
    ctx.emit({**out, "messages": lines})
    return EXIT_FAIL if out["status"] == "blocked" else EXIT_OK


def add_parser(rsub, parents) -> None:
    ex = rsub.add_parser("export", parents=[parents.json, parents.dry_run],
                         help="Write the public copy of the framework into a checkout, refused while it names a customer")
    ex.add_argument("--to", required=True, metavar="CHECKOUT", help="A git checkout of the public repo")
    ex.add_argument("--ref", default="HEAD", help="Commit, tag or branch to export (default HEAD)")
    ex.add_argument("--source", metavar="CHECKOUT", help="The framework git checkout (default: this one)")
    ex.add_argument("--deny-file", metavar="FILE",
                    help=f"Names that must never be public, one per line or /regex/ (default MSEO_EXPORT_DENY or {DEFAULT_DENY})")
    ex.add_argument("--commit", action="store_true", help="Commit the result in the target as `mseo <version>`")
    ex.set_defaults(func=cmd_export, command_id="release export")
