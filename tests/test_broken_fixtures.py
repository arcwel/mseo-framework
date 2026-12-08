"""Every broken fixture stops at its gate (design api-first-automation item 26, the broken fixtures table): one
table-driven proof. Each fixture under tests/workspaces/broken/ is fx on a healthy operator machine with one change
(`tests.conftest.broken_workspace`); this file runs the gate the table names and checks the result and the field,
file or item the gate names. The no_account row is the regression check: AI visibility, with no account entry of its
own, is pulled through open_seo with no error.

Two fixtures carry their change outside customer.json and machine/, which `broken_workspace` does not copy:
stale_required has an earlier GA4 run record under workspace/data/runs (so GA4 is not a new source), and
quota_fallback has the recorded GA4 runReport answer under google/. `_apply_extras` puts them in place.

The gate-level detail of each fixture is tested next to its gate (test_api_checks, test_doctor_and_new, test_seal,
test_freshness_gate, test_fallback_reasons, test_ai_visibility_pull); this file is the whole table at once."""

from __future__ import annotations

import datetime as dt
import json
import shutil

import pytest

from mseo import doctor, seal, week
from mseo.adapters import ai_visibility, api_pull
from mseo.run import outcome, record
from mseo.runner import weekly
from tests.conftest import BROKEN, FX, broken_workspace
from tests.fakes import FakeGoogleApi
from tests.test_ai_visibility_pull import FakeOpenSeo
from tests.test_browser_pull import NOW
from tests.test_export_pull import W44
from tests.test_runner import NO_SEAL_CHECK, Pulls, ident
from tests.test_seal import passing_live_test

TODAY = "2026-11-09"
JOB_SOURCES = ["search_console", "ga4", "google_ads", "business_profile", "open_seo"]


@pytest.fixture
def chrome_state(tmp_path):
    path = tmp_path / "Local State"
    path.write_text(json.dumps({"profile": {"info_cache": {"Profile 3": {"name": FX["identity"]["chrome_profile"]}}}}))
    return path


def _apply_extras(name, root) -> None:
    """A fixture's workspace/ entries other than customer.json (its run records) merged into the fx copy."""
    extra = BROKEN / name / "workspace"
    for path in sorted(extra.rglob("*")) if extra.is_dir() else ():
        rel = path.relative_to(extra)
        if path.is_file() and rel != rel.parent / "customer.json":
            (root / "fx" / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(path, root / "fx" / rel)


def _job(ws, pulls, api_check):
    return weekly.run_job(ws, week="2026-W44", job_id=outcome.new_job_id(now=NOW), now=NOW,
                          pulls=pulls.table(JOB_SOURCES), identity_check=ident(), after=lambda ws, week, job_id: None,
                          api_check=api_check, **NO_SEAL_CHECK)


# ---------------------------------------------------------------- the gates: each returns (result, what it names)

def gate_api_checks(ws, ctx):
    """The weekly job with the real run-start API checks (doctor.api_checks) against a fake Google."""
    pulls = Pulls(ws)
    out = _job(ws, pulls, lambda ws: doctor.api_checks(ws, transport=FakeGoogleApi(ws.config)))
    assert pulls.calls == [] and out["run_ids"] == []  # refused before anything was pulled
    return f"{out['status']} {out['sources'].get('_job')}", f"{out['job_detail']['source']}: {out['error']}"


def gate_seal(ws, ctx):
    synced = []
    result = seal.seal(ws, live_test=passing_live_test, sync=lambda: synced.append(1),
                       chrome_state=ctx["chrome_state"])
    assert synced == [] and result.record == {} and not ws.path(".mseo", "seal.json").exists()
    return ("refused" if result.code == 1 else "sealed"), result.messages[0]


def gate_doctor(ws, ctx):
    """The doctor's setup checks: exactly one fails (the fixture's one change), and its detail names the fix."""
    failed = [c for c in doctor._setup_items(ws) if not c["ok"]]
    assert len(failed) == 1, failed
    assert any(c["check"] == failed[0]["check"] and not c["ok"] for c in doctor.run(ws, chrome_state=ctx["chrome_state"]).checks)
    return "failed", f"{failed[0]['check']}: {failed[0]['detail']}"


def gate_freshness(ws, ctx):
    """The weekly job whose GA4 pull fails: GA4 has an earlier record, so it is not new, and the gate refuses."""
    assert any(r["source"] == "ga4" and r["status"] == "ok" for r in record.load_all(ws))  # the fixture's record
    ran = []
    out = weekly.run_job(ws, week="2026-W44", job_id=outcome.new_job_id(now=NOW), now=NOW,
                         pulls=Pulls(ws, {"ga4": "page_changed"}).table(JOB_SOURCES), identity_check=ident(),
                         after=lambda ws, week, job_id: ran.append(week), api_check=lambda ws: [], **NO_SEAL_CHECK)
    assert ran == [] and "no week was written" in out["error"]
    return f"{out['status']} {out['sources'].get('_job')}", f"{out['job_detail']['source']}: {out['error']}"


def gate_api_pull(ws, ctx):
    """GA4 by API answers the fixture's recorded runReport (a spent quota). Sealed workspaces are API-only
    (2026-11-28): the record is the stop class api_unavailable and declares no fallback, so nothing goes to the
    browser (the fixture keeps its old name)."""
    answer = json.loads((BROKEN / "quota_fallback" / "google" / "ga4_run_report.json").read_text())
    google = FakeGoogleApi(ws.config, override={answer["url"]: (answer["status"], answer["body"])})
    code, first, _ = api_pull.pull(ws, "ga4", W44, transport=google, sleep=lambda s: None)
    assert code != 0 and first["adapter"] == "api" and first["status"] == "error"
    assert not api_pull.falls_back("ga4", first) and first.get("fallback_reason") is None
    record.validate(record.load(ws.path("data", "runs", first["run_id"], "record.json")))
    return first["failure_class"], f"no fallback: {first['error']}"


def gate_none(ws, ctx):
    """No gate stops it: ai_visibility is a companion of open_seo, pulled with open_seo's project id."""
    assert "ai_visibility" not in ws.config["accounts"] and "ai_visibility" in week.week_sources(ws)
    code, rec, line = ai_visibility.pull(ws, W44, call=FakeOpenSeo())
    assert code == 0 and rec.get("failure_class") is None and rec["error"] is None, line
    assert rec["account_id_expected"] == rec["account_id_seen"] == ws.account("open_seo")
    return rec["status"], rec["source"]


ROWS = [  # (fixture, gate, expected result, what the gate must name)
    ("wrong_email", gate_api_checks, "refused precheck_failed", "ga4"),
    ("export_adapter", gate_seal, "refused", "accounts.ga4.adapter"),
    ("manual_check", gate_seal, "refused", "accounts.open_seo.check"),
    ("no_heartbeat", gate_doctor, "failed", "heartbeat_url"),
    ("test_schedule", gate_doctor, "failed", "com.mseo.fx.test.plist"),
    ("no_psi_key", gate_doctor, "failed", "mseo.fx.pagespeed"),
    ("stale_required", gate_freshness, "refused stale_required", "ga4"),
    ("quota_fallback", gate_api_pull, "api_unavailable", "quota"),
    ("missing_plist", gate_doctor, "failed", "com.mseo.fx.monthly.plist"),
    ("no_account", gate_none, "ok", "ai_visibility"),
]


@pytest.mark.parametrize("name,gate,expected,named", ROWS, ids=[r[0] for r in ROWS])
def test_each_broken_fixture_stops_at_its_gate(root, monkeypatch, chrome_state, name, gate, expected, named):
    monkeypatch.setenv("MSEO_TODAY", TODAY)
    monkeypatch.setattr(doctor, "today", lambda: dt.date.fromisoformat(TODAY))
    ws, _ = broken_workspace(name, root, monkeypatch)
    _apply_extras(name, root)
    result, text = gate(ws, {"chrome_state": chrome_state})
    assert result == expected, text
    assert named in text


def test_the_table_covers_every_broken_fixture():
    on_disk = {p.name for p in BROKEN.iterdir() if p.is_dir() and not p.name.startswith("_")}
    assert on_disk == {r[0] for r in ROWS}


def test_the_baseline_passes_every_gate_the_table_uses(root, monkeypatch, chrome_state):
    """The healthy machine with fx unchanged: the doctor's setup checks pass, the seal seals, the API checks pass."""
    monkeypatch.setenv("MSEO_TODAY", TODAY)
    ws, _ = broken_workspace("_baseline", root, monkeypatch)
    assert all(c["ok"] for c in doctor._setup_items(ws))
    assert all(i["ok"] for i in doctor.api_checks(ws, transport=FakeGoogleApi(ws.config)))
    assert seal.seal(ws, live_test=passing_live_test, sync=None, chrome_state=chrome_state).record
