"""`mseo setup apply --link URL`: check the plan, show every command, ask once, run them in order, write the page again
(docs/designs/setup-page.md, section 3).

Every command is an argv list that starts with `mseo_bin()`; nothing is built as a shell string. The plan carries
data only: validation, what is missing and the order of the commands all live here. A secret is never in the plan or
in argv: the commands that need one ask for it at a hidden prompt in this terminal.
"""

from __future__ import annotations

import hashlib
import json
import shlex
import subprocess
import sys
from dataclasses import dataclass
from typing import Any

from mseo import fsutil, onboard, private_files, release, report, seal
from mseo import secrets as secrets_mod
from mseo import workspace as workspace_mod
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_FAIL, EXIT_OK
from mseo.runner import lock
from mseo.setup import plan as plan_mod
from mseo.setup.plan import Plan, PlanRejected

PROMPT = "Apply these {n} commands? [y/N] "
INIT_NO_PROMPT, INIT, DOCTOR, PLAIN = "init --no-prompt", "init", "doctor", "plain"
NO_PROMPT_STATUSES = ("ok", "checks_failed", "incomplete")  # a `--no-prompt` run that left placeholders is not an error
INTERACTIVE_STATUSES = ("ok", "checks_failed")
PAGE = ["setup", "page", "--open"]


def mseo_bin() -> str:
    """argv[0] of every child command: the installed release's `bin/mseo` when there is one, else this checkout's."""
    link = release.current_link() / "bin" / "mseo"
    if release.current() is not None and link.is_file():
        return str(link)
    return str(seal.framework_root() / "bin" / "mseo")


def _run(argv: list[str], *, capture: bool = False) -> subprocess.CompletedProcess:
    """One child command. It inherits this terminal's input and output, so hidden prompts, consent, sudo and the seal
    approval work; `capture` takes only stdout, for the commands that report a JSON status."""
    return subprocess.run(argv, stdout=subprocess.PIPE if capture else None, text=True)


RUNNER = _run  # tests replace this: no child process is ever started by them


@dataclass(frozen=True)
class Step:
    argv: list[str]  # after mseo_bin()
    kind: str = PLAIN
    why: str = ""

    @property
    def capture(self) -> bool:
        return self.kind in (INIT_NO_PROMPT, INIT)

    def shown(self) -> str:
        return " ".join(shlex.quote(report.one_line(a, limit=None)) if a else "''" for a in ["mseo", *self.argv])


# ---------------------------------------------------------------- building the commands

def _text(value: Any) -> str:
    """A plan value as the text `--set` takes: a string as it is, anything else as compact JSON, which `set_fields`
    parses when the schema type at that path is an array or an object, a boolean or a number."""
    if isinstance(value, str):
        return value
    return json.dumps(value, separators=(",", ":"))


def _raw(slug: str, new: bool) -> dict:
    """The workspace's customer.json (or the template's, for a new one), through the safe reader."""
    path = (workspace_mod.workspace_dir(slug) if not new else seal.framework_root() / "workspace-template") \
        / workspace_mod.CONFIG_FILE
    raw = fsutil.read_regular_json(path)
    return raw if isinstance(raw, dict) else {}


def _has_seal(slug: str) -> bool:
    return (workspace_mod.workspace_dir(slug) / ".mseo" / "seal.json").is_file()


def _required(source: str) -> bool:
    """A source `workspace init` asks for when its Keychain item is missing."""
    return source not in secrets_mod.COMMAND_CREDENTIALS and source not in secrets_mod.OPTIONAL_SOURCES


def _connect_steps(slug: str, entries: list[dict]) -> list[Step]:
    out = []
    for e in entries:
        argv = ["auth", e["service"], "--workspace", slug]
        if "client_file" in e:
            argv += ["--client-file", e["client_file"]]
        if e["service"] == "google-ads":
            argv += ["--customer-id", e["ads_customer_id"]]
            if "ads_login_customer_id" in e:
                argv += ["--login-customer-id", e["ads_login_customer_id"]]
        out.append(Step(argv))
    return out


def _schedule_step(slug: str, values: dict) -> Step:
    argv = ["schedule", "set", "--workspace", slug]
    for key, flag in (("weekly", "--weekly"), ("monthly_days", "--monthly-days"), ("monthly_time", "--monthly-time")):
        if key in values:
            argv += [flag, values[key]]
    return Step(argv)


def _credential_steps(entry: dict, covered_by_init: bool, keychain) -> list[Step]:
    slug, out = entry["slug"], []
    for source in entry["credentials"]:
        exists = not entry["new"] and keychain.exists(secrets_mod.service_name(slug, source), slug)
        if covered_by_init and _required(source) and not exists:
            continue
        out.append(Step(["secret", "set", "--workspace", slug, "--source", source, "--prompt",
                         *(["--replace"] if exists else [])]))
    return out


def workspace_steps(entry: dict, keychain) -> list[Step]:
    """The commands for one workspace entry, in the design's order (section 3)."""
    slug, new = entry["slug"], entry["new"]
    steps = [Step(["workspace", "new", slug])] if new else []
    changed = [*entry["set"], *entry["unset"]]
    if changed:
        argv = ["workspace", "init", slug, "--no-prompt", "--json"]
        for path, value in entry["set"].items():
            argv += ["--set", f"{path}={_text(value)}"]
        for path in entry["unset"]:
            argv += ["--unset", path]
        steps.append(Step(argv, INIT_NO_PROMPT))
        if not new and _has_seal(slug) and any(plan_mod.is_sealed_path(p) for p in changed):
            steps.append(Step(["workspace", "seal", "--workspace", slug, "--approve"],
                              why="a sealed field changes, so it is approved before anything that depends on it"))
    left = [p for p in onboard.missing_fields(_raw(slug, new)) if p not in entry["set"]]
    missing_required = any(_required(s) and not keychain.exists(secrets_mod.service_name(slug, s), slug)
                           for s in entry["credentials"] if not new)
    init = new or bool(left) or missing_required
    if init:
        steps.append(Step(["workspace", "init", slug, "--json"], INIT))
    steps += _credential_steps(entry, init, keychain)
    steps += _connect_steps(slug, entry["connect"])
    if entry["identity"]:
        steps += [Step(["identity", "profile", "--workspace", slug]), Step(["identity", "check", "--workspace", slug])]
    if entry["schedule"]:
        steps.append(_schedule_step(slug, entry["schedule"]))
    if new or entry["pull_test"]:
        steps.append(Step(["workspace", "seal", "--workspace", slug, "--pull-test"]))
    return steps


def commands_for(plan: Plan, keychain) -> list[Step]:
    """Every command of the plan: each workspace in turn, then the machine-wide ones, then the page write."""
    steps: list[Step] = []
    for entry in plan.workspaces:
        steps += workspace_steps(entry, keychain)
    scheduled = any(e["schedule"] for e in plan.workspaces)
    if plan.wake:
        steps.append(Step(["wake", "set", "--time", plan.wake]))
    elif scheduled:
        steps.append(Step(["wake", "set"], why="recomputed from the new schedule when it runs"))
    for item in plan.alerts:
        replace = ["--replace"] if item.get("replace") else []
        steps.append(Step(["alerts", "password", "--prompt", *replace]) if item["item"] == "password"
                     else Step(["alerts", "heartbeat-url", *replace]))
    steps += [Step(["doctor", "--workspace", e["slug"]], DOCTOR) for e in plan.workspaces]
    steps.append(Step(PAGE))
    return steps


# ---------------------------------------------------------------- shown is what runs

def _strings(value: Any):
    """Every string inside a plan value: the value itself, or the keys and values of a list or an object."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _strings(key)
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _drops_a_character(text: str) -> bool:
    """True when the printed form of `text` loses a character: a control or a format character (a text-direction
    override, a zero-width space), which `report.one_line` never prints."""
    return report.one_line(text, limit=None) != " ".join(text.split())


def not_as_shown(plan: Plan, steps: list[Step]) -> str | None:
    """Why the plan cannot be confirmed, or None. The confirmation prints every value and command through
    `report.one_line`, so a value that it changes would run (and be stored) differently from what the operator read
    and agreed to (audit 2026-12-06, shown-vs-run-argv). Such a plan is refused whole; nothing is shown or run."""
    for entry in plan.workspaces:
        for path, value in entry["set"].items():
            if any(_drops_a_character(text) for text in _strings(value)):
                return (f"{entry['slug']}: {path} holds a hidden character (a control or text-direction character). "
                        "Type the value again on the setup page, then apply again")
    for step in steps:
        for arg in step.argv:
            if report.one_line(arg, limit=None) != arg:
                return (f"`{report.one_line(arg)}` would run differently from how it is shown: the value holds a "
                        "line break, a tab, or spaces at an end or doubled. Fix it on the setup page, then apply again")
    return None


# ---------------------------------------------------------------- the confirmation

def _shown_value(value: Any) -> str:
    """A value as printed in the confirmation. The current value comes from the workspace's customer.json, which the
    agent can write, so no control or format character reaches the terminal (audit 2026-11-27, finding 5)."""
    text = "none" if value is None else value if isinstance(value, str) and value else json.dumps(value, ensure_ascii=False)
    return report.one_line(text, limit=None)


def _old_value(raw: dict, path: str) -> Any:
    try:
        return onboard.get_at(raw, path)
    except (KeyError, IndexError, TypeError, onboard.OnboardError):
        return None


def _is_placeholder(value: Any) -> bool:
    return isinstance(value, str) and bool(onboard.PLACEHOLDER.match(value))


def change_lines(entry: dict) -> list[str]:
    """One line per field the entry changes: the current value and the new one."""
    raw = _raw(entry["slug"], entry["new"])
    lines = []
    for path, value in entry["set"].items():
        old = _old_value(raw, path)
        old = None if _is_placeholder(old) else old
        mark = "  (sealed field: approved next)" if plan_mod.is_sealed_path(path) and not entry["new"] else ""
        lines.append(f"    {path}: {_shown_value(old)} -> {_shown_value(value)}{mark}")
    for path in entry["unset"]:
        lines.append(f"    {path}: {_shown_value(_old_value(raw, path))} -> (removed)")
    return lines


def schedule_lines(entry: dict, keychain) -> tuple[list[str], str | None]:
    """The lane and slot the schedule change would take, and the capacity refusal when there is one. Planned in
    memory only: nothing is written."""
    if not entry["schedule"]:
        return [], None
    from mseo.runner import schedule, schedule_set

    shown = [f"    schedule: {k.replace('_', ' ')} {v}" for k, v in entry["schedule"].items()]
    if entry["new"]:
        return shown + ["    placed in its lane and slot when the command runs"], None
    values = schedule_set.parse(entry["schedule"].get("weekly"), entry["schedule"].get("monthly_days"),
                                entry["schedule"].get("monthly_time"))
    ws = workspace_mod.open(entry["slug"], keychain=keychain)
    preview = schedule_set.Preview(ws, values)
    got = schedule.plan(preview)
    if got.slot is None or schedule_set._too_early(preview):
        return shown, f"{entry['slug']}: " + schedule.refusal(preview, got)
    unit = schedule.slots.UNIT_MIN[got.lane]
    extra = f", {got.slot * unit} minutes after the requested time" if got.slot else ""
    return shown + [f"    placed: {got.lane} lane, {got.weekday} slot {got.slot}{extra}"], None


def wake_line(plan: Plan) -> str | None:
    from mseo.runner import wake

    if not plan.wake and not any(e["schedule"] for e in plan.workspaces):
        return None
    try:
        current = wake.current_wake()
        now = f"{current.days} {current.time}" if current else "none"
    except wake.WakeUnknown:
        now = "unknown"
    return f"  wake: now {now} -> {plan.wake or 'recomputed from the new schedule when it runs'}"


def show_plan(plan: Plan, steps: list[Step], keychain, out=print) -> str | None:
    """Print the plan's page, each change with its old and new value, then every command. Returns a capacity refusal
    text when the schedule cannot be placed (nothing is asked then), else None."""
    out(f"Setup plan from page {plan.page_id}, written {plan.issued_at.strftime('%Y-%m-%d %H:%M')} UTC")
    refusal = None
    for entry in plan.workspaces:
        out(f"\n{entry['slug']}" + ("  (new workspace)" if entry["new"] else ""))
        lines = change_lines(entry)
        sched, why = schedule_lines(entry, keychain)
        refusal = refusal or why
        for line in [*lines, *sched]:
            out(line)
        for source in entry["credentials"]:
            out(f"    credential {source}: typed at a hidden prompt, never shown")
    wake = wake_line(plan)
    if wake:
        out("\nMachine\n" + wake)
    out("\nCommands")
    for i, step in enumerate(steps, 1):
        out(f"  {i}. {step.shown()}" + (f"   ({step.why})" if step.why else ""))
    return refusal


# ---------------------------------------------------------------- running

def _status(result) -> tuple[str | None, list]:
    """The JSON `status` and `notes` a `workspace init --json` run printed; (None, []) when it is not JSON."""
    try:
        data = json.loads(result.stdout or "")
    except ValueError:
        return None, []
    if not isinstance(data, dict):
        return None, []
    return data.get("status"), [n for n in data.get("notes") or [] if isinstance(n, str)]


def stop_reason(step: Step, result) -> str | None:
    """Why a finished step stops the run (the table in section 3), or None when the run goes on."""
    code = result.returncode
    if step.kind in (INIT_NO_PROMPT, INIT):
        status, notes = _status(result)
        if status is None:
            return f"it printed no status (exit {code})"
        if step.kind == INIT_NO_PROMPT:
            applied = [n for n in notes if "not applied" in n]
            if applied:
                return applied[0].strip()
            return None if status in NO_PROMPT_STATUSES else f"status {status}"
        return None if status in INTERACTIVE_STATUSES else (
            "it stopped before every value and credential was filled in" if status == "incomplete" else f"status {status}")
    if step.kind == DOCTOR:
        return None if code in (0, 1) else f"doctor could not run (exit {code})"
    return None if code == 0 else f"exit {code}"


def run_steps(steps: list[Step], out=print) -> str | None:
    """Run every step but the last (the page write) in order. Returns the stop text, or None when all ran."""
    exe = mseo_bin()
    body = steps[:-1]
    for i, step in enumerate(body, 1):
        out(f"\n[{i}/{len(steps)}] {step.shown()}")
        sys.stdout.flush()
        result = RUNNER([exe, *step.argv], capture=True) if step.capture else RUNNER([exe, *step.argv])
        why = stop_reason(step, result)
        if why:
            return f"stopped at: {step.shown()} ({why})"
    return None


def write_page(out=print) -> None:
    """The last step of every apply that passed the check, whatever the answer: a new plan key, so each plan runs once."""
    result = RUNNER([mseo_bin(), *PAGE])
    if result.returncode != 0:
        out(f"warning: the setup page was not rewritten (exit {result.returncode}); run: mseo setup page --open")


USED_FOLDER = "setup-used"


def _used_marker(plan: Plan):
    digest = hashlib.sha256(str(plan.page_id).encode("utf-8")).hexdigest()
    return lock.state_dir() / USED_FOLDER / digest


def plan_already_used(plan: Plan) -> bool:
    """True when this plan's page id was taken by an earlier apply (audit 2026-11-27, finding 6)."""
    return _used_marker(plan).exists()


def record_plan_used(plan: Plan) -> None:
    """Keep the SHA-256 of the plan's page id in the state folder (0600), so the link cannot run twice even when the
    page rewrite fails and the plan key stays."""
    marker = _used_marker(plan)
    private_files.write_private_text(marker, "used\n", lock.state_dir(), what="the used setup plans")


def apply_link(url: str, *, keychain, stdin, out=print) -> int:
    """The whole `setup apply --link`. Exit 0 when no step stopped the run, 1 when one did or the answer was N, 3 when
    the link is rejected, there is no terminal or another apply holds the lock."""
    try:
        plan = plan_mod.verify(url, keychain)
    except PlanRejected as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_COULD_NOT_RUN
    if not secrets_mod.is_terminal(stdin):
        print("error: setup apply needs a terminal: it asks before it runs anything", file=sys.stderr)
        return EXIT_COULD_NOT_RUN
    with lock.setup_lock() as held:
        if not held:
            print("error: another setup apply is running", file=sys.stderr)
            return EXIT_COULD_NOT_RUN
        if plan_already_used(plan):
            print("error: this plan link was already used; open the setup page again for a new one", file=sys.stderr)
            return EXIT_COULD_NOT_RUN
        steps = commands_for(plan, keychain)  # reads only; nothing has run yet
        hidden = not_as_shown(plan, steps)
        if hidden:  # refused like any other bad plan: not shown, not used up, the page and its key stay
            print(f"error: {hidden}", file=sys.stderr)
            return EXIT_COULD_NOT_RUN
        record_plan_used(plan)
        refusal = show_plan(plan, steps, keychain, out)
        if refusal:
            out(f"\n{refusal}\nNothing was run.")
            write_page(out)
            return EXIT_FAIL
        from mseo.workspace_cli import _flush_type_ahead

        _flush_type_ahead(stdin)
        print("\n" + PROMPT.format(n=len(steps)), end="", flush=True)
        if stdin.readline().strip().lower() not in ("y", "yes"):
            out("Nothing was run.")
            write_page(out)
            return EXIT_FAIL
        stopped = run_steps(steps, out)
        if stopped:
            out(f"\n{stopped}\nThe page is written again and shows what remains.")
        write_page(out)
        return EXIT_FAIL if stopped else EXIT_OK
