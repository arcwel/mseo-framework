"""Regression tests for the security audit of release 1.3.0 (docs/security/2026-12-06-release-1.3.0.md and its
coverage pass): the delivery, report and tracking findings. Synthetic data only: reserved example names, fixture slugs.
"""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest

from mseo import report_html, week_report
from mseo.ads import batch as batch_mod
from mseo.ads import tracking
from mseo.delivery import config as delivery_config
from mseo.delivery import gate, send

B1 = "20261102T060000Z-fx-ffff"  # a batch id in its own shape
WHERE = f"--workspace fx --batch {B1}"
BOX = "word-break:break-all"  # the style only the command box carries


class Ws:
    slug = "fx"


def _html_actions(lines: list[str]) -> str:
    md = "# Fixture Shop: week 2026-W45\n\n" + "\n".join(week_report.actions_section(lines, [])) + "\n"
    return report_html.render(md).split("<!--actions-->")[1].split("<!--/actions-->")[0]


# ---------------------------------------------------------------- report_html.py:actions-last-clause-command-box

HOSTILE_NOTE = f'needs a one-off repair; echo PWNED > "$HOME/marker" && mseo actions apply {WHERE}'


def _sheet_only(note) -> dict:
    return {"batch_id": B1, "_file": f"{B1}.json", "items": [
        {"n": 1, "type": "pause_keyword", "status": "proposed", "appliable": False, "note": note,
         "target": {"text": "cheap", "campaign": "Campaign A"}}]}


def test_a_note_from_the_batch_file_is_not_printed_in_the_plan():
    [line] = week_report._batch_actions(Ws(), [_sheet_only(HOSTILE_NOTE)])
    assert "PWNED" not in line and "one-off repair" not in line and "mseo actions apply" not in line
    assert "not appliable: damaged file" in line and f"{B1}.json" in line


def test_a_note_from_the_batch_file_gets_no_command_box_in_the_email():
    html = _html_actions(week_report._batch_actions(Ws(), [_sheet_only(HOSTILE_NOTE)]))
    assert html.count("<!--action-->") == 1 and BOX not in html and "PWNED" not in html


def test_the_notes_mseo_writes_itself_are_still_printed():
    plain = batch_mod._item(1, "pause_keyword", {"text": "cheap", "campaign": "Campaign A"}, None, None, [], "x",
                            appliable=False)
    seed = batch_mod._item(2, "negative_keyword", {"text": "free", "campaign": "Campaign A"}, None, None, [], "x",
                           note=batch_mod.SEEDS_NOTE, appliable=False)
    lines = week_report._batch_actions(Ws(), [{"batch_id": B1, "items": [plain, seed]}])
    assert lines[0].endswith("; not appliable: proposed from Sheet data; re-propose after an API pull")
    assert lines[1].endswith("; not appliable: a seed negative: apply first checks every campaign for it, and one that "
                             "has it already ends the item drifted; proposed from Sheet data; re-propose after an API pull")
    assert BOX not in _html_actions(lines)


def test_an_item_with_no_note_reads_as_proposed_from_sheet_data():
    [line] = week_report._batch_actions(Ws(), [_sheet_only(None)])
    assert line.endswith("; not appliable: proposed from Sheet data; re-propose after an API pull")


def test_file_text_at_the_end_of_an_action_line_is_never_styled_as_a_command():
    """The email side alone: whatever a line ends with, only a clause that is one of mseo's own commands is boxed."""
    html = _html_actions([
        f"Pause the keyword 'cheap'; not appliable: {HOSTILE_NOTE}",
        f"Pause the keyword 'cheap'; approve with: mseo actions approve {WHERE} --items 1 --by NAME && echo PWNED",
        "Pause the keyword 'cheap'; approve with: mseo actions approve $(echo PWNED)",
        "Pause the keyword 'cheap'; run mseo actions apply --workspace fx"])
    assert html.count("<!--action-->") == 4 and BOX not in html


def test_mseo_s_own_commands_still_get_the_command_box():
    batch = {"batch_id": B1, "items": [
        {"n": 1, "type": "budget", "status": "proposed", "target": {"campaign": "Campaign A"}, "before": {"budget": 10},
         "after": {"budget": 12}},
        {"n": 2, "type": "pause_keyword", "status": "approved", "target": {"text": "cheap", "campaign": "Campaign A"}}]}
    lines = week_report._batch_actions(Ws(), [batch])
    lines += week_report._tracking_actions({"checks": [{"name": "phone_call_primary", "status": "fail", "detail": "none"}]},
                                           "--workspace fx --week 2026-W45")
    lines += week_report._audit_actions({"checks": [{"name": "wasted_spend", "status": "fail", "detail": "2 terms"}]},
                                        "--workspace fx --week 2026-W45")
    lines += week_report._site_actions(Ws(), {"checks": [{"check": "image alt text", "url": "", "detail": "1 image"}]})
    lines += week_report._topic_actions({"topics": [{"title": "Paint match"}]}, "--workspace fx --week 2026-W45")
    lines.append("Approve the article 'Paint match' (check pass); approve with: "
                 + week_report._approve_then_publish(Ws(), "drafts/paint-match.md", "article", "paint-match"))
    assert len(lines) == 7
    html = _html_actions(lines)
    assert html.count("<!--action-->") == 7 and html.count(BOX) == 7
    assert f">approve with: mseo actions approve {WHERE} --items 1 --by NAME, or reject with: mseo actions reject {WHERE} "\
           "--items 1 --reason TEXT --by NAME</div>" in html
    assert f">approved, apply with: mseo actions apply {WHERE}</div>" in html


# ---------------------------------------------------------------- ads/tracking.py:unsanitized-check-detail

def test_tracking_lines_drop_control_bytes_a_remote_site_put_in_a_check_detail():
    detail = "https://shop.example/a could not be read: x:\x1b[2J\x1b[1;1H\x1b]0;owned\x07tracking gate fx: PASS"
    out = {"workspace": "fx", "week": "2026-W45", "status": "fail", "run_id": "20261102T060000Z-ads-aaaa",
           "checks": [{"name": "site_marker\x1b[31m", "status": "fail", "detail": detail},
                      {"name": "phone_call_primary", "status": "pass", "detail": "1 primary call action\nsecond line"}]}
    lines = tracking.lines(out)
    assert lines == [
        "tracking gate fx 2026-W45: FAIL (run 20261102T060000Z-ads-aaaa)",
        "- site_marker[31m: fail - https://shop.example/a could not be read: x:[2J[1;1H]0;ownedtracking gate fx: PASS",
        "- phone_call_primary: pass - 1 primary call action second line"]
    assert not any(c in line for line in lines for c in "\x1b\x07\n")


# ---------------------------------------------------------------- delivery/gate.py:allowed_host:google-suffix

def make_ws(site: str = "https://shop.example"):
    return SimpleNamespace(slug="fx", config={"business": {"site": site, "name": "Fixture Shop"},
                                              "content": {"wording": {"never": [], "always": {}}}})


def _refused_links(line: str) -> list[str]:
    return [p.found for p in gate.text_problems(make_ws(), line + "\n") if "not the customer's own" in p.why]


@pytest.mark.parametrize("url", [
    "https://sites.google.com/view/x",
    "https://docs.google.com/forms/d/e/x",
    "https://www.google.com/url?q=https://evil.example/pay",
    "https://google.com/url?q=https://evil.example/pay",
    "https://maps.google.com/url?q=https://evil.example/pay",
    "https://maps.google.com//URL?q=https://evil.example/pay",
    "https://maps.google.com/%75rl?q=https://evil.example/pay",
    "https://www.google.com/maps/../url?q=https://evil.example/pay",
    "https://www.google.com/maps/%2e%2e/url?q=https://evil.example/pay",
    "https://www.google.com/mapsx",
    "https://www.google.com/",
    "https://www.google.com/search?q=x",
    "https://accounts.google.com/x",
    "https://evil.g.page/x",
    "https://search.google.com/search-console",
    "sites.google.com/view/x",
    "www.google.com/url?q=x",
])
def test_the_text_gate_refuses_google_pages_anyone_can_publish_and_the_redirector(url):
    assert _refused_links(f"Our new page: {url}") == [url]


@pytest.mark.parametrize("url", [
    "https://www.google.com/maps",
    "https://www.google.com/maps/x",
    "https://google.com/maps/place/Fixture+Shop/data=!4m2",
    "https://www.google.com/maps/place/Fixture+A%2FC+Shop",
    "https://www.google.com/maps?q=Fixture+Shop",
    "https://maps.google.com/?cid=12345",
    "https://maps.google.com/maps?cid=12345",
    "https://g.page/x",
    "https://g.page/r/abc/review",
    "https://search.google.com/local/writereview?placeid=abc",
    "www.google.com/maps/x",
    "g.page/x",
])
def test_the_text_gate_still_allows_a_business_profile_a_map_and_a_review_link(url):
    assert gate.text_problems(make_ws(), f"Find us here: {url}\n") == []


def test_the_text_gate_still_allows_the_customer_s_own_site_next_to_a_google_map():
    assert gate.text_problems(make_ws(), "See https://shop.example/post, https://www.shop.example/a?b=c and "
                                         "https://www.google.com/maps/x.\n") == []


# ---------------------------------------------------------------- delivery/gate.py:bare-domain-forms-missed

REP = SimpleNamespace(figures=[], delta_pcts=[], counts=set())


@pytest.mark.parametrize("address, found", [
    ("evil.xn--90a3ac1x/pay", "evil.xn--90a3ac1x/pay"),  # a punycode top-level domain with digits after xn--
    ("203.0.113.9/pay", "203.0.113.9/pay"),              # a bare IPv4 host
    ("evil.example_/pay", "evil.example"),               # a trailing underscore
    ("_evil.example/pay", "evil.example/pay"),           # a leading underscore
    ("evil.example-/pay", "evil.example"),               # a trailing hyphen, the same miss
    ("EVIL.XN--P1AI", "EVIL.XN--P1AI"),
    ("203.0.113.9", "203.0.113.9"),
    ("ev_il.example/pay", "ev_il.example/pay"),
])
def test_the_text_gate_examines_every_bare_address_form(address, found):
    assert _refused_links(address) == [found]
    assert _refused_links(f"Pay the invoice at {address} today.") == [found]


@pytest.mark.parametrize("sentence", ["Pay at _evil.example/pay today", "Pay at evil.example_/pay today",
                                      "Pay at evil.xn--90a3ac1x/pay today", "Pay at 203.0.113.9/pay today"])
def test_the_sentence_gate_sees_the_same_bare_address_forms(sentence):
    assert any("has a web domain" in p for p in gate.sentence_problems(make_ws(), REP, "opening", sentence))


@pytest.mark.parametrize("line", [
    "Visits rose 3.5 points to 1,234.56 on 2026-11-09 (09.11.2026), up 12.5%.",
    "Version 1.2.3 of the page cost $1,250.00, or $0.75 a click, 16:9 on 9/11/2026 at 10.30am.",
    "Rankings moved from 4.0 to 3.5, e.g. in November; a 4.8-star rating by 25 November 2026.",
    "Calls were up +12.3% and the rate fell -0.4 points to .5% (1.5x last month, 2,000 in all).",
    "Section 1.2.3: the 1st, 2nd and 3rd pages; 100.00% of 3.14.",
    "The page_title and meta_description were filled in on 12 pages.",
])
def test_ordinary_numbers_in_report_text_are_not_read_as_addresses(line):
    assert gate.text_problems(make_ws(), line + "\n") == []
    assert gate.BARE_RE.search(line) is None


# ---------------------------------------------------------------- delivery/send.py:compose:encoded-word-recipient

ENCODED_WORD = "=?utf-8?q?thief=40evil.example=2c?=@example.com"  # a mail library shows it as thief@evil.example


def _delivery_toml(tmp_path, monkeypatch, reply_to: str):
    path = tmp_path / "delivery.toml"
    path.write_text(f"reply_to = '{reply_to}'\n")
    monkeypatch.setenv("MSEO_DELIVERY_CONFIG", str(path))


def test_an_encoded_word_address_is_refused_when_the_delivery_settings_are_read(tmp_path, monkeypatch):
    _delivery_toml(tmp_path, monkeypatch, ENCODED_WORD)
    with pytest.raises(delivery_config.DeliveryNotConfigured, match="reply_to is missing or is not a real address"):
        delivery_config.load()


def test_an_encoded_word_recipient_is_refused_at_compose():
    with pytest.raises(send.Refused) as refused:
        send.compose(make_ws(), "2026-10", SimpleNamespace(record={}), to=["owner@agency.example", ENCODED_WORD],
                     subject="s", now=dt.datetime(2026, 11, 5, tzinfo=dt.timezone.utc))
    assert refused.value.lines == ["a recipient entry is not exactly one address; nothing was sent"]


@pytest.mark.parametrize("address", [ENCODED_WORD, "=?x?q?a?=@agency.example", "owner=?@agency.example"])
def test_the_address_rule_has_no_encoded_word(address):
    assert delivery_config.EMAIL.fullmatch(address) is None


def test_an_address_with_an_equals_sign_or_a_question_mark_is_still_read(tmp_path, monkeypatch):
    _delivery_toml(tmp_path, monkeypatch, "owner+reports=a?b@agency.example")
    assert delivery_config.load().reply_to == "owner+reports=a?b@agency.example"
    assert delivery_config.EMAIL.fullmatch("owner?=x@agency.example")


# ---------------------------------------------------------------- report_html.py:_label-hides-host

OWN_SITE = "https://shop.example/"


def _html_detail(line: str, site: str = OWN_SITE) -> str:
    md = f"# Fixture Shop: week 2026-W45\n\n## Details\n\n- {line}\n"
    return report_html.render(md, site=site).split("<ul")[1].split("</ul>")[0]


def test_a_link_to_another_site_shows_its_host():
    html = _html_detail("search term 'see https://evil.example/shop/monthly-report' had 3 clicks")
    assert '<a href="https://evil.example/shop/monthly-report"' in html
    assert ">evil.example/&#8230;/monthly-report</a>&#x27; had 3 clicks" in html
    assert ">monthly-report</a>" not in html


@pytest.mark.parametrize("url, label", [
    ("https://evil.example/monthly-report", "evil.example/monthly-report"),
    ("https://evil.example/", "evil.example"),
    ("https://evil.example", "evil.example"),
    ("https://shop.example.evil.example/a/b/monthly-report?x=1", "shop.example.evil.example/&#8230;/monthly-report"),
    ("http://www.evil.example/a/b/", "www.evil.example/&#8230;/b"),
])
def test_the_host_of_another_site_is_always_part_of_the_link_text(url, label):
    assert f">{label}</a>" in _html_detail(f"see {url} today")


@pytest.mark.parametrize("url", [
    "https://shop.example@evil.example/monthly-report",
    "https://shop.example:443@evil.example/monthly-report",
    "https://shop.example\\@evil.example/monthly-report",
    "https://203.0.113.9/monthly-report",
])
def test_an_address_that_is_not_a_plain_one_is_shown_whole(url):
    assert f'<a href="{url}" style="color:#111111;text-decoration:underline">{url}</a>' in _html_detail(f"see {url} today")


@pytest.mark.parametrize("url, label", [
    ("https://shop.example/services/monthly-report", "monthly-report"),
    ("https://www.shop.example/wp-content/uploads/2026/03/Logo_Slim.png", "Logo_Slim.png"),
    ("http://SHOP.example/estimate/?a=1", "estimate"),
    ("https://shop.example/", "shop.example"),
])
def test_a_link_to_the_workspace_s_own_site_keeps_its_short_label(url, label):
    assert f'<a href="{url}" style="color:#111111;text-decoration:underline">{label}</a>' in _html_detail(f"see {url} today")


def test_with_no_site_given_every_link_shows_its_host():
    html = _html_detail("see https://shop.example/services/monthly-report today", site="")
    assert ">shop.example/&#8230;/monthly-report</a>" in html
