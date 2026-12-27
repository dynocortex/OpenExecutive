"""The allowlist of HTML that may carry the AI line (orchestrator.html_allowlist).

One test per row of the design's test plan (T1-T29), named by row.
"""
from __future__ import annotations

import time

import pytest

from openexecutive.orchestrator import disclosure
from openexecutive.orchestrator.html_allowlist import MAX_HTML_BYTES, refusal


def ok(text: str, **kw: bool) -> None:
    assert refusal(text, **kw) is None, (text, refusal(text, **kw))


def no(text: str, why: str = "", **kw: bool) -> None:
    got = refusal(text, **kw)
    assert got is not None, text
    assert why in got, (text, got)


@pytest.mark.parametrize("text", ["<p>a</p><!-- x -->", "<!--[if mso]><p>a</p><![endif]-->", "<p>a</p><!x>", "<?xml?>"])
def test_t1_comments_and_bang_markup_are_refused(text: str) -> None:
    no(text, "<")


@pytest.mark.parametrize("text", [
    "<!DOCTYPE html><p>Hi</p>",
    '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Transitional//EN" '
    '"http://www.w3.org/TR/xhtml1/DTD/xhtml1-transitional.dtd"><p>Hi</p>',
])
def test_t2_a_doctype_passes(text: str) -> None:
    ok(text)


@pytest.mark.parametrize("tag", ["svg", "section", "select", "noembed", "noframes", "plaintext", "xmp", "marquee",
                                 "fencedframe", "style", "script", "title", "textarea", "details"])
def test_t3_a_tag_off_the_list_is_refused(tag: str) -> None:
    no(f"<p>a</p><{tag}>x</{tag}>", f"tag {tag}")


@pytest.mark.parametrize("text", ["<div>a", "<b>a", "<blockquote>" * 5 + "a", "<ul><li>a", "<dl><dd>a",
                                  "<table><tr><td>a", "<span>a", "<html><head>"])
def test_t4_an_element_left_open_is_refused(text: str) -> None:
    no(text, "open")


@pytest.mark.parametrize("text", ["<div>x<s>y</div>", "<b><i>x</b></i>", "<div><span>x</div></span>"])
def test_t5_a_formatting_element_past_its_parent_or_out_of_order_is_refused(text: str) -> None:
    no(text, "still open")


def test_t6_a_slash_doesnt_close_a_div() -> None:
    no("<div/>x", "div left open")
    ok("<div/>x</div><br/>")


@pytest.mark.parametrize("text", ["<p>one<p>two", "<p>one<div>two</div>", "<p>Hi", "<p>a</p></p>", "<p>a<ul><li>b</ul>"])
def test_t7_a_p_closes_as_a_browser_closes_it(text: str) -> None:
    ok(text)


@pytest.mark.parametrize("text", ["<li>a</li>", "<dd>a</dd>", "<td>a</td>", "<tr><td>a</td></tr>", "<div><li>a</li></div>",
                                  "<table><div>a</div></table>"])
def test_t8_list_and_table_parts_outside_their_container_are_refused(text: str) -> None:
    no(text)


@pytest.mark.parametrize("attr", ['onclick="x"', 'class="x"', 'id="x"', "hidden", "popover", "inert", 'title="x"'])
def test_t9_an_attribute_off_the_list_is_refused(attr: str) -> None:
    no(f"<p {attr}>a</p>", "attribute")


def test_t10_link_target_and_rel() -> None:
    ok('<a href="https://x.example" target="_blank" rel="noopener noreferrer">x</a>')
    no('<a href="https://x.example" target="_top">x</a>', "target")
    no('<a href="https://x.example" rel="opener">x</a>', "rel")
    no('<a href="javascript:alert(1)">x</a>', "link")


def test_t11_meta_only_with_utf8() -> None:
    ok('<html><head><meta charset="utf-8"></head><body><p>a</p></body></html>')
    ok('<meta http-equiv="Content-Type" content="text/html; charset=UTF-8"><p>a</p>')
    no('<meta charset="iso-2022-jp"><p>a</p>', "meta")
    no('<meta name="viewport" content="width=9000"><p>a</p>', "meta")


@pytest.mark.parametrize("text", ['<table width="100000"><tr><td>a</td></tr></table>', '<img src="https://x.example/a.png" width="801">',
                                  '<hr width="5000">', '<table border="11"><tr><td>a</td></tr></table>',
                                  '<table cellpadding="200"><tr><td>a</td></tr></table>', '<td height="9000">'])
def test_t12_sizes_in_attributes_have_limits(text: str) -> None:
    no(text, "value")


@pytest.mark.parametrize("text", ['<div style="font-family:a&#59 display:none">a</div>', '<p style="color:#fff&#59;display:none">a</p>',
                                  '<p style="&#100;isplay:none">a</p>', '<a href="&#106;avascript:x">a</a>'])
def test_t13_character_references_are_decoded_before_the_check(text: str) -> None:
    no(text)


@pytest.mark.parametrize(("prop", "inside", "outside", "limit"), [
    ("margin", "0 auto", "-5px", "40px"),
    ("padding", "8px 12px", "41px", "40px"),
    ("border", "1px solid #ccc", "11px solid #ccc", "10px dashed red"),
    ("width", "50%", "801px", "800px"),
    ("max-width", "600px", "101%", "100%"),
    ("font-size", "14px", "9px", "48px"),
    ("font-size", "12pt", "37pt", "8pt"),
    ("line-height", "1.4", "0.5", "3"),
    ("color", "#333333", "rgba(0,0,0,0)", "rgb(255,255,255)"),
    ("background-color", "#fff", "transparent", "white"),
    ("font-family", "Arial, 'Helvetica Neue', sans-serif", "Arial(x)", "a"),
    ("font-weight", "bold", "950", "900"),
    ("text-align", "center", "start", "justify"),
    ("vertical-align", "top", "-9999px", "baseline"),
    ("white-space", "nowrap", "break-spaces", "pre-wrap"),
    ("border-collapse", "collapse", "inherit", "separate"),
])
def test_t14_each_property_has_a_value_rule(prop: str, inside: str, outside: str, limit: str) -> None:
    ok(f'<p style="{prop}:{inside}">a</p>')
    no(f'<p style="{prop}:{outside}">a</p>', prop)
    ok(f'<p style="{prop}:{limit}">a</p>')


@pytest.mark.parametrize("style", ["color:#000 !important", "color:/**/#000", "color:\\23 000", "background:url(x)",
                                   "width:expression(1)", "color:var(--x)", "@import x", "color:hsl(0,0%,0%)"])
def test_t15_escapes_comments_and_functions_in_styles_are_refused(style: str) -> None:
    no(f'<p style="{style}">a</p>')


@pytest.mark.parametrize("style", ["font-size:3em", "font-size:200%", "font-size:larger", "font-size:2rem", "line-height:10px",
                                   "line-height:1em"])
def test_t16_relative_font_sizes_and_line_height_lengths_are_refused(style: str) -> None:
    no(f'<div style="{style}">a</div>')


@pytest.mark.parametrize("colour", ["transparent", "rgba(255,255,255,0.1)", "#ffffff00", "currentcolor", "Canvas", "rgb(300,0,0)"])
def test_t17_colours_with_alpha_or_from_the_system_are_refused(colour: str) -> None:
    no(f'<p style="color:{colour}">a</p>', "color")
    no(f'<font color="{colour}">a</font>', "color")


@pytest.mark.parametrize("text", ['<div style="text-decoration:line-through">a</div>',
                                  '<div style="text-decoration:line-through 40px #ffffff">a</div>',
                                  '<body style="text-decoration:underline">a</body>', '<s>a'])
def test_t18_decorations_other_than_underline_are_refused(text: str) -> None:
    no(text)
    ok('<p style="text-decoration:underline">a</p><p style="text-decoration:none">b</p>')


@pytest.mark.parametrize("text", ['<body style="margin-left:21px">a</body>', '<body style="padding:30px">a</body>',
                                  '<html dir="rtl"><body>a</body></html>', '<body style="width:100px">a</body>',
                                  '<body style="min-width:9000px">a</body>'])
def test_t19_html_and_body_are_held_tighter(text: str) -> None:
    no(text)
    ok('<body style="margin:20px;background-color:#fafafa">a</body>')


def test_t20_a_body_over_90_kb_is_refused() -> None:
    no("<p>" + "a" * MAX_HTML_BYTES + "</p>", "90 KB")
    ok("<p>" + "a" * (MAX_HTML_BYTES // 2) + "</p>")


@pytest.mark.parametrize("text", ["Call with Ann <ann@example.com>", "Join: <https://meet.example/abc>", "Room <TBD>",
                                  "Ann <ann@example.com>\nJoin <https://meet.example/abc?x>\nNotes <follow-up>"])
def test_t21_google_addresses_links_and_short_words_pass(text: str) -> None:
    ok(text, description=True)
    assert disclosure.add_mail_line(text, bare=True).endswith(disclosure.BARE_MAIL_LINE)


@pytest.mark.parametrize("text", ["<https://meet.example/a hidden>", "<https://meet.example/a\thidden>",
                                  "<https://meet.example/a\x0bhidden>", "<https://meet.example/hidden>",
                                  "<https://meet.example/x/Popover>", "<https://meet.example/a=b>", "<x/hidden>",
                                  "Notes <svg>", "<select>", "<noembed>", "<noframes>", "<plaintext>", "<xmp>"])
def test_t22_google_shapes_that_could_hide_are_refused(text: str) -> None:
    no(text, description=True)


@pytest.mark.parametrize("text", ["<p>Hi", "<b>Hi", '<body bgcolor="#ffffff">Hi</body>', "<html lang='en'>Hi"])
def test_t23_google_descriptions_leave_nothing_open(text: str) -> None:
    no(text, description=True)
    ok("<html><body><p>Hi</p></body></html>", description=True)


@pytest.mark.parametrize("text", ['<p style="color:#ffffff">Hi</p>', "<p>Hi<table><tr><td>x</td></tr></table></p>",
                                  "<big><big>Hi</big></big>"])
def test_t23a_google_descriptions_refuse_styles_big_and_a_table_inside_a_p(text: str) -> None:
    no(text, description=True)


def test_t23b_google_descriptions_keep_simple_formatting() -> None:
    ok('<font size="6">Big</font><h1>Title</h1><p>Plain</p><table><tr><td>x</td></tr></table>', description=True)


def test_t24_the_line_in_other_markup_doesnt_count() -> None:
    line = disclosure.mail_line()
    styled = f'<p>Hi</p><p style="color:#ffffff;background-color:#ffffff">{line}</p>'
    out = disclosure.add_mail_line(styled, as_html=True)
    assert out != styled and out.endswith(disclosure._html_block(line))
    bare = f"<p>Hi</p><p>{line}</p>"
    assert disclosure.add_mail_line(bare, as_html=True).endswith(disclosure._html_block(line))


def test_t25_our_own_block_counts_and_passes_where_a_tag_could_start() -> None:
    line = disclosure.mail_line()
    once = disclosure.add_mail_line("<p>Hi</p>", as_html=True)
    assert disclosure.add_mail_line(once, as_html=True) == once
    assert disclosure.html_refusal(once) is None
    quoted = f"<p>New</p><blockquote>{once}</blockquote>"
    assert disclosure.html_refusal(quoted) is None
    assert disclosure.add_mail_line(quoted, as_html=True).endswith(disclosure._html_block(line))


def test_t25a_our_own_block_inside_a_double_quoted_attribute_is_refused() -> None:
    block = disclosure._html_block(disclosure.BARE_MAIL_LINE)
    assert disclosure.html_refusal(f'<img src="https://x.example/a.png" alt="{block}<div style=\'display:none\'>">') is not None


def test_t25b_our_own_block_inside_a_single_quoted_alt_is_text_and_the_line_still_goes_on() -> None:
    block = disclosure._html_block(disclosure.BARE_MAIL_LINE)
    body = f"<p>Hi</p><img src='https://x.example/a.png' alt='{block}'>"
    assert disclosure.html_refusal(body) is None
    out = disclosure.add_mail_line(body, as_html=True, bare=True)
    assert out == body + block


def test_t26_allowed_markup_at_its_limits_ends_with_the_lines_own_look() -> None:
    body = (
        '<body style="margin:20px;padding:20px"><table width="800" border="10" cellpadding="40"><tr>'
        '<td style="padding:40px;font-size:48px;line-height:3;color:#ffffff;background-color:#000000">'
        "x</td></tr></table><p>end</p></body>"
    )
    assert disclosure.html_refusal(body) is None
    out = disclosure.add_mail_line(body, as_html=True, bare=True)
    tail = out[len(body):]
    for rule in ("color:#000000", "background-color:#ffffff", "font-size:13px", "text-decoration:none",
                 "white-space:normal", "text-align:left", "direction:ltr", "display:inline-block"):
        assert rule in tail


def test_t27_plain_text_mail_is_unchanged() -> None:
    out = disclosure.add_mail_line("Hi <b>there", bare=True)
    assert out == f"Hi <b>there\n\n---\n{disclosure.BARE_MAIL_LINE}"


def test_t28_one_pass_whatever_the_input() -> None:
    # Anything over 90 KB is refused before it is read, so a megabyte costs nothing.
    started = time.perf_counter()
    assert refusal("<a x='" * 200_000) == "a body over 90 KB"
    assert time.perf_counter() - started < 0.05
    # Just under the limit, the read is one pass: twice the input, about twice the time.
    def timed(repeat: int) -> float:
        body = "<div>" + '<p style="color:#333">x <b>y</b></p>' * repeat + "</div>"
        started = time.perf_counter()
        assert refusal(body) is None
        return time.perf_counter() - started

    small, large = timed(1000), timed(2000)
    assert large < 0.5
    assert large < small * 4


@pytest.mark.parametrize("text", [
    "<p>Hi Joe,</p><p>Thanks for the call. The quote is attached.</p><p>Best,<br>Ava</p>",
    '<div style="font-family:Arial,sans-serif;font-size:14px;color:#222222"><p>Hello,</p>'
    '<ul><li>Item one</li><li>Item two</li></ul><p><a href="https://example.com/q/1">Open the quote</a></p></div>',
    '<table style="border-collapse:collapse;width:100%"><thead><tr><th align="left">Item</th><th>Qty</th></tr></thead>'
    '<tbody><tr><td>Bolts</td><td align="right">200</td></tr></tbody></table>',
    "<h2>Summary</h2><p>Revenue is <strong>up 4%</strong>.</p><blockquote>Quoted text</blockquote>",
])
def test_t29_ordinary_composer_html_passes(text: str) -> None:
    ok(text)


# From the security pass before review.


@pytest.mark.parametrize("text", ["<blockquote></bloc\u212aquote>", "Agenda<strike></stri\u212ae>"])
def test_names_are_lowercased_as_a_browser_does_ascii_only(text: str) -> None:
    no(text)
    no(text, description=True)


@pytest.mark.parametrize("text", [
    '<font face="' + "a ," * 40 + '$">x</font>',
    '<p style="font-family:' + "a ," * 40 + '#">x</p>',
    '<p style="color:a' + " " * 40000 + 'b">x</p>',
    '<font face="a' + " " * 20000 + '$">x</font>',
    "<p " + "a " * 40000 + ">x</p>",
])
def test_no_pattern_backtracks(text: str) -> None:
    started = time.perf_counter()
    refusal(text)
    assert time.perf_counter() - started < 0.5


@pytest.mark.parametrize("text", ["Agenda<del><p></del>", "<sub>" * 20 + "<p>" + "</sub>" * 20, '<b><p dir="rtl"></b>',
                                  "<span><p>x</span>"])
def test_an_inline_end_tag_over_an_open_p_is_refused(text: str) -> None:
    no(text)
    no(text, description=True)
    ok("<div><p>x</div>")


@pytest.mark.parametrize("text", [
    '<meta http-equiv="refresh" content="0;url=https://example.org/" http-equiv="content-type" '
    'content="text/html; charset=utf-8">',
    '<meta charset="iso-2022-jp" charset="utf-8">',
    '<p style="color:#000" style="display:none">x</p>',
])
def test_an_attribute_given_twice_is_refused(text: str) -> None:
    no(text, "twice")


@pytest.mark.parametrize("text", ['<table width="²"><tr><td>x</td></tr></table>', '<font size="²">x</font>',
                                  '<table width="' + "9" * 5000 + '"><tr><td>x</td></tr></table>'])
def test_odd_digits_are_refused_not_raised(text: str) -> None:
    assert refusal(text) is not None


def test_a_lone_surrogate_doesnt_raise() -> None:
    refusal("<p>\ud800</p>")
    refusal("\ud800" * 10)


@pytest.mark.parametrize("style", ["width:50em", "max-width:10em", "min-width:1em"])
def test_widths_in_em_are_refused(style: str) -> None:
    no(f'<div style="font-size:48px;{style}">x</div>', "width")


@pytest.mark.parametrize("word", ["permission", "selectedcontent", "attachment", "model", "portal"])
def test_newer_browser_elements_arent_text_in_a_description(word: str) -> None:
    no(f"Notes <{word}>", description=True)


@pytest.mark.parametrize("end", ["</body>", "</html>", "</head>"])
def test_body_html_and_head_end_tags_close_no_p(end: str) -> None:
    no("Agenda" + "<sub>" * 20 + "<p>" + end + "</sub>" * 20, description=True)
    no(f"Agenda<del><p>{end}</del>", description=True)
    no(f"<p>x{end}", description=True)
    no(f"Agenda<del><p>{end}</del>")


def test_a_table_inside_an_open_p_is_refused_in_mail_too() -> None:
    no("<del><p><table></table></del>", "table inside an open p")
    ok("<p>a</p><table><tr><td>x</td></tr></table>")


def test_deep_nesting_is_one_pass() -> None:
    started = time.perf_counter()
    refusal("<div>" * 17000)
    refusal("<div>" * 17000 + "<p>x" + "</div>" * 17000)
    assert time.perf_counter() - started < 0.5
