"""customer.json v1: what the schema accepts and rejects, and the defaults the loader fills."""

import datetime as dt
import json

import pytest

from mseo import workspace
from mseo.workspace import ConfigInvalid
from tests.conftest import FX, SYNTHETIC, edit_config


@pytest.mark.parametrize("slug", ["fx", "fy"])
def test_synthetic_workspaces_validate(root, slug):
    ws = workspace.open(slug)
    assert ws.config["slug"] == slug


def _rejects(root, change, where):
    edit_config(root, "fx", change)
    with pytest.raises(ConfigInvalid) as exc:
        workspace.open("fx")
    assert where in str(exc.value), str(exc.value)
    return str(exc.value)


def test_unknown_top_level_field(root):
    _rejects(root, lambda c: c.update(drive={"data_folder": "x"}), "drive")


def test_unknown_nested_field(root):
    _rejects(root, lambda c: c["business"].update(fax="1"), "$.business")


def test_missing_required_field_names_its_path(root):
    _rejects(root, lambda c: c["business"].pop("phone"), "$.business")


def test_wrong_type(root):
    _rejects(root, lambda c: c["local_research"].update(radius_miles="ten"), "$.local_research.radius_miles")


def test_comment_keys_are_allowed_at_every_level(root):
    def change(c):
        c["_paths"] = "anything"
        c["business"]["_confirmed"] = "2026-11-02"
        c["content"]["_denylist_note"] = {"free": "form"}
    edit_config(root, "fx", change)
    workspace.open("fx")


def test_placeholder_values_are_rejected(root):
    _rejects(root, lambda c: c["business"].update(name="<Business name>"), "$.business.name")


def test_phone_shape(root):
    digits = "".join(ch for ch in FX["business"]["phone"] if ch.isdigit())
    _rejects(root, lambda c: c["business"].update(phone=".".join([digits[:3], digits[3:6], digits[6:]])), "$.business.phone")
    edit_config(root, "fx", lambda c: c["business"].update(phone="+1" + digits))
    workspace.open("fx")


def test_site_must_be_https(root):
    _rejects(root, lambda c: c["business"].update(site=FX["business"]["site"].replace("https", "http")), "$.business.site")


def test_brand_terms_need_at_least_one_valid_regex(root):
    _rejects(root, lambda c: c["business"].update(brand_terms=[]), "$.business.brand_terms")
    _rejects(root, lambda c: c["business"].update(brand_terms=["(unclosed"]), "$.business.brand_terms")


def test_identity_needs_a_chrome_profile(root):
    _rejects(root, lambda c: c["identity"].pop("chrome_profile"), "$.identity")


def test_cms_site_must_equal_business_site_unless_allowed(root):
    _rejects(root, lambda c: c["cms"].update(site="https://elsewhere.test"), "cms.site")
    edit_config(root, "fx", lambda c: c["cms"].update(allow_other_site=True))
    workspace.open("fx")


def test_slug_must_equal_folder_name(root):
    _rejects(root, lambda c: c.update(slug="fy"), "slug")


def test_unknown_schema_version(root):
    _rejects(root, lambda c: c.update(schema_version="customer/9"), "customer/9")
    _rejects(root, lambda c: c.update(schema_version="partner/1"), "schema_version")


def test_bad_timezone(root):
    _rejects(root, lambda c: c.update(timezone="Mars/Olympus"), "$.timezone")


def test_posting_slot_shape(root):
    _rejects(root, lambda c: c["posting"].update(business_profile_slots=["10:00"]), "$.posting.business_profile_slots")


def test_workspace_relative_file_paths_cannot_escape(root):
    _rejects(root, lambda c: c["files"].update(facts="../fy/facts.json"), "files.facts")
    _rejects(root, lambda c: c["files"].update(facts="/etc/passwd"), "files.facts")


def test_unreadable_json(root):
    (root / "fx" / "customer.json").write_text("{not json")
    with pytest.raises(ConfigInvalid):
        workspace.open("fx")


def test_defaults_are_filled(root):
    edit_config(root, "fy", lambda c: c["accounts"]["google_ads"].pop("adapter"))  # fy ships on api; test the default
    ws = workspace.open("fy")
    assert ws.config["files"]["facts"] == "facts.json"
    assert ws.config["files"]["wp_posts"] == "data/wp_posts.json"
    assert ws.config["local_research"]["sources"] == "local_sources.json"
    assert ws.config["cms"]["allow_other_site"] is False
    assert ws.config["accounts"]["google_ads"]["adapter"] == "browser"
    assert ws.config["accounts"]["google_ads"]["enabled"] is True
    assert ws.config["content"]["denylist_claims"]


def test_enabled_sources(root):
    assert workspace.open("fy").enabled_sources() == ["ga4", "google_ads"]


def test_identifying_fields_are_marked():
    schema = json.loads((SYNTHETIC.parent.parent / "mseo" / "schema" / "customer.v2.json").read_text())
    marked = workspace.identifying_paths(schema)
    for path in ("business.name", "business.phone", "business.site", "business.brand_terms[]",
                 "locations[].address", "locations[].footer", "accounts.*.id", "cms.site"):
        assert path in marked, marked
    assert "content.topic_bank[]" not in marked


def test_every_unfilled_placeholder_is_listed_in_file_order(root):
    def many(c):
        c["business"].update(name="<Business name>", phone="<(NNN) NNN-NNNN>")
        c["cms"].update(site="<https://site>")
    edit_config(root, "fx", many)
    with pytest.raises(workspace.ConfigInvalid) as e:
        workspace.open("fx")
    msg = str(e.value)
    assert msg.startswith("customer.json: 3 value(s) still need filling in")
    lines = msg.splitlines()[1:-1]  # the last line names the command that fills them
    assert msg.splitlines()[-1] == "run: mseo workspace init fx"
    assert lines == ["  $.business.name: replace the <...> placeholder",
                     "  $.business.phone: replace the <...> placeholder",
                     "  $.cms.site: replace the <...> placeholder"], lines
    assert "should not be valid" not in msg


# ------------------------------------------------------------------ run and outcome records (weekly resilience, Stage A)

def _run_record(**over):
    from mseo.run import record

    now = dt.datetime(2026, 11, 9, 14, 0, tzinfo=dt.timezone.utc)
    base = dict(run_id=record.new_run_id("business_profile", now=now, rand="beef"), workspace="fx",
                source="business_profile", adapter="browser", identity="agent@fx.example", period=None,
                account_id_expected="1", account_id_seen=None, seen_via="none", status="no_access",
                complete={"value": False, "reason": "no_access"}, files=[], started=now, finished=now,
                error="no Manager grant", failure_class="no_access")
    base.update(over)
    return record.build(**base)


def test_a_run_record_carries_a_failure_class_and_no_access():
    from mseo.run import record

    rec = _run_record()
    assert rec["status"] == "no_access" and rec["failure_class"] == "no_access"
    assert "no_access" in record.FAILED and "no_access" in record.STATUSES
    with pytest.raises(record.RecordInvalid):
        _run_record(failure_class="seal_blocked")  # job-level classes never go into a record


def test_an_old_run_record_without_a_failure_class_still_loads(tmp_path):
    from mseo.run import record

    rec = _run_record(status="error", failure_class=None, error="boom", complete={"value": False, "reason": "error"})
    assert "failure_class" not in rec
    record.write(tmp_path, rec)
    assert record.load(tmp_path / "record.json") == rec


def test_an_old_run_record_without_fallback_fields_still_loads(tmp_path):
    """Records written before API-first have no fallback_reason; they keep loading as evidence."""
    from mseo.run import record

    rec = _run_record()
    assert "fallback_reason" not in rec
    record.write(tmp_path, rec)
    assert record.load(tmp_path / "record.json") == rec


def test_the_run_schema_knows_fallback_reason_and_fallback_used():
    from mseo.run import record

    schema = json.loads((record.SCHEMA_DIR / "run.v2.json").read_text())
    assert schema["properties"]["fallback_reason"]["enum"] == ["api_disabled", "quota", None]
    assert "fallback_reason" not in schema["required"]
    assert "fallback_used" in schema["properties"]["failure_class"]["enum"]


def test_the_outcome_schema_knows_the_api_first_classes_and_job_detail():
    from mseo.run import record

    schema = json.loads((record.SCHEMA_DIR / "outcome.v1.json").read_text())
    assert schema["$id"] == "mseo.outcome/1"
    assert {"precheck_failed", "stale_required", "fallback_used"} <= set(
        schema["properties"]["sources"]["additionalProperties"]["enum"])
    assert "job_detail" in schema["properties"] and "job_detail" not in schema["required"]


def test_job_ids_name_their_kind():
    from mseo.run import outcome

    now = dt.datetime(2026, 11, 9, 14, 0, tzinfo=dt.timezone.utc)
    for kind in ("weekly", "monthly", "test"):
        job = outcome.new_job_id(kind=kind, now=now, rand="c0de")
        assert job == f"20261109T140000Z-{kind}-c0de"
        assert outcome.job_of({"job_id": job}) == kind
        _run_record(job_id=job)
    with pytest.raises(ValueError):
        outcome.new_job_id(kind="daily")


def test_an_outcome_with_sources_and_a_monthly_id_validates(tmp_path):
    from mseo.run import outcome, record

    now = dt.datetime(2026, 11, 9, 14, 0, tzinfo=dt.timezone.utc)
    common = dict(workspace="fx", scheduled_for=None, started=now, finished=now, run_ids=[], identity_check={},
                  identity_shared=False, usage=None, error=None)
    out = outcome.build(job_id=outcome.new_job_id(kind="monthly", now=now), status="partial", month="2026-11", todo=3,
                        sources={"_job": "after_step_failed"}, **common)
    outcome.write(tmp_path, out)
    assert outcome.load(tmp_path / f"{out['job_id']}.json") == out
    weekly = outcome.build(job_id=outcome.new_job_id(now=now), status="ok", **common)
    assert "sources" not in weekly and "month" not in weekly and "todo" not in weekly  # old shape unchanged
    with pytest.raises(record.RecordInvalid):
        outcome.build(job_id=outcome.new_job_id(now=now), status="partial", sources={"ga4": None}, **common)
    with pytest.raises(record.RecordInvalid):
        outcome.build(job_id=outcome.new_job_id(now=now), status="partial", month="2026-1", **common)
    with pytest.raises(record.RecordInvalid):
        outcome.build(job_id=outcome.new_job_id(now=now), status="partial", todo=-1, **common)
