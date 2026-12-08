"""`mseo ship PR`: take one pull request from open to running in the scheduled jobs.

    mseo ship 81 [--source CHECKOUT] [--ci-timeout MINUTES] [--dry-run] [--json]

In order: merge main into the PR's branch if it is behind (on GitHub, no local checkout is touched), wait for CI on
that exact commit, merge it, install the release from main, re-seal every workspace, run doctor on each. The rules:

- Nothing merges on an old green: if main moved while CI ran, the branch is updated and CI runs again. GitHub cannot
  pin main in a merge, so a change landing in the second between the last look and the merge can slip in; the next
  rule keeps it from the jobs.
- Nothing merges that this run did not see: a push to the branch meanwhile stops it.
- Nothing installs untested: unless main's files are exactly those of the tested commit, main's own CI must pass first.
- One ship at a time on this machine, so an older release never replaces a newer one.

It merges without asking, so running it is the approval to merge. A run that stopped can be run again: a PR that is
already merged continues at the install. Progress goes to stderr, the result to stdout.

Exit codes: 0 shipped · 1 a check failed (CI, a seal, doctor) · 3 could not run (conflict, wrong account, CI
timeout, a workspace that could not be sealed).
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from pathlib import Path

from mseo import release
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_FAIL, EXIT_OK
from mseo.runner import lock

BASE = "main"
REQUIRED_CHECKS = ("test", "secrets")  # the jobs of .github/workflows/tests.yml; a test compares the two
PASSING = {"success", "neutral", "skipped"}  # for other checks; a required one must be "success"
MAX_UPDATES = 5
MAX_FAILED_POLLS = 5  # in a row, while waiting for CI
GITHUB_COMMITTER = "web-flow"  # who commits what GitHub itself makes
POLL_S = 30
HEAD_POLL_S = 3
HEAD_TIMEOUT_S = 60
CI_TIMEOUT_MIN = 30
STEP_TIMEOUT_S = 600
SEAL_TIMEOUT_S = 3600  # --all runs an agent test per workspace
PR_FIELDS = "state,title,baseRefName,headRefName,headRefOid,isDraft,isCrossRepository,mergeCommit"
GITHUB_REMOTE = re.compile(r"github\.com[:/]([\w.-]+)/([\w.-]+?)(?:\.git)?/?$")


class Stopped(Exception):
    """Shipping stopped at `stage`. `merged` says whether the PR is already on main; None when GitHub did not say."""

    def __init__(self, stage: str, message: str, code: int = EXIT_COULD_NOT_RUN, *, merged: bool | None = False):
        super().__init__(message)
        self.stage, self.code, self.merged = stage, code, merged


def _run(argv: list[str], *, env: dict | None = None, timeout: float = STEP_TIMEOUT_S) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=env, stdin=subprocess.DEVNULL)


def _say(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def _tail(proc: subprocess.CompletedProcess) -> str:
    return f"exit {proc.returncode}: {(proc.stderr or '').strip()[-300:] or 'no error text'}"


class _Shipment:
    """One PR on its way to the scheduled jobs. `stage` and `merged` are what a stop reports."""

    def __init__(self, source: Path, pr: int, timeout_s: float, run, sleep, clock):
        self.source, self.pr, self.timeout_s = source, pr, timeout_s
        self.run, self.sleep, self.clock = run, sleep, clock
        self.stage, self.repo = "preflight", ""
        self.merged: bool | None = None  # until GitHub is asked

    def stop(self, message: str, code: int = EXIT_COULD_NOT_RUN) -> Stopped:
        return Stopped(self.stage, message, code, merged=self.merged)

    # ------------------------------------------------------------ commands

    def call(self, argv: list[str], **kw) -> subprocess.CompletedProcess:
        try:
            return self.run(argv, **kw)
        except (OSError, subprocess.SubprocessError) as exc:
            raise self.stop(f"{' '.join(argv[:3])} could not run ({type(exc).__name__})") from None

    def out(self, argv: list[str]) -> str:
        proc = self.call(argv)
        if proc.returncode != 0:
            raise self.stop(f"{' '.join(argv[:3])} failed: {(proc.stderr or proc.stdout or '').strip()[-400:]}")
        return proc.stdout.strip()

    def parsed(self, text: str, what: str) -> dict:
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise self.stop(f"{what} did not answer with JSON")
        return data

    def api(self, path: str, *flags: str) -> dict:
        return self.parsed(self.out(["gh", "api", *flags, path]), f"gh api {path}")

    def git(self, *args: str) -> str:
        return self.out(["git", "-C", str(self.source), *args])

    def view(self) -> dict:
        return self.parsed(self.out(["gh", "pr", "view", str(self.pr), "--repo", self.repo, "--json", PR_FIELDS]), "gh pr view")

    def against_main(self, sha: str) -> dict:
        return self.api(f"repos/{self.repo}/compare/{BASE}...{sha}")

    def behind(self, head: str) -> int:
        return self.against_main(head)["behind_by"]

    def tree(self, sha: str) -> str | None:
        """The commit's files as one id, or None when this clone does not have it (a squash merge leaves it behind)."""
        proc = self.call(["git", "-C", str(self.source), "rev-parse", "--verify", "--quiet", f"{sha}^{{tree}}"])
        return proc.stdout.strip() if proc.returncode == 0 else None

    # ------------------------------------------------------------ steps

    def preflight(self) -> dict:
        if not (self.source / ".git").exists():
            raise self.stop(f"{self.source} is not a git checkout: run this from the framework checkout or give --source")
        remote = GITHUB_REMOTE.search(self.git("remote", "get-url", "origin"))
        if remote is None:
            raise self.stop("the checkout's origin is not a GitHub repository")
        owner = remote[1]
        self.repo = f"{owner}/{remote[2]}"
        login = self.api("user")["login"]
        if login.lower() != owner.lower():
            raise self.stop(f"gh is signed in as {login}, not {owner}: run gh auth switch --user {owner}")
        pr = self.view()
        refused = [why for bad, why in (
            (pr["state"] not in ("OPEN", "MERGED"), f"it is {pr['state'].lower()}"),
            (pr["isDraft"], "it is a draft"),
            (pr["isCrossRepository"], "it comes from a fork"),
            (pr["baseRefName"] != BASE, f"it targets {pr['baseRefName']}, not {BASE}")) if bad]
        if refused:
            raise self.stop(f"PR {self.pr} cannot ship: {', '.join(refused)}")
        self.merged = pr["state"] == "MERGED"
        return pr

    def update_branch(self, head: str) -> str:
        """Merge main into the PR's branch on GitHub. Returns the new head, which must be that merge and nothing else."""
        self.stage = "update"
        self.api(f"repos/{self.repo}/pulls/{self.pr}/update-branch", "-X", "PUT", "-f", f"expected_head_sha={head}")
        deadline = self.clock() + HEAD_TIMEOUT_S
        while (new := self.view()["headRefOid"]) == head:  # GitHub answers before the new commit is there
            if self.clock() >= deadline:
                raise self.stop("GitHub accepted the branch update but the new commit did not appear: run it again")
            self.sleep(HEAD_POLL_S)
        commit = self.api(f"repos/{self.repo}/commits/{new}")
        parents = [p["sha"] for p in commit["parents"]]
        by_github = (commit.get("committer") or {}).get("login") == GITHUB_COMMITTER and commit["commit"]["verification"]["verified"]
        if not by_github or len(parents) != 2 or parents[0] != head or self.against_main(parents[1])["ahead_by"]:
            raise self.stop("somebody pushed to the branch meanwhile: look at the new commits, then run it again")
        return new

    def wait_for_ci(self, sha: str) -> None:
        """Return once every check of `sha` is done and good, the required ones among them."""
        deadline, failed_polls = self.clock() + self.timeout_s, 0
        while True:
            try:
                runs = self.api(f"repos/{self.repo}/commits/{sha}/check-runs?per_page=100")["check_runs"]
            except Stopped:
                failed_polls += 1
                if failed_polls > MAX_FAILED_POLLS:
                    raise
                self.sleep(POLL_S)
                continue
            failed_polls = 0
            done = [r for r in runs if r["status"] == "completed"]
            failed = sorted({r["name"] for r in done if r["conclusion"] not in
                             ({"success"} if r["name"] in REQUIRED_CHECKS else PASSING)})
            if failed:
                raise self.stop(f"CI failed on {sha[:12]}: {', '.join(failed)}", EXIT_FAIL)
            if len(done) == len(runs) and {r["name"] for r in runs} >= set(REQUIRED_CHECKS):
                return
            if self.clock() >= deadline:
                raise self.stop(f"CI on {sha[:12]} did not finish within {self.timeout_s / 60:.0f} minutes: run it again later")
            self.sleep(POLL_S)

    def merge(self, head: str) -> str:
        """Merge the PR once CI passed on a head that holds all of main. Returns that head."""
        for _ in range(MAX_UPDATES):
            if self.behind(head):
                _say(f"merging {BASE} into the branch")
                head = self.update_branch(head)
            self.stage = "ci"
            _say(f"waiting for CI on {head[:12]}")
            self.wait_for_ci(head)
            pr = self.view()
            if pr["headRefOid"] != head:
                raise self.stop("somebody pushed to the branch meanwhile: look at the new commits, then run it again")
            if pr["state"] == "MERGED":  # somebody else merged the commit this run tested
                self.merged = True
                return head
            if self.behind(head):
                continue
            self.stage = "merge"
            self.merged = None  # until GitHub says: an error or a timeout can follow a merge that happened
            proc = self.call(["gh", "pr", "merge", str(self.pr), "--repo", self.repo, "--merge", "--match-head-commit", head])
            if self.view()["state"] == "MERGED":
                self.merged = True
            elif proc.returncode == 0:
                raise self.stop("gh reported the merge but GitHub still shows the PR as open: look at it, then run it again")
            else:
                self.merged = False
                raise self.stop(f"GitHub did not merge it: {(proc.stderr or proc.stdout or '').strip()[-400:] or 'no reason given'}")
            return head
        raise self.stop(f"{BASE} moved {MAX_UPDATES} times while CI ran: run it again when it is quiet")

    def install(self, tested: str | None, merge_commit: str) -> dict:
        self.stage = "main-ci"
        self.git("fetch", "--quiet", "origin", BASE)
        tip = self.git("rev-parse", f"refs/remotes/origin/{BASE}")
        if self.call(["git", "-C", str(self.source), "merge-base", "--is-ancestor", merge_commit, tip]).returncode != 0:
            raise self.stop(f"origin/{BASE} in {self.source} does not hold the merged PR: check its fetch settings")
        files = self.tree(tested) if tested else None
        if files is None or files != self.tree(tip):
            _say(f"waiting for CI on {BASE} ({tip[:12]})")
            self.wait_for_ci(tip)
        self.stage = "install"
        _say(f"installing the release from {tip[:12]}")
        try:
            return release.install(self.source, tip)
        except release.ReleaseError as exc:
            raise self.stop(str(exc)) from None

    def seal_and_check(self) -> list[str]:
        """Re-seal and check every workspace with the new release's own command, never this process's code."""
        mseo = str(release.current_link() / "bin" / "mseo")
        self.stage = "seal"
        _say("re-sealing every workspace")
        proc = self.call([mseo, "workspace", "seal", "--all", "--json"], timeout=SEAL_TIMEOUT_S)
        sealed = self.parsed(proc.stdout, f"workspace seal --all ({_tail(proc)})").get("resealed") or {}
        bad = [f"{slug} ({r.get('error') or 'exit ' + str(r.get('code'))})" for slug, r in sealed.items() if r.get("code") != EXIT_OK]
        if bad or proc.returncode != 0:
            raise self.stop(f"not sealed: {', '.join(bad) or 'exit ' + str(proc.returncode)}",
                            EXIT_COULD_NOT_RUN if proc.returncode == EXIT_COULD_NOT_RUN else EXIT_FAIL)
        if not sealed:
            raise self.stop("no workspace was found to seal: check MSEO_WORKSPACES", EXIT_FAIL)
        self.stage = "doctor"
        failing = []
        for slug in sealed:
            _say(f"doctor {slug}")
            proc = self.call([mseo, "doctor", "--workspace", slug, "--json"])
            try:
                names = [c["check"] for c in json.loads(proc.stdout)["checks"] if not c["ok"]]
            except (ValueError, KeyError, TypeError):
                failing.append(f"{slug}: {_tail(proc)}")
                continue
            if names or proc.returncode != 0:
                failing.append(f"{slug}: {', '.join(names) or _tail(proc)}")
        if failing:
            raise self.stop(f"doctor fails for {'; '.join(failing)}", EXIT_FAIL)
        return list(sealed)


def ship(source: Path, pr: int, *, dry_run: bool = False, timeout_s: float = CI_TIMEOUT_MIN * 60,
         run=_run, sleep=time.sleep, clock=time.monotonic) -> dict:
    """Ship PR number `pr` of the checkout's GitHub repository. Raises Stopped, whatever went wrong."""
    s = _Shipment(Path(source), pr, timeout_s, run, sleep, clock)
    try:
        if dry_run:
            return _ship(s, dry_run=True)
        with lock.ship_lock() as held:
            if not held:
                raise s.stop("another mseo ship is running on this machine: wait for it, then run it again")
            return _ship(s, dry_run=False)
    except Stopped:
        raise
    except Exception as exc:  # noqa: BLE001 - the operator must learn the stage and whether the PR is merged
        raise s.stop(f"{type(exc).__name__}: {exc}") from exc


def _ship(s: _Shipment, *, dry_run: bool) -> dict:
    pr, found = s.pr, s.preflight()
    head, base = found["headRefOid"], {"pr": pr, "title": found["title"], "repo": s.repo}
    if dry_run:
        behind = 0 if s.merged else s.behind(head)
        steps = [] if s.merged else [*([f"merge {BASE} into {found['headRefName']} ({behind} commits behind)"] if behind else []),
                                     "wait for CI", f"merge PR {pr}"]
        steps += [f"install the release from {BASE} (once its CI is green)", "re-seal every workspace", "run doctor on each"]
        return {**base, "status": "dry-run", "merged": s.merged, "head": head, "behind_main_by": behind, "steps": steps,
                "messages": [f"[dry-run] PR {pr} ({found['title']}) would:", *(f"  {i}. {t}" for i, t in enumerate(steps, 1))]}
    tested = None if s.merged else s.merge(head)
    merge_commit = (s.view()["mergeCommit"] or {}).get("oid")
    if not merge_commit:
        raise s.stop("GitHub does not name the merge commit yet: run it again in a minute")
    installed = s.install(tested, merge_commit)
    workspaces = s.seal_and_check()
    return {**base, "status": "shipped", "merged": True, "merge_commit": merge_commit, "release": installed["name"],
            "workspaces": workspaces,
            "messages": [f"shipped PR {pr} ({found['title']}): release {installed['name']}, "
                         f"{len(workspaces)} workspace(s) sealed, doctor passes"]}


# ---------------------------------------------------------------- command

def cmd_ship(args, ctx) -> int:
    from mseo.seal import framework_root

    try:
        out = ship(Path(args.source).expanduser() if args.source else framework_root(), args.pr, dry_run=args.dry_run,
                   timeout_s=args.ci_timeout * 60)
    except Stopped as stop:
        where = {True: "the PR is merged", False: "the PR is not merged", None: "whether the PR is merged is not known"}[stop.merged]
        ctx.emit({"status": "stopped", "pr": args.pr, "stage": stop.stage, "merged": stop.merged, "error": str(stop),
                  "messages": [f"stopped at {stop.stage}: {stop}", f"{where}; mseo ship {args.pr} continues from here"]})
        return stop.code
    ctx.emit(out)
    return EXIT_OK


def register(sub, parents) -> None:
    p = sub.add_parser("ship", parents=[parents.json, parents.dry_run],
                       help="Merge a PR once CI passes, install the release, re-seal every workspace, run doctor")
    p.add_argument("pr", type=int, metavar="PR", help="The pull request's number")
    p.add_argument("--source", metavar="CHECKOUT", help="The framework git checkout (default: this one)")
    p.add_argument("--ci-timeout", type=int, default=CI_TIMEOUT_MIN, metavar="MINUTES",
                   help=f"How long to wait for each CI run (default {CI_TIMEOUT_MIN})")
    p.set_defaults(func=cmd_ship, command_id="ship")
