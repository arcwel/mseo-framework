"""The workspace's sealed report recipients (`delivery.recipients` in customer.json)."""

from __future__ import annotations

from mseo import seal, workspace

PATH = "delivery.recipients"
MAX_RECIPIENTS = 5


def of(ws) -> list[str]:
    """The sealed recipients as stored on disk, stripped, lowercased and sorted; [] when the workspace has none. Two
    entries that differ only in case are one address twice: refused."""
    raw = seal.security_values(ws).get(PATH)
    if not raw:
        return []
    found = sorted(str(a).strip().lower() for a in raw)
    if len(set(found)) != len(found):
        raise workspace.ConfigInvalid(f"{ws.slug}: delivery.recipients lists the same address twice (case aside)")
    return found
