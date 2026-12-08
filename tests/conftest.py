"""Shared fixtures: a temporary workspaces root holding copies of the synthetic fx and fy workspaces."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
SYNTHETIC = TESTS / "workspaces"
FRAMEWORK = TESTS.parent


def synthetic_config(slug: str) -> dict:
    """A synthetic workspace's customer.json. Tests take customer values from here, never as literals."""
    return json.loads((SYNTHETIC / slug / "customer.json").read_text())


FX = synthetic_config("fx")
FY = synthetic_config("fy")


@pytest.fixture(autouse=True)
def _never_the_real_workspaces(request, tmp_path_factory, monkeypatch):
    """Every test gets an empty temp workspaces root and state dir unless it sets its own, so no test can write into
    the operator's real workspaces (a fake workspace once left an `fx/data` folder there, which every seal then
    denied as a sibling). `mac_live` tests run against the real machine on purpose and are left alone."""
    if request.node.get_closest_marker("mac_live"):
        yield
        return
    base = tmp_path_factory.mktemp("isolated")
    monkeypatch.setenv("MSEO_WORKSPACES", str(base / "no-real-workspaces"))
    monkeypatch.setenv("MSEO_STATE_DIR", str(base / "state"))
    yield


@pytest.fixture(autouse=True)
def _never_osascript(monkeypatch):
    """No test posts a real macOS notification: the notifier's runner refuses (mseo.notify.post then returns why)."""
    from mseo import notify

    def refuse(argv, **kw):
        raise OSError(f"tests never run {argv[0]}")

    monkeypatch.setattr(notify, "_run", refuse)


@pytest.fixture
def root(tmp_path, monkeypatch) -> Path:
    """MSEO_WORKSPACES pointed at a temp folder with fx and fy in it; cwd outside every workspace."""
    ws_root = tmp_path / "mseo-workspaces"
    ws_root.mkdir()
    for slug in ("fx", "fy"):
        shutil.copytree(SYNTHETIC / slug, ws_root / slug)
    monkeypatch.setenv("MSEO_WORKSPACES", str(ws_root))
    deny = tmp_path / "operator-deny-read.txt"
    deny.write_text("# synthetic legacy data folder\n" + str(tmp_path / "legacy-data") + "\n")
    monkeypatch.setenv("MSEO_OPERATOR_DENY", str(deny))
    monkeypatch.chdir(tmp_path)
    return ws_root


def edit_config(root: Path, slug: str, change) -> dict:
    """Load a workspace's customer.json, apply `change(config)`, write it back."""
    path = root / slug / "customer.json"
    config = json.loads(path.read_text())
    change(config)
    path.write_text(json.dumps(config, indent=2))
    return config


def seal_for_tests(root: Path, slugs=("fx", "fy"), keychain=None) -> None:
    """Write a current seal (no venv sync) so commands that need one can run in a test. fx and fy are API-only, so
    the live and pull tests are not run (not_applicable) and the no-tools proof runs against the fake agent of
    `_no_tools_proof_by_default`. A browser workspace (dormant code, `dormant_browser`) gets the passing live test."""
    from mseo import seal, workspace
    from tests.fakes import FakeKeychain

    def passing(ws, siblings):
        return {"status": "pass", "rows": [{"row": n, "ok": True} for n in range(1, 8)]}

    for slug in slugs:
        ws = workspace.open(slug, cwd=root, keychain=keychain or FakeKeychain())
        seal.seal(ws, live_test=passing, sync=None)


@pytest.fixture
def dormant_browser(monkeypatch):
    """Lift the API-only config refusal (sources.api_only_problems) for a test of the browser code, which stays in
    the tree but which no seal can reach (operator decision 2026-11-28: sealed workspaces are API-only). Never used
    outside tests."""
    from mseo import sources

    monkeypatch.setattr(sources, "api_only_problems", lambda ws: [])


@pytest.fixture
def browser_agent(monkeypatch):
    """Lift the one spawn point's refusal (browser.run.refuse_without_browser_source) for a test of the dormant
    browser agent code on the synthetic fixtures, whose sources are all on the API. No seal reaches that code."""
    from mseo.browser import run as browser_run

    monkeypatch.setattr(browser_run, "refuse_without_browser_source", lambda ws: None)


@pytest.fixture(autouse=True)
def _no_real_machine_state(tmp_path, monkeypatch):
    """No test sees the operator's installed release or reads the real ~/Library/LaunchAgents (doctor lists it)."""
    monkeypatch.setenv("MSEO_RELEASES", str(tmp_path / "no-releases"))
    monkeypatch.setenv("MSEO_LAUNCH_AGENTS", str(tmp_path / "no-launch-agents"))


@pytest.fixture(autouse=True)
def _no_real_claude_login(request, monkeypatch):
    """No test asks the real `claude` CLI for the operator's login status: it reads as signed in unless a test puts
    its own fake on mseo.agent_login.RUNNER."""
    if request.node.get_closest_marker("mac_live"):
        return
    import subprocess

    from mseo import agent_login

    monkeypatch.setattr(agent_login, "RUNNER", lambda argv, *, env, timeout: subprocess.CompletedProcess(
        argv, 0, '{"loggedIn": true}', ""))


def no_tools_runner(argv, *, cwd, env, timeout):
    """A fake `claude -p` run of the report-draft agent: its init event lists no tools and no MCP servers."""
    import json
    import subprocess

    events = [{"type": "system", "subtype": "init", "tools": [], "mcp_servers": [], "apiKeySource": "none"},
              {"type": "result", "result": "ok", "is_error": False}]
    return subprocess.CompletedProcess(argv, 0, "\n".join(json.dumps(e) for e in events), "")


@pytest.fixture(autouse=True)
def _no_tools_proof_by_default(request, monkeypatch):
    """A seal called without `posture` runs the real no-tools proof (mseo.posture.prove) against a fake agent that
    loads nothing, so an API-only seal in a test is current the way a real one is. A test that passes `posture`
    (None included) gets that instead; no test starts a real `claude`."""
    if request.node.get_closest_marker("mac_live"):
        return
    import functools

    from mseo import posture, seal

    monkeypatch.setitem(seal.seal.__kwdefaults__, "posture", functools.partial(posture.prove, runner=no_tools_runner))


def refuse_google(method, url, headers, body, timeout):
    """A Google transport that answers nothing: the call fails as a network error, before any socket is opened."""
    raise OSError("tests make no network calls: pass a fake transport")


@pytest.fixture(autouse=True)
def _no_real_google_from_doctor(monkeypatch):
    """`mseo doctor` runs the live run-start API checks when a Keychain is in reach. A test that does not hand
    doctor a fake transport sees every API call fail as a network error instead of reaching Google."""
    from mseo import doctor

    monkeypatch.setattr(doctor, "TRANSPORT", refuse_google)


@pytest.fixture(autouse=True)
def _no_real_approvals(tmp_path, monkeypatch):
    """No test writes an approval record into the operator's ~/.config/mseo/approvals. The location is fixed in
    production code (no variable moves it), so tests replace the function."""
    use_approvals_dir(monkeypatch, tmp_path / "approvals")


@pytest.fixture(autouse=True)
def _no_real_signing(request, tmp_path, monkeypatch):
    """No test reads the operator's ~/.config/mseo/mseo.toml or writes a signing marker into ~/.config/mseo/signing
    (both locations are fixed in production code, so tests replace the functions). MSEO_SEAL_SIGNING is `off`: an
    API-only seal whose no-tools proof passed is signed under `auto`, and most tests reopen fx with a fresh
    FakeKeychain that has no signing key. The signing tests (test_seal_signing, the signing part of test_api_only)
    unset or set it themselves. Row 13's canary goes into a FakeKeychain, never the real one; only `mac_live` tests
    plant a real item."""
    from mseo import live_test, signing
    from tests.fakes import FakeKeychain

    monkeypatch.setenv(signing.ENV, "off")
    monkeypatch.setattr(signing, "settings_file", lambda: tmp_path / "mseo.toml")
    monkeypatch.setattr(signing, "marker_dir", lambda: tmp_path / "signing-markers")
    from mseo import ledger

    monkeypatch.setattr(ledger, "root", lambda: tmp_path / "record-ledger")  # never ~/.config/mseo/ledger
    from mseo.runner import wrap

    real_supervise = wrap.supervise

    def supervise(argv, *, env=None, keep=(), **kw):  # a real weekly child is another process: the same ledger
        env = {**(os.environ if env is None else env), "PYTHONPATH": str(TESTS / "child_hook"),
               "MSEO_TEST_LEDGER": str(tmp_path / "record-ledger")}
        return real_supervise(argv, env=env, keep=(*keep, "PYTHONPATH"), **kw)

    monkeypatch.setattr(wrap, "supervise", supervise)
    if not request.node.get_closest_marker("mac_live"):
        monkeypatch.setattr(live_test, "PROBE_KEYCHAIN", FakeKeychain())


def use_approvals_dir(monkeypatch, folder: Path) -> None:
    from mseo.ads import batch

    monkeypatch.setattr(batch, "approvals_dir", lambda: folder)


def approve_draft_for_tests(root: Path, slug: str, draft: Path, kind: str, piece_slug: str = "", by: str = "Operator") -> dict:
    """The operator's approval of `draft` as it is now (no terminal), so a test can publish it."""
    from mseo import workspace
    from mseo.content import approval
    from tests.fakes import FakeKeychain

    ws = workspace.open(slug, cwd=root, keychain=FakeKeychain())
    try:
        return approval.approve(ws, draft, kind, piece_slug, by=by, require_tty=False)
    except approval.ApprovalExists:
        return {}


@pytest.fixture(autouse=True)
def _no_real_alerts(tmp_path, monkeypatch):
    """No test reads the operator's alerts.toml: a job's send_now finds alerts not configured unless a test sets
    MSEO_ALERTS_CONFIG itself, so no email can leave a test run."""
    monkeypatch.setenv("MSEO_ALERTS_CONFIG", str(tmp_path / "no-alerts.toml"))


@pytest.fixture(autouse=True)
def _no_real_todo_list(tmp_path, monkeypatch):
    """No test files a to-do in the operator's own list: the feature is off unless a test sets MSEO_TODO_CONFIG."""
    monkeypatch.setenv("MSEO_TODO_CONFIG", str(tmp_path / "no-todo.toml"))


@pytest.fixture(autouse=True)
def _no_real_analysis(request, monkeypatch):
    """The weekly job's after step runs `mseo week analyze`, whose site audit would fetch the workspace's site. Every
    test gets no-op steps unless it passes its own; tests/test_analyze.py drives the real step functions directly."""
    if request.node.get_closest_marker("mac_live"):
        return
    from mseo import analyze

    monkeypatch.setattr(analyze, "STEPS", {n: (lambda ws, week, now: {"status": "stubbed"}) for n in analyze.STEPS})


@pytest.fixture(autouse=True)
def _no_real_agent_browser(request, monkeypatch):
    """No test drives the operator's Chrome: agent-browser looks absent (so the agent path runs) unless a test sets
    its own fake runner on mseo.browser.ab."""
    if request.node.get_closest_marker("mac_live"):
        return
    from mseo.browser import ab

    def absent(argv, *, timeout):
        raise FileNotFoundError(argv[0])

    monkeypatch.setattr(ab, "subprocess_runner", absent)


LOOPBACK = ("127.0.0.1", "::1", "localhost")
PASSIVE = (None, "", "0.0.0.0", "::")  # what a listening socket binds to: a local address, not a destination
PROXY_ENV = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")


def _is_local(host) -> bool:
    """Loopback by name or by address (all of 127.0.0.0/8, ::1 and its IPv4-mapped form)."""
    import ipaddress

    if host in LOOPBACK:
        return True
    try:
        address = ipaddress.ip_address(str(host).split("%")[0])
    except ValueError:
        return False
    mapped = getattr(address, "ipv4_mapped", None)
    return address.is_loopback or bool(mapped and mapped.is_loopback)


@pytest.fixture(autouse=True)
def _no_real_network(request, monkeypatch):
    """A test that reaches for anything but loopback fails, even when the code under test swallows the error (audit
    2026-11-22 L2): the attempt is refused in-process and the test is failed afterwards. Two doors are guarded: the
    name lookup (`socket.getaddrinfo`) and the connection itself (`socket.connect` and `connect_ex`), because a
    connect to an IP literal never looks a name up. A Unix-domain socket is local and passes.

    Out of scope: a child process (`curl`, `git`, another Python) has its own sockets. The isolation suite covers
    the CLI's own subprocess runs (tests/isolation/sitecustomize.py); nothing here can see inside any other binary."""
    if request.node.get_closest_marker("mac_live"):
        yield
        return
    import errno
    import socket

    lookup, connect, connect_ex, tried = socket.getaddrinfo, socket.socket.connect, socket.socket.connect_ex, []

    def guarded_lookup(host, *args, **kwargs):
        if host in PASSIVE or _is_local(host):
            return lookup(host, *args, **kwargs)
        tried.append(str(host))
        raise socket.gaierror(8, f"tests make no network calls (lookup of {host})")

    def refused(address) -> bool:
        """True (and noted) when `address` is an internet address that is not loopback."""
        if not isinstance(address, tuple) or not address or _is_local(address[0]):
            return False  # a Unix socket path, or loopback
        tried.append(str(address[0]))
        return True

    def guarded_connect(self, address):
        if refused(address):
            raise ConnectionRefusedError(errno.ECONNREFUSED, f"tests make no network calls (connect to {address[0]})")
        return connect(self, address)

    def guarded_connect_ex(self, address):
        return errno.ECONNREFUSED if refused(address) else connect_ex(self, address)

    monkeypatch.setattr(socket, "getaddrinfo", guarded_lookup)
    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    for name in PROXY_ENV:  # through a proxy the only lookup is the proxy's own (loopback) name: go direct, be seen
        monkeypatch.delenv(name, raising=False)
    yield
    assert not tried, f"the test tried to reach {sorted(set(tried))}: fake the transport instead"


def browser_only(cfg: dict) -> dict:
    """Keep every Google source on the browser (`api: false`, `adapter: browser`): the fixtures ship on `adapter: api`
    and API first is the default, so a test of the browser path says so. `check` is spelled out (`auto`, the schema
    default) so a test can drop or change it; `api: false` keeps the seal's adapter rule satisfied."""
    from mseo.adapters import api_pull

    for source in api_pull.ADAPTERS:
        if source in cfg["accounts"]:
            acct = cfg["accounts"][source]
            acct["api"] = False
            acct["adapter"] = "browser"
            acct.setdefault("check", "auto")
    return cfg


BROKEN = SYNTHETIC / "broken"


def broken_workspace(name: str, root: Path, monkeypatch):
    """(workspace, keychain) for broken fixture `name`: fx (copied by `root`) plus the one change under
    tests/workspaces/broken/<name>, on a healthy operator machine. A fixture's `workspace/customer.json` replaces fx's;
    an entry under its `machine/` replaces the `_baseline/machine` entry of the same name: `keychain.json` (service ->
    payload, account fx), `alerts.toml` (MSEO_ALERTS_CONFIG) and `LaunchAgents/` (MSEO_LAUNCH_AGENTS).

    | fixture | change | gate |
    | wrong_email | the GA4/Search Console credential was authorized by another account | doctor.api_checks |
    | export_adapter | accounts.ga4.adapter is export | seal |
    | manual_check | accounts.open_seo.check is manual | seal |
    | no_heartbeat | alerts.toml has no heartbeat_url | doctor |
    | test_schedule | the test plist is installed | doctor |
    | no_psi_key | no mseo.fx.pagespeed Keychain item | doctor |
    | missing_plist | the monthly plist is not installed | doctor |
    | no_account | no accounts.ai_visibility entry (a regression check: it must pass) | none |
    """
    from mseo import workspace
    from tests.fakes import FakeKeychain

    fixture = BROKEN / name
    if not fixture.is_dir():
        raise FileNotFoundError(f"no broken fixture {name} under {BROKEN}")
    changed = fixture / "workspace" / "customer.json"
    if changed.is_file():
        shutil.copy(changed, root / "fx" / "customer.json")
    machine = root.parent / f"machine-{name}"
    shutil.copytree(BROKEN / "_baseline" / "machine", machine)
    own = fixture / "machine"
    for entry in (own.iterdir() if own.is_dir() else ()):
        target = machine / entry.name
        if target.is_dir():
            shutil.rmtree(target)
        (shutil.copytree if entry.is_dir() else shutil.copy)(entry, target)
    monkeypatch.setenv("MSEO_ALERTS_CONFIG", str(machine / "alerts.toml"))
    monkeypatch.setenv("MSEO_LAUNCH_AGENTS", str(machine / "LaunchAgents"))
    items = json.loads((machine / "keychain.json").read_text())
    keychain = FakeKeychain({(service, "fx"): payload for service, payload in items.items()})
    return workspace.open("fx", cwd=root, keychain=keychain), keychain


FAKE_CLAUDE_VERSION = "2.1.310 (Claude Code)"


@pytest.fixture(autouse=True)
def _no_real_claude_version(request, monkeypatch):
    """The seal records `claude --version` and refuses one below the minimum: tests read a fixed, recent version
    instead of starting the real CLI."""
    if request.node.get_closest_marker("mac_live"):
        return
    from mseo import seal

    monkeypatch.setattr(seal, "claude_version", lambda: FAKE_CLAUDE_VERSION)
