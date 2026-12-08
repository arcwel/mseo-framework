"""Pentest 2026-11-26 re-test N1: the operator-side reads of agent-writable workspace files (the weekly after-steps,
the content tools, publish, WordPress, aivis, shadow, the Ads change records) go through fsutil.read_regular, so a
FIFO an agent plants there is refused at once instead of wedging the job. Each call runs under a 3-second alarm that
raises a BaseException, so no `except Exception` in the code under test can hide a hang."""

import datetime as dt
import os

import pytest

from mseo import aivis, loop, publish, shadow, site, workspace
from mseo.adapters import ga4, search_console
from mseo.ads import mutate, tables
from mseo.capture import account
from mseo.cms import wordpress
from mseo.content import check, claims, dupes, log as log_mod, md, new, recipes, topics, variation
from tests.fakes import FakeKeychain
from tests.test_safe_reads import Hung, no_hang

BATCH_ID = "20261109T120000Z-fx-ab12"


def _fifo(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    os.mkfifo(path)


@pytest.fixture
def ws(root):
    return workspace.open("fx", keychain=FakeKeychain())


# ------------------------------------------------------------------ the three reproduced paths


def test_measure_batches_skips_a_fifo_batch(ws):
    _fifo(ws.path("data", "batches", f"{BATCH_ID}.json"))
    with no_hang():
        assert loop.measure_batches(ws, "2026-W45") == []


def test_site_audit_newest_posts_refuses_a_fifo_wp_posts(ws):
    _fifo(ws.file("wp_posts"))
    with no_hang():
        assert site.newest_posts(ws, "https://example.test") == []


def test_measure_refuses_a_fifo_content_log(ws):
    _fifo(ws.file("content_log"))
    with no_hang(), pytest.raises(ValueError, match="not a regular file"):
        loop.measure(ws, "2026-W45")


# ------------------------------------------------------------------ one representative path per other module


def _prompt(fn):
    """Run `fn` under the alarm; a return or an ordinary exception is fine, a hang is not."""
    with no_hang():
        try:
            return fn()
        except Hung:
            raise
        except Exception as exc:  # noqa: BLE001 - any prompt refusal passes; the hang is what is tested
            return exc


CASES = {
    # name: (path to plant, call)
    "content.check._log_entry": (lambda w: w.file("content_log"), lambda w: check._log_entry(w, "a")),
    "content.check.Draft.load": (lambda w: w.path("drafts", "x.md"),
                                 lambda w: check.Draft.load(w, w.path("drafts", "x.md"), "article")),
    "content.dupes.run": (lambda w: w.file("content_log"),
                          lambda w: dupes.run(w, "article", "text", dt.date(2026, 11, 10))),
    "content.variation.load_facts": (lambda w: w.file("facts"), lambda w: variation.load_facts(w)),
    "content.topics.covered_titles": (lambda w: w.file("wp_posts"),
                                      lambda w: topics.covered_titles(w, dt.date(2026, 11, 10))),
    "content.new.newest_post_link": (lambda w: w.file("wp_posts"), lambda w: new.newest_post_link(w)),
    "content.md.author_of": (lambda w: w.file("facts"), lambda w: md.author_of(w)),
    "content.log._upsert_entry": (lambda w: w.file("content_log"),
                                  lambda w: log_mod._upsert_entry(w, "gbp", {"headline": "x"})),
    "content.recipes.read_log": (lambda w: w.file("content_log"), lambda w: recipes.read_log(w.file("content_log"))),
    "content.claims.load_facts": (lambda w: w.file("facts"), lambda w: claims.load_facts(w.file("facts"))),
    "publish.find_entry": (lambda w: w.file("content_log"), lambda w: publish.find_entry(w, "article", "", "a")),
    "cms.wordpress._log_entry": (lambda w: w.file("content_log"), lambda w: wordpress._log_entry(w, "a")),
    "aivis.generated_prompts": (lambda w: w.file("wp_posts"), lambda w: aivis.generated_prompts(w)),
    "shadow.accepted": (lambda w: w.path("data", "weeks", "2026-W45.shadow.json"), lambda w: shadow.accepted(w)),
    "ads.mutate.load_change": (lambda w: w.path("data", "changes", f"{BATCH_ID}-1-1.json"),
                               lambda w: mutate.load_change(w, f"{BATCH_ID}-1-1")),
    "ads.tables.read_table": (lambda w: w.path("data", "ads", "campaigns.csv"),
                              lambda w: tables.read_table(w.path("data", "ads", "campaigns.csv"), "campaigns")),
    "adapters.ga4.parse_csv": (lambda w: w.path("inbox", "ga4.csv"), lambda w: ga4.parse_csv(w.path("inbox", "ga4.csv"))),
    "adapters.search_console.parse_zip": (lambda w: w.path("inbox", "sc.zip"),
                                          lambda w: search_console.parse_zip(w.path("inbox", "sc.zip"))),
    "capture.account.read_capture": (lambda w: w.path("inbox", "cap.txt"),
                                     lambda w: account.read_capture(w.path("inbox", "cap.txt"))),
}


@pytest.mark.parametrize("name", sorted(CASES))
def test_a_fifo_is_refused_promptly(ws, name):
    plant, call = CASES[name]
    _fifo(plant(ws))
    _prompt(lambda: call(ws))


def test_load_change_names_the_fifo(ws):
    _fifo(ws.path("data", "changes", f"{BATCH_ID}-1-1.json"))
    with no_hang(), pytest.raises(mutate.MutateError, match="not a regular file"):
        mutate.load_change(ws, f"{BATCH_ID}-1-1")


def test_regular_files_still_read(ws):
    """The same readers on the fixture's real files: nothing a regular file used to give is lost."""
    assert isinstance(variation.load_facts(ws), dict)
    assert isinstance(variation.read_log(ws), dict)
    assert site.newest_posts(ws, "https://example.test") is not None
