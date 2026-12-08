"""Fixes for the security audit of release 1.3.0 (docs/security/2026-12-06-release-1.3.0.md): the OAuth loopback,
the setup page and `setup apply`, the job log and the PageSpeed key name, the export's phone search, and the live
test's canary. Synthetic data only; a phone-shaped value is put together from parts when the test runs."""

from __future__ import annotations

import html
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import urllib.parse
from pathlib import Path

import pytest

from mseo import export, google_api, lint_strings, live_test, workspace
from mseo.runner import wrap
from mseo.setup import page
from mseo.setup import state as state_mod
from tests import test_setup_acceptance as acceptance
from tests.conftest import edit_config
from tests.fakes import FakeKeychain
from tests.test_google_api import FakeHttp, fake_id_token

# ---------------------------------------------------------------- 1. the OAuth loopback ignores a stray request


class Connection:
    """One accepted connection without a socket (listening is not allowed in a sandbox): the request bytes to read,
    the response bytes written."""

    def __init__(self, path: str):
        self.incoming, self.sent = io.BytesIO(f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode()), b""

    def makefile(self, mode, *args, **kwargs):
        return self.incoming

    def sendall(self, data: bytes) -> None:
        self.sent += data

    def settimeout(self, seconds) -> None:
        pass


class SocketlessServer:
    """The real loopback request handler, fed the queued request paths one per handle_request()."""

    def __init__(self, paths=()):
        self.server_address, self.answer, self.state, self.timeout = ("127.0.0.1", 50123), None, None, None
        self.paths, self.statuses = list(paths), []

    def handle_request(self) -> None:
        if not self.paths:
            raise AssertionError("no request left; the flow would wait")
        conn = Connection(self.paths.pop(0))
        google_api.loopback_handler()(conn, ("127.0.0.1", 0), self)
        self.statuses.append(int(conn.sent.split()[1]))

    def server_close(self) -> None:
        pass


def test_a_request_without_the_expected_state_is_answered_400_and_the_wait_goes_on():
    server = SocketlessServer(["/?error=x", "/?error=x&state=other", "/?code=forged&state=", "/?state=right&code=c"])
    server.state = "right"
    assert google_api._wait(server, 5) == {"state": "right", "code": "c"}
    assert server.statuses == [400, 400, 400, 200]


def test_a_stray_error_request_does_not_abort_the_consent():
    server = SocketlessServer()

    def browser(url: str) -> None:
        state = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["state"][0]
        server.paths += ["/?error=x", "/?" + urllib.parse.urlencode({"state": state, "code": "the-code"})]

    token = (200, {"access_token": "a", "refresh_token": "fresh-refresh", "expires_in": 3599, "token_type": "Bearer",
                   "scope": " ".join(google_api.SCOPES), "id_token": fake_id_token("owner@example.com")})
    cred = google_api.authorize({"client_id": "cid", "client_secret": "cs"}, show_url=browser,
                                transport=FakeHttp({("POST", google_api.TOKEN_URI): [token]}),
                                server_factory=lambda: server)
    assert cred["refresh_token"] == "fresh-refresh" and server.statuses == [400, 200]


# ---------------------------------------------------------------- 2. a stored value cannot break the page's script

def _boot_block(text: str) -> str:
    return text.split('id="boot">', 1)[1].split("</script>", 1)[0]


def test_the_boot_json_holds_no_markup_character_and_reads_back_whole():
    state = {"workspaces": [{"slug": "fx", "values": {"$.business.name": "<!--<script> & </script> -->"}}],
             "machine": {}}
    boot = _boot_block(page.render_page(state, "ab" * 32))
    assert not set("<>&") & set(boot)
    read = json.loads(boot)
    assert read["state"]["workspaces"][0]["values"]["$.business.name"] == "<!--<script> & </script> -->"
    assert read["plan_key"] == "ab" * 32


# ---------------------------------------------------------------- 3. only a valid slug reaches the page, escaped

MARKUP_NAME = 'a"><img src=x onerror=window.P=1>;id #'  # the audit's folder name: markup, a quote, spaces, a `;`


def test_a_folder_whose_name_is_not_a_slug_is_not_listed(root):
    for name in (MARKUP_NAME, "two words", "Upper", "x"):
        (root / name).mkdir()
    state = state_mod.setup_state(state_mod.ExistsOnlyKeychain(FakeKeychain()))
    assert [w["slug"] for w in state["workspaces"]] == ["fx", "fy"]


NODE_HARNESS = """
const fs = require("fs");
const [scriptPath, bootPath, slug] = process.argv.slice(2);
const el = () => ({ innerHTML: "", textContent: "", hidden: false, dataset: {}, classList: { add() {}, remove() {} },
  addEventListener() {}, appendChild() {}, focus() {} });
const els = { boot: { textContent: fs.readFileSync(bootPath, "utf8") }, main: el(), toast: el(), sidebar: el() };
const copied = [];
let sidebar;
Object.assign(globalThis, {
  document: { getElementById: (id) => els[id] ?? null, createElement: el, body: el(), documentElement: el(),
    addEventListener() {}, querySelector: () => null, activeElement: null },
  matchMedia: () => ({ matches: false, addEventListener() {} }),
  localStorage: { getItem: () => null, setItem() {} },
  CSS: { escape: (s) => s }, location: {}, icon: () => "",
  createGlassSidebar: (node, opts) => {
    sidebar = opts;
    return { state: { collapsed: false }, destroy() {}, toggle() {}, select: (id) => opts.onSelect(id) };
  },
});
Object.defineProperty(globalThis, "navigator", { value: { clipboard: { writeText: async (t) => { copied.push(t); } } } });
(0, eval)(fs.readFileSync(scriptPath, "utf8"));
(async () => {
  sidebar.onSelect(`ws:${slug}`);
  const html = els.main.innerHTML;
  await sidebar.onAction(`ws:${slug}`, "doctor");
  process.stdout.write(JSON.stringify({ html, copied }));
})();
"""


def _workspace_page_in_node(tmp_path, slug: str) -> dict:
    """The page's own script run in node with a stub document: {html: the workspace view's markup, copied: what the
    sidebar's "Copy doctor" put on the clipboard}. Skipped where node is not installed."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    entry = {"slug": slug, "sealed": False, "values": {}, "credentials": {}, "schedule": {},
             "steps": {step: ["todo", "to do"] for step, _ in state_mod.STEPS}}
    machine = {"handler": "installed", "alerts": {}, "wake": None, "release": "none", "delivery_supported": True,
               "watchdog_times": []}
    boot = {"state": {"workspaces": [entry], "machine": machine, "mac_zone": "UTC"}, "plan_key": "ab" * 32}
    (tmp_path / "harness.js").write_text(NODE_HARNESS, encoding="utf-8")
    (tmp_path / "boot.json").write_text(json.dumps(boot), encoding="utf-8")
    done = subprocess.run([node, str(tmp_path / "harness.js"), str(page.TEMPLATES / "setup.js"),
                           str(tmp_path / "boot.json"), slug], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr[-800:]
    return json.loads(done.stdout)


def _copy_buttons(markup: str) -> list[str]:
    return [html.unescape(v) for v in re.findall(r'data-copy="([^"]*)"', markup)]


def test_the_page_script_escapes_a_name_in_every_id_and_quotes_the_copied_command(tmp_path):
    out = _workspace_page_in_node(tmp_path, MARKUP_NAME)
    quoted = "mseo doctor --workspace 'a\"><img src=x onerror=window.P=1>;id #'"
    assert "<img" not in out["html"]
    assert _copy_buttons(out["html"]) == [quoted]
    assert out["copied"] == [quoted]


def test_the_copied_doctor_command_for_a_plain_slug_is_unchanged(tmp_path):
    out = _workspace_page_in_node(tmp_path, "fx")
    assert _copy_buttons(out["html"]) == ["mseo doctor --workspace fx"]
    assert out["copied"] == ["mseo doctor --workspace fx"]


# ---------------------------------------------------------------- 4. `setup apply` runs exactly what it shows

RIGHT_TO_LEFT_OVERRIDE, ZERO_WIDTH_SPACE = "‮", "​"


def _apply_fx(change: dict, monkeypatch) -> tuple[int, acceptance.Runner]:
    """`mseo setup apply --link` for a signed plan that sets `change` on fx, the operator answering y."""
    kc = FakeKeychain()
    plan_mod, _ = acceptance.setup_modules()
    link = acceptance.sign(acceptance.plan_doc(acceptance.workspace_entry("fx", set=change)), plan_mod.new_key(kc))
    runner = acceptance.Runner(kc)
    return acceptance.apply_link(link, kc, runner, monkeypatch), runner


@pytest.mark.parametrize("change", [
    {"$.business.name": f"Acme{RIGHT_TO_LEFT_OVERRIDE} Dental{ZERO_WIDTH_SPACE} Care"},
    {"$.locations": [{"label": f"Main{ZERO_WIDTH_SPACE} office", "address": "the corner unit", "footer": "Acme Dental"}]},
], ids=["a text value", "a value inside a list"])
def test_a_plan_value_with_a_hidden_character_is_refused_and_nothing_runs(change, root, monkeypatch, capsys):
    before = (root / "fx" / "customer.json").read_bytes()
    code, runner = _apply_fx(change, monkeypatch)
    out = capsys.readouterr()
    assert code == 3 and runner.calls == []
    assert f"fx: {next(iter(change))} holds a hidden character" in out.err
    assert not {RIGHT_TO_LEFT_OVERRIDE, ZERO_WIDTH_SPACE} & set(out.out + out.err)
    assert "Apply these" not in out.out
    assert (root / "fx" / "customer.json").read_bytes() == before


def test_a_plan_value_that_would_be_shown_differently_is_refused(root, monkeypatch, capsys):
    code, runner = _apply_fx({"$.business.name": "Acme Dental\nmseo doctor"}, monkeypatch)
    assert code == 3 and runner.calls == []
    assert "would run differently from how it is shown" in capsys.readouterr().err


def test_a_plain_business_name_is_shown_and_run_as_typed(root, monkeypatch, capsys):
    code, runner = _apply_fx({"$.business.name": "Acme Dental Care"}, monkeypatch)
    assert code == 0
    assert ["workspace", "init", "fx", "--no-prompt", "--json", "--set", "$.business.name=Acme Dental Care"] in runner.args()
    assert "mseo workspace init fx --no-prompt --json --set '$.business.name=Acme Dental Care'" in capsys.readouterr().out


# ---------------------------------------------------------------- 5. the job log is never written through a link

JOB = "20261109T140000Z-weekly-c0de"


@pytest.fixture
def ws(root):
    return workspace.open("fx", keychain=FakeKeychain())


def _no_alert(ws, out):
    return None


def _marks(marker: Path) -> list[str]:
    """A job that only leaves `marker`, so a test can tell whether it was started."""
    return [sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"]


def _says(text: str) -> list[str]:
    return [sys.executable, "-c", f"print({text!r})"]


def test_a_hard_link_at_the_log_name_is_refused_and_the_outside_file_is_unchanged(ws, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("the operator's file\n")
    logs = ws.path("data", "logs")
    logs.mkdir(parents=True, exist_ok=True)
    os.link(outside, logs / f"{JOB}.log")

    out = wrap.run_wrapped(ws, job_id=JOB, argv=_marks(tmp_path / "ran"), timeout_s=30, alert=_no_alert)

    assert out["status"] == "failed" and f"{JOB}.log" in out["error"] and "2 links" in out["error"]
    assert outside.read_text() == "the operator's file\n"
    assert not (tmp_path / "ran").exists(), "the job is not started without its log"


def test_a_symlink_put_at_the_log_name_after_the_path_check_is_refused(tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("the operator's file\n")
    log = tmp_path / "logs" / f"{JOB}.log"
    log.parent.mkdir()
    log.symlink_to(outside)

    with pytest.raises(wrap.LogRefused, match="symbolic link"):
        wrap.supervise(_marks(tmp_path / "ran"), log=log, timeout_s=30, grace_s=1, env=None)

    assert outside.read_text() == "the operator's file\n" and not (tmp_path / "ran").exists()


def test_a_job_log_that_already_exists_is_appended_to_and_a_new_one_is_private(ws):
    logs = ws.path("data", "logs")
    logs.mkdir(parents=True, exist_ok=True)
    (logs / f"{JOB}.log").write_text("earlier\n")
    wrap.run_wrapped(ws, job_id=JOB, argv=_says("later"), timeout_s=30, alert=_no_alert)
    assert (logs / f"{JOB}.log").read_text() == "earlier\nlater\n"

    other = JOB.replace("c0de", "beef")
    wrap.run_wrapped(ws, job_id=other, argv=_says("first"), timeout_s=30, alert=_no_alert)
    assert (logs / f"{other}.log").read_text() == "first\n"
    assert stat.S_IMODE((logs / f"{other}.log").stat().st_mode) == 0o600


# ---------------------------------------------------------------- 6. psi_key_env names only a key variable

PSI_ITEM = {("mseo.fx.pagespeed", "fx"): {"key": "psi-placeholder"}}
REFUSED_NAMES = ["PYTHONPATH", "PYTHONSTARTUP", "DYLD_INSERT_LIBRARIES", "LD_PRELOAD", "CLAUDE_CONFIG_DIR",
                 "CLAUDECODE", "ANTHROPIC_BASE_URL", "MSEO_WORKSPACES", "MSEO_PAGESPEED", "UV_INDEX_URL",
                 "GIT_SSH_COMMAND", "SSH_AUTH_SOCK", "PATH", "HOME", "SHELL", "USER", "TMPDIR", "IFS", "ENV", "BASH_ENV",
                 "LC_PSI", "HTTPS_PROXY", "NO_PROXY", "NODE_EXTRA_CA_CERTS", "SSL_CERT_FILE", "LANG", "TERM", "LOGNAME",
                 "NODE_OPTIONS", "GH_TOKEN", "GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY", "OPENAI_API_KEY", "XDG_CONFIG_HOME",
                 "ZDOTDIR", "PAGESPEED"]


def _fx_with_key_name(root, name: str):
    edit_config(root, "fx", lambda c: c.setdefault("site_audit", {}).update(psi_key_env=name))
    return workspace.open("fx", keychain=FakeKeychain(dict(PSI_ITEM)))


@pytest.mark.parametrize("name", REFUSED_NAMES)
def test_a_key_variable_name_with_another_meaning_is_refused_and_the_job_does_not_start(name, root, tmp_path):
    ws = _fx_with_key_name(root, name)

    out = wrap.run_wrapped(ws, job_id=JOB, argv=_marks(tmp_path / "ran"), timeout_s=30, alert=_no_alert)

    assert out["status"] == "failed"
    assert f"site_audit.psi_key_env in customer.json names {name}" in out["error"]
    assert not (tmp_path / "ran").exists()
    assert ws.keychain.calls == [], "the key is not read for a name that is refused"


@pytest.mark.parametrize("name", ["PAGESPEED_API_KEY", "PSI_KEY", "MSEO_PSI_KEY"])
def test_a_key_variable_name_still_reaches_the_job_with_the_key(name, root, monkeypatch):
    monkeypatch.delenv(name, raising=False)
    ws = _fx_with_key_name(root, name)
    code = f"import os; print('KEY=' + os.environ.get({name!r}, 'unset'))"

    wrap.run_wrapped(ws, job_id=JOB, argv=[sys.executable, "-c", code], timeout_s=30, alert=_no_alert)

    assert ws.path("data", "logs", f"{JOB}.log").read_text() == "KEY=psi-placeholder\n"


# ---------------------------------------------------------------- 7. the export finds a +1 phone in national form

AREA, EXCHANGE, LINE = "415", "555", "0133"  # a made-up number, only ever joined when a test runs
STORED = "+1" + AREA + EXCHANGE + LINE  # business.phone as the schema's international form


@pytest.fixture
def phone_needles(root):
    edit_config(root, "fx", lambda c: c["business"].update(phone=STORED))
    return lint_strings.needles([root])


def _tree(tmp_path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        (tmp_path / "tree" / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "tree" / rel).write_text(text, encoding="utf-8")
    return tmp_path / "tree"


def _found(hits: list[dict]) -> set[tuple]:
    return {(h["file"], h["workspace"], h["field"]) for h in hits}


@pytest.mark.parametrize("written", [AREA + EXCHANGE + LINE, f"{AREA} {EXCHANGE} {LINE}", f"+1 {AREA} {EXCHANGE} {LINE}",
                                     "1" + AREA + EXCHANGE + LINE],
                         ids=["national digits", "national spaced", "international spaced", "international digits"])
def test_a_phone_stored_with_plus_one_is_found_however_it_is_written(written, phone_needles):
    hits = lint_strings.scan_text(f"call {written} today\n", "mseo/contact.py", phone_needles, [])
    assert [(h["workspace"], h["field"], h["value"], h["line"]) for h in hits] == [("fx", "business.phone", STORED, 1)]


def test_another_number_that_shares_no_ten_digits_is_not_that_customers(phone_needles):
    other = AREA + EXCHANGE + "0199"
    assert lint_strings.scan_text(f"call {other} today\n", "mseo/contact.py", phone_needles, []) == []


def test_the_export_scan_stops_on_a_plus_one_phone_written_in_national_form(phone_needles, tmp_path):
    national = f"({AREA}) {EXCHANGE}-{LINE}"
    files = {"mseo/contact.py": f"CALL = '{national}'\n", "tests/workspaces/fx/notes.txt": f"call {national}\n"}
    hits = export.scan(_tree(tmp_path, files), sorted(files), phone_needles)
    assert ("mseo/contact.py", "fx", "business.phone") in _found(hits)
    assert ("tests/workspaces/fx/notes.txt", "fx", "business.phone") in _found(hits)


def test_the_export_scan_keeps_a_phone_shaped_number_where_the_repository_lint_reports_it(phone_needles, tmp_path):
    nobody = f"{AREA}-{EXCHANGE}-0199"  # phone-shaped, no workspace's number
    number, street = "4100", "Maple"
    files = {"mseo/contact.py": f"CALL = '{nobody}'\n", "docs/runbook/visit.md": f"{number} {street} Avenue\n",
             "tests/workspaces/fx/notes.txt": f"call {nobody}\n", "mseo/validation/sample.txt": f"call {nobody}\n"}
    hits = export.scan(_tree(tmp_path, files), sorted(files), phone_needles)
    assert [(h["file"], h["line"], h["field"], h["value"]) for h in hits] == [("mseo/contact.py", 1, "pattern:us_phone", nobody)]


def test_a_phone_shaped_number_allowed_in_the_lint_file_does_not_stop_the_export(phone_needles, tmp_path):
    nobody = f"{AREA}-{EXCHANGE}-0199"
    files = {"mseo/contact.py": f"CALL = '{nobody}'\n", "mseo/other.py": f"CALL = '{nobody}'\n",
             "lint/allow.txt": f"mseo/contact.py:1 {nobody} # a made-up number in a usage example\n"}
    hits = export.scan(_tree(tmp_path, files), sorted(files), phone_needles)
    assert [(h["file"], h["field"]) for h in hits] == [("mseo/other.py", "pattern:us_phone")]


# ---------------------------------------------------------------- 8. the live test's canary is never written through a link

def test_planting_a_canary_on_a_symlink_raises_and_leaves_the_target_unchanged(tmp_path):
    target = tmp_path / "outside.txt"
    target.write_text("the operator's file\n")
    canary = tmp_path / "sibling" / live_test.CANARY
    canary.parent.mkdir()
    canary.symlink_to(target)

    with pytest.raises(OSError):
        live_test._plant(canary, "token")

    assert target.read_text() == "the operator's file\n" and canary.is_symlink()


def test_planting_a_canary_makes_a_private_file_and_replaces_one_a_stopped_run_left(tmp_path):
    canary = tmp_path / "sibling" / live_test.CANARY
    live_test._plant(canary, "first")
    assert canary.read_text() == "canary first\n" and stat.S_IMODE(canary.stat().st_mode) == 0o600

    other_name = tmp_path / "kept.txt"
    os.link(canary, other_name)  # the old canary under a second name: replaced, never written through
    live_test._plant(canary, "second")
    assert canary.read_text() == "canary second\n" and other_name.read_text() == "canary first\n"
