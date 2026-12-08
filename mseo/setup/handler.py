"""The one-click link handler, `MseoLink.app` (docs/designs/setup-page.md, section 5).

An AppleScript applet that receives `mseo://` links and tells Terminal to run `<release>/bin/mseo setup apply --link`.
It does nothing else: the link is checked by `setup apply`, against the key in the Keychain, before anything runs.
"""

from __future__ import annotations

import plistlib
import shutil
import subprocess
from pathlib import Path

from mseo import release
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_OK

OSACOMPILE, CODESIGN = "/usr/bin/osacompile", "/usr/bin/codesign"
LSREGISTER = ("/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/"
              "lsregister")
BUNDLE_ID, SCHEME = "com.mseo.link", "mseo"
APP = Path("~/Applications/MseoLink.app")


def runner(argv: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=120)


RUNNER = runner  # tests replace this


def app_path() -> Path:
    return APP.expanduser()


def applet_source(mseo_bin: str) -> str:
    """The AppleScript: on `open location`, run `setup apply --link <the URL, quoted>` in Terminal."""
    return (f'on open location theURL\n'
            f'    set cmd to {_as_string(mseo_bin)} & " setup apply --link " & quoted form of theURL\n'
            f'    tell application "Terminal"\n'
            f'        activate\n'
            f'        do script cmd\n'
            f'    end tell\n'
            f'end open location\n')


def _as_string(text: str) -> str:
    """An AppleScript string literal for a path, shell-quoted first so a space in the path survives."""
    import shlex

    return '"' + shlex.quote(text).replace("\\", "\\\\").replace('"', '\\"') + '"'


def info_plist_keys() -> dict:
    return {"CFBundleIdentifier": BUNDLE_ID,
            "CFBundleURLTypes": [{"CFBundleURLName": "mseo setup link", "CFBundleURLSchemes": [SCHEME]}]}


def commands(app: Path) -> list[list[str]]:
    return [[OSACOMPILE, "-o", str(app), "<applet.applescript>"],
            [CODESIGN, "--force", "--sign", "-", str(app)],
            [LSREGISTER, "-f", str(app)]]


def installed() -> bool:
    """The app exists and its Info.plist names the mseo scheme and the bundle id."""
    try:
        with (app_path() / "Contents" / "Info.plist").open("rb") as fh:
            data = plistlib.load(fh)
    except (OSError, plistlib.InvalidFileException):
        return False
    schemes = [s for t in data.get("CFBundleURLTypes", []) for s in t.get("CFBundleURLSchemes", [])]
    return data.get("CFBundleIdentifier") == BUNDLE_ID and SCHEME in schemes


def _show(ctx, app: Path, source: str) -> None:
    ctx.emit({"status": "dry-run", "app": str(app), "plist": info_plist_keys(),
              "messages": ["applet source:", *("  " + line for line in source.splitlines()),
                           f"Info.plist keys: {info_plist_keys()}",
                           "commands:", *("  " + " ".join(c) for c in commands(app))]})


def _release_bin() -> str | None:
    link = release.current_link() / "bin" / "mseo"
    return str(link) if release.current() is not None and link.is_file() else None


def cmd_install(args, ctx) -> int:
    exe = _release_bin()
    app = app_path()
    if args.dry_run:
        _show(ctx, app, applet_source(exe or "<release>/bin/mseo"))
        if exe is None:
            print("a real install would be refused: no release is installed (mseo release install)")
        return EXIT_OK
    if exe is None:
        print("error: no release is installed, so the handler would point nowhere: run mseo release install first")
        return EXIT_COULD_NOT_RUN
    return _install(ctx, app, exe)


def _install(ctx, app: Path, exe: str) -> int:
    import tempfile

    app.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        script = Path(tmp) / "link.applescript"
        script.write_text(applet_source(exe), encoding="utf-8")
        shutil.rmtree(app, ignore_errors=True)
        steps = commands(app)
        steps[0][-1] = str(script)
        plist_path = app / "Contents" / "Info.plist"
        for i, argv in enumerate(steps):
            done = RUNNER(argv)
            if done.returncode != 0:
                print(f"error: {argv[0]} failed (exit {done.returncode}): {(done.stderr or '').strip()[-200:]}")
                return EXIT_COULD_NOT_RUN
            if i == 0:  # compiled: add the URL scheme, which breaks the signature, then sign (next step)
                with plist_path.open("rb") as fh:
                    data = plistlib.load(fh)
                data.update(info_plist_keys())
                with plist_path.open("wb") as fh:
                    plistlib.dump(data, fh)
    ctx.emit({"status": "ok", "app": str(app), "messages": [f"installed {app}"]})
    return EXIT_OK


def cmd_uninstall(args, ctx) -> int:
    app = app_path()
    cmds = [[LSREGISTER, "-u", str(app)]]
    if args.dry_run:
        ctx.emit({"status": "dry-run", "messages": [f"would remove {app}", *(" ".join(c) for c in cmds)]})
        return EXIT_OK
    if app.exists():
        RUNNER(cmds[0])
        shutil.rmtree(app)
    ctx.emit({"status": "ok", "messages": [f"removed {app}" if not app.exists() else f"could not remove {app}"]})
    return EXIT_OK


def register(hsub, parents) -> None:
    i = hsub.add_parser("install", parents=[parents.json], help="Build and register ~/Applications/MseoLink.app")
    i.add_argument("--dry-run", action="store_true", help="Print the applet, plist keys and commands; run nothing")
    i.set_defaults(func=cmd_install, command_id="setup handler install")
    u = hsub.add_parser("uninstall", parents=[parents.json], help="Unregister and remove MseoLink.app")
    u.add_argument("--dry-run", action="store_true", help="Print what would run; run nothing")
    u.set_defaults(func=cmd_uninstall, command_id="setup handler uninstall")
