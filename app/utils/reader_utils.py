"""Utilities for the Long Read Mini App reader.

Provides:
- SSR Markdown → HTML rendering with syntax highlighting stubs
- TOC (table of contents) extraction from Markdown headings
- Bionic Reading text transform
- Telegraph HTML → Markdown extraction for cold-storage fallback
"""

from __future__ import annotations

import html
import re
import urllib.parse
from collections.abc import Mapping
from types import MappingProxyType

_SLUG_STRIP_RE = re.compile(r"[^\w\s-]")
_SLUG_NORM_RE = re.compile(r"[\s_]+")

_TOC_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_TOC_ITALIC_RE = re.compile(r"\*(.+?)\*")
_TOC_CODE_RE = re.compile(r"`(.+?)`")

_SKIP_OPEN_RE = re.compile(r"^<(code|pre|b|strong|a)\b", re.IGNORECASE)
_SKIP_CLOSE_RE = re.compile(r"^</(code|pre|b|strong|a)\b", re.IGNORECASE)
_SPLIT_TAGS_RE = re.compile(r"(<[^>]+>)")

_WORD_RE = re.compile(r"\w+")

_INLINE_CODE_SUB_RE = re.compile(r"`([^`]+)`")
_INLINE_BOLD_SUB_RE = re.compile(r"\*\*(.+?)\*\*", re.DOTALL)
_INLINE_ITALIC_STAR_RE = re.compile(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)", re.DOTALL)
_INLINE_ITALIC_UNDER_RE = re.compile(r"(?<!\w)_(?!_)(.+?)(?<!_)_(?!\w)", re.DOTALL)
_INLINE_STRIKE_RE = re.compile(r"~~(.+?)~~", re.DOTALL)
_INLINE_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")

_BLOCK_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+)$")
_BLOCK_HR_RE = re.compile(r"^[-*_]{3,}\s*$")
_BLOCK_UL_RE = re.compile(r"^[-*+]\s+")
_BLOCK_OL_RE = re.compile(r"^\d+\.\s+")
_HEADING_MD_STRIP_RE = re.compile(r"\*+|_+|`+")


def _slug(text: str) -> str:
    """Convert heading text to a URL-safe anchor slug."""
    text = html.unescape(text).lower()
    text = _SLUG_STRIP_RE.sub("", text)
    text = _SLUG_NORM_RE.sub("-", text)
    return urllib.parse.quote(text.strip("-"), safe="")


_SHELL_IDS_BEFORE_ARTICLE = frozenset(
    {
        "hljs-theme-light",
        "hljs-theme-dark",
        "topbar",
        "btn-bionic",
        "btn-tts",
        "copy-btn",
        "progress-bar-wrap",
        "progress-bar",
        "content",
        "md-body",
    }
)


READER_CONTROL_IDS: Mapping[str, str] = MappingProxyType(
    {
        name: name
        for name in [
            "toast",
            "toc-fab",
            "toc-sheet-overlay",
            "toc-sheet",
            "toc-handle",
            "toc-header",
            "toc-list",
            "code-modal-overlay",
            "code-modal",
            "code-modal-bar",
            "code-modal-lang",
            "code-modal-close",
            "code-modal-code",
        ]
    }
)


class _ReaderHeadings:
    def __init__(self) -> None:
        self.counts: dict[str, int] = {}
        self.entries: list[dict[str, str]] = []

    def register(self, text: str, depth: int, *, listed: bool) -> str:
        """Natural slugs never contain ~, so generated fragments cannot displace a literal title."""
        base = _slug(_HEADING_MD_STRIP_RE.sub("", text).strip()) or "~heading"
        occurrence = self.counts.get(base, 0) + 1
        self.counts[base] = occurrence
        if occurrence == 1:
            anchor = f"~h-{base}" if base in _SHELL_IDS_BEFORE_ARTICLE else base
        else:
            anchor = f"{base}~{occurrence}"
        if listed and depth <= 3:
            label = _TOC_BOLD_RE.sub(r"\1", text)
            label = _TOC_ITALIC_RE.sub(r"\1", label)
            label = _TOC_CODE_RE.sub(r"\1", label)
            self.entries.append({"level": f"h{depth}", "text": label, "anchor": anchor})
        return anchor


def extract_toc(markdown: str) -> list[dict[str, str]]:
    """Return the article's H1–H3 menu when at least two headings qualify."""
    if "#" not in markdown:
        return []
    return _read_article(markdown, include_body=False)[1]


def apply_bionic_reading(html_text: str) -> str:
    """Apply Bionic Reading transform to rendered HTML.

    Wraps the leading characters of each word in a <b> tag.
    The bold portion length scales with word length:
      - 1-3 chars  → 1 char bold
      - 4-6 chars  → 2 chars bold
      - 7-9 chars  → 3 chars bold
      - 10+ chars  → 4 chars bold

    Only transforms text nodes — skips tag attributes, code/pre blocks,
    and existing bold/strong content.

    Args:
        html_text: Already-rendered HTML string.

    Returns:
        HTML string with bionic bold markers applied.
    """
    parts = _SPLIT_TAGS_RE.split(html_text)
    in_skip = 0

    result: list[str] = []
    for part in parts:
        if part.startswith("<"):
            if _SKIP_OPEN_RE.match(part):
                in_skip += 1
            elif _SKIP_CLOSE_RE.match(part):
                in_skip = max(0, in_skip - 1)
            result.append(part)
        elif in_skip > 0:
            result.append(part)
        else:
            result.append(_bionic_text(part))

    return "".join(result)


def _bionic_text(text: str) -> str:
    """Bold the leading characters of every word in a plain text string."""

    def _bold_word(match: re.Match) -> str:  # type: ignore[type-arg]
        word = match.group(0)
        n = len(word)
        if n <= 3:
            k = 1
        elif n <= 6:
            k = 2
        elif n <= 9:
            k = 3
        else:
            k = 4
        return f"<b>{html.escape(word[:k])}</b>{html.escape(word[k:])}"

    result_parts: list[str] = []
    last = 0
    for m in _WORD_RE.finditer(text):
        result_parts.append(text[last : m.start()])
        result_parts.append(_bold_word(m))
        last = m.end()
    result_parts.append(text[last:])
    return "".join(result_parts)


_FENCE_RE = re.compile(r"^```(\w*)\n?(.*?)^```", re.MULTILINE | re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*", re.DOTALL)
_ITALIC_STAR_RE = re.compile(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)", re.DOTALL)
_ITALIC_UNDER_RE = re.compile(r"(?<!\w)_(?!_)(.+?)(?<!_)_(?!\w)", re.DOTALL)
_STRIKE_RE = re.compile(r"~~(.+?)~~", re.DOTALL)
_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_IMG_RE = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")
_HR_RE = re.compile(r"^[-*_]{3,}\s*$", re.MULTILINE)
_HEADING_HTML_RE = re.compile(r"^(#{1,6})\s+(.+)$", re.MULTILINE)


def render_reader_article(markdown: str) -> tuple[str, list[dict[str, str]]]:
    """Render the body and its matching outline together in document order."""
    body, toc, _ = _read_article(markdown, include_body=True)
    return body, toc


def render_reader_page_data(markdown: str) -> tuple[str, list[dict[str, str]], Mapping[str, str]]:
    """Keep late controls at their historical IDs unless a real title already owns one."""
    body, toc, bases = _read_article(markdown, include_body=True)
    collisions = READER_CONTROL_IDS.keys() & bases.keys() if bases else set()
    if collisions:
        return body, toc, {**READER_CONTROL_IDS, **{name: f"R-{name}" for name in collisions}}
    return body, toc, READER_CONTROL_IDS


def markdown_to_reader_html(markdown: str, toc: list[dict[str, str]]) -> str:
    """Render the full body even if the caller omitted the optional navigation menu."""
    return render_reader_article(markdown)[0]


def _read_article(markdown: str, *, include_body: bool) -> tuple[str, list[dict[str, str]], dict[str, int]]:
    out: list[str] | None = [] if include_body else None
    headings = _ReaderHeadings()
    start = 0
    for fence in _FENCE_RE.finditer(markdown):
        if start < fence.start():
            _append_reader_prose(markdown[start : fence.start()], out, headings)
        end = markdown.find("\n", fence.end())
        if end < 0:
            end = len(markdown)
        if out is not None:
            suffix = markdown[fence.end() : end].rstrip()
            out.append(_fence_html(fence) + html.escape(suffix, quote=False))
        start = end + 1
    if start < len(markdown):
        _append_reader_prose(markdown[start:], out, headings)
    toc = headings.entries if len(headings.entries) >= 2 else []
    return ("\n".join(out) if out else ""), toc, headings.counts


def _fence_html(m: re.Match[str]) -> str:
    lang = m.group(1).strip() or "plaintext"
    code = html.escape(m.group(2))
    lang_display = html.escape(lang)
    return (
        f'<div class="code-block" data-lang="{lang_display}">'
        f'<div class="code-header">'
        f'<span class="code-lang">{lang_display}</span>'
        f'<div class="code-actions">'
        f'<button class="code-action" onclick="expandCode(this)" title="Развернуть">⛶</button>'
        f'<button class="code-action" onclick="downloadCode(this)" data-lang="{lang_display}">↓</button>'
        f'<button class="code-action" onclick="copyCode(this)">Копия</button>'
        f"</div></div>"
        f'<pre><code class="language-{lang_display}" data-code="{code}">'
        f"{code}"
        f"</code></pre>"
        f"</div>"
    )


def _append_reader_prose(text: str, out_lines: list[str] | None, headings: _ReaderHeadings) -> None:
    if out_lines is None:
        if "#" in text:
            for raw in text.split("\n"):
                if "#" in raw and (heading := _BLOCK_HEADING_RE.match(raw.strip())):
                    headings.register(heading[2].strip(), len(heading[1]), listed=raw.startswith("#"))
        return
    lines = text.split("\n")
    i = 0
    para_buf: list[str] = []

    def _flush_para() -> None:
        if para_buf:
            joined = " ".join(line.strip() for line in para_buf if line.strip())
            if joined:
                out_lines.append(f"<p>{_inline_markup(html.escape(joined))}</p>")
            para_buf.clear()

    while i < len(lines):
        raw = lines[i]
        stripped = raw.strip()

        h_match = _BLOCK_HEADING_RE.match(stripped)
        if h_match:
            _flush_para()
            level = len(h_match.group(1))
            tag = f"h{min(level, 3)}"
            heading_text = h_match.group(2).strip()
            anchor = headings.register(heading_text, level, listed=raw.startswith("#"))
            id_attr = f' id="{html.escape(anchor)}"'
            display = _inline_markup(html.escape(heading_text))
            out_lines.append(f"<{tag}{id_attr}>{display}</{tag}>")
            i += 1
            continue

        if _BLOCK_HR_RE.match(stripped) and stripped:
            _flush_para()
            out_lines.append("<hr>")
            i += 1
            continue

        if stripped.startswith("> ") or stripped == ">":
            _flush_para()
            content = stripped[2:] if stripped.startswith("> ") else ""
            bq_lines = [content]
            i += 1
            while i < len(lines) and (lines[i].strip().startswith("> ") or lines[i].strip() == ">"):
                bq_lines.append(lines[i].strip()[2:] if lines[i].strip().startswith("> ") else "")
                i += 1
            bq_html = "<br>".join(_inline_markup(html.escape(bq_line)) for bq_line in bq_lines)
            out_lines.append(f"<blockquote>{bq_html}</blockquote>")
            continue

        item = _BLOCK_UL_RE.match(stripped) or _BLOCK_OL_RE.match(stripped)
        if item:
            _flush_para()
            pattern = item.re
            tag = "ul" if pattern is _BLOCK_UL_RE else "ol"
            items: list[str] = []
            while item:
                items.append(f"<li>{_inline_markup(html.escape(stripped[item.end() :]))}</li>")
                i += 1
                if i == len(lines):
                    break
                stripped = lines[i].strip()
                item = pattern.match(stripped)
            out_lines.append(f"<{tag}>" + "".join(items) + f"</{tag}>")
            continue

        if not stripped:
            _flush_para()
            i += 1
            continue

        para_buf.append(stripped)
        i += 1

    _flush_para()


def _inline_markup(text: str) -> str:
    """Format escaped prose, skipping only patterns whose required literal is absent."""
    if "`" in text:
        text = _INLINE_CODE_SUB_RE.sub(lambda m: f"<code>{m.group(1)}</code>", text)
    if "**" in text:
        text = _INLINE_BOLD_SUB_RE.sub(r"<b>\1</b>", text)
    if "*" in text:
        text = _INLINE_ITALIC_STAR_RE.sub(r"<i>\1</i>", text)
    if "_" in text:
        text = _INLINE_ITALIC_UNDER_RE.sub(r"<i>\1</i>", text)
    if "~~" in text:
        text = _INLINE_STRIKE_RE.sub(r"<s>\1</s>", text)
    if "](" in text:
        text = _INLINE_LINK_RE.sub(_render_link, text)
    return text


def _render_link(match: re.Match[str]) -> str:
    label, escaped_url = match.groups()
    url = html.unescape(escaped_url).strip()
    try:
        scheme = urllib.parse.urlsplit(url).scheme.lower()
    except ValueError:
        return label
    if scheme not in {"", "https", "http", "mailto"}:
        return label
    return f'<a href="{html.escape(url, quote=True)}" target="_blank" rel="noopener noreferrer">{label}</a>'


_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_MULTI_NL_RE = re.compile(r"\n{3,}")


def extract_text_from_telegraph_html(telegraph_html: str) -> str:
    """Extract readable plain text from a Telegraph page's HTML body.

    Used as cold-storage fallback when Redis TTL has expired but a Telegraph
    URL is still available.  We strip tags and normalise whitespace so the
    result can be served through our own Reader as plain text.

    Args:
        telegraph_html: Raw HTML from the Telegraph page (inner body).

    Returns:
        Plain text suitable for display in the Reader Mini App.
    """
    text = _TAG_STRIP_RE.sub("", telegraph_html)
    text = html.unescape(text)
    text = _MULTI_NL_RE.sub("\n\n", text)
    return text.strip()
