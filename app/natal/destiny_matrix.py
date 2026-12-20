from __future__ import annotations

import html
import math
from datetime import date
from itertools import pairwise

from app.natal.arcana import ARCANA
from app.natal.models import (
    DestinyMatrixData,
    DestinyMatrixLifePeriod,
    DestinyMatrixLine,
    DestinyMatrixPosition,
    ReportSection,
)

_POSITION_LAYOUT: tuple[tuple[str, str, str, float, float], ...] = (
    ("higher_self", "Высшая суть", "личные ценности и вдохновение", 460, 130),
    ("female_talent", "Женская линия", "семейный опыт по линии матери", 693, 227),
    ("soul_task", "Задача души", "выбор своего дела и роли", 790, 460),
    ("money_channel", "Денежный канал", "работа и ценность вашего вклада", 693, 693),
    ("comfort", "Зона комфорта", "привычки и восстановление сил", 460, 790),
    ("karmic_tail", "Кармический хвост", "повторяющиеся ситуации", 227, 693),
    ("portrait", "Портрет", "первое впечатление", 130, 460),
    ("male_talent", "Мужская линия", "семейный опыт по линии отца", 227, 227),
    ("center", "Центр личности", "главная тема матрицы", 460, 460),
)

_RAYS = (
    ("axis_top", "Верх", "higher_self", 0, -1),
    ("axis_right", "Справа", "soul_task", 1, 0),
    ("axis_bottom", "Низ", "comfort", 0, 1),
    ("axis_left", "Слева", "portrait", -1, 0),
)
_RAY_POINTS = {
    f"{prefix}_{node}": (460 + dx * radius, 460 + dy * radius)
    for prefix, _, _, dx, dy in _RAYS
    for node, radius in (("outer", 250), ("mid", 180), ("inner", 110))
}


def _position_sources() -> dict[str, tuple[str, ...]]:
    sources: dict[str, tuple[str, ...]] = {
        "comfort": ("portrait", "higher_self", "soul_task"),
        "center": ("portrait", "higher_self", "soul_task", "comfort"),
        "male_talent": ("portrait", "higher_self"),
        "female_talent": ("higher_self", "soul_task"),
        "money_channel": ("soul_task", "comfort"),
        "karmic_tail": ("portrait", "comfort"),
    }
    for prefix, _, outer, _, _ in _RAYS:
        middle = f"{prefix}_mid"
        sources[middle] = (outer, "center")
        sources[f"{prefix}_outer"] = (outer, middle)
        sources[f"{prefix}_inner"] = ("center", middle)
    return sources


_POSITION_SOURCES = _position_sources()

_PERIOD_KEYS = (
    (0, "portrait", "дом и первые привязанности", "Что помогало вам чувствовать себя в безопасности в детстве?"),
    (
        10,
        "male_talent",
        "первые самостоятельные решения",
        "Когда вы впервые отстояли собственное решение перед взрослыми?",
    ),
    (
        20,
        "higher_self",
        "учёба и выбор направления",
        "Какое занятие вам хотелось бы попробовать даже без гарантии успеха?",
    ),
    (30, "female_talent", "близость и взаимная поддержка", "Что для вас значит равный вклад в отношения?"),
    (
        40,
        "soul_task",
        "роль в общем деле",
        "Какую часть ответственности вы выбираете сами, а какую принимаете по привычке?",
    ),
    (50, "money_channel", "опыт и его ценность", "В каком деле другие люди чаще всего обращаются к вам за помощью?"),
    (60, "comfort", "свой ритм и отдых", "Каким занятиям вам хочется уделять больше времени?"),
    (70, "karmic_tail", "передача опыта", "Какую историю вы хотели бы сохранить для близких?"),
)


def calculate_destiny_matrix(birth_date: str) -> DestinyMatrixData:
    parsed = _parse_birth_date(birth_date)
    values = {
        "portrait": _reduce_arcana(parsed.day),
        "higher_self": _reduce_arcana(parsed.month),
        "soul_task": _reduce_arcana(sum(int(char) for char in str(parsed.year))),
    }
    for key, sources in _POSITION_SOURCES.items():
        values[key] = _reduce_arcana(sum(values[source] for source in sources))
    positions = [_build_position(key, label, theme, values[key], x, y) for key, label, theme, x, y in _POSITION_LAYOUT]
    by_key = {position.key: position for position in positions}
    for prefix, label, _, _, _ in _RAYS:
        for node, name in (("outer", "у края"), ("mid", "середина"), ("inner", "у центра")):
            key = f"{prefix}_{node}"
            number = values[key]
            positions.append(
                _build_position(
                    key, f"{label} · {name}", ARCANA[number].theme, number, *_RAY_POINTS[key], kind="intermediate"
                )
            )
    return DestinyMatrixData(
        birth_date=parsed.isoformat(),
        positions=positions,
        lines=_build_lines(by_key),
        life_periods=_build_life_periods(by_key),
    )


def matrix_calculations(matrix: DestinyMatrixData) -> dict[str, str]:
    if matrix.system != "destiny-matrix-22":
        return {}
    values = {p.key: p.arcana for p in matrix.positions}
    basics = {
        "portrait": "Основа — день рождения",
        "higher_self": "Основа — месяц рождения",
        "soul_task": "Основа — сумма цифр года",
    }
    steps = {key: label for key, label in basics.items() if key in values}
    for key, sources in _POSITION_SOURCES.items():
        if key not in values or not all(source in values for source in sources):
            continue
        terms = [values[source] for source in sources]
        total = sum(terms)
        if _reduce_arcana(total) != values[key]:
            continue
        formula = " + ".join(map(str, terms)) + f" = {total}"
        while total > 22:
            digits = str(total)
            total = sum(map(int, digits))
            formula += " → " + " + ".join(digits) + f" = {total}"
        steps[key] = formula
    return steps


def render_destiny_matrix_svg(matrix: DestinyMatrixData) -> str:
    by_key = {position.key: position for position in matrix.positions}
    parts = [
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 920 920" role="img" '
        'aria-labelledby="matrix-title matrix-desc">',
        '<title id="matrix-title">Матрица судьбы</title>',
        '<desc id="matrix-desc">В центре основной аркан, на лучах — дополнительные числа. '
        "По краю отмечен возраст. Диагонали — мужской род, женский род и линия отношений. "
        "По нижним рёбрам проходят денежный канал и кармический хвост.</desc>",
        '<defs><radialGradient id="matrix-bg">'
        '<stop offset="0%" stop-color="var(--matrix-glow, #f7fdff)"/>'
        '<stop offset="100%" stop-color="var(--matrix-glow-edge, #d6f2fa)"/></radialGradient></defs>',
        '<circle cx="460" cy="460" r="380" fill="url(#matrix-bg)" stroke="var(--matrix-line-soft, #9bcddb)" stroke-width="2"/>',
        '<circle cx="460" cy="460" r="330" fill="var(--matrix-surface, #ffffff)" stroke="var(--matrix-line, #517f96)" stroke-width="2"/>',
        '<g fill="none" stroke="var(--matrix-line-soft, #9bcddb)" stroke-width="2">'
        '<polygon points="460,130 790,460 460,790 130,460"/>'
        '<rect x="227" y="227" width="466" height="466"/>'
        '<polygon points="460,130 693,227 790,460 693,693 460,790 227,693 130,460 227,227"/>'
        '<circle cx="460" cy="460" r="180" stroke-dasharray="3 9"/></g>',
    ]
    parts.extend(_age_ticks())
    for start, end in (("portrait", "soul_task"), ("higher_self", "comfort")):
        if start in by_key and end in by_key:
            parts.append(_svg_line(by_key[start], by_key[end], "var(--matrix-line, #517f96)", 2.2, ".75"))
    lines = matrix.lines
    if not lines and all(spec[0] in by_key for spec in _POSITION_LAYOUT):
        lines = _build_lines(by_key)
    for line in lines:
        if all(key in by_key for key in line.position_keys):
            parts.append(_matrix_line(line, by_key))
    parts.extend(_matrix_node(position) for position in matrix.positions)
    parts.append("</svg>")
    return "".join(parts)


def matrix_point_reading(position: DestinyMatrixPosition) -> str:
    meaning = ARCANA.get(position.arcana)
    if not meaning or meaning.label != position.arcana_label:
        return position.interpretation
    if position.kind == "intermediate":
        return {
            "axis_top_outer": meaning.value,
            "axis_top_mid": meaning.gift,
            "axis_top_inner": meaning.practice,
            "axis_right_outer": f"Знакомая просьба? «{meaning.request}»",
            "axis_right_mid": meaning.work_tip,
            "axis_right_inner": meaning.work,
            "axis_bottom_outer": meaning.rest,
            "axis_bottom_mid": meaning.risk,
            "axis_bottom_inner": f"Когда вы в последний раз слышали дома что-то похожее? «{meaning.family}»",
            "axis_left_outer": meaning.scene,
            "axis_left_mid": meaning.love_tip,
            "axis_left_inner": meaning.relationship,
        }.get(position.key, meaning.practice)
    return {
        "money_channel": meaning.work,
        "karmic_tail": f"{meaning.risk} {meaning.practice}",
        "portrait": meaning.gift,
        "higher_self": meaning.value,
        "soul_task": f"Вот с какой просьбой к вам могут обратиться. «{meaning.request}»",
        "comfort": meaning.rest,
        "male_talent": f"Знакомы ли вам эти слова с детства? «{meaning.family}»",
        "female_talent": meaning.relationship,
    }.get(position.key, meaning.scene)


def matrix_line_reading(line: DestinyMatrixLine, positions: dict[str, DestinyMatrixPosition]) -> tuple[str, str]:
    if len(line.position_keys) != 3 or not all(key in positions for key in line.position_keys):
        return "", ""
    first, middle, last = (positions[key] for key in line.position_keys)
    anchor = {"love_line": last, "male_line": first, "female_line": first}.get(line.key, middle)
    meaning = ARCANA.get(anchor.arcana)
    if not meaning or meaning.label != anchor.arcana_label:
        return "", ""
    if line.key == "love_line":
        return meaning.love_tip, meaning.relationship
    if line.key == "money_line":
        return meaning.work_tip, meaning.work
    if line.key in {"male_line", "female_line"}:
        return f"«{meaning.family}»", "Вспомните, от кого из родных вы могли услышать эти слова. Вы сами так говорите?"
    if line.key == "karmic_tail":
        return meaning.risk, meaning.practice
    return "", ""


def can_refresh_matrix(matrix: DestinyMatrixData) -> bool:
    def recognized(entry: DestinyMatrixPosition | DestinyMatrixLifePeriod) -> bool:
        return entry.arcana in ARCANA and ARCANA[entry.arcana].label == entry.arcana_label

    keys = {p.key for p in matrix.positions}
    return (
        matrix.system == "destiny-matrix-22"
        and all(key in keys for key, *_ in _POSITION_LAYOUT)
        and all(recognized(point) for point in matrix.positions)
        and all(recognized(period) for period in matrix.life_periods)
    )


def build_destiny_matrix_sections(matrix: DestinyMatrixData) -> list[ReportSection]:
    points = {position.key: position for position in matrix.positions}
    meanings = {key: ARCANA[p.arcana] for key, p in points.items() if p.arcana in ARCANA}
    center = meanings["center"]
    portrait = meanings["portrait"]
    comfort = meanings["comfort"]
    work = meanings["money_channel"]
    love = meanings["female_talent"]
    family = meanings["male_talent"]
    role = meanings["soul_task"]
    values = meanings["higher_self"]
    habit = meanings["karmic_tail"]

    def chapter(key: str, title: str, lead: str, example: str, *refs: str) -> ReportSection:
        anchor = points[refs[0]]
        return ReportSection(
            id=f"section-destiny-{key}",
            title=title,
            body_markdown=f"**{lead}**\n\n{example}\n\n*{anchor.label} · {_arcana(anchor)}.*",
            chart_refs=[f"destiny:{ref}" for ref in refs],
        )

    family_words = f"«{family.family}»"
    if love != family:
        family_words += f"\n\n«{love.family}»"
    rest, _, example = comfort.rest.partition(". ")
    return [
        chapter("matrix", "За что вас ценят близкие", center.gift, center.scene, "center"),
        chapter("comfort", "Как отдохнуть по-своему", f"{rest}.", example, "comfort"),
        chapter(
            "relationships",
            "Что важно обсудить вдвоём",
            love.love_tip,
            love.relationship,
            "female_talent",
            "karmic_tail",
            "center",
        ),
        chapter(
            "money",
            "За что вам готовы платить",
            work.work_tip,
            work.work,
            "money_channel",
            "comfort",
            "soul_task",
        ),
        ReportSection(
            id="section-destiny-lineage",
            title="Какие слова вы могли слышать дома",
            body_markdown=(
                f"{family_words}\n\n"
                "Если эти слова вам знакомы, вспомните, кто их говорил. В какой ситуации вы сами звучите так же?"
            ),
            chart_refs=[
                f"destiny:{key}" for key in ("male_talent", "center", "money_channel", "female_talent", "karmic_tail")
            ],
        ),
        chapter(
            "self-search",
            "Что в вас замечают при знакомстве",
            portrait.gift if portrait != center else f"Уже при знакомстве заметно, что вы умеете {portrait.strength}.",
            portrait.scene
            if portrait != center
            else "Спросите друга, чем вы запомнились ему в день знакомства. Что из этого он замечает в вас до сих пор?",
            "portrait",
        ),
        chapter(
            "socialization",
            "С чем к вам идут друзья",
            f"«{role.request}»",
            f"За такой просьбой часто стоит ваша способность {role.strength}. Вам нравится эта роль или вы просто привыкли соглашаться?",
            "soul_task",
        ),
        chapter(
            "spiritual",
            "Что для вас особенно важно",
            values.value,
            "Вспомните выбор, которым вы довольны до сих пор. Что вы тогда решили сохранить, даже если пришлось от чего-то отказаться?",
            "higher_self",
        ),
        chapter("energy", "На что незаметно уходят силы", habit.risk, habit.practice, "karmic_tail"),
        ReportSection(
            id="section-destiny-periods",
            title="Что меняется с возрастом",
            body_markdown=_periods_markdown(matrix.life_periods),
            chart_refs=[f"destiny:age:{period.start_age}" for period in matrix.life_periods],
        ),
    ]


def _parse_birth_date(value: str) -> date:
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("Дата рождения должна быть в формате YYYY-MM-DD.") from exc
    if parsed.isoformat() != value:
        raise ValueError("Дата рождения должна быть в формате YYYY-MM-DD.")
    return parsed


def _reduce_arcana(value: int) -> int:
    if value <= 0:
        return 22
    while value > 22:
        value = sum(int(char) for char in str(value))
    return value or 22


def _build_position(
    key: str,
    label: str,
    theme: str,
    arcana: int,
    x: float,
    y: float,
    *,
    kind: str = "primary",
) -> DestinyMatrixPosition:
    return DestinyMatrixPosition(
        key=key,
        label=label,
        arcana=arcana,
        arcana_label=ARCANA[arcana].label,
        theme=theme,
        interpretation=ARCANA[arcana].strength,
        shadow=ARCANA[arcana].risk,
        x=x,
        y=y,
        kind=kind,
    )


def _build_lines(by_key: dict[str, DestinyMatrixPosition]) -> list[DestinyMatrixLine]:
    return [
        DestinyMatrixLine(
            key="love_line",
            label="Линия отношений",
            position_keys=["karmic_tail", "center", "female_talent"],
            summary=_line_summary("karmic_tail", "center", "female_talent", by_key),
        ),
        DestinyMatrixLine(
            key="money_line",
            label="Денежный канал",
            position_keys=["comfort", "money_channel", "soul_task"],
            summary=_line_summary("comfort", "money_channel", "soul_task", by_key),
        ),
        DestinyMatrixLine(
            key="male_line",
            label="Мужская родовая линия",
            position_keys=["male_talent", "center", "money_channel"],
            summary=_line_summary("male_talent", "center", "money_channel", by_key),
        ),
        DestinyMatrixLine(
            key="female_line",
            label="Женская родовая линия",
            position_keys=["female_talent", "center", "karmic_tail"],
            summary=_line_summary("female_talent", "center", "karmic_tail", by_key),
        ),
        DestinyMatrixLine(
            key="karmic_tail",
            label="Кармический хвост",
            position_keys=["portrait", "karmic_tail", "comfort"],
            summary=_line_summary("portrait", "karmic_tail", "comfort", by_key),
        ),
    ]


def _build_life_periods(by_key: dict[str, DestinyMatrixPosition]) -> list[DestinyMatrixLifePeriod]:
    periods: list[DestinyMatrixLifePeriod] = []
    for start_age, position_key, focus, _ in _PERIOD_KEYS:
        position = by_key[position_key]
        periods.append(
            DestinyMatrixLifePeriod(
                start_age=start_age,
                end_age=start_age + 9,
                arcana=position.arcana,
                arcana_label=position.arcana_label,
                theme=ARCANA[position.arcana].theme,
                focus=focus,
            )
        )
    return periods


def _line_summary(first_key: str, second_key: str, third_key: str, by_key: dict[str, DestinyMatrixPosition]) -> str:
    first = by_key[first_key]
    second = by_key[second_key]
    third = by_key[third_key]
    return f"{_arcana(first)} → {_arcana(second)} → {_arcana(third)}"


def _age_ticks() -> list[str]:
    parts: list[str] = []
    for age in range(80):
        angle = math.radians(180 + age / 80 * 360)
        dx, dy = math.cos(angle), math.sin(angle)
        tick = 15 if age % 5 == 0 else 7
        parts.append(
            f'<line x1="{460 + dx * 380:.1f}" y1="{460 + dy * 380:.1f}" '
            f'x2="{460 + dx * (380 + tick):.1f}" y2="{460 + dy * (380 + tick):.1f}" '
            'stroke="var(--matrix-line, #517f96)" stroke-width="2"/>'
        )
        if age % 10 == 0:
            parts.append(
                f'<a href="#period-{age}" aria-label="{age}–{age + 9} лет">'
                f'<text x="{460 + dx * 411:.1f}" y="{460 + dy * 422:.1f}" '
                'text-anchor="middle" dominant-baseline="central" font-family="Segoe UI, sans-serif" '
                f'font-size="26" font-weight="600" fill="var(--matrix-ink, #1d4156)">{age} лет</text></a>'
            )
    return parts


def _svg_line(
    first: DestinyMatrixPosition, second: DestinyMatrixPosition, color: str, width: float, opacity: str
) -> str:
    return (
        f'<line x1="{first.x:.1f}" y1="{first.y:.1f}" x2="{second.x:.1f}" y2="{second.y:.1f}" '
        f'stroke="{color}" stroke-width="{width:.1f}" stroke-linecap="round" opacity="{opacity}"/>'
    )


def _matrix_line(line: DestinyMatrixLine, by_key: dict[str, DestinyMatrixPosition]) -> str:
    colors = {
        "male_line": "var(--matrix-blue, #346fa9)",
        "female_line": "var(--matrix-pink, #ad4565)",
        "love_line": "var(--matrix-pink, #ad4565)",
        "money_line": "var(--matrix-green, #20764f)",
        "karmic_tail": "var(--matrix-violet, #7662b0)",
    }
    color = colors.get(line.key, "var(--matrix-line, #517f96)")
    segments = "".join(
        _svg_line(by_key[first], by_key[second], color, 4.0, ".8") for first, second in pairwise(line.position_keys)
    )
    keys = html.escape(" ".join(line.position_keys), quote=True)
    return (
        f'<g data-line="{html.escape(line.key, quote=True)}" data-line-points="{keys}">'
        f"<title>{html.escape(f'{line.label}: {line.summary}')}</title>{segments}</g>"
    )


def _matrix_node(position: DestinyMatrixPosition) -> str:
    key = html.escape(position.key, quote=True)
    if position.kind == "intermediate":
        radius, size, fill = 30, 34, "var(--matrix-surface, #ffffff)"
    elif position.key == "center":
        radius, size, fill = 60, 63, "var(--matrix-center, #87def1)"
    else:
        radius, size, fill = 43, 46, "var(--matrix-node, #e0edff)"
    title = html.escape(f"{position.label} · {position.arcana}. {position.arcana_label}")
    x, y = _RAY_POINTS.get(position.key, (position.x, position.y))
    return (
        f'<a href="#matrix-{key}" data-position="{key}" aria-label="{title}" '
        f'data-kind="{html.escape(position.kind, quote=True)}">'
        f"<title>{title}</title>"
        f'<circle cx="{x:.1f}" cy="{y:.1f}" r="{radius}" fill="{fill}" '
        'stroke="var(--matrix-line, #517f96)" stroke-width="2.5"/>'
        f'<text x="{x:.1f}" y="{y:.1f}" text-anchor="middle" dominant-baseline="central" '
        f'font-family="Georgia, serif" font-size="{size}" font-weight="600" fill="var(--matrix-ink, #1d4156)">'
        f"{position.arcana}</text></a>"
    )


def _periods_markdown(periods: list[DestinyMatrixLifePeriod]) -> str:
    lines = [
        "Выберите десятилетие. Для каждого возраста здесь есть вопрос и пример, который можно сравнить со своим опытом.",
    ]
    questions = {start: question for start, _, _, question in _PERIOD_KEYS}
    for period in periods:
        meaning = ARCANA[period.arcana]
        question = questions.get(period.start_age, "Что вы хотели бы сохранить из этого опыта?")
        example = {
            0: f"Звучали ли дома похожие слова? «{meaning.family}»",
            10: meaning.gift,
            20: meaning.value,
            30: meaning.relationship,
            40: f"С такой просьбой к вам могут обращаться чаще других. «{meaning.request}»",
            50: meaning.work,
            60: meaning.rest,
            70: meaning.scene,
        }.get(period.start_age, meaning.gift)
        lines.extend(
            [
                f"### {period.start_age}-{period.end_age} лет — {_arcana(period)}",
                f"**Главный сюжет.** {period.focus.capitalize()}. {question}",
                f"**Как это может проявиться.** {example}",
                f"**Что мешает.** {meaning.risk}",
                f"**Что попробовать.** {meaning.practice}",
            ]
        )
    return "\n\n".join(lines)


def _arcana(position: DestinyMatrixPosition | DestinyMatrixLifePeriod) -> str:
    return f"{position.arcana}. {position.arcana_label}"
