"""The sealed settings deny the operator's config folder (approved monthly reports, approval and signing records,
alerts.toml with the heartbeat URL) and the LaunchAgents folder (every workspace's job plists): both hold every
customer's data, and none of it is the agent's (security audit 2026-12-04, the Medium finding)."""

from __future__ import annotations

from pathlib import Path

from tests.deny_list import as_deny_list, v2_settings  # noqa: F401
from mseo import seal


def _denies(settings: dict, folder: Path) -> bool:
    reads = settings["sandbox"]["filesystem"]["denyRead"]
    rules = settings["permissions"]["deny"]
    return str(folder) in reads and f"Read(/{folder}/**)" in rules and f"Edit(/{folder}/**)" in rules


def test_settings_deny_the_operator_config_folder(root, tmp_path):
    s = seal.generate_settings("fx", root, framework=Path("/opt/mseo"), python=Path("/opt/python"), home=tmp_path)
    assert _denies(s, tmp_path / ".config" / "mseo")


def test_settings_deny_the_launch_agents_folder(root, tmp_path):
    s = seal.generate_settings("fx", root, framework=Path("/opt/mseo"), python=Path("/opt/python"), home=tmp_path)
    assert _denies(s, tmp_path / "Library" / "LaunchAgents")


def test_a_linked_config_folder_is_denied_in_both_spellings(root, tmp_path):
    real = tmp_path / "dotfiles" / "mseo"
    real.mkdir(parents=True)
    (tmp_path / ".config").mkdir()
    (tmp_path / ".config" / "mseo").symlink_to(real)
    s = seal.generate_settings("fx", root, framework=Path("/opt/mseo"), python=Path("/opt/python"), home=tmp_path)
    assert _denies(s, tmp_path / ".config" / "mseo") and _denies(s, real.resolve())


def test_the_pull_settings_carry_the_config_deny(root, tmp_path):
    base = seal.generate_settings("fx", root, framework=Path("/opt/mseo"), python=Path("/opt/python"), home=tmp_path)
    assert _denies(seal.generate_pull_settings(base), tmp_path / ".config" / "mseo")


def test_adopting_a_new_sibling_keeps_the_config_deny(root, tmp_path):
    old = seal.generate_settings("fx", root, framework=Path("/opt/mseo"), python=Path("/opt/python"), home=tmp_path)
    roots = seal._spellings(root)
    old = v2_settings(old, ["fy"], roots)  # only a deny-list (/2) seal names siblings
    new = seal._swap_sibling_rules(old, seal._sibling_rules(["fy"], roots), seal._sibling_rules(["fy", "fz"], roots))
    assert new is not None and _denies(new, tmp_path / "Library" / "LaunchAgents")


# ---------------------------------------------------------------- review of PR 72: the real seal path

import json  # noqa: E402

from mseo.ads import batch  # noqa: E402
from tests.test_seal import chrome_state, sealed  # noqa: E402,F401  (fixture)


def _sealed_settings(root) -> dict:
    return json.loads((root / "fx" / ".claude" / "settings.json").read_text())


def test_the_seal_denies_the_operators_real_home_even_with_another_HOME(root, chrome_state, monkeypatch, tmp_path):
    real, fake = tmp_path / "real-home", tmp_path / "fake-home"
    real.mkdir(), fake.mkdir()
    monkeypatch.setattr(batch, "operator_home", lambda: real)
    monkeypatch.setenv("HOME", str(fake))
    sealed(root, chrome_state)
    s = _sealed_settings(root)
    for home in (real, fake):
        assert _denies(s, home / ".config" / "mseo") and _denies(s, home / "Library" / "LaunchAgents")


def test_the_seal_denies_overridden_alerts_delivery_and_launch_agents(root, chrome_state, monkeypatch, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    monkeypatch.setenv("MSEO_ALERTS_CONFIG", str(elsewhere / "alerts.toml"))
    monkeypatch.setenv("MSEO_DELIVERY_CONFIG", str(elsewhere / "delivery.toml"))
    monkeypatch.setenv("MSEO_LAUNCH_AGENTS", str(elsewhere / "agents"))
    sealed(root, chrome_state)
    s = _sealed_settings(root)
    for path in ("alerts.toml", "delivery.toml", "agents"):
        assert str(elsewhere / path) in s["sandbox"]["filesystem"]["denyRead"], path


def test_a_seal_made_before_the_config_deny_reports_re_seal(root, chrome_state):
    ws, result = sealed(root, chrome_state)
    assert result.code == 0 and seal.check_seal(ws) == []
    as_deny_list(ws)  # an allow-list seal denies the home folder, which holds both
    path = root / "fx" / ".claude" / "settings.json"
    old = json.loads(path.read_text())
    keep = lambda p: not any(d in p for d in (".config/mseo", "Library/LaunchAgents"))  # noqa: E731
    old["sandbox"]["filesystem"]["denyRead"] = [p for p in old["sandbox"]["filesystem"]["denyRead"] if keep(p)]
    old["permissions"]["deny"] = [r for r in old["permissions"]["deny"] if keep(r)]
    path.write_text(json.dumps(old))
    record_path = root / "fx" / ".mseo" / "seal.json"
    record = json.loads(record_path.read_text())
    record["settings_sha256"] = seal.sha256_file(path)  # as if sealed by 1.2.0: the hash matches the old file
    record_path.write_text(json.dumps(record))
    problems = seal.check_seal(ws)
    assert any(".config/mseo" in p and "re-seal" in p for p in problems), problems


def _strip_operator_denies(root) -> None:
    """Rewrite the sealed settings as 1.2.0 wrote them (no operator-folder denies), keeping the hash in step."""
    path = root / "fx" / ".claude" / "settings.json"
    old = json.loads(path.read_text())
    keep = lambda p: not any(d in p for d in (".config/mseo", "Library/LaunchAgents"))  # noqa: E731
    old["sandbox"]["filesystem"]["denyRead"] = [p for p in old["sandbox"]["filesystem"]["denyRead"] if keep(p)]
    old["permissions"]["deny"] = [r for r in old["permissions"]["deny"] if keep(r)]
    path.write_text(json.dumps(old))
    record_path = root / "fx" / ".mseo" / "seal.json"
    record = json.loads(record_path.read_text())
    record["settings_sha256"] = seal.sha256_file(path)
    record_path.write_text(json.dumps(record))


def test_an_override_set_after_the_seal_stales_it(root, chrome_state, monkeypatch, tmp_path):
    ws, _ = sealed(root, chrome_state)
    moved = tmp_path / "moved" / "delivery.toml"
    monkeypatch.setenv("MSEO_DELIVERY_CONFIG", str(moved))
    problems = seal.check_seal(ws)
    assert any(str(moved) in p and "re-seal" in p for p in problems), problems


def test_an_override_inside_a_denied_folder_does_not_stale_the_seal(root, chrome_state, monkeypatch, tmp_path):
    real = tmp_path / "real-home"
    real.mkdir()
    monkeypatch.setattr(batch, "operator_home", lambda: real)
    ws, _ = sealed(root, chrome_state)
    monkeypatch.setenv("MSEO_ALERTS_CONFIG", str(real / ".config" / "mseo" / "other-alerts.toml"))
    assert seal.check_seal(ws) == []


def test_a_HOME_changed_after_the_seal_stales_it(root, chrome_state, monkeypatch, tmp_path):
    ws, _ = sealed(root, chrome_state)
    other = tmp_path / "other-home"
    other.mkdir()
    monkeypatch.setenv("HOME", str(other))
    problems = seal.check_seal(ws)
    assert any(str(other / ".config" / "mseo") in p for p in problems), problems


def test_a_file_override_is_denied_as_a_file_too(root, chrome_state, monkeypatch, tmp_path):
    alerts = tmp_path / "elsewhere" / "alerts.toml"
    monkeypatch.setenv("MSEO_ALERTS_CONFIG", str(alerts))
    sealed(root, chrome_state)
    rules = _sealed_settings(root)["permissions"]["deny"]
    assert f"Read(/{alerts})" in rules and f"Edit(/{alerts})" in rules


def test_adding_a_customer_does_not_re_sign_a_seal_made_before_the_config_deny(root, chrome_state):
    ws, _ = sealed(root, chrome_state)
    as_deny_list(ws)
    _strip_operator_denies(root)
    (root / "acme-dental").mkdir()
    got = seal.adopt_siblings(ws)
    assert not got["adopted"] and "re-seal" in got["why"], got


def test_a_seal_whose_file_override_lacks_the_bare_rule_reports_re_seal(root, chrome_state, monkeypatch, tmp_path):
    alerts = tmp_path / "elsewhere" / "alerts.toml"
    monkeypatch.setenv("MSEO_ALERTS_CONFIG", str(alerts))
    ws, _ = sealed(root, chrome_state)
    path = root / "fx" / ".claude" / "settings.json"
    old = json.loads(path.read_text())
    old["permissions"]["deny"] = [r for r in old["permissions"]["deny"] if r not in (f"Read(/{alerts})", f"Edit(/{alerts})")]
    path.write_text(json.dumps(old))  # as 1.2.0 wrote it: only Read(/…/alerts.toml/**), which misses the file
    record_path = root / "fx" / ".mseo" / "seal.json"
    record = json.loads(record_path.read_text())
    record["settings_sha256"] = seal.sha256_file(path)
    record_path.write_text(json.dumps(record))
    problems = seal.check_seal(ws)
    assert any(str(alerts) in p and "re-seal" in p for p in problems), problems
