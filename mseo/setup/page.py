"""`mseo setup page`: write the setup page (docs/designs/setup-page.md, section 4).

The page is one file with no network request and no external file. It holds the plan key and the customers' details,
so it is written like a private record: mode 0600 in a 0o700 folder inside the state dir, through `private_files`
(no symbolic link on the way). Every write makes a new plan key, which is what makes each plan run once.
"""

from __future__ import annotations

import datetime as dt
import json
import secrets as token_source
import subprocess
from pathlib import Path

from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_OK
from mseo.private_files import PrivateFileError, write_private_text
from mseo.runner import lock
from mseo.setup import plan as plan_mod
from mseo.setup import state as state_mod

TEMPLATES = Path(__file__).resolve().parent / "templates"
OPEN = "/usr/bin/open"
FOLDER, FILE = "setup", "setup.html"


def opener(path: Path) -> subprocess.CompletedProcess:
    return subprocess.run([OPEN, str(path)], capture_output=True, text=True, timeout=30)


OPENER = opener  # tests replace this: no test opens a browser


def default_path() -> Path:
    return lock.state_dir() / FOLDER / FILE


SCRIPT_ESCAPES = {"<": "\\u003c", ">": "\\u003e", "&": "\\u0026"}


def _script_json(obj: object) -> str:
    """JSON that cannot close or derail its <script> block: `<`, `>` and `&` are written as JSON escapes, so the
    block holds no `</script`, no `<!--` and no `<script` (audit 2026-12-06, script-json-html-comment). The three
    characters occur only inside JSON strings, where the escape reads back as the character."""
    text = json.dumps(obj, ensure_ascii=False, indent=1)
    for char, escape in SCRIPT_ESCAPES.items():
        text = text.replace(char, escape)
    return text


def _read(name: str) -> str:
    return (TEMPLATES / name).read_text(encoding="utf-8")


def render_page(state: dict, key: str) -> str:
    """The page text for `state` with `key` as the plan key. Values are data inside a JSON block, never markup."""
    import re

    sidebar_js = re.sub(r"^export\s+", "", _read("vendor/glass-sidebar.js"), flags=re.M)
    state = {**state, "page_id": "pg_" + token_source.token_hex(8),
             "written_at": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}
    parts = {"/*{{TOKENS_CSS}}*/": _read("vendor/tokens.css"), "/*{{SIDEBAR_CSS}}*/": _read("vendor/glass-sidebar.css"),
             "/*{{SETUP_CSS}}*/": _read("setup.css"), "/*{{SIDEBAR_JS}}*/": sidebar_js, "/*{{SETUP_JS}}*/": _read("setup.js"),
             "{{BOOT_JSON}}": _script_json({"state": state, "plan_key": key})}
    page = _read("setup.html")
    for marker, text in parts.items():
        page = page.replace(marker, text)  # the data goes in last-but-one: it cannot hold another marker we replace
    return page


def inside_state_dir(path: Path) -> bool:
    root = lock.state_dir().expanduser().resolve()
    target = path.expanduser().resolve()
    return root in target.parents


def cmd_page(args, ctx) -> int:
    from mseo.secrets import Keychain

    target = Path(args.out) if args.out else default_path()
    if not inside_state_dir(target):
        print(f"error: --out must be inside the state folder {lock.state_dir()}", file=__import__("sys").stderr)
        return EXIT_COULD_NOT_RUN
    keychain = ctx.keychain or Keychain()
    state = state_mod.setup_state(state_mod.ExistsOnlyKeychain(keychain))
    key = plan_mod.new_key(keychain)
    try:
        write_private_text(target, render_page(state, key), lock.state_dir(), what="the setup page")
    except (PrivateFileError, OSError) as exc:
        print(f"error: the setup page was not written ({exc})", file=__import__("sys").stderr)
        return EXIT_COULD_NOT_RUN
    messages = [f"wrote {target}"]
    if args.open:
        done = OPENER(target)
        messages.append("opened it" if done.returncode == 0 else f"could not open it (exit {done.returncode}); open {target}")
    ctx.emit({"status": "ok", "path": str(target), "messages": messages})
    return EXIT_OK
