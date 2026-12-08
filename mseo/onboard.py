"""`mseo workspace init SLUG`: the guided onboarding (docs/designs/workspace-init.md).

Every `<...>` placeholder in customer.json is a question, asked in file order and validated against the schema rule
for its path. Credentials are asked with hidden input and written to the Keychain through the same path as
`secret set`. The config is written after every accepted answer, so quitting (Ctrl-D or Ctrl-C) loses nothing and a
re-run asks only what is still a placeholder. `--set PATH=VALUE` and `--answers FILE` fill fields without prompting;
secrets always prompt. Without a terminal and with placeholders left, exit 3 lists them.
"""

from __future__ import annotations

import copy
import getpass
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from mseo import secrets as secrets_mod
from mseo import workspace as workspace_mod
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_OK
from mseo.fsutil import write_json_atomic
from mseo.workspace import CONFIG_FILE, WorkspaceError
from mseo import fsutil

PLACEHOLDER = re.compile(r"^<(.*)>$", re.S)
TOKEN = re.compile(r"\.([A-Za-z_][A-Za-z0-9_]*)|\[(\d+)\]|\['((?:[^'\\]|\\.)*)'\]")
RETRIES = 3
# Credential fields shown while typing. Anything not listed here is hidden, so a new secret field is never echoed.
PLAIN_FIELDS = {"site", "user", "username", "email"}

# Fields filled from another answer instead of asked: the CMS is the business site unless --set says otherwise.
COPIES = {"$.cms.site": "$.business.site"}
# The wording rules are asked as one loop of plain phrases, not as the template's never[0] and always placeholders.
WORDING_NEVER = "$.content.wording.never[0]"
WORDING = "$.content.wording"
# Keys a pull cannot run without, asked when their parent account is configured. Enter skips, named as a blocker.
NEEDED = (
    ("$.accounts.google_ads.scripts_sheet_id",
     "the ID of the Google Ads report Sheet, from its URL between /d/ and /edit (runbook step 1)",
     "the Google Ads pull cannot run until it is set"),
)
# NEEDED keys a Google API adapter does without: the Google Ads API reads no Sheet. With the enabled check in
# needed(), this is the rule doctor._sheet_item uses.
NOT_FOR_API = {"$.accounts.google_ads.scripts_sheet_id"}
# Keys the runbook adds later. Offered once per run when absent; Enter skips.
OPTIONAL = (
    ("$.site_audit.indexnow_key",
     "the IndexNow key you host at https://<domain>/<key>.txt, 8 to 128 characters (runbook step 7)"),
    ("$.site_audit.psi_key_env",
     "the name of the shell variable that will hold the PageSpeed Insights API key, usually MSEO_PSI_KEY (runbook step 6)"),
)
BANNER = ("Answer each question and press Enter. Ctrl-D saves what you have typed so far and stops; run the same "
          "command again to continue.")


class OnboardError(WorkspaceError):
    """Maps to exit 3."""


@dataclass
class Question:
    path: str                  # JSON path of the value, or of the dict entry whose key is the placeholder
    hint: str                  # the text inside the angle brackets
    key_of: str | None = None  # for a placeholder key: the path of the dict that holds it

    @property
    def label(self) -> str:
        return self.path[2:] if self.path.startswith("$.") else self.path


# ---------------------------------------------------------------- paths

def _tokens(path: str) -> list[str | int]:
    if not isinstance(path, str) or not path.startswith("$"):
        raise OnboardError(f"bad path {path!r}: must start with $")
    out: list[str | int] = []
    pos = 1
    for m in TOKEN.finditer(path):
        if m.start() != pos:
            raise OnboardError(f"bad path {path!r}")
        if m.group(1) is not None:
            out.append(m.group(1))
        elif m.group(2) is not None:
            out.append(int(m.group(2)))
        else:
            out.append(re.sub(r"\\(.)", r"\1", m.group(3)))
        pos = m.end()
    if pos != len(path) or not out:
        raise OnboardError(f"bad path {path!r}")
    return out


def _quote(key: str) -> str:
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
        return f".{key}"
    return "['" + key.replace("\\", "\\\\").replace("'", "\\'") + "']"


def get_at(raw: Any, path: str) -> Any:
    node = raw
    for t in _tokens(path):
        node = node[t]
    return node


def has_path(raw: Any, path: str) -> bool:
    try:
        get_at(raw, path)
        return True
    except (KeyError, IndexError, TypeError):
        return False


def set_at(raw: dict, path: str, value: Any, *, create: bool = False) -> None:
    """Set a value at an existing path. With `create`, missing objects along the way are made (optional keys)."""
    toks = _tokens(path)
    node = raw
    for i, t in enumerate(toks):
        last = i == len(toks) - 1
        if isinstance(node, dict):
            if t not in node:
                if not create:
                    raise OnboardError(f"{path}: no such field in {CONFIG_FILE}")
                if not last:
                    node[t] = {}
            if last:
                node[t] = value
            else:
                node = node[t]
        elif isinstance(node, list):
            if not isinstance(t, int) or t >= len(node):
                raise OnboardError(f"{path}: no such list item in {CONFIG_FILE}")
            if last:
                node[t] = value
            else:
                node = node[t]
        else:
            raise OnboardError(f"{path}: {'.'.join(map(str, toks[:i]))} is a value, not an object")


def remove_at(raw: dict, path: str) -> None:
    """Remove the field at `path` (an object key). A missing field is an error, never a silent no-op."""
    toks = _tokens(path)
    if not toks:
        raise OnboardError(f"{path}: cannot remove the whole file")
    node = raw
    for t in toks[:-1]:
        if isinstance(node, dict) and t in node:
            node = node[t]
        elif isinstance(node, list) and isinstance(t, int) and t < len(node):
            node = node[t]
        else:
            raise OnboardError("no such field")
    if not isinstance(node, dict) or toks[-1] not in node:
        raise OnboardError("no such field")
    del node[toks[-1]]


# ---------------------------------------------------------------- questions

def questions(raw: dict) -> list[Question]:
    """Every placeholder in file order. Comment keys (leading underscore) are skipped."""
    out: list[Question] = []

    def walk(node: Any, path: str) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if k.startswith("_"):
                    continue
                m = PLACEHOLDER.match(k)
                if m:
                    out.append(Question(f"{path}{_quote(k)}", m.group(1), key_of=path))
                    continue
                walk(v, f"{path}{_quote(k)}")
        elif isinstance(node, list):
            for i, v in enumerate(node):
                walk(v, f"{path}[{i}]")
        elif isinstance(node, str):
            m = PLACEHOLDER.match(node)
            if m:
                out.append(Question(path, m.group(1)))

    walk(raw, "$")
    return out


def missing_fields(raw: dict) -> list[str]:
    """The paths of every placeholder still in `raw`, in file order (the questions `workspace init` would ask)."""
    return [q.path for q in questions(raw)]


def phrase_pattern(text: str) -> str:
    """A wording rule from what the operator typed. /.../ is a regex used as given; anything else is a plain phrase,
    matched as whole words in any case with any spacing between them."""
    text = text.strip()
    if len(text) >= 2 and text.startswith("/") and text.endswith("/"):
        pattern = text[1:-1]
    else:
        words = text.split()
        pattern = r"\s+".join(re.escape(w) for w in words)
        if re.match(r"\w", words[0]):
            pattern = r"\b" + pattern
        if re.search(r"\w$", words[-1]):
            pattern += r"\b"
    try:
        re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"not a valid regex ({exc})") from None
    return pattern


def _pending(raw: dict, q: Question) -> bool:
    """Is the question's placeholder still in the config? An earlier step (a copy, the wording loop) may have filled it."""
    try:
        if q.key_of:
            return _tokens(q.path)[-1] in get_at(raw, q.key_of)
        return isinstance(get_at(raw, q.path), str) and bool(PLACEHOLDER.match(get_at(raw, q.path)))
    except (KeyError, IndexError, TypeError):
        return False


def _errors(raw: dict) -> set[tuple[str, str]]:
    m = workspace_mod.SCHEMA_VERSION_RE.match(str(raw.get("schema_version", "")))
    if not m:
        raise OnboardError(f"{CONFIG_FILE} $.schema_version must look like customer/N")
    return {(e.json_path, e.message) for e in workspace_mod._validator(int(m.group(1))).iter_errors(raw)}


def _account_sources() -> set[str]:
    """The account sources `mseo pull` knows. Imported late: the adapters pull in modules that import this one."""
    from mseo.adapters import browser_pull, business_profile, open_seo
    return set(browser_pull.SOURCES) | {business_profile.SOURCE, open_seo.SOURCE}


def _refuse_unknown_account(raw: dict, path: str) -> None:
    """--set may add an account source the template lacks, but only one the framework pulls: a typo (ga5) is refused."""
    tokens = _tokens(path)
    if len(tokens) >= 2 and tokens[0] == "accounts" and isinstance(tokens[1], str):
        name = tokens[1]
        if name not in raw.get("accounts", {}) and not name.startswith("_") and name not in _account_sources():
            raise OnboardError(f"unknown account source {name!r} (known: {', '.join(sorted(_account_sources()))})")


def try_change(raw: dict, change: Callable[[dict], None]) -> tuple[dict, str | None]:
    """Apply `change` to a copy. Returns (new_raw, None) when no new schema error appeared, else (raw, message).
    Comparing the error sets before and after catches an error reported at a parent (an unknown key is reported
    at `$`) and never confuses `$.business` with `$.business_profile`."""
    before = _errors(raw)
    candidate = copy.deepcopy(raw)
    change(candidate)
    new = sorted(_errors(candidate) - before)
    if new:
        path, message = new[0]
        return raw, f"{path}: {message}" if path != "$" else message
    return candidate, None


# ---------------------------------------------------------------- prompters

class TerminalPrompter:
    """Prompts on stderr (so --json stdout stays pure), answers from the terminal, hidden ones through getpass."""

    def ask(self, prompt: str, *, hidden: bool = False) -> str:
        if hidden:
            return getpass.getpass(prompt + ": ", stream=sys.stderr)
        print(prompt + ": ", end="", file=sys.stderr, flush=True)
        return input()


class NoPrompter:
    """--no-prompt, or no TTY: every question is unanswered."""

    def ask(self, prompt: str, *, hidden: bool = False) -> str:
        raise EOFError


# ---------------------------------------------------------------- the run

def prompt_payload(ws, source: str, ask: Callable[..., str], *, with_optional: bool = False) -> dict:
    """Ask for each key of `source`'s payload through `ask(prompt, hidden=bool)`: keys in PLAIN_FIELDS are shown as
    typed, every other key is hidden. The WordPress site defaults to cms.site. With `with_optional` the source's own
    optional keys (not the consent keys a command records) are asked too; Enter skips one. EOFError from `ask`
    reaches the caller."""
    keys = secrets_mod.PAYLOAD_KEYS[source]
    payload = {}
    for key in keys:
        hidden = key not in PLAIN_FIELDS
        default = ws.config["cms"]["site"] if (source == "wordpress" and key == "site") else None
        label = f"{source} {key}" + (f" (Enter for {default})" if default else "")
        payload[key] = ask(label, hidden=hidden) or default or ""
    if with_optional:
        for key in secrets_mod.OPTIONAL_KEYS.get(source, ()):
            if key in secrets_mod.CONSENT_KEYS:
                continue
            answer = ask(f"{source} {key} (optional; Enter to skip)", hidden=key not in PLAIN_FIELDS)
            if answer:
                payload[key] = answer
    return payload


class SecretPrompter:
    """Asks on the terminal for `secret set --prompt`: a hidden answer through getpass, a plain one through input,
    each with its question as the prompt text. Never reads a pipe."""

    def ask(self, prompt: str, *, hidden: bool = False) -> str:
        if hidden:
            return getpass.getpass(prompt + ": ")
        return input(prompt + ": ").strip()


class Session:
    """One onboarding run: the config, where it is written, how to ask and how to report."""

    def __init__(self, slug: str, folder: Path, raw: dict, prompter, out: Callable[[str], None]):
        self.slug, self.folder, self.raw, self.prompter, self.out = slug, folder, raw, prompter, out
        self.cfg = folder / CONFIG_FILE
        self.notes: list[str] = []  # things left undone, for the summary

    def save(self) -> None:
        write_json_atomic(self.cfg, self.raw, ensure_ascii=False)

    def note(self, text: str) -> None:
        self.notes.append(text)
        self.out(f"  {text}")

    def ask(self, prompt: str, *, hidden: bool = False) -> str:
        answer = self.prompter.ask(prompt, hidden=hidden)
        return answer if hidden else answer.strip()

    # -- one question

    def answer_value(self, q: Question, given: Any) -> bool:
        """Fill one value. Returns False only when the operator stopped (EOF)."""
        hint = q.hint
        for attempt in range(RETRIES):
            if given is not None:
                answer, given, from_terminal = str(given).strip(), None, False
            else:
                try:
                    answer, from_terminal = self.ask(f"{q.label} ({hint})"), True
                except EOFError:
                    return False
            if PLACEHOLDER.match(answer):
                problem = "still a <...> placeholder"
            else:
                self.raw, problem = try_change(self.raw, lambda r, a=answer: set_at(r, q.path, a))
            if problem is None:
                self.save()
                return True
            if not from_terminal:
                self.note(f"{q.label}: not applied ({problem})")
                return True
            if attempt == RETRIES - 1:
                self.note(f"{q.label}: left unfilled ({problem})")
                return True
            hint = f"{q.hint}; {problem}"
        return True

    def answer_key(self, q: Question, given: Any) -> bool:
        """Fill a placeholder key and its value (the wording.always entry)."""
        d = get_at(self.raw, q.key_of)
        old_key = _tokens(q.path)[-1]
        value_hint = str(d[old_key]).strip("<>")
        hint = q.hint
        for attempt in range(RETRIES):
            if isinstance(given, dict) and "key" in given and "value" in given:
                key, value, given, from_terminal = str(given["key"]).strip(), str(given["value"]).strip(), None, False
            elif given is not None:
                self.note(f"{q.label}: not applied (an entry needs {{\"key\": ..., \"value\": ...}})")
                return True
            else:
                try:
                    key = self.ask(f"{q.label} (the key: {hint})")
                    value = self.ask(f"{q.key_of[2:]}[{key!r}] (its value: {value_hint})")
                    from_terminal = True
                except EOFError:
                    return False
            if not key or PLACEHOLDER.match(key):
                problem = "the key is empty or still a placeholder"
            elif key in d:
                problem = f"an entry {key!r} already exists"
            else:
                def rename(r, key=key, value=value):
                    target = get_at(r, q.key_of)
                    items = [(key, value) if k == old_key else (k, v) for k, v in target.items()]
                    target.clear()
                    target.update(items)
                self.raw, problem = try_change(self.raw, rename)
            if problem is None:
                self.save()
                return True
            if not from_terminal:
                self.note(f"{q.label}: not applied ({problem})")
                return True
            if attempt == RETRIES - 1:
                self.note(f"{q.label}: left unfilled ({problem})")
                return True
            hint = f"{q.hint}; {problem}"
        return True

    def copy(self, q: Question) -> bool:
        """Fill a COPIES field from its source when the source is answered. False when it still has to be asked."""
        source = COPIES[q.path]
        value = get_at(self.raw, source) if has_path(self.raw, source) else None
        if not isinstance(value, str) or PLACEHOLDER.match(value):
            return False
        self.raw, problem = try_change(self.raw, lambda r: set_at(r, q.path, value))
        if problem:
            return False
        self.save()
        self.out(f"  {q.label}: {value} (same as {source[2:]})")
        return True

    def wording(self) -> bool:
        """The wording rules as a loop: a phrase to avoid, then what to write instead. Enter on an empty phrase ends
        it. Saved after every entry. Returns False only when the operator stopped before giving any answer."""
        self.out("wording rules: phrases this business never wants in its copy. Type a plain phrase (matched as whole "
                 "words, any case) or /a regex/; Enter on an empty line when done.")
        never, always, answered = [], {}, False
        while True:
            try:
                phrase = self.ask("content.wording.never (a phrase to avoid, e.g. painless; Enter when done)")
            except EOFError:
                break
            answered = True
            if not phrase:
                break
            try:
                pattern = phrase_pattern(phrase)
            except ValueError as exc:
                self.out(f"  {exc}; type it again")
                continue
            if pattern.lower() in (p.lower() for p in never):
                self.out("  already listed")
                continue
            try:
                use = self.ask(f"content.wording.always (what to write instead of {phrase!r}; Enter for none)")
            except EOFError:
                use = ""
            candidate_never, candidate_always = [*never, pattern], {**always, **({pattern: use} if use else {})}

            def change(r, n=candidate_never, a=candidate_always):
                w = get_at(r, WORDING)
                w["never"], w["always"] = n, a
            self.raw, problem = try_change(self.raw, change)
            if problem:
                self.out(f"  not added ({problem})")
                continue
            never, always = candidate_never, candidate_always
            self.save()
        if not answered:
            return False
        if not never:
            self.raw, _ = try_change(self.raw, lambda r: get_at(r, WORDING).update(never=[], always={}))
            self.save()
            self.note("content.wording: no rules yet; add them later with --set or by editing customer.json")
        return True

    # -- the other steps

    def removals(self, paths) -> None:
        """--unset entries: remove a field; the schema must still accept the file, so a required field stays."""
        for path in paths:
            try:
                self.raw, problem = try_change(self.raw, lambda r, p=path: remove_at(r, p))
            except OnboardError as exc:
                problem = str(exc)
            if problem:
                self.note(f"{path}: not removed ({problem})")
            else:
                self.note(f"{path}: removed")
                self.save()

    def updates(self, given: dict) -> None:
        """--set / --answers entries that were not placeholders: plain field updates. A missing object along the path
        is created (an account source the template does not carry, such as business_profile); the schema still has
        to accept the result, so an unknown top-level key or a bad value is refused."""
        for path, value in given.items():
            try:
                _refuse_unknown_account(self.raw, path)
                value = _coerce(self.raw, path, value)
                self.raw, problem = try_change(self.raw, lambda r, p=path, v=value: set_at(r, p, v, create=True))
            except OnboardError as exc:
                problem = str(exc)
            if problem:
                self.note(f"{path}: not applied ({problem})")
            else:
                self.save()

    def credentials(self, ws, keychain) -> tuple[list[str], list[str]]:
        """Ask for each missing credential. Returns (stored services, missing services)."""
        stored, missing = [], []
        for source in secrets_mod.PAYLOAD_KEYS:
            if source in secrets_mod.COMMAND_CREDENTIALS:  # obtained by its own command, never typed in
                continue
            if source in secrets_mod.OPTIONAL_SOURCES:  # only some customers have it: stored with mseo secret set
                continue
            service = secrets_mod.service_name(ws.slug, source)
            if keychain.exists(service, ws.slug):
                continue
            self.out(f"credential {source}: {secrets_mod.CREDENTIAL_HELP.get(source, '')}".rstrip())
            later = f"mseo secret set --workspace {ws.slug} --source {source}"
            try:
                go = self.ask(f"store the {source} credential now? (Enter = yes, n = skip for now)")
            except EOFError:
                missing.append(service)
                self.note(f"credential {service}: not stored; run: {later}")
                continue
            if go.lower() in ("n", "no", "skip"):
                missing.append(service)
                self.note(f"credential {service}: skipped; store it later: {later}")
                continue
            try:
                payload = prompt_payload(ws, source, self.ask)
            except EOFError:
                missing.append(service)
                self.note(f"credential {service}: not stored; run: mseo secret set --workspace {ws.slug} --source {source}")
                continue
            try:
                secrets_mod.validate_payload(ws, source, payload)
                keychain.set(service, ws.slug, payload)
            except (secrets_mod.CredentialError, secrets_mod.SecretExists) as exc:
                missing.append(service)
                self.note(f"credential {service}: not stored ({exc})")
                continue
            stored.append(service)
            self.out(f"  stored {service}")
        return stored, missing

    def needed(self) -> list[str]:
        written = []
        for path, label, blocker in NEEDED:
            parent = path.rsplit(".", 1)[0]
            if has_path(self.raw, path) or not has_path(self.raw, parent):
                continue
            account = get_at(self.raw, parent)
            if not account.get("enabled", True):
                continue  # doctor checks only enabled sources (Workspace.enabled_sources)
            if path in NOT_FOR_API and account.get("adapter") == "api":
                continue
            try:
                answer = self.ask(f"{path[2:]} (needed: {label}; Enter to skip for now)")
            except EOFError:
                answer = ""
            if answer:
                self.raw, problem = try_change(self.raw, lambda r, p=path, a=answer: set_at(r, p, a, create=True))
                if not problem:
                    self.save()
                    written.append(path)
                    continue
                self.note(f"{path[2:]}: not set ({problem}); {blocker}")
            else:
                self.note(f"{path[2:]}: not set; {blocker}")
        return written

    def profile(self, ws, setup) -> str | None:
        """Point the identity's Chrome profile downloads at the inbox, the step the browser pulls depend on."""
        name = ws.config["identity"]["chrome_profile"]
        later = f"mseo identity profile --workspace {ws.slug}"
        try:
            go = self.ask(f"point the {name} Chrome profile's downloads at data/inbox, which browser pulls need? "
                          "(Enter = yes, n = skip)")
        except EOFError:
            go = "n"
        if go.lower() in ("n", "no", "skip"):
            self.note(f"Chrome downloads not set; browser pulls find no file until you run: {later}")
            return None
        try:
            result = setup(ws)
        except Exception as exc:  # noqa: BLE001 - a missing profile is reported, never a crash mid-onboarding
            self.note(f"Chrome downloads not set ({exc}); run: {later}")
            return None
        if result.get("changed"):
            self.out(f"  {result['message']}")
        else:
            self.note(f"Chrome downloads not set: {result['message']}")
        return result.get("message")

    def optional(self) -> list[str]:
        written = []
        for path, label in OPTIONAL:
            if has_path(self.raw, path):
                continue
            try:
                answer = self.ask(f"{path[2:]} (optional: {label}; Enter to skip)")
            except EOFError:
                break
            if not answer:
                continue
            self.raw, problem = try_change(self.raw, lambda r, p=path, a=answer: set_at(r, p, a, create=True))
            if problem:
                self.note(f"{path[2:]}: skipped ({problem})")
            else:
                self.save()
                written.append(path)
        return written


def _load_answers(path: Path | None) -> dict:
    if path is None:
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise OnboardError(f"answers file {path}: {exc}") from None
    if not isinstance(data, dict):
        raise OnboardError(f"answers file {path}: must be a JSON object of path: value")
    return data


def schema_type_at(raw: dict, path: str) -> str | None:
    """The schema `type` of the scalar or container at `path`, or None when the schema cannot place it (not in the
    schema, or under oneOf/anyOf). Walks `properties` for keys and `items` for list indexes, following local $refs."""
    m = workspace_mod.SCHEMA_VERSION_RE.match(str(raw.get("schema_version", "")))
    if not m:
        return None
    schema = workspace_mod.load_schema(int(m.group(1)))
    node = schema
    for token in _tokens(path):
        node = workspace_mod._resolve(node, schema)
        step = node.get("properties", {}).get(token) if isinstance(token, str) else node.get("items")
        if not isinstance(step, dict):
            return None
        node = step
    node = workspace_mod._resolve(node, schema)
    kind = node.get("type")
    return kind if isinstance(kind, str) else None


def _coerce(raw: dict, path: str, value: Any) -> Any:
    """A string value (from --set) becomes the schema's type at its path; any other value keeps its type."""
    if not isinstance(value, str):
        return value
    kind = schema_type_at(raw, path)
    try:
        if kind == "integer":
            return int(value)
        if kind == "number":
            return float(value)
        if kind == "boolean":
            return {"true": True, "false": False}[value]
        if kind in ("array", "object"):
            return json.loads(value)
    except (ValueError, KeyError) as exc:
        raise OnboardError(f"{path}: {value!r} is not a valid {kind} ({type(exc).__name__})") from None
    return value


def set_fields(slug: str, values: dict) -> dict:
    """Write several fields of a workspace's customer.json at once: all of them or none. Each value is checked by
    the schema (no new error may appear) and a string is coerced to the type the schema gives its path. Raises
    OnboardError naming the first rejected path, with nothing written. Returns the values as written."""
    workspace_mod.cwd_guard(slug)
    cfg = workspace_mod.workspace_dir(slug) / CONFIG_FILE
    try:
        raw = fsutil.read_regular_json(cfg)
    except (OSError, ValueError) as exc:
        raise OnboardError(f"{cfg}: could not be read ({exc})") from None
    written = {}
    for path, value in values.items():
        _tokens(path)
        _refuse_unknown_account(raw, path)
        value = _coerce(raw, path, value)
        raw, problem = try_change(raw, lambda r, p=path, v=value: set_at(r, p, v, create=True))
        if problem:
            raise OnboardError(f"{path}: not applied ({problem})")
        written[path] = value
    write_json_atomic(cfg, raw, ensure_ascii=False)
    return written


def _parse_sets(sets) -> dict:
    out = {}
    for item in sets or ():
        if "=" not in item:
            raise OnboardError(f"--set needs PATH=VALUE, got {item!r}")
        path, value = item.split("=", 1)
        _tokens(path)  # a malformed path is a usage error, before anything is read
        out[path] = value
    return out


def run(slug: str, prompter, keychain, *, answers_file: Path | None = None, sets=(), unsets=(), out: Callable = print,
        profile_setup: Callable | None = None) -> dict:
    """The whole onboarding for one workspace. Returns the summary the CLI emits. `profile_setup(ws)` points the
    identity's Chrome downloads at the inbox; None skips that step (tests, and callers without Chrome)."""
    workspace_mod.cwd_guard(slug)
    folder = workspace_mod.workspace_dir(slug)  # validates the slug and refuses links before any read or write
    cfg = folder / CONFIG_FILE
    if not cfg.is_file():
        raise OnboardError(f"no {CONFIG_FILE} in {folder}: run mseo workspace new {slug} first")
    given = {**_load_answers(answers_file), **_parse_sets(sets)}
    try:
        raw = fsutil.read_regular_json(cfg)
    except ValueError as exc:
        raise OnboardError(f"{cfg}: not valid JSON ({exc})") from None
    for path in unsets:
        _tokens(path)  # a malformed path is a usage error, before anything is written
    s = Session(slug, folder, raw, prompter, out)
    s.removals(unsets)

    todo = questions(raw)
    out(f"{slug}: {len(todo)} value(s) to fill in {CONFIG_FILE}")
    if todo and not isinstance(prompter, NoPrompter):
        out(BANNER)
    for_questions = {q.path: given.pop(q.path) for q in todo if q.path in given}
    s.updates(given)  # plain field updates first: they need no terminal
    # Given answers first, so an unanswered placeholder earlier in the file never drops a later --set/--answers value.
    for q in todo:
        if q.path in for_questions:
            (s.answer_key if q.key_of else s.answer_value)(q, for_questions[q.path])
    for q in questions(s.raw):
        if q.path in for_questions:
            continue  # given but refused: reported in the notes, not asked again
        if not _pending(s.raw, q):
            continue  # filled by an earlier step in this loop
        if q.path in COPIES and s.copy(q):
            continue
        if q.path == WORDING_NEVER:
            if not s.wording():
                break
            continue
        handler = s.answer_key if q.key_of else s.answer_value
        if not handler(q, None):
            break

    missing = missing_fields(s.raw)
    summary = {"slug": slug, "missing": missing, "stored": [], "credentials_missing": [], "needed": [], "optional": [],
               "profile": None, "notes": s.notes}
    if missing:
        out(f"{CONFIG_FILE}: {len(missing)} value(s) still need filling in")
        out("\n".join(f"  {p[2:]}" for p in missing))
        out(f"run again: mseo workspace init {slug}")
        return {"status": "incomplete", **summary}

    ws = workspace_mod.open(slug, keychain=keychain)
    stored, cred_missing = s.credentials(ws, keychain)
    needed = s.needed()
    optional = s.optional()
    profile = s.profile(ws, profile_setup) if profile_setup else None
    summary.update(stored=stored, credentials_missing=cred_missing, needed=needed, optional=optional, profile=profile)

    from mseo import doctor

    report = doctor.run(workspace_mod.open(slug, keychain=keychain))
    for c in report.checks:
        out(f"{'ok ' if c['ok'] else 'NO '} {c['check']} ({c['detail']})")
    summary["doctor"] = report.checks
    if cred_missing:
        out(f"not finished: {', '.join(cred_missing)}; run again: mseo workspace init {slug}")
        return {"status": "incomplete", **summary}
    from mseo import seal as seal_mod

    failed = [c["check"] for c in report.checks if not c["ok"] and c["check"] != "seal current"]
    if failed:
        out(f"doctor: {len(failed)} check(s) failed (the NO lines); fix them, then: cd {seal_mod.framework_root()} && "
            f"bin/mseo workspace seal --workspace {slug} --pull-test")
        return {"status": "checks_failed", **summary}
    out(f"next: cd {seal_mod.framework_root()} && bin/mseo workspace seal --workspace {slug} --pull-test")
    return {"status": "ok", **summary}


# ---------------------------------------------------------------- CLI

def cmd_init(args, ctx) -> int:
    interactive = not args.no_prompt and sys.stdin.isatty()
    prompter = TerminalPrompter() if interactive else NoPrompter()
    if ctx.keychain is None:
        ctx.keychain = secrets_mod.Keychain()
    lines: list[str] = []
    want_json = getattr(args, "json", False)

    def out(line: str) -> None:
        lines.append(line)
        if interactive or not want_json:
            print(line, file=sys.stderr, flush=True)  # the operator sees progress as it happens

    try:
        from mseo import identity

        result = run(args.slug, prompter, ctx.keychain, answers_file=Path(args.answers) if args.answers else None,
                     sets=args.set, unsets=args.unset, out=out, profile_setup=identity.set_profile_downloads if interactive else None)
    except KeyboardInterrupt:
        print(f"\nstopped; what you typed is saved. Run again: mseo workspace init {args.slug}", file=sys.stderr)
        return EXIT_COULD_NOT_RUN
    if want_json:
        print(json.dumps({k: v for k, v in result.items()}, indent=2, default=str))
    from mseo.exits import EXIT_FAIL

    return {"ok": EXIT_OK, "checks_failed": EXIT_FAIL}.get(result["status"], EXIT_COULD_NOT_RUN)


def register_init(wsub, parents) -> None:
    i = wsub.add_parser("init", parents=[parents.json],
                        help="Guided onboarding: fill customer.json, store the credentials, run doctor (no --workspace)")
    i.add_argument("slug")
    i.add_argument("--answers", metavar="FILE", help="JSON object of path: value for the non-secret fields")
    i.add_argument("--set", action="append", default=[], metavar="PATH=VALUE", help="Write one field without prompting")
    i.add_argument("--unset", action="append", default=[], metavar="PATH",
                   help="Remove one optional field (e.g. a temporary identity_override); a required field is refused")
    i.add_argument("--no-prompt", action="store_true", help="Never ask: fill from --answers and --set, then report what is missing")
    i.set_defaults(func=cmd_init, command_id="workspace init")
