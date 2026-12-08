"""mseo week analyze: the weekly job's analysis steps, each isolated so one failure never sinks the report."""

from __future__ import annotations

import json
import re

import pytest

from mseo import analyze, workspace
from mseo.ads import batch as batch_mod
from mseo.ads.tables import NoTables
from tests.fakes import FakeKeychain

W = "2026-W46"


@pytest.fixture
def ws(root):
    return workspace.open("fx", keychain=FakeKeychain())


def _steps(**over):
    """Every step a no-op success unless overridden."""
    base = {name: (lambda ws, week, now: {"status": "pass"}) for name in analyze.STEP_NAMES}
    return {**base, **over}


def test_every_step_runs_and_the_result_is_written(ws):
    seen = []
    steps = {n: (lambda ws, week, now, n=n: seen.append(n) or {"status": "pass"}) for n in analyze.STEP_NAMES}
    out = analyze.run(ws, W, steps=steps)
    assert seen == list(analyze.STEP_NAMES)
    assert all(out["steps"][n]["result"] == "ok" for n in analyze.STEP_NAMES)
    saved = json.loads(ws.path("data", "weeks", f"{W}.analysis.json").read_text())
    assert saved["week"] == W and set(saved["steps"]) == set(analyze.STEP_NAMES)


def test_a_step_that_raises_does_not_stop_the_others(ws):
    def boom(ws, week, now):
        raise RuntimeError("site unreachable")

    out = analyze.run(ws, W, steps=_steps(site_audit=boom))
    assert out["steps"]["site_audit"]["result"] == "error" and "site unreachable" in out["steps"]["site_audit"]["detail"]
    assert out["steps"]["content_topics"]["result"] == "ok"


def test_no_ads_tables_is_a_skip_not_an_error(ws):
    def none(ws, week, now):
        raise NoTables("no ok run of the week holds the sheet tables")

    out = analyze.run(ws, W, steps=_steps(ads_tracking=none, ads_audit=none, ads_batch=none))
    assert out["steps"]["ads_audit"]["result"] == "skipped" and "sheet tables" in out["steps"]["ads_audit"]["detail"]


def test_a_failed_tracking_gate_blocks_the_batch_with_its_reason(ws):
    def gated(ws, week, now):
        raise batch_mod.BatchError("the tracking gate fails for 2026-W46 (phone_call_primary)")

    out = analyze.run(ws, W, steps=_steps(ads_batch=gated))
    assert out["steps"]["ads_batch"]["result"] == "blocked" and "phone_call_primary" in out["steps"]["ads_batch"]["detail"]


def test_the_batch_step_reuses_this_week_s_batch_for_the_same_ads_pull(ws, monkeypatch):
    """A re-run of the job must not pile up a new batch each time."""
    made = []
    monkeypatch.setattr(analyze, "_ads_run_id", lambda ws, week: "20261116T143000Z-google_ads-aaaa")
    monkeypatch.setattr(batch_mod, "propose", lambda ws, week, now=None: made.append(1) or batch_mod.save_batch(ws, {
        "schema_version": batch_mod.BATCH_SCHEMA, "batch_id": batch_mod.new_batch_id(ws.slug), "workspace": ws.slug, "week": week,
        "created": "2026-11-16T15:00:00Z", "source_run_ids": ["20261116T143000Z-google_ads-aaaa"], "items": []})
        or batch_mod._batches(ws)[-1])
    first = analyze.ads_batch(ws, W, None)
    again = analyze.ads_batch(ws, W, None)
    assert len(made) == 1 and first["batch_id"] == again["batch_id"] and again["reused"] is True


def test_cli_week_analyze_writes_the_file_and_prints_each_step(ws, monkeypatch, capsys):
    from mseo import cli

    monkeypatch.setattr(analyze, "STEPS", _steps())
    assert cli.main(["week", "analyze", "--workspace", "fx", "--week", W], keychain=FakeKeychain()) == 0
    out = capsys.readouterr().out
    assert re.search(r"ads_audit\s+ok", out) and ws.path("data", "weeks", f"{W}.analysis.json").is_file()


def test_the_cli_exits_1_when_a_step_errored(ws, monkeypatch):
    from mseo import cli

    def boom(ws, week, now):
        raise RuntimeError("x")

    monkeypatch.setattr(analyze, "STEPS", _steps(site_audit=boom))
    assert cli.main(["week", "analyze", "--workspace", "fx", "--week", W], keychain=FakeKeychain()) == 1


def test_failed_names_the_steps_that_errored(ws):
    out = analyze.run(ws, W, steps=_steps(site_audit=lambda ws, week, now: (_ for _ in ()).throw(RuntimeError("x"))))
    assert analyze.failed(out) == ["site_audit"]
