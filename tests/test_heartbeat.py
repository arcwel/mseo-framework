"""Heartbeat ping (audit 31) and the weekly sections of the summary email (plan 3.4 item 5)."""

from __future__ import annotations

import datetime as dt
import json


from mseo import cli, watchdog, workspace
from mseo.fsutil import write_json_atomic
from tests.conftest import FX
from tests.fakes import FakeKeychain
from tests.test_watchdog import FROM, NOW, TO, _healthy, _outcome, _record, _schedule, env  # noqa: F401 - fixture and helpers

HB_URL = "https://hc.example/ping/0123456789abcdef"
OPERATOR_FINDINGS = watchdog.operator_findings  # the real one: the shared env fixture stubs it out
DAY = dt.date(2026, 11, 10)  # a Tuesday: the last complete week is 2026-W45
W = "2026-W45"


def _cfg(env, **extra):
    cfg = env["root"].parent / "alerts.toml"
    cfg.write_text(f'to = "{TO}"\nfrom = "{FROM}"\ntimezone = "{FX["timezone"]}"\n'
                   + "".join(f'{k} = "{v}"\n' for k, v in extra.items()))
    return cfg


class Fetch:
    def __init__(self, code=200, raise_=None):
        self.code, self.raise_, self.calls = code, raise_, []

    def __call__(self, url, timeout):
        self.calls.append((url, timeout))
        if self.raise_:
            raise self.raise_
        return self.code


# ------------------------------------------------------------------ heartbeat

def test_heartbeat_gets_the_url_with_a_10s_timeout():
    f = Fetch()
    hb = watchdog.heartbeat({"heartbeat_url": HB_URL}, fetcher=f)
    assert f.calls == [(HB_URL, 10)]
    assert hb == {"status": "ok", "host": "hc.example", "http": 200}


def test_heartbeat_failure_is_logged_never_raised():
    hb = watchdog.heartbeat({"heartbeat_url": HB_URL}, fetcher=Fetch(raise_=OSError("boom")))
    assert hb["status"] == "failed" and "boom" in hb["error"]
    assert HB_URL not in json.dumps(hb)  # the token never appears in the status
    assert watchdog.heartbeat({"heartbeat_url": HB_URL}, fetcher=Fetch(code=500))["status"] == "failed"


def test_heartbeat_without_a_url_is_not_configured():
    assert watchdog.heartbeat({}, fetcher=Fetch())["status"] == "not configured"


def test_run_pings_after_a_successful_run_only(env, monkeypatch):
    _cfg(env, heartbeat_url=HB_URL)
    f = Fetch()
    sent = []
    result = watchdog.run(NOW, sender=sent.append, fetcher=f)
    assert result["heartbeat"]["status"] == "ok" and f.calls == [(HB_URL, 10)]
    f2 = Fetch()
    assert "heartbeat" not in watchdog.run(NOW, sender=sent.append, dry_run=True, fetcher=f2) and f2.calls == []


def test_run_survives_a_failed_ping(env):
    _cfg(env, heartbeat_url=HB_URL)
    result = watchdog.run(NOW, sender=lambda m: None, fetcher=Fetch(raise_=TimeoutError("slow")))
    assert result["heartbeat"]["status"] == "failed"


def test_heartbeat_cli_dry_run_prints_the_host_only(env, capsys):
    _cfg(env, heartbeat_url=HB_URL)
    assert cli.main(["heartbeat", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "hc.example" in out and "0123456789abcdef" not in out
    assert cli.main(["heartbeat", "--dry-run", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["url"] == HB_URL


def test_heartbeat_cli_without_a_url_is_3(env, capsys):
    assert cli.main(["heartbeat", "--dry-run"]) == 3
    assert "not configured" in capsys.readouterr().out


# ------------------------------------------------------------------ weekly sections

def test_last_complete_week():
    assert watchdog.last_complete_week(DAY) == W
    assert watchdog.last_complete_week(dt.date(2026, 11, 9)) == W  # a Monday still reports the week just ended


def _ws():
    return workspace.open("fx", keychain=FakeKeychain())


def test_summary_without_weekly_files_has_no_sections(env):
    assert watchdog.workspace_sections(_ws(), DAY) == []
    msg = watchdog.compose_summary({"to": TO, "from": FROM}, [], [], DAY)
    assert "week 2026-W45" not in msg.get_content()


def test_summary_sections_from_synthetic_files(env):
    ws = _ws()
    write_json_atomic(ws.path("data", "weeks", f"{W}.shadow.json"), {"status": "pass", "rows": []})
    write_json_atomic(ws.path("data", "weeks", f"{W}.json"), {"sources": {
        "ga4": {"status": "ok", "metrics": {"sessions": 120, "keyEvents": 4, "totalUsers": None}},
        "search_console": {"status": "not available"}}})
    write_json_atomic(ws.path("data", "weeks", f"{W}.ads-audit.json"),
                      {"checks": [{"status": "fail"}, {"status": "warn"}, {"status": "warn"}, {"status": "pass"}]})
    write_json_atomic(ws.path("data", "batches", "1.json"),
                      {"items": [{"status": "proposed"}, {"status": "approved"}, {"status": "proposed"}]})
    write_json_atomic(ws.path("data", "audits", "2026-11-08-site.json"), {"counts": {"fail": 2, "warn": 5, "info": 1}})
    write_json_atomic(ws.path("drafts", "good_article.md.check.json"), {"result": "pass", "slug": "good-article"})
    log_path = ws.file("content_log")
    log = json.loads(log_path.read_text())
    log["articles"].append({"slug": "older-piece", "status": "published", "date": "2026-10-01",
                            "measured_28d": {"updated": "2026-11-08", "clicks": 12}})
    log["articles"].append({"slug": "stale-piece", "status": "published", "date": "2026-09-01",
                            "measured_28d": {"updated": "2026-10-01", "clicks": 3}})
    log_path.write_text(json.dumps(log))
    lines = watchdog.workspace_sections(ws, DAY)
    assert f"shadow verdict {W}: pass" in lines
    assert "  ga4: sessions 120, keyEvents 4" in lines and "  search_console: not available" in lines
    assert f"Ads audit {W}: 1 fail, 2 warn (4 checks)" in lines
    assert "open action batch: 2 item(s) proposed and not approved" in lines
    assert "drafts awaiting approval: good-article" in lines
    assert "measured items (last 7 days): 1" in lines
    assert "site audit 2026-11-08: 2 fail, 5 warn" in lines
    body = watchdog.compose_summary({"to": TO, "from": FROM}, [], [], DAY).get_content()
    assert f"fx, week {W}:" in body and "shadow verdict" in body


def test_damaged_weekly_files_are_tolerated(env):
    ws = _ws()
    for name in (f"{W}.shadow.json", f"{W}.json", f"{W}.ads-audit.json"):
        ws.path("data", "weeks").mkdir(parents=True, exist_ok=True)
        (ws.path("data", "weeks") / name).write_text("{not json")
    (ws.path("data", "batches")).mkdir(parents=True)
    (ws.path("data", "batches") / "x.json").write_text("[1, 2]")
    assert watchdog.workspace_sections(ws, DAY) == []


def test_a_draft_without_a_passing_check_is_not_awaiting_approval(env):
    ws = _ws()
    write_json_atomic(ws.path("drafts", "good_article.md.check.json"), {"result": "fail", "slug": "good-article"})
    assert not any("awaiting" in l for l in watchdog.workspace_sections(ws, DAY))


# ------------------------------------------------------------------ a missing heartbeat is reported (audit 2026-11-22 H4)

def _missing(result):
    return [f for f in result["findings"] if f["condition"] == "heartbeat_missing"]


def test_the_watchdog_alerts_when_no_heartbeat_is_configured(env, monkeypatch):
    monkeypatch.setattr(watchdog, "operator_findings", OPERATOR_FINDINGS)
    _cfg(env)
    sent = []
    result = watchdog.run(NOW, sender=sent.append, fetcher=Fetch())
    found = _missing(result)
    assert len(found) == 1 and found[0]["alert"] and "heartbeat_url" in found[0]["detail"]
    assert any("heartbeat missing" in m["Subject"] for m in sent)
    sent.clear()
    watchdog.run(NOW + dt.timedelta(hours=6), sender=sent.append, fetcher=Fetch())
    assert not any("heartbeat missing" in m["Subject"] for m in sent)  # once a day, like every other alert


def test_a_configured_heartbeat_raises_no_finding(env, monkeypatch):
    monkeypatch.setattr(watchdog, "operator_findings", OPERATOR_FINDINGS)
    _cfg(env, heartbeat_url=HB_URL)
    assert _missing(watchdog.run(NOW, sender=lambda m: None, fetcher=Fetch())) == []


def test_doctor_fails_without_a_heartbeat_and_never_prints_the_token(env, monkeypatch):
    from mseo import doctor

    ws = workspace.open("fx", keychain=FakeKeychain())
    monkeypatch.setenv("MSEO_ALERTS_CONFIG", str(env["root"].parent / "absent.toml"))
    item = doctor.heartbeat_item()
    assert not item["ok"] and "alerts are not configured" in item["detail"]
    monkeypatch.setenv("MSEO_ALERTS_CONFIG", str(_cfg(env)))
    item = doctor.heartbeat_item()
    assert not item["ok"] and "heartbeat_url" in item["detail"]
    assert item in doctor.run(ws).checks and doctor.run(ws).code != 0
    _cfg(env, heartbeat_url=HB_URL)
    item = doctor.heartbeat_item()
    assert item["ok"] and "hc.example" in item["detail"] and "0123456789abcdef" not in item["detail"]


# ------------------------------------------------------------------ the heartbeat is withheld (api-first section 8)

def test_run_withholds_the_heartbeat_when_a_scheduled_workspace_has_not_run(env):
    _cfg(env, heartbeat_url=HB_URL)
    _schedule(env)  # scheduled, and no outcome for its last slot
    f = Fetch()
    result = watchdog.run(NOW, sender=lambda m: None, fetcher=f)
    assert f.calls == []
    hb = result["heartbeat"]
    assert hb["status"] == "withheld" and "fx" in hb["reason"] and "not_run" in hb["reason"]
    assert "0123456789abcdef" not in json.dumps(hb)


def test_run_withholds_the_heartbeat_when_a_scheduled_source_is_stale(env):
    _cfg(env, heartbeat_url=HB_URL)
    _schedule(env)
    ws = _ws()
    _healthy(ws, NOW)
    old = NOW - dt.timedelta(days=40)
    _record(ws, "ga4", "ok", started=old - dt.timedelta(days=1), end=old.date())  # an older first record
    for rec_dir in sorted(ws.path("data", "runs").iterdir()):  # drop ga4's fresh record
        rec = json.loads((rec_dir / "record.json").read_text())
        if rec["source"] == "ga4" and rec["period"]["end"] != old.date().isoformat():
            (rec_dir / "record.json").unlink()
    f = Fetch()
    result = watchdog.run(NOW, sender=lambda m: None, fetcher=f)
    assert f.calls == [] and result["heartbeat"]["status"] == "withheld"
    assert "stale" in result["heartbeat"]["reason"] and "ga4" in result["heartbeat"]["reason"]


def test_run_pings_when_every_scheduled_workspace_is_healthy(env):
    _cfg(env, heartbeat_url=HB_URL)
    _schedule(env)
    _healthy(_ws(), NOW)
    f = Fetch()
    result = watchdog.run(NOW, sender=lambda m: None, fetcher=f)
    assert result["heartbeat"]["status"] == "ok" and f.calls == [(HB_URL, 10)]


def test_other_findings_do_not_withhold_the_heartbeat(env):
    """Only not_run and stale mean the schedule itself stopped: a failed job alerts by email, and the switch stays
    quiet only for a Mac or a schedule that has gone silent."""
    _cfg(env, heartbeat_url=HB_URL)
    _schedule(env)
    ws = _ws()
    _healthy(ws, NOW)
    _outcome(ws, "failed", started=NOW - dt.timedelta(hours=1), kind="monthly", month="2026-10")
    f = Fetch()
    result = watchdog.run(NOW, sender=lambda m: None, fetcher=f)
    assert any(x["condition"] == "monthly_failed" for x in result["findings"])
    assert result["heartbeat"]["status"] == "ok"


def test_the_status_line_says_the_heartbeat_was_withheld_and_why():
    line = watchdog.heartbeat_line({"status": "withheld", "host": "hc.example", "reason": "fx: not_run"})
    assert line == "heartbeat withheld (hc.example): fx: not_run"


# ------------------------------------------------------------------ v2 batch states in the summary (item 23)

def _v2_item(n, status, **extra):
    return {"n": n, "type": "pause_keyword", "target": {}, "before": {}, "after": {}, "evidence": [],
            "expected_metric": "cost", "item_hash": "0" * 64, "status": status, **extra}


BATCH = "20261109T120000Z-fx-ab12"


def test_summary_reads_v2_item_states_and_prints_the_decide_and_apply_commands(env):
    ws = _ws()
    write_json_atomic(ws.path("data", "batches", f"{BATCH}.json"), {
        "schema_version": "mseo.batch/2", "batch_id": BATCH, "workspace": "fx", "week": W,
        "created": "2026-11-09T12:00:00Z",
        "items": [_v2_item(1, "proposed"), _v2_item(2, "approved"), _v2_item(3, "proposed"),
                  _v2_item(4, "rejected"), _v2_item(5, "expired"), _v2_item(6, "applied"),
                  _v2_item(7, "drifted"), _v2_item(8, "approved", appliable=False)]})
    lines = watchdog.workspace_sections(ws, DAY)
    assert "open action batch: 2 item(s) proposed and not approved" in lines
    text = "\n".join(lines)
    assert (f"batch {BATCH}: 2 proposed, 2 approved (1 not appliable), 1 rejected, 1 expired, 1 applied, 1 drifted"
            in text)
    assert f"mseo actions approve --workspace fx --batch {BATCH} --items 1,3 --by <name>" in text
    assert f"mseo actions reject --workspace fx --batch {BATCH} --items 1,3 --reason <text> --by <name>" in text
    assert f"mseo actions apply --workspace fx --batch {BATCH}" in text


def test_a_proposed_item_that_is_not_appliable_is_never_offered_for_approval(env):
    """An item proposed from Sheet data (`appliable: false`) has no resource names: apply would refuse it, so the
    decide line leaves it out of approve. It can still be rejected."""
    ws = _ws()
    write_json_atomic(ws.path("data", "batches", f"{BATCH}.json"), {
        "schema_version": "mseo.batch/2", "batch_id": BATCH, "workspace": "fx", "week": W,
        "created": "2026-11-09T12:00:00Z",
        "items": [_v2_item(1, "proposed"), _v2_item(2, "proposed", appliable=False), _v2_item(3, "proposed")]})
    text = "\n".join(watchdog.workspace_sections(ws, DAY))
    assert f"batch {BATCH}: 3 proposed (1 not appliable)" in text
    assert f"mseo actions approve --workspace fx --batch {BATCH} --items 1,3 --by <name>" in text
    assert f"mseo actions reject --workspace fx --batch {BATCH} --items 1,2,3 --reason <text> --by <name>" in text


def test_a_batch_whose_only_proposed_item_is_not_appliable_offers_reject_only(env):
    ws = _ws()
    write_json_atomic(ws.path("data", "batches", f"{BATCH}.json"), {
        "schema_version": "mseo.batch/2", "batch_id": BATCH, "workspace": "fx", "week": W,
        "created": "2026-11-09T12:00:00Z", "items": [_v2_item(2, "proposed", appliable=False)]})
    text = "\n".join(watchdog.workspace_sections(ws, DAY))
    assert "mseo actions approve" not in text
    assert f"mseo actions reject --workspace fx --batch {BATCH} --items 2 --reason <text> --by <name>" in text


def test_a_decided_and_applied_v2_batch_prints_no_commands(env):
    ws = _ws()
    write_json_atomic(ws.path("data", "batches", f"{BATCH}.json"), {
        "schema_version": "mseo.batch/2", "batch_id": BATCH, "workspace": "fx", "week": W,
        "created": "2026-11-09T12:00:00Z",
        "items": [_v2_item(1, "applied"), _v2_item(2, "rejected"), _v2_item(3, "expired")]})
    text = "\n".join(watchdog.workspace_sections(ws, DAY))
    assert "mseo actions" not in text and "open action batch" not in text


def test_v1_batch_history_is_still_read_but_offers_no_apply(env):
    ws = _ws()
    write_json_atomic(ws.path("data", "batches", "20261020T120000Z-fx-cd34.json"), {
        "schema_version": "mseo.batch/1", "batch_id": "20261020T120000Z-fx-cd34", "workspace": "fx",
        "items": [{"n": 1, "status": "proposed"}, {"n": 2, "approved": True}, {"n": 3}, {"n": 4, "status": "measured"}]})
    lines = watchdog.workspace_sections(ws, DAY)
    assert "open action batch: 2 item(s) proposed and not approved" in lines
    assert not any("mseo actions" in line for line in lines)  # apply refuses a v1 batch: re-propose it


# ------------------------------------------------------------------ review 2026-11-26: which findings withhold

def _stale(source):
    return {"workspace": "fx", "condition": "stale", "source": source, "detail": "x", "alert": True}


def test_only_a_stale_required_source_withholds_the_heartbeat():
    """A stale optional source still alerts by email, but its schedule is running: the switch keeps pinging. A
    stale required source (sources.REGISTRY report == required) stops the pings."""
    from mseo import sources

    optional = [s for s, e in sources.REGISTRY.items() if e.report == "optional"]
    required = [s for s, e in sources.REGISTRY.items() if e.report == "required"]
    assert optional and required
    assert watchdog.withhold_reason([_stale(s) for s in optional]) is None
    assert watchdog.withhold_reason([_stale(required[0])]) == f"fx: stale ({required[0]})"


def test_an_unreadable_scheduled_workspace_withholds_the_heartbeat(env):
    """Review Low: a scheduled workspace whose customer.json no longer opens scans as nothing at all, so the pass
    cannot say its schedule is alive."""
    _cfg(env, heartbeat_url=HB_URL)
    _schedule(env)
    (env["root"] / "fx" / "customer.json").write_text("{not json")
    f = Fetch()
    result = watchdog.run(NOW, sender=lambda m: None, fetcher=f)
    assert any(x["condition"] == "unreadable" and x["workspace"] == "fx" for x in result["findings"])
    assert f.calls == [] and result["heartbeat"]["status"] == "withheld"
    assert "fx: unreadable" in result["heartbeat"]["reason"]


def test_an_unreadable_unscheduled_workspace_does_not_withhold():
    assert watchdog.withhold_reason([{"workspace": "fy", "condition": "unreadable", "source": None,
                                      "detail": "x", "alert": True}]) is None


def test_the_summary_names_a_browser_fallback(env):
    """CUJ 4: the digest says "via browser (quota)" for a source the browser fallback pulled."""
    ws = _ws()
    _record(ws, "ga4", "ok", started=NOW - dt.timedelta(days=1))
    rec_dir = next(ws.path("data", "runs").iterdir())
    rec = json.loads((rec_dir / "record.json").read_text())
    rec.update(failure_class="fallback_used", fallback_reason="quota")
    (rec_dir / "record.json").write_text(json.dumps(rec))
    write_json_atomic(ws.path("data", "weeks", f"{W}.json"), {"sources": {
        "ga4": {"status": "ok", "run_id": rec_dir.name, "metrics": {"sessions": 120}},
        "search_console": {"status": "ok", "run_id": "gone", "metrics": {"clicks": 3}}}})
    lines = watchdog.workspace_sections(ws, DAY)
    assert "  ga4: sessions 120 (via browser (quota))" in lines and "  search_console: clicks 3" in lines
