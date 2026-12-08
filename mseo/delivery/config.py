"""`delivery.toml`: the operator's own report-delivery settings (docs/designs/report-delivery.md, section 1).

Path: `MSEO_DELIVERY_CONFIG` or `~/.config/mseo/delivery.toml`. Keys: `agency_name` (the From display name, default
`AGT`) and `reply_to` (required, the owner's own address). mseo never writes this file and the address is never kept in
a repo, a workspace or a test fixture. Nothing is trusted from it at send: its values are read at approve, printed to
the operator, bound into the approval and only compared at send.
"""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from mseo import fsutil
from mseo.report import one_line

DEFAULT_AGENCY_NAME = "AGT"
EXAMPLE_REPLY_TO = "reply-to@example.com"
# customer.v2.json $defs/email: exactly one plain addr-spec (dot-atom local part, ASCII host): no quote, comment,
# bracket, colon, comma, semicolon or space (pentest 2026-11-27, P3). No `=?` either: a mail library reads it as the
# start of an encoded word and shows another address in the To header (security audit 2026-12-06).
EMAIL = re.compile(r"(?![^@]*=\?)[A-Za-z0-9.!#$&'*+/=?^_{|}~-]+@(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+[A-Za-z]{2,}")
NAME_CHARS = 80
NAME_REFUSED = re.compile(r'[<>"@\r\n]')


class DeliveryNotConfigured(Exception):
    """delivery.toml is missing or wrong; the message carries the line to set. Maps to exit 3."""


@dataclass(frozen=True)
class DeliveryConfig:
    agency_name: str
    reply_to: str


def config_path() -> Path:
    return Path(os.environ.get("MSEO_DELIVERY_CONFIG") or "~/.config/mseo/delivery.toml").expanduser()


def _read(path: Path) -> dict:
    try:
        return tomllib.loads(fsutil.read_regular(path).decode("utf-8"))
    except OSError as exc:
        raise DeliveryNotConfigured(f"{path} is missing or not a regular file ({type(exc).__name__}); create it with "
                                    f'the line reply_to = "<your own address>"') from exc
    except (ValueError, tomllib.TOMLDecodeError) as exc:
        raise DeliveryNotConfigured(f"{path} is not valid TOML ({type(exc).__name__})") from exc


def _agency_name(raw, path: Path) -> str:
    if raw is None:
        return DEFAULT_AGENCY_NAME
    name = one_line(raw) if isinstance(raw, str) else ""
    if not 1 <= len(name) <= NAME_CHARS or NAME_REFUSED.search(name) or name != raw.strip():
        raise DeliveryNotConfigured(f"{path}: agency_name must be 1 to {NAME_CHARS} plain characters with no "
                                    "< > \" @ or line break; set agency_name = \"AGT\" or remove the line")
    return name


def load() -> DeliveryConfig:
    """The settings, or DeliveryNotConfigured naming the line to set."""
    path = config_path()
    cfg = _read(path)
    reply_to = cfg.get("reply_to")
    if not isinstance(reply_to, str) or not EMAIL.fullmatch(reply_to.strip()) or reply_to.strip().lower() == EXAMPLE_REPLY_TO:
        raise DeliveryNotConfigured(f"{path}: reply_to is missing or is not a real address; add the line "
                                    'reply_to = "<your own address>" (not the example value)')
    return DeliveryConfig(_agency_name(cfg.get("agency_name"), path), reply_to.strip())
