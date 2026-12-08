"""`mseo release install | status`: the pinned copy of the framework the scheduled jobs run (audit 2026-11-22 H6).

A launchd job that runs `<checkout>/.venv/bin/python3 -m mseo` executes whatever the working tree holds at that
minute: a half-saved edit, another branch, a `uv sync` in progress. A release is a venv nothing edits:

    mseo release install [--ref REF] [--source CHECKOUT] [--dry-run]

exports the commit `REF` (default HEAD; never the working tree, so uncommitted edits are left out and reported),
builds `<releases>/<version>-<commit12>/` from it with `uv sync --locked --no-dev --no-editable` (the code is copied
into the venv, not linked to the checkout), checks that `import mseo` resolves inside it, writes `mseo-release.json`
there and only then moves the `current` link. Releases live in MSEO_RELEASES, default ~/.local/share/mseo/releases.

`schedule generate` and the Chrome guard use `<releases>/current/bin/python3` once a release is installed, so a
deploy is this one command: no plist or seal names a version. Earlier releases stay on disk; pointing `current`
back at one is the rollback. `mseo doctor` fails while a workspace's plists or guard still run from anywhere else.

Exit codes: 0 done · 1 `status`: no release installed · 3 could not run (not a git checkout, uv or git failed).
"""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

from mseo.exits import EXIT_FAIL, EXIT_OK
from mseo.fsutil import write_json_atomic

DEFAULT_DIR = "~/.local/share/mseo/releases"
CURRENT = "current"
MARKER = "mseo-release.json"
SCHEMA = "mseo.release/1"
SHORT_SHA = 12
STEP_TIMEOUT_S = 600

# What `uv sync` and the build backend it starts are given, by exact name: where to find programs, the home and temp
# folders, the locale, uv's own cache, index, network and Python settings, proxies and certificate bundles. Nothing
# else of the operator's environment reaches a build, so a token exported in the shell is not there for a build
# backend to read (audit 2026-12-06, release.py:unlocked-build-backend). Left out on purpose: VIRTUAL_ENV (the
# caller's venv is never the one uv fills) and every UV_ name that carries a credential (UV_PUBLISH_*, UV_INDEX_*_
# USERNAME and PASSWORD): the lock names the public index only.
UV_ENV_NAMES = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "TMPDIR", "LANG", "TZ",
    "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_CONFIG_DIRS", "XDG_DATA_HOME", "XDG_BIN_HOME",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    "UV_CACHE_DIR", "UV_NO_CACHE", "UV_OFFLINE", "UV_NO_CONFIG", "UV_CONFIG_FILE", "UV_LINK_MODE",
    "UV_DEFAULT_INDEX", "UV_INDEX", "UV_INDEX_URL", "UV_EXTRA_INDEX_URL", "UV_FIND_LINKS", "UV_INDEX_STRATEGY",
    "UV_NATIVE_TLS", "UV_INSECURE_HOST", "UV_HTTP_TIMEOUT", "UV_REQUEST_TIMEOUT",
    "UV_CONCURRENT_BUILDS", "UV_CONCURRENT_DOWNLOADS", "UV_CONCURRENT_INSTALLS",
    "UV_PYTHON", "UV_PYTHON_INSTALL_DIR", "UV_PYTHON_PREFERENCE", "UV_PYTHON_DOWNLOADS",
    "UV_MANAGED_PYTHON", "UV_NO_MANAGED_PYTHON", "UV_PROJECT_ENVIRONMENT",
})
UV_ENV_PREFIXES = ("LC_",)  # LC_ALL, LC_CTYPE and the other locale categories


class ReleaseError(Exception):
    """The release cannot be built or read. Maps to exit 3."""


def releases_dir() -> Path:
    return Path(os.environ.get("MSEO_RELEASES") or DEFAULT_DIR).expanduser()


def current_link() -> Path:
    return releases_dir() / CURRENT


def _marker(folder: Path) -> dict | None:
    try:
        data = json.loads((folder / MARKER).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("schema") == SCHEMA else None


def current() -> dict | None:
    """The installed release `current` points at, or None."""
    return _marker(current_link())


def job_python() -> Path | None:
    """The interpreter scheduled jobs run: `current/bin/python3`, a path that survives the next install."""
    python = current_link() / "bin" / "python3"
    return python if current() is not None and python.is_file() else None


def running() -> dict | None:
    """The release this process runs from, or None (a checkout or any other install)."""
    return _marker(Path(sys.prefix))


def stable_executable() -> str:
    """sys.executable, or the `current` spelling of it when this process runs from the current release, so what a
    seal or a plist records still works after the next install."""
    python = job_python()
    if running() is not None and python is not None and Path(sys.prefix).resolve() == current_link().resolve():
        return str(python)
    return sys.executable


def uv_env(**extra: str) -> dict[str, str]:
    """The environment for a `uv sync`: the caller's variables named by UV_ENV_NAMES and UV_ENV_PREFIXES, then
    `extra`. Used for the release build here and for the framework venv the seal builds (seal.uv_sync)."""
    kept = {name: value for name, value in os.environ.items()
            if name in UV_ENV_NAMES or name.startswith(UV_ENV_PREFIXES)}
    return {**kept, **extra}


def _run(argv: list[str], *, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=STEP_TIMEOUT_S, env=env)


def _step(run, argv: list[str], what: str, *, env: dict | None = None) -> str:
    try:
        proc = run(argv, env=env)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReleaseError(f"{what} could not run ({type(exc).__name__}: {exc})") from None
    if proc.returncode != 0:
        raise ReleaseError(f"{what} failed (exit {proc.returncode}): {(proc.stderr or proc.stdout or '').strip()[-400:]}")
    return proc.stdout


def _plan(source: Path, ref: str, run) -> dict:
    git = ["git", "-C", str(source)]
    commit = _step(run, [*git, "rev-parse", "--verify", f"{ref}^{{commit}}"], f"git rev-parse {ref} in {source}").strip()
    try:
        version = tomllib.loads(_step(run, [*git, "show", f"{commit}:pyproject.toml"], "git show pyproject.toml"))["project"]["version"]
    except (tomllib.TOMLDecodeError, KeyError, TypeError) as exc:
        raise ReleaseError(f"pyproject.toml at {commit[:SHORT_SHA]} has no project.version ({type(exc).__name__})") from None
    name = f"{version}-{commit[:SHORT_SHA]}"
    dirty = bool(_step(run, [*git, "status", "--porcelain"], "git status").strip())
    return {"name": name, "version": str(version), "commit": commit, "ref": ref, "source": str(source),
            "path": str(releases_dir() / name), "uncommitted_changes_left_out": dirty}


def _build(plan: dict, run) -> None:
    """Export the commit and build the venv from it. Raises ReleaseError; the caller removes a partial folder."""
    target, home = Path(plan["path"]), releases_dir()
    work = home / f".build-{plan['name']}"
    shutil.rmtree(work, ignore_errors=True)
    (work / "src").mkdir(parents=True)
    try:
        tar = work / "src.tar"
        _step(run, ["git", "-C", plan["source"], "archive", "--format=tar", "--output", str(tar), plan["commit"]],
              "git archive")
        _step(run, ["tar", "-xf", str(tar), "-C", str(work / "src")], "tar")
        _step(run, ["uv", "sync", "--locked", "--no-dev", "--no-editable", "--project", str(work / "src")],
              "uv sync --locked --no-editable", env=uv_env(UV_PROJECT_ENVIRONMENT=str(target)))
        where = _step(run, [str(target / "bin" / "python3"), "-P", "-c",
                            "import mseo, pathlib; print(pathlib.Path(mseo.__file__).resolve())"],
                      "the import check in the new release").strip()
        if target.resolve() not in Path(where).resolve().parents:
            raise ReleaseError(f"the release imports mseo from {where}, outside {target}: it is not a pinned copy")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _point_current(name: str) -> None:
    """Move `current` to `name` in one rename, so a job starting now sees the old release or the new, never neither."""
    link = current_link()
    if link.exists() and not link.is_symlink():
        raise ReleaseError(f"{link} is not a link: move it away, then install again")
    tmp = link.with_name(f".{CURRENT}.new")
    tmp.unlink(missing_ok=True)
    os.symlink(name, tmp)
    os.replace(tmp, link)


def install(source: Path, ref: str = "HEAD", *, dry_run: bool = False, run=_run, now: dt.datetime | None = None) -> dict:
    """Build the release for `ref` of the checkout at `source` (or reuse it) and point `current` at it."""
    if not (Path(source) / ".git").exists():
        raise ReleaseError(f"{source} is not a git checkout: run this from the framework checkout or give --source")
    plan = _plan(Path(source), ref, run)
    target = Path(plan["path"])
    plan["already_built"] = _marker(target) is not None
    if dry_run:
        return {**plan, "status": "dry-run"}
    releases_dir().mkdir(parents=True, exist_ok=True)
    if not plan["already_built"]:
        if target.exists():
            raise ReleaseError(f"{target} exists without {MARKER} (an interrupted install): remove it, then install again")
        try:
            _build(plan, run)
            write_json_atomic(target / MARKER, {
                "schema": SCHEMA, "name": plan["name"], "version": plan["version"], "commit": plan["commit"],
                "ref": ref, "source": plan["source"],
                "installed_at": (now or dt.datetime.now(dt.timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")})
        except BaseException:  # Ctrl-C and crashes too: a folder without its marker would block the next install
            shutil.rmtree(target, ignore_errors=True)  # only ever the folder this call was building
            raise
    _point_current(plan["name"])
    return {**plan, "status": "installed", "python": str(job_python())}


def status() -> dict:
    cur = current()
    return {"status": "ok" if cur else "none", "releases": str(releases_dir()), "current": cur,
            "python": str(job_python()) if cur else None, "running": running(), "executable": sys.executable}


# ---------------------------------------------------------------- commands

def _lines(plan: dict) -> list[str]:
    out = [f"release {plan['name']} (commit {plan['commit'][:SHORT_SHA]} from {plan['ref']}) at {plan['path']}"]
    if plan["uncommitted_changes_left_out"]:
        out.append(f"note: {plan['source']} has uncommitted changes; they are not in the release")
    return out


def cmd_install(args, ctx) -> int:
    from mseo.cli import CouldNotRun
    from mseo.seal import framework_root

    try:
        out = install(Path(args.source).expanduser() if args.source else framework_root(), args.ref, dry_run=args.dry_run)
    except ReleaseError as exc:
        raise CouldNotRun(str(exc)) from None
    if args.dry_run:
        lines = ["[dry-run] would: " + ("point current at the existing" if out["already_built"] else "build") + " "
                 + _lines(out)[0], *_lines(out)[1:]]
    else:
        lines = [*_lines(out), f"current -> {out['name']}; scheduled jobs run {out['python']}",
                 "next, once: seal each workspace and write its plists with that interpreter "
                 "(<releases>/current/bin/mseo workspace seal --all; schedule generate --load; schedule watchdog --load)"]
    ctx.emit({**out, "messages": lines})
    return EXIT_OK


def cmd_status(args, ctx) -> int:
    out = status()
    cur = out["current"]
    lines = [f"current release: {cur['name']} (commit {cur['commit'][:SHORT_SHA]}, installed {cur['installed_at']})"
             if cur else f"no release installed under {out['releases']}: run mseo release install",
             f"this process runs {out['executable']}"
             + (" (the release)" if out["running"] else " (not a release: a checkout or another install)")]
    ctx.emit({**out, "messages": lines})
    return EXIT_OK if cur else EXIT_FAIL


def register(sub, parents) -> None:
    p = sub.add_parser("release", help="The pinned copy of the framework that scheduled jobs run")
    rsub = p.add_subparsers(dest="release_command", required=True, parser_class=type(p))
    ins = rsub.add_parser("install", parents=[parents.json, parents.dry_run],
                          help="Build a release from a commit and point scheduled jobs at it")
    ins.add_argument("--ref", default="HEAD", help="Commit, tag or branch to release (default HEAD)")
    ins.add_argument("--source", metavar="CHECKOUT", help="The framework git checkout (default: this one)")
    ins.set_defaults(func=cmd_install, command_id="release install")
    st = rsub.add_parser("status", parents=[parents.json], help="Which release is current and what this process runs")
    st.set_defaults(func=cmd_status, command_id="release status")
    from mseo import export  # imports this module, so it is loaded here, not at the top

    export.add_parser(rsub, parents)
