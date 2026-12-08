"""`mseo workspace init`: the guided onboarding (docs/designs/workspace-init.md). Answers come from the fx fixture."""

from __future__ import annotations

import json

import pytest

from mseo import cli, onboard, workspace
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_OK
from tests.conftest import FRAMEWORK, FX
from tests.fakes import FakeKeychain


class Scripted:
    """A prompter fed from a list; records every prompt and whether it was hidden; EOF when the list runs out."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.asked: list[tuple[str, bool]] = []

    def ask(self, prompt: str, *, hidden: bool = False) -> str:
        self.asked.append((prompt, hidden))
        if not self.answers:
            raise EOFError
        return self.answers.pop(0)


@pytest.fixture
def fresh(root, monkeypatch):
    """A workspace made from the template, as `workspace new fz` leaves it."""
    code = cli.main(["workspace", "new", "fz", "--skip-live-test"], keychain=FakeKeychain())
    assert code == EXIT_OK
    return root / "fz"


def _raw(path):
    return json.loads((path / "customer.json").read_text())


TEMPLATE = json.loads((FRAMEWORK / "workspace-template" / "customer.json").read_text())
NEVER = FX["content"]["wording"]["never"][0]


def fx_answers():
    """The terminal answers for every template placeholder, in file order, taken from fx (never literals).
    cms.site is not asked (copied from business.site). The wording questions are one loop: a phrase (here fx's regex
    in /slashes/), its replacement, then Enter to finish."""
    out = []
    for q in onboard.questions(TEMPLATE):
        if q.path in ("$.slug", "$.cms.site") or q.key_of:
            continue
        if q.path == "$.content.wording.never[0]":
            out += [f"/{NEVER}/", FX["content"]["wording"]["always"][NEVER], ""]
        else:
            out.append(onboard.get_at(FX, q.path))
    return out


CREDS = ["", "", "editor", "pw"]  # Enter = store now, Enter = site from cms.site, user, password
SKIPS = ["", "", ""]  # the three optional keys


def fx_answer_map():
    """The same answers keyed by path, for --answers files."""
    out = {}
    for q in onboard.questions(TEMPLATE):
        if q.path == "$.slug":
            continue
        out[q.path] = {"key": NEVER, "value": FX["content"]["wording"]["always"][NEVER]} if q.key_of else onboard.get_at(FX, q.path)
    return out


def test_questions_follow_the_file_and_include_the_dict_key(fresh):
    qs = onboard.questions(_raw(fresh))
    paths = [q.path for q in qs]
    assert paths[0] == "$.business.name" and paths[-1] == "$.cms.site"
    assert "$.content.wording.always['<the same regex>']" in paths
    assert "$.slug" not in paths  # workspace new filled it
    assert not any(p.split(".")[-1].startswith("_") for p in paths)
    assert len(paths) == 19


def test_scripted_run_fills_the_config_and_stores_the_credential(fresh, root):
    kc = FakeKeychain()
    answers = fx_answers() + ["", "", "editor", "app-pass-word", "", "", ""]  # store now; site defaults to cms.site; three optional keys skipped
    p = Scripted(answers)
    result = onboard.run("fz", p, kc, out=lambda *_: None)
    assert result["status"] == "checks_failed" and result["missing"] == [], result  # config and credential done; doctor has NO lines in the fixture
    ws = workspace.open("fz", keychain=kc)
    assert ws.config["business"]["name"] == FX["business"]["name"]
    assert ws.config["content"]["wording"]["always"] == FX["content"]["wording"]["always"]
    assert "<the same regex>" not in json.dumps(_raw(fresh))
    item = kc.items[("mseo.fz.wordpress", "fz")]
    assert json.loads(item) == {"site": FX["cms"]["site"], "user": "editor", "app_password": "app-pass-word"}
    hidden = [prompt for prompt, h in p.asked if h]
    assert len(hidden) == 1 and "password" in hidden[0].lower()
    assert not p.answers  # every scripted answer was consumed


def test_a_bad_answer_is_asked_again_with_the_rule(fresh):
    answers = fx_answers()
    answers.insert(1, "555-1234")  # a phone that fails the schema pattern, before the good one
    p = Scripted(answers + CREDS + SKIPS)
    onboard.run("fz", p, FakeKeychain(), out=lambda *_: None)
    phone_prompts = [a for a, _ in p.asked if "business.phone" in a]
    assert len(phone_prompts) == 2 and "does not match" in phone_prompts[1]


def test_quitting_midway_keeps_the_answers_and_a_rerun_asks_only_the_rest(fresh):
    first = Scripted(fx_answers()[:5])
    result = onboard.run("fz", first, FakeKeychain(), out=lambda *_: None)
    assert result["status"] == "incomplete" and len(result["missing"]) == 14
    assert _raw(fresh)["business"]["name"] == FX["business"]["name"]
    second = Scripted(fx_answers()[5:] + CREDS + SKIPS)
    result = onboard.run("fz", second, FakeKeychain(), out=lambda *_: None)
    assert result["status"] == "checks_failed" and result["missing"] == []
    assert len(second.asked) == len(fx_answers()[5:]) + len(CREDS) + len(SKIPS) and not second.answers


def test_without_a_terminal_and_without_answers_it_exits_3_listing_the_missing_fields(fresh, capsys):
    code = cli.main(["workspace", "init", "fz", "--no-prompt"], keychain=FakeKeychain())
    assert code == EXIT_COULD_NOT_RUN
    err = capsys.readouterr().err
    assert "business.name" in err and "19" in err


def test_set_writes_one_field_without_prompting(fresh, capsys):
    code = cli.main(["workspace", "init", "fz", "--no-prompt", "--set", f"$.business.name={FX['business']['name']}"], keychain=FakeKeychain())
    assert code == EXIT_COULD_NOT_RUN  # still incomplete, but the field is written
    assert _raw(fresh)["business"]["name"] == FX["business"]["name"]
    assert "18" in capsys.readouterr().err


def test_answers_file_fills_everything_but_secrets(fresh, tmp_path):
    f = tmp_path / "answers.json"
    f.write_text(json.dumps(fx_answer_map()))
    p = Scripted(CREDS + SKIPS)
    result = onboard.run("fz", p, FakeKeychain(), answers_file=f, out=lambda *_: None)
    assert result["status"] == "checks_failed" and result["missing"] == [] and result["stored"] == ["mseo.fz.wordpress"]
    assert not any("(" in a and not any(w in a for w in ("optional", "needed", "wordpress")) for a, _ in p.asked)


def test_optional_keys_are_written_when_given(fresh):
    p = Scripted(fx_answers() + CREDS + ["1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcdef", "", ""])
    onboard.run("fz", p, FakeKeychain(), out=lambda *_: None)
    assert _raw(fresh)["accounts"]["google_ads"]["scripts_sheet_id"] == "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcdef"


def test_placeholder_errors_point_at_init(fresh):
    with pytest.raises(workspace.ConfigInvalid) as e:
        workspace.open("fz")
    assert str(e.value).rstrip().endswith("run: mseo workspace init fz")


def test_existing_credential_is_not_asked_again(fresh):
    kc = FakeKeychain({("mseo.fz.wordpress", "fz"): {"site": FX["cms"]["site"], "user": "u", "app_password": "p"}})
    p = Scripted(fx_answers() + ["", "", ""])
    result = onboard.run("fz", p, kc, out=lambda *_: None)
    assert result["status"] == "checks_failed" and result["missing"] == [] and result["credentials_missing"] == []
    assert not any(h for _, h in p.asked)


# ---------------------------------------------------------------- review findings (2026-11-08)

def test_a_bad_slug_is_refused_before_anything_is_read_or_written(root):
    for bad in ("../evil", "fy/../fy", "FX", "x" * 40):
        with pytest.raises(workspace.WorkspaceError):
            onboard.run(bad, Scripted([]), FakeKeychain(), out=lambda *_: None)
    assert not (root.parent / "evil").exists()


def test_set_on_an_unknown_or_malformed_path_is_refused_with_a_message(fresh):
    before = _raw(fresh)
    result = onboard.run("fz", Scripted([]), FakeKeychain(), sets=["$.foo.bar=1"], out=lambda *_: None)
    assert any("$.foo.bar" in n and "not applied" in n for n in result["notes"])
    assert _raw(fresh) == before
    for bad in ("$=1", "$.a[9]=1", "$.business.name.x=1", "noequals"):
        try:
            result = onboard.run("fz", Scripted([]), FakeKeychain(), sets=[bad], out=lambda *_: None)
        except onboard.OnboardError:
            continue
        assert any("not applied" in n for n in result["notes"]), bad
    assert _raw(fresh) == before


def test_a_bad_given_value_is_reported_and_the_rest_still_runs(fresh):
    answers = fx_answers()
    answers.pop(1)  # the phone comes from --set instead, and is wrong
    p = Scripted(answers + CREDS + SKIPS)
    result = onboard.run("fz", p, FakeKeychain(), sets=["$.business.phone=555"], out=lambda *_: None)
    assert result["status"] == "incomplete" and result["missing"] == ["$.business.phone"]
    assert any("business.phone: not applied" in n for n in result["notes"])
    assert _raw(fresh)["business"]["name"] == FX["business"]["name"]  # the others were asked and kept


def test_three_bad_answers_leave_the_placeholder_and_move_on(fresh):
    answers = fx_answers()
    answers[1:1] = ["bad", "worse", "<still>"]
    answers.pop(4)  # the good phone is never reached: three tries used
    p = Scripted(answers + CREDS + SKIPS)
    result = onboard.run("fz", p, FakeKeychain(), out=lambda *_: None)
    assert result["missing"] == ["$.business.phone"]
    assert any("business.phone: left unfilled" in n for n in result["notes"])
    assert _raw(fresh)["business"]["site"] == FX["business"]["site"]  # asked after the phone gave up


def test_tokens_and_quote_round_trip():
    for key in ("plain", "with.dot", "it's", "back\\slash", "[br]", "a-b"):
        path = "$" + onboard._quote(key)
        assert onboard._tokens(path) == [key], path
    assert onboard._tokens("$.a[2]['k']") == ["a", 2, "k"]


def test_try_change_reports_an_unknown_key_and_does_not_confuse_prefixes(fresh):
    raw = _raw(fresh)
    _, problem = onboard.try_change(raw, lambda r: onboard.set_at(r, "$.nope", "x", create=True))
    assert problem and "nope" in problem
    new, problem = onboard.try_change(raw, lambda r: onboard.set_at(r, "$.business.name", FX["business"]["name"]))
    assert problem is None and new["business"]["name"] == FX["business"]["name"]


def test_a_rejected_optional_value_leaves_no_empty_parent(fresh):
    p = Scripted(fx_answers() + CREDS + ["bad id with spaces", "", ""])
    result = onboard.run("fz", p, FakeKeychain(), out=lambda *_: None)
    raw = _raw(fresh)
    assert "scripts_sheet_id" not in raw["accounts"]["google_ads"] and "site_audit" not in raw
    assert any("scripts_sheet_id: not set" in n and "Google Ads pull" in n for n in result["notes"])


def test_no_credential_stored_means_incomplete_and_exit_3(fresh, capsys):
    f = fresh.parent / "answers.json"
    f.write_text(json.dumps(fx_answer_map()))
    code = cli.main(["workspace", "init", "fz", "--no-prompt", "--answers", str(f), "--json"], keychain=FakeKeychain())
    assert code == EXIT_COULD_NOT_RUN
    out = capsys.readouterr().out
    data = json.loads(out)  # --json stdout stays pure JSON
    assert data["status"] == "incomplete" and data["credentials_missing"] == ["mseo.fz.wordpress"]


def test_the_secret_never_appears_in_any_output(fresh, capsys):
    lines = []
    p = Scripted(fx_answers() + ["", "", "editor", "s3cr3t-app-pw"] + SKIPS)
    result = onboard.run("fz", p, FakeKeychain(), out=lines.append)
    text = "\n".join(lines) + json.dumps(result) + capsys.readouterr().out + capsys.readouterr().err
    assert "s3cr3t-app-pw" not in text
    assert all(h for prompt, h in p.asked if "app_password" in prompt)


def test_ctrl_c_keeps_the_answers_typed_so_far(fresh):
    class Interrupting(Scripted):
        def ask(self, prompt, *, hidden=False):
            if not self.answers:
                raise KeyboardInterrupt
            return super().ask(prompt, hidden=hidden)

    with pytest.raises(KeyboardInterrupt):
        onboard.run("fz", Interrupting(fx_answers()[:3]), FakeKeychain(), out=lambda *_: None)
    raw = _raw(fresh)
    assert raw["business"]["name"] == FX["business"]["name"] and raw["business"]["site"] == FX["business"]["site"]


def test_all_string_answers_from_a_terminal(fresh):
    p = Scripted([str(a) for a in fx_answers()] + CREDS + SKIPS)
    result = onboard.run("fz", p, FakeKeychain(), out=lambda *_: None)
    assert result["status"] in ("ok", "checks_failed") and result["missing"] == []


# ---------------------------------------------------------------- First-customer v1.1.0 onboarding findings (2026-11-08)

def test_no_prompt_applies_every_given_answer_even_after_an_unanswered_one(fresh):
    """--set for a placeholder late in the file must be written even when an earlier placeholder has no answer."""
    late = "$.accounts.ga4.id"
    result = onboard.run("fz", onboard.NoPrompter(), FakeKeychain(), sets=[f"{late}={FX['accounts']['ga4']['id']}"],
                         out=lambda *_: None)
    assert _raw(fresh)["accounts"]["ga4"]["id"] == FX["accounts"]["ga4"]["id"]
    assert late not in result["missing"] and len(result["missing"]) == 18


def test_set_adds_an_account_source_the_template_does_not_carry(fresh):
    """Business Profile and Open-SEO are not in the template: --set must be able to add them, schema-checked."""
    bp, os_ = FX["accounts"]["business_profile"], FX["accounts"]["open_seo"]
    sets = [f"$.accounts.business_profile.id={bp['id']}", f"$.accounts.open_seo.id={os_['id']}",
            f"$.accounts.open_seo.adapter={os_['adapter']}"]
    result = onboard.run("fz", onboard.NoPrompter(), FakeKeychain(), sets=sets, out=lambda *_: None)
    acc = _raw(fresh)["accounts"]
    assert acc["business_profile"] == {"id": bp["id"]}
    assert acc["open_seo"] == {"id": os_["id"], "adapter": os_["adapter"]}
    assert not any("not applied" in n for n in result["notes"])


def test_a_new_account_with_a_bad_value_is_refused_and_leaves_no_empty_parent(fresh):
    result = onboard.run("fz", onboard.NoPrompter(), FakeKeychain(), sets=["$.accounts.open_seo.adapter=nope"],
                         out=lambda *_: None)
    assert "open_seo" not in _raw(fresh)["accounts"]
    assert any("open_seo.adapter: not applied" in n for n in result["notes"])


def test_set_refuses_a_new_account_source_the_framework_does_not_pull(fresh):
    """create=True must not turn a typo (ga5 for ga4) into a new account source."""
    result = onboard.run("fz", onboard.NoPrompter(), FakeKeychain(), sets=["$.accounts.ga5.id=123"],
                         out=lambda *_: None)
    assert "ga5" not in _raw(fresh)["accounts"]
    assert any("ga5" in n and "not applied" in n for n in result["notes"])


# ---------------------------------------------------------------- onboarding changes (2026-11-11)

def _wording_run(fresh, wording_answers, sets=()):
    answers = fx_answers()
    i = answers.index(f"/{NEVER}/")
    answers[i:i + 3] = wording_answers
    p = Scripted(answers + CREDS + SKIPS)
    result = onboard.run("fz", p, FakeKeychain(), sets=sets, out=lambda *_: None)
    return result, p, _raw(fresh)["content"]["wording"]


def test_cms_site_is_copied_from_business_site_and_not_asked(fresh):
    p = Scripted(fx_answers() + CREDS + SKIPS)
    result = onboard.run("fz", p, FakeKeychain(), out=lambda *_: None)
    assert result["missing"] == []
    assert not any(a.startswith("cms.site") for a, _ in p.asked)
    assert _raw(fresh)["cms"]["site"] == FX["business"]["site"]


def test_wording_takes_several_plain_phrases_each_with_an_optional_replacement(fresh):
    result, _, wording = _wording_run(fresh, ["free estimate", "complimentary estimate", "Painless", "", "#1 shop", "top-rated shop", ""])
    assert result["missing"] == []
    assert wording["never"] == [r"\bfree\s+estimate\b", r"\bPainless\b", r"\#1\s+shop\b"]
    assert wording["always"] == {r"\bfree\s+estimate\b": "complimentary estimate", r"\#1\s+shop\b": "top-rated shop"}


def test_wording_can_be_left_empty(fresh):
    result, _, wording = _wording_run(fresh, [""])
    assert result["missing"] == [] and wording == {"never": [], "always": {}}


def test_wording_refuses_a_bad_regex_and_a_duplicate_and_asks_again(fresh):
    result, p, wording = _wording_run(fresh, ["/free (estimate/", "painless", "", "Painless", "", ""])
    assert wording["never"] == [r"\bpainless\b"]  # the regex was refused; "Painless" is the same rule (any case)
    assert result["missing"] == []
    asked = [a for a, _ in p.asked if a.startswith("content.wording.never")]
    assert len(asked) == 4  # bad regex, painless, the duplicate, Enter


def test_answers_file_can_give_several_wording_rules(fresh, tmp_path):
    answers = {k: v for k, v in fx_answer_map().items() if not k.startswith("$.content.wording")}
    answers["$.content.wording"] = {"never": [r"\bpainless\b", NEVER], "always": {NEVER: "complimentary estimate"}}
    f = tmp_path / "answers.json"
    f.write_text(json.dumps(answers))
    result = onboard.run("fz", Scripted(CREDS + SKIPS), FakeKeychain(), answers_file=f, out=lambda *_: None)
    assert result["missing"] == []
    assert _raw(fresh)["content"]["wording"] == answers["$.content.wording"]


def test_the_wordpress_credential_can_be_skipped(fresh):
    kc = FakeKeychain()
    p = Scripted(fx_answers() + ["n"] + SKIPS)
    result = onboard.run("fz", p, kc, out=lambda *_: None)
    assert result["credentials_missing"] == ["mseo.fz.wordpress"] and not kc.items
    assert not any(h for _, h in p.asked)  # no password prompt after a skip
    assert any("skipped" in n and "mseo secret set --workspace fz --source wordpress" in n for n in result["notes"])
    assert not p.answers  # the optional questions were still asked


# ---------------------------------------------------------------- init asks for everything a pull needs (2026-11-12)

def test_the_template_carries_a_weekly_token_budget():
    """doctor requires budget.weekly_tokens and init cannot ask for an integer, so the template sets a default."""
    assert isinstance(TEMPLATE["budget"]["weekly_tokens"], int) and TEMPLATE["budget"]["weekly_tokens"] >= 1


def test_skipping_the_ads_sheet_is_named_as_a_pull_blocker(fresh):
    p = Scripted(fx_answers() + CREDS + SKIPS)
    result = onboard.run("fz", p, FakeKeychain(), out=lambda *_: None)
    assert any("scripts_sheet_id" in a and "needed" in a for a, _ in p.asked)
    assert any("scripts_sheet_id" in n and "Google Ads pull" in n for n in result["notes"])


def test_chrome_profile_downloads_are_pointed_at_the_inbox_when_accepted(fresh):
    calls = []
    setup = lambda ws: calls.append(ws.slug) or {"changed": True, "message": "set it"}  # noqa: E731
    p = Scripted(fx_answers() + CREDS + SKIPS + [""])
    result = onboard.run("fz", p, FakeKeychain(), profile_setup=setup, out=lambda *_: None)
    assert calls == ["fz"] and not p.answers
    assert result["profile"] == "set it"


def test_chrome_profile_step_can_be_skipped_or_report_why_it_did_not_run(fresh):
    calls = []
    setup = lambda ws: calls.append(ws.slug) or {"changed": False, "message": "quit Chrome and run this again"}  # noqa: E731
    skipped = onboard.run("fz", Scripted(fx_answers() + CREDS + SKIPS + ["n"]), FakeKeychain(), profile_setup=setup,
                          out=lambda *_: None)
    assert calls == [] and any("mseo identity profile --workspace fz" in n for n in skipped["notes"])
    kc = FakeKeychain({("mseo.fz.wordpress", "fz"): {"site": FX["cms"]["site"], "user": "u", "app_password": "p"}})
    blocked = onboard.run("fz", Scripted(SKIPS + [""]), kc, profile_setup=setup, out=lambda *_: None)
    assert calls == ["fz"] and any("quit Chrome" in n for n in blocked["notes"])


# ---------------------------------------------------------------- --unset

OVERRIDE = {"email": "operator@agency.example", "chrome_profile": "Default", "allow_shared": True,
            "temporary": True, "until": "grant lands"}


def test_unset_removes_an_optional_field(fresh):
    raw = _raw(fresh)
    raw["accounts"]["google_ads"]["identity_override"] = OVERRIDE
    (fresh / "customer.json").write_text(json.dumps(raw))
    cli.main(["workspace", "init", "fz", "--no-prompt", "--unset", "$.accounts.google_ads.identity_override"],
             keychain=FakeKeychain())
    assert "identity_override" not in _raw(fresh)["accounts"]["google_ads"]


def test_unset_refuses_a_required_field(fresh, capsys):
    raw = _raw(fresh)
    cli.main(["workspace", "init", "fz", "--no-prompt", "--unset", "$.business"], keychain=FakeKeychain())
    assert _raw(fresh)["business"] == raw["business"]
    assert "$.business: not removed" in capsys.readouterr().err


def test_unset_of_a_missing_field_says_so(fresh, capsys):
    cli.main(["workspace", "init", "fz", "--no-prompt", "--unset", "$.accounts.google_ads.nothing_here"],
             keychain=FakeKeychain())
    assert "$.accounts.google_ads.nothing_here: not removed (no such field)" in capsys.readouterr().err
