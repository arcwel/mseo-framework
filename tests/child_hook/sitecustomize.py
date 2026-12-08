"""Loaded (through PYTHONPATH) by the weekly child a test starts as a real process: its record ledger goes to the
test's own folder, never the operator's ~/.config/mseo/ledger. Production code takes that location from nowhere but
the operator's home, so this test-only hook replaces the function, as tests/isolation/sitecustomize.py does."""

import os

_LEDGER = os.environ.get("MSEO_TEST_LEDGER")
if _LEDGER:
    import pathlib as _pathlib

    import mseo.ledger as _ledger

    _ledger.root = lambda: _pathlib.Path(_LEDGER)
