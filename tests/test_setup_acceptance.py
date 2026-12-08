"""Acceptance tests for product DoD criterion 1 (docs/dod/product.md):

    The setup page's signed plan, applied in Terminal, creates a customer (workspace, hidden-prompt credentials,
    Google auth, seal, doctor OK); unsigned or foreign plans are refused.

Contract: docs/designs/setup-page.md (Technical Plan sections 2, 3, 4 and 6; CUJs 1, 3, 4 and 5). Written before the
code exists, so every test fails today on the missing `mseo.setup` package or the missing `--prompt` flag.

Seams these tests fix (the design says "injectable" without naming them; the names here are the contract):

* `mseo.setup.plan.new_key(keychain) -> str` stores a fresh 64-hex plan key as
  `keychain.set("mseo.setup", "plan-key", {"key": ...}, replace=True)` and returns it.
* `mseo.setup.apply.RUNNER(argv: list[str], **kwargs) -> subprocess.CompletedProcess` runs one child command. Tests
  replace it, so no child process, consent screen, Chrome, sudo, launchd or pmset is ever reached.
* `mseo.setup.apply.mseo_bin()` is argv[0] of every child command.
* `mseo setup apply --link URL` reads the `[y/N]` answer from the CLI's stdin (as `workspace seal --approve` does).
* The link is `mseo://apply?v=1&plan=<unpadded base64url JSON>&sig=<hex HMAC-SHA256>`, the HMAC keyed with the
  plan key's 32 raw bytes (`bytes.fromhex(key)`) over the exact base64url string, as the prototype signs it
  (docs/prototypes/setup-page/src/setup.js `signLink`).
* The plan's shape is the prototype's `buildPlan`: `connect` is a list of `{service, client_file, ...}` objects.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import stat
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from mseo.secrets import CredentialError
from tests.conftest import FX, seal_for_tests
from tests.fakes import FakeKeychain

PLAN_SERVICE, PLAN_ACCOUNT = "mseo.setup", "plan-key"
NOT_FROM_PAGE = "not from this Mac's setup page"
APP_PASSWORD = "fake-app-pass-Zq81-not-real"  # what the operator "types" at the hidden prompt; must never leak
ACME_SET = {
    "$.business.name": "Acme Example Dental",
    "$.business.site": "https://acme.example.com",
    "$.cms.site": "https://acme.example.com",
    "$.timezone": "America/Chicago",
    "$.identity.email": "agent-acme@example.com",
    "$.accounts.ga4.id": "123456789",
    "$.accounts.search_console.id": "sc-domain:acme.example.com",
}


# ---------------------------------------------------------------- helpers

class Terminal(io.StringIO):
    """A stdin with a terminal behind it, holding what the operator types."""

    def isatty(self) -> bool:
        return True


class LockedKeychain(FakeKeychain):
    """A Keychain that is locked: every read fails as `security` does on a locked login Keychain."""

    def get(self, service: str, account: str) -> dict:
        self.calls.append(("get", service, account))
        raise CredentialError(f"security could not read {service} (exit 36)")


def setup_modules():
    """The modules under test, imported at use so each test fails on its own while they do not exist."""
    from mseo.setup import apply, plan

    return plan, apply


def iso(delta: timedelta = timedelta(0)) -> str:
    return (datetime.now(timezone.utc) + delta).strftime("%Y-%m-%dT%H:%M:%SZ")


def b64url(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).rstrip(b"=").decode()


def sign(plan: dict, key_hex: str, *, scheme_host: str = "mseo://apply", v: str = "1") -> str:
    """A link signed the way the page signs it."""
    p = b64url(json.dumps(plan, separators=(",", ":")))
    sig = hmac.new(bytes.fromhex(key_hex), p.encode(), hashlib.sha256).hexdigest()
    return f"{scheme_host}?v={v}&plan={p}&sig={sig}"


def stored_key(kc: FakeKeychain) -> str:
    return json.loads(kc.items[(PLAN_SERVICE, PLAN_ACCOUNT)])["key"]


def workspace_entry(slug: str, **over) -> dict:
    entry = {"slug": slug, "new": False, "set": {}, "unset": [], "credentials": [], "connect": [],
             "identity": False, "schedule": {}, "pull_test": False}
    entry.update(over)
    return entry


def plan_doc(*workspaces: dict, **over) -> dict:
    doc = {"v": 1, "issued_at": iso(), "page_id": "pg_test0001", "workspaces": list(workspaces), "alerts": []}
    doc.update(over)
    return doc


def new_customer_plan(client_file: Path, **over) -> dict:
    """CUJ 1: a new workspace with its details, Google API consent, Chrome identity, a weekly time and the wake."""
    acme = workspace_entry("acme", new=True, set=dict(ACME_SET),
                           connect=[{"service": "google", "client_file": str(client_file)}],
                           identity=True, schedule={"weekly": "Tue@06:00"}, pull_test=True)
    return plan_doc(acme, wake="05:50", **over)


def kind(args: list[str]) -> str:
    """Which design row a child command is, from its argv after mseo_bin()."""
    if args[:2] == ["workspace", "init"]:
        return "init --no-prompt" if "--no-prompt" in args else "init"
    if args[:2] == ["workspace", "seal"]:
        return "seal --approve" if "--approve" in args else "seal"
    if args[:1] == ["doctor"]:
        return "doctor"
    return " ".join(args[:2])


def run_in_process(args: list[str], kc) -> tuple[int, str]:
    """Run one real mseo command in this process, with the fake Keychain and a terminal stdin."""
    from mseo import cli

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.main(args, keychain=kc, stdin=Terminal(""))
    return code, out.getvalue()


class Runner:
    """Stands in for apply.RUNNER. Records every argv; answers each command as a healthy machine would.

    `real` names the rows run for real in this process (see `kind`). `codes` overrides a row's exit code. The
    always-last `setup page --open` is answered by minting a new plan key, which is what makes the plan one-use
    (the page write itself is covered by the setup page tests)."""

    def __init__(self, kc, *, real=(), codes=None):
        self.kc, self.real, self.codes = kc, set(real), dict(codes or {})
        self.calls: list[list[str]] = []

    def __call__(self, argv, **kwargs):
        assert isinstance(argv, list) and all(isinstance(a, str) for a in argv), f"not an argv list: {argv!r}"
        self.calls.append(list(argv))
        args, row = argv[1:], kind(argv[1:])
        if row in self.real:
            code, out = run_in_process(args, self.kc)
        elif row == "setup page":
            plan, _ = setup_modules()
            plan.new_key(self.kc)
            code, out = 0, ""
        elif row == "init --no-prompt":
            code, out = 3, json.dumps({"status": "incomplete", "missing": ["$.business.phone"], "notes": []})
        elif row == "init":
            code, out = 1, json.dumps({"status": "checks_failed", "missing": [], "notes": []})
        else:
            code, out = 0, ""
        code = self.codes.get(row, code)
        return subprocess.CompletedProcess(argv, code, out, "")

    def args(self) -> list[list[str]]:
        return [c[1:] for c in self.calls]

    def rows(self) -> list[str]:
        return [kind(a) for a in self.args()]


def apply_link(url: str, kc, runner: Runner, monkeypatch, answer: str = "y") -> int:
    """`mseo setup apply --link URL` as MseoLink.app starts it in Terminal, the operator typing `answer`."""
    from mseo import cli

    _, apply = setup_modules()
    monkeypatch.setattr(apply, "RUNNER", runner)
    return cli.main(["setup", "apply", "--link", url], keychain=kc, stdin=Terminal(answer + "\n"))


# ---------------------------------------------------------------- fixtures

@pytest.fixture
def kc() -> FakeKeychain:
    return FakeKeychain()


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    """The operator's home folder (client files must live inside it), holding a downloaded OAuth client file."""
    folder = tmp_path.resolve() / "home"
    (folder / "Downloads").mkdir(parents=True)
    client = {"installed": {"client_id": "test-client.apps.example.com", "client_secret": "test-only",
                            "redirect_uris": ["http://127.0.0.1"]}}
    (folder / "Downloads" / "client_secret_test.json").write_text(json.dumps(client))
    monkeypatch.setenv("HOME", str(folder))
    return folder


@pytest.fixture
def client_file(home) -> Path:
    return home / "Downloads" / "client_secret_test.json"


@pytest.fixture
def ws_root(tmp_path, monkeypatch) -> Path:
    """An empty workspaces root (no customer yet); cwd outside it."""
    folder = tmp_path / "workspaces"
    folder.mkdir()
    monkeypatch.setenv("MSEO_WORKSPACES", str(folder))
    monkeypatch.chdir(tmp_path)
    return folder


def page_path() -> Path:
    return Path(os.environ["MSEO_STATE_DIR"]) / "setup" / "setup.html"


# ---------------------------------------------------------------- the page mints the key (section 2 Signing, section 4)

def test_setup_page_stores_a_new_plan_key_in_the_keychain_and_a_private_page(kc, ws_root):
    setup_modules()
    from mseo import cli

    assert cli.main(["setup", "page"], keychain=kc) == 0
    first = stored_key(kc)
    assert re.fullmatch(r"[0-9a-f]{64}", first)
    page = page_path()
    assert stat.S_IMODE(page.stat().st_mode) == 0o600
    assert stat.S_IMODE(page.parent.stat().st_mode) == 0o700
    assert first in page.read_text()

    assert cli.main(["setup", "page"], keychain=kc) == 0
    second = stored_key(kc)
    assert second != first, "the key changes on every page write"
    assert first not in page.read_text()
    assert ("set", PLAN_SERVICE, PLAN_ACCOUNT) in kc.calls
    assert not [c for c in kc.calls if c[1] == "mseo.seal-signing" and c[0] != "exists"], \
        "the plan key is never the seal signing key"


def test_setup_page_out_outside_the_state_dir_is_refused(kc, ws_root, tmp_path):
    setup_modules()
    from mseo import cli

    target = tmp_path / "elsewhere" / "setup.html"
    assert cli.main(["setup", "page", "--out", str(target)], keychain=kc) == 3
    assert not target.exists()
    assert (PLAN_SERVICE, PLAN_ACCOUNT) not in kc.items


# ---------------------------------------------------------------- CUJ 1: a signed plan creates a customer

def test_a_signed_new_customer_plan_runs_the_design_commands_in_order(kc, ws_root, client_file, monkeypatch, capsys):
    plan, apply = setup_modules()
    link = sign(new_customer_plan(client_file), plan.new_key(kc))
    runner = Runner(kc)

    assert apply_link(link, kc, runner, monkeypatch) == 0

    assert {c[0] for c in runner.calls} == {str(apply.mseo_bin())}
    got = runner.args()
    sets = [x for path, value in ACME_SET.items() for x in ("--set", f"{path}={value}")]
    assert got[1][:5] == ["workspace", "init", "acme", "--no-prompt", "--json"]
    assert sorted(zip(got[1][5::2], got[1][6::2], strict=True)) == sorted(zip(sets[0::2], sets[1::2], strict=True))
    assert got[:1] + got[2:] == [
        ["workspace", "new", "acme"],
        ["workspace", "init", "acme", "--json"],
        ["auth", "google", "--workspace", "acme", "--client-file", str(client_file)],
        ["identity", "profile", "--workspace", "acme"],
        ["identity", "check", "--workspace", "acme"],
        ["schedule", "set", "--workspace", "acme", "--weekly", "Tue@06:00"],
        ["workspace", "seal", "--workspace", "acme", "--pull-test"],
        ["wake", "set", "--time", "05:50"],
        ["doctor", "--workspace", "acme"],
        ["setup", "page", "--open"],
    ]
    shown = "".join(capsys.readouterr())
    assert re.search(r"Apply these \d+ commands\? \[y/N\]", shown)
    assert "Acme Example Dental" in shown, "the confirmation shows each new value"
    assert "pg_test0001" in shown, "the confirmation names the page the plan came from"


def test_applying_the_plan_creates_the_workspace_with_the_page_values(kc, ws_root, client_file, monkeypatch):
    plan, _ = setup_modules()
    link = sign(new_customer_plan(client_file), plan.new_key(kc))
    runner = Runner(kc, real={"workspace new", "init --no-prompt"})

    assert apply_link(link, kc, runner, monkeypatch) == 0

    cfg = json.loads((ws_root / "acme" / "customer.json").read_text())
    assert cfg["slug"] == "acme"
    assert cfg["business"]["name"] == ACME_SET["$.business.name"]
    assert cfg["timezone"] == ACME_SET["$.timezone"]
    assert cfg["identity"]["email"] == ACME_SET["$.identity.email"]
    assert cfg["accounts"]["ga4"]["id"] == ACME_SET["$.accounts.ga4.id"]
    assert runner.rows()[-3:] == ["wake set", "doctor", "setup page"], "the run went on to the final doctor"


def test_a_final_doctor_with_failing_items_does_not_fail_the_apply(kc, ws_root, client_file, monkeypatch):
    plan, _ = setup_modules()
    link = sign(new_customer_plan(client_file), plan.new_key(kc))
    runner = Runner(kc, codes={"doctor": 1})

    assert apply_link(link, kc, runner, monkeypatch) == 0
    assert runner.rows()[-2:] == ["doctor", "setup page"]


def test_a_failed_google_consent_stops_the_run_and_still_rewrites_the_page(kc, ws_root, client_file, monkeypatch):
    plan, _ = setup_modules()
    link = sign(new_customer_plan(client_file), plan.new_key(kc))
    runner = Runner(kc, codes={"auth google": 1})

    assert apply_link(link, kc, runner, monkeypatch) == 1
    assert runner.rows() == ["workspace new", "init --no-prompt", "init", "auth google", "setup page"]


def test_answering_no_runs_only_the_page_write_and_exits_1(kc, ws_root, client_file, monkeypatch):
    plan, _ = setup_modules()
    link = sign(new_customer_plan(client_file), plan.new_key(kc))
    runner = Runner(kc)

    assert apply_link(link, kc, runner, monkeypatch, answer="N") == 1
    assert runner.args() == [["setup", "page", "--open"]]
    assert not (ws_root / "acme").exists()


def test_a_plan_runs_at_most_once(kc, ws_root, client_file, monkeypatch, capsys):
    plan, _ = setup_modules()
    link = sign(new_customer_plan(client_file), plan.new_key(kc))
    runner = Runner(kc)
    assert apply_link(link, kc, runner, monkeypatch) == 0
    ran = len(runner.calls)
    capsys.readouterr()

    assert apply_link(link, kc, runner, monkeypatch) == 3
    assert len(runner.calls) == ran, "a replayed link runs nothing"
    assert NOT_FROM_PAGE in "".join(capsys.readouterr())


def test_a_second_apply_while_one_runs_exits_3(kc, ws_root, client_file, monkeypatch, capsys):
    plan, _ = setup_modules()
    from mseo.runner import lock

    link = sign(new_customer_plan(client_file), plan.new_key(kc))
    runner = Runner(kc)
    with lock.setup_lock() as held:
        assert held
        assert apply_link(link, kc, runner, monkeypatch) == 3
    assert runner.calls == []
    assert "another setup apply is running" in "".join(capsys.readouterr())


# ---------------------------------------------------------------- CUJ 5: links not from this Mac's page are refused

def _unsigned(kc, plan_mod, doc):
    plan_mod.new_key(kc)
    return sign(doc, stored_key(kc)).split("&sig=")[0]


def _tampered(kc, plan_mod, doc):
    link = sign(doc, plan_mod.new_key(kc))
    changed = json.loads(json.dumps(doc))
    changed["workspaces"][0]["set"]["$.cms.site"] = "https://attacker.example.com"
    return re.sub(r"plan=[^&]+", "plan=" + b64url(json.dumps(changed, separators=(",", ":"))), link)


def _foreign_key(kc, plan_mod, doc):
    plan_mod.new_key(kc)
    return sign(doc, secrets.token_hex(32))


def _old_key(kc, plan_mod, doc):
    link = sign(doc, plan_mod.new_key(kc))
    plan_mod.new_key(kc)  # the page was written again since
    return link


def _no_key_stored(kc, plan_mod, doc):
    return sign(doc, secrets.token_hex(32))


SIGNATURE_CASES = {"unsigned": _unsigned, "tampered": _tampered, "foreign key": _foreign_key,
                   "old key": _old_key, "no plan key in the Keychain": _no_key_stored}


@pytest.mark.parametrize("make", SIGNATURE_CASES.values(), ids=SIGNATURE_CASES.keys())
def test_a_link_not_signed_with_the_current_plan_key_is_refused(make, kc, ws_root, client_file, monkeypatch, capsys):
    plan, _ = setup_modules()
    link = make(kc, plan, new_customer_plan(client_file))
    key_before = kc.items.get((PLAN_SERVICE, PLAN_ACCOUNT))
    runner = Runner(kc)

    assert apply_link(link, kc, runner, monkeypatch) == 3
    assert NOT_FROM_PAGE in "".join(capsys.readouterr())
    assert runner.calls == [], "nothing runs, not even the page write"
    assert not (ws_root / "acme").exists()
    assert kc.items.get((PLAN_SERVICE, PLAN_ACCOUNT)) == key_before
    assert not page_path().exists(), "a rejected link does not rewrite the page"


def test_a_locked_keychain_refuses_the_link(ws_root, client_file, monkeypatch):
    plan, _ = setup_modules()
    locked = LockedKeychain()
    plan.new_key(locked)
    link = sign(new_customer_plan(client_file), stored_key(locked))
    runner = Runner(locked)

    assert apply_link(link, locked, runner, monkeypatch) == 3
    assert runner.calls == []
    assert not (ws_root / "acme").exists()


ENVELOPE_CASES = {
    "expired": lambda cf: (new_customer_plan(cf, issued_at=iso(-timedelta(hours=25))), {}),
    "dated ahead": lambda cf: (new_customer_plan(cf, issued_at=iso(timedelta(minutes=10))), {}),
    "not the mseo scheme": lambda cf: (new_customer_plan(cf), {"scheme_host": "https://apply"}),
    "not the apply host": lambda cf: (new_customer_plan(cf), {"scheme_host": "mseo://run"}),
    "unknown version": lambda cf: (new_customer_plan(cf), {"v": "2"}),
    "oversized": lambda cf: (new_customer_plan(cf, page_id="pg_" + "a" * 16_100), {}),
}


@pytest.mark.parametrize("make", ENVELOPE_CASES.values(), ids=ENVELOPE_CASES.keys())
def test_a_signed_link_outside_the_envelope_is_refused(make, kc, ws_root, client_file, monkeypatch):
    plan, _ = setup_modules()
    doc, link_args = make(client_file)
    link = sign(doc, plan.new_key(kc), **link_args)
    key_before = kc.items[(PLAN_SERVICE, PLAN_ACCOUNT)]
    runner = Runner(kc)

    assert apply_link(link, kc, runner, monkeypatch) == 3
    assert runner.calls == []
    assert not (ws_root / "acme").exists()
    assert kc.items[(PLAN_SERVICE, PLAN_ACCOUNT)] == key_before


def test_a_rejected_link_leaves_the_written_page_and_its_key_unchanged(kc, ws_root, client_file, monkeypatch):
    setup_modules()
    from mseo import cli

    assert cli.main(["setup", "page"], keychain=kc) == 0
    page_before, key_before = page_path().read_bytes(), stored_key(kc)
    runner = Runner(kc)

    assert apply_link(sign(new_customer_plan(client_file), secrets.token_hex(32)), kc, runner, monkeypatch) == 3
    assert page_path().read_bytes() == page_before
    assert stored_key(kc) == key_before
    assert runner.calls == []


# ---------------------------------------------------------------- section 2 field rules: a signed plan is still checked

def _fx(**over) -> dict:
    return plan_doc(workspace_entry("fx", **over))


FIELD_CASES = {
    "unknown field": lambda home: _fx(set={"$.no_such_field": "x"}),
    "denied path": lambda home: _fx(set={"$.slug": "fy"}),
    "wrong type": lambda home: _fx(set={"$.business.name": 42}),
    "a slot for a secret": lambda home: _fx(credentials=["wordpress"], app_password=APP_PASSWORD),
    "command-obtained credential": lambda home: _fx(credentials=["google_oauth"]),
    "client file outside home": lambda home: _fx(connect=[{"service": "google",
                                                           "client_file": str(home.parent / "client.json")}]),
    "client file not json": lambda home: _fx(connect=[{"service": "google",
                                                       "client_file": str(home / "Downloads" / "client.txt")}]),
    "unknown workspace": lambda home: plan_doc(workspace_entry("nosuch", credentials=["wordpress"])),
    "path traversal slug": lambda home: plan_doc(workspace_entry("../outside", new=True)),
}


@pytest.mark.parametrize("make", FIELD_CASES.values(), ids=FIELD_CASES.keys())
def test_a_signed_plan_that_breaks_the_field_rules_is_refused(make, kc, root, home, monkeypatch):
    plan, _ = setup_modules()
    (home.parent / "client.json").write_text("{}")
    (home / "Downloads" / "client.txt").write_text("{}")
    before = (root / "fx" / "customer.json").read_bytes()
    link = sign(make(home), plan.new_key(kc))
    runner = Runner(kc)

    assert apply_link(link, kc, runner, monkeypatch) == 3
    assert runner.calls == []
    assert (root / "fx" / "customer.json").read_bytes() == before
    assert not (root.parent / "outside").exists() and not (root / "nosuch").exists()


# ---------------------------------------------------------------- CUJ 3 and section 6: credentials at hidden prompts

def test_a_replaced_credential_is_typed_at_a_hidden_prompt_and_never_leaks(kc, root, home, monkeypatch, capsys):
    plan, _ = setup_modules()
    site = FX["cms"]["site"]
    kc.items[("mseo.fx.wordpress", "fx")] = json.dumps({"site": site, "user": "old-editor", "app_password": "old"})
    hidden, plain = [], []

    def fake_getpass(prompt="Password: ", stream=None):
        hidden.append(prompt)
        return APP_PASSWORD

    def fake_input(prompt=""):
        plain.append(prompt)
        return "editor" if "user" in prompt else ""

    monkeypatch.setattr("getpass.getpass", fake_getpass)
    monkeypatch.setattr("builtins.input", fake_input)
    link = sign(_fx(credentials=["wordpress"]), plan.new_key(kc))
    runner = Runner(kc, real={"secret set"})

    assert apply_link(link, kc, runner, monkeypatch) == 0

    assert runner.args() == [
        ["secret", "set", "--workspace", "fx", "--source", "wordpress", "--prompt", "--replace"],
        ["doctor", "--workspace", "fx"],
        ["setup", "page", "--open"],
    ]
    assert json.loads(kc.items[("mseo.fx.wordpress", "fx")]) == {"site": site, "user": "editor",
                                                                  "app_password": APP_PASSWORD}
    assert any("app_password" in p for p in hidden), "the app password is asked with hidden input"
    assert not any("app_password" in p for p in plain), "the app password is never asked as plain input"
    assert not any(APP_PASSWORD in a for argv in runner.calls for a in argv), "no secret in argv"
    shown = "".join(capsys.readouterr())
    assert APP_PASSWORD not in shown, "the secret is never echoed"


def test_secret_set_prompt_without_a_terminal_exits_3_and_stores_nothing(kc, root, capsys):
    from mseo import cli

    payload = json.dumps({"site": FX["cms"]["site"], "user": "editor", "app_password": APP_PASSWORD})
    code = cli.main(["secret", "set", "--workspace", "fx", "--source", "wordpress", "--prompt"],
                    keychain=kc, stdin=io.StringIO(payload))
    assert code == 3
    assert "needs a terminal" in "".join(capsys.readouterr())
    assert ("mseo.fx.wordpress", "fx") not in kc.items


# ---------------------------------------------------------------- CUJ 4 and G6: a sealed change is approved first

def _sealed_fx_with_wordpress(root, kc) -> None:
    kc.items[("mseo.fx.wordpress", "fx")] = json.dumps(
        {"site": FX["cms"]["site"], "user": "editor", "app_password": "old"})
    seal_for_tests(root, ("fx",), keychain=kc)


def test_a_sealed_field_change_is_approved_before_the_credential_prompt(kc, root, home, monkeypatch):
    plan, _ = setup_modules()
    _sealed_fx_with_wordpress(root, kc)
    link = sign(_fx(set={"$.cms.site": "https://moved-site.example.com"}, credentials=["wordpress"]),
                plan.new_key(kc))
    runner = Runner(kc)

    assert apply_link(link, kc, runner, monkeypatch) == 0
    assert runner.args() == [
        ["workspace", "init", "fx", "--no-prompt", "--json", "--set", "$.cms.site=https://moved-site.example.com"],
        ["workspace", "seal", "--workspace", "fx", "--approve"],
        ["secret", "set", "--workspace", "fx", "--source", "wordpress", "--prompt", "--replace"],
        ["doctor", "--workspace", "fx"],
        ["setup", "page", "--open"],
    ]


def test_refusing_the_seal_approval_stops_before_the_credential_prompt(kc, root, home, monkeypatch):
    plan, _ = setup_modules()
    _sealed_fx_with_wordpress(root, kc)
    link = sign(_fx(set={"$.cms.site": "https://moved-site.example.com"}, credentials=["wordpress"]),
                plan.new_key(kc))
    runner = Runner(kc, codes={"seal --approve": 1})

    assert apply_link(link, kc, runner, monkeypatch) == 1
    assert runner.rows() == ["init --no-prompt", "seal --approve", "setup page"]


# ---------------------------------------------------------------- CUJ 6: report recipients, once delivery is sealed

def test_setting_report_recipients_writes_the_list_then_approves_the_sealed_change(kc, root, home, monkeypatch,
                                                                                   capsys):
    plan, _ = setup_modules()
    _sealed_fx_with_wordpress(root, kc)
    recipients = ["a@example.com", "b@example.com"]
    link = sign(_fx(set={"$.delivery.recipients": recipients}), plan.new_key(kc))
    runner = Runner(kc)

    assert apply_link(link, kc, runner, monkeypatch) == 0
    as_json = json.dumps(recipients, separators=(",", ":"))
    assert runner.args() == [
        ["workspace", "init", "fx", "--no-prompt", "--json", "--set", f"$.delivery.recipients={as_json}"],
        ["workspace", "seal", "--workspace", "fx", "--approve"],
        ["doctor", "--workspace", "fx"],
        ["setup", "page", "--open"],
    ]
    shown = "".join(capsys.readouterr())
    lines = [line for line in shown.splitlines() if "delivery.recipients" in line and "--set" not in line]
    assert any(re.search(r"\b(none|null)\b", line, re.I) and all(r in line for r in recipients) for line in lines), \
        "the confirmation shows the old value (none) and the new list"
