"""Two operator traps found while delivering the first live report (2026-11-27).

1. `workspace init --set '$.delivery.recipients=[...]'` must write a list, not refuse the JSON text as "not of type
   'array'" (the operator had to edit customer.json by hand).
2. `secret set` started at a terminal without --prompt must not sit silently waiting for JSON on stdin: it says what
   to do instead, and reads nothing.
"""

import io
import json

from mseo import cli
from mseo.exits import EXIT_COULD_NOT_RUN, EXIT_OK
from tests.fakes import FakeKeychain

OWNER = "owner@example.com"
OTHER = "second@example.com"


def _raw(root, slug):
    return json.loads((root / slug / "customer.json").read_text())


def test_set_writes_report_recipients_from_a_json_list(root):
    value = json.dumps([OWNER, OTHER])
    code = cli.main(["workspace", "init", "fx", "--no-prompt", "--set", f"$.delivery.recipients={value}"],
                    keychain=FakeKeychain())
    assert code in (EXIT_OK, EXIT_COULD_NOT_RUN)  # fx may still miss credentials; the field must be written
    assert _raw(root, "fx")["delivery"]["recipients"] == [OWNER, OTHER]


def test_set_still_refuses_a_recipient_that_is_not_an_address(root):
    before = _raw(root, "fx").get("delivery")
    cli.main(["workspace", "init", "fx", "--no-prompt", "--set", '$.delivery.recipients=["not an address"]'],
             keychain=FakeKeychain())
    assert _raw(root, "fx").get("delivery") == before


class _Tty(io.StringIO):
    """A terminal on stdin: reading it would block. Records any read and returns an empty line."""

    reads = 0

    def isatty(self):
        return True

    def read(self, *_):
        type(self).reads += 1
        return ""


def test_secret_set_at_a_terminal_without_prompt_says_what_to_do(root, capsys):
    kc = FakeKeychain()
    _Tty.reads = 0
    code = cli.main(["secret", "set", "--workspace", "fx", "--source", "pagespeed"], keychain=kc, stdin=_Tty())
    assert _Tty.reads == 0, "secret set read a terminal stdin instead of saying what to do"
    assert code == EXIT_COULD_NOT_RUN
    err = capsys.readouterr().err
    assert "secret set --workspace fx --source pagespeed --prompt" in err
    assert not kc.items


def test_secret_set_still_reads_piped_json(root):
    kc = FakeKeychain()
    code = cli.main(["secret", "set", "--workspace", "fx", "--source", "pagespeed"], keychain=kc,
                    stdin=io.StringIO(json.dumps({"key": "k" * 39})))
    assert code == EXIT_OK
    assert ("mseo.fx.pagespeed", "fx") in kc.items
