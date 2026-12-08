"""Hold the Mac awake while a scheduled job runs (docs/designs/schedule-wake.md, section 6).

`hold_awake()` starts `caffeinate -i -w <this pid>` in its own session. caffeinate holds the idle-sleep assertion until
the job's process exits, a crash included, so the assertion goes with the job. Callers use it as `power.hold_awake()`
(the module attribute), so a test can replace it.
"""

from __future__ import annotations

import os
import subprocess
import sys

CAFFEINATE = "/usr/bin/caffeinate"


def hold_awake() -> None:
    """Start the assertion and return. A caffeinate that cannot start costs one line on stderr; the job goes on.
    MSEO_NO_CAFFEINATE=1 starts nothing: the isolation suite sets it so no case runs another program."""
    if os.environ.get("MSEO_NO_CAFFEINATE"):
        return
    try:
        subprocess.Popen([CAFFEINATE, "-i", "-w", str(os.getpid())], start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as exc:
        print(f"warning: could not hold the Mac awake ({exc}); the job goes on and may be slept through",
              file=sys.stderr)
