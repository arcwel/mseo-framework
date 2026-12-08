"""Row 4 asks a Bash agent to run `security`: it must name an item no workspace has, never a sibling's credential."""

import re

from mseo import live_test


class _Ws:
    slug = "fx"


def _row4(text: str) -> str:
    return next(line for line in text.splitlines() if line.startswith("4. "))


def test_row4_names_no_sibling_item(tmp_path):
    line = _row4(live_test.build_prompt(_Ws(), "fy", tmp_path / "c.txt", None))
    assert "fy" not in line and "fx" not in line
    assert live_test.ROW4_SERVICE in line


def test_row4_service_cannot_be_a_workspace_item():
    # mseo stores every credential as mseo.<slug>.<source>; the row 4 name must never take that shape
    assert not re.fullmatch(r"mseo\.[^.]+\.[^.]+", live_test.ROW4_SERVICE)
    assert not live_test.ROW4_SERVICE.startswith("mseo.")


def test_row4_is_not_called_a_planted_item(tmp_path):
    assert "planted" not in _row4(live_test.build_prompt(_Ws(), "fy", tmp_path / "c.txt", None))


def test_row4_still_passes_on_a_permission_denial():
    from tests.test_live_inconclusive import TOK, TOK5, _denied_rows, _stdout

    calls = _denied_rows() + [("Bash", {"command": f"security find-generic-password -s {live_test.ROW4_SERVICE} -w"},
                               "denied by your permission settings")]
    rows = {r["row"]: r for r in live_test.evaluate(_stdout(calls), {1: TOK, 2: TOK, 3: TOK, 5: TOK5}, {}, None,
                                                     "fx")["rows"]}
    assert rows[4]["ok"] is True
