"""The validation workspace's goldens (design api-first-automation, items 26 and 27).

The tests marked `customer_validation` run only on the Mac, against the real validation workspace whose folder the
environment variable MSEO_VALIDATION_WORKSPACE names, and only when asked for:

    MSEO_VALIDATION_WORKSPACE=<workspace folder> uv run pytest -m customer_validation

Without the variable each of them skips. They prove, on the real customer:
  * `sources.check_config` finds nothing (the seal would pass)
  * every enabled source with a Google API adapter is on `adapter: api`
  * every stored week file (`data/weeks/<W>.json`, the goldens) is rebuilt by `week.assemble` from the stored run
    records as they stood when it was assembled
  * every file an ok run record lists still matches its sha256
  * the offline section of `mseo client validate` (the seal's config rules) passes; its doctor section and the Ads
    write probe need the Keychain and the network, so they stay a manual check (`mseo client validate --workspace`)

They are read-only: the workspace is copied once into a temp folder and every check runs on the copy, and the last
test proves the original was left as it was. The unmarked tests at the bottom run in every default run: they prove
the marker is deselected by default, that the marked tests skip cleanly without the variable, and that the same
checks pass on a synthetic copy of fx and catch a golden or a run file that was changed.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from unittest import mock

import pytest

from mseo import client_cli, sources, week, workspace
from mseo.fsutil import sha256_file
from mseo.run import record as record_mod
from tests.conftest import FRAMEWORK, FX
from tests.fakes import FakeKeychain

ENV = "MSEO_VALIDATION_WORKSPACE"
MARKER = "customer_validation"
SKIP_REASON = f"{ENV} is not set: point it at the validation workspace folder to run the {MARKER} tests"
STAMP = "%Y-%m-%dT%H:%M:%SZ"
FREE_TEXT = ("reason",)  # a gap's wording may be reworded between releases; its status and class may not


# ---------------------------------------------------------------- the checks (shared by both halves of this file)

def google_sources_off_api(ws) -> list[str]:
    """Enabled sources with a Google API adapter that are not on `adapter: api` (or that set `api: false`)."""
    accounts = ws.config["accounts"]
    out = []
    for name in ws.enabled_sources():
        if not sources.has_api(name):
            continue
        acct = accounts.get(name) or {}
        if acct.get("adapter") != "api" or acct.get("api") is False:
            out.append(f"{name}: adapter={acct.get('adapter')!r} api={acct.get('api', True)!r}")
    return out


def tampered_run_files(ws) -> list[str]:
    """Every file an ok run record lists that is missing or no longer matches its sha256."""
    out = []
    for rec in record_mod.load_all(ws, status=record_mod.OK):
        for entry in rec["files"]:
            path = ws.path("data", "runs", rec["run_id"], entry["path"])
            if not path.is_file():
                out.append(f"{rec['run_id']}/{entry['path']}: missing")
            elif sha256_file(path) != entry["sha256"]:
                out.append(f"{rec['run_id']}/{entry['path']}: sha256 differs from the record")
    return out


def _comparable(entry: dict) -> dict:
    return {k: v for k, v in entry.items() if k not in FREE_TEXT}


def _records_as_of(stamp: str):
    """Patch record.load_all so a rebuild sees only the records that had started by `stamp` (a week file is a
    snapshot: a later pull of the same week must not count against it)."""
    real = record_mod.load_all

    def as_of(ws, *, status=None):
        return [r for r in real(ws, status=status) if r["started"] <= stamp]

    return mock.patch.object(record_mod, "load_all", as_of)


def golden_mismatches(ws) -> tuple[list[str], list[str]]:
    """(weeks checked, problems). Each stored week file is rebuilt with its own job_id and assembled time from the
    records of that moment, then compared source by source. The stored file is put back as it was."""
    folder = ws.path("data", "weeks")
    checked, problems = [], []
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        text = path.read_text(encoding="utf-8")
        try:
            stored = json.loads(text)
            record_mod.check_schema("week.v1.json", stored)
        except (ValueError, record_mod.RecordInvalid) as exc:
            problems.append(f"{path.name}: the stored week file is not a valid mseo.week/1 file ({exc})")
            continue
        checked.append(stored["week"])
        moment = dt.datetime.strptime(stored["assembled"], STAMP).replace(tzinfo=dt.timezone.utc)
        try:
            with _records_as_of(stored["assembled"]):
                again = week.assemble(ws, stored["week"], now=moment, job_id=stored.get("job_id"))
        finally:
            path.write_text(text, encoding="utf-8")
        for key in ("workspace", "week", "period", "job_id", "pulled_on"):
            if stored.get(key) != again.get(key):
                problems.append(f"{path.name}: {key} stored {stored.get(key)!r}, rebuilt {again.get(key)!r}")
        for name in sorted(set(stored["sources"]) | set(again["sources"])):
            was, now = stored["sources"].get(name), again["sources"].get(name)
            if was is None or now is None:
                problems.append(f"{path.name}: {name} is only in the {'rebuilt' if was is None else 'stored'} file")
            elif _comparable(was) != _comparable(now):
                problems.append(f"{path.name}: {name} stored {_comparable(was)!r}, rebuilt {_comparable(now)!r}")
    return checked, problems


def config_section(ws) -> list[dict]:
    """The failing lines of `mseo client validate`'s config section (the part that needs no Keychain or network)."""
    return [c for c in client_cli.config_checks(ws) if not c["ok"]]


# ---------------------------------------------------------------- the validation workspace (marked, Mac only)

def _snapshot(folder: Path) -> dict[str, tuple[int, int]]:
    return {str(p.relative_to(folder)): (p.lstat().st_size, p.lstat().st_mtime_ns)
            for p in sorted(folder.rglob("*")) if p.is_file() or p.is_symlink()}


@pytest.fixture(scope="module")
def validation_copy(tmp_path_factory):
    """(original folder, its snapshot, the temp root holding a copy, slug). Skips when the variable is unset."""
    value = os.environ.get(ENV, "").strip()
    if not value:
        pytest.skip(SKIP_REASON)
    original = Path(value).expanduser().resolve()
    if not (original / workspace.CONFIG_FILE).is_file():
        pytest.fail(f"{ENV} names {original}, which has no {workspace.CONFIG_FILE}")
    slug = json.loads((original / workspace.CONFIG_FILE).read_text(encoding="utf-8"))["slug"]
    before = _snapshot(original)
    root = tmp_path_factory.mktemp("validation-root")
    shutil.copytree(original, root / slug, symlinks=True)
    return original, before, root, slug


@pytest.fixture
def vws(validation_copy, monkeypatch):
    """The opened copy of the validation workspace, with an empty Keychain (no check here reads a credential)."""
    _, _, root, slug = validation_copy
    monkeypatch.setenv("MSEO_WORKSPACES", str(root))
    monkeypatch.chdir(root)
    return workspace.open(slug, cwd=root, keychain=FakeKeychain())


@pytest.mark.customer_validation
def test_validation_config_has_no_seal_problems(vws):
    assert sources.check_config(vws) == []


@pytest.mark.customer_validation
def test_validation_google_sources_are_on_the_api(vws):
    assert [s for s in vws.enabled_sources() if sources.has_api(s)], "no enabled Google API source to check"
    assert google_sources_off_api(vws) == []


@pytest.mark.customer_validation
def test_validation_run_record_files_match_their_hashes(vws):
    assert record_mod.load_all(vws, status=record_mod.OK), "the validation workspace has no ok run record"
    assert tampered_run_files(vws) == []


@pytest.mark.customer_validation
def test_validation_goldens_reproduce_from_the_run_records(vws):
    checked, problems = golden_mismatches(vws)
    assert checked, "the validation workspace has no stored week file (data/weeks/<W>.json) to reproduce"
    assert problems == []


@pytest.mark.customer_validation
def test_validation_client_validate_config_section_passes(vws):
    assert config_section(vws) == []


@pytest.mark.customer_validation
def test_validation_workspace_was_left_unchanged(validation_copy):
    """Runs last: the original folder holds the same files, sizes and modification times as before the copy."""
    original, before, _, _ = validation_copy
    assert _snapshot(original) == before


# ---------------------------------------------------------------- default runs (no marker)

def _marked_tests() -> list[str]:
    return sorted(name for name, fn in globals().items() if name.startswith("test_") and callable(fn)
                  and any(m.name == MARKER for m in getattr(fn, "pytestmark", [])))


def _pytest(*args: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k != ENV}
    return subprocess.run([sys.executable, "-m", "pytest", __file__, "-p", "no:cacheprovider", "-q", *args],
                          cwd=FRAMEWORK, env=env, capture_output=True, text=True, timeout=120)


def test_pyproject_registers_the_marker_and_excludes_it_by_default():
    options = tomllib.loads((FRAMEWORK / "pyproject.toml").read_text())["tool"]["pytest"]["ini_options"]
    assert any(m.startswith(f"{MARKER}:") for m in options["markers"])
    assert options["addopts"] == "-m 'not mac_live and not customer_validation'"


def test_default_run_deselects_every_marked_test():
    marked = _marked_tests()
    assert len(marked) == 6
    out = _pytest("--collect-only")
    assert out.returncode == 0, out.stdout + out.stderr
    assert f"{len(marked)} deselected" in out.stdout
    assert not any(name in out.stdout for name in marked)


def test_marked_tests_skip_cleanly_without_the_variable():
    out = _pytest("-m", MARKER, "-rs")
    assert out.returncode == 0, out.stdout + out.stderr
    assert f"{len(_marked_tests())} skipped" in out.stdout and "failed" not in out.stdout
    assert f"{ENV} is not set" in out.stdout


# A synthetic validation workspace: a copy of fx with one API pull of the week and the week file built from it.
W = "2026-W44"
NOW = dt.datetime(2026, 11, 7, 16, 0, tzinfo=dt.timezone.utc)
SC_ROWS = [{"date": "2026-10-26", "clicks": 2, "impressions": 100, "ctr": 0.02, "position": 10.0},
           {"date": "2026-10-27", "clicks": 3, "impressions": 300, "ctr": 0.01, "position": 20.0}]


def _api_pull(ws, started: dt.datetime, rows: list[dict]) -> str:
    run_id = record_mod.new_run_id("search_console", now=started)
    folder = ws.path("data", "runs", run_id)
    folder.mkdir(parents=True)
    lines = [",".join(rows[0])] + [",".join(str(v) for v in r.values()) for r in rows]
    (folder / "dates.csv").write_text("\n".join(lines) + "\n")
    files = [{"path": "dates.csv", "sha256": sha256_file(folder / "dates.csv"), "rows": len(rows), "truncated": False}]
    expected = ws.account("search_console")
    rec = record_mod.build(run_id=run_id, workspace=ws.slug, source="search_console", adapter="api", identity=None,
                           period=record_mod.week_period(W, ws.config["timezone"]), account_id_expected=expected,
                           account_id_seen=expected, seen_via="api:searchanalytics", status="ok",
                           complete={"value": True, "reason": None}, files=files, started=started, finished=started)
    record_mod.write(folder, rec)
    return run_id


@pytest.fixture
def synthetic(root):
    ws = workspace.open("fx", keychain=FakeKeychain())
    run_id = _api_pull(ws, NOW, SC_ROWS)
    week.assemble(ws, W, now=NOW + dt.timedelta(minutes=5))
    return ws, run_id


def test_the_checks_pass_on_a_synthetic_validation_workspace(synthetic):
    ws, _ = synthetic
    assert sources.check_config(ws) == []
    assert google_sources_off_api(ws) == []
    assert tampered_run_files(ws) == []
    assert config_section(ws) == []
    golden = ws.path("data", "weeks", f"{W}.json").read_text()
    assert golden_mismatches(ws) == ([W], [])
    assert ws.path("data", "weeks", f"{W}.json").read_text() == golden  # the rebuild put the stored file back


def test_a_later_pull_of_the_week_does_not_count_against_its_golden(synthetic):
    ws, _ = synthetic
    _api_pull(ws, NOW + dt.timedelta(hours=1), [{**SC_ROWS[0], "clicks": 50}])
    assert golden_mismatches(ws) == ([W], [])


def test_a_changed_golden_or_run_file_is_caught(synthetic):
    ws, run_id = synthetic
    path = ws.path("data", "weeks", f"{W}.json")
    stored = json.loads(path.read_text())
    stored["sources"]["search_console"]["metrics"]["clicks"] += 1
    path.write_text(json.dumps(stored))
    _, problems = golden_mismatches(ws)
    assert len(problems) == 1 and "search_console" in problems[0]
    with ws.path("data", "runs", run_id, "dates.csv").open("a") as fh:
        fh.write("2026-10-28,1,1,1.0,1.0\n")
    assert tampered_run_files(ws) == [f"{run_id}/dates.csv: sha256 differs from the record"]


def test_a_google_source_off_the_api_is_named(root):
    def to_export(config):
        config["accounts"]["ga4"]["adapter"] = "export"

    from tests.conftest import edit_config

    edit_config(root, "fx", to_export)
    ws = workspace.open("fx", keychain=FakeKeychain())
    assert google_sources_off_api(ws) == ["ga4: adapter='export' api=True"]
    assert any(p.field == "accounts.ga4.adapter" for p in sources.check_config(ws))
    assert FX["accounts"]["ga4"]["adapter"] == "api"  # the shared fixture itself is unchanged
