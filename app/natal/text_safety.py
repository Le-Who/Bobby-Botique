from __future__ import annotations

import re

from app.natal.models import ReportSection

_USER_FACING_BLOCKED_PATTERNS: tuple[str, ...] = (
    r"\bephem-local\b",
    r"\bequal-house\b",
    r"\breference\s+validation\b",
    r"техническ\w*\s+примечан",
    r"расчетн\w*\s+движ",
    r"расч[её]тн\w*\s+движ",
    r"ручн\w*\s+валидац",
    r"равнодомн\w*\s+систем",
    r"сетки\s+домов",
    r"угловые\s+точки",
    r"эвристическ\w*[^.\n]*(?:дом|угл|асцендент|mc)",
)

_USER_FACING_BLOCKED_RE = re.compile("|".join(_USER_FACING_BLOCKED_PATTERNS), re.IGNORECASE)


_NUMBER = r"\d{1,3}(?:[.,]\d+)?"
_DEGREES = r"°(?:[ \t]*\d{1,2}[′’'])?"
_UNIT = rf"(?:{_DEGREES}|градус(?:а|ов)?\b|deg(?:rees?)?\b)"
_ORB = rf"\b(?:орб(?:ис)?(?:ом|а)?|orb)\b[ \t]*(?:[:=—-][ \t]*)?{_NUMBER}(?:[ \t]*{_UNIT})?"
_HOUSE = r"(?:дом[ \t]*\d{1,2}|\d{1,2}(?:-й)?[ \t]*дом)\b"
_COORDINATE = rf"\b(?:угол[ \t]+{_NUMBER}[ \t]*{_UNIT}|{_NUMBER}[ \t]*{_DEGREES})(?:,[ \t]*{_HOUSE})?"
_ANNOTATION = rf"(?:{_ORB}|{_COORDINATE})(?!\w)"
_NOTE_SEPARATOR = r"[ \t]*(?:[,;·/]|и\b)[ \t]*"
_PARENTHESIZED_NOTE = rf"\([ \t]*{_ANNOTATION}(?:{_NOTE_SEPARATOR}{_ANNOTATION})*+[ \t]*\)"
_CALCULATION_NOTE = re.compile(
    rf"[ \t]?(?:[,;:·—][ \t]*)?(?:{_PARENTHESIZED_NOTE}|{_ANNOTATION})",
    re.IGNORECASE,
)
_LEGACY_EMPTY_NOTE = re.compile(r"(?:^|[ \t])\([ \t]*(?:и|/)?[ \t]*\)", re.IGNORECASE | re.MULTILINE)


def plain_reading_text(markdown: str) -> str:
    """Keep measurement annotations out of both new and saved readings."""
    clean = markdown.replace(
        "Чем меньше орб, тем ближе угол между планетами к точному. Ниже — самые точные связи в карте.",
        "Вот как могут сочетаться ваши привычки и желания.",
    )
    clean, removed = _CALCULATION_NOTE.subn("", clean)
    clean, remnants = _LEGACY_EMPTY_NOTE.subn("", clean)
    if removed or remnants:
        clean = re.sub(r"(?m)^[ \t]*(?:[-•][ \t]*)?\*{0,2}[.,]?\*{0,2}[ \t]*$", "", clean)
        clean = re.sub(r"(?<!\.)([.!?])\.(?!\.)", r"\1", clean)
        clean = re.sub(r"(?m)^\.[ \t]+", "", clean)
        clean = re.sub(r"\n{3,}", "\n\n", clean)
    return clean.strip()


def contains_user_facing_blocked_language(value: str) -> bool:
    return bool(_USER_FACING_BLOCKED_RE.search(value))


def strip_user_facing_blocked_notes(markdown: str) -> str:
    paragraphs = [paragraph.strip() for paragraph in re.split(r"\n{2,}", markdown.strip())]
    cleaned_paragraphs: list[str] = []
    for paragraph in paragraphs:
        if not paragraph:
            continue
        if not contains_user_facing_blocked_language(paragraph):
            cleaned_paragraphs.append(paragraph)
            continue
        cleaned = _strip_blocked_sentences(paragraph)
        if cleaned and not contains_user_facing_blocked_language(cleaned):
            cleaned_paragraphs.append(cleaned)
    return "\n\n".join(cleaned_paragraphs).strip()


def sanitize_user_facing_sections(sections: list[ReportSection]) -> list[ReportSection]:
    cleaned_sections: list[ReportSection] = []
    for section in sections:
        cleaned_body = strip_user_facing_blocked_notes(section.body_markdown)
        if cleaned_body:
            cleaned_sections.append(section.model_copy(update={"body_markdown": cleaned_body}))
    return cleaned_sections


def _strip_blocked_sentences(paragraph: str) -> str:
    cleaned_lines: list[str] = []
    for line in paragraph.splitlines():
        if not _USER_FACING_BLOCKED_RE.search(line):
            cleaned_lines.append(line.rstrip())
            continue
        sentences = re.split(r"(?<=[.!?。])\s+", line.strip())
        kept = [
            sentence.strip()
            for sentence in sentences
            if sentence.strip() and not _USER_FACING_BLOCKED_RE.search(sentence)
        ]
        if kept:
            cleaned_lines.append(" ".join(kept).strip())
    return "\n".join(line for line in cleaned_lines if line.strip()).strip()
