"""Parse and strip LLM-emitted hidden tags from response text.

Tags handled:
    [VOICE]                  — voice output intent
    [INTENT:draw|research|tts] — proactive intent routing
    [SUGGESTIONS: s1 | s2 | s3] — smart follow-up suggestions

Drafts hide a possible suggestion suffix. Only the completed response
populates the suggestion cache and supplies actions for delivery.
"""

from __future__ import annotations

import hashlib
import re

from cachetools import LRUCache

SUGGESTION_CACHE: LRUCache[str, str] = LRUCache(maxsize=10000)

_INTENT_RE = re.compile(r"\[INTENT:(draw|research|tts)\]", re.IGNORECASE)

INTENT_BUTTONS: dict[str, tuple[str, str]] = {
    "draw": ("🎨 Нарисовать эту сцену?", "intent_route:draw"),
    "research": ("🔬 Глубокий анализ?", "intent_route:research"),
    "tts": ("🎧 Озвучить?", "intent_route:tts"),
}


def extract_intent(text: str) -> tuple[str, str | None]:
    """Extract and strip [INTENT:xxx] tag from response text.

    Returns:
        (cleaned_text, intent_type) where intent_type is 'draw', 'research',
        'tts', or None if no intent tag was found.
    """
    m = _INTENT_RE.search(text)
    if m:
        cleaned = text[: m.start()] + text[m.end() :]
        return cleaned, m.group(1).lower()
    return text, None


_SUGGESTIONS_HEADER = re.compile(r"\[[^\S\r\n]*[SCС]UGGESTIONS[^\S\r\n]*:", re.IGNORECASE)
_SUGGESTIONS_RE = re.compile(
    _SUGGESTIONS_HEADER.pattern + r"\s*([^\s\[\]][^\[\]]*|[^\S\n])\]",
    re.IGNORECASE,
)
_SUGGESTION_ITEM_RE = re.compile(r"[^|]+")

MAX_SUGGESTIONS = 3
MAX_SUGGESTION_LABEL_LEN = 100


def hide_draft_suggestions(text: str) -> str:
    """Withhold a trailing tag even when a delta splits its name."""
    start = text.rfind("[")
    if start < 0:
        return text
    if _SUGGESTIONS_HEADER.match(text, start):
        return text[:start].rstrip()
    suffix = text[start + 1 :].strip().upper()
    if not suffix or (suffix[0] in "SCС" and "UGGESTIONS".startswith(suffix[1:])):
        return text[:start].rstrip()
    return text


def extract_suggestions(text: str) -> tuple[str, list[dict[str, str]]]:
    """Extract and strip [SUGGESTIONS: ...] tag from response text.

    Returns:
        (cleaned_text, suggestions_list) where suggestions_list contains
        dicts of {"id": short_hash, "label": visual_text}.
    """
    m = _SUGGESTIONS_RE.search(text, 0, text.rfind("]") + 1)
    if not m:
        return text, []

    suggestions = []
    for item in _SUGGESTION_ITEM_RE.finditer(text, *m.span(1)):
        s = item[0].strip()
        if not s:
            continue

        full_text = s
        if len(s) > MAX_SUGGESTION_LABEL_LEN:
            s = s[: MAX_SUGGESTION_LABEL_LEN - 3] + "..."

        s_id = hashlib.sha256(full_text.encode("utf-8")).hexdigest()[:10]
        SUGGESTION_CACHE[s_id] = full_text

        suggestions.append({"id": s_id, "label": s})
        if len(suggestions) == MAX_SUGGESTIONS:
            break

    cleaned = text[: m.start()] + text[m.end() :]
    return cleaned, suggestions


def parse_response_tags(text: str) -> tuple[str, str | None, list[dict[str, str]]]:
    """Parse all LLM hidden tags from response text in one pass.

    Returns:
        (cleaned_text, intent_type, suggestions)
    """
    text, suggestions = extract_suggestions(text)
    text, intent = extract_intent(text) if "[" in text else (text, None)
    if "\n\n\n" in text:
        text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip(), intent, suggestions


_CODE_BLOCK_RE = re.compile(r"```(?:\w*)\n(.*?)```", re.DOTALL)

_MIN_CODE_BLOCK_LEN = 20


def extract_first_code_block(text: str) -> str | None:
    """Extract the first significant fenced code block from response text.

    Returns the code content (without fences) if found and >= 20 chars,
    or None if no code block is present.  Used to offer a CopyTextButton.
    """
    m = _CODE_BLOCK_RE.search(text)
    if m:
        code = m.group(1).strip()
        if len(code) >= _MIN_CODE_BLOCK_LEN:
            return code
    return None
