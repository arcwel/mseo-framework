"""Regression tests for the 2026-11-27 product security audit (docs/security/2026-11-27-product.md): findings 1, 2, 3,
5, 6 and 7. No customer string literals: the sites below are reserved example names."""

from __future__ import annotations

import datetime as dt
import json
import re
from types import SimpleNamespace

import pytest

from mseo.delivery import config as delivery_config
from mseo.delivery import customer, gate, render, urlcheck
from mseo.setup import apply as setup_apply
from mseo.setup import plan as plan_mod

SITE = "https://customer.example"


def make_ws(site: str = SITE):
    return SimpleNamespace(slug="acme-roofing", config={"business": {"site": site, "name": "Acme Roofing"},
                                                        "content": {"wording": {"never": [], "always": {}}}})


REP = SimpleNamespace(figures=[], delta_pcts=[], counts=set())

# URLs a browser sends to another host while urlsplit reads the customer's (or Google's) host
TRICKS = [
    "https://evil.example\\@customer.example/post",
    "https://x\\@google.com/maps",
    "https://evil.example@customer.example/post",
    "https://customer.example%2f@evil.example/",
    "https://customer.example.evil.example/post",
    "ftp://customer.example/post",
    "https://customer.example/post x",
    "https://customеr.example/post",
    "https://customer.example/po\x07st",
    "https://customer.example:80\\@evil.example/",
]


# ---------------------------------------------------------------- finding 1

@pytest.mark.parametrize("url", ["https://customer.example/post", "http://www.customer.example/",
                                 "https://CUSTOMER.example:8443/a?b=c"])
def test_strict_check_accepts_the_customers_own_site(url):
    assert urlcheck.is_own(url, SITE)


@pytest.mark.parametrize("url", TRICKS)
def test_strict_check_refuses_every_trick(url):
    assert not urlcheck.is_own(url, SITE)


@pytest.mark.parametrize("url", ["https://evil.example\\@customer.example/post", "https://x\\@google.com/x"])
def test_backslash_urls_have_no_host(url):
    assert urlcheck.strict_host(url) is None


def test_customer_text_does_not_print_a_backslash_link():
    ws = make_ws()
    assert customer._live_address(ws, "https://evil.example\\@customer.example/post") == ""
    assert customer._live_address(ws, "https://customer.example/post") == " https://customer.example/post"


def test_render_does_not_link_a_backslash_url():
    text = "Read https://evil.example\\@customer.example/post today"
    assert "<a " not in render._linked(text, "customer.example")
    assert '<a href="https://customer.example/post"' in render._linked("see https://customer.example/post",
                                                                      "customer.example")


@pytest.mark.parametrize("url", ["https://evil.example\\@customer.example/post", "https://x\\@google.com/maps"])
def test_text_gate_refuses_the_backslash_links(url):
    problems = gate.text_problems(make_ws(), f"Our new page: {url}\n")
    assert problems and "not the customer's own" in problems[0].why


def test_text_gate_still_allows_own_site_and_google():
    assert gate.text_problems(make_ws(), "See https://customer.example/post and https://www.google.com/maps/x\n") == []


# ---------------------------------------------------------------- finding 2

@pytest.mark.parametrize("sentence", ["Book through bestdeals.example/offer today", "Visit name.tld for more",
                                      "See bestdeals-example.com/offer"])
def test_sentence_gate_refuses_bare_domains(sentence):
    out = gate.sentence_problems(make_ws(), REP, "opening", sentence)
    assert any("link" in p or "domain" in p for p in out), out


def test_sentence_gate_refuses_even_the_customers_own_bare_domain():
    assert gate.sentence_problems(make_ws(), REP, "opening", "Your site is customer.example now")


@pytest.mark.parametrize("line", ["Book through bestdeals.example/offer", "Visit name.tld",
                                  "Go to evil.example\\@customer.example"])
def test_text_gate_refuses_bare_foreign_domains(line):
    problems = gate.text_problems(make_ws(), line + "\n")
    assert problems and "not the customer's own" in problems[0].why


def test_text_gate_allows_the_customers_own_bare_domain():
    assert gate.text_problems(make_ws(), "Your site customer.example is up\n") == []


def test_text_gate_ignores_plain_sentences():
    assert gate.text_problems(make_ws(), "We published 2 articles. Rankings rose by 3.5 points, e.g. in May.\n") == []


# ---------------------------------------------------------------- finding 3

def test_number_glued_to_letters_is_checked():
    for word in ("x500", "top3"):
        out = gate.sentence_problems(make_ws(), REP, "opening", f"Reached {word} places")
        assert any("not a number this report prints" in p for p in out), (word, out)


def test_look_alike_characters_are_normalised():
    for text in ("Read ｗｗｗ．evil．example", "Write to a＠b", "See ｈttps://x.example"):
        assert gate.sentence_problems(make_ws(), REP, "opening", text), text


# ---------------------------------------------------------------- finding 5

def test_setup_apply_prints_no_control_characters_from_customer_json(monkeypatch):
    raw = {"business": {"name": "Acme\x1b[1A\x1b[2K\rHidden‮"}}
    monkeypatch.setattr(setup_apply, "_raw", lambda slug, new: raw)
    entry = {"slug": "acme", "new": False, "set": {"$.business.name": "New Name"}, "unset": ["$.business.name"]}
    shown = "\n".join(setup_apply.change_lines(entry))
    assert "\x1b" not in shown and "\r" not in shown and "‮" not in shown
    assert "Acme" in shown and "New Name" in shown


# ---------------------------------------------------------------- finding 6

def test_a_used_plan_id_is_recorded_and_refused(monkeypatch, tmp_path):
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path))
    plan = SimpleNamespace(page_id="pg_0123456789abcdef")
    assert setup_apply.plan_already_used(plan) is False
    setup_apply.record_plan_used(plan)
    assert setup_apply.plan_already_used(plan) is True
    assert setup_apply.plan_already_used(SimpleNamespace(page_id="pg_other")) is False
    files = [p for p in tmp_path.rglob("*") if p.is_file()]
    assert len(files) == 1 and files[0].stat().st_mode & 0o077 == 0


def test_apply_link_refuses_a_replayed_plan_even_if_the_page_rewrite_fails(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path))
    plan = SimpleNamespace(page_id="pg_aaaaaaaaaaaaaaaa", issued_at=dt.datetime.now(dt.UTC), workspaces=[], wake=None,
                           alerts=[])
    monkeypatch.setattr(plan_mod, "verify", lambda url, keychain: plan)
    monkeypatch.setattr(setup_apply.secrets_mod, "is_terminal", lambda stdin: True)
    monkeypatch.setattr(setup_apply, "commands_for", lambda p, k: [])
    monkeypatch.setattr(setup_apply, "show_plan", lambda *a, **k: "stop here")
    monkeypatch.setattr(setup_apply, "write_page", lambda out=print: None)  # the rewrite "failed": key unchanged
    first = setup_apply.apply_link("mseo://apply", keychain=None, stdin=None, out=lambda *_: None)
    second = setup_apply.apply_link("mseo://apply", keychain=None, stdin=None, out=lambda *_: None)
    assert first == 1 and second == 3
    assert "already used" in capsys.readouterr().err


# ---------------------------------------------------------------- finding 7

@pytest.mark.parametrize("address", ["boss,attacker@evil.example", "boss@a.example;x@evil.example",
                                     "a@b.example,c@d.example", "boss@a.example, c@d.example"])
def test_a_recipient_entry_is_one_address(address):
    assert delivery_config.EMAIL.fullmatch(address) is None
    schema = json.loads((plan_mod.SCHEMA_DIR / "customer.v2.json").read_text())
    assert re.search(schema["$defs"]["email"]["pattern"], address) is None


def test_a_normal_address_is_still_accepted():
    assert delivery_config.EMAIL.fullmatch("owner+reports@agency.example")


def test_compose_refuses_an_entry_that_is_more_than_one_address():
    from mseo.delivery import send

    with pytest.raises(send.Refused):
        send.compose(make_ws(), "2026-10", SimpleNamespace(record={}), to=["boss@a.example,x@evil.example"],
                     subject="s", now=dt.datetime.now(dt.UTC))
