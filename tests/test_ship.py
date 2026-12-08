"""`mseo ship PR`: bring the PR up to date, wait for CI on that exact commit, merge, install, re-seal, doctor.

GitHub, git and the release's own mseo are faked: nothing is merged, built or sealed."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from mseo import cli, release, ship
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_FAIL, EXIT_OK

REPO = "owner/framework"
GREEN = [("test", "success"), ("secrets", "success")]


class Fake:
    """One PR and one main branch. A commit's tree is the set of changes in it, so "same code" is a set comparison."""

    def __init__(self):
        self.trees = {"main0": {"base"}, "head0": {"base", "pr"}}
        self.parents = {"head0": ["main0"]}
        self.main, self.head = "main0", "head0"
        self.state, self.draft, self.fork, self.base = "OPEN", False, False, "main"
        self.merge_commit = None
        self.login, self.conflict = "owner", False
        self.by_hand: set[str] = set()  # commits GitHub did not make itself
        self.forged: set[str] = set()  # commits that only claim GitHub as their committer
        self.on_update = None  # replaces GitHub's own branch update
        self.local_main, self.squashed, self.fails = None, False, {}  # fails: words of a command -> how often it fails
        self.checks: dict[str, list] = {}  # commit -> [(name, conclusion or None while running)]; default GREEN
        self.resealed, self.seal_code = {"fx": {"code": 0}}, 0
        self.doctor = {"fx": []}
        self.on_sleep = []  # one callable per sleep, then nothing happens
        self.calls: list[list[str]] = []
        self.now = 0.0

    def sleep(self, seconds):
        self.now += seconds
        if self.on_sleep:
            self.on_sleep.pop(0)()

    def land(self, name):
        """Somebody else's change lands on main."""
        self.trees[name] = self.trees[self.main] | {name}
        self.parents[name] = [self.main]
        self.main = name

    def _view(self):
        return {"state": self.state, "baseRefName": self.base, "headRefName": "feat/x", "headRefOid": self.head,
                "isDraft": self.draft, "isCrossRepository": self.fork, "title": "feat: x",
                "mergeCommit": {"oid": self.merge_commit} if self.merge_commit else None}

    def push(self, name, *parents):
        """Somebody else's commit becomes the branch's head."""
        self.trees[name] = set().union(*(self.trees[p] for p in parents)) | {name}
        self.parents[name] = list(parents)
        self.by_hand.add(name)
        self.head = name

    def update(self):
        new = f"{self.head}+{self.main}"
        self.trees[new] = self.trees[self.head] | self.trees[self.main]
        self.parents[new] = [self.head, self.main]
        self.head = new

    def merge(self):
        new = f"merge-{self.main}"
        self.trees[new] = self.trees[self.main] | self.trees[self.head]
        self.main = self.merge_commit = new
        self.state = "MERGED"

    def __call__(self, argv, *, env=None, timeout=None):
        self.calls.append(list(argv))
        out, code, err = "", 0, ""
        line = " ".join(argv)
        for words, left in self.fails.items():
            if left and words in line:
                self.fails[words] -= 1
                return subprocess.CompletedProcess(argv, 1, "", "HTTP 502")
        if argv[0] == "git":
            if "get-url" in argv:
                out = f"https://github.com/{REPO}.git\n"
            elif "rev-parse" in argv:
                ref = argv[-1]
                if ref.endswith("^{tree}") and self.squashed and ref.startswith("head"):
                    code, err = 128, "unknown revision"
                elif ref.endswith("^{tree}"):
                    out = "tree:" + ",".join(sorted(self.trees[ref.removesuffix("^{tree}")]))
                else:
                    out = self.local_main or "main0"
            elif "fetch" in argv:
                self.local_main = self.main if self.local_main != "stuck" else "stuck"
            elif "--is-ancestor" in argv:
                code = 0 if self.trees[argv[-2]] <= self.trees[argv[-1]] else 1
            else:
                raise AssertionError(f"unexpected command: {line}")
        elif line == "gh api user":
            out = json.dumps({"login": self.login})
        elif line.startswith("gh pr view"):
            out = json.dumps(self._view())
        elif line.startswith("gh pr merge"):
            assert argv[argv.index("--match-head-commit") + 1] == self.head
            self.merge()
        elif "update-branch" in line:
            assert f"expected_head_sha={self.head}" in argv
            if self.conflict:
                code, err = 1, "merge conflict between base and head (HTTP 422)"
            else:
                (self.on_update or self.update)()
                out = "{}"
        elif "/compare/" in line:
            head = line.rsplit("...", 1)[1]
            out = json.dumps({"behind_by": len(self.trees[self.main] - self.trees[head]),
                              "ahead_by": len(self.trees[head] - self.trees[self.main])})
        elif "/check-runs" in line:
            sha = line.split("/commits/")[1].split("/")[0]
            out = json.dumps({"check_runs": [
                {"name": n, "status": "completed" if c else "in_progress", "conclusion": c}
                for n, c in self.checks.get(sha, GREEN)]})
        elif "/commits/" in line:
            sha = line.split("/commits/")[1]
            made_by_github = sha not in self.by_hand
            out = json.dumps({"parents": [{"sha": p} for p in self.parents[sha]],
                              "committer": {"login": "web-flow"} if made_by_github else None,
                              "commit": {"verification": {"verified": made_by_github and sha not in self.forged}}})
        elif "seal" in argv:
            code, out = self.seal_code, json.dumps({"status": "x", "resealed": self.resealed})
        elif "doctor" in argv:
            bad = self.doctor[argv[argv.index("--workspace") + 1]]
            code = 1 if bad else 0
            if bad == "crash":
                return subprocess.CompletedProcess(argv, 3, "", "error: keychain is locked")
            out = json.dumps({"checks": [{"check": "fine", "ok": True}, *({"check": b, "ok": False} for b in bad)]})
        else:
            raise AssertionError(f"unexpected command: {line}")
        return subprocess.CompletedProcess(argv, code, out, err)

    def ran(self, *words) -> list[list[str]]:
        return [c for c in self.calls if all(any(w in a for a in c) for w in words)]


@pytest.fixture
def gh():
    return Fake()


@pytest.fixture
def installed(monkeypatch):
    refs = []
    monkeypatch.setattr(release, "install", lambda source, ref, **kw: refs.append(ref) or {"name": f"9-{ref}"})
    return refs


@pytest.fixture
def go(gh, installed, tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    monkeypatch.setenv("MSEO_STATE_DIR", str(tmp_path / "state"))

    def run(**kw):
        return ship.ship(tmp_path, 7, **{"run": gh, "sleep": gh.sleep, "clock": lambda: gh.now, **kw})

    return run


def _stopped(go, stage, code, **kw):
    with pytest.raises(ship.Stopped) as e:
        go(**kw)
    assert (e.value.stage, e.value.code) == (stage, code), e.value
    return e.value


# ---------------------------------------------------------------- the routine

def test_a_green_up_to_date_pr_is_merged_installed_sealed_and_checked(go, gh, installed):
    out = go()
    assert out["status"] == "shipped" and out["merge_commit"] == gh.main == installed[0]
    assert out["workspaces"] == ["fx"]
    assert not gh.ran("update-branch")
    assert [c[0] for c in gh.ran("seal", "--all") + gh.ran("doctor")] == [str(release.current_link() / "bin" / "mseo")] * 2


def test_a_pr_behind_main_is_updated_and_the_new_commit_is_the_one_ci_must_pass(go, gh):
    gh.land("other")
    gh.checks["head0+other"] = [("test", None), ("secrets", "success")]
    gh.on_sleep = [lambda: gh.checks.pop("head0+other")]
    go()
    merged = gh.ran("merge", "--match-head-commit")
    assert len(merged) == 1 and "head0+other" in merged[0]


def test_main_moving_while_ci_runs_means_another_update_before_the_merge(go, gh):
    gh.checks["head0"] = [("test", None)]
    gh.on_sleep = [lambda: (gh.land("other"), gh.checks.clear())]
    go()
    assert len(gh.ran("update-branch")) == 1 and "head0+other" in gh.ran("merge", "--match-head-commit")[0]


def test_a_main_that_holds_more_than_the_tested_commit_is_not_installed_until_its_own_ci_passes(go, gh, installed):
    real = gh.merge
    gh.merge = lambda: (real(), gh.land("late"), gh.checks.update(late=[("test", "failure"), ("secrets", "success")]))
    stop = _stopped(go, "main-ci", EXIT_FAIL)
    assert stop.merged and installed == []


def test_somebody_else_merging_the_tested_commit_is_not_an_error(go, gh, installed):
    gh.checks["head0"] = [("test", None)]
    gh.on_sleep = [lambda: (gh.merge(), gh.checks.clear())]
    assert go()["status"] == "shipped" and installed == [gh.main]
    assert not gh.ran("gh", "--match-head-commit")


def test_an_already_merged_pr_resumes_at_the_install(go, gh, installed):
    gh.merge()
    out = go()
    assert out["status"] == "shipped" and installed == [gh.main]
    assert not gh.ran("gh", "merge", "--match-head-commit") and not gh.ran("update-branch")


# ---------------------------------------------------------------- what stops it

@pytest.mark.parametrize("change", [{"state": "CLOSED"}, {"draft": True}, {"fork": True}, {"base": "dev"}, {"login": "someone"}])
def test_a_pr_that_must_not_ship_is_refused_before_anything_changes(go, gh, change):
    for k, v in change.items():
        setattr(gh, k, v)
    _stopped(go, "preflight", EXIT_COULD_NOT_RUN)
    assert not gh.ran("gh", "--match-head-commit") and not gh.ran("update-branch")


def test_a_conflict_with_main_stops(go, gh):
    gh.land("other")
    gh.conflict = True
    assert "conflict" in str(_stopped(go, "update", EXIT_COULD_NOT_RUN))


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out", "action_required"])
def test_failed_ci_stops_before_the_merge_and_names_the_check(go, gh, conclusion):
    gh.checks["head0"] = [("test", conclusion), ("secrets", "success")]
    assert "test" in str(_stopped(go, "ci", EXIT_FAIL))
    assert gh.state == "OPEN"


@pytest.mark.parametrize("checks", [[], [("secrets", "success")], [("test", None), ("secrets", "success")],
                                    [("test", "skipped"), ("secrets", "success")]])
def test_a_missing_running_or_skipped_required_check_is_never_green(go, gh, checks):
    gh.checks["head0"] = checks
    with pytest.raises(ship.Stopped) as e:
        go(timeout_s=90)
    assert e.value.stage == "ci" and gh.state == "OPEN"


def test_somebody_pushing_to_the_branch_meanwhile_stops_it(go, gh):
    gh.checks["head0"] = [("test", None)]
    gh.on_sleep = [lambda: (gh.push("pushed", "head0"), gh.checks.clear())]
    _stopped(go, "ci", EXIT_COULD_NOT_RUN)
    assert gh.state == "OPEN"


def test_a_workspace_that_does_not_seal_is_named_and_the_merge_is_reported(go, gh):
    gh.resealed, gh.seal_code = {"fx": {"code": 0}, "fy": {"code": 3, "error": "no key"}}, 3
    stop = _stopped(go, "seal", EXIT_COULD_NOT_RUN)
    assert "fy (no key)" in str(stop) and "fx" not in str(stop) and stop.merged


def test_a_failing_doctor_check_is_named(go, gh):
    gh.doctor["fx"] = ["seal current"]
    assert "fx: seal current" in str(_stopped(go, "doctor", EXIT_FAIL))


def test_a_failed_install_seals_nothing(go, gh, monkeypatch):
    def broken(*a, **kw):
        raise release.ReleaseError("uv failed")

    monkeypatch.setattr(release, "install", broken)
    assert _stopped(go, "install", EXIT_COULD_NOT_RUN).merged
    assert not gh.ran("seal", "--all")


# ---------------------------------------------------------------- review findings

@pytest.mark.parametrize("pushed", ["a plain commit", "a merge of another branch", "a hand-made merge of main"])
def test_a_push_during_the_branch_update_is_not_taken_for_the_update(go, gh, pushed):
    gh.land("other")
    gh.trees["foreign"] = {"base", "foreign"}
    parents = {"a plain commit": ["head0"], "a merge of another branch": ["head0", "foreign"],
               "a hand-made merge of main": ["head0", "other"]}[pushed]
    gh.on_update = lambda: gh.push("pushed", *parents)
    assert "somebody pushed" in str(_stopped(go, "update", EXIT_COULD_NOT_RUN))
    assert gh.state == "OPEN"


def test_a_merge_of_another_branch_made_on_github_is_not_the_update_either(go, gh):
    gh.land("other")
    gh.trees["foreign"] = {"base", "foreign"}
    gh.on_update = lambda: (gh.push("pushed", "head0", "foreign"), gh.by_hand.clear())
    assert "somebody pushed" in str(_stopped(go, "update", EXIT_COULD_NOT_RUN))


def test_a_commit_that_only_claims_to_be_from_github_is_not_the_update(go, gh):
    gh.land("other")
    gh.on_update = lambda: (gh.update(), gh.forged.add(gh.head))
    assert "somebody pushed" in str(_stopped(go, "update", EXIT_COULD_NOT_RUN))


def test_githubs_update_on_top_of_somebodys_push_stops_too(go, gh):
    gh.land("other")
    gh.on_update = lambda: (gh.push("pushed", "head0"), gh.update())
    assert "somebody pushed" in str(_stopped(go, "update", EXIT_COULD_NOT_RUN))


def test_a_branch_update_that_takes_a_moment_is_waited_for(go, gh):
    gh.land("other")
    gh.on_update, gh.on_sleep = (lambda: None), [lambda: None, gh.update]
    assert go()["status"] == "shipped"


def test_a_branch_update_that_never_appears_stops(go, gh):
    gh.land("other")
    gh.on_update = lambda: None
    _stopped(go, "update", EXIT_COULD_NOT_RUN)
    assert gh.now <= 2 * ship.HEAD_TIMEOUT_S


def test_main_that_never_stops_moving_ends_the_run_unmerged(go, gh, monkeypatch):
    waited, seen = ship._Shipment.wait_for_ci, []

    def moving(self, sha):
        waited(self, sha)
        seen.append(sha)
        gh.land(f"other{len(seen)}")

    monkeypatch.setattr(ship._Shipment, "wait_for_ci", moving)
    _stopped(go, "ci", EXIT_COULD_NOT_RUN)
    assert len(seen) == ship.MAX_UPDATES and gh.state == "OPEN"


def test_a_second_run_of_the_same_check_still_going_is_waited_for(go, gh):
    """A PR head has `test` twice: from the push and from the pull request."""
    gh.checks["head0"] = [*GREEN, ("test", None)]
    _stopped(go, "ci", EXIT_COULD_NOT_RUN, timeout_s=90)
    assert gh.state == "OPEN"


def test_a_failing_check_that_is_not_required_stops_too(go, gh):
    gh.checks["head0"] = [*GREEN, ("extra", "failure")]
    assert "extra" in str(_stopped(go, "ci", EXIT_FAIL))


@pytest.mark.parametrize("conclusion,code", [("failure", EXIT_FAIL), (None, EXIT_COULD_NOT_RUN)])
def test_resuming_a_merged_pr_never_installs_a_main_that_is_not_green(go, gh, installed, conclusion, code):
    gh.merge()
    gh.checks[gh.main] = [("test", conclusion), ("secrets", "success")]
    _stopped(go, "main-ci", code)
    assert installed == []


def test_a_main_without_the_merged_pr_is_not_installed(go, gh, installed):
    gh.merge()
    gh.local_main, gh.trees["stuck"] = "stuck", {"base"}  # the fetch did not move origin/main
    _stopped(go, "main-ci", EXIT_COULD_NOT_RUN)
    assert installed == []


def test_a_squash_merge_by_somebody_else_waits_for_main_instead_of_failing(go, gh, installed):
    gh.squashed = True  # the tested commit never reaches the local clone
    assert go()["status"] == "shipped" and gh.ran(f"{gh.main}/check-runs")


def test_a_merge_that_answers_with_an_error_but_happened_goes_on(go, gh):
    real = gh.__class__.__call__

    def lossy(argv, **kw):
        proc = real(gh, argv, **kw)
        return subprocess.CompletedProcess(argv, 1, "", "HTTP 502") if "--match-head-commit" in argv else proc

    assert go(run=lossy)["status"] == "shipped"


def test_when_nobody_can_say_whether_it_merged_the_stop_says_unknown(go, gh):
    real = gh.__class__.__call__

    def dead(argv, **kw):
        if "--match-head-commit" in argv:
            gh.fails = {"gh": 99}
        return real(gh, argv, **kw)

    with pytest.raises(ship.Stopped) as e:
        go(run=dead)
    assert e.value.stage == "merge" and e.value.merged is None


def test_a_merge_github_refused_is_reported_as_not_merged(go, gh):
    gh.fails = {"gh pr merge": 1}
    assert _stopped(go, "merge", EXIT_COULD_NOT_RUN).merged is False


def test_a_merge_github_does_not_show_yet_is_not_called_refused(go, gh):
    gh.merge = lambda: None
    assert _stopped(go, "merge", EXIT_COULD_NOT_RUN).merged is None


def test_a_merge_commit_github_does_not_name_yet_is_explained(go, gh, installed):
    gh.state = "MERGED"
    stop = _stopped(go, "preflight", EXIT_COULD_NOT_RUN)
    assert stop.merged and "merge commit" in str(stop) and installed == []


def test_files_that_cannot_be_compared_mean_waiting_for_mains_ci(go, gh, installed, monkeypatch):
    monkeypatch.setattr(ship._Shipment, "tree", lambda self, sha: None)
    real = gh.merge
    gh.merge = lambda: (real(), gh.checks.update({gh.main: [("test", "failure"), ("secrets", "success")]}))
    _stopped(go, "main-ci", EXIT_FAIL)
    assert installed == []


def test_a_stop_before_github_is_asked_claims_nothing_about_the_merge(go, gh):
    gh.login = "someone"
    assert _stopped(go, "preflight", EXIT_COULD_NOT_RUN).merged is None


def test_a_few_failed_polls_do_not_end_the_wait(go, gh):
    gh.fails = {"/check-runs": ship.MAX_FAILED_POLLS}
    assert go()["status"] == "shipped"


def test_polling_gives_up_when_github_stays_away(go, gh):
    gh.fails = {"/check-runs": 99}
    _stopped(go, "ci", EXIT_COULD_NOT_RUN)


def test_no_workspace_at_all_is_not_a_success(go, gh):
    gh.resealed = {}
    assert "no workspace" in str(_stopped(go, "seal", EXIT_FAIL))


def test_doctor_runs_on_every_workspace_even_after_one_crashes(go, gh):
    gh.resealed = {"fx": {"code": 0}, "fy": {"code": 0}}
    gh.doctor = {"fx": "crash", "fy": ["seal current"]}
    text = str(_stopped(go, "doctor", EXIT_FAIL))
    assert "keychain is locked" in text and "fy: seal current" in text


def test_an_unexpected_error_still_says_where_it_stopped_and_that_it_merged(go, gh, monkeypatch):
    def full(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(release, "install", full)
    stop = _stopped(go, "install", EXIT_COULD_NOT_RUN)
    assert stop.merged and "disk full" in str(stop)


def test_only_one_ship_runs_at_a_time(go, gh):
    first = []

    def second():
        with pytest.raises(ship.Stopped) as e:
            go()
        first.append(str(e.value))
        gh.checks.clear()

    gh.checks["head0"] = [("test", None)]
    gh.on_sleep = [second]
    assert go()["status"] == "shipped" and "another mseo ship" in first[0]


# ---------------------------------------------------------------- dry run, CLI, CI contract

def test_dry_run_only_reads(go, gh, installed):
    gh.land("other")
    out = go(dry_run=True)
    assert out["status"] == "dry-run" and out["behind_main_by"] == 1
    assert gh.state == "OPEN" and gh.head == "head0" and installed == []
    assert not gh.ran("fetch") and not gh.ran("seal", "--all") and not gh.ran("update-branch")


def test_the_command_reports_a_stop_as_json_with_its_exit_code(monkeypatch, capsys):
    def stop(*a, **kw):
        raise ship.Stopped("seal", "fy did not seal", EXIT_FAIL, merged=True)

    monkeypatch.setattr(ship, "ship", stop)
    assert cli.main(["ship", "7", "--json"]) == EXIT_FAIL
    out = json.loads(capsys.readouterr().out)
    assert (out["status"], out["stage"], out["merged"]) == ("stopped", "seal", True)


@pytest.mark.parametrize("flags,dry", [([], False), (["--dry-run"], True)])
def test_the_dry_run_flag_reaches_the_work(monkeypatch, flags, dry):
    seen = []
    monkeypatch.setattr(ship, "ship", lambda *a, **kw: seen.append(kw["dry_run"]) or {"status": "x"})
    assert cli.main(["ship", "7", *flags]) == EXIT_OK and seen == [dry]


def test_the_command_exits_0_when_shipped(monkeypatch, capsys):
    monkeypatch.setattr(ship, "ship", lambda *a, **kw: {"status": "shipped", "pr": 7, "messages": ["shipped"]})
    assert cli.main(["ship", "7"]) == EXIT_OK and "shipped" in capsys.readouterr().out


def test_the_required_checks_are_the_jobs_of_the_workflow():
    text = (Path(__file__).parents[1] / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
    jobs = text.split("\njobs:\n")[1].splitlines()
    assert {ln.strip(" :") for ln in jobs if ln.startswith("  ") and ln[2] not in " #"} == set(ship.REQUIRED_CHECKS)
