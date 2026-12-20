import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import GEMINI_PRIMARY_MODEL
from app.natal.destiny_matrix import calculate_destiny_matrix
from app.natal.llm import (
    _build_interpretation_repair_prompt,
    _fallback_sections,
    build_interpretation_prompt,
    generate_interpretation,
)
from app.natal.models import Aspect, ChartData, InputQuality, PlanetPosition, TimePrecision


def test_prompt_contains_confidence_rules_and_no_raw_birth_place():
    chart = ChartData(
        input_quality=InputQuality(
            time_precision=TimePrecision.UNKNOWN,
            houses_available=False,
            angles_available=False,
            warnings=["Время рождения неизвестно"],
        ),
        planets=[
            PlanetPosition(
                key="moon",
                label="Луна",
                longitude=120,
                sign="Лев",
                degree_in_sign=0,
            )
        ],
        aspects=[],
    )

    prompt = build_interpretation_prompt(chart=chart, language="ru", focus="general")

    assert "не трактуй дома" in prompt.lower()
    assert "section-emotions" in prompt
    assert "Kyiv" not in prompt
    assert "1995" not in prompt


def test_prompt_uses_planets_as_context_without_duplicate_planet_sections():
    chart = ChartData(
        input_quality=InputQuality(
            time_precision=TimePrecision.EXACT,
            houses_available=True,
            angles_available=True,
        ),
        planets=[
            PlanetPosition(
                key="sun",
                label="Солнце",
                longitude=325,
                sign="Водолей",
                degree_in_sign=25,
            ),
            PlanetPosition(
                key="mercury",
                label="Меркурий",
                longitude=310,
                sign="Водолей",
                degree_in_sign=10,
            ),
        ],
        aspects=[],
    )

    prompt = build_interpretation_prompt(chart=chart, language="ru", focus="general")

    assert "section-identity" in prompt
    assert "section-thinking" in prompt
    assert "section-sun" not in prompt
    assert "section-mercury" not in prompt
    assert "Не создавай отдельные секции по каждой планете" in prompt
    assert "Планеты используй внутри жизненных тем" in prompt


def test_prompt_requests_practical_expandable_life_topics_and_examples():
    chart = ChartData(
        input_quality=InputQuality(
            time_precision=TimePrecision.EXACT,
            houses_available=True,
            angles_available=True,
        ),
        planets=[
            PlanetPosition(
                key="sun",
                label="Солнце",
                longitude=325,
                sign="Водолей",
                degree_in_sign=25,
            ),
            PlanetPosition(
                key="venus",
                label="Венера",
                longitude=18,
                sign="Овен",
                degree_in_sign=18,
            ),
        ],
        aspects=[],
    )

    prompt = build_interpretation_prompt(chart=chart, language="ru", focus="general")

    assert "section-work-money" in prompt
    assert "section-shadow-patterns" in prompt
    assert "section-relationships" in prompt
    assert "практичные темы, которые человек может открывать по интересу" in prompt
    assert "жизненные примеры" in prompt
    assert "негативные стороны" in prompt
    assert "без лести" in prompt
    assert "не упоминай оплату" in prompt
    assert "не пиши, что разбор бесплатный" in prompt


def test_prompt_requests_personal_direct_non_mechanical_voice():
    chart = ChartData(
        input_quality=InputQuality(
            time_precision=TimePrecision.EXACT,
            houses_available=True,
            angles_available=True,
        ),
        planets=[
            PlanetPosition(
                key="sun",
                label="Солнце",
                longitude=325,
                sign="Водолей",
                degree_in_sign=25,
            )
        ],
        aspects=[],
    )

    prompt = build_interpretation_prompt(chart=chart, language="ru", focus="psychology")

    assert "обращайся к человеку напрямую" in prompt.lower()
    assert "на «вы»" in prompt.lower()
    assert "не звучать как справочник" in prompt.lower()
    assert "живой разбор конкретного человека" in prompt.lower()
    assert "не перечисляй расчетные точки подряд" in prompt.lower()
    assert "цельный человеческий сюжет" in prompt.lower()
    assert "спокойный практик" in prompt.lower()


@pytest.mark.asyncio
async def test_generate_interpretation_requests_key_retry_budget(monkeypatch):
    chart = ChartData(
        input_quality=InputQuality(
            time_precision=TimePrecision.EXACT,
            houses_available=True,
            angles_available=True,
        ),
        planets=[
            PlanetPosition(
                key="sun",
                label="Солнце",
                longitude=325,
                sign="Водолей",
                degree_in_sign=25,
            )
        ],
        aspects=[],
    )

    class FakeRouter:
        def __init__(self):
            self.calls = []

        async def get_response(self, **kwargs):
            self.calls.append(kwargs)
            return (
                "## section-summary | Краткое резюме\n"
                "Например, есть живой вектор. Теневая сторона названа.\n\n"
                "## section-identity | Ядро личности и способ проявляться\n"
                "Солнце в Водолее. Например, вы включаетесь через смысл. Теневая сторона — спор ради свободы.\n\n"
                "## section-emotions | Эмоциональные потребности и восстановление\n"
                "Например, нужен ритм. Теневая сторона — игнорировать усталость.\n\n"
                "## section-thinking | Мышление, речь и решения\n"
                "Например, помогает структура. Теневая сторона — спорить вместо уточнения.\n\n"
                "## section-love | Любовь, симпатия и личные ценности\n"
                "Например, важна честность. Теневая сторона — холодность.\n\n"
                "## section-action | Действие, конфликт и энергия\n"
                "Например, нужна цель. Теневая сторона — резкость.\n\n"
                "## section-work-money | Работа, деньги и реализация\n"
                "Например, результат держится на роли. Теневая сторона — распыление.\n\n"
                "## section-shadow-patterns | Тени и повторяющиеся сценарии\n"
                "Например, защита может стать привычкой. Теневая сторона видна в повторе.\n\n"
                "## section-relationships | Отношения и близость\n"
                "Например, важен прямой разговор. Теневая сторона — молчаливые проверки.\n\n"
                "## section-growth | Вектор роста и практичные шаги\n"
                "Например, помогает один шаг. Теневая сторона — ждать идеала.",
                0,
            )

    router = FakeRouter()
    monkeypatch.setattr("app.config.settings", SimpleNamespace(RESEARCH_MODEL="test-model", DEFAULT_MODEL=""))
    monkeypatch.setattr("app.providers.get_provider_router", lambda: router)

    sections = await generate_interpretation(chart, user_id=123, chat_id=456)

    assert sections
    assert router.calls[0]["max_key_retries"] >= 2
    assert router.calls[0]["timeout"] <= 45


@pytest.mark.asyncio
async def test_generate_interpretation_uses_current_primary_model_even_when_research_env_is_legacy(monkeypatch):
    chart = ChartData(
        input_quality=InputQuality(
            time_precision=TimePrecision.EXACT,
            houses_available=True,
            angles_available=True,
        ),
        planets=[
            PlanetPosition(
                key="sun",
                label="Солнце",
                longitude=325,
                sign="Водолей",
                degree_in_sign=25,
            )
        ],
        aspects=[],
    )

    class FakeRouter:
        def __init__(self):
            self.calls = []

        async def get_response(self, **kwargs):
            self.calls.append(kwargs)
            return (
                "## section-summary | Краткое резюме\n"
                "Например, есть живой вектор. Теневая сторона названа.\n\n"
                "## section-identity | Ядро личности и способ проявляться\n"
                "Солнце в Водолее. Например, вы включаетесь через смысл. Теневая сторона — спор ради свободы.\n\n"
                "## section-emotions | Эмоциональные потребности и восстановление\n"
                "Например, нужен ритм. Теневая сторона — игнорировать усталость.\n\n"
                "## section-thinking | Мышление, речь и решения\n"
                "Например, помогает структура. Теневая сторона — спорить вместо уточнения.\n\n"
                "## section-love | Любовь, симпатия и личные ценности\n"
                "Например, важна честность. Теневая сторона — холодность.\n\n"
                "## section-action | Действие, конфликт и энергия\n"
                "Например, нужна цель. Теневая сторона — резкость.\n\n"
                "## section-work-money | Работа, деньги и реализация\n"
                "Например, результат держится на роли. Теневая сторона — распыление.\n\n"
                "## section-shadow-patterns | Тени и повторяющиеся сценарии\n"
                "Например, защита может стать привычкой. Теневая сторона видна в повторе.\n\n"
                "## section-relationships | Отношения и близость\n"
                "Например, важен прямой разговор. Теневая сторона — молчаливые проверки.\n\n"
                "## section-growth | Вектор роста и практичные шаги\n"
                "Например, помогает один шаг. Теневая сторона — ждать идеала.",
                0,
            )

    router = FakeRouter()
    monkeypatch.setattr(
        "app.config.settings",
        SimpleNamespace(RESEARCH_MODEL="gemini-3-flash-preview", DEFAULT_MODEL="gemini-3-flash-preview"),
    )
    monkeypatch.setattr("app.providers.get_provider_router", lambda: router)

    sections = await generate_interpretation(chart, user_id=123, chat_id=456)

    assert sections
    assert router.calls[0]["preferred_model"] == GEMINI_PRIMARY_MODEL


def test_prompt_keeps_quality_constraints_internal_without_technical_jargon():
    chart = ChartData(
        input_quality=InputQuality(
            time_precision=TimePrecision.EXACT,
            houses_available=True,
            angles_available=True,
            warnings=[
                "Использована equal-house система домов от рассчитанного Асцендента.",
                "Дома и Асцендент рассчитаны эвристически и требуют reference validation.",
            ],
        ),
        planets=[
            PlanetPosition(
                key="sun",
                label="Солнце",
                longitude=325,
                sign="Водолей",
                degree_in_sign=25,
            )
        ],
        aspects=[],
    )

    prompt = build_interpretation_prompt(chart=chart, language="ru", focus="general")

    prompt_lower = prompt.lower()
    assert "если используешь дома или углы" in prompt_lower
    assert "для пользователя не пиши технические примечания" in prompt_lower
    assert "ephem-local" not in prompt_lower
    assert "equal-house" not in prompt_lower
    assert "reference validation" not in prompt_lower
    assert "движок расчета" not in prompt_lower
    assert "предупреждения качества" not in prompt_lower


def test_prompt_redacts_raw_birth_details_from_quality_warnings():
    chart = ChartData(
        input_quality=InputQuality(
            time_precision=TimePrecision.EXACT,
            houses_available=True,
            angles_available=True,
            warnings=[
                "birth_date=1995-02-14 birth_place=Kyiv, Ukraine",
                "Дата рождения: 14.02.1995; Место рождения: Одесса",
            ],
        ),
        planets=[
            PlanetPosition(
                key="sun",
                label="Солнце",
                longitude=325,
                sign="Водолей",
                degree_in_sign=25,
            )
        ],
        aspects=[],
    )

    prompt = build_interpretation_prompt(chart=chart, language="ru", focus="general")

    assert "1995-02-14" not in prompt
    assert "14.02.1995" not in prompt
    assert "Kyiv" not in prompt
    assert "Ukraine" not in prompt
    assert "Одесса" not in prompt
    assert "[redacted birth data]" in prompt


@pytest.mark.parametrize("prompt_stage", ["initial", "repair"])
def test_combined_prompt_omits_matrix_birth_date_but_keeps_calculated_positions_and_lines(prompt_stage):
    matrix = calculate_destiny_matrix("2003-06-30")
    chart = ChartData(
        input_quality=InputQuality(
            time_precision=TimePrecision.UNKNOWN,
            houses_available=False,
            angles_available=False,
        ),
        planets=[],
        aspects=[],
        destiny_matrix=matrix,
    )
    if prompt_stage == "initial":
        prompt = build_interpretation_prompt(chart=chart, language="ru", focus="general")
    else:
        prompt = _build_interpretation_repair_prompt(chart, "ru", "general", "## section-summary | Резюме\nПример.")
    payload, _ = json.JSONDecoder().raw_decode(prompt.split("ChartData JSON:\n", 1)[1])
    matrix_payload = payload["destiny_matrix"]

    assert "birth_date" not in matrix_payload
    assert "2003-06-30" not in prompt
    assert matrix_payload["system"] == "destiny-matrix-22"
    center = next(position for position in matrix_payload["positions"] if position["key"] == "center")
    assert center["arcana"] == 10
    assert center["arcana_label"] == "Колесо Фортуны"
    male_line = next(line for line in matrix_payload["lines"] if line["key"] == "male_line")
    assert male_line["position_keys"] == ["male_talent", "center", "money_channel"]
    assert male_line["summary"] == "9. Отшельник → 10. Колесо Фортуны → 19. Солнце"
    assert matrix.birth_date == "2003-06-30"


def test_fallback_sections_hide_technical_quality_warnings():
    chart = ChartData(
        input_quality=InputQuality(
            time_precision=TimePrecision.EXACT,
            houses_available=True,
            angles_available=True,
            warnings=[
                "Использована equal-house система домов от рассчитанного Асцендента.",
                "Дома рассчитаны эвристически и требуют reference validation.",
            ],
        ),
        planets=[
            PlanetPosition(
                key="sun",
                label="Солнце",
                longitude=325,
                sign="Водолей",
                degree_in_sign=25,
            )
        ],
        aspects=[],
    )

    sections = _fallback_sections(chart)
    text = "\n".join(section.body_markdown for section in sections)

    assert "Предупреждения качества" not in text
    assert "equal-house" not in text
    assert "reference validation" not in text
    assert "эвристически" not in text
    assert "Асцендент" not in text


def test_fallback_sections_use_user_facing_planet_titles():
    chart = ChartData(
        input_quality=InputQuality(
            time_precision=TimePrecision.UNKNOWN,
            houses_available=False,
            angles_available=False,
        ),
        planets=[
            PlanetPosition(
                key="sun",
                label="Солнце",
                longitude=325,
                sign="Водолей",
                degree_in_sign=25,
            ),
            PlanetPosition(
                key="moon",
                label="Луна",
                longitude=120,
                sign="Лев",
                degree_in_sign=0,
            ),
        ],
        aspects=[],
    )

    sections = _fallback_sections(chart)
    ids = {section.id for section in sections}
    titles = [section.title for section in sections]

    assert "section-sun" not in ids
    assert "section-moon" not in ids
    assert "Когда вы чувствуете себя собой" in titles
    assert "Как вы приходите в себя после трудного дня" in titles


def test_fallback_sections_include_practical_topics_with_examples_and_shadow_language():
    chart = ChartData(
        input_quality=InputQuality(
            time_precision=TimePrecision.UNKNOWN,
            houses_available=False,
            angles_available=False,
        ),
        planets=[
            PlanetPosition(
                key="sun",
                label="Солнце",
                longitude=325,
                sign="Водолей",
                degree_in_sign=25,
            ),
            PlanetPosition(
                key="moon",
                label="Луна",
                longitude=120,
                sign="Лев",
                degree_in_sign=0,
            ),
            PlanetPosition(
                key="venus",
                label="Венера",
                longitude=18,
                sign="Овен",
                degree_in_sign=18,
            ),
            PlanetPosition(
                key="mars",
                label="Марс",
                longitude=185,
                sign="Весы",
                degree_in_sign=5,
            ),
        ],
        aspects=[],
    )

    sections = _fallback_sections(chart)
    ids = {section.id for section in sections}
    text = "\n".join(section.body_markdown for section in sections).lower()

    assert "section-work-money" in ids
    assert "section-shadow-patterns" in ids
    assert "section-relationships" in ids
    assert "например" in text
    assert "тен" in text
    assert "без точного времени" in text


@pytest.mark.asyncio
async def test_generate_interpretation_falls_back_when_llm_contradicts_calculated_sign(monkeypatch):
    chart = ChartData(
        input_quality=InputQuality(
            time_precision=TimePrecision.EXACT,
            houses_available=True,
            angles_available=True,
        ),
        planets=[
            PlanetPosition(
                key="sun",
                label="Солнце",
                longitude=226.7,
                sign="Скорпион",
                degree_in_sign=16.7,
            )
        ],
        aspects=[],
    )

    class FakeRouter:
        async def get_response(self, **kwargs):
            del kwargs
            return (
                "## section-summary | Краткое резюме\n"
                "Солнце в Деве делает карту аналитичной.\n\n"
                "## section-sun | Солнце — ядро личности\n"
                "Солнце в Деве описывает аккуратность и порядок.",
                0,
            )

    monkeypatch.setattr("app.config.settings", SimpleNamespace(RESEARCH_MODEL="test-model", DEFAULT_MODEL=""))
    monkeypatch.setattr("app.providers.get_provider_router", lambda: FakeRouter())

    sections = await generate_interpretation(chart, user_id=123, chat_id=456)

    bodies = "\n".join(section.body_markdown for section in sections)
    assert "Деве" not in bodies
    assert "Скорпион" in bodies


@pytest.mark.asyncio
async def test_generate_interpretation_accepts_compact_correct_planet_summary(monkeypatch):
    chart = ChartData(
        input_quality=InputQuality(
            time_precision=TimePrecision.EXACT,
            houses_available=True,
            angles_available=True,
        ),
        planets=[
            PlanetPosition(
                key="sun",
                label="Солнце",
                longitude=226.7,
                sign="Скорпион",
                degree_in_sign=16.7,
            ),
            PlanetPosition(
                key="moon",
                label="Луна",
                longitude=331.5,
                sign="Рыбы",
                degree_in_sign=1.5,
            ),
            PlanetPosition(
                key="mercury",
                label="Меркурий",
                longitude=242.0,
                sign="Стрелец",
                degree_in_sign=2.0,
            ),
            PlanetPosition(
                key="mars",
                label="Марс",
                longitude=269.9,
                sign="Стрелец",
                degree_in_sign=29.9,
            ),
        ],
        aspects=[],
    )

    response = (
        "## section-summary | Краткое резюме\n"
        "Солнце в Скорпионе, Луна в Рыбах, Меркурий в Стрельце и Марс в Стрельце создают "
        "насыщенный, но расчетно корректный рисунок. Например, глубина сочетается с гибкой "
        "эмоциональностью. Теневая сторона — реагировать слишком резко.\n\n"
        "## section-identity | Ядро личности и способ проявляться\n"
        "Солнце в Скорпионе дает глубину. Например, вы легче включаетесь, когда есть настоящая ставка. "
        "Теневая сторона — проверять людей на прочность.\n\n"
        "## section-emotions | Эмоциональные потребности и восстановление\n"
        "Луна в Рыбах нуждается в мягкости. Например, помогает тишина. Теневая сторона — растворяться в чужих эмоциях.\n\n"
        "## section-thinking | Мышление, речь и решения\n"
        "Меркурий в Стрельце мыслит широко. Например, важна большая картина. Теневая сторона — перескакивать детали.\n\n"
        "## section-love | Любовь, симпатия и личные ценности\n"
        "Например, ценности проявляются через честность. Теневая сторона — идеализировать.\n\n"
        "## section-action | Действие, конфликт и энергия\n"
        "Марс в Стрельце действует прямо. Например, нужна цель. Теневая сторона — горячность.\n\n"
        "## section-work-money | Работа, деньги и реализация\n"
        "Например, реализация держится на смысле. Теневая сторона — распыление.\n\n"
        "## section-shadow-patterns | Тени и повторяющиеся сценарии\n"
        "Например, защита может выглядеть как контроль. Теневая сторона видна в повторе.\n\n"
        "## section-relationships | Отношения и близость\n"
        "Например, близость требует честного разговора. Теневая сторона — молчаливые проверки.\n\n"
        "## section-growth | Вектор роста и практичные шаги\n"
        "Например, помогает один конкретный шаг. Теневая сторона — ждать идеального момента."
    )

    class FakeRouter:
        async def get_response(self, **kwargs):
            del kwargs
            return response, 0

    monkeypatch.setattr("app.config.settings", SimpleNamespace(RESEARCH_MODEL="test-model", DEFAULT_MODEL=""))
    monkeypatch.setattr("app.providers.get_provider_router", lambda: FakeRouter())

    sections = await generate_interpretation(chart, user_id=123, chat_id=456)

    bodies = "\n".join(section.body_markdown for section in sections)
    assert "Глубокая LLM-интерпретация временно недоступна" not in bodies
    assert "Солнце в Скорпионе, Луна в Рыбах" in bodies


@pytest.mark.asyncio
async def test_generate_interpretation_repairs_technical_and_overly_abstract_language(monkeypatch):
    chart = ChartData(
        input_quality=InputQuality(
            time_precision=TimePrecision.EXACT,
            houses_available=True,
            angles_available=True,
            warnings=["Использована equal-house система домов от рассчитанного Асцендента."],
        ),
        planets=[
            PlanetPosition(
                key="sun",
                label="Солнце",
                longitude=226.7,
                sign="Скорпион",
                degree_in_sign=16.7,
            )
        ],
        aspects=[],
    )
    dry_response = (
        "## section-summary | Краткое резюме\n"
        "Техническое примечание: Этот разбор построен на основе расчетного движка ephem-local "
        "и использует равнодомную систему от Асцендента. Например, это вводный блок. "
        "Теневая сторона названа.\n\n"
        "## section-identity | Ядро личности и способ проявляться\n"
        "Смысл: Солнце в Скорпионе. Астрологическая сетка указывает на то, что это ядро "
        "проецируется на сферу ваших личных ресурсов и ценностей. Например, вы копите опыт. "
        "Теневая сторона — закрываться.\n\n"
        "## section-emotions | Эмоциональные потребности и восстановление\n"
        "Например, вам нужен мягкий ритм. Теневая сторона — уходить в молчание.\n\n"
        "## section-thinking | Мышление, речь и решения\n"
        "Например, помогает честный вопрос. Теневая сторона — подозревать лишнее.\n\n"
        "## section-love | Любовь, симпатия и личные ценности\n"
        "Например, важна верность. Теневая сторона — проверять чувства.\n\n"
        "## section-action | Действие, конфликт и энергия\n"
        "Например, вы действуете глубоко. Теневая сторона — давить.\n\n"
        "## section-work-money | Работа, деньги и реализация\n"
        "Например, работа требует смысла. Теневая сторона — перегружаться.\n\n"
        "## section-shadow-patterns | Тени и повторяющиеся сценарии\n"
        "Например, защита становится контролем. Теневая сторона видна в повторе.\n\n"
        "## section-relationships | Отношения и близость\n"
        "Например, близость крепче через честный разговор. Теневая сторона — молчаливые проверки.\n\n"
        "## section-growth | Вектор роста и практичные шаги\n"
        "Например, помогает один ясный шаг. Теневая сторона — ждать идеала."
    )
    warm_response = (
        "## section-summary | Краткое резюме\n"
        "В этой карте много внутренней силы: вам важно не жить на поверхности, а понимать, зачем вы "
        "что-то выбираете. Например, в работе или отношениях вы быстрее включитесь там, где есть честность. "
        "Теневая сторона — слишком долго проверять людей и ситуации.\n\n"
        "## section-identity | Ядро личности и способ проявляться\n"
        "Солнце в Скорпионе похоже на внутренний фонарь: вы замечаете скрытые мотивы и редко верите красивым "
        "словам без поступков. Например, если проект выглядит перспективным, но внутри есть фальшь, вы быстро "
        "это чувствуете. Теневая сторона — держать оборону даже там, где уже можно расслабиться.\n\n"
        "## section-emotions | Эмоциональные потребности и восстановление\n"
        "Например, вам помогает тишина и ощущение, что рядом можно быть настоящим. Теневая сторона — уходить в молчание.\n\n"
        "## section-thinking | Мышление, речь и решения\n"
        "Например, хороший вопрос для вас сильнее длинной лекции. Теневая сторона — подозревать лишнее.\n\n"
        "## section-love | Любовь, симпатия и личные ценности\n"
        "Например, важна верность в мелочах. Теневая сторона — проверять чувства.\n\n"
        "## section-action | Действие, конфликт и энергия\n"
        "Например, вы действуете глубоко, когда цель важна. Теневая сторона — давить.\n\n"
        "## section-work-money | Работа, деньги и реализация\n"
        "Например, работа требует смысла и честных правил. Теневая сторона — перегружаться.\n\n"
        "## section-shadow-patterns | Тени и повторяющиеся сценарии\n"
        "Например, защита становится контролем. Теневая сторона видна в повторе.\n\n"
        "## section-relationships | Отношения и близость\n"
        "Например, близость крепче через честный разговор. Теневая сторона — молчаливые проверки.\n\n"
        "## section-growth | Вектор роста и практичные шаги\n"
        "Например, помогает один ясный шаг. Теневая сторона — ждать идеала."
    )

    generate = AsyncMock(side_effect=[(dry_response, 0), (warm_response, 0)])
    router = SimpleNamespace(get_response=generate)
    monkeypatch.setattr("app.config.settings", SimpleNamespace(RESEARCH_MODEL="test-model", DEFAULT_MODEL=""))
    monkeypatch.setattr("app.providers.get_provider_router", lambda: router)

    sections = await generate_interpretation(chart, user_id=123, chat_id=456)

    bodies = "\n".join(section.body_markdown for section in sections).lower()
    assert generate.await_count == 2
    repair_prompt = generate.await_args_list[1].kwargs["history"][0]["parts"][0].lower()
    assert "убери технические примечания" in repair_prompt
    assert "простым русским языком" in repair_prompt
    assert "техническое примечание" not in bodies
    assert "ephem-local" not in bodies
    assert "астрологическая сетка" not in bodies
    assert "проецируется" not in bodies
    assert "внутренний фонарь" in bodies


@pytest.mark.asyncio
async def test_generate_interpretation_repairs_abstract_language_without_technical_note(monkeypatch):
    chart = ChartData(
        input_quality=InputQuality(
            time_precision=TimePrecision.EXACT,
            houses_available=True,
            angles_available=True,
        ),
        planets=[
            PlanetPosition(
                key="sun",
                label="Солнце",
                longitude=226.7,
                sign="Скорпион",
                degree_in_sign=16.7,
            )
        ],
        aspects=[],
    )
    abstract_response = (
        "## section-summary | Краткое резюме\n"
        "Например, карта показывает важную внутреннюю тему. Теневая сторона названа.\n\n"
        "## section-identity | Ядро личности и способ проявляться\n"
        "Солнце в Скорпионе. Астрологическая сетка указывает, что это ядро проецируется на сферу "
        "ваших личных ресурсов и ценностей. Например, вы копите опыт. Теневая сторона — закрываться.\n\n"
        "## section-emotions | Эмоциональные потребности и восстановление\n"
        "Например, вам нужен мягкий ритм. Теневая сторона — уходить в молчание.\n\n"
        "## section-thinking | Мышление, речь и решения\n"
        "Например, помогает честный вопрос. Теневая сторона — подозревать лишнее.\n\n"
        "## section-love | Любовь, симпатия и личные ценности\n"
        "Например, важна верность. Теневая сторона — проверять чувства.\n\n"
        "## section-action | Действие, конфликт и энергия\n"
        "Например, вы действуете глубоко. Теневая сторона — давить.\n\n"
        "## section-work-money | Работа, деньги и реализация\n"
        "Например, работа требует смысла. Теневая сторона — перегружаться.\n\n"
        "## section-shadow-patterns | Тени и повторяющиеся сценарии\n"
        "Например, защита становится контролем. Теневая сторона видна в повторе.\n\n"
        "## section-relationships | Отношения и близость\n"
        "Например, близость крепче через честный разговор. Теневая сторона — молчаливые проверки.\n\n"
        "## section-growth | Вектор роста и практичные шаги\n"
        "Например, помогает один ясный шаг. Теневая сторона — ждать идеала."
    )
    repaired_response = abstract_response.replace(
        "Астрологическая сетка указывает, что это ядро проецируется на сферу ваших личных ресурсов и ценностей.",
        "Вы быстро чувствуете, где стоит вкладываться, а где лучше не отдавать силы просто из привычки.",
    )

    generate = AsyncMock(side_effect=[(abstract_response, 0), (repaired_response, 0)])
    router = SimpleNamespace(get_response=generate)
    monkeypatch.setattr("app.config.settings", SimpleNamespace(RESEARCH_MODEL="test-model", DEFAULT_MODEL=""))
    monkeypatch.setattr("app.providers.get_provider_router", lambda: router)

    sections = await generate_interpretation(chart, user_id=123, chat_id=456)

    bodies = "\n".join(section.body_markdown for section in sections).lower()
    assert generate.await_count == 2
    repair_prompt = generate.await_args_list[1].kwargs["history"][0]["parts"][0].lower()
    assert "простым русским языком" in repair_prompt
    assert "астрологическая сетка" not in bodies
    assert "проецируется" not in bodies
    assert "вы быстро чувствуете, где стоит вкладываться" in bodies
    assert "глубокая llm-интерпретация временно недоступна" not in bodies


@pytest.mark.asyncio
async def test_generate_interpretation_repairs_incomplete_practical_structure(monkeypatch):
    chart = ChartData(
        input_quality=InputQuality(
            time_precision=TimePrecision.EXACT,
            houses_available=True,
            angles_available=True,
        ),
        planets=[
            PlanetPosition(
                key="sun",
                label="Солнце",
                longitude=325,
                sign="Водолей",
                degree_in_sign=25,
            )
        ],
        aspects=[],
    )

    complete_response = (
        "## section-summary | Краткое резюме\n"
        "Есть общий вектор и живой пример.\n\n"
        "## section-identity | Ядро личности и способ проявляться\n"
        "Солнце в Водолее проявляется через независимость. Например, человек легче включается в проект, "
        "когда понимает его смысл. Теневая сторона — спорить с правилами только ради свободы.\n\n"
        "## section-emotions | Эмоциональные потребности и восстановление\n"
        "Например, восстановление требует честного ритма. Теневая сторона — игнорировать усталость.\n\n"
        "## section-thinking | Мышление, речь и решения\n"
        "Например, мысль быстрее собирается через систему. Теневая сторона — спорить вместо уточнения.\n\n"
        "## section-love | Любовь, симпатия и личные ценности\n"
        "Например, симпатия растет через уважение свободы. Теневая сторона — холодность.\n\n"
        "## section-action | Действие, конфликт и энергия\n"
        "Например, энергия включается через ясную цель. Теневая сторона — резкость.\n\n"
        "## section-work-money | Работа, деньги и реализация\n"
        "Например, деньги держатся там, где есть роль и критерий результата. Теневая сторона — распыление.\n\n"
        "## section-shadow-patterns | Тени и повторяющиеся сценарии\n"
        "Например, защита может выглядеть как независимость любой ценой. Теневая сторона становится видимой.\n\n"
        "## section-relationships | Отношения и близость\n"
        "Например, близость крепче, когда потребности названы словами. Теневая сторона — проверять молчанием.\n\n"
        "## section-growth | Вектор роста и практичные шаги\n"
        "Например, один честный разговор полезнее идеального плана. Теневая сторона — откладывать."
    )

    incomplete_response = (
        "## section-summary | Краткое резюме\n"
        "Сухой ответ.\n\n"
        "## section-sun | Солнце — ядро личности\n"
        "Солнце в Водолее."
    )
    generate = AsyncMock(side_effect=[(incomplete_response, 0), (complete_response, 0)])
    router = SimpleNamespace(get_response=generate)
    monkeypatch.setattr("app.config.settings", SimpleNamespace(RESEARCH_MODEL="test-model", DEFAULT_MODEL=""))
    monkeypatch.setattr("app.providers.get_provider_router", lambda: router)

    sections = await generate_interpretation(chart, user_id=123, chat_id=456)

    ids = {section.id for section in sections}
    assert generate.await_count == 2
    repair_prompt = generate.await_args_list[1].kwargs["history"][0]["parts"][0].lower()
    assert "улучши структуру" in repair_prompt
    assert "section-work-money" in ids
    assert "section-shadow-patterns" in ids
    assert "section-relationships" in ids
    assert "Сухой ответ" not in "\n".join(section.body_markdown for section in sections)
    growth = next(section for section in sections if section.id == "section-growth")
    assert "один честный разговор полезнее идеального плана" in growth.body_markdown
    assert "Глубокая LLM-интерпретация временно недоступна" not in "\n".join(
        section.body_markdown for section in sections
    )


@pytest.mark.asyncio
async def test_generate_interpretation_does_not_repair_complete_practical_structure(monkeypatch):
    chart = ChartData(
        input_quality=InputQuality(
            time_precision=TimePrecision.EXACT,
            houses_available=True,
            angles_available=True,
        ),
        planets=[
            PlanetPosition(
                key="sun",
                label="Солнце",
                longitude=325,
                sign="Водолей",
                degree_in_sign=25,
            )
        ],
        aspects=[],
    )
    response = (
        "## section-summary | Краткое резюме\n"
        "Например, карта показывает живой вектор. Теневая сторона тоже названа.\n\n"
        "## section-identity | Ядро личности и способ проявляться\n"
        "Солнце в Водолее. Например, человек ищет смысл. Теневая сторона — спор ради свободы.\n\n"
        "## section-emotions | Эмоциональные потребности и восстановление\n"
        "Например, нужен ритм. Теневая сторона — игнорировать усталость.\n\n"
        "## section-thinking | Мышление, речь и решения\n"
        "Например, помогает структура. Теневая сторона — застревать в спорах.\n\n"
        "## section-love | Любовь, симпатия и личные ценности\n"
        "Например, важна честность. Теневая сторона — холодность.\n\n"
        "## section-action | Действие, конфликт и энергия\n"
        "Например, нужна цель. Теневая сторона — резкость.\n\n"
        "## section-work-money | Работа, деньги и реализация\n"
        "Например, результат держится на роли. Теневая сторона — распыление.\n\n"
        "## section-shadow-patterns | Тени и повторяющиеся сценарии\n"
        "Например, защита может стать привычкой. Теневая сторона видна в повторе.\n\n"
        "## section-relationships | Отношения и близость\n"
        "Например, важен прямой разговор. Теневая сторона — молчаливые проверки.\n\n"
        "## section-growth | Вектор роста и практичные шаги\n"
        "Например, помогает один шаг. Теневая сторона — ждать идеала."
    )

    class FakeRouter:
        def __init__(self):
            self.calls = 0

        async def get_response(self, **kwargs):
            del kwargs
            self.calls += 1
            return response, 0

    router = FakeRouter()
    monkeypatch.setattr("app.config.settings", SimpleNamespace(RESEARCH_MODEL="test-model", DEFAULT_MODEL=""))
    monkeypatch.setattr("app.providers.get_provider_router", lambda: router)

    sections = await generate_interpretation(chart, user_id=123, chat_id=456)

    assert router.calls == 1
    assert {section.id for section in sections} >= {
        "section-work-money",
        "section-shadow-patterns",
        "section-relationships",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "repair",
    [
        "",
        "## section-summary | Продолжение\nАстрологическая сетка проецируется на сферу ваших интересов.",
        "## section-summary | Продолжение\nВсе разделы здесь не поместились.",
    ],
)
async def test_invalid_repair_uses_complete_local_reading(monkeypatch, repair):
    chart = ChartData(
        input_quality=InputQuality(
            time_precision=TimePrecision.UNKNOWN, houses_available=False, angles_available=False
        ),
        planets=[PlanetPosition(key="sun", label="Солнце", sign="Телец", longitude=45, degree_in_sign=15)],
        aspects=[],
    )
    generate = AsyncMock(side_effect=[("## section-summary | Одна фраза\nОчередной сухой ответ.", 0), (repair, 0)])
    monkeypatch.setattr("app.providers.get_provider_router", lambda: SimpleNamespace(get_response=generate))
    sections = await generate_interpretation(chart, user_id=123, chat_id=456)
    assert generate.await_count == 2
    assert sections == _fallback_sections(chart)
    assert "section-identity" in {s.id for s in sections}


def test_local_reading_connects_the_positions_and_varies_its_story():
    chart = ChartData(
        input_quality=InputQuality(time_precision=TimePrecision.EXACT, houses_available=True, angles_available=True),
        planets=[
            PlanetPosition(key=key, label=label, sign=sign, longitude=lon, degree_in_sign=lon % 30, house=9)
            for key, label, sign, lon in (
                ("sun", "Солнце", "Телец", 46),
                ("moon", "Луна", "Близнецы", 64),
                ("venus", "Венера", "Телец", 35),
                ("saturn", "Сатурн", "Телец", 51),
                ("uranus", "Уран", "Водолей", 321),
            )
        ],
        aspects=[Aspect(point_a="saturn", point_b="uranus", aspect="square", orb=0.2)],
    )
    sections = {section.id: section.body_markdown for section in _fallback_sections(chart)}
    assert "Солнце в Тельце" in sections["section-summary"]
    assert "Луна в Близнецах" in sections["section-summary"]
    assert "«" in sections["section-summary"] and "?" in sections["section-summary"]
    assert "правил" in sections["section-aspects"]
    assert "Сопоставьте две темы" not in sections["section-aspects"]
    assert "Венера" in sections["section-relationships"] and "Луна" in sections["section-relationships"]
    assert "-й дом" not in sections["section-identity"] and "учёб" in sections["section-identity"]
    assert not set(sections["section-love"].split("\n\n")) & set(sections["section-relationships"].split("\n\n"))
    chart.input_quality.possible_signs = {"moon": ["Телец", "Близнецы"]}
    second = {section.id: section.body_markdown for section in _fallback_sections(chart)}
    assert "Луна в Близнецах" not in second["section-summary"]
    assert "Телец или Близнецы" in second["section-emotions"]
    assert "Если" in second["section-emotions"]
    assert "Луна в Близнецах" not in second["section-relationships"]


def test_writing_and_repair_ask_for_concrete_stories_and_explain_the_pair():
    chart = ChartData(
        input_quality=InputQuality(
            time_precision=TimePrecision.UNKNOWN, houses_available=False, angles_available=False
        ),
        planets=[],
        aspects=[],
    )
    for prompt in (
        build_interpretation_prompt(chart, "ru", "general"),
        _build_interpretation_repair_prompt(chart, "ru", "general", ""),
    ):
        assert "бытов" in prompt
        assert "обе планеты" in prompt
        assert "реплик" in prompt
        assert "Вы" in prompt or "вы" in prompt
        assert "possible_signs" in prompt
        assert "section-destiny-" in prompt
        assert "одинаков" in prompt
        assert "орбы" in prompt and "градусы" in prompt and "короткого вывода" in prompt


def test_local_reading_uses_actual_signs_and_orbs_without_technical_placeholders():
    chart = ChartData(
        input_quality=InputQuality(
            time_precision=TimePrecision.UNKNOWN,
            houses_available=False,
            angles_available=False,
            moon_uncertainty=True,
            possible_signs={"moon": ["Рыбы", "Овен"]},
        ),
        planets=[
            PlanetPosition(key="sun", label="Солнце", longitude=59.75, sign="Телец", degree_in_sign=29.75),
            PlanetPosition(key="moon", label="Луна", longitude=0, sign="Овен", degree_in_sign=0),
        ],
        aspects=[Aspect(point_a="sun", point_b="moon", aspect="sextile", orb=0.25)],
    )
    by_id = {section.id: section.body_markdown for section in _fallback_sections(chart)}
    text = "\n".join(by_id.values())
    assert "Рыбы или Овен" in by_id["section-emotions"]
    assert "свой темп" in by_id["section-identity"]
    assert "Солнце и Луна" in by_id["section-aspects"]
    assert "секстиль" in by_id["section-aspects"] and "0,25°" not in by_id["section-aspects"]
    assert "орб" not in text.lower()
    assert "полден" in text.lower() or "полуд" in text.lower()
    assert "fallback" not in text and "LLM" not in text and "sextile" not in text
    assert "section-thinking" not in by_id
