"""The report email's HTML part: the week's markdown report laid out as a styled email (tiles, callouts, tables)."""

from mseo import report_html

REPORT = """# Smith & Sons Body Shop: week 2026-W46

period 2026-11-09 to 2026-11-15, assembled 2026-11-18T15:47:14Z, report written 2026-11-18

## Headline

- Ad clicks rose from 63 to 156 (+148%), better
- Visits rose from 120 to 247 (+106%), better

## This week's actions

1. Block 14 search terms in all campaigns: 'free', 'diy'; approve with: mseo actions approve --workspace fx
2. Fix the website check 'image alt text' <script>alert(1)</script>

## This week vs last week

### Google Search

- Clicks from Google Search: 18 (last week 10, +8, +80%, better)
- Click-through rate: 1.8% (last week 1.1%, +0.8 points, better)

### Website visits

- Visits: 247 (last week 120, +127, +106%, better)

### Google Ads

- Spend: $113.90 (last week $131.21, -$17.31, -13%, better)
- Clicks: 156 (last week 63, +93, +148%, better)
- Conversions: 12 (last week 16, -4, -25%, worse)
- Not final yet: Google is still adding to this week's figures

## Details

### Ads by campaign

| Campaign | Spend | Clicks |
|---|---|---|
| Smith & Sons Repairs | $113.90 | 156 |

## Sources

| Source | Status |
|---|---|
| ga4 | ok |

## Shadow check

result: **pass**
"""


def test_the_tiles_lead_with_the_week_s_key_figures_and_their_change():
    html = report_html.render(REPORT)
    tiles = html.split("<!--tiles-->")[1].split("<!--/tiles-->")[0]
    assert "Visits" in tiles and ">247<" in tiles and "+106%" in tiles
    assert "Ad clicks" in tiles and ">156<" in tiles
    assert "Search clicks" in tiles and ">18<" in tiles
    assert "Conversions" in tiles and "-25%" in tiles


def test_a_worse_change_is_marked_by_symbol_and_accent_not_colour_alone():
    html = report_html.render(REPORT)
    row = html.split("Conversions")[-1].split("</tr>")[0]
    assert "&#9660;" in row and report_html.ACCENT in row and "worse" in row
    better = html.split("Visits")[-1].split("</tr>")[0]
    assert "&#9650;" in better and report_html.ACCENT not in better


def test_every_text_from_the_report_is_escaped():
    html = report_html.render(REPORT)
    assert "<script>" not in html and "&lt;script&gt;" in html


def test_headline_actions_tables_and_title_are_laid_out():
    html = report_html.render(REPORT)
    assert "Smith &amp; Sons Body Shop" in html and "2026-W46" in html
    assert "Ad clicks rose from 63 to 156" in html.split("<!--headline-->")[1].split("<!--/headline-->")[0]
    actions = html.split("<!--actions-->")[1].split("<!--/actions-->")[0]
    assert actions.count("<!--action-->") == 2
    assert "<th" in html and "Smith &amp; Sons Repairs" in html
    assert "Not final yet" in html and "<strong>pass</strong>" in html


def test_bookkeeping_sections_move_under_behind_the_numbers():
    html = report_html.render(REPORT)
    assert html.index("Behind the numbers") < html.index("Sources")
    assert html.index("Ads by campaign") < html.index("Behind the numbers")


def test_a_report_with_no_comparison_still_renders():
    html = report_html.render("# X: week 2026-W01\n\n## Headline\n\n- No comparison yet\n")
    assert "<!--tiles-->" not in html and "No comparison yet" in html


def test_the_earlier_figure_keeps_its_thousands_separator():
    html = report_html.render(REPORT.replace("- Clicks from Google Search: 18 (last week 10, +8, +80%, better)",
                                             "- Clicks from Google Search: 3,503 (last week 3,581, -78, -2%, worse)"))
    row = html.split("Clicks from Google Search")[-1].split("</tr>")[0]
    assert "last week 3,581" in row


def test_a_url_becomes_a_short_link():
    html = report_html.render(REPORT.replace(
        "2. Fix the website check 'image alt text' <script>alert(1)</script>",
        "2. Fix the website check 'image alt text' on https://body-shop.example/: 1 image(s) without alt: "
        "https://body-shop.example/wp-content/uploads/2026/03/Logo_Slim.png; re-check with: mseo site audit"),
        site="https://body-shop.example/")  # the workspace's own site: only its links keep the short label
    assert '<a href="https://body-shop.example/wp-content/uploads/2026/03/Logo_Slim.png"' in html
    assert ">Logo_Slim.png</a>" in html and ">body-shop.example</a>" in html
    assert ">https://body-shop.example/wp-content" not in html  # the full address is never the visible text


def test_only_web_addresses_are_linked():
    html = report_html.render(REPORT.replace("<script>alert(1)</script>", "javascript:alert(1) ftp://x.test/a"))
    assert "<a " not in html.split("<!--actions-->")[1].split("<!--/actions-->")[0]


def test_a_quoted_address_keeps_the_quote_outside_the_link():
    html = report_html.render(REPORT.replace("<script>alert(1)</script>", "'https://body-shop.example/estimate/'."),
                              site="https://body-shop.example/")
    assert '<a href="https://body-shop.example/estimate/"' in html and ">estimate</a>&#x27;." in html
