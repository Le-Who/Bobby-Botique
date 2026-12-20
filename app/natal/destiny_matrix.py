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


_RAY_SCENES = {
    "axis_top_outer": "Вы услышали чей-то рассказ и подумали «вот бы мне так». У кого вам хотелось бы научиться {strength}?",
    "axis_top_mid": "Два интересных занятия совпали по времени. В каком из них вам удастся {strength}?",
    "axis_top_inner": "Вспомните решение, которым до сих пор гордитесь. Помогло ли вам тогда умение {strength}?",
    "axis_right_outer": "В компанию пришёл новичок. На каком примере вы показали бы ему, как {strength}?",
    "axis_right_mid": "Общее дело застопорилось. Что бы вы предложили, если бы друзья рассчитывали на ваше умение {strength}?",
    "axis_right_inner": "Допустим, завтра у вас на час меньше работы. Хотелось бы всё равно потратить этот час на то, чтобы {strength}?",
    "axis_bottom_outer": "Тяжёлая неделя позади, вы освободили себе вечер. Хочется ли вам и дома {strength}?",
    "axis_bottom_mid": "Вспомните субботу, после которой действительно прибавилось сил. Было ли у вас время {strength}?",
    "axis_bottom_inner": "Пора сделать паузу, а вы всё ещё пытаетесь {strength}. По какому признаку вы поймёте, что на сегодня хватит?",
    "axis_left_outer": "С вами знакомят нового человека. Как скоро он догадается, что вы умеете {strength}?",
    "axis_left_mid": "Спросите друга, что ему запомнилось при знакомстве. Вспомнит ли он ваше умение {strength}?",
    "axis_left_inner": "Рядом с близкими порой ведёшь себя совсем иначе. С кем вам легче всего {strength}?",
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
    if position.key == "money_channel":
        return meaning.work
    if position.key == "karmic_tail":
        return meaning.relationship
    if position.key == "portrait":
        return f"При знакомстве в вас могут заметить умение {meaning.strength}. За какой совет к вам возвращаются?"
    if position.key == "higher_self":
        return f"Что вас вдохновляет в других? Для этого аркана важна способность {meaning.strength}. У кого вы хотели бы этому научиться?"
    if position.key == "soul_task":
        return f"Где вы находите применение своему умению {meaning.strength}? Вспомните дело, за которое вы берётесь по своей воле."
    if position.key == "comfort":
        return f"Когда день идёт наперекосяк, вам может помочь умение {meaning.strength}. {meaning.practice}"
    if position.key in {"male_talent", "female_talent"}:
        return f"Кто из ваших близких умел {meaning.strength}? Вспомните случай, когда вы вдруг поступили в точности так же."
    if position.kind == "intermediate":
        scene = _RAY_SCENES.get(position.key)
        return scene.format(strength=meaning.strength) if scene else meaning.practice
    return meaning.scene


def matrix_line_reading(line: DestinyMatrixLine, positions: dict[str, DestinyMatrixPosition]) -> tuple[str, str]:
    if len(line.position_keys) != 3 or not all(key in positions for key in line.position_keys):
        return "", ""
    first, middle, last = (positions[key] for key in line.position_keys)
    anchor = last if line.key == "love_line" else middle
    meaning = ARCANA.get(anchor.arcana)
    if not meaning or meaning.label != anchor.arcana_label:
        return "", ""
    if line.key == "love_line":
        return meaning.love_tip, meaning.relationship
    if line.key == "money_line":
        return meaning.work_tip, meaning.work
    if line.key == "male_line":
        return (
            "Что из семейного опыта пригодилось в работе",
            f"Бывает, коллеги благодарят вас за то, что в семье считалось само собой разумеющимся. "
            f"Кто из родных показал вам, как {first.interpretation}?",
        )
    if line.key == "female_line":
        return (
            "Какую семейную привычку вы сохранили",
            f"Вы слышите собственную интонацию и вдруг узнаёте чей-то голос из детства. "
            f"Кто из близких умел {first.interpretation}? Что из этого вы делаете теперь по-своему?",
        )
    if line.key == "karmic_tail":
        return (
            "Момент, когда можно ответить иначе",
            f"В середине разговора вы вдруг понимаете, что уже знаете его финал. "
            f"Вот что может повторяться в таких случаях. {meaning.risk} "
            "Какую фразу вы хотели бы попробовать вместо привычной?",
        )
    return "", ""


def build_destiny_matrix_sections(matrix: DestinyMatrixData) -> list[ReportSection]:
    by_key = {position.key: position for position in matrix.positions}
    center = by_key["center"]
    portrait = by_key["portrait"]
    higher_self = by_key["higher_self"]
    soul_task = by_key["soul_task"]
    comfort = by_key["comfort"]
    male = by_key["male_talent"]
    female = by_key["female_talent"]
    money = by_key["money_channel"]
    karmic = by_key["karmic_tail"]
    story = ARCANA[center.arcana]
    if comfort.arcana == soul_task.arcana:
        work_skills = (
            f"На обоих концах линии одно и то же число — **{_arcana(comfort)}**. "
            f"Вам может казаться, что все умеют {comfort.interpretation}. "
            "Как раз такую часть своей работы легко не заметить."
        )
    else:
        work_skills = (
            "Вот за что к вам могут обращаться снова.\n\n"
            f"**{_arcana(comfort)}** — за умение {comfort.interpretation}.\n\n"
            f"**{_arcana(soul_task)}** — за умение {soul_task.interpretation}."
        )
    if center.arcana == portrait.arcana:
        impression = (
            "Внешний портрет — **"
            + _arcana(portrait)
            + "**. Одно и то же число повторяется в центре и слева. Как думаете, легко ли при первом знакомстве догадаться, что для вас действительно важно?"
        )
    else:
        impression = f"Внешний портрет — **{_arcana(portrait)}**. При знакомстве люди могут раньше всего заметить, как вы умеете {portrait.interpretation}. А что они обычно узнают о вас только со временем?"
    return [
        ReportSection(
            id="section-destiny-matrix",
            title="Что в вас замечают сразу",
            body_markdown=(
                f"{story.scene}\n\n"
                f"Ваша центральная энергия — **{_arcana(center)}**. Как в вашем случае проявляется эта тема — {story.theme}?\n\n"
                f"{impression}"
            ),
            chart_refs=["destiny:center", "destiny:portrait"],
        ),
        ReportSection(
            id="section-destiny-comfort",
            title="К чему вы возвращаетесь за передышкой",
            body_markdown=(
                "Вечер наконец свободен. На что первым делом потянуло — что-то закончить, кому-то позвонить, остаться в тишине?\n\n"
                f"Зона комфорта — **{_arcana(comfort)}**. Привычный ход здесь — {comfort.interpretation}. "
                f"У него есть и обратная сторона. {comfort.shadow}\n\n"
                f"{ARCANA[comfort.arcana].practice}"
            ),
            chart_refs=["destiny:comfort"],
        ),
        ReportSection(
            id="section-destiny-relationships",
            title="Как вы договариваетесь о близости",
            body_markdown=(
                f"{ARCANA[female.arcana].relationship}\n\n"
                f"Это один из сюжетов линии отношений. На её конце — **{_arcana(female)}**, в начале — **{_arcana(karmic)}**. "
                f"Вот где можно оступиться. {karmic.shadow}\n\n"
                f"В центре — **{_arcana(center)}**. Что изменится, если в этот момент попробовать {center.interpretation}?"
            ),
            chart_refs=["destiny:karmic_tail", "destiny:center", "destiny:female_talent"],
        ),
        ReportSection(
            id="section-destiny-money",
            title="За что на самом деле ценят вашу работу",
            body_markdown=(
                f"{ARCANA[money.arcana].work}\n\n"
                f"В матрице это ваш денежный канал — **{_arcana(money)}**. "
                f"{work_skills}\n\n"
                "Вспомните, за что вас недавно поблагодарили. Что именно с вашей помощью стало проще?"
            ),
            chart_refs=["destiny:money_channel", "destiny:soul_task", "destiny:comfort"],
        ),
        ReportSection(
            id="section-destiny-lineage",
            title="Какие семейные привычки остались с вами",
            body_markdown=(
                "Поймали себя на том, что говорите в точности как кто-то из родных? Даже интонация та же. "
                "С таких мелочей удобно читать две диагонали матрицы.\n\n"
                f"Мужская линия соединяет **{_arcana(male)}**, **{_arcana(center)}** и **{_arcana(money)}**. "
                f"Кто из близких показывал, как {male.interpretation}? Применяете ли вы это в работе?\n\n"
                f"Женская линия соединяет **{_arcana(female)}**, **{_arcana(center)}** и **{_arcana(karmic)}**. "
                f"У кого получалось {female.interpretation}? В какой ситуации вам сегодня хочется поступить по-своему?\n\n"
                f"**Кармический хвост — {_arcana(karmic)}.** Так здесь называют повторяющийся сюжет. "
                "Вы сами решаете, какие из семейных привычек стоит сохранить."
            ),
            chart_refs=[
                "destiny:male_talent",
                "destiny:center",
                "destiny:money_channel",
                "destiny:female_talent",
                "destiny:karmic_tail",
            ],
        ),
        ReportSection(
            id="section-destiny-self-search",
            title="Что даётся вам легче, чем кажется",
            body_markdown=(
                "Поиск себя можно начать с переписки. Найдите несколько сообщений, в которых вас о чём-то просили. "
                "Например, «помоги выбрать», «объясни ещё раз», «побудь со мной». Какая просьба повторяется?\n\n"
                f"У портрета, **{_arcana(portrait)}**, своя подсказка — {portrait.interpretation}. "
                f"Центр, **{_arcana(center)}**, предлагает другую проверку. {story.practice}\n\n"
                "Что вам самому понравилось в этой роли? Лёгкость и удовольствие не всегда совпадают."
            ),
            chart_refs=["destiny:portrait", "destiny:center"],
        ),
        ReportSection(
            id="section-destiny-socialization",
            title="Какую роль вы берёте в компании",
            body_markdown=(
                "Вы с друзьями собираетесь за город. Кто-то ищет место, кто-то примиряет любителей палаток с любителями гостиниц, кто-то напоминает про дождь. Чем занимаетесь вы?\n\n"
                f"**Социализация** в матрице — вопрос о вашем месте в общем деле. Справа стоит **{_arcana(soul_task)}**. "
                f"Подсказка этой точки — {soul_task.interpretation}. "
                "Вам хочется делать это и дальше или было бы интересно однажды поменяться с кем-нибудь ролями?"
            ),
            chart_refs=["destiny:soul_task"],
        ),
        ReportSection(
            id="section-destiny-spiritual",
            title="Чем вы дорожите, когда приходится выбирать",
            body_markdown=(
                "Духовная гармония звучит отвлечённо. А вот два приглашения на один вечер — вполне конкретный выбор. Куда вы пошли бы, если бы точно знали, что никто не обидится?\n\n"
                f"Верхнее число **{_arcana(higher_self)}** напоминает об умении {higher_self.interpretation}. "
                f"В центре — **{_arcana(center)}**, его тема — {story.theme}. "
                "Какая из этих подсказок лучше объясняет ваш выбор?"
            ),
            chart_refs=["destiny:higher_self", "destiny:center"],
        ),
        ReportSection(
            id="section-destiny-energy",
            title="После каких дел остаются силы",
            body_markdown=(
                "Бывает, что после восьми часов за любимым делом ещё охота гулять, а один короткий звонок выматывает на весь день. "
                "Чтобы заметить свой энергетический ритм, сравните два таких вечера.\n\n"
                f"**{_arcana(comfort)}** внизу схемы отвечает за привычный способ восстановиться, **{_arcana(money)}** на линии работы — за то, куда уходят силы. "
                f"Если вы весь день старались {money.interpretation}, чего вам хочется теперь?\n\n"
                "Пару дней записывайте, какое занятие хотелось продолжить и после какого вы с облегчением посмотрели на часы."
            ),
            chart_refs=["destiny:comfort", "destiny:money_channel"],
        ),
        ReportSection(
            id="section-destiny-periods",
            title="Восемь десятилетий в вопросах",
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


_AGE_SCENES = {
    0: "Вспомните двор, любимую игру или место за семейным столом. Кто рядом с вами умел {strength}?",
    10: "Друзья зовут за компанию, дома ждут совсем другого. Помогало ли в такие минуты умение {strength}?",
    20: "Первая работа, смена учёбы, знакомство с новой компанией. В какой из таких историй пригодилось бы умение {strength}?",
    30: "Представьте, что двое планируют переезд и каждый по-своему понимает слово «уют». Где здесь пригодится способность {strength}?",
    40: "В общем деле освободилась важная роль. Как она изменится, если вы возьмётесь за неё и попробуете {strength}?",
    50: "Вас просят показать, как вы справились со сложной задачей. Как бы вы научили другого {strength}?",
    60: "В расписании появился свободный день. Что вам хочется вернуть в него? Возможно, как раз то занятие, где можно {strength}.",
    70: "Представьте, что близкие собирают истории о вашей жизни. Какая из них лучше всего покажет ваше умение {strength}?",
}


def _periods_markdown(periods: list[DestinyMatrixLifePeriod]) -> str:
    lines = [
        "Выберите десятилетие. Если оно уже позади, вспомните один день того времени. Если впереди — представьте, что вам хотелось бы взять с собой. Числа на схеме отмечают смену тем.",
    ]
    questions = {start: question for start, _, _, question in _PERIOD_KEYS}
    for period in periods:
        meaning = ARCANA[period.arcana]
        question = questions.get(period.start_age, "Что вы хотели бы сохранить из этого опыта?")
        example = _AGE_SCENES.get(period.start_age, "Вам пригодилось бы умение {strength}?").format(
            strength=meaning.strength
        )
        lines.extend(
            [
                f"### {period.start_age}-{period.end_age} лет — {_arcana(period)}",
                f"**Главный сюжет.** {period.focus.capitalize()}. {question}",
                f"**Как это может проявиться.** {example}",
                f"**Теневой риск.** {meaning.risk}",
                f"**Практичный ориентир.** {meaning.practice}",
            ]
        )
    return "\n\n".join(lines)


def _arcana(position: DestinyMatrixPosition | DestinyMatrixLifePeriod) -> str:
    return f"{position.arcana}. {position.arcana_label}"
