"""The delivery records outside the workspaces root: `<approvals folder>/<slug>/reports/<YYYY-MM>/` holds the approved
copies, `approval.json` and `sent.json`; `<slug>/reports/test-sent.json` lists the workspace's test sends.

Nothing here trusts a file an agent could write: every read and write goes through `private_files` with the approvals
folder as its root, so a symbolic link is refused and every folder is 0o700 and every file 0o600.
"""

from __future__ import annotations

import json
from pathlib import Path

from mseo import private_files
from mseo.ads import batch
from mseo.report import month_period

APPROVAL_SCHEMA = "mseo.report-approval/1"
SENT_SCHEMA = "mseo.report-sent/1"
TEST_SCHEMA = "mseo.report-test-sent/1"
WHAT = "report delivery records"
APPROVAL_FILE, SENT_FILE, TEST_FILE = "approval.json", "sent.json", "test-sent.json"
STATES = ("sending", "sent", "failed", "unknown")


class StoreError(Exception):
    """A delivery record is a link, not a regular file, not JSON or not the record it should be."""


def root() -> Path:
    """The approvals folder, looked up at call time (tests replace `ads.batch.approvals_dir`)."""
    try:
        return batch.approvals_dir()
    except batch.BatchError as exc:
        raise StoreError(str(exc)) from None


def report_dir(ws, month: str) -> Path:
    month_period(month)
    return root() / ws.slug / "reports" / month


def test_path(ws) -> Path:
    return root() / ws.slug / "reports" / TEST_FILE


def write_bytes(path: Path, data: bytes) -> None:
    try:
        private_files.write_private_bytes(path, data, root(), what=WHAT)
    except private_files.PrivateFileError as exc:
        raise StoreError(str(exc)) from None


def write_json(path: Path, data: object) -> None:
    try:
        private_files.write_private(path, data, root(), what=WHAT)
    except private_files.PrivateFileError as exc:
        raise StoreError(str(exc)) from None


def read_bytes(path: Path) -> bytes:
    """The record's bytes; FileNotFoundError when there is none; StoreError for a link or a non-file."""
    try:
        return private_files.read_private_bytes(path, what=WHAT)
    except private_files.PrivateFileError as exc:
        raise StoreError(str(exc)) from None


def read_json(path: Path, schema: str) -> dict:
    """A JSON record of `schema`; FileNotFoundError when there is none; StoreError when it is anything else."""
    data = read_bytes(path)
    try:
        rec = json.loads(data.decode("utf-8"))
    except ValueError as exc:
        raise StoreError(f"{path} is not valid JSON ({type(exc).__name__})") from None
    if not (isinstance(rec, dict) and rec.get("schema_version") == schema):
        raise StoreError(f"{path} is not a {schema} record")
    return rec


def load_approval(ws, month: str) -> dict | None:
    try:
        rec = read_json(report_dir(ws, month) / APPROVAL_FILE, APPROVAL_SCHEMA)
    except FileNotFoundError:
        return None
    if rec.get("workspace") != ws.slug or rec.get("month") != month:
        raise StoreError(f"the approval record is for {rec.get('workspace')} {rec.get('month')}, not {ws.slug} {month}")
    return rec


def load_sent(ws, month: str) -> dict | None:
    try:
        rec = read_json(report_dir(ws, month) / SENT_FILE, SENT_SCHEMA)
    except FileNotFoundError:
        return None
    if rec.get("workspace") != ws.slug or rec.get("month") != month or rec.get("state") not in STATES:
        raise StoreError(f"the send record is not a valid record for {ws.slug} {month}")
    return rec


def last_delivered(sent: dict | None) -> dict | None:
    """The newest send that reached the customer: the record itself when it says `sent`, else the last of its
    `history` (a correction that failed or is unclear keeps the earlier delivered sends there)."""
    if not sent:
        return None
    if sent.get("state") == "sent":
        return sent
    history = sent.get("history")
    return history[-1] if isinstance(history, list) and history and isinstance(history[-1], dict) else None


def load_tests(ws) -> list[dict]:
    """The workspace's test sends, oldest first ([] when it has had none)."""
    try:
        rec = read_json(test_path(ws), TEST_SCHEMA)
    except FileNotFoundError:
        return []
    entries = rec.get("entries")
    if not isinstance(entries, list):
        raise StoreError("the test-send record has no entries list")
    return entries


def add_test(ws, entry: dict) -> None:
    write_json(test_path(ws), {"schema_version": TEST_SCHEMA, "workspace": ws.slug, "entries": [*load_tests(ws), entry]})
