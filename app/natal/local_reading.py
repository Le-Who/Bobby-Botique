from __future__ import annotations

import math
import re
from dataclasses import dataclass

from app.natal.arcana import ARCANA
from app.natal.aspect_readings import aspect_meaning, aspect_reading, aspect_takeaway
from app.natal.calculator import zodiac_sign
from app.natal.models import ChartData, PlanetPosition, ReportSection, TimePrecision
from app.natal.placements import aspect_description, planet_reading, sign_label
from app.natal.planet_scenes import PLANET_SCENES
from app.natal.text_safety import plain_reading_text, strip_user_facing_blocked_notes


@dataclass(frozen=True, slots=True)
class _Topic:
    key: str
    title: str
    planets: tuple[str, ...]


TOPICS = (
    _Topic("section-identity", "Когда вы чувствуете себя собой", ("sun",)),
    _Topic("section-emotions", "Как вы приходите в себя после трудного дня", ("moon",)),
    _Topic("section-thinking", "Как вы находите нужные слова", ("mercury",)),
    _Topic("section-love", "По каким мелочам вы узнаёте симпатию", ("venus",)),
    _Topic("section-action", "Что помогает вам решиться", ("mars",)),
    _Topic("section-work-money", "Сколько стоит ваше время", ("saturn", "mars", "sun")),
    _Topic("section-shadow-patterns", "Когда привычная защита мешает", ("pluto", "uranus", "neptune", "moon", "sun")),
    _Topic("section-relationships", "Что для вас значит «я рядом»", ("venus", "moon", "mars")),
    _Topic("section-growth", "Чему хочется научиться дальше", ("jupiter", "sun")),
)


@dataclass(frozen=True, slots=True)
class _Sign:
    where: str
    plan: str
    rest: str
    care: str
    request: str
    choice: str
    relief: str


_SIGNS = {
    "Овен": _Sign(
        "в Овне",
        "Наконец-то попробую то, что давно хотелось",
        "Хочу выйти из дома, а там решу, куда идти",
        "предложить «давай я заеду за тобой прямо сейчас»",
        "Дай мне выговориться, через пару минут отпустит",
        "Решиться бывает легче, если сразу что-то попробовать.",
        "После спора вам может помочь быстрая прогулка.",
    ),
    "Телец": _Sign(
        "в Тельце",
        "Позавтракаю без спешки и проведу полдня за любимым делом",
        "Хочу вкусной еды, удобное кресло и чтобы никто не торопил",
        "привезти любимый ужин, ещё горячий",
        "Посиди со мной, можно даже помолчать",
        "Вам легче понять, чего вы хотите, когда вас не торопят.",
        "Покой часто начинается с простых телесных удобств.",
    ),
    "Близнецы": _Sign(
        "в Близнецах",
        "Загляну на лекцию, а потом заскочу к друзьям обсудить услышанное",
        "Хочу кому-нибудь позвонить и рассказать сразу всё, что накопилось за неделю",
        "прислать смешную мелочь, понятную только вам двоим",
        "Послушай, пока я пытаюсь в этом разобраться",
        "Любопытство помогает вам находить своё дело.",
        "Иногда понять, что вас задело, легче в разговоре.",
    ),
    "Рак": _Sign(
        "в Раке",
        "Позову своих, давно мы все вместе не собирались",
        "Хочу побыть дома и услышать родной голос",
        "приготовить что-то по рецепту из детства",
        "Обними меня, день сегодня был длинный",
        "Свои люди могут превратить новое место в дом.",
        "Порой достаточно услышать знакомый голос.",
    ),
    "Лев": _Sign(
        "во Льве",
        "Устрою праздник, хотя бы для двоих. И музыку подберу",
        "Хочу рассказать, что у меня получилось, и увидеть, как за меня радуются",
        "при всех рассказать, как здорово близкий человек с чем-то справился",
        "Мне важно знать, что ты гордишься мной",
        "Вам важно, чтобы в работе был виден ваш почерк.",
        "Тёплое признание ваших усилий помогает выдохнуть.",
    ),
    "Дева": _Sign(
        "в Деве",
        "Доведу до ума ту маленькую штуку, до которой никак не доходят руки",
        "Хочу, чтобы завтра утром всё нужное уже лежало на своих местах",
        "взять на себя хлопоты, которые утомляют другого",
        "Помоги разобрать хотя бы одну задачу из этого списка",
        "Вы замечаете, как сделать привычное дело удобнее.",
        "Навести порядок в одной мелочи иногда уже достаточно.",
    ),
    "Весы": _Sign(
        "в Весах",
        "Схожу с кем-нибудь на выставку, а потом мы выберем самое красивое кафе",
        "Хочу спокойно поговорить с тем, с кем на этой неделе всё шло наперекосяк",
        "спросить, как будет удобно обоим, и подстроить планы",
        "Давай подумаем об этом вместе, мне нужен твой взгляд",
        "Чужая точка зрения помогает вам уточнить свою.",
        "После ссоры дайте и себе время прийти в себя.",
    ),
    "Скорпион": _Sign(
        "в Скорпионе",
        "Выключу уведомления и с головой уйду в тему, которая не даёт покоя",
        "Хочу один честный разговор с человеком, которому доверяю",
        "остаться рядом и выслушать даже самую неудобную часть истории",
        "Скажи мне честно, как всё было, я хочу понять",
        "Вам интересно понять, что осталось за словами.",
        "О сложном бывает легче говорить с глазу на глаз.",
    ),
    "Стрелец": _Sign(
        "в Стрельце",
        "Сяду на первую электричку в незнакомый город",
        "Хочу выбраться туда, где видно горизонт",
        "позвать в маленькое путешествие и поделиться любимым местом",
        "Пойдём прогуляемся и подумаем, что ещё можно сделать",
        "Скучные детали даются легче, когда понятна большая цель.",
        "Даже маленькая поездка в планах может вас подбодрить.",
    ),
    "Козерог": _Sign(
        "в Козероге",
        "Сделаю наконец большой кусок своего проекта, без звонков и совещаний",
        "Хочу разобраться с понедельником и с чистой совестью закрыть ежедневник",
        "взять на себя одно важное дело и точно выполнить обещание",
        "Скажи, на что я точно могу рассчитывать",
        "Ваш прогресс лучше виден, если оглянуться на полгода назад.",
        "Когда всё улажено, оставьте время на собственный отдых.",
    ),
    "Водолей": _Sign(
        "в Водолее",
        "Соберу друзей попробовать одну довольно странную идею",
        "Хочу несколько часов, когда никто не ждёт от меня ответа",
        "оставить человеку свободный вечер и взять заботы на себя",
        "Дай мне немного времени, потом я приду поговорить",
        "Вам важно попробовать свой способ, даже если есть готовый.",
        "Тишина после общения помогает услышать свои мысли.",
    ),
    "Рыбы": _Sign(
        "в Рыбах",
        "Достану краски или сяду за инструмент, посмотрим, что из этого выйдет",
        "Хочу надеть наушники и побродить без цели",
        "подобрать песню, которая передаёт всё, что трудно сказать",
        "Побудь рядом, пока я пойму, что со мной происходит",
        "В чужих историях вы можете узнавать собственные желания.",
        "После насыщенного дня оставьте немного места для тишины.",
    ),
}

_FIRST_IMPRESSIONS = {
    "Овен": "Все ещё ждут, кто заговорит первым, а вы уже предложили сдвинуть столы. По одному такому жесту легко принять вас за человека, который никогда не робеет.",
    "Телец": "Вы успели найти удобное место, отодвинуть лишний стул и предложить соседу чай. Человек ещё ничего о вас не знает, а рядом уже можно устроиться поудобнее.",
    "Близнецы": "Пока остальные вспоминают имена, вы выяснили, что двое приехали из одного маленького города. Одной фразы хватило, чтобы незнакомые люди разговорились.",
    "Рак": "Кто-то стоит у двери и явно не знает, куда сесть. Вы отодвигаете сумку с соседнего стула. Порой именно эту маленькую заботу и запоминают.",
    "Лев": "Вы начинаете рассказывать, как добирались, и через минуту уже смеётся весь стол. Со стороны трудно догадаться, сколько раз вы перед встречей думали остаться дома.",
    "Дева": "Вы первым делом замечаете, что на всех не хватит приборов, и приносите ещё два. Со стороны видна собранность. А может, вам просто легче освоиться, когда руки заняты?",
    "Весы": "У двоих совершенно разные планы на вечер. Вы успеваете понять обоих и предложить вариант, который всем по душе. За этим легко упустить, чего хотели вы сами.",
    "Скорпион": "В начале вечера вы больше слушаете. А потом задаёте один вопрос, ради которого собеседник откладывает телефон. Тишину до него могли принять за сдержанность.",
    "Стрелец": "Кто-то упомянул поездку, и через пять минут вы уже вместе прокладываете маршрут на салфетке. Пожалуй, вас запомнят по тому, как легко с вами строить планы.",
    "Козерог": "Вы знаете, где все встречаются и на какой поезд надо успеть. На вас уже полагаются, хотя ваш самый смешной анекдот услышат только по дороге домой.",
    "Водолей": "За столом все отвечают, где работают. Вы спрашиваете, чем бы каждый занялся, если бы завтра был выходной. И вдруг разговор становится гораздо интереснее.",
    "Рыбы": "Вы подхватываете чужую шутку или тихо остаётесь рядом с тем, кому сейчас не до веселья. Иногда собеседнику кажется, что вы давно знакомы.",
}

_ROLES = {
    "sun": "Здесь речь о том, что хочется выбрать самому, когда никто ничего от вас не ждёт.",
    "moon": "По Луне смотрят, в какой обстановке вы наконец можете выдохнуть.",
    "mercury": "По Меркурию можно поразмышлять о том, как вы разбираетесь в новом и объясняете свои мысли другим.",
    "venus": "Венера рассказывает о вкусе и симпатии. Её легче заметить по тому, на что вы сами обращаете внимание.",
    "mars": "Здесь интересно, как вы начинаете дело и как отстаиваете своё, когда встречаете сопротивление.",
    "saturn": "Сатурн напоминает о пределах ваших сил и о том, что вы считаете своей обязанностью.",
    "jupiter": "Юпитер подсказывает, где любопытство может перерасти в дело, которому вы охотно посвятите время.",
    "uranus": "Уран заметнее всего в тот момент, когда старое правило перестаёт вас устраивать.",
    "neptune": "Нептун связывают с воображением и с тем, что мы дорисовываем, когда чего-то не знаем.",
    "pluto": "Плутон в этой истории про желание сохранить контроль, особенно когда затронуто что-то дорогое.",
}

_HOUSE_CONTEXT = {
    1: "когда вы в новой компании и ещё только знакомитесь",
    2: "когда вы решаете, на что потратить свои деньги и время",
    3: "в повседневных разговорах и переписке",
    4: "дома, среди людей, которые давно вас знают",
    5: "в творчестве и занятиях для удовольствия",
    6: "в обычных делах, которые повторяются изо дня в день",
    7: "когда вам нужно вдвоём договориться о чём-то важном",
    8: "когда вы с кем-то делите расходы или ответственность",
    9: "в путешествиях и в учёбе, когда привычные взгляды вдруг меняются",
    10: "в работе, особенно когда ваш результат видят другие",
    11: "среди друзей, с которыми вы затеяли общее дело",
    12: "в те часы, которые вы проводите наедине с собой",
}


def _sign(chart: ChartData, planet: PlanetPosition | None) -> _Sign | None:
    if not planet or planet.key in chart.input_quality.possible_signs:
        return None
    return _SIGNS.get(planet.sign)


def reading_digest(chart: ChartData, sections: list[ReportSection]) -> list[tuple[str, str, str]]:
    by_id = {section.id: section for section in sections}
    entries: dict[str, tuple[str, str]] = {}

    def add(key: str, topic: str, insight: str) -> None:
        if key in by_id and insight:
            entries[key] = (topic, insight)

    def lead(key: str, fallback: str) -> str:
        section = by_id.get(key)
        if section:
            text = plain_reading_text(strip_user_facing_blocked_notes(section.body_markdown))
            match = re.match(r"\*\*([^*<>\n\[\]#]{27,102}[.!?])\*\*", text)
            if match and len(match[1].split()) >= 6:
                return match[1]
        return fallback

    planets = {p.key: p for p in chart.planets}
    sun = _sign(chart, planets.get("sun"))
    moon = _sign(chart, planets.get("moon"))
    if sun:
        add("section-identity", "Ваш характер", lead("section-identity", sun.choice))
    elif "sun" in chart.input_quality.possible_signs and "sun" in planets:
        signs = sign_label(chart, planets["sun"])
        add(
            "section-identity",
            "Как вы делаете выбор",
            f"{signs}? Знак Солнца зависит от времени рождения. Сравните оба примера.",
        )
    if moon:
        add("section-emotions", "Что помогает выдохнуть", lead("section-emotions", moon.relief))
    elif "moon" in chart.input_quality.possible_signs and "moon" in planets:
        signs = sign_label(chart, planets["moon"])
        add(
            "section-emotions",
            "Что помогает выдохнуть",
            f"У Луны два возможных знака — {signs}. Какой способ отдохнуть вам ближе?",
        )
    connections = by_id.get("section-aspects")
    for aspect in sorted(chart.aspects, key=lambda a: a.orb):
        pair = (aspect.point_a, aspect.point_b)
        if not all(key in planets for key in pair) or (chart.input_quality.moon_uncertainty and "moon" in pair):
            continue
        takeaway = aspect_takeaway(aspect)
        label = " и ".join(planets[key].label for key in pair)
        if takeaway and connections and label in connections.body_markdown:
            add("section-aspects", label, takeaway + ".")
            break
    if chart.destiny_matrix:
        by_key = {p.key: p for p in chart.destiny_matrix.positions}
        for key, section, topic in (
            ("center", "matrix", "В центре матрицы"),
            ("female_talent", "relationships", "Близость"),
            ("money_channel", "money", "Работа"),
        ):
            point = by_key.get(key)
            if not point:
                continue
            meaning = ARCANA.get(point.arcana)
            if meaning and meaning.label == point.arcana_label:
                tips = {
                    "center": meaning.practice,
                    "female_talent": meaning.love_tip,
                    "money_channel": meaning.work_tip,
                }
                add("section-destiny-" + section, topic, tips[key])
    return [(key, *entries[key]) for key in by_id if key in entries] if len(entries) >= 2 else []


def _summary(chart: ChartData, planets: dict[str, PlanetPosition]) -> str:
    sun = _sign(chart, planets.get("sun"))
    moon = _sign(chart, planets.get("moon"))
    paragraphs = [
        "Представьте, что завтра у вас вдруг освободился целый день. Вы просыпаетесь без будильника. На что потратите этот день?"
    ]
    if sun:
        paragraphs.append(f"«{sun.plan}». Так могло бы ответить **Солнце {sun.where}**.")
    if moon:
        paragraphs.append(f"«{moon.rest}». А так — **Луна {moon.where}**.")
    if sun and moon:
        if sun == moon:
            paragraphs.append(
                "Солнце и Луна здесь в одном знаке. То, чем вы хотите заняться по собственной воле, может заодно вас и успокоить. Когда в последний раз так совпало?"
            )
        else:
            paragraphs.append(
                "Солнце подсказывает, на что хочется потратить время, Луна — что поможет отдохнуть. Получится уместить оба желания в один день?"
            )
    elif chart.input_quality.possible_signs:
        for key in ("sun", "moon"):
            if key in chart.input_quality.possible_signs and key in planets:
                point = planets[key]
                paragraphs.append(
                    f"**{point.label} — {sign_label(chart, point)}.** Время рождения здесь меняет ответ. Ниже можно сравнить оба варианта."
                )
    elif not sun and not moon:
        paragraphs = [
            "Начните с недавнего разговора, который никак не выходит из головы. Что вам хотелось тогда сказать? Сравните своё воспоминание с примерами из карты."
        ]
    quality = chart.input_quality
    if quality.time_precision == TimePrecision.UNKNOWN:
        paragraphs.append("Без точного времени берём местный полдень. В течение дня положения могут меняться.")
    elif quality.time_precision in {TimePrecision.RANGE, TimePrecision.APPROXIMATE}:
        paragraphs.append(
            "Время указано приблизительно, поэтому при его уточнении планеты могут оказаться в других домах."
        )
    return "\n\n".join(paragraphs)


def _placement(chart: ChartData, planet: PlanetPosition) -> str:
    if planet.key in chart.input_quality.possible_signs:
        alternatives = chart.input_quality.possible_signs[planet.key]
        paragraphs = [f"**{planet.label} — {sign_label(chart, planet)}.** {planet_reading(chart, planet)}"]
        for option in alternatives:
            sign = _SIGNS.get(option)
            reading = PLANET_SCENES.get(planet.key, {}).get(option)
            if sign and reading:
                paragraphs.append(f"**Если {planet.label} {sign.where}.** {reading}")
        return "\n\n".join(paragraphs)
    sign = _sign(chart, planet)
    placement = f"{planet.label} {sign.where}" if sign else f"{planet.label} — {planet.sign}"
    intro = f"**{placement}.** {_ROLES[planet.key]}"
    story = planet_reading(chart, planet)
    quality = chart.input_quality
    paragraphs = [intro, story] if story else [intro]
    if (
        quality.time_precision == TimePrecision.EXACT
        and quality.houses_available
        and planet.house
        and planet.house in _HOUSE_CONTEXT
    ):
        context = _HOUSE_CONTEXT[planet.house]
        separator = ", " if context.startswith("когда") else " "
        paragraphs.append(f"Понаблюдайте за собой{separator}{context}.")
    return "\n\n".join(paragraphs)


def _relationships(chart: ChartData, planets: dict[str, PlanetPosition]) -> str:
    venus = _sign(chart, planets.get("venus"))
    moon = _sign(chart, planets.get("moon"))
    paragraphs = [
        "Представьте, что близкий человек вернулся домой после трудного дня. Как вы дадите ему понять, что он может на вас рассчитывать?"
    ]
    if venus:
        paragraphs.append(
            f"**Венера {venus.where}** подсказывает, как вы сами можете проявлять заботу. Например, {venus.care}."
        )
    if moon:
        paragraphs.append(
            f"А если тяжёлый день выдался у вас? «{moon.request}». Так могла бы прозвучать **Луна {moon.where}**."
        )
    if not moon and not venus:
        paragraphs.append(
            "Иногда мы предлагаем ровно ту помощь, о которой мечтаем сами. Например, берёмся решать задачу, когда человеку хотелось немного сочувствия."
        )
    paragraphs.append(
        "Спросите друг друга, какой знак внимания запомнился за последнее время. Ответ может оказаться неожиданно простым."
    )
    return "\n\n".join(paragraphs)


def _chapter(chart: ChartData, section_id: str, primary: PlanetPosition, planets: dict[str, PlanetPosition]) -> str:
    if section_id == "section-relationships":
        return _relationships(chart, planets)
    body = _placement(chart, primary)
    if section_id == "section-work-money":
        example = "«Тут дел на пять минут, поможешь?» За этими минутами иногда стоят годы учёбы и целый вечер правок. Что вы обычно учитываете, когда называете цену за свою работу?"
        if primary.key == "saturn":
            return body + "\n\n" + example
        return (
            example
            + "\n\n"
            + _ROLES[primary.key]
            + " Вспомните, в какой момент в последний раз хотелось пересмотреть условия."
        )
    if section_id == "section-shadow-patterns":
        practice = "Попробуйте восстановить минуту перед привычной реакцией. Что вы услышали, чего испугались, что захотелось защитить? Там часто и прячется возможность ответить иначе."
        if primary.key in {"uranus", "neptune", "pluto"}:
            return body + "\n\n" + practice
        return (
            "У сильной привычки есть теневая сторона. Например, стараясь предусмотреть всё для близких, можно незаметно начать решать за них.\n\n"
            + practice
        )
    if section_id == "section-growth":
        practice = "Выберите маленькую пробу. Например, до записи на длинный курс проведите вечер за тем занятием, которому там учат. Захочется ли завтра продолжить?"
        if primary.key == "jupiter":
            return body + "\n\n" + practice
        return _ROLES[primary.key] + "\n\n" + practice
    return body


def _aspects_text(chart: ChartData) -> str:
    labels = {planet.key: planet.label for planet in chart.planets}
    aspects = sorted(chart.aspects, key=lambda item: item.orb)
    paragraphs = [
        "У каждой планеты в этой истории своя роль. Линия между ними показывает, в чём два желания помогают друг другу или спорят."
    ]
    explained = set()
    for aspect in aspects[:3]:
        pair, name, _ = aspect_description(aspect, labels)
        meaning = aspect_meaning(aspect) if aspect.aspect not in explained else ""
        explained.add(aspect.aspect)
        topic = f"{meaning}. " if meaning else ""
        caution = ""
        if chart.input_quality.moon_uncertainty and "moon" in {aspect.point_a, aspect.point_b}:
            caution = " При другом времени рождения эта связь может измениться."
        paragraphs.append(f"**{pair} — {name}.** {topic}{aspect_reading(aspect)}{caution}".strip())
    return "\n\n".join(paragraphs)


def _first_impression(chart: ChartData) -> ReportSection | None:
    quality = chart.input_quality
    angle = chart.angles.get("ascendant")
    if (
        not chart.planets
        or quality.time_precision != TimePrecision.EXACT
        or not quality.angles_available
        or quality.ascendant_changes_sign
        or angle is None
        or not math.isfinite(angle)
    ):
        return None
    sign = zodiac_sign(angle)
    return ReportSection(
        id="section-ascendant",
        title="Какими вас видят в первые пять минут",
        body_markdown=(
            f"**Асцендент {_SIGNS[sign].where}.** Так называют знак, который восходил в момент рождения. "
            "С ним связывают первое впечатление. Представьте вечер в незнакомой компании.\n\n"
            f"{_FIRST_IMPRESSIONS[sign]}\n\n"
            "Спросите у давнего друга, что он подумал о вас при знакомстве. В чём он тогда ошибся?"
        ),
        chart_refs=["ascendant"],
    )


def _matches_pairs(chart: ChartData, section: ReportSection) -> bool:
    labels = {planet.key: planet.label for planet in chart.planets}
    headings = set(re.findall(r"(?m)^\*\*([^*\n]+)\*\*", section.body_markdown))
    expected = set()
    for aspect in chart.aspects:
        pair, name, _ = aspect_description(aspect, labels)
        expected.add(f"{pair} — {name}.")
    return bool(headings) and headings <= expected


def complete_chart_reading(chart: ChartData, sections: list[ReportSection]) -> list[ReportSection]:
    """Keep the prose and the interactive chart tied to the same calculated points."""
    result = [section for section in sections if section.id not in {"section-ascendant", "section-aspects"}]
    impression = _first_impression(chart)
    if impression:
        result.append(impression)
    if chart.aspects:
        pairs = next((section for section in sections if section.id == "section-aspects"), None)
        if not pairs or not _matches_pairs(chart, pairs):
            pairs = ReportSection(
                id="section-aspects",
                title="Какие желания уживаются, а какие спорят",
                body_markdown=_aspects_text(chart),
            )
        result.append(pairs)
    return result


def build_local_sections(chart: ChartData) -> list[ReportSection]:
    planets = {planet.key: planet for planet in chart.planets}
    sections = [
        ReportSection(
            id="section-summary",
            title="Один день без планов",
            body_markdown=_summary(chart, planets),
            chart_refs=[key for key in ("sun", "moon") if key in planets],
        )
    ]
    for topic in TOPICS:
        available = [planets[key] for key in topic.planets if key in planets]
        if available:
            sections.append(
                ReportSection(
                    id=topic.key,
                    title=topic.title,
                    body_markdown=_chapter(chart, topic.key, available[0], planets),
                    chart_refs=[p.key for p in available],
                )
            )
    return complete_chart_reading(chart, sections)
