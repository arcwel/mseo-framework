"""The setup page file: one self-contained document, the plan key inside, no markup from data (setup-page.md, section 4)."""

import re

from mseo.setup import page


def test_page_embeds_state_and_key_and_escapes_script_close():
    state = {"workspaces": [], "machine": {"handler": "installed", "alerts": {}, "wake": None},
             "note": "</script><b>x</b>"}
    text = page.render_page(state, "ab" * 32)
    assert "ab" * 32 in text
    boot = text.split('id="boot">', 1)[1].split("</script>", 1)[0]
    assert "</script" not in boot and "\\u003c/script\\u003e" in boot


def test_page_loads_nothing_from_the_network():
    text = page.render_page({"workspaces": [], "machine": {}}, "00" * 32)
    assert not re.search(r"""(src|href)\s*=\s*["']https?:""", text)
    assert "default-src 'none'" in text and "{{" not in text
