"""API first, and since 2026-11-28 API only (no source has a fallback set, so the tests below that name a fallback
check it never happens). Originally the browser as the fallback: a Google source with a stored API credential is pulled by its API adapter
whatever its browser adapter says, unless the account says `api: false`. Only an API record that declares a
`fallback_reason` (a spent quota or a disabled API, design §5) is pulled again with the browser in the same job, after
the identity check; a missing or expired sign-in, no access or another error keeps its own class with no fallback.
"""

import contextlib

import pytest

from mseo import identity, workspace
from mseo.adapters import api_pull, browser_pull
from mseo.run import classes, outcome, record
from mseo.runner import lock, weekly
from tests.conftest import edit_config
from tests.fakes import FakeKeychain
from tests.test_google_api_pull import CRED
from tests.test_runner import NO_SEAL_CHECK, NOW, rec

GOOGLE_ITEM = ("mseo.fx.google_oauth", "fx")
SOURCES = ["search_console", "ga4", "google_ads", "open_seo"]


@pytest.fixture
def today(monkeypatch, tmp_path, root):
    monkeypatch.setenv("MSEO_TODAY", "2026-11-09")
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "state"))
    edit_config(root, "fx", lambda c: c.update(budget={"weekly_tokens": 100000}))


def with_cred(**items):
    return FakeKeychain({GOOGLE_ITEM: CRED, **items})


def test_every_google_source_goes_by_api_by_default(root, today):
    """API first is the default: no `adapter: api` and no stored credential needed. A missing credential is the API's
    auth_failed, which keeps its class (api_auth_failed) with no browser fallback."""
    edit_config(root, "fx", lambda c: [a.pop("adapter", None) for a in c["accounts"].values()])  # fx ships on api
    ws = workspace.open("fx", keychain=FakeKeychain())
    assert ws.config["accounts"]["search_console"].get("adapter", "browser") != "api"
    assert api_pull.api_sources(ws) == set(api_pull.ADAPTERS)
    assert not api_pull.uses_api(ws, "open_seo")


def test_api_false_keeps_a_source_on_the_browser(root, today):
    edit_config(root, "fx", lambda c: c["accounts"]["search_console"].update(api=False))
    ws = workspace.open("fx", keychain=with_cred())
    assert not api_pull.uses_api(ws, "search_console") and api_pull.uses_api(ws, "ga4")


def test_the_browser_flag_makes_the_default_pull_use_the_browser(root, today, monkeypatch):
    called = []
    monkeypatch.setattr(api_pull, "pull", lambda ws, s, period, **kw: called.append(("api", s)) or (0, None, ""))
    monkeypatch.setattr(browser_pull, "pull", lambda ws, s, period, **kw: called.append(("browser", s)) or (0, None, ""))
    ws = workspace.open("fx", keychain=with_cred())
    pulls = weekly.default_pulls()
    pulls["search_console"](ws, {})
    pulls["search_console"](ws, {}, browser=True)
    assert called == [("api", "search_console"), ("browser", "search_console")]


def test_identity_groups_can_be_told_which_sources_go_by_api(root, today):
    edit_config(root, "fx", lambda c: c["accounts"]["google_ads"].update(adapter="api"))
    ws = workspace.open("fx", keychain=FakeKeychain())
    by_config = [s for g in identity.groups(ws, SOURCES).values() for s in g]
    assert "google_ads" not in by_config
    assert "google_ads" in [s for g in identity.groups(ws, SOURCES, api=()).values() for s in g]


def api_record(ws, source, status, reason=None, job_id=None):
    """An API run record: a record `status` gets its API class (auth_failed -> api_auth_failed), a class name is kept
    as given (as `rec` does), and `reason` is the record's fallback_reason (quota or api_disabled), as
    api_pull.finish writes it."""
    if status in classes.PULL_API:
        status = classes.PULL_API[status] or status
    code, r, line = rec(ws, source, status, 10, job_id=job_id)
    if reason is not None:
        r["fallback_reason"] = reason
        record.write(ws.path("data", "runs", r["run_id"]), r)
    return code, r, line


class Fallback:
    """Pulls that answer by API (no `browser` flag) with `api_status` and the fallback_reason in `reasons`, and by
    browser with ok; records the lock."""

    def __init__(self, api_status, reasons=None):
        self.api_status, self.reasons, self.calls, self.held = api_status, reasons or {}, [], {"now": False}

    def table(self):
        def make(s):
            def pull(ws, period, **kw):
                via = "browser" if kw.get("browser") or not api_pull.uses_api(ws, s) else "api"
                self.calls.append((s, via, self.held["now"]))
                if via == "api":
                    return api_record(ws, s, self.api_status.get(s, "ok"), self.reasons.get(s), kw.get("job_id"))
                return rec(ws, s, "ok", 10, job_id=kw.get("job_id"))
            return pull
        return {s: make(s) for s in SOURCES}


def run(ws, fake, monkeypatch, checked):
    @contextlib.contextmanager
    def tracked(**kw):
        fake.held["now"] = True
        yield True
        fake.held["now"] = False
    monkeypatch.setattr(lock, "browser_lock", tracked)

    def ident(ws, **kw):
        checked.append((list(kw["sources"]), kw.get("api")))
        return {"status": "ok", "run_id": None, "results": {s: "ok" for s in kw["sources"]}, "details": {}}
    return weekly.run_job(ws, week="2026-W44", job_id=outcome.new_job_id(now=NOW), now=NOW, pulls=fake.table(),
                          identity_check=ident, api_check=lambda ws: [], **NO_SEAL_CHECK)


def test_api_sources_that_answer_are_not_pulled_again_or_checked(root, today, monkeypatch):
    ws = workspace.open("fx", keychain=with_cred())
    fake, checked = Fallback({}), []
    out = run(ws, fake, monkeypatch, checked)
    assert out["status"] == "ok"
    assert [(s, via) for s, via, _ in fake.calls] == [("search_console", "api"), ("ga4", "api"),
                                                       ("google_ads", "api"), ("open_seo", "browser")]
    assert checked == []  # every Google source answered by API: no browser lock, no sign-in check


@pytest.mark.parametrize("status, cls", [("auth_failed", "api_auth_failed"), ("no_access", "api_no_access"),
                                         ("error", "agent_error")])
def test_an_api_failure_without_a_fallback_reason_keeps_its_class_and_skips_the_browser(root, today, monkeypatch,
                                                                                         status, cls):
    ws = workspace.open("fx", keychain=with_cred())
    fake, checked = Fallback({"search_console": status}), []
    out = run(ws, fake, monkeypatch, checked)
    assert [via for s, via, _ in fake.calls if s == "search_console"] == ["api"]  # never the browser
    assert out["sources"]["search_console"] == cls
    assert checked == []  # nothing queued for the browser: no sign-in check


@pytest.mark.parametrize("reason", ["quota", "api_disabled"])
def test_an_api_record_with_a_fallback_reason_never_goes_to_the_browser(root, today, monkeypatch, reason):
    """Sealed workspaces are API-only (2026-11-28): no source has a fallback set, so a record that still carries a
    fallback_reason keeps its class, with no sign-in check, no browser lock and no browser pull."""
    ws = workspace.open("fx", keychain=with_cred())
    fake, checked = Fallback({"search_console": "error"}, {"search_console": reason}), []
    out = run(ws, fake, monkeypatch, checked)
    assert [(via, held) for s, via, held in fake.calls if s == "search_console"] == [("api", False)]
    assert out["sources"]["search_console"] == "agent_error" and checked == []


def test_a_wrong_account_by_api_never_falls_back_to_the_browser(root, today, monkeypatch):
    ws = workspace.open("fx", keychain=with_cred())
    fake, checked = Fallback({"search_console": "identity_mismatch"}), []
    out = run(ws, fake, monkeypatch, checked)
    assert [(s, via) for s, via, _ in fake.calls] == [("search_console", "api")]
    assert out["sources"]["search_console"] in ("identity_mismatch", "config_mismatch") and checked == []


def test_mseo_pull_never_falls_back_to_the_browser_when_a_record_declares_a_fallback(root, today, monkeypatch,
                                                                                      capsys):
    import json

    from mseo import cli

    monkeypatch.setattr("mseo.seal.require_pull_ready", lambda ws: None)
    monkeypatch.setattr(api_pull, "pull", lambda ws, s, period, **kw: api_record(ws, s, "error", "quota"))
    monkeypatch.setattr(browser_pull, "pull", lambda ws, s, period, **kw: pytest.fail("the browser pull ran"))
    code = cli.main(["pull", "--workspace", "fx", "--source", "search_console", "--week", "2026-W44", "--json"],
                    keychain=with_cred())
    out = json.loads(capsys.readouterr().out)
    assert code != 0 and "api_fallback" not in out


def test_a_skipped_fallback_is_recorded_as_a_browser_source(root, today):
    edit_config(root, "fx", lambda c: c["accounts"]["google_ads"].update(adapter="api"))
    ws = workspace.open("fx", keychain=FakeKeychain())
    assert weekly._adapter(ws, "google_ads", api=set()) == "browser"
    assert weekly._adapter(ws, "google_ads", api={"google_ads"}) == "api"
    assert weekly._adapter(ws, "google_ads", api=None) == "api"


def test_a_missing_credential_is_auth_failed_and_does_not_fall_back(root, today):
    """No stored credential: the API pull ends auth_failed without a network call and says how to sign in. Its reason
    is auth, not in the registry fallback set, so the record carries no fallback_reason and does not fall back."""
    from tests.test_export_pull import W44

    ws = workspace.open("fx", keychain=FakeKeychain())
    code, rec, _ = api_pull.pull(ws, "search_console", W44, transport=None, sleep=lambda s: None)
    assert rec["status"] == "auth_failed" and "mseo auth google --workspace fx" in (rec.get("error") or "")
    assert rec.get("fallback_reason") is None and not api_pull.falls_back("search_console", rec)
