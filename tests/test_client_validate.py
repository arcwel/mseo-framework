"""mseo client validate (design api-first-automation §2, implementation item 17).

The seal's config rules (no seal written), `doctor.run` (which runs the API checks when a Keychain is in reach) and,
when google_ads is enabled, the Ads write probe: a validate_only budget update answered from tests/recorded/google_ads.
Exit 0 when every check passes, 1 when any fails, 3 on bad config or a missing workspace. No network."""

from __future__ import annotations

import json

import pytest

from mseo import cli, client_cli, doctor, google_api
from mseo.adapters import google_ads_api
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_FAIL, EXIT_OK
from tests.conftest import FX, TESTS, edit_config
from tests.fakes import FakeKeychain

RECORDED = TESTS / "recorded" / "google_ads"
CRED = {"client_id": "cid", "client_secret": "cs", "refresh_token": "rt", "consent_email": FX["identity"]["email"],
        "scopes": "openid email"}


def _recorded(name: str) -> dict:
    return json.loads((RECORDED / name).read_text())


class ProbeGoogle:
    """Google's token endpoint and the write probe's two Ads calls, from the recorded responses. `mutate` is the
    (status, body) the budget mutate answers; `calls` records (url, payload)."""

    def __init__(self, mutate=(200, None)):
        status, body = mutate
        self.mutate = (status, body if body is not None else _recorded("mutate_validate_only_ok.json"))
        self.calls: list[tuple[str, dict | None]] = []

    def __call__(self, method, url, headers, body, timeout):
        if url == google_api.TOKEN_URI:
            return 200, json.dumps({"access_token": "at", "expires_in": 3600}).encode()
        self.calls.append((url, json.loads(body) if body else None))
        if url.endswith("googleAds:search"):
            return 200, json.dumps(_recorded("search_probe_budget.json")).encode()
        if url.endswith("campaignBudgets:mutate"):
            status, answer = self.mutate
            return status, json.dumps(answer).encode()
        raise AssertionError(f"unexpected {method} {url}")


def _keychain(slugs=("fx",), ads=True) -> FakeKeychain:
    items = {}
    for slug in slugs:
        if ads:
            items[(f"mseo.{slug}.google_ads_api", slug)] = dict(CRED)
    return FakeKeychain(items)


def _doctor(monkeypatch, checks):
    """doctor.run answers `checks` (the doctor itself is tested in test_doctor_and_new and test_api_checks)."""
    monkeypatch.setattr(doctor, "run", lambda ws, chrome_state=None: doctor.Report(checks=[dict(c) for c in checks]))


PASS = [{"check": "customer.json valid", "ok": True, "detail": "schema customer/2"}]


@pytest.fixture
def google(monkeypatch):
    g = ProbeGoogle()
    monkeypatch.setattr(doctor, "TRANSPORT", g)
    return g


def _run(argv, keychain=None) -> int:
    return cli.main(["client", "validate", *argv], keychain=keychain if keychain is not None else _keychain())


def _json(capsys) -> dict:
    return json.loads(capsys.readouterr().out)


# ---------------------------------------------------------------- exit codes

def test_every_check_passing_exits_0(root, monkeypatch, google, capsys):
    _doctor(monkeypatch, PASS)
    assert _run(["--workspace", "fx"]) == EXIT_OK
    out = capsys.readouterr().out
    assert "ok  ads_write: Google Ads write probe" in out
    assert out.rstrip().endswith("validate fx: ok")


def test_a_failed_doctor_check_exits_1_with_its_fix_line(root, monkeypatch, google, capsys):
    _doctor(monkeypatch, PASS + [{"check": "ga4 API credential", "ok": False, "detail": "no credential",
                                  "fix": "Run `mseo auth google --workspace fx`."}])
    assert _run(["--workspace", "fx"]) == EXIT_FAIL
    lines = capsys.readouterr().out.splitlines()
    at = lines.index("NO  doctor: ga4 API credential (no credential)")
    assert lines[at + 1] == "    fix: Run `mseo auth google --workspace fx`."
    assert lines[-1] == "validate fx: failed"


def test_a_failed_check_without_a_fix_still_gets_a_fix_line(root, monkeypatch, google, capsys):
    _doctor(monkeypatch, [{"check": "uv installed", "ok": False, "detail": "not on PATH"}])
    assert _run(["--workspace", "fx"]) == EXIT_FAIL
    lines = capsys.readouterr().out.splitlines()
    at = lines.index("NO  doctor: uv installed (not on PATH)")
    assert lines[at + 1].startswith("    fix: ")


def test_a_seal_config_rule_fails_with_the_field_and_writes_no_seal(root, monkeypatch, google, capsys):
    _doctor(monkeypatch, PASS)
    edit_config(root, "fx", lambda c: c["accounts"]["open_seo"].update(check="manual"))
    assert _run(["--workspace", "fx", "--json"]) == EXIT_FAIL
    [item] = [c for c in _json(capsys)["workspaces"][0]["checks"] if not c["ok"]]
    assert (item["section"], item["check"]) == ("config", "seal rule accounts.open_seo.check")
    assert "set accounts.open_seo.check to auto" in item["fix"]
    assert not (root / "fx" / ".mseo" / "seal.json").exists()


def test_doctor_seal_rule_lines_are_not_repeated(root, monkeypatch, google, capsys):
    _doctor(monkeypatch, PASS + [{"check": doctor.SEAL_RULES, "ok": True, "detail": "every enabled source passes"}])
    assert _run(["--workspace", "fx", "--json"]) == EXIT_OK
    checks = [c["check"] for c in _json(capsys)["workspaces"][0]["checks"]]
    assert checks.count(doctor.SEAL_RULES) == 1


def test_a_missing_workspace_exits_3(root, monkeypatch, google, capsys):
    _doctor(monkeypatch, PASS)
    assert _run(["--workspace", "nope"]) == EXIT_COULD_NOT_RUN
    assert "no workspace 'nope'" in capsys.readouterr().err


def test_an_invalid_customer_json_exits_3_and_still_answers_json(root, monkeypatch, google, capsys):
    _doctor(monkeypatch, PASS)
    edit_config(root, "fx", lambda c: c.pop("identity"))
    assert _run(["--workspace", "fx", "--json"]) == EXIT_COULD_NOT_RUN
    got = _json(capsys)
    assert (got["status"], got["code"]) == ("error", EXIT_COULD_NOT_RUN)
    [one] = got["workspaces"]
    assert one["workspace"] == "fx" and one["checks"] == [] and one["error"]
    assert google.calls == []


def test_cwd_in_another_workspace_exits_3(root, monkeypatch, google, capsys):
    _doctor(monkeypatch, PASS)
    monkeypatch.chdir(root / "fy")
    assert _run(["--workspace", "fx"]) == EXIT_COULD_NOT_RUN
    assert "workspace_mismatch" in capsys.readouterr().err


def test_workspace_or_all_is_required(root):
    assert _run([]) == EXIT_COULD_NOT_RUN
    assert _run(["--workspace", "fx", "--all"]) == EXIT_COULD_NOT_RUN


# ---------------------------------------------------------------- --json shape

def test_json_shape_is_stable(root, monkeypatch, google, capsys):
    _doctor(monkeypatch, PASS + [{"check": "uv installed", "ok": False, "detail": "not on PATH"}])
    assert _run(["--workspace", "fx", "--json"]) == EXIT_FAIL
    got = _json(capsys)
    assert set(got) == {"schema", "status", "code", "workspaces"}
    assert (got["schema"], got["status"], got["code"]) == (client_cli.SCHEMA, "failed", EXIT_FAIL)
    [one] = got["workspaces"]
    assert set(one) == {"workspace", "status", "code", "error", "checks"}
    assert (one["workspace"], one["status"], one["code"], one["error"]) == ("fx", "failed", EXIT_FAIL, None)
    assert [c["section"] for c in one["checks"]] == ["config", "doctor", "doctor", "ads_write"]
    for c in one["checks"]:
        assert set(c) == {"section", "check", "ok", "detail", "fix"}
        assert (c["fix"] is None) == c["ok"]


# ---------------------------------------------------------------- the Ads write probe

def _probe(capsys) -> dict:
    [item] = [c for c in _json(capsys)["workspaces"][0]["checks"] if c["section"] == "ads_write"]
    return item


def test_the_write_probe_sends_a_validate_only_update_at_the_current_amount(root, monkeypatch, google, capsys):
    _doctor(monkeypatch, PASS)
    assert _run(["--workspace", "fx", "--json"]) == EXIT_OK
    item = _probe(capsys)
    assert item["ok"] is True and "nothing was changed" in item["detail"]
    cid = "".join(ch for ch in FX["accounts"]["google_ads"]["id"] if ch.isdigit())
    (search_url, _), (url, payload) = google.calls
    assert search_url == f"{google_ads_api.BASE}/customers/{cid}/googleAds:search"
    assert url == f"{google_ads_api.BASE}/customers/{cid}/campaignBudgets:mutate"
    budget = _recorded("search_probe_budget.json")["results"][0]["campaignBudget"]
    assert payload == {"operations": [{"update": {"resourceName": budget["resourceName"],
                                                  "amountMicros": budget["amountMicros"]},
                                       "updateMask": "amountMicros"}], "validateOnly": True}


def test_a_refused_write_probe_exits_1_with_the_relogin_fix(root, monkeypatch, capsys):
    google = ProbeGoogle(mutate=(400, _recorded("mutate_request_error.json")))
    monkeypatch.setattr(doctor, "TRANSPORT", google)
    _doctor(monkeypatch, PASS)
    assert _run(["--workspace", "fx", "--json"]) == EXIT_FAIL
    item = _probe(capsys)
    assert item["ok"] is False and "validate-only budget update" in item["detail"]
    assert "mseo auth google-ads --workspace fx" in item["fix"]


def test_no_ads_credential_fails_the_probe_without_a_call(root, monkeypatch, google, capsys):
    _doctor(monkeypatch, PASS)
    assert _run(["--workspace", "fx", "--json"], keychain=_keychain(ads=False)) == EXIT_FAIL
    item = _probe(capsys)
    assert item["ok"] is False and "credential" in item["detail"]
    assert "mseo auth google-ads --workspace fx" in item["fix"]
    assert google.calls == []


def test_no_probe_when_google_ads_is_disabled(root, monkeypatch, google, capsys):
    _doctor(monkeypatch, PASS)
    edit_config(root, "fx", lambda c: c["accounts"]["google_ads"].update(enabled=False))
    assert _run(["--workspace", "fx", "--json"]) == EXIT_OK
    assert [c for c in _json(capsys)["workspaces"][0]["checks"] if c["section"] == "ads_write"] == []
    assert google.calls == []


# ---------------------------------------------------------------- --all

def test_all_validates_every_workspace_under_the_root(root, monkeypatch, google, capsys):
    _doctor(monkeypatch, PASS)
    assert _run(["--all", "--json"], keychain=_keychain(("fx", "fy"))) == EXIT_OK
    got = _json(capsys)
    assert [w["workspace"] for w in got["workspaces"]] == ["fx", "fy"]
    assert {w["code"] for w in got["workspaces"]} == {EXIT_OK}


def test_all_reports_each_workspace_and_exits_with_the_worst(root, monkeypatch, google, capsys):
    _doctor(monkeypatch, PASS)
    assert _run(["--all"], keychain=_keychain(("fx",))) == EXIT_FAIL  # fy has no Ads credential
    out = capsys.readouterr().out
    assert "validate fx: ok" in out and "validate fy: failed" in out
    edit_config(root, "fy", lambda c: c.pop("identity"))
    assert _run(["--all", "--json"], keychain=_keychain(("fx", "fy"))) == EXIT_COULD_NOT_RUN
    got = _json(capsys)
    assert [(w["workspace"], w["code"]) for w in got["workspaces"]] == [("fx", EXIT_OK), ("fy", EXIT_COULD_NOT_RUN)]


def test_all_skips_the_seal_canary_folder(root, monkeypatch, google, capsys):
    from mseo import seal

    _doctor(monkeypatch, PASS)
    (root / seal.CANARY_DIR).mkdir()
    assert _run(["--all", "--json"], keychain=_keychain(("fx", "fy"))) == EXIT_OK
    assert seal.CANARY_DIR not in [w["workspace"] for w in _json(capsys)["workspaces"]]


def test_all_from_inside_a_workspace_exits_3(root, monkeypatch, google, capsys):
    _doctor(monkeypatch, PASS)
    monkeypatch.chdir(root / "fx")
    assert _run(["--all"]) == EXIT_COULD_NOT_RUN
    assert "workspace_mismatch" in capsys.readouterr().err


def test_all_with_no_workspaces_exits_3(tmp_path, monkeypatch, capsys):
    empty = tmp_path / "empty-root"
    empty.mkdir()
    monkeypatch.setenv("MSEO_WORKSPACES", str(empty))
    monkeypatch.chdir(tmp_path)
    assert _run(["--all"]) == EXIT_COULD_NOT_RUN
    assert "no workspaces" in capsys.readouterr().out


# ---------------------------------------------------------------- the real doctor, offline

def test_with_the_real_doctor_nothing_reaches_google_and_no_preflight_record_is_written(root, capsys):
    """The autouse conftest transport refuses every call: the API checks and the probe fail, nothing is sent."""
    assert _run(["--workspace", "fx", "--json"]) == EXIT_FAIL
    got = _json(capsys)
    assert {c["section"] for c in got["workspaces"][0]["checks"]} == {"config", "doctor", "ads_write"}
    assert not list((root / "fx" / "data").rglob("preflight.run.json"))
