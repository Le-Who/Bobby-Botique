"""Match each story to a calculated aspect before linking it to the wheel."""

from __future__ import annotations

import re
from collections.abc import Callable

from app.natal.aspect_readings import aspect_reading, aspect_takeaway
from app.natal.models import Aspect, ChartData, ReportSection
from app.natal.placements import aspect_description
from app.natal.reading_editor import unsafe_text
from app.natal.reading_stats import ReadingRun

_HEADING = re.compile(r"(?m)^[ \t]*\*\*([^*\n]+)\*\*")
_ALIASES = {"квадратура": "квадрат", "тригон": "трин", "конъюнкция": "соединение", "противостояние": "оппозиция"}
_CAUTION = "При другом времени рождения эта связь может измениться."
_TITLE = "Как вы поступаете в разных ситуациях"


def _key(value: str) -> tuple[str, str, str] | None:
    match = re.fullmatch(r"(\w+)\s+(?:и|с)\s+(\w+)\s*[-–—:]\s*(\w+)[.!]?", value.strip().casefold())
    if not match:
        return None
    a, b = sorted(match.group(1, 2))
    return a, b, _ALIASES.get(match[3], match[3])


def _local_body(aspect: Aspect) -> str:
    takeaway = aspect_takeaway(aspect)
    return (f"*{takeaway}.*\n\n" if takeaway else "") + aspect_reading(aspect)


def aspect_headings(chart: ChartData) -> dict[str, Aspect]:
    labels = {p.key: p.label for p in chart.planets}
    result = {}
    for aspect in sorted(chart.aspects, key=lambda a: a.orb):
        pair, name, _ = aspect_description(aspect, labels)
        result[f"{pair} — {name}."] = aspect
    return result


def complete_aspects(
    chart: ChartData,
    draft: ReportSection | None,
    run: ReadingRun | None = None,
    contradicts: Callable[[ReportSection], bool] | None = None,
) -> ReportSection:
    expected = aspect_headings(chart)
    by_key = {_key(heading): heading for heading in expected}
    bodies: dict[str, str] = {}
    text = draft.body_markdown if draft else ""
    headings = list(_HEADING.finditer(text))
    for i, match in enumerate(headings):
        end = headings[i + 1].start() if i + 1 < len(headings) else len(text)
        body = text[match.end() : end].strip()
        key = _key(match[1])
        if key is None:
            continue
        heading = by_key.get(key)
        if heading in bodies:
            continue
        if (
            not heading
            or len(body) < 12
            or unsafe_text(body)
            or (contradicts and contradicts(ReportSection(id="section-aspects", title=heading, body_markdown=body)))
        ):
            if run:
                run.reasons["aspect_invalid"] += 1
            continue
        bodies[heading] = body

    selected = [name for name in expected if name in bodies][:3]
    missing = [name for name in expected if name not in bodies][: 3 - len(selected)]
    if run:
        run.aspect_original = len(selected)
        run.aspect_local = len(missing)
    paragraphs = []
    for name, aspect in expected.items():
        if name not in selected and name not in missing:
            continue
        body = bodies.get(name) or _local_body(aspect)
        if chart.input_quality.moon_uncertainty and "moon" in (aspect.point_a, aspect.point_b) and _CAUTION not in body:
            body += f" {_CAUTION}"
        paragraphs.append(f"**{name}** {body}")
    title = _TITLE
    if (
        draft
        and selected
        and len(draft.title) <= 160
        and not unsafe_text(draft.title)
        and not (contradicts and contradicts(draft.model_copy(update={"body_markdown": ""})))
    ):
        title = draft.title
    return ReportSection(id="section-aspects", title=title, body_markdown="\n\n".join(paragraphs))
