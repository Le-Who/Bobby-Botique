import html
import re
from xml.etree import ElementTree

import pytest

from app.utils.text_format import (
    format_text,
    markdown_to_html,
    sanitize_html_tags,
    split_text_safe,
    telegram_html_excerpt,
)


@pytest.fixture
def mock_max_length():
    return 20


def strip_tags(text):
    return re.sub(r"<[^>]+>", "", text)


def test_split_text_safe_no_split():
    text = "Hello world"
    chunks = split_text_safe(text)
    assert len(chunks) == 1
    assert chunks[0] == text


def test_split_text_safe_simple_split(mock_max_length):
    text = "Hello world " * 5
    chunks = split_text_safe(text, max_length=mock_max_length)

    assert len(chunks) > 1

    reconstructed_content = "".join([strip_tags(c) for c in chunks])
    original_content = strip_tags(text)
    assert reconstructed_content.replace(" ", "") == original_content.replace(" ", "")

    for chunk in chunks:
        assert len(chunk) <= mock_max_length


def test_split_text_safe_newlines(mock_max_length):
    text = "Line 1\nLine 2\nLine 3\nLine 4"
    chunks = split_text_safe(text, max_length=mock_max_length)

    assert len(chunks) > 1
    assert "\n" in chunks[0]

    reconstructed = "".join(chunks)
    assert reconstructed == text


def test_split_text_safe_tag_balance(mock_max_length):
    text = "<b>Hello world this is a long bold text</b>"
    chunks = split_text_safe(text, max_length=mock_max_length)

    assert len(chunks) > 1

    assert chunks[0].endswith("</b>")
    assert chunks[1].startswith("<b>")

    full_content = "".join([strip_tags(c) for c in chunks])
    original_content = strip_tags(text)
    assert full_content.replace(" ", "") == original_content.replace(" ", "")


def test_split_text_safe_nested_tags(mock_max_length):
    text = "<b><i>Nested tags test here</i></b>"
    chunks = split_text_safe(text, max_length=mock_max_length)

    assert len(chunks) > 1

    assert chunks[0].endswith("</i></b>")

    assert chunks[1].startswith("<b><i>")

    full_content = "".join([strip_tags(c) for c in chunks])
    assert full_content.replace(" ", "") == strip_tags(text).replace(" ", "")


def test_split_text_safe_code_block():
    code = 'def foo():\n    return "bar"\n'
    text = f'<pre><code class="python">{code}</code></pre>'

    chunks = split_text_safe(text, max_length=48)

    assert len(chunks) > 1

    assert chunks[0].startswith("<pre><code")
    assert "</code></pre>" in chunks[0] or ("</pre>" in chunks[0] and "</code>" in chunks[0])

    found_reopen = False
    for chunk in chunks[1:]:
        if "<pre>" in chunk or "<code>" in chunk or "<code" in chunk:
            found_reopen = True
            break
    assert found_reopen, "Subsequent chunks should reopen code block tags"

    content = "".join([strip_tags(c) for c in chunks])
    content_stripped = content.replace(" ", "")
    assert "deffoo" in content_stripped
    assert "return" in content_stripped


def test_html_split_reserves_space_for_reopened_tags_and_entities():
    visible = "first\n  🧪 & last " * 4
    source = f"<b><i>{html.escape(visible)}</i></b>"

    chunks = split_text_safe(source, max_length=31)

    assert len(chunks) > 1
    assert all(len(chunk) <= 31 for chunk in chunks)
    assert all(chunk.startswith("<b><i>") and chunk.endswith("</i></b>") for chunk in chunks)
    assert all("&" not in chunk.replace("&amp;", "") for chunk in chunks)
    assert "".join(html.unescape(strip_tags(chunk)) for chunk in chunks) == visible


def test_html_split_separates_raw_budget_from_visible_code_points():
    visible = "🧪" * 4200
    source = f"<b>{visible}</b>"

    chunks = split_text_safe(source, max_length=5000)

    assert len(source) < 5000 and len(chunks) == 2
    assert len(chunks[0]) == 4096 + len("<b></b>")
    assert len(strip_tags(chunks[0])) == 4096
    assert "".join(strip_tags(chunk) for chunk in chunks) == visible


def test_html_split_preserves_formatting_beyond_one_messages_entity_budget():
    source = "<b>🧪</b> " * 205

    chunks = split_text_safe(source)

    assert len(source) < 4096 and len(chunks) == 3
    assert sum(chunk.count("<b>") for chunk in chunks) == 205
    assert all(chunk.count("<b>") == chunk.count("</b>") <= 100 for chunk in chunks)
    assert "".join(chunks) == source


def test_html_split_drops_oversized_markup_and_recodes_oversized_entities():
    source = f'<a href="https://example.invalid/{"x" * 80}"><b>one&#{"0" * 6000}65; two</b></a>'

    chunks = split_text_safe(source, max_length=12)

    assert all(len(chunk) <= 12 for chunk in chunks)
    assert all(chunk.startswith("<b>") and chunk.endswith("</b>") for chunk in chunks)
    assert "".join(html.unescape(strip_tags(chunk)) for chunk in chunks) == "oneA two"


def test_html_split_does_not_stop_at_a_fixed_chunk_count():
    source = "<i>" + "x" * 201 + "</i>"

    chunks = split_text_safe(source, max_length=8)

    assert chunks == ["<i>x</i>"] * 201


def test_split_text_safe_hard_split():
    text = "A" * 50
    chunks = split_text_safe(text, max_length=20)
    assert len(chunks) == 3
    assert len(chunks[0]) == 20
    assert len(chunks[1]) == 20
    assert len(chunks[2]) == 10


def test_italic_substitutions_only_scan_text_that_contains_their_delimiter(monkeypatch):
    from app.utils import text_format

    visited = set()

    class CheckedPattern:
        def __init__(self, pattern, delimiter):
            self.pattern = pattern
            self.delimiter = delimiter

        def sub(self, replacement, text):
            assert self.delimiter in text
            visited.add(self.delimiter)
            return self.pattern.sub(replacement, text)

    for name, delimiter in (("_ITALIC_UNDER_RE", "__"), ("_ITALIC_STAR_RE", "*"), ("_ITALIC_SINGLE_UNDER_RE", "_")):
        monkeypatch.setattr(text_format, name, CheckedPattern(getattr(text_format, name), delimiter))

    assert markdown_to_html("## Заголовок & карта") == "\n<b>Заголовок &amp; карта</b>"
    assert markdown_to_html("**Сильно**") == "<b>Сильно</b>"
    assert not visited
    assert markdown_to_html("__два__ *три* _один_") == "<i>два</i> <i>три</i> <i>один</i>"
    assert markdown_to_html("__init__") == "__init__"
    assert visited == {"__", "*", "_"}


def test_preferred_break_replays_the_word_after_unicode_whitespace_and_keeps_entities_whole():
    source = "<b>alpha beta&amp;gamma</b>"
    assert split_text_safe(source, max_length=17) == ["<b>alpha </b>", "<b>beta&amp;g</b>", "<b>amma</b>"]


def test_format_text_basic():
    text = "Hello world"
    result, mode = format_text(text)
    assert result == "Hello world"
    assert mode == "HTML"


def test_format_text_empty():
    result, mode = format_text("")
    assert result == ""
    assert mode == "HTML"


def test_format_text_non_html():
    text = "Hello world"
    result, mode = format_text(text, parse_mode="Markdown")
    assert result == text
    assert mode == "Markdown"


def test_markdown_to_html_formatting():
    assert format_text("**bold**")[0] == "<b>bold</b>"
    assert format_text("__italic__")[0] == "<i>italic</i>"
    assert format_text("*italic*")[0] == "<i>italic</i>"
    assert format_text("_italic_")[0] == "<i>italic</i>"
    assert format_text("`code`")[0] == "<code>code</code>"
    assert format_text("[link](http://example.com)")[0] == '<a href="http://example.com">link</a>'


def test_markdown_to_html_escaping():
    text = "<script>alert('xss')</script>"
    expected = "&lt;script&gt;alert(&#x27;xss&#x27;)&lt;/script&gt;"
    assert format_text(text)[0] == expected


def test_markdown_to_html_code_block():
    code = 'def foo():\n    return "bar"'
    text = f"```python\n{code}\n```"
    result, _ = format_text(text)
    assert '<pre><code class="language-python">' in result
    assert html.escape(code) in result
    assert "</code></pre>" in result


def test_markdown_to_html_code_block_no_lang():
    code = "plain text code block"
    text = f"```\n{code}\n```"
    result, _ = format_text(text)
    assert "<pre>" in result
    assert html.escape(code) in result
    assert "</pre>" in result


def test_markdown_to_html_mixed():
    text = "Hello **bold** and `code`"
    result, _ = format_text(text)
    assert result == "Hello <b>bold</b> and <code>code</code>"


def test_markdown_to_html_nested():
    text = "**_bold italic_**"
    result, _ = format_text(text)
    assert result == "<b><i>bold italic</i></b>"


def test_sanitize_already_balanced():
    """Balanced HTML passes through unchanged."""
    html = "<b>hello</b> <i>world</i>"
    assert sanitize_html_tags(html) == html


def test_sanitize_unclosed_bold():
    """Unclosed <b> tag gets closed at the end."""
    assert sanitize_html_tags("<b>hello") == "<b>hello</b>"


def test_sanitize_unclosed_nested():
    """Multiple unclosed tags closed in correct nesting order."""
    result = sanitize_html_tags("<b><i>text")
    assert result == "<b><i>text</i></b>"


def test_sanitize_code_italic_mismatch():
    """Reproduces the exact error from production logs:
    <code>...<i>text</code> where <i> crosses <code> boundary.
    The sanitizer must produce properly nested HTML, not just balanced counts.
    """
    html_input = "<code>some code <i>italic text</code>"
    result = sanitize_html_tags(html_input)
    assert result.count("<code>") == result.count("</code>")
    assert result.count("<i>") == result.count("</i>")
    import re as _re

    stack = []
    for m in _re.finditer(r"<(/?)(pre|code|b|i|a|u|s|em|strong)(?:\s[^>]*)?>", result):
        is_close = m.group(1) == "/"
        tag = m.group(2)
        if not is_close:
            stack.append(tag)
        else:
            assert stack and stack[-1] == tag, f"Misnested: expected </{stack[-1]}>, got </{tag}> in: {result}"
            stack.pop()
    assert not stack, f"Unclosed tags {stack} in: {result}"


def test_sanitize_misnested_produces_valid_nesting():
    """Verify no close tag appears while a different tag is innermost.
    Uses a regex-based nesting validator.
    """
    html_input = "<code>E = <i>mc²</code> rest"
    result = sanitize_html_tags(html_input)

    import re as _re

    stack = []
    for m in _re.finditer(r"<(/?)(pre|code|b|i|a|u|s|em|strong)(?:\s[^>]*)?>", result):
        is_close = m.group(1) == "/"
        tag = m.group(2)
        if not is_close:
            stack.append(tag)
        else:
            assert stack, f"Orphaned </{tag}> in: {result}"
            assert stack[-1] == tag, f"Misnested: expected </{stack[-1]}>, got </{tag}> in: {result}"
            stack.pop()
    assert not stack, f"Unclosed tags {stack} in: {result}"


def test_sanitize_reopen_after_misnested_close():
    """Tags closed to resolve misnesting should be re-opened if content follows."""
    html_input = "<b><i>text</b> more italic</i>"
    result = sanitize_html_tags(html_input)

    import re as _re

    stack = []
    for m in _re.finditer(r"<(/?)(pre|code|b|i|a|u|s|em|strong)(?:\s[^>]*)?>", result):
        is_close = m.group(1) == "/"
        tag = m.group(2)
        if not is_close:
            stack.append(tag)
        else:
            assert stack and stack[-1] == tag, f"Bad nesting in: {result}"
            stack.pop()
    assert not stack, f"Unclosed tags {stack} in: {result}"
    assert "more italic" in result


def test_sanitize_empty_and_none():
    """Empty/falsy input passes through."""
    assert sanitize_html_tags("") == ""
    assert sanitize_html_tags(None) is None


def test_sanitize_plain_text():
    """Plain text without tags passes through unchanged."""
    assert sanitize_html_tags("hello world") == "hello world"


def test_sanitize_pre_code_unclosed():
    """Unclosed <pre><code> from incomplete streaming code block."""
    html_input = '<pre><code class="language-python">def hello():'
    result = sanitize_html_tags(html_input)
    assert result.endswith("</code></pre>")


def test_markdown_to_html_partial_streaming():
    """Simulate incomplete markdown during streaming: bold open, italic open."""
    text = "Hello **bold and *italic"
    result, _ = format_text(text)
    sanitized = sanitize_html_tags(result)

    import re as _re

    stack = []
    for m in _re.finditer(r"<(/?)(pre|code|b|i|a|u|s|em|strong|blockquote)(?:\s[^>]*)?>", sanitized):
        is_close = m.group(1) == "/"
        tag = m.group(2)
        if not is_close:
            stack.append(tag)
        else:
            assert stack and stack[-1] == tag, f"Bad nesting in: {sanitized}"
            stack.pop()
    assert not stack, f"Unclosed tags {stack} in: {sanitized}"


class TestMarkdownToHtmlHeadings:
    """Tests for Markdown heading → <b> conversion."""

    def test_h1_heading(self):
        result, _ = format_text("# Hello World")
        assert "<b>Hello World</b>" in result
        assert "#" not in result.replace("</", "")

    def test_h2_heading(self):
        result, _ = format_text("## Sub heading")
        assert "<b>Sub heading</b>" in result

    def test_h3_heading(self):
        result, _ = format_text("### Third level")
        assert "<b>Third level</b>" in result

    def test_heading_with_inline_formatting(self):
        result, _ = format_text("## **Bold heading**")
        assert "<b>" in result
        assert "Bold heading" in result

    def test_heading_does_not_match_mid_line(self):
        result, _ = format_text("This is not # a heading")
        assert "<b>a heading</b>" not in result

    def test_multiple_headings(self):
        result, _ = format_text("# First\nSome text\n## Second")
        assert result.count("<b>") >= 2
        assert "First" in result
        assert "Second" in result


class TestMarkdownToHtmlBlockquotes:
    """Tests for Markdown blockquote → <blockquote> conversion."""

    def test_simple_blockquote(self):
        result, _ = format_text("> This is a quote")
        assert "<blockquote>" in result
        assert "This is a quote" in result
        assert "</blockquote>" in result

    def test_multiline_blockquote(self):
        result, _ = format_text("> Line 1\n> Line 2\n> Line 3")
        assert result.count("<blockquote>") == 1
        assert "Line 1" in result
        assert "Line 2" in result
        assert "Line 3" in result

    def test_blockquote_then_normal(self):
        result, _ = format_text("> Quote\nNormal text")
        assert "<blockquote>" in result
        assert "Normal text" in result
        bq_end = result.index("</blockquote>")
        normal_pos = result.index("Normal text")
        assert normal_pos > bq_end

    def test_empty_blockquote_line(self):
        """A bare '>' with no text after it should not crash."""
        result, _ = format_text(">")
        assert "<blockquote>" in result


class TestMarkdownToHtmlStrikethrough:
    """Tests for ~~text~~ → <s>text</s> conversion."""

    def test_simple_strikethrough(self):
        result, _ = format_text("~~deleted~~")
        assert "<s>deleted</s>" in result

    def test_strikethrough_inline(self):
        result, _ = format_text("This is ~~old~~ new text")
        assert "<s>old</s>" in result
        assert "new text" in result

    def test_strikethrough_with_bold(self):
        result, _ = format_text("**bold** and ~~strike~~")
        assert "<b>bold</b>" in result
        assert "<s>strike</s>" in result


class TestMarkdownToHtmlHorizontalRules:
    """Tests for --- / *** / ___ → Unicode separator conversion."""

    def test_triple_dash(self):
        result, _ = format_text("---")
        assert "━━━" in result

    def test_triple_asterisk(self):
        result, _ = format_text("***")
        assert "━━━" in result

    def test_triple_underscore(self):
        result, _ = format_text("___")
        assert "━━━" in result

    def test_long_dash(self):
        result, _ = format_text("----------")
        assert "━━━" in result

    def test_hr_between_content(self):
        result, _ = format_text("Above\n---\nBelow")
        assert "Above" in result
        assert "━━━" in result
        assert "Below" in result

    def test_hr_not_matched_inside_text(self):
        """Dashes that are part of text should not become HR."""
        result, _ = format_text("some--text")
        assert "━━━" not in result


@pytest.mark.parametrize(
    ("text", "limit", "chunks"),
    [
        ("abc def gh ijk", 7, ["abc ", "def gh ", "ijk"]),
        ("абв\u2003🙂\u0085да\u00a0конец", 7, ["абв\u2003🙂\u0085", "да\u00a0", "конец"]),
        ("\n\u001c🙂", 1, ["\n", "\u001c", "🙂"]),
        ("abc def", 7, ["abc def"]),
        ("а" * 2048 + "\u202f" + "b" * 5000, 8192, ["а" * 2048 + "\u202f", "b" * 4096, "b" * 904]),
    ],
)
def test_plain_split_preserves_exact_unicode_breaks(text, limit, chunks):
    assert split_text_safe(text, max_length=limit) == chunks


@pytest.mark.parametrize("prefix", [0, 1, 3, 4, 5, 6, 7])
def test_excerpt_clips_inside_runs_without_cutting_entities_or_markup(prefix):
    markup = "<b>abc&amp;<i>🛶defghi</i></b>"
    result = telegram_html_excerpt(markup, visible_limit=8, overflow_prefix=prefix)
    root = ElementTree.fromstring(f"<root>{result}</root>")
    assert "".join(root.itertext()) == "abc&🛶defghi"[:prefix] + "…"


def test_excerpt_preserves_visible_text_when_numeric_references_exceed_byte_limit():
    markup = "<b>" + "&#0000000065;" * 3000 + "</b>"
    result = telegram_html_excerpt(markup, visible_limit=4000, overflow_prefix=3997)
    assert len(result.encode()) <= 32768
    assert "".join(ElementTree.fromstring(f"<root>{result}</root>").itertext()) == "A" * 3000


def test_excerpt_keeps_all_reader_links_when_source_exceeds_visible_budget():
    urls = [f"https://example.invalid/reader?часть={i}&имя={'глава' * 10}" for i in range(65)]
    body = "\n".join(f"[Статья {i}]({url})" for i, url in enumerate(urls))
    markup = "<b>Источники</b>\n\n" + markdown_to_html(body)
    assert 4096 < len(markup.encode()) < 32_768
    assert telegram_html_excerpt(markup, visible_limit=4011, overflow_prefix=4008) == markup


@pytest.mark.parametrize("extra", [0, 1])
def test_excerpt_distinguishes_whole_html_utf8_budget_from_visible_limit(extra):
    prefix = '<b>Заголовок</b>\n\n<a href="https://example.invalid/'
    suffix = '">🧪 ссылка &amp; текст</a>'
    room = 32_768 - len((prefix + suffix).encode())
    markup = prefix + "я" * (room // 2) + "x" * (room % 2 + extra) + suffix
    assert len(markup.encode()) == 32_768 + extra
    result = telegram_html_excerpt(markup, visible_limit=4000, overflow_prefix=3997)
    root = ElementTree.fromstring(f"<root>{result}</root>")
    assert len(result.encode()) <= 32_768
    assert "".join(root.itertext()) == "Заголовок\n\n🧪 ссылка & текст"
    assert (root.find("a") is not None) == (extra == 0)


def test_excerpt_preserves_existing_many_span_wire_without_hiding_text():
    markup = "<b>📑 Подробнее</b>\n\n" + " ".join(f"<b>{i}</b>" for i in range(105))
    result = telegram_html_excerpt(markup, visible_limit=4013, overflow_prefix=4010)
    root = ElementTree.fromstring(f"<root>{result}</root>")
    assert result == markup
    assert [tag.text for tag in root.iter("b")] == ["📑 Подробнее", *(str(i) for i in range(105))]
    assert "".join(root.itertext()) == "📑 Подробнее\n\n" + " ".join(map(str, range(105)))


@pytest.mark.parametrize("count", [55, 99, 100])
def test_excerpt_keeps_both_html_tags_of_each_fenced_language_block(count):
    codes = [f"print({i})" for i in range(count)]
    markdown = "\n".join(f"```python\n{code}\n```" for code in codes)
    card = "<b>📑 Подробнее</b>\n\n" + markdown_to_html(markdown)
    root = ElementTree.fromstring(
        f"<root>{telegram_html_excerpt(card, visible_limit=4013, overflow_prefix=4010)}</root>"
    )
    assert "".join(root.itertext()) == "📑 Подробнее\n\n" + "\n".join(codes)
    assert [(s.get("class"), s.text) for s in root.findall("pre/code")] == [("language-python", code) for code in codes]
