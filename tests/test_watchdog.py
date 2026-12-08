"""M2 step 12 (build plan A4): the watchdog table, alert keys and the daily summary (D1, Watchdog and alerts)."""

import datetime as dt
import json

import pytest

from mseo import cli, doctor, sources, watchdog, workspace
from mseo.run import classes, outcome, record
from mseo.runner import lock, schedule
from tests.conftest import FX, FY, browser_only, edit_config
from tests.fakes import FakeKeychain

REAL_BLOCKING_CHECKS = doctor.blocking_checks

FROM, TO = "alerts@ops.example", "operator@ops.example"


@pytest.fixture
def env(root, tmp_path, monkeypatch):
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "state"))
    agents = tmp_path / "LaunchAgents"
    monkeypatch.setenv("MSEO_LAUNCH_AGENTS", str(agents))
    cfg = tmp_path / "alerts.toml"
    cfg.write_text(f'to = "{TO}"\nfrom = "{FROM}"\ntimezone = "{FX["timezone"]}"\n')
    monkeypatch.setenv("MSEO_ALERTS_CONFIG", str(cfg))
    # The table tests isolate outcomes and records; the would_block tests put the real file checks back.
    monkeypatch.setattr(doctor, "blocking_checks", lambda ws, **kw: [])
    monkeypatch.setattr(watchdog, "operator_findings", lambda: [])  # likewise; tests/test_heartbeat.py puts it back
    return {"root": root, "agents": agents, "state": tmp_path / "state"}


def _ws(slug="fx"):
    return workspace.open(slug, keychain=FakeKeychain())


def _schedule(env, slug="fx"):
    env["agents"].mkdir(exist_ok=True)
    (env["agents"] / f"{schedule.label(slug)}.plist").write_text("<plist/>")


def _outcome(ws, status, *, started, scheduled_for=None, shared=False, job=None, kind="weekly", write=True, **extra):
    out = outcome.build(job_id=job or outcome.new_job_id(kind=kind, now=started), workspace=ws.slug, status=status,
                        scheduled_for=scheduled_for, started=started, finished=started, run_ids=[],
                        identity_check={}, identity_shared=shared, usage=None,
                        error=None if status == "ok" else f"{status} for the test", **extra)
    if write:
        outcome.write(ws.path("data", "outcomes"), out, ws=ws)
    return out


def _record(ws, source, status, *, started, end: dt.date | None = None, cls=None, job=None, identity=None):
    run_id = record.new_run_id(source, now=started)
    end = end or (started.date() - dt.timedelta(days=1))
    period = {"start": (end - dt.timedelta(days=6)).isoformat(), "end": end.isoformat(), "tz": FX["timezone"]}
    expected = ws.account(source) if source in ws.config["accounts"] else None
    rec = record.build(run_id=run_id, job_id=job, workspace=ws.slug, source=source, adapter="browser",
                       identity=identity or FX["identity"]["email"], period=period,
                       account_id_expected=expected, account_id_seen=expected if status == "ok" else None,
                       seen_via="page:test_header" if status == "ok" else "none", status=status,
                       complete={"value": status == "ok", "reason": None if status == "ok" else status}, files=[],
                       started=started, finished=started, error=None if status in ("ok", "empty") else "for the test",
                       failure_class=cls)
    record.write(ws.path("data", "runs", run_id), rec, ws=ws)
    return rec


def _healthy(ws, now):
    slot = schedule.last_slot(ws, now)
    _outcome(ws, "ok", started=slot + dt.timedelta(minutes=2), scheduled_for=slot)
    for s in watchdog.scheduled_sources(ws):
        _record(ws, s, "ok", started=slot + dt.timedelta(minutes=5))
    return slot


def _conds(findings, slug="fx"):
    """(condition, source) of the workspace's findings. ledger_not_started (summary only) is left out: these
    workspaces never started their record ledger, and the ledger's own tests (test_ledger.py) check it."""
    return {(f["condition"], f["source"]) for f in findings if f["workspace"] == slug
            and f["condition"] != "ledger_not_started"}


NOW = dt.datetime(2026, 11, 10, 17, 0, tzinfo=dt.timezone.utc)  # a Tuesday


# ------------------------------------------------------------------ the table

def test_a_healthy_scheduled_workspace_has_no_findings(env):
    _schedule(env)
    _healthy(_ws(), NOW)
    assert _conds(watchdog.scan(NOW)) == set()


def test_an_unscheduled_workspace_is_never_not_run_or_stale(env):
    assert _conds(watchdog.scan(NOW)) == set()


def test_no_outcome_six_hours_after_the_slot_is_not_run(env):
    _schedule(env)
    ws = _ws()
    slot = schedule.last_slot(ws, NOW)
    assert ("not_run", None) in _conds(watchdog.scan(slot + dt.timedelta(hours=6, minutes=1)))
    assert ("not_run", None) not in _conds(watchdog.scan(slot + dt.timedelta(hours=5)))


def test_an_outcome_with_status_not_run_is_not_run(env):
    _schedule(env)
    ws = _ws()
    slot = _healthy(ws, NOW)
    _outcome(ws, "not_run", started=slot + dt.timedelta(hours=2), scheduled_for=slot)
    assert ("not_run", None) in _conds(watchdog.scan(NOW))


@pytest.mark.parametrize("status", ["refused", "killed", "failed", "partial"])
def test_a_bad_latest_outcome_is_reported(env, status):
    ws = _ws()
    _outcome(ws, "ok", started=NOW - dt.timedelta(days=8))
    _outcome(ws, status, started=NOW - dt.timedelta(hours=3))
    assert (status, None) in _conds(watchdog.scan(NOW))


def test_only_the_latest_outcome_counts(env):
    ws = _ws()
    _outcome(ws, "failed", started=NOW - dt.timedelta(days=8))
    _outcome(ws, "ok", started=NOW - dt.timedelta(hours=3))
    assert _conds(watchdog.scan(NOW)) == set()


@pytest.mark.parametrize("status", ["auth_failed", "wrong_account", "unverified_account", "layout_changed",
                                    "budget_exceeded", "no_access", "error"])
def test_a_bad_latest_record_is_reported_per_source(env, status):
    ws = _ws()
    _record(ws, "ga4", "ok", started=NOW - dt.timedelta(days=8))
    _record(ws, "ga4", status, started=NOW - dt.timedelta(hours=3))
    assert (status, "ga4") in _conds(watchdog.scan(NOW))


def test_a_source_with_no_recent_ok_record_is_stale(env):
    _schedule(env)
    ws = _ws()
    slot = schedule.last_slot(ws, NOW)
    _outcome(ws, "ok", started=slot + dt.timedelta(minutes=2), scheduled_for=slot)
    for s in watchdog.scheduled_sources(ws):
        old = (NOW - dt.timedelta(days=9)).date() if s == "search_console" else None
        _record(ws, s, "ok", started=slot + dt.timedelta(minutes=5), end=old)
    found = _conds(watchdog.scan(NOW))
    assert ("stale", "search_console") in found and ("stale", "ga4") not in found


def test_late_and_shared_identity_are_summary_only(env):
    _schedule(env)
    ws = _ws()
    slot = schedule.last_slot(ws, NOW)
    for s in watchdog.scheduled_sources(ws):
        _record(ws, s, "ok", started=slot + dt.timedelta(hours=2))
    _outcome(ws, "ok", started=slot + dt.timedelta(hours=2), scheduled_for=slot, shared=True)
    found = watchdog.scan(NOW)
    assert _conds(found) == {("late", None), ("shared_identity", None)}
    assert not any(f["alert"] for f in found)


def test_scan_never_touches_the_keychain(env, monkeypatch):
    """The watchdog holds no customer credentials: opening a workspace for it must not reach the Keychain."""
    from mseo import secrets

    def refuse(*a, **kw):
        raise AssertionError("the watchdog reached the Keychain")

    monkeypatch.setattr(secrets, "Keychain", refuse)
    _outcome(_ws(), "failed", started=NOW - dt.timedelta(hours=3))
    assert ("failed", None) in _conds(watchdog.scan(NOW))


# ------------------------------------------------------------------ alert keys and the summary

class Outbox(list):
    def __call__(self, msg):
        self.append(msg)


def test_a_new_key_is_emailed_once_then_daily(env):
    ws = _ws()
    _outcome(ws, "failed", started=NOW - dt.timedelta(hours=3))
    box = Outbox()
    watchdog.run(NOW, sender=box)
    alerts = [m for m in box if "alert" in m["Subject"].lower()]
    assert len(alerts) == 1 and "fx" in alerts[0]["Subject"] and "failed" in alerts[0].get_content()
    box.clear()
    watchdog.run(NOW + dt.timedelta(hours=12), sender=box)
    assert not [m for m in box if "alert" in m["Subject"].lower()]
    watchdog.run(NOW + dt.timedelta(hours=25), sender=box)
    assert len([m for m in box if "alert" in m["Subject"].lower()]) == 1


def test_a_cleared_key_goes_in_the_next_summary(env):
    ws = _ws()
    bad = _outcome(ws, "failed", started=NOW - dt.timedelta(hours=3))
    watchdog.run(NOW, sender=Outbox())
    ws.path("data", "outcomes", f"{bad['job_id']}.json").unlink()
    _outcome(ws, "ok", started=NOW)
    box = Outbox()
    watchdog.run(NOW + dt.timedelta(days=1), sender=box)
    summary = _summary()
    assert summary and "cleared" in summary[-1] and "failed" in summary[-1]


def test_the_summary_goes_once_a_day_even_when_all_is_well(env):
    tz = watchdog.operator_tz()
    morning = dt.datetime.combine(NOW.astimezone(tz).date(), dt.time(9, 0), tzinfo=tz)
    box = Outbox()
    watchdog.run(morning, sender=box)
    first = _summary()
    assert len(first) == 1
    assert box == []  # the summary is recorded on disk, never emailed
    folder = watchdog._state_path().parent / "daily-summaries"
    mtime = next(folder.glob("*.txt")).stat().st_mtime_ns
    watchdog.run(morning + dt.timedelta(hours=12), sender=box)
    watchdog.run(morning - dt.timedelta(hours=2) + dt.timedelta(days=1), sender=box)  # 07:00 next day: not yet
    assert _summary() == first and box == []
    assert next(folder.glob("*.txt")).stat().st_mtime_ns == mtime  # not written a second time


def test_a_summary_that_cannot_be_written_loses_neither_state_nor_heartbeat(env, monkeypatch):
    tz = watchdog.operator_tz()
    morning = dt.datetime.combine(NOW.astimezone(tz).date(), dt.time(9, 0), tzinfo=tz)
    monkeypatch.setattr(watchdog, "record_summary", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    result = watchdog.run(morning, sender=Outbox())
    assert "disk full" in result["summary_error"] and "heartbeat" in result
    assert watchdog.load_state()["summary_sent"]


def test_emails_go_from_and_to_the_configured_addresses(env):
    _outcome(_ws(), "failed", started=NOW - dt.timedelta(hours=3))  # an alert is the only mail a pass sends
    box = Outbox()
    watchdog.run(dt.datetime(2026, 11, 10, 9, 30, tzinfo=watchdog.operator_tz()), sender=box)
    assert box and all(m["From"] == FROM and m["To"] == TO for m in box)


def test_dry_run_sends_nothing_and_keeps_state(env):
    ws = _ws()
    _outcome(ws, "failed", started=NOW - dt.timedelta(hours=3))
    result = watchdog.run(NOW, sender=None, dry_run=True)
    assert result["alerts"] and not (env["state"] / "alerts.json").exists()


def test_missing_password_fails_before_anything_is_sent(env):
    with pytest.raises(watchdog.AlertsNotConfigured, match="mseo.alerts.smtp"):
        watchdog.smtp_sender(keychain=FakeKeychain())


def test_cli_dry_run_prints_findings(env, capsys):
    _outcome(_ws(), "killed", started=NOW - dt.timedelta(hours=3))
    code = cli.main(["watchdog", "--dry-run", "--json"], keychain=FakeKeychain())
    out = json.loads(capsys.readouterr().out)
    assert code == 1 and any(f["condition"] == "killed" for f in out["findings"])


def test_alerts_password_reads_stdin_and_stores_it(env):
    import io

    kc = FakeKeychain()
    assert cli.main(["alerts", "password"], keychain=kc, stdin=io.StringIO("abcd efgh ijkl mnop\n")) == 0
    assert kc.get(watchdog.KEYCHAIN_SERVICE, FROM) == {"app_password": "abcd efgh ijkl mnop"}
    send = watchdog.smtp_sender(keychain=kc)
    assert callable(send)


# ------------------------------------------------------------------ Sonnet pentest 2026-11-07, Medium 3

def _raw_outcome(ws, started):
    out = _outcome(ws, "ok", started=NOW - dt.timedelta(hours=1))
    path = ws.path("data", "outcomes", f"{out['job_id']}.json")
    path.write_text(json.dumps({**out, "started": started}))
    return path


def test_an_outcome_with_an_impossible_date_is_invalid(env):
    for bad in ("2026-13-45T99:99:99Z", "2026-02-30T10:00:00Z"):
        with pytest.raises(record.RecordInvalid):
            outcome.load(_raw_outcome(_ws(), bad))


def test_an_impossible_date_in_one_workspace_does_not_silence_another(env):
    _raw_outcome(_ws("fx"), "2026-13-45T99:99:99Z")
    _outcome(_ws("fy"), "failed", started=NOW - dt.timedelta(hours=2))
    found = watchdog.scan(NOW)
    assert ("failed", None) in _conds(found, "fy")


def test_a_workspace_that_crashes_the_scan_is_reported_and_the_rest_still_scanned(env, monkeypatch):
    real = watchdog.scan_workspace

    def boom(ws, now, **kw):
        if ws.slug == "fx":
            raise ValueError("broken")
        return real(ws, now, **kw)
    monkeypatch.setattr(watchdog, "scan_workspace", boom)
    _outcome(_ws("fy"), "failed", started=NOW - dt.timedelta(hours=2))
    found = watchdog.scan(NOW)
    assert ("unreadable", None) in _conds(found, "fx") and ("failed", None) in _conds(found, "fy")


def test_a_damaged_last_sent_in_the_alert_state_resends_instead_of_crashing(env):
    _outcome(_ws(), "failed", started=NOW - dt.timedelta(hours=3))
    k = "fx|failed|-"
    for bad in ("2026-13-45T99:99:99+00:00", 42, "x", None):
        env["state"].mkdir(exist_ok=True)
        watchdog.save_state({"keys": {k: {"last_sent": bad}, "fy|x|-": "not a dict"}, "cleared": []})
        box = Outbox()
        watchdog.run(NOW, sender=box)
        assert [m for m in box if "alert" in m["Subject"].lower()], bad


def test_ts_returns_none_for_anything_but_an_aware_iso_time():
    for bad in ("2026-13-45T99:99:99Z", 42, "", None, "2026-11-07T10:00:00"):
        assert watchdog._ts(bad) is None, bad
    assert watchdog._ts("2026-11-07T10:00:00Z") == dt.datetime(2026, 11, 7, 10, tzinfo=dt.timezone.utc)


# ------------------------------------------------------------------ Stage C: warnings before a run (section 12)

@pytest.fixture
def chrome_state(tmp_path):
    path = tmp_path / "chrome" / "Local State"
    path.parent.mkdir()
    path.write_text(json.dumps({"profile": {"info_cache": {"Profile 3": {"name": FX["identity"]["chrome_profile"]}}}}))
    return path


def test_a_pending_security_change_would_block_the_next_run(env, monkeypatch, chrome_state):
    from mseo import seal
    from tests.conftest import edit_config

    monkeypatch.setattr(doctor, "blocking_checks", REAL_BLOCKING_CHECKS)
    monkeypatch.setattr(doctor, "CHROME_LOCAL_STATE", chrome_state)
    seal.seal(_ws(), live_test=lambda *_: {"status": "pass", "rows": []},
              pull_test=lambda *_: {"status": "pass", "rows": []}, sync=None, chrome_state=chrome_state)
    _schedule(env)
    ws = _ws()
    _healthy(ws, NOW)
    assert ("would_block", "seal current") not in _conds(watchdog.scan(NOW))
    edit_config(env["root"], "fx", lambda c: c["accounts"]["google_ads"].update(id=FY["accounts"]["google_ads"]["id"]))
    found = [f for f in watchdog.scan(NOW) if f["condition"] == "would_block" and f["source"] == "seal current"]
    nxt = schedule.next_slot(ws, NOW).astimezone(dt.timezone.utc).astimezone(schedule.ZoneInfo(FX["timezone"]))
    assert found and found[0]["alert"] and nxt.strftime("%a %Y-%m-%d %H:%M") in found[0]["detail"]
    assert "--approve" in found[0]["detail"]


def test_an_unscheduled_workspace_gets_no_would_block(env, monkeypatch):
    monkeypatch.setattr(doctor, "blocking_checks", lambda ws, **kw: [{"check": "x", "ok": False, "detail": "y"}])
    assert _conds(watchdog.scan(NOW)) == set()
    _schedule(env)
    _healthy(_ws(), NOW)
    assert ("would_block", "x") in _conds(watchdog.scan(NOW))


def test_a_no_access_record_alerts_as_no_access(env):
    ws = _ws()
    _record(ws, "business_profile", "no_access", started=NOW - dt.timedelta(hours=3), cls="no_access")
    found = [f for f in watchdog.scan(NOW) if f["source"] == "business_profile"]
    assert [f["condition"] for f in found] == ["no_access"] and found[0]["alert"]
    assert "no access" in watchdog._line(found[0])


def test_the_class_is_the_condition_when_a_record_has_one(env):
    ws = _ws()
    _record(ws, "ga4", "wrong_account", started=NOW - dt.timedelta(hours=3), cls="identity_mismatch")
    assert ("identity_mismatch", "ga4") in _conds(watchdog.scan(NOW))


def test_two_identities_sign_in_records_give_two_findings(env):
    other = FY["identity"]["email"]
    edit_config(env["root"], "fx", lambda c: c["accounts"]["business_profile"].update(identity_override={
        "email": other, "chrome_profile": "mseo-fx-override", "allow_shared": True, "temporary": True,
        "until": "grant lands"}))  # a second identity in use
    ws = _ws()
    for who in (FX["identity"]["email"], other):
        _record(ws, "sign_in", "auth_failed", started=NOW - dt.timedelta(hours=3), cls="login_expired", identity=who)
    got = _conds(watchdog.scan(NOW))
    assert {("login_expired", f"sign_in:{FX['identity']['email']}"), ("login_expired", f"sign_in:{other}")} <= got


def test_a_login_expired_sign_in_names_the_next_run(env):
    _schedule(env)
    ws = _ws()
    _healthy(ws, NOW)
    _record(ws, "sign_in", "auth_failed", started=NOW - dt.timedelta(hours=1), cls="login_expired")
    f = next(f for f in watchdog.scan(NOW) if f["condition"] == "login_expired")
    nxt = schedule.next_slot(ws, NOW).astimezone(schedule.ZoneInfo(FX["timezone"]))
    assert nxt.strftime("%a %Y-%m-%d %H:%M") in f["detail"]


def test_sign_in_not_run_is_summary_only(env, root):
    edit_config(root, "fx", browser_only)  # a sign-in is due only while a source is on a browser adapter
    _schedule(env)
    ws = _ws()
    _healthy(ws, NOW)
    eve = schedule.next_slot(ws, NOW) - dt.timedelta(hours=12)
    found = [f for f in watchdog.scan(eve) if f["condition"] == "sign_in_not_run"]
    assert found and not found[0]["alert"]
    _record(ws, "sign_in", "ok", started=eve - dt.timedelta(hours=2))
    assert not [f for f in watchdog.scan(eve) if f["condition"] == "sign_in_not_run"]
    assert "sign_in_not_run" in watchdog.SUMMARY_ONLY


def test_test_outcomes_under_test_are_never_read(env):
    ws = _ws()
    out = _outcome(ws, "failed", started=NOW - dt.timedelta(hours=3), kind="test", write=False)
    outcome.write(ws.path("data", "outcomes", "_test", "2026-11-10"), out)
    assert _conds(watchdog.scan(NOW)) == set()


def test_a_monthly_ok_outcome_does_not_mask_a_failed_weekly_one(env):
    ws = _ws()
    _outcome(ws, "failed", started=NOW - dt.timedelta(hours=5))
    _outcome(ws, "ok", started=NOW - dt.timedelta(hours=1), kind="monthly", month="2026-10", todo=0)
    assert ("failed", None) in _conds(watchdog.scan(NOW))


def test_a_monthly_outcome_does_not_stand_in_for_a_missed_weekly_slot(env):
    _schedule(env)
    ws = _ws()
    slot = schedule.last_slot(ws, NOW)
    _outcome(ws, "ok", started=slot + dt.timedelta(minutes=30), kind="monthly", month="2026-10", todo=0)
    assert ("not_run", None) in _conds(watchdog.scan(slot + dt.timedelta(hours=7)))


def test_monthly_draft_clears_once_the_todo_notes_are_gone(env):
    ws = _ws()
    report = ws.path("data", "reports", "2026-10.md")
    report.parent.mkdir(parents=True)
    report.write_text("# October\nTODO: one sentence on the month\nTODO: next month\n")
    _outcome(ws, "partial", started=NOW - dt.timedelta(hours=1), kind="monthly", month="2026-10", todo=2)
    found = {f["condition"]: f for f in watchdog.scan(NOW)}
    assert "2 notes to fill in data/reports/2026-10.md" in found["monthly_draft"]["detail"]
    assert "monthly_partial" in found
    report.write_text("# October\nA good month.\n")
    assert "monthly_draft" not in _conds_only(watchdog.scan(NOW))


def _conds_only(findings):
    return {f["condition"] for f in findings}


# ------------------------------------------------------------------ Stage C: alerts from the job (section 10)

def _alerts(box):
    return [m for m in box if "alert" in m["Subject"].lower()]


def test_send_now_sends_at_once_and_the_next_pass_does_not_resend(env):
    ws = _ws()
    out = _outcome(ws, "failed", started=NOW - dt.timedelta(minutes=5), write=False)
    box = Outbox()
    assert watchdog.send_now(ws, out, sender=box, now=NOW) is None
    assert len(_alerts(box)) == 1 and out["job_id"] in _alerts(box)[0].get_content()
    outcome.write(ws.path("data", "outcomes"), out)
    box.clear()
    watchdog.run(NOW + dt.timedelta(hours=1), sender=box)
    assert _alerts(box) == []
    assert out["job_id"] in watchdog.load_state()["sent_jobs"]


def test_records_of_a_job_that_already_alerted_are_summary_only(env):
    """CUJ 6: one expired login blocks several sources; the job's own alert is the one email."""
    ws = _ws()
    out = _outcome(ws, "failed", started=NOW - dt.timedelta(minutes=5), write=False)
    watchdog.send_now(ws, out, sender=Outbox(), now=NOW)
    outcome.write(ws.path("data", "outcomes"), out)
    for source in ("search_console", "ga4", "google_ads"):
        _record(ws, source, "auth_failed", started=NOW - dt.timedelta(minutes=4), cls="login_expired",
                job=out["job_id"])
    findings = watchdog.scan(NOW + dt.timedelta(hours=1), sent_jobs=watchdog.load_state()["sent_jobs"])
    blocked = [f for f in findings if f["condition"] == "login_expired"]
    assert len(blocked) == 3 and not any(f["alert"] for f in blocked)
    box = Outbox()
    watchdog.run(NOW + dt.timedelta(hours=1), sender=box)
    assert _alerts(box) == []


def test_sent_jobs_are_dropped_after_a_day(env):
    ws = _ws()
    out = _outcome(ws, "failed", started=NOW - dt.timedelta(minutes=5), write=False)
    watchdog.send_now(ws, out, sender=Outbox(), now=NOW)
    watchdog.run(NOW + dt.timedelta(days=1, hours=1), sender=Outbox())
    assert out["job_id"] not in watchdog.load_state()["sent_jobs"]


def test_send_now_returns_the_error_when_alerts_are_not_configured(env, monkeypatch, tmp_path):
    ws = _ws()
    out = _outcome(ws, "refused", started=NOW, write=False)
    monkeypatch.setenv("MSEO_ALERTS_CONFIG", str(tmp_path / "missing.toml"))
    err = watchdog.send_now(ws, out, sender=Outbox(), now=NOW)
    assert err and "missing.toml" in err
    monkeypatch.setenv("MSEO_ALERTS_CONFIG", str(env["root"].parent / "alerts.toml"))
    err = watchdog.send_now(ws, out, now=NOW)  # the default sender reads the Keychain: no item, so not configured
    assert err and watchdog.KEYCHAIN_SERVICE in err


def test_send_now_sends_nothing_for_an_ok_outcome(env):
    ws = _ws()
    box = Outbox()
    assert watchdog.send_now(ws, _outcome(ws, "ok", started=NOW, write=False), sender=box, now=NOW) is None
    assert box == []


def test_send_now_waits_for_the_alerts_lock_while_a_pass_holds_it(env):
    import threading

    ws = _ws()
    out = _outcome(ws, "failed", started=NOW, write=False)
    held, release = threading.Event(), threading.Event()

    def a_pass():
        with lock._flock("alerts", 0, 0.01) as got:
            assert got
            held.set()
            release.wait(5)
            watchdog.save_state({**watchdog.load_state(), "summary_sent": "2026-11-10"})

    t = threading.Thread(target=a_pass)
    t.start()
    held.wait(5)
    threading.Timer(0.3, release.set).start()
    started = dt.datetime.now()
    assert watchdog.send_now(ws, out, sender=Outbox(), now=NOW) is None
    t.join()
    assert dt.datetime.now() - started >= dt.timedelta(seconds=0.25)
    state = watchdog.load_state()
    assert state["summary_sent"] == "2026-11-10" and out["job_id"] in state["sent_jobs"]


def test_the_watchdog_runs_at_three_in_the_morning():
    assert (3, 0) in schedule.WATCHDOG_TIMES


# ------------------------------------------------------------------ review fixes: summary-only keys, wording, sign-in

def test_would_block_wording_follows_the_check(env, monkeypatch):
    monkeypatch.setattr(doctor, "blocking_checks", lambda ws, **kw: [
        {"check": "Google Ads Sheet ID set", "ok": False, "detail": "missing", "skips": ["google_ads"]},
        {"check": "seal current", "ok": False, "detail": "stale"}])
    _schedule(env)
    ws = _ws()
    _healthy(ws, NOW)
    when = schedule.next_slot(ws, NOW).astimezone(schedule.ZoneInfo(FX["timezone"])).strftime("%a %Y-%m-%d %H:%M")
    found = {f["source"]: f for f in watchdog.scan(NOW) if f["condition"] == "would_block"}
    assert found["Google Ads Sheet ID set"]["detail"].startswith(f"would skip google_ads in the {when} weekly run")
    assert found["seal current"]["detail"].startswith(f"would block the {when} weekly run")


def test_no_sign_in_not_run_when_no_source_signs_in(env):
    from tests.conftest import edit_config

    def api_only(c):
        for acct in c["accounts"].values():
            if acct.get("adapter", "browser") != "api":
                acct["enabled"] = False
    edit_config(env["root"], "fx", api_only)
    _schedule(env)
    ws = _ws()
    eve = schedule.next_slot(ws, NOW) - dt.timedelta(hours=12)
    assert not [f for f in watchdog.scan(eve) if f["condition"] == "sign_in_not_run"]


def test_send_now_names_each_failing_source_with_its_class_and_fix(env):
    ws = _ws()
    out = _outcome(ws, "failed", started=NOW, write=False,
                   sources={"ga4": "login_expired", "search_console": "login_expired", "open_seo": "budget_exceeded"})
    box = Outbox()
    assert watchdog.send_now(ws, out, sender=box, now=NOW) is None
    body = _alerts(box)[0].get_content()
    assert "ga4: login_expired" in body and "search_console: login_expired" in body
    assert "open_seo: budget_exceeded" in body and f"Sign in to Google as {FX['identity']['email']}" in body


def _summary():
    """The daily summaries the watchdog recorded on disk, oldest first. They are never emailed."""
    folder = watchdog._state_path().parent / "daily-summaries"
    return [f.read_text(encoding="utf-8") for f in sorted(folder.glob("*.txt"))]


def test_cuj6_one_expired_login_is_one_alert_and_never_cleared_while_open(env):
    """Sun sign-in alert, Mon job failed and sent, Mon 09:00 pass, Tue 09:00 pass: no cleared line, no new alert."""
    ws = _ws()
    tz = schedule.ZoneInfo(FX["timezone"])
    sun, mon, tue = (dt.datetime(2026, 11, d, tzinfo=tz) for d in (8, 9, 10))
    sources = ("search_console", "ga4", "google_ads")
    # Sunday: the day-before sign-in finds the login expired; the 09:00 pass alerts
    _record(ws, "sign_in", "auth_failed", started=sun + dt.timedelta(hours=6), cls="login_expired")
    box = Outbox()
    watchdog.run(sun + dt.timedelta(hours=9), sender=box)
    assert len(_alerts(box)) == 1
    # Monday 06:00: the job signs in again, blocks the identity's sources, fails and alerts at once
    job_at = mon + dt.timedelta(hours=6)
    out = _outcome(ws, "failed", started=job_at, write=False, sources={s: "login_expired" for s in sources})
    _record(ws, "sign_in", "auth_failed", started=job_at, cls="login_expired", job=out["job_id"])
    for s in sources:
        _record(ws, s, "auth_failed", started=job_at, cls="login_expired", job=out["job_id"])
    box.clear()
    assert watchdog.send_now(ws, out, sender=box, now=job_at + dt.timedelta(minutes=5)) is None
    outcome.write(ws.path("data", "outcomes"), out)
    assert len(_alerts(box)) == 1
    firsts = dict(watchdog.load_state()["keys"])
    # Monday 09:00: nothing new to email, nothing cleared
    box.clear()
    watchdog.run(mon + dt.timedelta(hours=9), sender=box)
    assert _alerts(box) == [] and not any("cleared" in t for t in _summary())
    # Tuesday 09:00: still open; nothing is cleared and nothing is alerted as new
    box.clear()
    watchdog.run(tue + dt.timedelta(hours=9), sender=box)
    assert not any("cleared" in t for t in _summary())
    keys = watchdog.load_state()["keys"]
    for k in firsts:
        assert keys[k]["first"] == firsts[k]["first"], k  # the same open alert, never a new one
    assert all(_ts_before(v["first"], tue) for v in keys.values())


def _ts_before(value, when):
    return watchdog._ts(value) < when


# ------------------------------------------------------------------ test-job alerts keep their own keys (review item 7)

def test_a_test_job_s_findings_never_share_a_key_with_production(env):
    ws = _ws()
    test = _outcome(ws, "failed", started=NOW, kind="test", write=False, scheduled_for=NOW - dt.timedelta(hours=2),
                    shared=True)
    prod = _outcome(ws, "failed", started=NOW, write=False, scheduled_for=NOW - dt.timedelta(hours=2), shared=True)
    test_keys = {watchdog.key(f) for f in watchdog.outcome_findings(ws, test)}
    prod_keys = {watchdog.key(f) for f in watchdog.outcome_findings(ws, prod)}
    assert test_keys and prod_keys and not test_keys & prod_keys
    assert {f["condition"] for f in watchdog.outcome_findings(ws, test)} == {"test_failed", "test_late",
                                                                            "test_shared_identity"}
    assert [f["alert"] for f in watchdog.outcome_findings(ws, test) if f["condition"] != "test_failed"] == [False, False]


def test_a_test_job_alert_does_not_suppress_a_later_production_alert(env):
    """The test job alerts at once; the production job's own send fails, so the next pass must still email it."""
    ws = _ws()
    box = Outbox()
    test = _outcome(ws, "failed", started=NOW, kind="test", write=False)
    assert watchdog.send_now(ws, test, sender=box, now=NOW) is None

    def down(msg):
        raise OSError("SMTP down")

    prod = _outcome(ws, "failed", started=NOW + dt.timedelta(hours=1), write=False)
    assert "SMTP down" in watchdog.send_now(ws, prod, sender=down, now=NOW + dt.timedelta(hours=1))
    outcome.write(ws.path("data", "outcomes"), prod)
    box.clear()
    watchdog.run(NOW + dt.timedelta(hours=2), sender=box)
    assert len(_alerts(box)) == 1 and prod["job_id"] in _alerts(box)[0].get_content()


def test_a_test_job_alert_carries_its_per_source_lines(env):
    ws = _ws()
    box = Outbox()
    test = _outcome(ws, "failed", started=NOW, kind="test", write=False, sources={"ga4": "login_expired"})
    watchdog.send_now(ws, test, sender=box, now=NOW)
    assert "ga4: login_expired." in _alerts(box)[0].get_content()


# ------------------------------------------------------------------ what failed and where

def _with_checks(ws, rec, checks):
    rec["checks"] = checks
    record.write(ws.path("data", "runs", rec["run_id"]), rec)


def test_a_partial_alert_names_each_failed_source_its_class_and_where(env):
    ws = _ws()
    out = _outcome(ws, "partial", started=NOW - dt.timedelta(hours=3))
    _record(ws, "gsc", "ok", started=NOW - dt.timedelta(hours=3), job=out["job_id"])
    ga4 = _record(ws, "ga4", "error", started=NOW - dt.timedelta(hours=3), job=out["job_id"], cls="agent_error")
    _with_checks(ws, ga4, [{"table": "traffic", "status": "ok", "detail": "2 table(s)", "usage": None},
                           {"table": "landing_pages", "status": "error", "detail": "no download\nappeared",
                            "usage": None}])
    [f] = [f for f in watchdog.scan(NOW) if f["condition"] == "partial"]
    [x] = f["failures"]
    assert (x["source"], x["class"], x["said"]) == ("ga4", "agent_error", "no download appeared")
    assert x["step"] == "exporting the report table landing_pages"
    body = watchdog.compose_alert({"from": "a@x", "to": "a@x"}, [f]).get_content()
    assert "1. Google Analytics (GA4): agent_error" in body
    assert "   Where it failed: exporting the report table landing_pages" in body
    assert "   What happened:   no download appeared" in body
    assert "   Who fixes it:    mseo" in body and "gsc" not in body


def test_a_failed_source_without_checks_falls_back_to_its_error(env):
    ws = _ws()
    out = _outcome(ws, "partial", started=NOW - dt.timedelta(hours=3))
    _record(ws, "business_profile", "error", started=NOW - dt.timedelta(hours=3), job=out["job_id"],
            cls="agent_error")
    [f] = [f for f in watchdog.scan(NOW) if f["condition"] == "partial"]
    [x] = f["failures"]
    assert (x["source"], x["class"], x["said"]) == ("business_profile", "agent_error", "for the test")
    assert x["step"] == "the pull (the agent driving Chrome)"


def test_records_of_another_job_are_not_named(env):
    ws = _ws()
    _record(ws, "ga4", "error", started=NOW - dt.timedelta(days=2), job="20261108T000000Z-weekly-0000")
    _outcome(ws, "partial", started=NOW - dt.timedelta(hours=3))
    [f] = [f for f in watchdog.scan(NOW) if f["condition"] == "partial"]
    assert f.get("failures", []) == []


def test_an_ok_source_with_a_failed_extra_table_is_named(env):
    ws = _ws()
    out = _outcome(ws, "partial", started=NOW - dt.timedelta(hours=3))
    ga4 = _record(ws, "ga4", "ok", started=NOW - dt.timedelta(hours=3), job=out["job_id"])
    _with_checks(ws, ga4, [{"table": "traffic", "status": "empty", "detail": None, "usage": None},
                           {"table": "events", "status": "layout_changed", "detail": "no Event name column",
                            "usage": None}])
    [f] = [f for f in watchdog.scan(NOW) if f["condition"] == "partial"]
    [x] = f["failures"]
    assert (x["class"], x["said"]) == ("layout_changed", "no Event name column")
    assert x["step"] == "exporting the report table events (the main pull itself worked)"


def test_checks_without_a_table_are_not_steps(env):
    ws = _ws()
    out = _outcome(ws, "partial", started=NOW - dt.timedelta(hours=3))
    ident = _record(ws, "ga4", "ok", started=NOW - dt.timedelta(hours=3), job=out["job_id"])
    _with_checks(ws, ident, [{"kind": "site", "detail": "ok: only the site"}])
    [f] = [f for f in watchdog.scan(NOW) if f["condition"] == "partial"]
    assert f.get("failures", []) == []


def test_one_sign_in_failure_is_named_once_and_the_footer_gives_the_command(env):
    ws = _ws()
    out = _outcome(ws, "failed", started=NOW - dt.timedelta(hours=3))
    for source in ("business_profile", "sign_in"):
        rec = _record(ws, source, "unverified_account", started=NOW - dt.timedelta(hours=3), job=out["job_id"],
                      cls="identity_unconfirmed")
        rec["error"] = "sign-in check: the agent saved no snapshot-account.txt"
        record.write(ws.path("data", "runs", rec["run_id"]), rec)
    [f] = [f for f in watchdog.scan(NOW) if f["condition"] == "failed"]
    [x] = f["failures"]
    assert x["source"] == "business_profile" and x["said"] == "the agent saved no snapshot-account.txt"
    body = watchdog.compose_alert({"from": "a@x", "to": "a@x"}, [f]).get_content()
    assert f"Full details: mseo runs show --workspace fx --job {out['job_id']}" in body


def test_a_monthly_outcome_for_a_month_before_the_start_is_not_reported(env):
    ws = _ws()
    weeks = ws.path("data", "weeks")
    weeks.mkdir(parents=True)
    (weeks / "2026-W44.json").write_text("{}")  # the first week ever pulled: October began in W40
    _outcome(ws, "partial", started=NOW - dt.timedelta(hours=1), kind="monthly", month="2026-10", todo=4)
    assert not {"monthly_partial", "monthly_draft"} & _conds_only(watchdog.scan(NOW))


def test_a_source_first_pulled_within_the_stale_window_is_not_stale_yet(env):
    """A newly added source (its first record is younger than the stale window) has not had a full cycle yet."""
    _schedule(env)
    ws = _ws()
    slot = schedule.last_slot(ws, NOW)
    _outcome(ws, "ok", started=slot + dt.timedelta(minutes=2), scheduled_for=slot)
    for s in watchdog.scheduled_sources(ws):
        if s == "ai_visibility":
            _record(ws, s, "empty", started=NOW - dt.timedelta(days=2))
        else:
            _record(ws, s, "ok", started=slot + dt.timedelta(minutes=5))
    assert ("stale", "ai_visibility") not in _conds(watchdog.scan(NOW))
    fresh = dt.timedelta(days=sources.REGISTRY["ai_visibility"].fresh_days)
    assert ("stale", "ai_visibility") in _conds(watchdog.scan(NOW + fresh))


def test_a_monthly_partial_whose_gaps_have_since_filled_is_not_reported(env, monkeypatch):
    """Weeks that arrived after the draft (a backfill) resolve the partial once the report is rebuilt without notes."""
    from mseo.runner import monthly
    ws = _ws()
    path = ws.path("data", "reports", "2026-10.md")
    path.parent.mkdir(parents=True)
    path.write_text("# October\nA complete month.\n")
    _outcome(ws, "partial", started=NOW - dt.timedelta(hours=1), kind="monthly", month="2026-10", todo=0)
    monkeypatch.setattr(monthly, "gaps", lambda ws, weeks: ["no week file for 2026-W40"])
    assert "monthly_partial" in _conds_only(watchdog.scan(NOW))
    monkeypatch.setattr(monthly, "gaps", lambda ws, weeks: [])
    assert "monthly_partial" not in _conds_only(watchdog.scan(NOW))
    path.write_text("# October\nTODO: one sentence\n")
    assert "monthly_partial" in _conds_only(watchdog.scan(NOW))


# ------------------------------------------------------------------ audit 2026-11-22 M7: exit code and age

def test_a_pass_that_found_and_reported_a_problem_exits_0(env, monkeypatch, capsys):
    """Non-zero is for "the watchdog itself failed": launchd and any monitor read the exit code that way."""
    _outcome(_ws(), "failed", started=NOW - dt.timedelta(hours=3))
    box = Outbox()
    monkeypatch.setattr(watchdog, "smtp_sender", lambda **kw: box)
    monkeypatch.setenv("MSEO_NOW", NOW.isoformat())
    assert cli.main(["watchdog"], keychain=FakeKeychain()) == 0
    assert _alerts(box) and "failed" in capsys.readouterr().out


def test_a_pass_that_cannot_send_still_exits_3(env, monkeypatch):
    _outcome(_ws(), "failed", started=NOW - dt.timedelta(hours=3))

    def broken(msg):
        raise OSError("smtp down")

    monkeypatch.setattr(watchdog, "smtp_sender", lambda **kw: broken)
    monkeypatch.setenv("MSEO_NOW", NOW.isoformat())
    assert cli.main(["watchdog"], keychain=FakeKeychain()) == 3


def test_the_summary_says_how_long_each_finding_has_been_open(env):
    ws = _ws()
    _outcome(ws, "failed", started=NOW - dt.timedelta(hours=3))
    watchdog.run(NOW, sender=Outbox())
    box = Outbox()
    watchdog.run(NOW + dt.timedelta(days=6), sender=box)
    summary = _summary()[-1]
    assert "open 6 days" in summary and f"since {NOW.date().isoformat()}" in summary


def test_a_finding_from_today_has_no_age_line(env):
    _outcome(_ws(), "failed", started=NOW - dt.timedelta(hours=3))
    tz = watchdog.operator_tz()
    morning = dt.datetime.combine(NOW.astimezone(tz).date() + dt.timedelta(days=1), dt.time(9, 0), tzinfo=tz)
    box = Outbox()
    watchdog.run(morning, sender=box)
    summary = _summary()[-1]
    assert "open 0 days" not in summary and "How long" not in summary


# ------------------------------------------------------------------ audit 2026-11-22 L4: the mail server is config

class FakeSmtp:
    """Stands in for smtplib.SMTP_SSL (implicit TLS) and smtplib.SMTP (plain, then STARTTLS). `made` lists each
    connection as (class used, host, port) and `steps` what was called on it, in order."""
    made, steps = [], []
    kind = "implicit"

    def __init__(self, host, port, timeout=None, context=None):
        FakeSmtp.made.append((self.kind, host, port))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self, context=None):
        FakeSmtp.steps.append("starttls")

    def login(self, user, password):
        FakeSmtp.steps.append("login")

    def send_message(self, msg):
        FakeSmtp.steps.append("send")


class FakePlainSmtp(FakeSmtp):
    kind = "starttls"


def _send(monkeypatch, cfg_text):
    import os

    FakeSmtp.made.clear()
    FakeSmtp.steps.clear()
    monkeypatch.setattr(watchdog.smtplib, "SMTP_SSL", FakeSmtp)
    monkeypatch.setattr(watchdog.smtplib, "SMTP", FakePlainSmtp)
    with open(os.environ["MSEO_ALERTS_CONFIG"], "w") as fh:
        fh.write(f'to = "{TO}"\nfrom = "{FROM}"\n{cfg_text}')
    kc = FakeKeychain({(watchdog.KEYCHAIN_SERVICE, FROM): {"app_password": "not-a-real-password"}})
    watchdog.smtp_sender(keychain=kc)(watchdog.compose_alert(watchdog.load_config(), []))
    return FakeSmtp.made


def test_the_mail_server_defaults_to_the_one_it_always_used(env, monkeypatch):
    assert _send(monkeypatch, "") == [("implicit", "smtp.gmail.com", 465)]
    assert FakeSmtp.steps == ["login", "send"]


def test_alerts_toml_can_name_another_mail_server(env, monkeypatch):
    made = _send(monkeypatch, 'smtp_host = " smtp.example.test "\nsmtp_port = 465\n')
    assert made == [("implicit", "smtp.example.test", 465)]  # the host is used without the stray spaces


def test_port_587_sends_with_starttls_before_the_login(env, monkeypatch):
    """Review of L4: 587 is the submission port, which speaks plain SMTP until STARTTLS; implicit TLS fails there."""
    assert _send(monkeypatch, 'smtp_host = "smtp.example.test"\nsmtp_port = 587\n') == [("starttls", "smtp.example.test", 587)]
    assert FakeSmtp.steps == ["starttls", "login", "send"]


def test_another_port_must_say_which_kind_of_tls_it_speaks(env, monkeypatch):
    with pytest.raises(watchdog.AlertsNotConfigured, match="smtp_starttls"):
        _send(monkeypatch, "smtp_port = 2525\n")
    assert _send(monkeypatch, "smtp_port = 2525\nsmtp_starttls = true\n") == [("starttls", "smtp.gmail.com", 2525)]
    assert _send(monkeypatch, "smtp_port = 2465\nsmtp_starttls = false\n") == [("implicit", "smtp.gmail.com", 2465)]


@pytest.mark.parametrize("bad", ['smtp_port = "465"', "smtp_port = 0", "smtp_port = 70000", 'smtp_host = ""', "smtp_host = 5",
                                 'smtp_starttls = "yes"'])
def test_a_bad_mail_server_setting_is_refused_when_the_config_loads(env, monkeypatch, bad):
    with pytest.raises(watchdog.AlertsNotConfigured, match="smtp_"):
        _send(monkeypatch, bad + "\n")


def test_doctor_reports_a_mail_port_that_cannot_work(env, monkeypatch):
    import os

    from mseo import doctor as doctor_mod

    with open(os.environ["MSEO_ALERTS_CONFIG"], "w") as fh:
        fh.write(f'to = "{TO}"\nfrom = "{FROM}"\nsmtp_port = 2525\n')
    item = doctor_mod.heartbeat_item()
    assert not item["ok"] and "smtp_starttls" in item["detail"]


# ------------------------------------------------------------------ audit 2026-11-22 L6: launchd logs are rotated

def _logs(env):
    folder = env["state"] / "logs"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def test_a_log_over_the_cap_is_rotated_once_and_small_ones_are_left(env, monkeypatch):
    monkeypatch.setattr(watchdog, "LOG_MAX_BYTES", 100)
    logs = _logs(env)
    (logs / "fx.weekly.out.log").write_text("x" * 500)
    (logs / "fx.weekly.out.log.1").write_text("older generation")
    (logs / "watchdog.out.log").write_text("short")
    (logs / "notes.sh").write_text("y" * 500)  # not a log: never touched
    assert watchdog.rotate_logs() == ["fx.weekly.out.log"]
    assert (logs / "fx.weekly.out.log.1").read_text() == "x" * 500 and not (logs / "fx.weekly.out.log").exists()
    assert (logs / "watchdog.out.log").read_text() == "short" and (logs / "notes.sh").exists()
    assert watchdog.rotate_logs() == []


def test_a_pass_rotates_and_says_so_and_a_dry_run_does_not(env, monkeypatch, capsys):
    monkeypatch.setattr(watchdog, "LOG_MAX_BYTES", 100)
    logs = _logs(env)
    (logs / "fx.weekly.err.log").write_text("x" * 500)
    assert "rotated" not in watchdog.run(NOW, sender=None, dry_run=True)
    assert (logs / "fx.weekly.err.log").exists()
    result = watchdog.run(NOW, sender=Outbox())
    assert result["rotated"] == ["fx.weekly.err.log"] and (logs / "fx.weekly.err.log.1").exists()


def test_rotation_never_follows_a_link_or_stops_the_pass(env, monkeypatch):
    monkeypatch.setattr(watchdog, "LOG_MAX_BYTES", 100)
    logs = _logs(env)
    target = env["state"] / "elsewhere.txt"
    target.write_text("z" * 500)
    (logs / "linked.out.log").symlink_to(target)
    assert watchdog.rotate_logs() == [] and target.read_text() == "z" * 500 and (logs / "linked.out.log").is_symlink()
    assert watchdog.rotate_logs(env["state"] / "no-such-folder") == []


# ------------------------------------------------------------------ review: a finding's age is counted in operator days

def test_age_is_counted_in_the_operator_s_days_not_utc(env):
    """01:00Z is the previous evening on Central time: by the operator's next morning it has been open a day."""
    from zoneinfo import ZoneInfo

    central = ZoneInfo("America/Chicago")
    f = {"workspace": "fx", "condition": "failed", "source": None, "detail": "x", "alert": True}
    opened = {watchdog.key(f): {"first": "2026-11-10T01:00:00+00:00", "last_sent": "2026-11-10T01:00:00+00:00"}}
    day = dt.date(2026, 11, 10)  # the operator's date when the 09:00 summary goes out
    body = watchdog.compose_summary({"to": TO, "from": FROM}, [f], [], day, opened=opened, tz=central).get_content()
    assert "open 1 day, since 2026-11-09" in body
    assert watchdog._ages([f], opened, day, dt.timezone.utc) == []  # the same instant is "today" for a UTC operator


def test_a_failed_sign_in_for_an_identity_the_workspace_no_longer_uses_does_not_alert(env, root):
    ws = _ws()
    old = "retired@agency.example"
    _record(ws, "sign_in", "auth_failed", started=NOW - dt.timedelta(hours=3), cls="browser_not_connected",
            identity=old)
    assert not [f for f in watchdog.scan(NOW) if f["source"] == f"sign_in:{old}"]
    edit_config(root, "fx", lambda c: c["accounts"]["business_profile"].update(identity_override={
        "email": old, "chrome_profile": "mseo-fx-override", "allow_shared": True, "temporary": True,
        "until": "grant lands"}))  # the same identity back in use: its failure alerts again
    assert ("browser_not_connected", f"sign_in:{old}") in _conds(watchdog.scan(NOW))


# ------------------------------------------------------------------ api-first item 15: freshness, job_detail

def test_the_watchdog_has_no_global_stale_window():
    assert not hasattr(watchdog, "STALE_AFTER")  # each source's registry fresh_days decides


def test_staleness_uses_each_sources_registry_fresh_days(env, monkeypatch):
    """A source is stale when its newest ok record ends before today - its own fresh_days."""
    import dataclasses

    _schedule(env)
    ws = _ws()
    slot = schedule.last_slot(ws, NOW)
    _outcome(ws, "ok", started=slot + dt.timedelta(minutes=2), scheduled_for=slot)
    for s in watchdog.scheduled_sources(ws):
        # an older first record, so no source counts as new; then an ok record ending 5 days ago
        _record(ws, s, "ok", started=NOW - dt.timedelta(days=40), end=(NOW - dt.timedelta(days=40)).date())
        _record(ws, s, "ok", started=slot + dt.timedelta(minutes=5), end=(NOW - dt.timedelta(days=5)).date())
    assert not any(c == "stale" for c, _ in _conds(watchdog.scan(NOW)))  # 5 days is fresh by 8
    monkeypatch.setitem(sources.REGISTRY, "ga4", dataclasses.replace(sources.REGISTRY["ga4"], fresh_days=3))
    stale = {s for c, s in _conds(watchdog.scan(NOW)) if c == "stale"}
    assert stale == {"ga4"}  # only the source whose window is 3 days


def test_a_job_level_alert_line_names_the_job_detail_source(env):
    ws = _ws()
    out = _outcome(ws, "refused", started=NOW - dt.timedelta(minutes=5), write=False,
                   sources={classes.JOB_KEY: "precheck_failed"},
                   job_detail={"source": "ga4", "detail": "the token did not refresh"})
    box = Outbox()
    assert watchdog.send_now(ws, out, sender=box, now=NOW) is None
    body = _alerts(box)[0].get_content()
    assert "job: precheck_failed. The ga4 API check failed: the token did not refresh." in body


def test_a_job_level_line_without_job_detail_still_reads(env):
    ws = _ws()
    out = _outcome(ws, "refused", started=NOW - dt.timedelta(minutes=5), write=False,
                   sources={classes.JOB_KEY: "seal_blocked"})
    box = Outbox()
    watchdog.send_now(ws, out, sender=box, now=NOW)
    assert "job: seal_blocked." in _alerts(box)[0].get_content()


# ------------------------------------------------------------------ review 2026-11-26: job_detail values, fallbacks

def test_a_stale_required_alert_names_the_newest_data(env):
    """Review Medium 9: the watchdog passes job_detail's newest and relogin to fix_text; both are optional."""
    ws = _ws()
    out = _outcome(ws, "refused", started=NOW - dt.timedelta(minutes=5), write=False,
                   sources={classes.JOB_KEY: "stale_required"}, job_detail={"source": "ga4", "detail": "x"})
    out["job_detail"]["newest"] = "2026-10-20"
    box = Outbox()
    watchdog.send_now(ws, out, sender=box, now=NOW)
    assert "Required source ga4 has no fresh data (newest 2026-10-20)" in _alerts(box)[0].get_content()


def test_a_precheck_alert_names_the_re_auth_command(env):
    ws = _ws()
    out = _outcome(ws, "refused", started=NOW - dt.timedelta(minutes=5), write=False,
                   sources={classes.JOB_KEY: "precheck_failed"}, job_detail={"source": "ga4", "detail": "revoked"})
    out["job_detail"]["relogin"] = "mseo auth google --workspace fx"
    box = Outbox()
    watchdog.send_now(ws, out, sender=box, now=NOW)
    body = _alerts(box)[0].get_content()
    assert "The ga4 API check failed: revoked. Run `mseo auth google --workspace fx`." in body
    assert "mseo auth status" not in body


def test_a_fallback_line_names_the_reason_from_the_job_s_record(env):
    ws = _ws()
    job = outcome.new_job_id(now=NOW - dt.timedelta(minutes=5))
    _record(ws, "ga4", "ok", started=NOW - dt.timedelta(minutes=4), job=job)
    rec_dir = next(ws.path("data", "runs").iterdir())
    rec = json.loads((rec_dir / "record.json").read_text())
    rec.update(failure_class="fallback_used", fallback_reason="quota")
    (rec_dir / "record.json").write_text(json.dumps(rec))
    out = {"job_id": job, "sources": {"ga4": "fallback_used"}}
    assert watchdog._source_lines(ws, out) == [
        "ga4: fallback_used. ga4 was pulled through the browser (quota). Fix the API cause named in the run record."]


@pytest.mark.parametrize("source", ["google_ads", "business_profile", "ga4", "search_console"])
def test_the_alert_names_each_source_s_own_re_auth_command(env, source):
    """Validation 2026-11-26 N1: the Ads and Business Profile re-auth commands (hyphenated, with FILE and ID
    placeholders) reach the fix text, not the `mseo auth status` default."""
    from mseo.runner import weekly

    ws = _ws()
    want = weekly.relogin_command(ws, source)
    text = watchdog.job_fix_text(ws, "precheck_failed", {"source": source, "detail": "revoked", "relogin": want})
    assert f"Run `{want}`." in text and "mseo auth status" not in text


# ------------------------------------------------------------------ pentest 2026-11-26 F2: a FIFO never hangs the scan

class _Hung(BaseException):
    """Raised by the alarm: a BaseException, so the scan's own `except Exception` cannot swallow a hang."""


@pytest.fixture
def deadline():
    import signal

    def fire(signum, frame):
        raise _Hung("the read blocked")

    old = signal.signal(signal.SIGALRM, fire)
    signal.alarm(5)
    yield
    signal.alarm(0)
    signal.signal(signal.SIGALRM, old)


def _fifo(path):
    import os

    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    os.mkfifo(path)


FIFO_PATHS = {
    "outcome": lambda ws: ws.path("data", "outcomes", "20261109T120000Z-weekly-aaaa.json"),
    "record": lambda ws: ws.path("data", "runs", "20261109T120000Z-ga4-aaaa", "record.json"),
}


@pytest.mark.parametrize("where", sorted(FIFO_PATHS))
def test_a_fifo_the_scan_reads_is_an_unreadable_finding_and_the_other_workspace_is_still_scanned(env, deadline, where):
    fx, fy = _ws("fx"), _ws("fy")
    _outcome(fy, "failed", started=NOW - dt.timedelta(hours=2))
    _fifo(FIFO_PATHS[where](fx))
    found = watchdog.scan(NOW)
    assert ("unreadable", None) in _conds(found, "fx")
    (bad,) = [f for f in found if f["workspace"] == "fx" and f["condition"] == "unreadable"]
    assert "not a regular file" in bad["detail"] and bad["alert"]
    assert ("failed", None) in _conds(found, "fy")


def test_a_symlinked_outcome_is_refused_like_a_fifo(env, deadline):
    fx = _ws("fx")
    real = _outcome(_ws("fy"), "ok", started=NOW - dt.timedelta(hours=2))
    link = fx.path("data", "outcomes", f"{real['job_id']}.json")
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(_ws("fy").path("data", "outcomes", f"{real['job_id']}.json"))
    assert ("unreadable", None) in _conds(watchdog.scan(NOW), "fx")


def test_fifos_at_every_summary_path_never_hang_the_summary(env, deadline):
    ws = _ws()
    week = watchdog.last_complete_week(NOW.date())
    for name in (f"{week}.json", f"{week}.shadow.json", f"{week}.ads-audit.json"):
        _fifo(ws.path("data", "weeks", name))
    _fifo(ws.path("data", "batches", "20261109T120000Z-fx-ab12.json"))
    _fifo(ws.path("drafts", "x.md.check.json"))
    _fifo(ws.path("data", "audits", "2026-11-09-site.json"))
    _fifo(ws.file("content_log"))
    assert isinstance(watchdog.workspace_sections(ws, NOW.date()), list)


def test_fifos_never_hang_the_week_or_the_month_report(env, deadline):
    from mseo import report, week_report

    ws = _ws()
    week = "2026-W45"
    for name in (f"{week}.json", "2026-W44.json", f"{week}.shadow.json", f"{week}.tracking.json",
                 f"{week}.ads-audit.json", f"{week}.topics.json"):
        _fifo(ws.path("data", "weeks", name))
    _fifo(ws.path("data", "batches", "20261109T120000Z-fx-ab12.json"))
    _fifo(ws.file("content_log"))
    with pytest.raises(Exception, match="not a regular file"):
        week_report.report(ws, week)
    with pytest.raises(report.ReportError):
        report.build(ws, "2026-11")  # every week file of the month is a FIFO: no week to build from


# ------------------------------------------------------------------ pentest 2026-11-26 F5: a file from the future

def test_a_future_dated_ok_outcome_never_hides_a_real_failure(env):
    ws = _ws()
    _outcome(ws, "failed", started=NOW - dt.timedelta(hours=3))
    _outcome(ws, "ok", started=dt.datetime(2099, 1, 1, tzinfo=dt.timezone.utc))
    conds = _conds(watchdog.scan(NOW))
    assert ("failed", None) in conds and ("future_dated", None) in conds


def test_a_future_dated_ok_record_never_hides_a_failed_one_or_a_stale_source(env):
    ws = _ws()
    _schedule(env)
    slot = _healthy(ws, NOW)
    _record(ws, "ga4", "error", started=slot + dt.timedelta(minutes=30), cls="api_auth_failed")
    _record(ws, "ga4", "ok", started=dt.datetime(2099, 1, 1, tzinfo=dt.timezone.utc), end=dt.date(2098, 12, 31))
    found = watchdog.scan(NOW)
    conds = _conds(found)
    assert ("api_auth_failed", "ga4") in conds and ("future_dated", "ga4") in conds
    (f,) = [f for f in found if f["condition"] == "future_dated"]
    assert f["alert"] and "2099" in f["detail"]


def test_a_small_clock_skew_is_not_the_future(env):
    ws = _ws()
    _outcome(ws, "ok", started=NOW + dt.timedelta(minutes=30))
    assert ("future_dated", None) not in _conds(watchdog.scan(NOW))
