from __future__ import annotations

import math
import re
from dataclasses import dataclass

from app.natal.aspect_readings import aspect_reading, aspect_takeaway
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
    _Topic("section-identity", "Что заметно в ваших поступках", ("sun",)),
    _Topic("section-emotions", "Что помогает в трудный день", ("moon",)),
    _Topic("section-thinking", "Как вы ведёте разговор", ("mercury",)),
    _Topic("section-love", "Как вы понимаете, что вас любят", ("venus",)),
    _Topic("section-action", "Как вы берётесь за дело", ("mars",)),
    _Topic("section-work-money", "На что уходит ваше время", ("saturn", "mars", "sun")),
    _Topic("section-shadow-patterns", "Когда трудно отпустить ситуацию", ("pluto", "uranus", "neptune", "moon", "sun")),
    _Topic("section-relationships", "Как вы заботитесь и чего ждёте в ответ", ("venus", "moon", "mars")),
    _Topic("section-growth", "Как вам проще учиться", ("jupiter", "sun")),
)


@dataclass(frozen=True, slots=True)
class _Sign:
    where: str
    pressure: str
    moment: str
    words: str
    care: str
    request: str
    hurt: str


_SIGNS = {
    "Овен": _Sign(
        "в Овне",
        "Иногда вам проще сделать всё самостоятельно, чем дождаться помощи.",
        "Вы предлагаете друзьям встретиться. Проходит час, никто не ответил, и вот вы уже выбрали кафе, забронировали столик и решаете, как всем добраться.",
        "Я найду место, а кто возьмёт на себя дорогу?",
        "Если близкому плохо, вы готовы сразу приехать и помочь.",
        "Дай мне выговориться. Я скажу, если понадобится совет.",
        "Вас задевает, когда на прямой вопрос отвечают намёками.",
    ),
    "Телец": _Sign(
        "в Тельце",
        "Вам трудно сказать «нет» тому, что долго было частью вашей жизни.",
        "Встречи по пятницам уже утомляют, но вы по-прежнему приходите. Ведь когда-то это был самый любимый вечер недели.",
        "Я хочу видеться с вами, только давайте теперь раз в месяц.",
        "Вы можете привезти любимый ужин и остаться рядом, пока человек ест.",
        "Посиди со мной немного. Можно даже помолчать.",
        "Вам обидно, когда человек всё время торопится, даже наедине с вами.",
    ),
    "Близнецы": _Sign(
        "в Близнецах",
        "Вам бывает трудно выбрать что-то одно и отказаться от остального.",
        "На субботу у вас три интересных приглашения. Вы соглашаетесь на все и в каждом месте уже через полчаса смотрите на часы.",
        "Мне хочется спокойно побыть с вами. Давайте выберем другой день?",
        "Вы умеете рассмешить близкого своей, понятной только вам двоим шуткой.",
        "Послушай меня немного. Мне проще разобраться, когда я говорю вслух.",
        "Вас ранит, когда на вашу увлечённую историю отвечают одним «ясно».",
    ),
    "Рак": _Sign(
        "в Раке",
        "Вы можете скучать по человеку и всё равно ждать, пока он напишет первым.",
        "Открываете чат, набираете сообщение и стираете. Хочется убедиться, что о встрече помните вы оба.",
        "Мне не хватает наших разговоров. Созвонимся сегодня?",
        "Вы помните, что успокаивало человека раньше, и стараетесь повторить именно это.",
        "Обними меня, пожалуйста. Сегодня был длинный день.",
        "Вам больно, когда близкий забывает о том, что вы решились доверить только ему.",
    ),
    "Лев": _Sign(
        "во Льве",
        "Вам бывает неловко попросить, чтобы вашу радость разделили.",
        "Вы отправляете близкому хорошую новость, получаете один смайлик и делаете вид, что этого хватило. Хотя так хотелось услышать его голос.",
        "Для меня это большая победа. Давай отметим её вместе?",
        "Вы любите хвалить близкого при других. Иногда с гордостью рассказываете о его успехах, о которых он сам бы промолчал.",
        "Скажи, что у меня получилось. Мне важно услышать это от тебя.",
        "Вам особенно обидно, когда близкий человек хвалит всех вокруг, а о вас молчит.",
    ),
    "Дева": _Sign(
        "в Деве",
        "Вы легко замечаете, кому нужна помощь, и поздно замечаете, что устали сами.",
        "Вас просят посмотреть одно письмо. Вы правите текст, проверяете ссылки и заодно переделываете таблицу. А на ужин снова остаётся десять минут.",
        "Я могу проверить текст. Ссылки и таблицу оставлю тебе, мне уже пора домой.",
        "Вы берёте на себя мелочь, которая выматывает близкого, и часто даже не говорите об этом.",
        "Помоги мне с одним делом из списка. Я покажу, с каким.",
        "Вы обижаетесь, когда вашу постоянную помощь начинают считать обязанностью.",
    ),
    "Весы": _Sign(
        "в Весах",
        "Вам бывает проще согласиться сразу, чем огорчить другого отказом.",
        "Все предлагают пойти в шумный бар. Вы говорите «мне всё равно», хотя весь день мечтали спокойно поговорить вдвоём.",
        "А я сегодня за тихое место. Давайте покажу одно?",
        "Вы стараетесь найти такой вариант, чтобы обоим было хорошо.",
        "Мне нужен твой взгляд. Давай подумаем об этом вместе?",
        "Вам больно, когда за вас решают даже то, о чём вы собирались договориться вместе.",
    ),
    "Скорпион": _Sign(
        "в Скорпионе",
        "Вы можете скрыть обиду так хорошо, что близкий решит, будто всё в порядке.",
        "В компании прозвучала шутка в ваш адрес. Вы смеётесь вместе со всеми, а по пути домой всё ещё слышите эту фразу.",
        "Мне было неприятно. Пожалуйста, давай больше так не шутить.",
        "Вы остаётесь рядом, даже когда близкий решается рассказать о том, чего стыдится.",
        "Расскажи мне честно, как всё было. Я хочу понять.",
        "Вас особенно ранит, когда о важном вы узнаёте от посторонних.",
    ),
    "Стрелец": _Sign(
        "в Стрельце",
        "Когда вам тесно в привычных планах, хочется отменить всё сразу.",
        "Каждые выходные расписаны заранее. И даже любимая поездка начинает тяготить, потому что ни одного утра нельзя решить на ходу, чем заняться.",
        "Давайте оставим воскресенье свободным. Я хочу решить утром.",
        "Вы умеете вытащить близкого на прогулку, когда ему уже надоело сидеть дома и волноваться.",
        "Выйдем ненадолго? Мне легче разговаривать на ходу.",
        "Вам обидно, когда над вашей мечтой смеются раньше, чем вы успели договорить.",
    ),
    "Козерог": _Sign(
        "в Козероге",
        "О том, что вам тяжело, близкие могут узнать последними.",
        "Вы говорите «всё под контролем». И правда всё успеваете. Только ради этого уже вторую неделю ложитесь далеко за полночь.",
        "Я не успеваю всё сразу. Что из этого можно перенести?",
        "Вы берёте одно важное дело на себя, и близкий знает, что о нём можно больше не беспокоиться.",
        "Скажи, с чем ты точно сможешь помочь на этой неделе.",
        "Вам трудно верить тёплым словам, когда человек раз за разом нарушает обещания.",
    ),
    "Водолей": _Sign(
        "в Водолее",
        "Вы можете отдалиться раньше, чем успеете объяснить, зачем вам пауза.",
        "После насыщенной недели даже дружеское «ты где?» звучит как ещё одно требование. Вы откладываете ответ, а человек успевает решить, что вы поссорились.",
        "Я сегодня хочу побыть в тишине. Давай завтра созвонимся?",
        "Вы умеете дать близкому время на себя и спокойно дождаться, пока он захочет поговорить.",
        "Дай мне час наедине с собой. Потом я приду поговорить.",
        "Вас задевает, когда от вас требуют отчёта за каждый час порознь.",
    ),
    "Рыбы": _Sign(
        "в Рыбах",
        "Вы легко чувствуете чужую боль и порой берёте её с собой домой.",
        "Разговор давно закончился. Друг пошёл спать, а вы всё ещё перебираете в голове, как ему помочь и какие слова стоило подобрать.",
        "Я рядом. Давай продолжим завтра, когда мы оба отдохнём.",
        "Вы можете найти песню, которая точнее любых советов передаёт то, что близкий сейчас чувствует.",
        "Побудь со мной, пока я пойму, что со мной происходит.",
        "Вам больно, когда в ответ на откровенность вы слышите «да ладно, пустяки».",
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

_HOUSE_CONTEXT = {
    1: "первое впечатление",
    2: "деньги и личные вещи",
    3: "разговоры и переписка",
    4: "дом и семья",
    5: "творчество и увлечения",
    6: "повседневные дела",
    7: "отношения в паре",
    8: "общие деньги и обязательства",
    9: "учёба и путешествия",
    10: "работа и репутация",
    11: "дружба и общие планы",
    12: "время наедине с собой",
}


def _sign(chart: ChartData, planet: PlanetPosition | None) -> _Sign | None:
    if not planet or planet.key in chart.input_quality.possible_signs:
        return None
    return _SIGNS.get(planet.sign)


def reading_digest(chart: ChartData, sections: list[ReportSection]) -> list[tuple[str, str, str]]:
    by_id = {section.id: section for section in sections}
    entries: dict[str, tuple[str, str]] = {}

    def add(key: str, topic: str, fallback: str = "") -> None:
        section = by_id.get(key)
        if not section:
            return
        text = plain_reading_text(strip_user_facing_blocked_notes(section.body_markdown))
        match = re.match(r"\*\*([^*<>\n\[\]#]{24,112}[.!])\*\*", text)
        insight = match[1] if match and len(match[1].split()) >= 5 else fallback
        if insight:
            entries[key] = (topic, insight)

    planets = {p.key: p for p in chart.planets}
    for key, section, title in (
        ("sun", "section-identity", "Что вас отличает"),
        ("moon", "section-emotions", "Что вас успокаивает"),
    ):
        point = planets.get(key)
        if not point:
            continue
        if key in chart.input_quality.possible_signs and section in by_id:
            entries[section] = (title, f"{point.label} — {sign_label(chart, point)}. Время рождения меняет ответ.")
        else:
            headline, _, example = planet_reading(chart, point).partition(". ")
            add(section, title, headline + "." if example else "")
    venus = _sign(chart, planets.get("venus"))
    love = by_id.get("section-love")
    if love and venus and venus.hurt in love.body_markdown:
        entries[love.id] = ("Что вас задевает", venus.hurt)
    else:
        add("section-love", "Что для вас любовь")
    connections = by_id.get("section-aspects")
    if connections and ("section-love" not in entries or not chart.destiny_matrix):
        for aspect in sorted(chart.aspects, key=lambda a: a.orb):
            pair = (aspect.point_a, aspect.point_b)
            if not all(key in planets for key in pair) or (chart.input_quality.moon_uncertainty and "moon" in pair):
                continue
            takeaway = aspect_takeaway(aspect)
            label = " и ".join(planets[key].label for key in pair)
            if takeaway and label in connections.body_markdown:
                entries["section-aspects"] = (label, takeaway + ".")
                break
    if (
        "sun" in planets
        and "sun" not in chart.input_quality.possible_signs
        and (not chart.destiny_matrix or "section-love" not in entries)
    ):
        add("section-summary", "Что даётся труднее")
    if chart.destiny_matrix:
        add("section-destiny-matrix", "Что ценят в вас")
        add("section-destiny-relationships", "В отношениях")
        add("section-destiny-money", "На работе")
        if not planets:
            add("section-destiny-comfort", "Как вы отдыхаете")
            add("section-destiny-energy", "Что отнимает силы")
    else:
        add("section-work-money", "На работе")
    return [(key, *entries[key]) for key in by_id if key in entries] if len(entries) >= 2 else []


def _summary(chart: ChartData, planets: dict[str, PlanetPosition]) -> str:
    sun = _sign(chart, planets.get("sun"))
    moon = _sign(chart, planets.get("moon"))
    if sun:
        paragraphs = [f"**{sun.pressure}**", sun.moment, f"**Как сказать об этом**\n«{sun.words}»"]
    elif moon:
        paragraphs = [
            f"**{moon.request}**",
            "Иногда такой простой просьбы хватает, чтобы близкий понял, как вас поддержать.",
        ]
    else:
        paragraphs = (
            ["Если в течение дня знак менялся, в разборе есть примеры для обоих вариантов."]
            if chart.input_quality.possible_signs
            else ["Выберите тему, которая сейчас вам ближе."]
        )
    if chart.input_quality.time_precision == TimePrecision.UNKNOWN:
        paragraphs.append("*Без точного времени карта составлена на местный полдень. Дома и Асцендент скрыты.*")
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
    story = planet_reading(chart, planet)
    lead, _, example = story.partition(". ")
    if not example:
        return f"**{placement}.** {story}".strip()
    paragraphs = [f"**{lead}.**", example]
    if planet.key == "venus" and sign:
        paragraphs.append(f"**Что задевает**\n{sign.hurt}")
    quality = chart.input_quality
    if (
        quality.time_precision == TimePrecision.EXACT
        and quality.houses_available
        and planet.house
        and planet.house in _HOUSE_CONTEXT
    ):
        context = _HOUSE_CONTEXT[planet.house]
        placement += f" · {context}"
    paragraphs.append(f"*{placement}*")
    return "\n\n".join(paragraphs)


def _relationships(chart: ChartData, planets: dict[str, PlanetPosition]) -> str:
    venus = _sign(chart, planets.get("venus"))
    moon = _sign(chart, planets.get("moon"))
    paragraphs = []
    placements = []
    if venus:
        paragraphs.append(f"**Как вы проявляете любовь**\n{venus.care}")
        placements.append(f"Венера {venus.where}")
    if moon:
        paragraphs.append(f"**Как попросить поддержки**\n«{moon.request}»")
        placements.append(f"Луна {moon.where}")
    if not placements:
        return "Время рождения меняет этот разбор. Примеры для каждого возможного знака есть в главах о любви и об эмоциях."
    paragraphs.append("*" + " · ".join(placements) + ".*")
    return "\n\n".join(paragraphs)


def _chapter(chart: ChartData, section_id: str, primary: PlanetPosition, planets: dict[str, PlanetPosition]) -> str:
    if section_id == "section-relationships":
        return _relationships(chart, planets)
    if section_id == "section-work-money" and primary.key != "saturn":
        return (
            "**Вы можете недооценивать работу, которая даётся вам легко.**\n\n"
            "Например, вы правите письмо за пять минут. А замечать такие ошибки учились несколько лет. "
            "Когда называете цену, вспомните и об этом опыте."
        )
    if section_id == "section-shadow-patterns" and primary.key in {"moon", "sun"}:
        return (
            "**Внимание к близким иногда мешает услышать их собственный выбор.**\n\n"
            "Вы уже придумали, как помочь. Попробуйте сначала спросить «хочешь, я предложу вариант или просто побуду рядом?»"
        )
    if section_id == "section-growth" and primary.key != "jupiter":
        return (
            "**Интерес к новому легче проверить на практике.**\n\n"
            "Прежде чем записываться на курс фотографии, проведите вечер с камерой. Захочется ли завтра продолжить?"
        )
    return _placement(chart, primary)


def _aspects_text(chart: ChartData) -> str:
    labels = {planet.key: planet.label for planet in chart.planets}
    aspects = sorted(chart.aspects, key=lambda item: item.orb)
    paragraphs = []
    for aspect in aspects[:3]:
        pair, name, _ = aspect_description(aspect, labels)
        caution = ""
        if chart.input_quality.moon_uncertainty and "moon" in {aspect.point_a, aspect.point_b}:
            caution = " При другом времени рождения эта связь может измениться."
        takeaway = aspect_takeaway(aspect)
        heading = f"**{pair} — {name}.**"
        if takeaway:
            heading += f" *{takeaway}.*"
        paragraphs.append(f"{heading}\n\n{aspect_reading(aspect)}{caution}".strip())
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
            f"{_FIRST_IMPRESSIONS[sign]}\n\n"
            "Что близкий друг подумал о вас в день знакомства? Спросите при случае.\n\n"
            f"*Асцендент {_SIGNS[sign].where}. В карте этот знак связывают с первым впечатлением.*"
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
                title="Как вы поступаете в разных ситуациях",
                body_markdown=_aspects_text(chart),
            )
        result.append(pairs)
    return result


def build_local_sections(chart: ChartData) -> list[ReportSection]:
    planets = {planet.key: planet for planet in chart.planets}
    sections = [
        ReportSection(
            id="section-summary",
            title="Что бывает трудно сказать вслух" if _sign(chart, planets.get("sun")) else "С чего начать",
            body_markdown=_summary(chart, planets),
            chart_refs=[key for key in ("sun", "moon") if _sign(chart, planets.get(key))][:1],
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
