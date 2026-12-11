"""Tests for app.utils.reader_utils — SSR helper utilities.

AAA pattern throughout.  No network calls, no I/O, deterministic.
"""

import re
from urllib.parse import quote

import pytest

from app.utils.reader_utils import (
    apply_bionic_reading,
    extract_text_from_telegraph_html,
    extract_toc,
    markdown_to_reader_html,
)


def test_extract_toc_returns_entries_for_two_or_more_headings():
    """TOC is built when at least 2 headings are present."""
    md = "# Title\n\nSome text.\n\n## Section One\n\nMore text.\n\n## Section Two\n\nContent."
    toc = extract_toc(md)
    assert len(toc) == 3
    assert toc[0]["level"] == "h1"
    assert toc[0]["text"] == "Title"
    assert toc[1]["level"] == "h2"
    assert toc[1]["text"] == "Section One"


def test_extract_toc_returns_empty_for_single_heading():
    """A single heading produces no TOC (not useful)."""
    md = "# Only Heading\n\nSome content but no other headings."
    toc = extract_toc(md)
    assert toc == []


def test_extract_toc_skips_headings_inside_fenced_code():
    """Headings inside code blocks are NOT included in the TOC."""
    md = "# Real Heading\n\n```python\n# This is a comment, not a heading\n```\n\n## Real Section\n"
    toc = extract_toc(md)
    texts = [e["text"] for e in toc]
    assert "Real Heading" in texts
    assert "Real Section" in texts
    assert "This is a comment, not a heading" not in texts


def test_extract_toc_generates_slugs():
    """Anchors are URL-safe slugs derived from heading text."""
    md = "# Hello World!\n\n## Section — Two\n"
    toc = extract_toc(md)
    assert len(toc) == 2
    for entry in toc:
        assert " " not in entry["anchor"]
        assert "!" not in entry["anchor"]


def test_extract_toc_deduplicates_anchors():
    """Identical heading text gets distinct anchors via counter suffix."""
    md = "# Item\n\n## Item\n\n### Item\n"
    toc = extract_toc(md)
    anchors = [e["anchor"] for e in toc]
    assert len(anchors) == len(set(anchors))


def test_markdown_to_reader_html_renders_headings_with_anchors():
    """H1/H2/H3 headings get id attributes matching slug anchors."""
    md = "# Hello\n\n## World"
    toc = extract_toc(md)
    out = markdown_to_reader_html(md, toc)
    assert '<h1 id="hello">' in out
    assert '<h2 id="world">' in out


@pytest.mark.parametrize("literal_first", [False, True])
def test_reader_toc_targets_its_own_heading_without_stealing_literal_fragments(literal_first):
    repeated = ["## Порт", "#### Порт", "### **Порт**"]
    literal = ["# Порт-1", "## Порт-2", "### Порт-1", "## Порт-1-1"]
    sections = (literal + repeated if literal_first else repeated + literal) + ["## red_blue", "## 🎵", "## 🎵"]
    markdown = "\n\n".join([*sections, "```text\n## Порт\n```"])
    toc = extract_toc(markdown)
    body = markdown_to_reader_html(markdown, toc)
    ids = re.findall(r'<h[1-3] id="([^"]*)">', body)

    assert len(ids) == len(sections) == len(set(ids))
    assert all(ids)
    assert [row["anchor"] for row in toc] == [
        anchor for line, anchor in zip(sections, ids, strict=True) if not line.startswith("####")
    ]
    for line, old_id in (
        ("## Порт", quote("порт")),
        ("# Порт-1", quote("порт-1")),
        ("## Порт-2", quote("порт-2")),
        ("## Порт-1-1", quote("порт-1-1")),
        ("## red_blue", "redblue"),
    ):
        assert ids[sections.index(line)] == old_id
    assert "## Порт\n</code>" in body


def test_markdown_to_reader_html_renders_fenced_code_blocks():
    """Fenced code blocks produce .code-block wrappers with the correct lang."""
    md = "```python\nprint('hi')\n```"
    out = markdown_to_reader_html(md, [])
    assert 'data-lang="python"' in out
    assert "print(&#x27;hi&#x27;)" in out or "print('hi')" in out


def test_many_fenced_snippets_keep_the_same_html_as_independent_blocks():
    fence = "`" * 3
    pieces = [f"{fence}python\nprint('лист & <{i}>')  \n{fence}" if i % 3 else f"## Рядом {i}" for i in range(40)]
    pieces.extend((pieces[1], "Неполный блок:", f"{fence}text\n100% обычно"))
    assert markdown_to_reader_html("\n\n".join(pieces), []) == "\n".join(
        markdown_to_reader_html(part, []) for part in pieces
    )


def test_literal_reader_marker_in_old_articles_is_ordinary_text():
    fence = "`" * 3
    literal = "метка \x00CODE901\x00"
    pieces = [f"{fence}text\nпервая\x00строка\n{fence}", literal, f"{fence}text\nвторая\n{fence}"]
    result = markdown_to_reader_html("\n\n".join(pieces), [])
    assert result == "\n".join(markdown_to_reader_html(part, []) for part in pieces)
    assert f"<p>{literal}</p>" in result
    code = "строка \x00CODE1\x00"
    listings = markdown_to_reader_html(f"{fence}text\n{code}\n{fence}\n{fence}text\nдругая строка\n{fence}", [])
    assert listings.count('class="code-block"') == 2
    assert f'data-code="{code}\n"' in listings


def test_reader_keeps_closing_fence_suffix_literal_on_the_same_line():
    fence = "`" * 3
    listing = f"{fence}text\n6 % 4\n{fence}"
    suffix = '  *итог* 2 < 4 & "да"'
    result = markdown_to_reader_html(listing + suffix + "  \r\nпосле", [])
    assert result == markdown_to_reader_html(listing, []) + '  *итог* 2 &lt; 4 &amp; "да"\n<p>после</p>'


def test_markdown_to_reader_html_escapes_html_in_code():
    """HTML characters inside code blocks are escaped."""
    md = "```html\n<script>alert(1)</script>\n```"
    out = markdown_to_reader_html(md, [])
    assert "<script>" not in out
    assert "&lt;script&gt;" in out


def test_markdown_to_reader_html_renders_blockquote():
    """Blockquotes produce <blockquote> tags."""
    md = "> This is a quote."
    out = markdown_to_reader_html(md, [])
    assert "<blockquote>" in out
    assert "This is a quote." in out


def test_markdown_to_reader_html_renders_unordered_list():
    """Unordered lists produce <ul><li> structure."""
    md = "- Alpha\n- Beta\n- Gamma"
    out = markdown_to_reader_html(md, [])
    assert "<ul>" in out
    assert out.count("<li>") == 3


def test_markdown_to_reader_html_renders_ordered_list():
    """Ordered lists produce <ol><li> structure."""
    md = "1. First\n2. Second\n3. Third"
    out = markdown_to_reader_html(md, [])
    assert "<ol>" in out
    assert out.count("<li>") == 3


def test_markdown_to_reader_html_renders_bold_and_italic():
    """Bold (**) and italic (*) inline markup is converted."""
    md = "This is **bold** and *italic*."
    out = markdown_to_reader_html(md, [])
    assert "<b>bold</b>" in out
    assert "<i>italic</i>" in out


def test_markdown_to_reader_html_renders_links():
    """[text](url) links produce <a href=...> tags."""
    md = "Visit [OpenAI](https://openai.com) for more."
    out = markdown_to_reader_html(md, [])
    assert 'href="https://openai.com"' in out
    assert ">OpenAI<" in out


def test_reader_keeps_markup_order_and_boundaries_between_mixed_lists_and_plain_text():
    article = (
        "Начало <3 & не ссылка [x].\n"
        "- Пункт без разметки\n"
        "+\t`x` и **жирно** / *тонко*\n"
        "١.\t_метка_ и ~~старое~~\n"
        "2. [Сюда](https://example.test/guide)\n"
        "-². буквально\nПосле [ и ~."
    )
    assert markdown_to_reader_html(article, []) == (
        "<p>Начало &lt;3 &amp; не ссылка [x].</p>\n"
        "<ul><li>Пункт без разметки</li><li><code>x</code> и <b>жирно</b> / <i>тонко</i></li></ul>\n"
        "<ol><li><i>метка</i> и <s>старое</s></li><li>"
        '<a href="https://example.test/guide" target="_blank" rel="noopener noreferrer">Сюда</a></li></ol>\n'
        "<p>-². буквально После [ и ~.</p>"
    )


def test_markdown_to_reader_html_renders_hr():
    """--- produces a <hr> tag."""
    md = "Section A\n\n---\n\nSection B"
    out = markdown_to_reader_html(md, [])
    assert "<hr>" in out


def test_apply_bionic_reading_boldens_word_stems():
    """Plain HTML text nodes get leading characters wrapped in <b>."""
    html_in = "<p>Hello World</p>"
    out = apply_bionic_reading(html_in)
    assert "<b>He</b>llo" in out
    assert "<b>Wo</b>rld" in out


def test_apply_bionic_reading_skips_code_elements():
    """Text inside <code> tags is NOT transformed."""
    html_in = "<p>Text</p><code>some_code here</code>"
    out = apply_bionic_reading(html_in)
    assert "some_code here" in out
    assert "<b>Te</b>xt" in out


def test_apply_bionic_reading_skips_pre_elements():
    """Text inside <pre><code> blocks is NOT transformed."""
    html_in = "<pre><code>def foo(): pass</code></pre>"
    out = apply_bionic_reading(html_in)
    assert "def foo(): pass" in out
    assert "<b>" not in out


def test_apply_bionic_reading_skips_existing_bold():
    """Text already inside <b> tags is not double-bolded."""
    html_in = "<p><b>Bold</b> text</p>"
    out = apply_bionic_reading(html_in)
    assert "<b>te</b>xt" in out


def test_apply_bionic_reading_word_length_boundaries():
    """Bolding fraction scales correctly with word length."""
    assert "<b>I</b>" in apply_bionic_reading("<p>I</p>")
    assert "<b>Te</b>st" in apply_bionic_reading("<p>Test</p>")
    assert "<b>Tab</b>lets" in apply_bionic_reading("<p>Tablets</p>")
    assert "<b>Desc</b>ription" in apply_bionic_reading("<p>Description</p>")


def test_extract_text_strips_html_tags():
    """HTML tags are removed from Telegraph article HTML."""
    raw = "<h3>Title</h3><p>Some text here.</p>"
    out = extract_text_from_telegraph_html(raw)
    assert "<" not in out
    assert "Title" in out
    assert "Some text here." in out


def test_extract_text_decodes_html_entities():
    """HTML entities (like &amp; &lt;) are decoded."""
    raw = "<p>5 &gt; 3 &amp; 2 &lt; 4</p>"
    out = extract_text_from_telegraph_html(raw)
    assert "&amp;" not in out
    assert "5 > 3 & 2 < 4" in out


def test_extract_text_normalises_whitespace():
    """Multiple blank lines are collapsed to a single blank line."""
    raw = "<p>A</p>\n\n\n\n<p>B</p>"
    out = extract_text_from_telegraph_html(raw)
    assert "\n\n\n" not in out


def test_extract_text_handles_empty_input():
    """Empty or whitespace input returns an empty string."""
    assert extract_text_from_telegraph_html("") == ""
    assert extract_text_from_telegraph_html("   ") == ""
