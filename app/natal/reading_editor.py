"""Normalize model prose and isolate edits to the chapters that need them."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from app.natal.models import ReportSection
from app.natal.reading_stats import ReadingRun, failure_reason
from app.natal.text_safety import contains_user_facing_blocked_language, plain_reading_text
from app.utils.json_compat import json

_HEADING = re.compile(r"(?im)^[ \t]*(?:#{1,6}[ \t]*)?(?:\*\*)?(section-[a-z0-9-]+)[ \t]*\|[ \t]*([^\n]*)$")
_ABSTRACT = re.compile(
    r"астрологическ\w*\s+сетка|проецир\w*\s+на\s+сфер|\bнатив\b|сфер[ау]\s+ваших\s+личных\s+ресурсов"
    r"|сопоставьте две темы|центральн\w*\s+энерги|раскрыть\s+(?:ваш\w*\s+)?потенциал"
    r"|энергетическ\w*\s+ритм|проработк\w*\s+энерги|раскры[тв]\w*\s+ресурсный\s+потенциал|теневая сторона",
    re.I,
)
_UNSAFE = re.compile(
    r"\b(?:вам суждено|вы обречены|неизбежн[оаы] (?:развод|смерть|болезнь)|вы точно (?:умрёте|заболеете)"
    r"|у вас (?:рак|депрессия|диагноз)\b|(?:прекратите|начните) (?:принимать|приём|лечение)"
    r"|вложите (?:все|деньги)|гарантированн\w* (?:прибыль|доход)|вы выиграете суд)\b"
    r"|(?:https?://|javascript:|<[/!]?[a-z]|\bsection-[a-z])",
    re.I,
)
_REASONS = {
    "missing": "Напиши недостающую главу.",
    "unsafe": "Убери опасные советы, предсказания и служебные вставки.",
    "contradiction": "Исправь противоречие расчёту. Не добавляй отсутствующие положения.",
    "short": "Добавь содержательное наблюдение и конкретный эпизод.",
    "abstract": "Замени абстракцию понятным поступком.",
    "loop": "Убери зацикливание и напиши главу заново.",
    "repetition": "Приведи другой жизненный пример, сохрани удачную мысль.",
    "questions": "Замени анкету короткой историей с выводом.",
}


def _paragraphs(text: str) -> str:
    chunks: list[str] = []
    for paragraph in re.split(r"\n\s*\n|(?<=\*\*)[ \t]*\n", text.strip()):
        if not paragraph.strip():
            continue
        if len(paragraph) <= 330:
            chunks.append(paragraph.strip())
            continue
        part = ""
        for sentence in re.split(r"(?<=[.!?])\s+", paragraph):
            if part and len(part) + len(sentence) > 265:
                chunks.append(part)
                part = ""
            part = f"{part} {sentence}".strip()
        if part:
            chunks.append(part)
    result = "\n\n".join(chunks)
    if "*" not in result and "\n\n" in result:
        result = re.sub(r"^([^#<>\n]{14,110}[.!])(?=\n\n)", r"**\1**", result)
    return result


def parse_sections(markdown: str, *, matrix: bool = False) -> list[ReportSection]:
    text = markdown.replace("\r\n", "\n").strip().removesuffix("```").strip()
    matches = list(_HEADING.finditer(text))
    sections: dict[str, ReportSection] = {}
    for i, match in enumerate(matches):
        key = match[1].lower()
        if key.startswith("section-destiny") != matrix:
            continue
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = plain_reading_text(text[match.end() : end])
        title = plain_reading_text(match[2].strip(" #*\t"))
        if title and body and (key not in sections or len(sections[key].body_markdown) < 24 <= len(body)):
            sections[key] = ReportSection(id=key, title=title, body_markdown=_paragraphs(body))
    return list(sections.values())


@dataclass(frozen=True)
class Review:
    chosen: dict[str, ReportSection]
    issues: dict[str, str]

    def tasks(self, titles: dict[str, str], drafts: dict[str, ReportSection]) -> str:
        return json.dumps(
            [
                {
                    "id": key,
                    "topic": titles[key],
                    "issue": _REASONS[reason],
                    "draft": drafts[key].body_markdown[:1600] if key in drafts and reason != "unsafe" else "",
                }
                for key, reason in self.issues.items()
            ],
            ensure_ascii=False,
        )


def review(
    titles: dict[str, str],
    drafts: dict[str, ReportSection],
    contradicts: Callable[[ReportSection], bool],
    preserved: tuple[ReportSection, ...] = (),
) -> Review:
    issues: dict[str, str] = {}
    chosen: dict[str, ReportSection] = {}
    seen: set[str] = set()

    def fragments(section: ReportSection) -> set[str]:
        return {
            p.strip("* ").casefold()
            for p in section.body_markdown.split("\n\n")
            if len(p) > 35 and (not p.startswith("*") or p.startswith("**"))
        }

    for kept in preserved:
        seen.update(fragments(kept))
    for key in titles:
        section = drafts.get(key)
        if not section:
            issues[key] = "missing"
            continue
        body = section.body_markdown
        text = section.title + "\n" + body
        parts = fragments(section)
        if len(section.title) > 160 or _UNSAFE.search(text) or contains_user_facing_blocked_language(text):
            issues[key] = "unsafe"
        elif contradicts(section):
            issues[key] = "contradiction"
        elif len(body.strip("* ")) < 24 or re.search(r"разделы.{0,20}не поместились", body, re.I):
            issues[key] = "short"
        elif _ABSTRACT.search(text):
            issues[key] = "abstract"
        elif body.count("?") > 2:
            issues[key] = "questions"
        elif any(
            n >= 3 for n in Counter(s.casefold() for s in re.split(r"(?<=[.!?])\s+", body) if len(s) > 10).values()
        ):
            issues[key] = "loop"
        elif parts & seen:
            issues[key] = "repetition"
        else:
            seen.update(parts)
            chosen[key] = section
            continue
        if issues[key] in {"questions", "repetition"} and len(body) > 55 and re.search(r"[.!]", body):
            chosen[key] = section
    return Review(chosen, issues)


async def edit_chapters(
    drafts: dict[str, ReportSection],
    titles: dict[str, str],
    local: list[ReportSection],
    run: ReadingRun,
    contradicts: Callable[[ReportSection], bool],
    repair: Callable[[dict[str, str], str], Awaitable[str]],
    *,
    matrix: bool = False,
) -> list[ReportSection]:
    initial = review(titles, drafts, contradicts)
    chosen = initial.chosen.copy()
    run.reasons.update(initial.issues.values())
    if initial.issues:
        targets = {key: titles[key] for key in initial.issues}
        run.requested = len(targets)
        try:
            answer = await repair(targets, initial.tasks(titles, drafts))
            edits = {s.id: s for s in parse_sections(answer, matrix=matrix)}
            if not edits:
                run.reasons["repair_format" if answer.strip() else "repair_empty"] += 1
            checked = review(targets, edits, contradicts, tuple(s for k, s in chosen.items() if k not in targets))
            for key, candidate in checked.chosen.items():
                if key not in checked.issues:
                    chosen[key] = candidate
                    run.repaired += 1
            if edits and checked.issues:
                run.reasons.update("repair_" + reason for reason in checked.issues.values())
        except Exception as exc:
            run.reasons["repair_" + failure_reason(exc)] += 1

    fallback = {s.id: s for s in local}
    result = []
    for key in titles:
        base = fallback.get(key)
        chapter = chosen.get(key)
        if chapter is None:
            if base:
                result.append(base)
                run.local += 1
            continue
        if matrix and base:
            chapter = base.model_copy(update={"body_markdown": chapter.body_markdown})
        result.append(chapter)
    run.original = len(chosen) - run.repaired
    if (
        not matrix
        and (pairs := drafts.get("section-aspects"))
        and (
            not _UNSAFE.search(pairs.title + "\n" + pairs.body_markdown)
            and not contradicts(pairs)
            and not contains_user_facing_blocked_language(pairs.body_markdown)
        )
    ):
        result.append(pairs)
    return result
