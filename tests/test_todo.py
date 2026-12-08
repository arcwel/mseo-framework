"""mseo/todo.py: one to-do per decision in the operator's own list, and the weekly report that links it."""

from __future__ import annotations

import datetime as dt
import json
import subprocess

import pytest

from mseo import report, report_html, todo, week_report, workspace
from tests.fakes import FakeKeychain

B1, B2 = "20261102T000000Z-fx-b1b1", "20261103T000000Z-fx-b2b2"
W = "2026-W44"


class Hub:
    """The to-do program: records each change; `down` makes every call fail, `offline` queues an add."""

    def __init__(self):
        self.calls, self.items, self.down, self.offline = [], {}, False, False

    def __call__(self, argv, **kw):
        assert kw["timeout"] and kw["stdin"] is subprocess.DEVNULL and not kw.get("shell")
        if self.down:
            return subprocess.CompletedProcess(argv, 1, "", "offline")
        if argv[2] == "list":
            assert argv[3:] == ["--status", "all", "--project", "mseo"]
            return subprocess.CompletedProcess(argv, 0, json.dumps([{"id": k, "status": v} for k, v in self.items.items()]), "")
        self.calls.append(argv[2:])
        out = {"id": f"id-{len(self.did('add'))}"} if argv[2] == "add" else {"id": argv[3]}
        self.items[out["id"]] = {"add": "open", "done": "done", "drop": "dropped"}[argv[2]]
        if self.offline:
            out["queued"] = True
        return subprocess.CompletedProcess(argv, 0, json.dumps(out), "")

    def did(self, verb):
        return [c for c in self.calls if c[0] == verb]


@pytest.fixture
def ws(root, monkeypatch):
    """fx, with none of its fixture drafts waiting."""
    monkeypatch.setattr(report, "drafts", lambda log: {"articles": [], "posts": []})
    return workspace.open("fx", keychain=FakeKeychain())


@pytest.fixture
def hub(tmp_path, monkeypatch):
    path = tmp_path / "todo.toml"
    path.write_text('command = "/opt/todo"\nurl = "https://todo.example.com/#{id}"\n')
    monkeypatch.setenv("MSEO_TODO_CONFIG", str(path))
    return Hub()


def _log(ws, text):
    ws.file("content_log").write_text(text if isinstance(text, str) else json.dumps(text))


def _batch(ws, batch_id, *statuses, kind="negative_keyword", schema="mseo.batch/2"):
    folder = ws.path("data", "batches")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{batch_id}.json").write_text(json.dumps({"schema_version": schema, "batch_id": batch_id, "week": W, "items": [
        {"n": n, "type": kind, "status": s, "target": {"text": f"term{n}", "campaign": "A"}, "expected_metric": "x"}
        for n, s in enumerate(statuses, 1)]}))


def _actions(ws):
    return week_report._batch_actions(ws, week_report.week_batches(ws, W), todo.links(ws))


def test_without_settings_nothing_is_filed_and_the_report_keeps_its_commands(ws):
    _batch(ws, B1, "proposed", "proposed")
    hub = Hub()
    assert week_report.sync_todos(ws, runner=hub) is None and hub.calls == []
    assert "mseo actions approve" in _actions(ws)[0]


def test_one_to_do_per_kind_of_change_holds_the_commands_and_the_report_links_it(ws, hub):
    _batch(ws, B1, "proposed", "proposed")
    assert week_report.sync_todos(ws, runner=hub) is None
    [add] = hub.calls
    notes = next(a for a in add if a.startswith("--notes="))
    assert f"mseo actions approve --workspace fx --batch {B1} --items 1,2 --by NAME" in notes
    assert f"mseo actions reject --workspace fx --batch {B1} --items 1,2" in notes
    assert f"mseo actions apply --workspace fx --batch {B1}" in notes
    assert add[-1] == "fx Ads: Block 2 search terms" and "term1" in notes
    [line] = _actions(ws)
    assert line.endswith("; decide from your to-do list: https://todo.example.com/#id-1") and "mseo actions" not in line
    section = "\n".join(week_report.batches_section(ws, W, todo.links(ws)))
    assert "waiting in your to-do list" in section and "mseo actions" not in section
    md = "# Shop: week 2026-W44\n\n" + "\n".join(week_report.actions_section([line], [])) + "\n"
    assert 'href="https://todo.example.com/#id-1"' in report_html.render(md)


def test_a_second_run_files_nothing_twice(ws, hub):
    _batch(ws, B1, "proposed")
    week_report.sync_todos(ws, runner=hub)
    week_report.sync_todos(ws, runner=hub)
    assert len(hub.calls) == 1


def test_an_approved_change_has_a_to_do_until_it_is_applied(ws, hub):
    _batch(ws, B1, "proposed")
    week_report.sync_todos(ws, runner=hub)
    _batch(ws, B1, "approved")
    week_report.sync_todos(ws, runner=hub)
    assert _actions(ws)[0].endswith("approved, apply it from your to-do list: https://todo.example.com/#id-2")
    assert "actions approve" not in " ".join(hub.calls[-1]) and "actions apply" in " ".join(hub.calls[-1])
    _batch(ws, B1, "applied")
    week_report.sync_todos(ws, runner=hub)
    assert hub.calls[-1] == ["done", "id-2"] and todo.links(ws) == {}


def test_a_partly_decided_batch_gets_a_to_do_whose_commands_still_work(ws, hub):
    _batch(ws, B1, "proposed", "proposed", "proposed")
    week_report.sync_todos(ws, runner=hub)
    _batch(ws, B1, "rejected", "proposed", "proposed")
    week_report.sync_todos(ws, runner=hub)
    assert hub.calls[1] == ["drop", "id-1"] and "--items 2,3 " in " ".join(hub.calls[2]) and len(hub.calls) == 3


def test_a_to_do_closed_while_its_decision_waits_is_filed_again(ws, hub):
    _batch(ws, B1, "proposed")
    week_report.sync_todos(ws, runner=hub)
    hub.items["id-1"] = "done"
    week_report.sync_todos(ws, runner=hub)
    assert len(hub.did("add")) == 2 and _actions(ws)[0].endswith("#id-2")


def test_an_offline_list_keeps_the_commands_until_the_to_do_arrives(ws, hub):
    _batch(ws, B1, "proposed")
    hub.offline = True
    assert "offline" in week_report.sync_todos(ws, runner=hub)
    assert "mseo actions approve" in _actions(ws)[0]
    hub.offline = False
    assert week_report.sync_todos(ws, runner=hub) is None
    assert len(hub.calls) == 1 and _actions(ws)[0].endswith("#id-1")


def test_a_changed_decision_prints_its_commands_while_the_list_is_down(ws, hub):
    _batch(ws, B1, "proposed", "proposed")
    week_report.sync_todos(ws, runner=hub)
    _batch(ws, B1, "rejected", "proposed")
    hub.down = True
    assert week_report.sync_todos(ws, runner=hub)
    assert "--items 2 " in _actions(ws)[0] and "#id-1" not in _actions(ws)[0]


def test_a_batch_file_that_cannot_be_read_keeps_its_to_do(ws, hub):
    _batch(ws, B1, "proposed")
    week_report.sync_todos(ws, runner=hub)
    ws.path("data", "batches", f"{B1}.json").write_text("{cut")
    assert week_report.sync_todos(ws, runner=hub) is None and len(hub.calls) == 1


def test_one_run_files_a_limited_number_of_to_dos(ws, hub, monkeypatch):
    monkeypatch.setattr(todo, "MAX_NEW", 1)
    _batch(ws, B1, "proposed")
    _batch(ws, B2, "proposed", kind="budget")
    assert "1 decisions got no to-do" in week_report.sync_todos(ws, runner=hub) and len(hub.calls) == 1
    assert week_report.sync_todos(ws, runner=hub) is None and len(hub.calls) == 2


def test_one_paused_keyword_is_called_that(ws, hub):
    _batch(ws, B1, "proposed", kind="pause_keyword")
    week_report.sync_todos(ws, runner=hub)
    assert hub.calls[0][-1] == "fx Ads: Pause 1 keyword"


def test_a_batch_of_the_old_format_gets_no_to_do(ws, hub):
    _batch(ws, B1, "proposed", schema="mseo.batch/1")
    assert week_report.sync_todos(ws, runner=hub) is None and hub.calls == []


def test_an_empty_content_log_does_not_stop_the_ads_to_dos(root, hub):
    ws = workspace.open("fx", keychain=FakeKeychain())
    _log(ws, {})
    _batch(ws, B1, "proposed")
    assert week_report.sync_todos(ws, runner=hub) is None and len(hub.calls) == 1


def test_a_written_recommendation_is_done_once_it_is_approved(ws, hub):
    _batch(ws, B1, "proposed", kind="ad_schedule")
    week_report.sync_todos(ws, runner=hub)
    assert "by hand" in " ".join(hub.calls[0]) and "actions apply" not in " ".join(hub.calls[0])
    _batch(ws, B1, "approved", kind="ad_schedule")
    week_report.sync_todos(ws, runner=hub)
    assert hub.calls[1:] == [["done", "id-1"]] and _actions(ws)[0].endswith("approved: make this change by hand in Google Ads")


def test_a_to_do_whose_batch_was_replaced_is_dropped_not_done(ws, hub):
    _batch(ws, B1, "proposed")
    week_report.sync_todos(ws, runner=hub)
    _batch(ws, B1, "expired")
    _batch(ws, B2, "proposed")
    week_report.sync_todos(ws, runner=hub)
    assert len(hub.did("add")) == 2 and hub.did("drop") == [["drop", "id-1"]] and hub.did("done") == []


def test_a_list_that_does_not_answer_leaves_the_commands_in_the_report(ws, hub):
    _batch(ws, B1, "proposed")
    hub.down = True
    assert "exited 1" in week_report.sync_todos(ws, runner=hub)
    assert "mseo actions approve" in _actions(ws)[0]


def test_a_to_do_that_could_not_be_closed_is_tried_again(ws, hub):
    _batch(ws, B1, "proposed")
    week_report.sync_todos(ws, runner=hub)
    _batch(ws, B1, "rejected")
    hub.down = True
    assert week_report.sync_todos(ws, runner=hub)
    hub.down = False
    assert week_report.sync_todos(ws, runner=hub) is None and hub.calls[-1] == ["done", "id-1"]


def test_a_test_job_files_nothing_and_links_nothing(ws, hub):
    _batch(ws, B1, "proposed")
    week_report.sync_todos(ws, runner=hub)
    test = ws.with_test("2026-11-15")
    assert week_report.sync_todos(test, runner=hub) is None and len(hub.calls) == 1 and todo.links(test) == {}


@pytest.mark.parametrize("text, why", [
    ('command = "todo"\nurl = "https://t.example/#{id}"', "full path"),
    ('command = "/opt/todo"\nurl = "http://t.example/#{id}"', "https address"),
    ('command = "/opt/todo"\nurl = "https://t.example/"', "https address"),
    ("not toml", "could not be read")])
def test_wrong_settings_are_named_and_the_report_keeps_its_commands(ws, tmp_path, monkeypatch, text, why):
    path = tmp_path / "bad.toml"
    path.write_text(text)
    monkeypatch.setenv("MSEO_TODO_CONFIG", str(path))
    _batch(ws, B1, "proposed")
    hub = Hub()
    assert why in week_report.sync_todos(ws, runner=hub) and hub.calls == []
    assert "mseo actions approve" in _actions(ws)[0]


def test_a_damaged_batch_id_never_reaches_a_to_do(ws, hub):
    _batch(ws, B1, "proposed")
    path = ws.path("data", "batches", f"{B1}.json")
    path.write_text(path.read_text().replace(B1, "x; rm -rf ~"))
    assert week_report.sync_todos(ws, runner=hub) is None and hub.calls == []


def test_a_draft_has_a_to_do_until_it_is_published(root, hub):
    ws = workspace.open("fx", keychain=FakeKeychain())
    log = {"articles": [{"slug": "paint-match", "title": "Paint match", "status": "draft"},
                        {"slug": "dents", "title": "Dents", "status": "draft"}],
           "gbp": [{"headline": "Sale", "date": "2026-11-02", "status": "draft"}]}
    _log(ws, log)
    assert week_report.sync_todos(ws, runner=hub) is None
    assert "mseo content approve drafts/paint-match.md" in " ".join(hub.calls[0])
    links = todo.links(ws)
    lines = week_report._draft_actions(ws, None, links)
    assert [line.rsplit("; ", 1)[1] for line in lines] == [
        f"decide from your to-do list: https://todo.example.com/#id-{n}" for n in (1, 2, 3)]
    section = "\n".join(week_report.content_section(ws, dt.date(2026, 11, 2), links))
    assert "waiting in your to-do list" in section and "mseo content approve" not in section
    _log(ws, "{damaged")
    assert "could not be read" in week_report.sync_todos(ws, runner=hub) and len(hub.calls) == 3
    log["articles"][0]["status"] = log["gbp"][0]["status"] = "published"
    del log["articles"][1]
    _log(ws, log)
    week_report.sync_todos(ws, runner=hub)
    assert hub.did("done") == [["done", "id-1"], ["done", "id-3"]] and hub.did("drop") == [["drop", "id-2"]]
