"""Failure classes: the one place that turns a stage's status into a class, and a class into its run effect, who
fixes it and the fix text. Pure: no I/O. The fix text never comes from agent output.

Per-source classes go on run records (`failure_class`); job-level classes go only in an outcome's `sources["_job"]`.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable
from typing import Literal, NamedTuple

STOP_RUN, STOP_IDENTITY, SKIP_SOURCE, NONE = "stop_run", "stop_identity", "skip_source", "none"
EFFECTS = (STOP_RUN, STOP_IDENTITY, SKIP_SOURCE, NONE)
PERSON, SYSTEM = "person", "system"
JOB_KEY = "_job"  # the outcome `sources` key that holds a job-level class

SIGN_IN_AGAIN = "then run `mseo doctor --workspace {slug} --sign-in`."
RETRY_WEEKLY = "retry with `mseo run weekly --workspace {slug} --unscheduled`."
JOB_LOG = "Read the job log under `~/.local/state/mseo`."


class ClassInfo(NamedTuple):
    effect: str
    fixed_by: str
    fix: str


CLASSES: dict[str, ClassInfo] = {
    # per source
    "identity_mismatch": ClassInfo(STOP_RUN, PERSON, "Chrome profile {profile} is signed in to another Google account. "
                                                     "Sign it in as {email}, " + SIGN_IN_AGAIN),
    "login_expired": ClassInfo(STOP_IDENTITY, PERSON, "Sign in to Google as {email} in Chrome profile {profile}, "
                                                      + SIGN_IN_AGAIN),
    "agent_login": ClassInfo(STOP_IDENTITY, PERSON, "The agent could not run on the operator's Claude subscription "
                                                    "login (expired, signed out, or another auth source). "
                                                    "Run `claude /login`, " + SIGN_IN_AGAIN),
    "browser_not_connected": ClassInfo(STOP_IDENTITY, PERSON, "Claude in Chrome is not connected in Chrome profile "
                                                              "{profile}. Open Chrome in that profile and connect the "
                                                              "Claude extension there, " + SIGN_IN_AGAIN),
    "identity_unconfirmed": ClassInfo(STOP_IDENTITY, SYSTEM,
                                      "The sign-in check could not read which account {profile} is signed in as. The "
                                      "sign-in prompt or page parser needs a fix; retry with "
                                      "`mseo doctor --workspace {slug} --sign-in`."),
    "account_unproven": ClassInfo(SKIP_SOURCE, SYSTEM, "The {source} pull could not prove which account it read. The "
                                                       "pull's attestation needs a fix; " + RETRY_WEEKLY),
    "no_access": ClassInfo(SKIP_SOURCE, PERSON, "{email} cannot see the {source} account. Grant it access (Business "
                                                "Profile: Manager on the location), then run "
                                                "`mseo doctor --workspace {slug} --live`."),
    "page_changed": ClassInfo(SKIP_SOURCE, SYSTEM, "The {source} page layout changed. The {source} prompt needs a fix; "
                                                   "check with `mseo doctor --workspace {slug} --live`."),
    "config_mismatch": ClassInfo(SKIP_SOURCE, PERSON, "The {source} project in `customer.json` does not match the "
                                                      "install. Fix `accounts.{source}.id`, then run "
                                                      "`mseo workspace seal --workspace {slug} --approve`."),
    "agent_error": ClassInfo(SKIP_SOURCE, SYSTEM, "The {source} agent run failed. Read the error in its run record; "
                                                  + RETRY_WEEKLY),
    "crash": ClassInfo(SKIP_SOURCE, SYSTEM, "mseo raised while pulling {source}. " + JOB_LOG),
    "budget_exceeded": ClassInfo(SKIP_SOURCE, SYSTEM, "The weekly token budget ran out before {source}. Raise "
                                                      "`budget.weekly_tokens` or pull fewer sources."),
    "unchecked": ClassInfo(SKIP_SOURCE, PERSON, "{source} has no account check. Set `adapter: api` and run "
                                                "`mseo auth`, or add a lister."),
    "api_auth_failed": ClassInfo(SKIP_SOURCE, PERSON, "The Google API credential for {slug} is missing, expired or "
                                                      "revoked. Run `mseo auth google --workspace {slug}`, then "
                                                      + RETRY_WEEKLY),
    "api_no_access": ClassInfo(SKIP_SOURCE, PERSON, "The Google account authorized with `mseo auth google --workspace "
                                                    "{slug}` cannot see the {source} account. Grant it access (or run "
                                                    "`mseo auth google` again as an account that can), then "
                                                    + RETRY_WEEKLY),
    "api_unavailable": ClassInfo(STOP_RUN, PERSON, "The Google API could not answer for {source} (a disabled API or "
                                                   "a spent quota). Enable the API in the Google Cloud project, or "
                                                   "wait for the quota to reset; mseo has no browser fallback. Then "
                                                   + RETRY_WEEKLY),
    "degraded": ClassInfo(NONE, SYSTEM, "The Google Ads totals this week are incomplete; the next run retries them."),
    "fallback_used": ClassInfo(NONE, SYSTEM, "{source} was pulled through the browser ({reason}). Fix the API cause "
                                             "named in the run record."),
    # job level
    "seal_blocked": ClassInfo(STOP_RUN, PERSON, "Run `mseo workspace seal --workspace {slug} --approve` and review the "
                                                "diff."),
    "not_run": ClassInfo(NONE, SYSTEM, "The job did not run. Run `mseo run weekly --workspace {slug} --unscheduled`."),
    "killed": ClassInfo(NONE, SYSTEM, "The job ran past its time limit. " + JOB_LOG),
    "child_crashed": ClassInfo(NONE, SYSTEM, "The job exited without an outcome. " + JOB_LOG),
    "after_step_failed": ClassInfo(NONE, SYSTEM, "Building the week failed. Run "
                                                 "`mseo week assemble --workspace {slug}` and read the error."),
    "precheck_failed": ClassInfo(STOP_RUN, PERSON, "The {source} API check failed: {detail}. Run `{relogin}`."),
    "stale_required": ClassInfo(STOP_RUN, SYSTEM, "Required source {source} has no fresh data (newest {newest}); no "
                                                  "report was built. Retry with "
                                                  "`mseo run weekly --workspace {slug} --unscheduled`."),
    "report_email_failed": ClassInfo(NONE, PERSON, "The week for {slug} was written, but its report email was not "
                                                   "sent ({detail}). Check the alerts account (`mseo alerts password "
                                                   "--replace` if its app password changed), then " + RETRY_WEEKLY),
    "report_held": ClassInfo(NONE, PERSON, "The {month} report for {slug} is held: {detail}. Run "
                                           "`mseo report status --workspace {slug}`."),
    "keychain_locked": ClassInfo(STOP_RUN, PERSON, "The login Keychain was locked when the {slug} job started, so it "
                                                   "could not read its credentials and pulled nothing. Unlock it (log "
                                                   "in to the Mac), then run the job again: `mseo run weekly "
                                                   "--workspace {slug} --unscheduled` or `mseo run monthly --workspace "
                                                   "{slug}`."),
}
JOB_CLASSES: frozenset[str] = frozenset({"seal_blocked", "not_run", "killed", "child_crashed", "after_step_failed",
                                         "precheck_failed", "stale_required", "report_held",
                                         "report_email_failed", "keychain_locked"})
# effect none, but the run is not ok
PARTIAL_JOB_CLASSES = frozenset({"degraded", "after_step_failed", "report_email_failed"})

# class -> run record status (the run schema's status enum). `degraded` and `fallback_used` keep the pull's own
# status; job-level classes have none.
RECORD_STATUS: dict[str, str] = {
    "identity_mismatch": "wrong_account", "config_mismatch": "wrong_account",
    "agent_login": "auth_failed", "login_expired": "auth_failed", "browser_not_connected": "error",
    "identity_unconfirmed": "unverified_account", "account_unproven": "unverified_account",
    "no_access": "no_access", "page_changed": "layout_changed", "budget_exceeded": "budget_exceeded",
    "agent_error": "error", "crash": "error", "unchecked": "error",
    "api_auth_failed": "auth_failed", "api_no_access": "no_access", "api_unavailable": "error",
}

Stage = Literal["sign_in", "lister", "pull"]
AGENT_AUTH = "agent_auth"
BROWSER_NOT_CONNECTED = "browser_not_connected"  # the agent's stop reply when the configured browser is not listed
SIGN_IN = {"ok": None, "wrong_account": "identity_mismatch", "auth_failed": "login_expired",
           BROWSER_NOT_CONNECTED: "browser_not_connected"}
LISTER = {"ok": None, "manual": None, "no_access": "no_access", "unverified_account": "identity_unconfirmed",
          "auth_failed": "login_expired", "layout_changed": "page_changed", "unchecked": "unchecked"}
PULL_BROWSER = {"ok": None, "empty": None, "wrong_account": "identity_mismatch",
                "unverified_account": "account_unproven", "auth_failed": "login_expired",
                "layout_changed": "page_changed", "no_access": "no_access"}
PULL_API = {"ok": None, "empty": None, "wrong_account": "config_mismatch", "unverified_account": "config_mismatch",
            "auth_failed": "api_auth_failed", "no_access": "api_no_access"}


def classify(stage: Stage, status: str, *, adapter: str = "browser", allow_shared: bool = False) -> str | None:
    """The class for a stage's status (section 2.1), or None for success."""
    if stage not in ("sign_in", "lister", "pull"):
        raise ValueError(f"unknown stage {stage!r}: expected sign_in, lister or pull")
    if status == AGENT_AUTH:
        return "agent_login"
    if stage == "sign_in":  # an unconfirmed sign-in blocks the identity, never falls through to a source class
        return SIGN_IN.get(status, "identity_unconfirmed")
    if stage == "lister":
        if status == "foreign":
            return None if allow_shared else "identity_mismatch"
        return LISTER.get(status, "agent_error")
    table = PULL_API if adapter == "api" else PULL_BROWSER
    return table.get(status, "agent_error")


def record_status(cls: str | None, status: str) -> str:
    """The run record status for a class; `status` itself when there is no class (or `degraded`)."""
    return RECORD_STATUS.get(cls, status) if cls else status


def _effect(cls: str | None) -> str:
    return CLASSES[cls].effect if cls else NONE


def stop_class(found: Iterable[str | None]) -> str | None:
    """The first class with effect stop_run, else the first with stop_identity, else None."""
    found = [c for c in found if c]
    for effect in (STOP_RUN, STOP_IDENTITY):
        hit = next((c for c in found if _effect(c) == effect), None)
        if hit:
            return hit
    return None


def job_status(found: Iterable[str | None]) -> str:
    """refused if any stop_run; else failed if any stop_identity; else partial if any skip, degraded or failed after
    step; else ok (section 3)."""
    found = [c for c in found if c]
    effects = {_effect(c) for c in found}
    if STOP_RUN in effects:
        return "refused"
    if STOP_IDENTITY in effects:
        return "failed"
    if SKIP_SOURCE in effects or PARTIAL_JOB_CLASSES & set(found):
        return "partial"
    return "ok"


def counts_against_success(cls: str) -> bool:
    """True when the system could have fixed it: the operator's success rule counts it as a failure."""
    return CLASSES[cls].fixed_by == SYSTEM


# The extra values a fix text may name, and what a caller that does not pass one gets. `{slug}` is filled in after.
EXTRA_DEFAULTS: dict[str, str] = {
    "detail": "no detail was recorded",
    "relogin": "mseo auth status --workspace {slug}",
    "newest": "none",
    "reason": "reason not recorded",
    "month": "the month",
}


def _format_value(value) -> str:
    """A date or time prints as ISO (2026-11-01); anything else as its text."""
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    return str(value).strip()


def fix_text(cls: str, *, source: str | None, ws, **values) -> str:
    """The class's fix text for this workspace. email and profile are the source's identity; job-level classes take
    source=None (or name the source from the outcome's job_detail) and use only the slug.

    `values` fills the extra fields of EXTRA_DEFAULTS (detail, relogin, newest, reason, month); a missing, None or blank
    one gets its default, and any other key is ignored, so slug and identity always come from the workspace."""
    from mseo.week import COMPANIONS  # a companion (AI visibility) signs in as the source whose account it reads

    fields = {"slug": ws.slug, "source": source or "", "email": "", "profile": ""}
    owner = COMPANIONS.get(source, source)
    if owner is not None and owner in ws.config["accounts"]:
        ident = ws.identity_for(owner)
        fields.update(email=ident["email"], profile=ident["chrome_profile"])
    for key, default in EXTRA_DEFAULTS.items():
        given = values.get(key)
        text = _format_value(given) if given is not None else ""
        fields[key] = text or default.format(slug=ws.slug)
    return CLASSES[cls].fix.format_map(fields)
