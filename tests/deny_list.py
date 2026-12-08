"""Deny-list (/2) seals for the migration tests: `workspace seal` now writes only allow-list (/3) seals, but a /2 seal
on disk keeps working (adopt_siblings, check_seal's sibling check) until the operator re-seals it."""

from __future__ import annotations

import json
from pathlib import Path

from mseo import seal, signing
from mseo.fsutil import write_json_atomic


def v2_settings(settings: dict, sibs: list[str], roots: list[Path]) -> dict:
    """`settings` as a /2 seal wrote them: the sibling rules first in both lists, no allow list, no file-tool block."""
    out = json.loads(json.dumps(settings))
    deny, reads = seal._sibling_rules(sibs, roots)
    fs = out["sandbox"]["filesystem"]
    out["permissions"].pop("blockReadsOutsideWorkingDirectories", None)
    out["permissions"]["deny"] = deny + out["permissions"]["deny"]
    fs.pop("allowRead", None)
    user_roots = {str(p) for p in seal._spellings(*map(Path, seal.USER_FILE_ROOTS), Path.home(), *roots)}
    fs["denyRead"] = reads + [p for p in fs["denyRead"] if p not in user_roots]
    return out


def as_deny_list(ws) -> dict:
    """Rewrite the workspace's current /3 seal as the /2 seal of its present siblings, hashes and signature in step."""
    root = ws.root.parent
    raw = seal._sealed_raw_root()
    roots = seal._spellings(*([raw] if raw else []), root)
    sibs = seal.siblings(ws.slug, root)
    record = json.loads(ws.path(".mseo", "seal.json").read_text())
    paths = {"settings_sha256": ws.path(".claude", "settings.json")}
    if record.get("pull_settings_sha256") is not None:
        paths["pull_settings_sha256"] = ws.path(".claude", seal.PULL_SETTINGS)
    for key, path in paths.items():
        write_json_atomic(path, v2_settings(json.loads(path.read_text()), sibs, roots))
        record[key] = seal.sha256_file(path)
    record.update(schema=seal.SEAL_SCHEMA_V2, siblings=sibs)
    record.pop("claude_version", None)
    record = signing.resign(ws, record)
    write_json_atomic(ws.path(".mseo", "seal.json"), record)
    return record
