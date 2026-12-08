"""Security audit of release 1.3.0, coverage pass, findings N2 to N5 (docs/security/2026-12-06-release-1.3.0-coverage.md).

N2  a link planted at <draft>.check.json must not send the check result onto another file of the workspace
N3  the text gates judge the text as published, so a comment or emphasis mark inside a phrase hides nothing
N4  a link written //host/path is a link to another host: not fetched as a site link, not internal, not published
N5  a link planted at the content log's lock file must not create a file where it points

Runs on a fresh copy of fx. The network is never touched: check_url is replaced, today is pinned.
"""

from __future__ import annotations

import pytest

from mseo import cli, fsutil
from mseo.content import check
from mseo.content import md as md_mod
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_FAIL, EXIT_OK
from tests.conftest import FX
from tests.fakes import FakeKeychain
from tests.test_content_check import OK, PHONE, SITE, article, draft, edit, fx, gate, gbp, run_cli  # noqa: F401 - fixture and helpers

SPLITS = {"empty comment": lambda a, b: f"{a}<!---->{b}", "bold marks": lambda a, b: f"{a}**{b}**"}
WRONG_PHONE = PHONE[:-1] + ("9" if PHONE[-1] != "9" else "8")
DENYLISTED = FX["content"]["denylist_claims"][1]
PROBE = "//probe.example:8443/estimate/"


# ---------------------------------------------------------------- N2: the result file is never written through a link

@pytest.mark.parametrize("target", ["../customer.json", "../data/content_log.json", "../RULES.md"])
def test_check_refuses_a_result_file_planted_as_a_link(fx, capsys, target):
    link = article(fx).with_name("good_article.md.check.json")
    link.symlink_to(target)
    aimed_at = link.resolve()
    before = aimed_at.read_bytes()
    assert run_cli(fx) == EXIT_COULD_NOT_RUN
    assert "symbolic link" in capsys.readouterr().err
    assert aimed_at.read_bytes() == before
    assert link.is_symlink()


def test_the_check_publish_runs_refuses_the_planted_link_too(fx):
    customer = fx.root / "customer.json"
    before = customer.read_bytes()
    article(fx).with_name("good_article.md.check.json").symlink_to("../customer.json")
    with pytest.raises(fsutil.UnsafePath):
        check.check_and_write(draft(fx), fx)
    assert customer.read_bytes() == before


def test_a_link_at_the_result_files_temp_name_is_refused(fx):
    customer = fx.root / "customer.json"
    before = customer.read_bytes()
    article(fx).with_name("good_article.md.check.json.tmp").symlink_to("../customer.json")
    assert run_cli(fx) == EXIT_COULD_NOT_RUN
    assert customer.read_bytes() == before


# ---------------------------------------------------------------- N3: the gates read the text as published

def test_clean_drafts_still_pass_every_gate(fx):
    for d in (draft(fx), draft(fx, kind="gbp")):
        gates = check.run(d, fx)
        assert {g.status for g in gates} == {"pass"}, [(g.name, g.detail) for g in gates]


@pytest.mark.parametrize("split", SPLITS)
def test_banned_wording_split_in_the_draft_fails_like_the_whole_phrase(fx, split):
    edit(article(fx), "Request a complimentary estimate", "Request a free " + SPLITS[split]("esti", "mate"))
    g = gate(fx, "wording")
    assert (g.status, g.line) == ("fail", 16)
    assert "free estimate" in g.detail


@pytest.mark.parametrize("marked", ["Request a free [estimate](/estimate/)", "[Request a *free* estimate](/estimate/)"])
def test_banned_wording_split_by_link_or_italic_marks_fails_like_the_whole_phrase(fx, marked):
    edit(article(fx), "[Request a complimentary estimate](/estimate/)", marked)
    g = gate(fx, "wording")
    assert (g.status, g.line) == ("fail", 16)
    assert "free estimate" in g.detail


@pytest.mark.parametrize("split", SPLITS)
def test_unverified_claim_split_in_the_draft_fails_like_the_whole_phrase(fx, split):
    edit(article(fx), "Nobody is hurt", "Repairs take 12 " + SPLITS[split]("da", "ys") + ". Nobody is hurt")
    g = gate(fx, "claims")
    assert (g.status, g.line) == ("fail", 10)
    assert "12 days" in g.detail


@pytest.mark.parametrize("split", SPLITS)
def test_wrong_phone_split_in_the_draft_fails_like_the_whole_number(fx, split):
    edit(article(fx), PHONE, SPLITS[split](WRONG_PHONE[:-4], WRONG_PHONE[-4:]))
    g = gate(fx, "claims")
    assert (g.status, g.line) == ("fail", 52)
    assert WRONG_PHONE in g.detail


@pytest.mark.parametrize("split", SPLITS)
def test_denylisted_claim_split_in_the_draft_fails_like_the_whole_phrase(fx, split):
    head, tail = DENYLISTED[:3], DENYLISTED[3:]
    edit(article(fx), "The choice is yours.", f"The choice is yours, and we lend a {SPLITS[split](head, tail)}.")
    g = gate(fx, "claims")
    assert g.status == "fail" and DENYLISTED in g.detail


def test_a_negation_hidden_in_a_comment_does_not_allow_a_denylisted_claim(fx):
    edit(article(fx), "The choice is yours.", f"The choice is yours. We do <!-- not --> offer a {DENYLISTED}.")
    g = gate(fx, "claims")
    assert g.status == "fail" and DENYLISTED in g.detail


@pytest.mark.parametrize("split", SPLITS)
def test_gbp_phone_split_in_the_draft_fails_the_rules_gate(fx, split):
    edit(gbp(fx), "on our website.", f"on our website or call {SPLITS[split](PHONE[:-4], PHONE[-4:])}.")
    g = gate(fx, "rules", draft(fx, kind="gbp"))
    assert g.status == "fail" and "phone number" in g.detail


def test_a_phrase_split_by_a_comment_that_spans_lines_is_found_on_its_own_line(fx):
    """convert() joins across a multi-line comment as well; the line reported is the draft's, not the joined text's."""
    p = article(fx)
    p.write_text("<!-- a note\nover two lines -->\n" + p.read_text(encoding="utf-8"), encoding="utf-8")
    edit(p, "Request a complimentary estimate", "Request a free esti<!--\n-->mate")
    g = gate(fx, "wording")
    assert (g.status, g.line) == ("fail", 18)


def test_a_split_phrase_fails_the_whole_check_command(fx):
    edit(article(fx), "Request a complimentary estimate", "Request a free esti<!---->mate")
    assert run_cli(fx) == EXIT_FAIL


def test_the_split_phrase_is_what_the_published_page_says(fx):
    """Why the gates must read the joined text: the converted page carries the phrase whole."""
    edit(article(fx), "Request a complimentary estimate", "Request a free esti<!---->mate")
    assert "Request a free estimate" in md_mod.convert(article(fx).read_text(encoding="utf-8")).html


# ---------------------------------------------------------------- N4: //host/path is another host

def probed(ws, target=PROBE):
    """The good article with its second estimate link pointed at another host, schemeless."""
    edit(article(ws), "[estimate form](/estimate/)", f"[estimate form]({target})")
    return article(ws).read_text(encoding="utf-8")


@pytest.mark.parametrize("target", [PROBE, "/\\probe.example:8443/estimate/"])
def test_schemeless_link_to_another_host_is_not_fetched_as_a_site_link(fx, monkeypatch, target):
    seen = []
    monkeypatch.setattr(check, "check_url", lambda u, timeout=20: seen.append(u) or {"url": u, **OK})
    probed(fx, target)
    g = gate(fx, "links")
    assert [u for u in seen if "probe.example" in u] == []
    assert g.status == "fail" and "probe.example" in g.detail


def test_site_links_leaves_out_a_protocol_relative_target(fx):
    assert check.site_links(probed(fx), SITE) == [f"{SITE}/guide/", f"{SITE}/tire-rotation-basics/", f"{SITE}/estimate/",
                                                  f"{SITE}/about/", f"{SITE}/services/"]


@pytest.mark.parametrize("target", [PROBE, "/\\probe.example:8443/estimate/"])
def test_schemeless_link_to_another_host_is_not_counted_internal(fx, target):
    links = check.internal_links(probed(fx, target), SITE)
    assert [u for _, u in links] == ["/estimate/", f"{SITE}/guide/", "/about/", "/services/", f"{SITE}/tire-rotation-basics/"]


@pytest.mark.parametrize("target", [PROBE, "/\\probe.example:8443/estimate/"])
def test_schemeless_link_to_another_host_is_published_as_text_only(fx, target):
    html = md_mod.convert(probed(fx, target)).html
    assert "probe.example" not in html
    assert "use the estimate form." in html
    assert '<a href="/estimate/">Request a complimentary estimate</a>' in html


def test_root_relative_links_still_count_and_resolve(fx, monkeypatch):
    seen = []
    monkeypatch.setattr(check, "check_url", lambda u, timeout=20: seen.append(u) or {"url": u, **OK})
    assert gate(fx, "links").status == "pass"
    assert seen == [f"{SITE}/guide/", f"{SITE}/tire-rotation-basics/", f"{SITE}/estimate/", f"{SITE}/about/", f"{SITE}/services/"]
    assert len(check.internal_links(article(fx).read_text(encoding="utf-8"), SITE)) == 6


# ---------------------------------------------------------------- N5: the log's lock file is never opened through a link

def log_cli(*extra):
    return cli.main(["content", "log", "article", "--workspace", "fx", "--slug", "good-article", "--status", "draft", *extra],
                    keychain=FakeKeychain())


@pytest.mark.parametrize("where", ["sibling workspace", "outside the workspaces root"])
def test_log_lock_planted_as_a_link_creates_nothing_where_it_points(fx, root, tmp_path, capsys, where):
    target = (root / "fy" / "planted.marker") if where == "sibling workspace" else (tmp_path / "planted.marker")
    log = fx.file("content_log")
    before = log.read_bytes()
    log.with_name(".content_log.json.lock").symlink_to(target)
    assert log_cli() == EXIT_COULD_NOT_RUN
    assert "symbolic link" in capsys.readouterr().err
    assert not target.exists()
    assert log.read_bytes() == before


def test_log_lock_link_to_an_existing_file_is_refused_and_the_file_is_untouched(fx, root):
    target = root / "fy" / "customer.json"
    before = target.read_bytes()
    fx.file("content_log").with_name(".content_log.json.lock").symlink_to(target)
    assert log_cli() == EXIT_COULD_NOT_RUN
    assert target.read_bytes() == before


def test_log_still_writes_under_its_own_lock_file(fx):
    assert log_cli() == EXIT_OK
    lock = fx.file("content_log").with_name(".content_log.json.lock")
    assert lock.is_file() and not lock.is_symlink() and lock.read_bytes() == b""


@pytest.mark.parametrize("gap", ["  ", "\t", " ", "\n"], ids=["two spaces", "tab", "no-break space", "line break"])
def test_denylisted_claim_with_another_gap_between_its_words_fails_like_the_whole_phrase(fx, gap):
    assert " " in DENYLISTED, "the fixture's banned claim has two words"
    edit(article(fx), "The choice is yours.", f"The choice is yours, and we lend a {DENYLISTED.replace(' ', gap)}.")
    g = gate(fx, "claims")
    assert g.status == "fail" and DENYLISTED in g.detail
