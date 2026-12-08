"""Loaded only by the isolation suite (its folder is put on PYTHONPATH for the case's subprocess).

1. Installs an audit hook that logs every path opened or listed and every subprocess argv, one JSON line each,
   to the file named by MSEO_AUDIT_LOG.
2. Swaps mseo.secrets.Keychain's methods for a JSON-file keychain at MSEO_FAKE_KEYCHAIN, so a case never touches
   the real Keychain. This file is test code: the framework itself has no switch that turns a fake on.
"""

import json
import os
import sys

_LOG = os.environ.get("MSEO_AUDIT_LOG")
_FD = os.open(_LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600) if _LOG else None
_EVENTS = {"open", "os.listdir", "os.scandir", "subprocess.Popen", "os.chdir", "os.rename", "os.remove", "os.mkdir",
           "shutil.copyfile", "shutil.rmtree", "os.replace", "socket.connect", "socket.getaddrinfo"}


def _hook(event, args):
    if _FD is None or event not in _EVENTS:
        return
    try:
        if event.startswith("socket."):  # a real connection or name lookup: no isolation case may make one
            rec = {"event": event, "address": str(args[1] if event == "socket.connect" else args[0])}
        elif event == "subprocess.Popen":
            rec = {"event": event, "executable": str(args[0]), "argv": [str(a) for a in (args[1] or [])], "cwd": os.getcwd()}
        else:
            first = args[0] if args else None
            if isinstance(first, int):
                return  # an fd, already logged when opened
            rec = {"event": event, "path": os.fsdecode(first) if first is not None else ".", "cwd": os.getcwd()}
            if event in ("os.rename", "os.replace", "shutil.copyfile") and len(args) > 1:
                rec["dest"] = os.fsdecode(args[1])
        os.write(_FD, (json.dumps(rec) + "\n").encode())
    except Exception:  # noqa: BLE001 - logging must never change the command's behavior
        pass


sys.addaudithook(_hook)

_KEYCHAIN = os.environ.get("MSEO_FAKE_KEYCHAIN")
if _KEYCHAIN:
    import mseo.secrets as _secrets

    def _load():
        try:
            with open(_KEYCHAIN, encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return {}

    def _save(items):
        with open(_KEYCHAIN, "w", encoding="utf-8") as fh:
            json.dump(items, fh)

    def _key(service, account):
        return f"{service}|{account}"

    def exists(self, service, account):
        return _key(service, account) in _load()

    def get(self, service, account):
        items = _load()
        if _key(service, account) not in items:
            raise _secrets.MissingCredential(f"no Keychain item {service} (account {account})")
        return items[_key(service, account)]

    def set_(self, service, account, payload, replace=False):
        items = _load()
        if _key(service, account) in items and not replace:
            raise _secrets.SecretExists(f"Keychain item {service} exists; pass --replace to overwrite it")
        items[_key(service, account)] = payload
        _save(items)

    def delete(self, service, account):
        items = _load()
        found = items.pop(_key(service, account), None) is not None
        _save(items)
        return found

    def probe_read(self, service, account):  # the run-start lock probe: an unlocked file keychain answers
        return None

    _secrets.Keychain.exists, _secrets.Keychain.get, _secrets.Keychain.set = exists, get, set_
    _secrets.Keychain.delete, _secrets.Keychain.probe_read = delete, probe_read

# 3. No network in an isolation case: WordPress and link checks answer from memory. Also test code only.
if os.environ.get("MSEO_FAKE_NET"):
    import mseo.cms.wordpress as _wp
    import mseo.content.check as _check
    import mseo.content.links as _links
    import mseo.publish as _publish

    def _ok(url, timeout=20):
        return {"url": url, "status": 200, "ok": True}

    _posted = {}

    def _request(site, user, pw, method, path, payload=None, query=None):
        if path == "wp/v2/users/me":
            return 200, {"id": 1, "name": user, "roles": ["editor"], "capabilities": {}}
        if method == "POST":
            _posted.update(payload, id=42, link=f"{site}/{payload.get('slug', 'x')}/")
            return 201, dict(_posted)
        if path.startswith("wp/v2/posts/"):
            return 200, {**_posted, "content": {"raw": _posted.get("content", "")}}
        return 200, []

    _wp.request = _request
    _wp.public_status = lambda url: 200
    _wp.fetch_published = lambda site: [{"id": 1, "slug": "a", "date": "2026-11-01T09:00:00", "status": "publish",
                                         "title": {"rendered": "A"}, "content": {"rendered": "B"}, "link": site + "/a/"}]
    _check.check_url = _links.check_url = _publish.check_url = _ok

    # 4. No `claude` CLI either: `mseo doctor` asks it for the agent's login status (mseo.agent_login). Signed in.
    import subprocess as _subprocess

    import mseo.agent_login as _agent_login

    #    `claude --version` (the seal records it and needs a recent one) answers a fixed recent version.
    _agent_login.RUNNER = lambda argv, *, env, timeout: _subprocess.CompletedProcess(
        argv, 0, "2.1.310 (Claude Code)" if argv[1:] == ["--version"] else '{"loggedIn": true}', "")

# 5. Approval records go to the case's own folder. Production code takes the location from nowhere but the operator's
#    home (no variable moves it), so this test-only hook replaces the function.
_APPROVALS = os.environ.get("MSEO_FAKE_APPROVALS")
if _APPROVALS:
    import pathlib as _pathlib

    import mseo.ads.batch as _batch

    _batch.approvals_dir = lambda: _pathlib.Path(_APPROVALS)

# 5b. Seal signing: the setting file and the markers live in the case's own folder, not the operator's ~/.config/mseo.
_SIGNING = os.environ.get("MSEO_FAKE_SIGNING")
if _SIGNING:
    import pathlib as _pathlib

    import mseo.signing as _signing

    _signing.marker_dir = lambda: _pathlib.Path(_SIGNING) / "signing-markers"
    _signing.settings_file = lambda: _pathlib.Path(_SIGNING) / "mseo.toml"

    # 5c. The record ledger (~/.config/mseo/ledger) likewise lives in the case's own folder.
    import mseo.ledger as _ledger

    _ledger.root = lambda: _pathlib.Path(_SIGNING) / "record-ledger"

    # ... and in the weekly job's child, which `run weekly` starts as another process without this hook: it gets
    # only tests/child_hook, which moves the ledger and nothing else.
    import mseo.runner.wrap as _wrap

    _real_supervise = _wrap.supervise

    def _supervise(argv, *, env=None, keep=(), **kw):
        env = {**(os.environ if env is None else env),
               "PYTHONPATH": str(_pathlib.Path(__file__).resolve().parent.parent / "child_hook"),
               "MSEO_TEST_LEDGER": str(_pathlib.Path(_SIGNING) / "record-ledger")}
        return _real_supervise(argv, env=env, keep=(*keep, "PYTHONPATH"), **kw)

    _wrap.supervise = _supervise


# 6. Nothing an isolation case does may reach the network (audit 2026-11-22 L2). Whatever the fakes above do not
#    answer (the site audit's own fetches) fails here, in-process, the way an unresolvable host does: no real lookup,
#    no socket, and the same result on every machine.
if os.environ.get("MSEO_FAKE_NET"):
    import socket as _socket

    def _no_lookup(host, *args, **kwargs):
        raise _socket.gaierror(8, f"no network in an isolation case (lookup of {host})")

    _socket.getaddrinfo = _no_lookup
