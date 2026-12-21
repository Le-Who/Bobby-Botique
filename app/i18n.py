"""Internationalization module — string registry with content-based language detection.

Language detection:
    Uses transcript/message text content to detect language (Cyrillic → ru, else en).
    Does NOT use Telegram `language_code` — many Russian speakers use English Telegram.

Usage::

    from app.i18n import t, detect_language

    lang = detect_language(user_message_text)
    await message.reply_text(t("voice.processing", lang))
"""

import re

SUPPORTED_LANGS = ("ru", "en")
DEFAULT_LANG = "ru"


_CYRILLIC_RE = re.compile(r"[\u0400-\u04FF]")


def detect_language(text: str | None) -> str:
    """Detect language from text content using Cyrillic character density.

    Returns "ru" if ≥20% of alphabetic chars are Cyrillic, else "en".
    Defaults to "ru" if text is empty.

    ⚡ Perf: single-pass loop counts both cyrillic and alpha chars simultaneously,
    avoiding the two-pass approach (regex findall + generator sum) and the
    intermediate list allocation from findall.
    """
    if not text or len(text.strip()) < 3:
        return DEFAULT_LANG

    cyrillic_count = 0
    alpha_count = 0
    for ch in text[:500]:
        if ch.isalpha():
            alpha_count += 1
            if "\u0400" <= ch <= "\u04ff":
                cyrillic_count += 1

    if alpha_count == 0:
        return DEFAULT_LANG

    return "ru" if (cyrillic_count / alpha_count) >= 0.2 else "en"


_STRINGS: dict[str, dict[str, str]] = {
    "compat.title": {"ru": "Совместимость по знакам", "en": "Zodiac compatibility"},
    "compat.pick_first": {
        "ru": "💞 <b>Совместимость пары</b>\n\nВыберите знак первого партнёра, затем второго — я сразу покажу краткую совместимость. Для подробного разбора можно будет заполнить даты рождения: бот рассчитает данные, а нейросеть свяжет их в живую интерпретацию отношений.",
        "en": "💞 <b>Partner compatibility</b>\n\nChoose the first partner’s sign, then the second’s for an instant brief reading. For a detailed reading, you can then enter birth details: the bot calculates the facts and AI weaves them into a personal interpretation.",
    },
    "compat.pick_second": {
        "ru": "💞 Первый партнёр: <b>{first}</b>\n\nВыберите знак второго партнёра.",
        "en": "💞 First partner: <b>{first}</b>\n\nChoose the second partner’s sign.",
    },
    "compat.pick_back": {"ru": "← Изменить первый знак", "en": "← Change first sign"},
    "compat.pick_again": {"ru": "🔄 Другая пара", "en": "🔄 Another pair"},
    "compat.interpreting": {
        "ru": "⏳ Рассчитываю данные пары и готовлю подробную интерпретацию отношений…",
        "en": "⏳ Calculating the pair’s chart data and preparing a detailed relationship interpretation…",
    },
    "compat.dates_title": {"ru": "Совместимость по датам рождения", "en": "Birth date compatibility"},
    "compat.strength": {"ru": "Сильная сторона.", "en": "Strength."},
    "compat.tension": {"ru": "Зона внимания.", "en": "Watch for."},
    "compat.action": {"ru": "Что попробовать.", "en": "Try this."},
    "compat.sign_limit": {
        "ru": "Это краткий символический обзор по солнечным знакам. Даты рождения добавят личные акценты; процента совместимости здесь нет.",
        "en": "A brief symbolic reading of Sun signs. Birth dates add personal detail; this is not a compatibility percentage.",
    },
    "compat.date_limit": {
        "ru": "В этом разборе указаны только даты: возможные знаки перечислены через /. Для домов, асцендентов и подробных межпланетных аспектов добавьте время и место рождения в анкете пары. Это символический разбор, а не обещание событий.",
        "en": "This reading uses dates only: possible signs are separated by /. Add birth times and places in the pair form for houses, ascendants and detailed inter-chart aspects. This is a symbolic reading, not a prediction of events.",
    },
    "compat.boundary": {
        "ru": "Пограничная дата: Солнце может быть в соседних знаках. Для выбора одного знака нужны время и место рождения; общий вывод по Солнцу пока пропущен.",
        "en": "Boundary date: the Sun may be in adjacent signs. Birth time and place are needed to choose one; the overall Sun reading is omitted for now.",
    },
    "compat.corrected_signs": {
        "ru": "Солнечные знаки по датам отличаются от исходного запроса; в этом разборе использованы рассчитанные знаки.",
        "en": "The calculated Sun signs differ from the original query; this reading uses the calculated signs.",
    },
    "compat.gender.m": {"ru": "Мужчина", "en": "Man"},
    "compat.gender.f": {"ru": "Женщина", "en": "Woman"},
    "compat.gender.n": {"ru": "Партнёр", "en": "Partner"},
    "compat.partner": {"ru": "Партнёр {index}", "en": "Partner {index}"},
    "compat.sign.0": {"ru": "Овен", "en": "Aries"},
    "compat.sign.1": {"ru": "Телец", "en": "Taurus"},
    "compat.sign.2": {"ru": "Близнецы", "en": "Gemini"},
    "compat.sign.3": {"ru": "Рак", "en": "Cancer"},
    "compat.sign.4": {"ru": "Лев", "en": "Leo"},
    "compat.sign.5": {"ru": "Дева", "en": "Virgo"},
    "compat.sign.6": {"ru": "Весы", "en": "Libra"},
    "compat.sign.7": {"ru": "Скорпион", "en": "Scorpio"},
    "compat.sign.8": {"ru": "Стрелец", "en": "Sagittarius"},
    "compat.sign.9": {"ru": "Козерог", "en": "Capricorn"},
    "compat.sign.10": {"ru": "Водолей", "en": "Aquarius"},
    "compat.sign.11": {"ru": "Рыбы", "en": "Pisces"},
    "compat.need.0": {
        "ru": "Овну важны прямота и возможность действовать",
        "en": "Aries values directness and room to act",
    },
    "compat.need.1": {
        "ru": "Тельцу важны надёжность и спокойный ритм",
        "en": "Taurus values reliability and a steady rhythm",
    },
    "compat.need.2": {"ru": "Близнецам важны разговор и новизна", "en": "Gemini values conversation and novelty"},
    "compat.need.3": {
        "ru": "Раку важны забота и чувство безопасности",
        "en": "Cancer values care and emotional safety",
    },
    "compat.need.4": {"ru": "Льву важны тепло и признание", "en": "Leo values warmth and appreciation"},
    "compat.need.5": {"ru": "Деве важны ясность и забота в мелочах", "en": "Virgo values clarity and practical care"},
    "compat.need.6": {"ru": "Весам важны взаимность и диалог", "en": "Libra values reciprocity and dialogue"},
    "compat.need.7": {"ru": "Скорпиону важны глубина и доверие", "en": "Scorpio values depth and trust"},
    "compat.need.8": {
        "ru": "Стрельцу важны свобода и общие горизонты",
        "en": "Sagittarius values freedom and shared horizons",
    },
    "compat.need.9": {
        "ru": "Козерогу важны ответственность и общая цель",
        "en": "Capricorn values responsibility and shared goals",
    },
    "compat.need.10": {"ru": "Водолею важны свобода и дружба", "en": "Aquarius values freedom and friendship"},
    "compat.need.11": {"ru": "Рыбам важны эмпатия и бережность", "en": "Pisces values empathy and gentleness"},
    "compat.planet.sun": {"ru": "Солнце", "en": "Sun"},
    "compat.planet.moon": {"ru": "Луна", "en": "Moon"},
    "compat.planet.mercury": {"ru": "Меркурий", "en": "Mercury"},
    "compat.planet.venus": {"ru": "Венера", "en": "Venus"},
    "compat.planet.mars": {"ru": "Марс", "en": "Mars"},
    "compat.channel.moon": {"ru": "Эмоции.", "en": "Emotions."},
    "compat.channel.mercury": {"ru": "Общение.", "en": "Communication."},
    "compat.channel.venus": {"ru": "Близость.", "en": "Affection."},
    "compat.matrices": {"ru": "Матрицы и общий фокус.", "en": "Matrix archetypes."},
    "compat.matrix": {
        "ru": "Центры двух матриц: {centers}. Их можно использовать как темы для разговора о личных сильных сторонах; они не задают оценку отношений.",
        "en": "The two matrix centres are {centers}. These archetypes can frame a conversation about personal strengths; they do not rate the relationship.",
    },
    "compat.mode.0": {
        "ru": "Оба стремятся задавать направление: полезно по очереди брать инициативу.",
        "en": "Both tend to lead: take turns setting the direction.",
    },
    "compat.mode.1": {
        "ru": "Оба могут упорно держаться своей позиции: особенно важны гибкость и право на паузу.",
        "en": "Both may hold their ground: flexibility and the right to pause matter.",
    },
    "compat.mode.2": {
        "ru": "Оба легко меняют планы: договорённостям пригодятся сроки и конкретика.",
        "en": "Both adapt easily: agreements benefit from dates and specifics.",
    },
    "compat.elements.0_0.strength": {
        "ru": "Общий энтузиазм помогает быстро начинать новое и поддерживать инициативу друг друга.",
        "en": "Shared enthusiasm helps you start things and encourage each other.",
    },
    "compat.elements.0_0.tension": {
        "ru": "В споре легко соревноваться за лидерство и отвечать быстрее, чем вы успеваете услышать друг друга.",
        "en": "Disagreements can turn into a contest for the lead before either person feels heard.",
    },
    "compat.elements.0_0.action": {
        "ru": "Выберите общую задачу и разделите ответственность; сложные разговоры начинайте после паузы.",
        "en": "Choose a shared goal, divide responsibility, and pause before difficult conversations.",
    },
    "compat.elements.0_1.strength": {
        "ru": "Инициатива встречается с практичностью: один импульс можно превратить в устойчивый результат.",
        "en": "Initiative meets practicality: an idea can become a lasting result.",
    },
    "compat.elements.0_1.tension": {
        "ru": "Разный темп: желание действовать сразу может сталкиваться с потребностью сначала проверить условия.",
        "en": "Different pacing: acting now may clash with checking the details first.",
    },
    "compat.elements.0_1.action": {
        "ru": "Договоритесь о маленьком пробном шаге и моменте, когда вместе оцените результат.",
        "en": "Agree on a small trial and a time to assess it together.",
    },
    "compat.elements.0_2.strength": {
        "ru": "Идеи и энергия усиливают друг друга; общие занятия и разговоры поддерживают интерес.",
        "en": "Ideas and energy reinforce each other; activities and conversation sustain interest.",
    },
    "compat.elements.0_2.tension": {
        "ru": "Можно увлечься планами и спором, оставив бытовые договорённости и чувства без внимания.",
        "en": "Plans and debate may crowd out everyday commitments and feelings.",
    },
    "compat.elements.0_2.action": {
        "ru": "Переведите одну общую идею в конкретный план и отдельно обсудите, что каждому сейчас нужно.",
        "en": "Turn one shared idea into a concrete plan and discuss what each person needs now.",
    },
    "compat.elements.0_3.strength": {
        "ru": "Смелость и чувствительность могут дополнять друг друга: действовать легче, когда есть эмоциональная поддержка.",
        "en": "Courage and sensitivity can complement each other: emotional support makes action easier.",
    },
    "compat.elements.0_3.tension": {
        "ru": "Прямота может восприниматься как резкость, а потребность в бережности — как ограничение свободы.",
        "en": "Directness may feel harsh, while the need for gentleness may feel restrictive.",
    },
    "compat.elements.0_3.action": {
        "ru": "До решения назовите чувство и просьбу; уточните, нужна сейчас поддержка или конкретное действие.",
        "en": "Name the feeling and request first; ask whether support or action is needed.",
    },
    "compat.elements.1_1.strength": {
        "ru": "Общие привычки и надёжность помогают строить устойчивый быт и долгие планы.",
        "en": "Shared habits and reliability help build a stable home and lasting plans.",
    },
    "compat.elements.1_1.tension": {
        "ru": "Рутина и стремление всё контролировать могут вытеснить спонтанность и открытый разговор о чувствах.",
        "en": "Routine and control can leave little space for spontaneity or discussing feelings.",
    },
    "compat.elements.1_1.action": {
        "ru": "Сохраните понятные договорённости, но выделите время для нового совместного опыта без оценки результата.",
        "en": "Keep clear agreements and make time for a new shared experience without rating its result.",
    },
    "compat.elements.1_2.strength": {
        "ru": "Практическая опора дополняет свежий взгляд: идеи получают форму, а привычки — новые варианты.",
        "en": "Practical support complements fresh perspectives: ideas gain form and habits gain options.",
    },
    "compat.elements.1_2.tension": {
        "ru": "Потребность в определённости может расходиться с желанием оставлять несколько вариантов открытыми.",
        "en": "The need for certainty may clash with keeping several possibilities open.",
    },
    "compat.elements.1_2.action": {
        "ru": "Разделите обязательные договорённости и пространство для эксперимента, чтобы не проверять друг друга на прочность.",
        "en": "Separate firm commitments from room to experiment so neither person has to test the other.",
    },
    "compat.elements.1_3.strength": {
        "ru": "Забота и надёжность поддерживают чувство безопасности; внимание проявляется и в делах, и в эмоциональном отклике.",
        "en": "Care and reliability support safety through both practical help and emotional responsiveness.",
    },
    "compat.elements.1_3.tension": {
        "ru": "Практический совет может заменить сочувствие, а невысказанные ожидания — превратиться в обиду.",
        "en": "Practical advice may replace empathy, while unspoken expectations can become resentment.",
    },
    "compat.elements.1_3.action": {
        "ru": "Прямо уточняйте, какая забота нужна: выслушать, помочь с делом или просто побыть рядом.",
        "en": "Ask what kind of care is needed: listening, practical help, or simply being there.",
    },
    "compat.elements.2_2.strength": {
        "ru": "Дружба, любопытство и разговоры создают общий язык и оставляют место личной свободе.",
        "en": "Friendship, curiosity and conversation create a shared language with room for independence.",
    },
    "compat.elements.2_2.tension": {
        "ru": "Чувства можно слишком долго обсуждать вместо того, чтобы проживать; обещаниям иногда не хватает действий.",
        "en": "Feelings can be discussed instead of experienced, and promises may lack follow-through.",
    },
    "compat.elements.2_2.action": {
        "ru": "После разговора выберите одно действие заботы и проверьте, как оно воспринимается партнёром.",
        "en": "After talking, choose one caring action and check how your partner receives it.",
    },
    "compat.elements.2_3.strength": {
        "ru": "Разные способы смотреть на ситуацию расширяют диалог: чувства получают слова, а идеи — эмоциональную глубину.",
        "en": "Different perspectives broaden the dialogue: feelings gain words and ideas gain emotional depth.",
    },
    "compat.elements.2_3.tension": {
        "ru": "Потребность в глубоком доверии может сталкиваться с потребностью в свободе. Дистанция не всегда означает холодность, а близость — контроль.",
        "en": "Deep trust and independence may pull in different directions. Distance need not mean coldness, and closeness need not mean control.",
    },
    "compat.elements.2_3.action": {
        "ru": "Обсудите границы личного пространства и конкретные знаки внимания, которые помогают обоим чувствовать связь.",
        "en": "Discuss personal space and concrete signs of care that help both of you feel connected.",
    },
    "compat.elements.3_3.strength": {
        "ru": "Эмоциональный отклик и эмпатия помогают чувствовать настроение друг друга и создавать близость.",
        "en": "Emotional responsiveness and empathy help you notice each other's moods and build closeness.",
    },
    "compat.elements.3_3.tension": {
        "ru": "Легко подхватить тревогу друг друга или ждать, что партнёр догадается о просьбе без слов.",
        "en": "It can be easy to absorb each other's anxiety or expect a request to be understood without words.",
    },
    "compat.elements.3_3.action": {
        "ru": "Отделяйте чувство от предположения и формулируйте просьбу прямо, оставляя время на самостоятельное восстановление.",
        "en": "Separate feelings from assumptions, state requests clearly, and allow time to recharge individually.",
    },
    "compat.dates_button": {"ru": "💞 Подробнее о паре", "en": "💞 More about this pair"},
    "compat.form_button": {"ru": "📝 Заполнить данные пары", "en": "📝 Enter partner details"},
    "compat.form_intro": {
        "ru": "💞 <b>Подробная совместимость пары</b>\n{pair}\n\nУкажите даты рождения обоих партнёров. Бот рассчитает положения планет, а нейросеть свяжет их в живой разбор притяжения, общения и отношений. Если знаете время и город рождения, добавьте их — в разбор войдут асценденты, дома и взаимодействие двух карт.\n\nВремя рождения можно пропустить для каждого партнёра отдельно. Разбор опирается на рассчитанные данные и учитывает их точность.",
        "en": "💞 <b>Detailed compatibility</b>\n{pair}\n\nEnter both partners' birth dates. The bot calculates planetary positions and AI weaves them into a personal reading of attraction, communication and relationships. Add birth times and cities if known to include ascendants, houses and interactions between the charts.\n\nYou can skip birth time separately for each partner. The reading follows the calculated facts and their accuracy limits.",
    },
    "compat.form.title": {"ru": "Совместимость пары", "en": "Partner compatibility"},
    "compat.form.intro": {
        "ru": "Две даты — начало разбора. Время и город добавят подробности, если они известны.",
        "en": "Start with two birth dates. Add times and cities for more detail if known.",
    },
    "compat.form.first": {"ru": "Первый партнёр", "en": "First partner"},
    "compat.form.second": {"ru": "Второй партнёр", "en": "Second partner"},
    "compat.form.date": {"ru": "Дата рождения", "en": "Birth date"},
    "compat.form.day": {"ru": "День", "en": "Day"},
    "compat.form.month": {"ru": "Месяц", "en": "Month"},
    "compat.form.year": {"ru": "Год", "en": "Year"},
    "compat.form.time": {"ru": "Время рождения", "en": "Birth time"},
    "compat.form.exact": {"ru": "Точное", "en": "Exact"},
    "compat.form.approximate": {"ru": "Примерное", "en": "Approximate"},
    "compat.form.range": {"ru": "Диапазон", "en": "Range"},
    "compat.form.unknown": {"ru": "Не знаю", "en": "Unknown"},
    "compat.form.time_start": {"ru": "С", "en": "From"},
    "compat.form.time_end": {"ru": "До", "en": "To"},
    "compat.form.place": {"ru": "Место рождения", "en": "Birthplace"},
    "compat.form.place_unknown": {"ru": "Пропустить место рождения", "en": "Skip birthplace"},
    "compat.form.country": {"ru": "Страна", "en": "Country"},
    "compat.form.city": {"ru": "Город", "en": "City"},
    "compat.form.city_hint": {
        "ru": "Начните вводить название и выберите город из списка. Если нужного города нет, выберите ближайший крупный.",
        "en": "Type a name and select a city from the list. If missing, choose the nearest large city.",
    },
    "compat.form.next": {"ru": "Далее", "en": "Next"},
    "compat.form.back": {"ru": "Назад", "en": "Back"},
    "compat.form.review": {"ru": "Проверьте данные пары", "en": "Review partner details"},
    "compat.form.submit": {"ru": "💞 Рассчитать совместимость", "en": "💞 Calculate compatibility"},
    "compat.form.cancel": {"ru": "Закрыть", "en": "Close"},
    "compat.form.date_error": {
        "ru": "Выберите существующую дату рождения с 1900 года до сегодняшнего дня.",
        "en": "Select a valid birth date from 1900 through today.",
    },
    "compat.form.time_error": {
        "ru": "Укажите время или выберите «Не знаю». Диапазон должен заканчиваться позже начала в тот же день.",
        "en": "Enter a time or choose Unknown. A range must end after it starts on the same day.",
    },
    "compat.form.local_time_error": {
        "ru": "Выбранное местное время не существовало или повторялось из-за перевода часов. Укажите другое время либо выберите «Не знаю»; при необходимости исправьте дату.",
        "en": "The selected local time did not exist or occurred twice during a clock change. Enter another time or choose Unknown; adjust the date if needed.",
    },
    "compat.form.place_error": {
        "ru": "Выберите страну и город из списка. При неизвестном времени место можно пропустить.",
        "en": "Select a country and city from the list. With unknown time, you may skip birthplace.",
    },
    "compat.form.country_error": {"ru": "Выберите страну из списка.", "en": "Select a country from the list."},
    "compat.form.form_error": {
        "ru": "Не удалось отправить анкету. Данные сохранены в форме — попробуйте ещё раз.",
        "en": "Could not submit the form. Your entries remain here; try again.",
    },
    "compat.form.auth_error": {
        "ru": "Откройте анкету кнопкой в личном чате с ботом.",
        "en": "Open this form using the button in your private bot chat.",
    },
    "compat.form.accepted": {"ru": "Готовим разбор пары", "en": "Preparing your compatibility reading"},
    "compat.form.accepted_note": {
        "ru": "Результат придёт в личный чат с ботом. Можете закрыть это окно.",
        "en": "The result will arrive in your private bot chat. You can close this window.",
    },
    "compat.form.step": {"ru": "Шаг {current} из {total}", "en": "Step {current} of {total}"},
    "compat.form.no_results": {"ru": "Не найдено. Уточните название.", "en": "No matches. Try a more specific name."},
    "compat.detailed_title": {"ru": "Подробная совместимость пары", "en": "Detailed partner compatibility"},
    "compat.ascendant": {"ru": "Асцендент", "en": "Ascendant"},
    "compat.angle.mc": {"ru": "MC", "en": "MC"},
    "compat.planet.jupiter": {"ru": "Юпитер", "en": "Jupiter"},
    "compat.planet.saturn": {"ru": "Сатурн", "en": "Saturn"},
    "compat.planet.uranus": {"ru": "Уран", "en": "Uranus"},
    "compat.planet.neptune": {"ru": "Нептун", "en": "Neptune"},
    "compat.planet.pluto": {"ru": "Плутон", "en": "Pluto"},
    "compat.time_unknown": {
        "ru": "{partner}: время не указано — его дома и асцендент не рассчитаны.",
        "en": "{partner}: birth time was omitted; this partner's houses and ascendant are unavailable.",
    },
    "compat.place_missing": {
        "ru": "{partner}: место не указано — возможные знаки учитывают разные часовые пояса.",
        "en": "{partner}: birthplace was omitted; possible signs include different time zones.",
    },
    "compat.time_approximate": {
        "ru": "{partner}: время примерное или задано диапазоном; дома, углы и аспекты приблизительны.",
        "en": "{partner}: the time is approximate or a range; houses, angles and aspects are approximate.",
    },
    "compat.time_range": {
        "ru": "{partner}: использована середина указанного диапазона времени; дома, углы и аспекты приблизительны.",
        "en": "{partner}: the midpoint of the time range is used; houses, angles and aspects are approximate.",
    },
    "compat.houses_equal": {
        "ru": "Дома рассчитаны в системе равных домов от асцендента.",
        "en": "Houses use the equal-house system from the ascendant.",
    },
    "compat.stable_only": {
        "ru": "При неизвестном времени показаны только аспекты и попадания в дома, сохраняющиеся в проверенном интервале; возможные знаки разделены /.",
        "en": "With unknown time, only aspects and house placements stable throughout the checked interval are shown; possible signs are separated by /.",
    },
    "compat.symbolic": {
        "ru": "Это символический разбор отношений, а не процент совместимости или обещание событий.",
        "en": "A symbolic relationship reading, not a compatibility percentage or a prediction of events.",
    },
    "compat.aspects": {"ru": "Основные аспекты между картами", "en": "Main aspects between the charts"},
    "compat.no_aspects": {
        "ru": "В доступных данных нет устойчивых аспектов в принятых пределах орбиса.",
        "en": "No stable aspects fall within the adopted orb limits in the available data.",
    },
    "compat.aspect.conjunction": {"ru": "соединение", "en": "conjunction"},
    "compat.aspect.sextile": {"ru": "секстиль", "en": "sextile"},
    "compat.aspect.square": {"ru": "квадрат", "en": "square"},
    "compat.aspect.trine": {"ru": "тригон", "en": "trine"},
    "compat.aspect.opposition": {"ru": "оппозиция", "en": "opposition"},
    "compat.aspect_meaning.conjunction": {
        "ru": "Общая тема может ощущаться особенно заметно: полезно обсудить ожидания друг от друга.",
        "en": "This shared theme may feel prominent; discuss what each partner expects.",
    },
    "compat.aspect_meaning.sextile": {
        "ru": "Символическая возможность для сотрудничества: поддерживайте её конкретными действиями.",
        "en": "A symbolic opportunity for cooperation; support it with practical action.",
    },
    "compat.aspect_meaning.square": {
        "ru": "Повод обсудить разные привычки и договориться, как обходиться с разногласиями.",
        "en": "Discuss different habits and agree on ways to handle disagreements.",
    },
    "compat.aspect_meaning.trine": {
        "ru": "Символическая точка взаимной поддержки: замечайте, что уже помогает вам быть вместе.",
        "en": "A symbolic point of mutual support; notice what already helps you connect.",
    },
    "compat.aspect_meaning.opposition": {
        "ru": "Разные потребности могут дополнять друг друга; оставляйте место обеим позициям.",
        "en": "Different needs may complement each other; make room for both perspectives.",
    },
    "compat.overlays": {
        "ru": "Планеты партнёра в домах другой карты",
        "en": "Partner planets in the other chart's houses",
    },
    "compat.overlay_line": {
        "ru": "{planet} партнёра {source} → дом {house} партнёра {target}",
        "en": "Partner {source}'s {planet} → partner {target}'s house {house}",
    },
    "compat.background_failed": {
        "ru": "Не удалось подготовить совместимость. Откройте анкету пары и попробуйте ещё раз.",
        "en": "Could not prepare the compatibility reading. Reopen the pair form and try again.",
    },
    "compat.tarot_button": {"ru": "🔮 Таро для пары", "en": "🔮 Tarot for this pair"},
    "compat.inline_description": {
        "ru": "Краткий разбор · даты рождения и таро в личном чате",
        "en": "Brief reading · birth dates and tarot in private chat",
    },
    "compat.guide_title": {"ru": "💞 Укажите два знака зодиака", "en": "💞 Enter two zodiac signs"},
    "compat.guide": {
        "ru": "Например: <code>совместимость мужчина скорпион женщина водолей</code> или <code>совм скорпион водолей</code>.\n\nПол можно не указывать. Кнопка «Подробнее о паре» под готовым разбором откроет личный чат для заполнения данных рождения.",
        "en": "Example: <code>compatibility man scorpio woman aquarius</code> or <code>compat scorpio aquarius</code>.\n\nGender is optional. The More about this pair button below the reading opens private chat to enter birth details.",
    },
    "compat.private_only": {
        "ru": "Для дат рождения и таро откройте эту ссылку в личном чате с ботом.",
        "en": "Open this link in the bot's private chat to use birth dates or tarot.",
    },
    "compat.invalid_link": {
        "ru": "Ссылка совместимости некорректна. Отправьте новый инлайн-запрос с двумя знаками.",
        "en": "Invalid compatibility link. Send a new inline query with two signs.",
    },
    "compat.first_date": {
        "ru": "📅 <b>Совместимость по датам рождения</b>\n{pair}\n\nШаг 1 из 2. Введите дату рождения первого партнёра ({partner}) в формате <code>ДД.ММ.ГГГГ</code> или <code>YYYY-MM-DD</code>.\n\nЗдесь можно получить краткий разбор по двум датам. /cancel — отменить; новая команда также завершит ввод.",
        "en": "📅 <b>Birth date compatibility</b>\n{pair}\n\nStep 1 of 2. Enter the first partner's birth date ({partner}) as <code>DD.MM.YYYY</code> or <code>YYYY-MM-DD</code>.\n\nThis chat flow provides a brief reading from two dates. /cancel cancels; another command also ends the input flow.",
    },
    "compat.second_date": {
        "ru": "Шаг 2 из 2. Теперь дата рождения второго партнёра ({partner}), в том же формате. /cancel — отменить.",
        "en": "Step 2 of 2. Enter the second partner's birth date ({partner}) in the same format. /cancel cancels.",
    },
    "compat.bad_date": {
        "ru": "Дата не распознана. Нужна существующая дата с 1900 года до сегодняшнего дня, например <code>09.11.1997</code>. Попробуйте ещё раз; /cancel — отменить.",
        "en": "Date not recognized. Use a valid date from 1900 through today, for example <code>09.11.1997</code>. Try again; /cancel cancels.",
    },
    "compat.cancelled": {"ru": "Ввод дат отменён.", "en": "Birth date input cancelled."},
    "compat.edited_restart": {
        "ru": "Это сообщение относится к завершённому вводу дат. Для исправленного разбора откройте кнопку «Подробнее о паре» и заполните данные заново.",
        "en": "This message belongs to an ended date flow. Open More about this pair and enter the details again for a revised reading.",
    },
    "compat.expired": {
        "ru": "Ввод дат завершён по времени. Откройте кнопку «Подробнее о паре» ещё раз.",
        "en": "Birth date input timed out. Open More about this pair again.",
    },
    "compat.orphan_date": {
        "ru": "Сейчас форма ввода даты не открыта. Для совместимости нажмите «Подробнее о паре» под инлайн-разбором; для натальной карты или матрицы судьбы отправьте /natal. Затем заполните дату в открывшейся форме.",
        "en": "No date input form is open. For compatibility, use More about this pair below the inline reading; for a natal chart or destiny matrix, send /natal. Then enter the date in the opened form.",
    },
    "compat.tarot_expired": {
        "ru": "Контекст этого разбора для Таро больше не доступен. Кнопка действует 30 минут и может устареть после перезапуска бота. Подготовьте разбор совместимости заново и нажмите кнопку Таро под новым результатом.",
        "en": "This reading's tarot context is no longer available. The button lasts 30 minutes and can expire after the bot restarts. Prepare a new compatibility reading and use its tarot button.",
    },
    "compat.failed": {
        "ru": "Не удалось подготовить разбор. Откройте кнопку «Подробнее о паре» и попробуйте ещё раз.",
        "en": "Could not prepare the reading. Open More about this pair and try again.",
    },
    "compat.access_required": {
        "ru": "Для этого разбора нужен доступ к боту. Ввод дат завершён; после восстановления доступа откройте ссылку ещё раз.",
        "en": "Bot access is required for this reading. Date input has ended; open the link again once access is restored.",
    },
    "compat.draw_button": {"ru": "🔮 Сделать расклад на совместимость", "en": "🔮 Read tarot for this pair"},
    "compat.tarot_welcome": {
        "ru": "🔮 **Таро для пары**\n\nКонтекст совместимости сохранён. Нажмите **Сделать расклад на совместимость** или задайте свой вопрос об этих отношениях.\nЯ вытяну карты после вашего сообщения.",
        "en": "🔮 **Tarot for this pair**\n\nThe compatibility context is ready. Press **Read tarot for this pair** or ask your own relationship question.\nI will draw the cards after your message.",
    },
    "compat.tarot_question": {
        "ru": "Сделай расклад таро об отношениях пары: {pair}. Что помогает сближению, где возникает напряжение и какой следующий шаг стоит обсудить?",
        "en": "Read tarot for this pair: {pair}. What supports closeness, where does tension arise, and what next step is worth discussing?",
    },
    "compat.tarot_from_dates": {
        "ru": "Сделай расклад таро для этой пары: ресурс отношений, напряжение и следующий шаг. Учитывай эти символические ориентиры, не приписывая им гарантированных событий:",
        "en": "Read tarot for this pair: strengths, tensions and the next step. Use these symbolic reference points without treating them as guaranteed events:",
    },
    "miniapp.voice.aoede": {"ru": "Нейтральный и естественный", "en": "Neutral and natural"},
    "miniapp.voice.kore": {"ru": "Более энергичный и уверенный", "en": "More energetic and confident"},
    "miniapp.voice.leda": {"ru": "Лёгкий и молодой", "en": "Light and youthful"},
    "miniapp.voice.zephyr": {"ru": "Чёткий и бодрый", "en": "Clear and brisk"},
    "miniapp.voice.charon": {"ru": "Сдержанный и профессиональный", "en": "Restrained and professional"},
    "miniapp.voice.orus": {"ru": "Более глубокий и авторитетный", "en": "Deeper and authoritative"},
    "miniapp.voice.puck": {"ru": "Бодрый", "en": "Upbeat"},
    "miniapp.preset.off_label": {"ru": "Быстрый", "en": "Fast"},
    "miniapp.preset.off_hint": {
        "ru": "Минимальная задержка, короткие ответы.",
        "en": "Minimal latency, short answers.",
    },
    "miniapp.preset.low_label": {"ru": "Сбалансированный", "en": "Balanced"},
    "miniapp.preset.low_hint": {
        "ru": "Лучший режим по умолчанию для live-диалога.",
        "en": "Best default mode for live dialogue.",
    },
    "miniapp.preset.medium_label": {"ru": "Умный", "en": "Smart"},
    "miniapp.preset.medium_hint": {
        "ru": "Больше размышления, но выше задержка.",
        "en": "More thinking, but higher latency.",
    },
    "miniapp.conn.standard_label": {"ru": "Стандартный Live", "en": "Standard Live"},
    "miniapp.conn.standard_summary": {
        "ru": "без проверки актуальной информации в интернете (просто поболтать)",
        "en": "without internet fact-checking (just for chatting)",
    },
    "miniapp.conn.vertex_label": {
        "ru": "Vertex Live · с доступом в интернет",
        "en": "Vertex Live · with internet access",
    },
    "miniapp.conn.vertex_summary": {
        "ru": "с поиском актуальной информации в интернете (проверка фактов, актуальные новости)",
        "en": "with live internet search (fact-checking, breaking news)",
    },
    "miniapp.voice_tag.conversational": {"ru": "Разговорный", "en": "Conversational"},
    "miniapp.voice_tag.calm": {"ru": "Спокойный", "en": "Calm"},
    "miniapp.voice_tag.deep": {"ru": "Глубокий", "en": "Deep"},
    "miniapp.voice_tag.friendly": {"ru": "Дружелюбный", "en": "Friendly"},
    "miniapp.voice_tag.professional": {"ru": "Профессиональный", "en": "Professional"},
    "miniapp.voice_tag.energetic": {"ru": "Энергичный", "en": "Energetic"},
    "miniapp.voice_tag.soft": {"ru": "Мягкий", "en": "Soft"},
    "miniapp.voice_tag.natural_breezy": {"ru": "Естественный/Легкий", "en": "Natural/Breezy"},
    "miniapp.voice_tag.confident_energetic": {"ru": "Уверенный/Энергичный", "en": "Confident/Energetic"},
    "miniapp.voice_tag.upbeat_male": {"ru": "Оживленный мужской", "en": "Upbeat Male"},
    "miniapp.voice_tag.light_youthful": {"ru": "Светлый/Молодой", "en": "Light/Youthful"},
    "miniapp.voice_tag.deep_authoritative": {"ru": "Глубокий/Авторитетный", "en": "Deep/Authoritative"},
    "miniapp.voice_tag.clear_cheerful": {"ru": "Чёткий/Бодрый", "en": "Clear/Cheerful"},
    "miniapp.voice_tag.informative": {"ru": "Информативный", "en": "Informative"},
    "inline.tone_formal": {"ru": "🧑‍💼 Формальный ответ", "en": "🧑‍💼 Formal reply"},
    "inline.tone_friendly": {"ru": "😊 Дружеский ответ", "en": "😊 Friendly reply"},
    "inline.tone_sarcastic": {"ru": "😏 Саркастичный ответ", "en": "😏 Sarcastic reply"},
    "inline.tone_hint_formal": {
        "ru": "Отвечай строго, профессионально и по делу. Только факты, без юмора.",
        "en": "Reply strictly, professionally and to the point. Facts only, no humor.",
    },
    "inline.tone_hint_friendly": {
        "ru": "Отвечай тепло, понятно и неформально, как близкий друг. Допускай эмодзи.",
        "en": "Reply warmly, clearly and informally, like a close friend. Emojis OK.",
    },
    "inline.tone_hint_sarcastic": {
        "ru": "Отвечай с приятной иронией и лёгким сарказмом, оставаясь при этом полезным.",
        "en": "Reply with pleasant irony and light sarcasm while remaining helpful.",
    },
    "inline.loading": {"ru": "⏳ Генерация…", "en": "⏳ Generating…"},
    "inline.search_progress": {
        "ru": "🔎 <b>{bot_name}</b> ищет в интернете…",
        "en": "🔎 <b>{bot_name}</b> is searching the web…",
    },
    "inline.generate_progress": {
        "ru": "🧠 <b>{bot_name}</b> собрал информацию, теперь генерирует ответ…",
        "en": "🧠 <b>{bot_name}</b> gathered info, now generating answer…",
    },
    "inline.delayed": {
        "ru": "⏳ <b>{bot_name}</b> задерживается…",
        "en": "⏳ <b>{bot_name}</b> is taking longer than usual…",
    },
    "inline.hint_title": {"ru": "💬 Введите запрос после @бота…", "en": "💬 Type a query after @bot…"},
    "inline.hint_desc": {"ru": "Например: какая погода в Москве?", "en": "Example: what's the weather in London?"},
    "inline.empty_query": {
        "ru": "💬 Чтобы использовать <b>{bot_name}</b>, введите запрос после @бота.",
        "en": "💬 To use <b>{bot_name}</b>, type a query after @bot.",
    },
    "inline.img_auto": {"ru": "✨ Автовыбор", "en": "✨ Auto select"},
    "inline.img_auto_caption": {"ru": "Автовыбор · {mode}", "en": "Auto select · {mode}"},
    "inline.img_turbo": {"ru": "⚡ Быстрый эскиз", "en": "⚡ Quick sketch"},
    "inline.img_turbo_description": {
        "ru": "Для первой версии картинки по идее.",
        "en": "See a first version of your idea.",
    },
    "inline.img_smart": {"ru": "🧠 Детальная сцена", "en": "🧠 Detailed scene"},
    "inline.img_smart_description": {
        "ru": "Когда важны несколько объектов, композиция и детали.",
        "en": "For several subjects, composition, and fine details.",
    },
    "inline.img_art": {"ru": "🎨 Иллюстрация", "en": "🎨 Illustration"},
    "inline.img_art_description": {
        "ru": "Сцена или персонаж в рисованном стиле.",
        "en": "Give a scene or character an illustrated look.",
    },
    "inline.img_meme": {"ru": "🅰️ Мем с текстом", "en": "🅰️ Meme with text"},
    "inline.img_meme_description": {
        "ru": "Картинка для шутки или реакции с вашей надписью.",
        "en": "Make a joke or reaction image with your caption.",
    },
    "inline.img_edit": {"ru": "🪄 Правка словами", "en": "🪄 Edit with words"},
    "inline.img_edit_description": {
        "ru": "Новый вариант изображения только по вашему тексту.",
        "en": "Generate a fresh version from your text alone.",
    },
    "inline.img_edit_hint": {"ru": "✏️ Распознан запрос на правку", "en": "✏️ Edit request detected"},
    "inline.img_meme_hint": {
        "ru": "🅰️ Обнаружен текст в кавычках",
        "en": "🅰️ Quoted text detected",
    },
    "inline.img_caption": {"ru": "🎨 <b>Запрос:</b> {prompt}", "en": "🎨 <b>Prompt:</b> {prompt}"},
    "inline.img_generation_error": {
        "ru": "❌ <b>Не удалось сгенерировать изображение.</b>\n<code>{error}</code>\n\nПопробуйте другой запрос или модель.",
        "en": "❌ <b>Image generation failed.</b>\n<code>{error}</code>\n\nTry a different prompt or model.",
    },
    "inline.img_request_rejected": {
        "ru": "❌ Pollinations отклонил запрос (HTTP 400). Попробуйте изменить описание или выберите другой режим изображения.",
        "en": "❌ Pollinations rejected the request (HTTP 400). Revise the description or choose another image mode.",
    },
    "inline.img_safety_blocked": {
        "ru": "❌ Провайдер отклонил запрос по правилам безопасности. Измените описание изображения.",
        "en": "❌ The provider rejected this request under its safety policy. Revise the image description.",
    },
    "inline.img_quota_exhausted": {
        "ru": "⏳ Достигнут лимит генерации Pollinations. Попробуйте позже.",
        "en": "⏳ The Pollinations generation limit has been reached. Try again later.",
    },
    "inline.img_quota_unavailable": {
        "ru": "⏳ Генерация Pollinations временно недоступна. Попробуйте позже.",
        "en": "⏳ Pollinations generation is temporarily unavailable. Try again later.",
    },
    "inline.board_init": {
        "ru": "📋 <b>{topic}</b>\n━━━━━━━━━━━━━━━━━━━━━\n<i>Отвечайте (reply) на это сообщение, чтобы добавить свои идеи.</i>\n\nПока ничего не предложено.",
        "en": "📋 <b>{topic}</b>\n━━━━━━━━━━━━━━━━━━━━━\n<i>Reply to this message to add your ideas.</i>\n\nNothing proposed yet.",
    },
    "inline.board_activated": {"ru": "📋 Доска активирована", "en": "📋 Board activated"},
    "inline.board_topic": {"ru": "📋 Создать доску: {topic}", "en": "📋 Create board: {topic}"},
    "inline.board_desc": {
        "ru": "Участники смогут добавлять идеи через reply",
        "en": "Participants can add ideas via reply",
    },
    "inline.croc_custom": {"ru": "🐊 Крокодил: своё слово", "en": "🐊 Crocodile: custom word"},
    "inline.croc_custom_desc": {
        "ru": "Задаёшь своё слово — второй игрок будет отгадывать",
        "en": "You set the word — another player will guess",
    },
    "inline.croc_category": {"ru": "🐊 Крокодил: {cat}", "en": "🐊 Crocodile: {cat}"},
    "inline.croc_cat_desc": {
        "ru": "Бот загадает слово из категории — второй игрок отгадывает",
        "en": "Bot picks a word from the category — another player guesses",
    },
    "inline.croc_init": {
        "ru": "🐊 <b>Крокодил</b>\n<i>Игра загружается…</i>",
        "en": "🐊 <b>Crocodile</b>\n<i>Game loading…</i>",
    },
    "inline.croc_loading": {"ru": "⏳ Загрузка...", "en": "⏳ Loading..."},
    "inline.horoscope_init": {
        "ru": "✨ <b>Гороскоп: {arg}</b>\n<i>Звёзды сходятся…</i>",
        "en": "✨ <b>Horoscope: {arg}</b>\n<i>The stars are aligning…</i>",
    },
    "inline.horoscope_btn": {"ru": "⏳ Анализ...", "en": "⏳ Analyzing..."},
    "inline.horoscope_desc": {"ru": "Астрономически точный прогноз", "en": "Astronomically accurate forecast"},
    "inline.tarot_init": {
        "ru": "🔮 <b>Таро</b>\n<i>Тасуем колоду…</i>",
        "en": "🔮 <b>Tarot</b>\n<i>Shuffling the deck…</i>",
    },
    "inline.tarot_btn": {"ru": "⏳ Тасуем...", "en": "⏳ Shuffling..."},
    "inline.tarot_desc": {"ru": "Расклад на 3 карты", "en": "3-card spread"},
    "inline.tarot_classic_title": {"ru": "🔮 Прошлое / Настоящее / Будущее", "en": "🔮 Past / Present / Future"},
    "inline.tarot_daily_title": {"ru": "🎴 Карта дня", "en": "🎴 Card of the Day"},
    "inline.tarot_daily_desc": {
        "ru": "Одна карта — совет и энергия на сегодня",
        "en": "One card — advice and energy for today",
    },
    "inline.tarot_daily_init": {
        "ru": "🎴 <b>Карта дня</b>\n<i>Достаём вашу карту…</i>",
        "en": "🎴 <b>Card of the Day</b>\n<i>Drawing your card…</i>",
    },
    "inline.tarot_yesno_title": {"ru": "🔮 Да или Нет", "en": "🔮 Yes or No"},
    "inline.tarot_yesno_desc": {"ru": "Одна карта отвечает на ваш вопрос", "en": "One card answers your question"},
    "inline.tarot_yesno_init": {
        "ru": "🔮 <b>Да или Нет</b>\n<i>Карта решает…</i>",
        "en": "🔮 <b>Yes or No</b>\n<i>The card decides…</i>",
    },
    "inline.tarot_love_title": {"ru": "💞 Отношения", "en": "💞 Relationship"},
    "inline.tarot_love_desc": {
        "ru": "5 карт: ты, партнёр, связь, препятствие, итог",
        "en": "5 cards: you, partner, bond, obstacle, outcome",
    },
    "inline.tarot_love_init": {
        "ru": "💞 <b>Расклад на отношения</b>\n<i>Раскладываем 5 карт…</i>",
        "en": "💞 <b>Relationship Spread</b>\n<i>Laying out 5 cards…</i>",
    },
    "inline.tarot_celtic_title": {"ru": "🌙 Кельтский крест", "en": "🌙 Celtic Cross"},
    "inline.tarot_celtic_desc": {"ru": "6 карт: глубокий анализ ситуации", "en": "6 cards: deep situation analysis"},
    "inline.tarot_celtic_init": {
        "ru": "🌙 <b>Кельтский крест</b>\n<i>Раскладываем 6 карт…</i>",
        "en": "🌙 <b>Celtic Cross</b>\n<i>Laying out 6 cards…</i>",
    },
    "inline.tarot_fortune_title": {"ru": "⚡ Мгновенное предсказание", "en": "⚡ Instant Fortune"},
    "inline.tarot_fortune_desc": {
        "ru": "Одна фраза от карт — без ожидания",
        "en": "One fortune phrase — instant, no waiting",
    },
    "inline.timeout_error": {
        "ru": "⏰ Модель не успела ответить вовремя. Нажмите «Повторить» ниже.",
        "en": "⏰ Model didn't respond in time. Press «Retry» below.",
    },
    "inline.generation_error": {"ru": "❌ Не удалось получить ответ.", "en": "❌ Failed to get a response."},
    "inline.fallback_error": {"ru": "Ошибка генерации ответа.", "en": "Response generation error."},
    "inline.retry_expired": {
        "ru": "⌛ Ссылка на повтор устарела. Введите запрос заново.",
        "en": "⌛ Retry link has expired. Please send the query again.",
    },
    "inline.btn_continue": {
        "ru": "💬 Обсудить в ЛС",
        "en": "💬 Discuss in DM",
    },
    "inline.btn_ask_more": {
        "ru": "🔄 Ещё вопрос",
        "en": "🔄 Ask more",
    },
    "inline.followup_title": {
        "ru": "↪️ Продолжить обсуждение",
        "en": "↪️ Continue discussion",
    },
    "inline.followup_hint": {
        "ru": "Допишите новый вопрос после стрелки",
        "en": "Type the next question after the arrow",
    },
    "inline.followup_expired": {
        "ru": "⏰ Контекст устарел. Задайте новый inline-вопрос.",
        "en": "⏰ Context expired. Start a new inline question.",
    },
    "voice.processing": {
        "ru": "🎙️ Обрабатываю голосовое сообщение...",
        "en": "🎙️ Processing voice message...",
    },
    "voice.too_short": {
        "ru": "⚠️ Голосовое сообщение слишком короткое.",
        "en": "⚠️ Voice message is too short.",
    },
    "voice.download_failed": {
        "ru": "❌ Не удалось загрузить голосовое сообщение.",
        "en": "❌ Failed to download voice message.",
    },
    "voice.transcription_failed": {
        "ru": "❌ Не удалось расшифровать голосовое сообщение. Попробуйте ещё раз.",
        "en": "❌ Failed to transcribe voice message. Please try again.",
    },
    "voice.error": {
        "ru": "❌ Произошла ошибка при обработке голосового сообщения.",
        "en": "❌ An error occurred while processing the voice message.",
    },
    "voice.transcript_label": {
        "ru": "🎙️ *Расшифровка:*",
        "en": "🎙️ *Transcript:*",
    },
    "voice.history_marker": {
        "ru": "[Голосовое сообщение]",
        "en": "[Voice message]",
    },
    "voice.confirm_prompt": {
        "ru": "Правильно ли я вас понял? Отправляем этот запрос?",
        "en": "Did I understand you correctly? Send this request?",
    },
    "voice.btn_confirm": {
        "ru": "✅ Да, отправить",
        "en": "✅ Yes, send",
    },
    "voice.btn_transcribe_only": {
        "ru": "📝 Только расшифровка",
        "en": "📝 Transcript only",
    },
    "voice.btn_edit": {
        "ru": "✏️ Изменить",
        "en": "✏️ Edit",
    },
    "voice.btn_cancel": {
        "ru": "❌ Отмена",
        "en": "❌ Cancel",
    },
    "voice.cancelled": {
        "ru": "❌ Отменено.",
        "en": "❌ Cancelled.",
    },
    "voice.sending_request": {
        "ru": "🤔 Обрабатываю ваш запрос...",
        "en": "🤔 Processing your request...",
    },
    "voice.edit_prompt": {
        "ru": "✏️ Отправьте исправленный текст:",
        "en": "✏️ Send the corrected text:",
    },
    "voice.edit_original": {
        "ru": "📝 Исходная расшифровка:",
        "en": "📝 Original transcript:",
    },
    "voice.no_pending": {
        "ru": "❌ Нет ожидающего голосового запроса.",
        "en": "❌ No pending voice request.",
    },
    "voice.btn_deep_search": {
        "ru": "🔍 Глубокий поиск (Agent)",
        "en": "🔍 Deep Search (Agent)",
    },
    "voice.auto_confirm": {
        "ru": "Автоматически отправлено (простой запрос)",
        "en": "Auto-sent (simple request)",
    },
    "voice.show_tell_detected": {
        "ru": "📸 К запросу прикреплено изображение из ответа",
        "en": "📸 Image from replied message attached",
    },
    "voice.deep_search_starting": {
        "ru": "🔍 Запускаю глубокий поиск...",
        "en": "🔍 Starting deep search...",
    },
    "error.generic": {
        "ru": "❌ Произошла ошибка при обработке запроса. Попробуйте ещё раз.",
        "en": "❌ An error occurred while processing your request. Please try again.",
    },
    "error.command": {
        "ru": "❌ Произошла ошибка при обработке команды. Попробуйте позже.",
        "en": "❌ An error occurred while processing the command. Please try later.",
    },
    "error.rate_limit": {
        "ru": "⏱️ Превышен лимит запросов. Пожалуйста, подождите немного перед следующим запросом.",
        "en": "⏱️ Rate limit exceeded. Please wait a moment before your next request.",
    },
    "error.message_too_long": {
        "ru": "❌ Сообщение слишком длинное. Максимум 4096 символов.\nСократите текст и отправьте снова.",
        "en": "❌ Message is too long. Maximum 4096 characters.\nShorten the text and try again.",
    },
    "error.no_api_keys": {
        "ru": "❌ Сервис ответов временно недоступен. Пожалуйста, попробуйте позже.",
        "en": "❌ The response service is temporarily unavailable. Please try again later.",
    },
    "error.retry_history_changed": {
        "ru": "История уже изменилась. Повторный ответ не сохранён.",
        "en": "The conversation has changed. The retried answer wasn't saved.",
    },
    "error.retry_failed": {
        "ru": "❌ Произошла ошибка при повторе запроса.",
        "en": "❌ An error occurred while retrying the request.",
    },
    "error.no_retry_data": {
        "ru": "❌ Нет запроса для повтора.",
        "en": "❌ No request to retry.",
    },
    "error.original_not_found": {
        "ru": "❌ Не удалось найти оригинальное сообщение.",
        "en": "❌ Could not find the original message.",
    },
    "error.empty_response": {
        "ru": "Получен пустой ответ от API.",
        "en": "Received an empty response from the API.",
    },
    "error.all_exhausted": {
        "ru": "🚫 Все лимиты для всех моделей на сегодня исчерпаны. Попробуйте позже.",
        "en": "🚫 All model limits have been exhausted for today. Please try later.",
    },
    "busy.toast": {
        "ru": "⏳ Дождитесь завершения текущего запроса",
        "en": "⏳ Please wait for the current request to finish",
    },
    "processing.thinking": {
        "ru": "🤔 Думаю...",
        "en": "🤔 Thinking...",
    },
    "processing.image": {
        "ru": "🖼️ Обрабатываю изображение...",
        "en": "🖼️ Processing image...",
    },
    "processing.simplified": {
        "ru": "🤔 Обрабатываю ваш запрос... (упрощенный режим)",
        "en": "🤔 Processing your request... (simplified mode)",
    },
    "processing.retry": {
        "ru": "🔁 Повторяю предыдущий запрос…",
        "en": "🔁 Retrying previous request…",
    },
    "processing.long_wait": {
        "ru": "⏳ Ответ задерживается. Можно подождать или остановить запрос и повторить его.",
        "en": "⏳ The answer is taking longer than usual. You can wait, or stop and retry the request.",
    },
    "btn.stop_and_retry": {
        "ru": "Остановить и повторить",
        "en": "Stop and retry",
    },
    "processing.long_wait_finished": {
        "ru": "Ожидание уже завершилось",
        "en": "The request has already finished",
    },
    "processing.long_wait_stopping": {
        "ru": "Останавливаю запрос. Попробуйте ещё раз через несколько секунд",
        "en": "Stopping the request. Please retry in a few seconds",
    },
    "processing.long_wait_stopped": {
        "ru": "Запрос остановлен",
        "en": "Request stopped",
    },
    "processing.long_wait_retry_prompt": {
        "ru": "Запрос остановлен. Нажмите «Повторить», чтобы запустить его заново.",
        "en": "Request stopped. Select Retry to start it again.",
    },
    "processing.describing_image": {
        "ru": "🖼️ Описываю изображение...",
        "en": "🖼️ Describing image...",
    },
    "menu.new_chat": {
        "ru": "💬 Новый чат",
        "en": "💬 New chat",
    },
    "menu.model": {
        "ru": "🧠 Модель AI",
        "en": "🧠 AI Model",
    },
    "menu.roles": {
        "ru": "🎭 Роли",
        "en": "🎭 Roles",
    },
    "menu.documents": {
        "ru": "📄 Документы",
        "en": "📄 Documents",
    },
    "menu.conversations": {
        "ru": "💬 Беседы",
        "en": "💬 Conversations",
    },
    "menu.search_toggle": {
        "ru": "🌐 Режим исследования",
        "en": "🌐 Research mode",
    },
    "menu.help": {
        "ru": "❓ Помощь",
        "en": "❓ Help",
    },
    "menu.back": {
        "ru": "⬅️ Назад",
        "en": "⬅️ Back",
    },
    "menu.back_to_menu": {
        "ru": "⬅️ Меню",
        "en": "⬅️ Menu",
    },
    "thinking.save_unconfirmed": {
        "ru": "Не удалось подтвердить изменение. Откройте /thinking, чтобы проверить текущий уровень.",
        "en": "Could not confirm the change. Open /thinking to check the current level.",
    },
    "chat.reset_unconfirmed": {
        "ru": "Не удалось подтвердить сброс. Проверьте текущий диалог перед повторной попыткой.",
        "en": "Couldn't confirm the reset. Check the current conversation before trying again.",
    },
    "chat.save_failed": {
        "ru": "Не удалось сохранить изменения. Попробуйте ещё раз.",
        "en": "Could not save the change. Please try again.",
    },
    "chat.new_topic": {
        "ru": "✅ Новый чат создан. История и системная инструкция сброшены.",
        "en": "✅ New chat created. History and system prompt have been reset.",
    },
    "chat.new_started": {
        "ru": "✨ **Новый чат начат!**\n\nКонтекст и роль сброшены. Напишите что-нибудь. 👇",
        "en": "✨ **New chat started!**\n\nContext and role have been reset. Type something. 👇",
    },
    "chat.new_cleared_toast": {
        "ru": "✨ Чат очищен!",
        "en": "✨ Chat cleared!",
    },
    "chat.start_with_role": {
        "ru": "🎭 Начать с роли",
        "en": "🎭 Start with a role",
    },
    "chat.change_model": {
        "ru": "🧠 Сменить модель",
        "en": "🧠 Change model",
    },
    "chat.returned_to_chat": {
        "ru": "💬 Вы вернулись в обычный чат. История сохранена — можете продолжить общение!",
        "en": "💬 You've returned to regular chat. History saved — you can continue!",
    },
    "chat.research_ended": {
        "ru": "💬 Режим исследования завершён",
        "en": "💬 Research mode ended",
    },
    "chat.deeper_dive": {
        "ru": "Супер! Мы готовы *копнуть глубже*! 😉 \nЧто еще вы хотели бы узнать по этой теме?",
        "en": "Great! We're ready to *dig deeper*! 😉 \nWhat else would you like to know about this topic?",
    },
    "btn.retry": {
        "ru": "🔄 Попробовать ещё раз",
        "en": "🔄 Try again",
    },
    "btn.roles": {
        "ru": "🎭 Роль ИИ",
        "en": "🎭 AI Role",
    },
    "btn.what_if": {
        "ru": "🔀 Что если…",
        "en": "🔀 What if…",
    },
    "btn.back_to_main": {
        "ru": "↩️ К основной ветке",
        "en": "↩️ Back to main branch",
    },
    "btn.new_topic": {
        "ru": "✨ Начать новую тему",
        "en": "✨ Start new topic",
    },
    "btn.cancel": {
        "ru": "❌ Отмена",
        "en": "❌ Cancel",
    },
    "btn.operation_cancelled": {
        "ru": "Операция отменена.",
        "en": "Operation cancelled.",
    },
    "help.overview.title": {
        "ru": "📚 Чем я могу помочь",
        "en": "📚 How I can help",
    },
    "help.overview.intro": {
        "ru": "Ниже — быстрый обзор возможностей. Выберите тему, чтобы увидеть понятные подсказки.",
        "en": "Here is a quick overview. Choose a topic for clear, practical guidance.",
    },
    "help.overview.footer": {
        "ru": "Не знаете, с чего начать? Просто напишите задачу обычными словами — я подскажу следующий шаг.",
        "en": "Not sure where to begin? Describe your task in your own words and I’ll suggest the next step.",
    },
    "help.category.chat.title": {
        "ru": "💬 Разговор и начало",
        "en": "💬 Chat and getting started",
    },
    "help.category.chat.button": {"ru": "💬 Чат", "en": "💬 Chat"},
    "help.category.personalize.title": {
        "ru": "🎛 Настройка ответов",
        "en": "🎛 Personalize responses",
    },
    "help.category.personalize.button": {"ru": "🎛 Настроить", "en": "🎛 Personalize"},
    "help.category.search.title": {
        "ru": "🌐 Поиск и обзоры",
        "en": "🌐 Search and briefings",
    },
    "help.category.search.button": {"ru": "🌐 Поиск", "en": "🌐 Search"},
    "help.category.create.title": {
        "ru": "🧰 Документы, изображения и голос",
        "en": "🧰 Documents, images, and voice",
    },
    "help.category.create.button": {"ru": "🧰 Создать", "en": "🧰 Create"},
    "help.category.history.title": {
        "ru": "🗂 Беседы и история",
        "en": "🗂 Conversations and history",
    },
    "help.category.history.button": {"ru": "🗂 Беседы", "en": "🗂 Conversations"},
    "help.category.privacy.title": {
        "ru": "🔐 Память и ваши данные",
        "en": "🔐 Memory and your data",
    },
    "help.category.privacy.button": {"ru": "🔐 Данные", "en": "🔐 Your data"},
    "help.category.games.title": {
        "ru": "🎮 Игры и напоминания",
        "en": "🎮 Games and reminders",
    },
    "help.category.games.button": {"ru": "🎮 Игры", "en": "🎮 Games"},
    "help.category.insights.title": {
        "ru": "🔮 Таро, гороскоп и натальная карта",
        "en": "🔮 Tarot, horoscope, and natal chart",
    },
    "help.category.insights.button": {"ru": "🔮 Практики", "en": "🔮 Insights"},
    "help.back_to_help": {
        "ru": "⬅️ К справке",
        "en": "⬅️ Back to help",
    },
    "help.topic_not_found": {
        "ru": "❓ Тема не найдена.",
        "en": "❓ Topic not found.",
    },
    "help.topic.chat": {
        "ru": "Напишите сообщение, отправьте фото или голосовое — я отвечу в том же диалоге. Новый чат начинает тему с чистого контекста, но не удаляет сохранённые данные.",
        "en": "Send a message, photo, or voice note and I’ll reply in the same conversation. A new chat starts with fresh context without deleting saved data.",
    },
    "help.topic.personalize": {
        "ru": "Выберите подходящую модель, роль и глубину ответа. Своя инструкция помогает заранее задать тон, формат или постоянные пожелания.",
        "en": "Choose a model, role, and response depth that suit the task. A custom instruction can set the tone, format, or ongoing preferences.",
    },
    "help.topic.search": {
        "ru": "В обычном чате бот может сам проверить информацию в интернете. Чтобы ответить без поиска, напишите «без поиска». Поставьте ? перед вопросом для быстрого поиска или ?? для подробного исследования с источниками. /res включает или выключает исследование для каждого вопроса. Ежедневный обзор настраивается отдельно.",
        "en": "The bot can check the web when needed in ordinary chat. Say “without search” to skip it. Use ? for a quick search or ?? for detailed research with sources. /res toggles research for every question. Daily briefings are configured separately.",
    },
    "help.topic.create": {
        "ru": "Отправьте документ, чтобы задавать вопросы по его содержимому, опишите желаемое изображение или откройте голосовой разговор. Live Audio показывается, когда он доступен в текущей установке.",
        "en": "Send a document to ask about its contents, describe an image you want to create, or start a voice conversation. Live Audio appears when it is available in this installation.",
    },
    "help.topic.history": {
        "ru": "Сохраняйте важные беседы, возвращайтесь к ним позже, переименовывайте и удаляйте ненужные. Текущий чат можно скачать отдельным файлом.",
        "en": "Save important conversations, return to them later, rename them, or remove those you no longer need. You can also download the current chat as a file.",
    },
    "help.topic.privacy": {
        "ru": "В приватном чате можно увидеть и удалить отдельные воспоминания, очистить всю долгосрочную память, скачать свои данные или навсегда удалить аккаунт. Перед необратимым удалением потребуется явное подтверждение.",
        "en": "In a private chat you can review and remove individual memories, clear long-term memory, download your data, or permanently delete the account. Irreversible deletion always requires explicit confirmation.",
    },
    "help.topic.games": {
        "ru": "Откройте игровой каталог или сразу запустите ежедневную игру. Напоминание поможет не забыть о задаче в нужное время.",
        "en": "Open the game hub or launch a daily game directly. Reminders can bring a task back at the right time.",
    },
    "help.topic.insights": {
        "ru": "Здесь собраны расклады Таро, совместимость пары, натальная карта и ежедневный гороскоп. Совместимость можно открыть словами «совместимость», «совм» или /совместимость. Настройки гороскопа позволяют выбрать удобное время или полностью остановить доставку.",
        "en": "This section includes Tarot readings, partner compatibility, a natal chart, and daily horoscopes. Horoscope settings let you choose delivery times or stop delivery completely.",
    },
    "help.command.start": {"ru": "Открыть главное меню", "en": "Open the main menu"},
    "help.command.help": {"ru": "Посмотреть возможности бота", "en": "See what the bot can do"},
    "help.command.newchat": {"ru": "Начать новый диалог", "en": "Start a new conversation"},
    "help.command.model": {"ru": "Выбрать модель для ответов", "en": "Choose a response model"},
    "help.command.roles": {"ru": "Выбрать стиль и специализацию", "en": "Choose a style and specialization"},
    "help.command.setprompt": {"ru": "Задать свою инструкцию боту", "en": "Set a custom instruction"},
    "help.command.thinking": {"ru": "Настроить глубину ответа", "en": "Adjust response depth"},
    "help.command.settings": {"ru": "Открыть все настройки", "en": "Open all settings"},
    "help.command.res": {"ru": "Переключить постоянный режим исследования", "en": "Toggle research for every question"},
    "help.command.subscribe": {"ru": "Получать ежедневный обзор", "en": "Receive a daily briefing"},
    "help.command.unsubscribe": {"ru": "Отключить ежедневный обзор", "en": "Stop the daily briefing"},
    "help.command.documents": {"ru": "Открыть мои документы", "en": "Open my documents"},
    "help.command.draw": {"ru": "Создать изображение по описанию", "en": "Create an image from a prompt"},
    "help.command.live": {"ru": "Начать голосовой разговор", "en": "Start a voice conversation"},
    "help.command.save": {"ru": "Сохранить текущую беседу", "en": "Save the current conversation"},
    "help.command.conversations": {"ru": "Показать сохранённые беседы", "en": "Show saved conversations"},
    "help.command.switch": {"ru": "Перейти к другой беседе", "en": "Switch to another conversation"},
    "help.command.rename": {"ru": "Переименовать беседу", "en": "Rename a conversation"},
    "help.command.delete": {"ru": "Удалить сохранённую беседу", "en": "Delete a saved conversation"},
    "help.command.export": {"ru": "Скачать текущий чат", "en": "Download the current chat"},
    "help.command.stats": {"ru": "Посмотреть статистику использования", "en": "View usage statistics"},
    "help.command.memory": {"ru": "Посмотреть сохранённые воспоминания", "en": "Review saved memories"},
    "help.command.clearmemory": {"ru": "Очистить долгосрочную память", "en": "Clear long-term memory"},
    "help.command.mydata": {"ru": "Скачать свои данные", "en": "Download your personal data"},
    "help.command.deleteme": {"ru": "Навсегда удалить аккаунт", "en": "Permanently delete the account"},
    "help.command.games": {"ru": "Открыть каталог мини-игр", "en": "Open the mini-game hub"},
    "help.command.dailycroc": {"ru": "Сыграть в ежедневного Крокодила", "en": "Play Daily Crocodile"},
    "help.command.daily2048": {"ru": "Сыграть в ежедневную 2048", "en": "Play Daily 2048"},
    "help.command.trivia": {"ru": "Ответить на вопросы дня", "en": "Answer today’s trivia"},
    "help.command.remind": {"ru": "Создать напоминание", "en": "Create a reminder"},
    "help.command.tarot": {"ru": "Начать расклад Таро", "en": "Start a Tarot reading"},
    "help.command.natal": {"ru": "Составить натальную карту", "en": "Create a natal chart"},
    "help.command.compatibility": {"ru": "Проверить совместимость пары", "en": "Check partner compatibility"},
    "help.command.horoscope_settings": {"ru": "Настроить ежедневный гороскоп", "en": "Set up daily horoscopes"},
    "help.command.horoscope_stop": {"ru": "Остановить доставку гороскопа", "en": "Stop horoscope delivery"},
    "search.unconfirmed": {
        "ru": "Не удалось подтвердить изменение. Откройте /settings, чтобы проверить режим исследования.",
        "en": "Could not confirm the change. Open /settings to check research mode.",
    },
    "search.on": {
        "ru": "ВКЛЮЧЕН",
        "en": "ON",
    },
    "search.off": {
        "ru": "ВЫКЛЮЧЕН",
        "en": "OFF",
    },
    "complex.detected": {
        "ru": "Обнаружен сложный запрос (изображение + поиск). Это потребует нескольких шагов и потратит больше времени. Что вы хотите сделать?",
        "en": "Complex request detected (image + search). This will require multiple steps and take longer. What would you like to do?",
    },
    "complex.vision_only": {
        "ru": "🖼️ Только описать фото",
        "en": "🖼️ Describe photo only",
    },
    "complex.confirm": {
        "ru": "🔎 Выполнить сложный поиск",
        "en": "🔎 Perform complex search",
    },
    "doc.error_processing": {
        "ru": "❌ Произошла ошибка при обработке документа. Попробуйте другой файл.",
        "en": "❌ An error occurred while processing the document. Please try another file.",
    },
    "doc.error_question": {
        "ru": "❌ Произошла ошибка при обработке вопроса. Попробуйте переформулировать.",
        "en": "❌ An error occurred while processing the question. Try rephrasing.",
    },
    "doc.to_documents": {
        "ru": "📄 К документам",
        "en": "📄 Go to documents",
    },
    "doc.lookup_unavailable": {
        "ru": "Не удалось проверить выбранный документ. Отправьте вопрос ещё раз.",
        "en": "Couldn't check the selected document. Please send your question again.",
    },
    "doc.not_found": {
        "ru": "❌ Документ не найден.",
        "en": "❌ Document not found.",
    },
    "doc.no_documents_to_delete": {
        "ru": "У вас нет документов для удаления.",
        "en": "You have no documents to delete.",
    },
    "doc.delete_error": {
        "ru": "❌ Ошибка при удалении документа.",
        "en": "❌ Error deleting document.",
    },
    "doc.main_menu": {
        "ru": "🏠 Главное меню",
        "en": "🏠 Main menu",
    },
    "doc.processing": {
        "ru": "📄 Обрабатываю документ...",
        "en": "📄 Processing document...",
    },
    "image.error": {
        "ru": "❌ Произошла ошибка при обработке изображения.",
        "en": "❌ An error occurred while processing the image.",
    },
    "image.error_retry": {
        "ru": "❌ Произошла ошибка при обработке изображения. Попробуйте ещё раз.",
        "en": "❌ An error occurred while processing the image. Please try again.",
    },
    "image.group_error": {
        "ru": "❌ Произошла ошибка при обработке группы изображений.",
        "en": "❌ An error occurred while processing the image group.",
    },
    "image.group_error_retry": {
        "ru": "❌ Произошла ошибка при обработке группы изображений. Попробуйте ещё раз.",
        "en": "❌ An error occurred while processing the image group. Please try again.",
    },
    "image.media_group_overflow": {
        "ru": "⚠️ Слишком много одновременных медиа-групп. Попробуйте позже.",
        "en": "⚠️ Too many simultaneous media groups. Please try later.",
    },
    "ltm.memories_injected": {
        "ru": "\n\n_🧠 Использован контекст из прошлых бесед ({count})_",
        "en": "\n\n_🧠 Context from past conversations used ({count})_",
    },
    "settings.title": {
        "ru": "⚙️ **Настройки**",
        "en": "⚙️ **Settings**",
    },
    "settings.model": {
        "ru": "🧠 **Модель:**",
        "en": "🧠 **Model:**",
    },
    "settings.thinking": {
        "ru": "💡 **Мышление:**",
        "en": "💡 **Thinking:**",
    },
    "settings.search": {
        "ru": "🌐 **Поиск:**",
        "en": "🌐 **Search:**",
    },
    "settings.role_label": {
        "ru": "🎭 **Роль:**",
        "en": "🎭 **Role:**",
    },
    "settings.ltm_label": {
        "ru": "📚 **Долгосрочная память:**",
        "en": "📚 **Long-term memory:**",
    },
    "settings.enabled": {
        "ru": "✅ Включена",
        "en": "✅ Enabled",
    },
    "settings.disabled": {
        "ru": "❌ Выключена",
        "en": "❌ Disabled",
    },
    "settings.default_role": {
        "ru": "(стандартная)",
        "en": "(default)",
    },
    "settings.default_model": {
        "ru": "(по умолчанию)",
        "en": "(default)",
    },
    "settings.btn_change_model": {
        "ru": "🧠 Сменить модель",
        "en": "🧠 Change model",
    },
    "settings.btn_thinking": {
        "ru": "💡 Мышление",
        "en": "💡 Thinking",
    },
    "settings.btn_search": {
        "ru": "🌐 Режим исследования",
        "en": "🌐 Research mode",
    },
    "settings.btn_roles": {
        "ru": "🎭 Роли",
        "en": "🎭 Roles",
    },
    "settings.search_enabled": {
        "ru": "🟢 Исследовать каждый вопрос",
        "en": "🟢 Research every question",
    },
    "settings.search_disabled": {
        "ru": "По необходимости",
        "en": "As needed",
    },
    "dedup.skipping": {
        "ru": "⏳ Запрос уже обрабатывается…",
        "en": "⏳ Request is already being processed…",
    },
    "chat.confirm_fallback": {
        "ru": "Да, использовать {model}",
        "en": "Yes, use {model}",
    },
    "chat.cancel_fallback": {
        "ru": "Нет, отмена",
        "en": "No, cancel",
    },
    "chat.model_thinking": {
        "ru": "🧠 Модель {model} думает...",
        "en": "🧠 Model {model} is thinking...",
    },
    "btn.listen": {
        "ru": "🔊 Озвучить",
        "en": "🔊 Listen",
    },
    "btn.new_topic_short": {
        "ru": "✨ Новая тема",
        "en": "✨ New topic",
    },
    "btn.try_model": {
        "ru": "⚡ Попробовать {model}",
        "en": "⚡ Try {model}",
    },
    "btn.continue_stream": {
        "ru": "Продолжить",
        "en": "Continue",
    },
    "processing.continuing": {
        "ru": "▶️ Продолжаю прерванный ответ…",
        "en": "▶️ Continuing interrupted response…",
    },
    "stream.blocked_by_safety": {
        "ru": "\n\n⚠️ _Ответ был прерван фильтром безопасности._",
        "en": "\n\n⚠️ _Response was blocked by safety filter._",
    },
    "stream.truncated": {
        "ru": "\n\n⚠️ _Ответ был обрезан из-за ограничения длины._",
        "en": "\n\n⚠️ _Response was truncated due to length limit._",
    },
    "stream.timeout_partial": {
        "ru": "\n\n⏰ _(ответ был прерван по таймауту)_",
        "en": "\n\n⏰ _(response was interrupted by timeout)_",
    },
    "stream.timeout_full": {
        "ru": "⏰ Превышено время ожидания ответа. Попробуйте позже.",
        "en": "⏰ Response timed out. Please try later.",
    },
    "stream.api_error_partial": {
        "ru": "\n\n⚠️ _(ответ был прерван из-за ошибки API)_",
        "en": "\n\n⚠️ _(response was interrupted by API error)_",
    },
    "stream.api_error_full": {
        "ru": "❌ Ошибка API при потоковой генерации. Попробуйте ещё раз.",
        "en": "❌ API error during streaming. Please try again.",
    },
    "stream.generic_error": {
        "ru": "❌ Ошибка при потоковой генерации. Попробуйте ещё раз.",
        "en": "❌ Streaming error. Please try again.",
    },
    "role.prompt_updated": {
        "ru": "✅ Промпт роли обновлён!",
        "en": "✅ Role prompt updated!",
    },
    "role.prompt_update_failed": {
        "ru": "❌ Не удалось обновить промпт. Роль не найдена.",
        "en": "❌ Failed to update prompt. Role not found.",
    },
    "role.prompt_update_error": {
        "ru": "❌ Не удалось обновить промпт. Попробуйте позже.",
        "en": "❌ Failed to update prompt. Please try later.",
    },
    "role.ai_enhancing": {
        "ru": "✨ Улучшаю промпт через AI…",
        "en": "✨ Enhancing prompt via AI…",
    },
    "role.ai_no_result": {
        "ru": "❌ AI не вернул результат. Попробуйте ещё раз.",
        "en": "❌ AI returned no result. Please try again.",
    },
    "role.ai_enhanced_preview": {
        "ru": "✨ **Улучшенный промпт** (удерживайте для копирования):\n\n`{prompt}`\n\nСохранить, отредактировать вручную или отменить?",
        "en": "✨ **Enhanced prompt** (hold to copy):\n\n`{prompt}`\n\nSave, edit manually, or cancel?",
    },
    "role.ai_enhance_error": {
        "ru": "❌ Ошибка при улучшении промпта. Попробуйте позже.",
        "en": "❌ Error enhancing prompt. Please try later.",
    },
    "role.btn_save": {
        "ru": "💾 Сохранить",
        "en": "💾 Save",
    },
    "role.btn_edit": {
        "ru": "✏️ Редактировать",
        "en": "✏️ Edit",
    },
    "role.btn_cancel": {
        "ru": "↩️ Отмена",
        "en": "↩️ Cancel",
    },
    "role.renamed": {
        "ru": "✅ Беседа переименована в: {title}",
        "en": "✅ Conversation renamed to: {title}",
    },
    "role.name_length_error": {
        "ru": "❌ Название должно быть от 1 до 100 символов. Попробуйте снова.",
        "en": "❌ Name must be 1-100 characters. Please try again.",
    },
    "role.rename_error": {
        "ru": "❌ Не удалось переименовать беседу. Попробуйте позже.",
        "en": "❌ Failed to rename conversation. Please try later.",
    },
    "role.title_too_long": {
        "ru": "⚠️ Название слишком длинное (макс. 100 символов). Попробуйте короче.",
        "en": "⚠️ Name too long (max 100 chars). Try shorter.",
    },
    "role.title_set": {
        "ru": "✅ Название: **{title}**\n\nТеперь введите **системный промпт** (инструкцию для бота).\nМожно несколько строк — это будет поведение вашей роли:",
        "en": "✅ Name: **{title}**\n\nNow enter the **system prompt** (bot instruction).\nMultiple lines OK — this defines the role behavior:",
    },
    "role.btn_save_apply": {
        "ru": "💾 Сохранить и применить",
        "en": "💾 Save & apply",
    },
    "role.preview_title": {
        "ru": "📋 **Предпросмотр новой роли**\n\n🏷 **Название:** {title}\n📝 **Промпт:**\n`{prompt}`\n\nНажмите кнопку ниже, чтобы сохранить:",
        "en": "📋 **New role preview**\n\n🏷 **Name:** {title}\n📝 **Prompt:**\n`{prompt}`\n\nPress button below to save:",
    },
    "role.no_api_keys": {
        "ru": "❌ Сейчас не удалось создать роль автоматически.\nПопробуйте позже или создайте её вручную.",
        "en": "❌ I couldn’t create the role automatically right now.\nTry again later or create it manually.",
    },
    "role.btn_roles_menu": {
        "ru": "🎭 Меню ролей",
        "en": "🎭 Roles menu",
    },
    "role.generating": {
        "ru": "🛠️ Генерирую роль…",
        "en": "🛠️ Generating role…",
    },
    "role.btn_retry": {
        "ru": "🔄 Попробовать снова",
        "en": "🔄 Try again",
    },
    "role.server_overloaded": {
        "ru": "🔄 Сервер перегружен. Попробуйте ещё раз через несколько секунд.",
        "en": "🔄 Server overloaded. Please try again in a few seconds.",
    },
    "role.generation_failed": {
        "ru": "❌ Не удалось сгенерировать роль. Попробуйте изменить описание.",
        "en": "❌ Failed to generate role. Try a different description.",
    },
    "role.custom_default_title": {
        "ru": "Кастомная роль",
        "en": "Custom role",
    },
    "role.new_preview": {
        "ru": "🆕 *Новая роль:* {title}\n\n🎯 Цель: {purpose}\n🧭 Стиль: {style}\n\nПрименить сейчас или сохранить?",
        "en": "🆕 *New role:* {title}\n\n🎯 Purpose: {purpose}\n🧭 Style: {style}\n\nApply now or save?",
    },
    "role.btn_apply": {
        "ru": "✅ Применить",
        "en": "✅ Apply",
    },
    "role.btn_retry_custom": {
        "ru": "🔄 Попробовать ещё раз",
        "en": "🔄 Try again",
    },
    "role.preview_unconfirmed": {
        "ru": "Не удалось подтвердить показ карточки роли. Если она появилась, используйте её кнопки. Если нет, откройте /roles и начните заново.",
        "en": "I couldn't confirm that the role preview was shown. If you see it, use its buttons. Otherwise, open /roles to start again.",
    },
    "role.generation_error": {
        "ru": "❌ Произошла ошибка при генерации роли.",
        "en": "❌ An error occurred during role generation.",
    },
    "role.role_renamed": {
        "ru": "✅ Роль переименована в: {title}",
        "en": "✅ Role renamed to: {title}",
    },
    "role.role_rename_error": {
        "ru": "❌ Не удалось переименовать роль. Попробуйте позже.",
        "en": "❌ Failed to rename role. Please try later.",
    },
    "msg.processing_image": {
        "ru": "🖼️ Обрабатываю изображение...",
        "en": "🖼️ Processing image...",
    },
    "msg.thinking": {
        "ru": "🤔 Думаю...",
        "en": "🤔 Thinking...",
    },
    "msg.rethinking": {
        "ru": "✏️ Обновляю ответ...",
        "en": "✏️ Updating answer...",
    },
    "brief.morning_title": {
        "ru": "📬 **Утренний бриф**\n\n{summary}",
        "en": "📬 **Morning Brief**\n\n{summary}",
    },
    "brief.subscribed": {
        "ru": "✅ Подписка на <b>{type}</b> активирована!\n📬 Вы будете получать рассылки в {hour}:00 UTC.",
        "en": "✅ Subscribed to <b>{type}</b>!\n📬 You will receive briefs at {hour}:00 UTC.",
    },
    "brief.subscribe_error": {
        "ru": "❌ Ошибка при создании подписки. Попробуйте позже.",
        "en": "❌ Error creating subscription. Please try later.",
    },
    "brief.unsubscribed": {
        "ru": "🔕 Подписка на <b>{type}</b> деактивирована.",
        "en": "🔕 Unsubscribed from <b>{type}</b>.",
    },
    "brief.unsubscribe_error": {
        "ru": "❌ Ошибка при отмене подписки.",
        "en": "❌ Error cancelling subscription.",
    },
    "doc.mode_hint": {
        "ru": "📋 Вы находитесь в режиме работы с документами.\n\n💡 *Доступные действия:*\n• Загрузите новый документ\n• Выберите документ из списка\n• Используйте кнопки под сообщениями\n\n🔄 *Для выхода из режима документов:*\n• Нажмите кнопку '❌ Отменить работу с документами'\n• Или отправьте команду /documents",
        "en": "📋 You are in document mode.\n\n💡 *Available actions:*\n• Upload a new document\n• Select a document from the list\n• Use the buttons below messages\n\n🔄 *To exit document mode:*\n• Press '❌ Cancel document mode'\n• Or send /documents",
    },
    "doc.content_unavailable": {
        "ru": "❌ Не удалось получить содержимое документа.",
        "en": "❌ Could not retrieve document content.",
    },
    "doc.file_too_large": {
        "ru": "❌ Файл слишком большой. Максимальный размер: {max_mb} MB.\nПопробуйте файл меньшего размера.",
        "en": "❌ File too large. Max size: {max_mb} MB.\nTry a smaller file.",
    },
    "doc.text_truncated": {
        "ru": "\n⚠️ Документ длинный: сохранена начальная часть текста. Ответы учитывают только сохранённую часть.",
        "en": "\n⚠️ This document is long: only the beginning was saved. Answers use only the saved portion.",
    },
    "doc.unsupported_format": {
        "ru": "❌ Неподдерживаемый формат файла `.{ext}`.\nОтправьте PDF или DOCX.",
        "en": "❌ Unsupported file format `.{ext}`.\nSend PDF or DOCX.",
    },
    "doc.duplicate_found": {
        "ru": "⚠️ *Файл уже загружен*\n\nФайл `{filename}` уже был загружен ранее как:\n📄 *{dup_name}*\n📅 Загружен: {date}\n\nХотите использовать существующий документ?",
        "en": "⚠️ *File already uploaded*\n\nFile `{filename}` was previously uploaded as:\n📄 *{dup_name}*\n📅 Uploaded: {date}\n\nUse the existing document?",
    },
    "doc.btn_use_existing": {
        "ru": "✅ Использовать существующий",
        "en": "✅ Use existing",
    },
    "doc.btn_upload_new": {
        "ru": "📄 Загрузить как новый",
        "en": "📄 Upload as new",
    },
    "doc.process_failed": {
        "ru": "❌ Не удалось обработать документ. Попробуйте другой файл.",
        "en": "❌ Failed to process document. Try a different file.",
    },
    "doc.success": {
        "ru": "✅ Документ обработан успешно!\n\n📄 *{filename}*\n📊 Страниц: {pages}\n📝 Символов: {chars}\n",
        "en": "✅ Document processed successfully!\n\n📄 *{filename}*\n📊 Pages: {pages}\n📝 Characters: {chars}\n",
    },
    "doc.paragraphs": {
        "ru": "📄 Параграфов: {count}\n",
        "en": "📄 Paragraphs: {count}\n",
    },
    "doc.tables": {
        "ru": "📊 Таблиц: {count}\n",
        "en": "📊 Tables: {count}\n",
    },
    "doc.user_stats": {
        "ru": "\n📋 *Ваши документы:* {count}/5\n",
        "en": "\n📋 *Your documents:* {count}/5\n",
    },
    "doc.limit_reached": {
        "ru": "⚠️ Достигнут лимит документов (5). Старые документы будут автоматически удалены.\n",
        "en": "⚠️ Document limit reached (5). Old documents will be auto-deleted.\n",
    },
    "doc.how_to_ask": {
        "ru": '\n💡 *Как задавать вопросы:*\n• Просто напишите ваш вопрос\n• Например: "Какие основные пункты?", "Что говорится о...?"\n• Система автоматически найдет ответ в документе\n\n📅 *Срок хранения:* 3 дня (автоматическая очистка)',
        "en": '\n💡 *How to ask questions:*\n• Just type your question\n• Example: "What are the key points?", "What does it say about...?"\n• The system will find the answer in the document\n\n📅 *Retention:* 3 days (auto-cleanup)',
    },
    "doc.btn_upload_another": {
        "ru": "📄 Загрузить другой документ",
        "en": "📄 Upload another document",
    },
    "doc.btn_select_document": {
        "ru": "📋 Выбрать документ",
        "en": "📋 Select document",
    },
    "doc.btn_cancel_mode": {
        "ru": "❌ Отменить работу с документами",
        "en": "❌ Cancel document mode",
    },
    "draw.enhance_removed": {
        "ru": "Автоматическое улучшение промпта больше недоступно. Текст можно изменить кнопкой «Изменить промпт».",
        "en": "Automatic prompt enhancement is no longer available. Use Edit prompt to change the text.",
    },
    "draw.copy_prompt_btn": {
        "ru": "📋 Скопировать промпт",
        "en": "📋 Copy prompt",
    },
    "brief.expandable_title": {
        "ru": "<b>📬 Утренний брифинг</b>",
        "en": "<b>📬 Morning Brief</b>",
    },
    "reaction.thinking": {
        "ru": "🔍 Обрабатываю...",
        "en": "🔍 Processing...",
    },
    "reaction.done": {
        "ru": "⚡ Готово",
        "en": "⚡ Done",
    },
    "reaction.interrupted": {
        "ru": "⚠️ Ответ прерван",
        "en": "⚠️ Response interrupted",
    },
    "speech.clarify": {
        "ru": "Какой текст озвучить? Пришлите «Озвучь: ваш текст», ответьте на нужное сообщение или перешлите его вместе с просьбой озвучить.",
        "en": "Which text should I read aloud? Send ‘Read aloud: your text’, reply to the source message, or forward it together with your request.",
    },
    "speech.capacity": {
        "ru": "⏳ Очередь озвучки заполнена. Дождитесь завершения текущих заданий и попробуйте снова.",
        "en": "⏳ The speech queue is full. Wait for the current jobs to finish and try again.",
    },
    "speech.too_large": {
        "ru": "❌ Текст слишком длинный для озвучки. Пришлите более короткий фрагмент.",
        "en": "❌ This text is too long to read aloud. Send a shorter passage.",
    },
    "speech.unavailable": {
        "ru": "❌ Озвучка сейчас недоступна. Попробуйте ещё раз.",
        "en": "❌ Speech is currently unavailable. Please try again.",
    },
    "speech.empty": {
        "ru": "В этой части нет текста для озвучки после удаления разметки, ссылок и блоков кода.",
        "en": "This part has no spoken text after formatting, links and code blocks are removed.",
    },
    "speech.tail_joined": {
        "ru": "Короткое продолжение войдёт в аудио предыдущей части. Отдельного голосового для него не будет.",
        "en": "This short continuation will be included in the previous part's audio, without a separate voice message.",
    },
    "blockquote.partial_label": {
        "ru": "Частичный ответ / Сбой сети",
        "en": "Partial response / Network failure",
    },
    "miniapp.reconnect_note": {
        "ru": "Изменения применяются через короткое переподключение live-сессии.",
        "en": "Changes apply after a short reconnect of the live session.",
    },
}


def t(key: str, lang: str = DEFAULT_LANG, **kwargs: str) -> str:
    """Translate a key to the given language.

    Args:
        key: Dot-separated string key (e.g. "voice.processing").
        lang: Language code ("ru" or "en").
        **kwargs: Optional format variables (e.g. count=3).

    Returns:
        Translated string, or the key itself if not found.
    """
    entry = _STRINGS.get(key)
    if entry is None:
        return key

    text = entry.get(lang, entry.get(DEFAULT_LANG, key))

    if kwargs:
        try:
            text = text.format(**kwargs)
        except KeyError, IndexError:
            pass

    return text
