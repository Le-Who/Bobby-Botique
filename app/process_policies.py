"""Validated process routing plans, resolved once at a request boundary.

Catalog visibility is separate from internal process routing. An explicit plan
never grows hidden fallback models; absent overrides retain legacy behavior.
"""

from collections.abc import Callable, Mapping
from contextlib import aclosing
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from app.config import DEFAULT_ELEVENLABS_MODEL
from app.providers.stream_types import ServiceTier, StreamCompleted, ThinkingLevel

TTS_DEFAULT_MODELS = ("gemini-3.8-flash-lite-tts", "gemini-3.8-flash-tts")


@dataclass(frozen=True, slots=True)
class ProcessSpec:
    title: str
    group: str
    setting: str
    fallback: str
    capabilities: tuple[str, ...] = ("text",)
    gemini_only: bool = False
    hedging: bool = False
    connected: bool = True
    note: str = ""

    @property
    def supports_openai(self) -> bool:
        return self.connected and not self.gemini_only and ("text" in self.capabilities or "json" in self.capabilities)


LIVE_AUDIO_IDS = frozenset({"live", "live.vertex"})

PROCESSES: dict[str, ProcessSpec] = {
    "media.memory_voice": ProcessSpec(
        "Память: голос с метаданными", "Память", "", "gemini-3.1-flash-lite", ("audio_input",), True
    ),
    "media.memory_image": ProcessSpec(
        "Память: описание изображения", "Память", "", "gemini-3.1-flash-lite", ("image",), True
    ),
    "media.memory_document": ProcessSpec(
        "Память: сжатие документа", "Память", "", "gemini-3.1-flash-lite", gemini_only=True
    ),
    "roles.generate": ProcessSpec("Роли: создание инструкции", "Общение", "DEFAULT_MODEL", "gemini-3.6-flash"),
    "roles.edit": ProcessSpec("Роли: улучшение инструкции", "Общение", "DEFAULT_MODEL", "gemini-3.6-flash"),
    "board.synthesis": ProcessSpec("Доска: объединение идей", "Общение", "INLINE_MODEL", "gemini-3.5-flash-lite"),
    "tts.delivery": ProcessSpec(
        "Озвучивание: порядок провайдеров",
        "Аудио",
        "",
        "elevenlabs",
        ("provider_order",),
        note="ID: elevenlabs, gemini. Каждый провайдер генерирует полное сообщение. Можно оставить один.",
    ),
    "asr.delivery": ProcessSpec(
        "Распознавание: порядок провайдеров",
        "Аудио",
        "",
        "pollinations",
        ("provider_order",),
        note="ID: pollinations, gemini. Intent после Whisper сохраняется. Можно оставить один.",
    ),
    "image.pollinations": ProcessSpec(
        "Генерация изображений: Pollinations",
        "Изображения",
        "POLLINATIONS_DEFAULT_IMAGE_MODEL",
        "flux",
        ("image_output",),
        note="Историческая цепочка для наследующих пресетов inline и модели /draw по умолчанию.",
    ),
    "image.fta": ProcessSpec(
        "Генерация / правка изображений: FreeTheAI",
        "Изображения",
        "",
        "vhr/gpt_image_2",
        ("image_output",),
        note="Отдельный endpoint изображений; vhr/… или img/….",
    ),
    "music.fta": ProcessSpec(
        "Музыка: FreeTheAI Lyria",
        "Аудио",
        "",
        "or/google/lyria-3-clip-preview",
        ("music",),
        note="Специализированный исполнитель музыки при выборе модели Lyria.",
    ),
    "asr.pollinations": ProcessSpec(
        "Распознавание речи: Pollinations",
        "Аудио",
        "",
        "whisper",
        ("audio_input",),
        note="Первый этап распознавания перед Gemini; отдельный provider и квота Pollen.",
    ),
    "tts.elevenlabs": ProcessSpec(
        "Озвучивание ответа: ElevenLabs",
        "Аудио",
        "",
        DEFAULT_ELEVENLABS_MODEL,
        ("audio_output",),
        note="Цепочка полных сообщений; не смешивает части аудио разных моделей.",
    ),
    "image.prompt_extract": ProcessSpec("Изображение: подготовка промпта", "Изображения", "", "gemini-3.1-flash-lite"),
    "image.translate": ProcessSpec("Изображение: перевод промпта", "Изображения", "", "gemini-3.1-flash-lite"),
    "trivia.explain": ProcessSpec("Викторина: объяснение ответа", "Игры", "DEFAULT_MODEL", "gemini-3.6-flash"),
    "tarot.chat": ProcessSpec("Таро: диалог", "Астрология", "", "gemini-3.1-flash-lite"),
    "compatibility": ProcessSpec("Совместимость: интерпретация пары", "Астрология", "", "gemini-3.1-flash-lite"),
    "tarot.inline": ProcessSpec("Таро: inline-расклад", "Астрология", "", "gemini-3.1-flash-lite", hedging=True),
    "vision.intent": ProcessSpec(
        "Изображение: определение намерения", "Изображения", "INLINE_MODEL", "gemini-3.1-flash-lite"
    ),
    "vision.search_query": ProcessSpec(
        "Изображение: поисковый запрос", "Изображения", "DEFAULT_MODEL", "gemini-3.6-flash", ("text", "image")
    ),
    "chat": ProcessSpec("Диалог", "Общение", "DEFAULT_MODEL", "gemini-3.6-flash", ("text", "tools"), hedging=True),
    "chat.complex": ProcessSpec(
        "Диалог: сложный разбор",
        "Общение",
        "DEFAULT_MODEL",
        "gemini-3.6-flash",
        ("text", "tools"),
        note="Отдельный маршрут сложного разбора при активном профиле OpenAI; выбор выполняется до генерации ответа.",
    ),
    "search": ProcessSpec("Ответ с поиском", "Поиск", "QNA_MODEL", "gemini-3.5-flash-lite"),
    "document": ProcessSpec("Ответ по документу", "Документы", "DEFAULT_MODEL", "gemini-3.6-flash", hedging=True),
    "vision": ProcessSpec(
        "Ответ по изображению / OCR",
        "Изображения",
        "DEFAULT_MODEL",
        "gemini-3.6-flash",
        ("text", "image"),
        hedging=True,
    ),
    "inline": ProcessSpec("Inline-ответ", "Общение", "INLINE_MODEL", "gemini-3.5-flash-lite"),
    "horoscope": ProcessSpec("Гороскоп", "Астрология", "", "gemini-3.5-flash", hedging=True),
    "research": ProcessSpec("Agentic research", "Поиск", "RESEARCH_MODEL", "gemini-3.6-flash", ("text", "tools"), True),
    "summary": ProcessSpec("Сжатие контекста", "Память", "", "gemini-3.1-flash-lite"),
    "memory.extract": ProcessSpec(
        "Извлечение графа памяти", "Память", "", "gemini-3.6-flash", ("json",), True, connected=False
    ),
    "memory.consolidate": ProcessSpec(
        "Консолидация памяти", "Память", "", "gemini-3.5-flash-lite", ("json",), True, connected=False
    ),
    "memory.expand": ProcessSpec("Расширение запроса памяти", "Память", "", "gemini-3.5-flash-lite", connected=False),
    "memory.taxonomy": ProcessSpec(
        "Классификация памяти", "Память", "TAXONOMY_MODEL", "gemini-3.5-flash-lite", gemini_only=True, connected=False
    ),
    "embedding": ProcessSpec(
        "Embeddings",
        "Память",
        "",
        "gemini-embedding-2-preview",
        ("embedding",),
        True,
        connected=False,
        note="Смена модели требует переиндексации существующей памяти; отдельная операция миграции.",
    ),
    "tts": ProcessSpec(
        "Озвучивание ответа: Gemini",
        "Аудио",
        "",
        TTS_DEFAULT_MODELS[0],
        ("audio_output",),
        True,
        note="Цепочка моделей Gemini TTS. Порядок провайдеров задаёт tts.delivery; голоса и параметры — раздел «Голоса и TTS».",
    ),
    "asr": ProcessSpec("Распознавание речи: Gemini", "Аудио", "", "gemini-3.1-flash-lite", ("audio_input",), True),
    "image.gemini": ProcessSpec(
        "Генерация изображений: Gemini", "Изображения", "", "gemini-3.1-flash-image", ("image_output",), True
    ),
    "brief.summary": ProcessSpec("Дайджест", "Документы", "", "gemini-3.1-flash-lite", ("json",), True),
    "intent.voice": ProcessSpec(
        "Определение голосового намерения", "Аудио", "OPENCODE_INLINE_MODEL", "opencode-go/big-pickle"
    ),
    "media.intent": ProcessSpec("Намерение после распознавания медиа", "Аудио", "", "gemini-3.1-flash-lite"),
    "memory.relevance": ProcessSpec("Релевантность памяти", "Память", "", "gemini-3.5-flash-lite", ("json",)),
    "daily.trivia": ProcessSpec("Викторина: вопросы", "Игры", "", "gemini-3.5-flash-lite", ("json",), True),
    "daily.trivia.deduplicate": ProcessSpec(
        "Викторина: дубликаты", "Игры", "", "gemini-3.5-flash-lite", ("json",), True
    ),
    "daily.trivia.audit": ProcessSpec("Викторина: аудит банка", "Игры", "", "gemini-3.5-flash-lite", ("json",), True),
    "natal.matrix": ProcessSpec(
        "Интерпретация матрицы судьбы",
        "Астрология",
        "",
        "",
        note="Без назначения работает локально. Gemini или OpenAI добавит вступительный портрет. Все темы, расчёты и десятилетия останутся на месте. Сброс отключит портрет.",
    ),
    "natal": ProcessSpec(
        "Натальная интерпретация",
        "Астрология",
        "",
        "gemini-3.6-flash",
        note="Gemini или прямой OpenAI. Для Flex выберите совместимые модели OpenAI во всех строках и отключите базовую модель. Настройка действует на новые разборы.",
    ),
    "tarot.daily": ProcessSpec("Таро дня", "Астрология", "", "gemini-3.5-flash-lite", gemini_only=True),
    "live": ProcessSpec(
        "Live Audio",
        "Аудио",
        "GEMINI_LIVE_MODEL",
        "gemini-3.8-live",
        ("live",),
        True,
        note="Применяется при открытии следующего аудиосеанса.",
    ),
    "live.vertex": ProcessSpec(
        "Live Audio: Vertex",
        "Аудио",
        "",
        "gemini-live-2.5-flash-native-audio",
        ("live",),
        True,
        note="Отдельный Vertex transport; применяется при открытии следующего сеанса.",
    ),
}

for _process in ("extract", "consolidate", "expand", "taxonomy"):
    from dataclasses import replace as _replace

    PROCESSES[f"memory.{_process}"] = _replace(PROCESSES[f"memory.{_process}"], connected=True)

for _process, _title in {
    "words": "Слова",
    "category": "Категория",
    "hints": "Подсказки",
    "judge": "Проверка ответов",
    "image_prompt": "Описание картинки",
}.items():
    PROCESSES[f"crocodile.{_process}"] = ProcessSpec(
        f"Крокодил: {_title}",
        "Игры",
        "DEFAULT_MODEL",
        "gemini-3.6-flash",
        ("json",),
        True,
        note="Auto сохраняет адаптивный маршрут классической игры; ежедневная игра использует DEFAULT_MODEL. Явный план использует Gemini SDK.",
    )

PROCESSES["crocodile.judge"] = _replace(
    PROCESSES["crocodile.judge"],
    gemini_only=False,
    note="Проверка ответа использует выбранный точный маршрут Gemini или прямого OpenAI API.",
)


OPENAI_FLEX_RECOVERY_PROCESSES = frozenset({"chat", "chat.complex", "search"})


class ReasoningEffort(StrEnum):
    NONE = "none"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


def openai_reasoning_efforts(model: str) -> tuple[ReasoningEffort, ...]:
    from app.config import is_openai_chat_model_id

    if not model.startswith("openai-direct/gpt-6") or not is_openai_chat_model_id(model):
        return ()
    if model == "openai-direct/gpt-6.1-sol":
        return (ReasoningEffort.LOW, ReasoningEffort.MEDIUM, ReasoningEffort.HIGH)
    return tuple(ReasoningEffort)


@dataclass(frozen=True, slots=True)
class ResolvedPolicy:
    models: tuple[str, ...]
    strategy: str = "legacy"
    explicit: bool = False
    revision: int = 0
    service_tier: ServiceTier = ServiceTier.DEFAULT
    reasoning_effort: ReasoningEffort | None = None


def policy_thinking_level(policy: ResolvedPolicy, fallback: ThinkingLevel | None) -> ThinkingLevel | None:
    """Apply an explicit process choice while retaining absent legacy/user intent."""
    effort = getattr(policy, "reasoning_effort", None)
    if effort is None:
        return fallback
    return ThinkingLevel.OFF if effort == ReasoningEffort.NONE else ThinkingLevel(effort.value)


def validate_policy(process_id: str, value: Any) -> dict[str, Any]:
    from app.config import (
        OPENAI_FAST_MODEL,
        SUPPORTED_OPENAI_FLEX_MODELS,
        is_freetheai_chat_model_id,
        is_openai_chat_model_id,
    )

    spec = PROCESSES[process_id]
    if not spec.connected:
        raise ValueError(spec.note or "Исполнитель ещё не подключён к редактированию политики")
    if not isinstance(value, Mapping) or set(value) - {
        "models",
        "strategy",
        "inherit_user_model",
        "service_tier",
        "reasoning_effort",
    }:
        raise ValueError("Неизвестные поля политики")
    models = value.get("models")
    if not isinstance(models, (list, tuple)) or not 1 <= len(models) <= 12:
        raise ValueError("Укажите от 1 до 12 моделей")
    if process_id in LIVE_AUDIO_IDS and len(models) != 1:
        raise ValueError("Live использует одну модель на аудиосеанс")
    clean: list[str] = []
    for model in models:
        if not isinstance(model, str) or not 3 <= len(model) <= 200 or any(c.isspace() or ord(c) < 32 for c in model):
            raise ValueError("Некорректный model ID")
        if model in clean:
            raise ValueError("Модели в цепочке не должны повторяться")
        if model.startswith("openai-direct/"):
            if not is_openai_chat_model_id(model):
                raise ValueError(
                    f"Неизвестный ID прямой модели OpenAI. Выберите модель из списка, например {OPENAI_FAST_MODEL}."
                )
            if not spec.supports_openai:
                raise ValueError("Этот исполнитель не поддерживает прямой OpenAI API")
        if spec.gemini_only and not model.startswith("gemini-"):
            raise ValueError("Этот исполнитель поддерживает только Gemini")
        if process_id in {
            "crocodile.judge",
            "natal",
            "natal.matrix",
            "image.prompt_extract",
            "image.translate",
            "memory.expand",
            "memory.relevance",
        } and not model.startswith(("gemini-", "openai-direct/")):
            raise ValueError("Этот исполнитель поддерживает Gemini и прямой OpenAI API")
        if process_id == "media.intent" and not model.startswith(("gemini-", "opencode-go/", "openai-direct/")):
            raise ValueError("Этот исполнитель поддерживает Gemini, Opencode Go и OpenAI")
        lowered = model.lower()
        if "provider_order" in spec.capabilities:
            allowed = {"elevenlabs", "gemini"} if process_id == "tts.delivery" else {"pollinations", "gemini"}
            if model not in allowed:
                raise ValueError("Неизвестный провайдер аудио")
            clean.append(model)
            continue
        media_prefixes = {
            "image.fta": ("vhr/", "img/"),
            "music.fta": ("or/google/lyria-",),
            "tts.elevenlabs": ("eleven_",),
            "asr.pollinations": ("whisper",),
        }
        if process_id in media_prefixes:
            if not model.startswith(media_prefixes[process_id]):
                raise ValueError("Model ID не соответствует endpoint провайдера")
            clean.append(model)
            continue
        if process_id == "image.pollinations":
            if model.startswith(("gemini-", "imagen-", "vhr/", "img/", "opencode-go/")):
                raise ValueError("Ожидается Pollinations image model ID")
            clean.append(model)
            continue
        required_marker = next(
            (
                marker
                for capability, marker in (("audio_output", "tts"), ("live", "live"), ("image_output", "image"))
                if capability in spec.capabilities
            ),
            None,
        )
        if required_marker and required_marker not in lowered:
            raise ValueError("Model ID не соответствует типу запроса")
        if required_marker is None and not is_freetheai_chat_model_id(model):
            raise ValueError("Эта модель предназначена для другого типа запроса")
        if "embedding" in lowered or (
            required_marker is None and any(token in lowered for token in ("-tts", "-live", "-image"))
        ):
            raise ValueError("Эта модель предназначена для другого типа запроса")
        clean.append(model)
    strategy = value.get("strategy", "sequential")
    if strategy not in {"sequential", "hedged"}:
        raise ValueError("Неизвестная стратегия")
    if strategy == "hedged" and (not spec.hedging or not all(m.startswith("gemini-") for m in clean)):
        raise ValueError("hedged поддерживается только для интерактивных Gemini маршрутов")
    inherit = value.get("inherit_user_model", False)
    if not isinstance(inherit, bool):
        raise ValueError("inherit_user_model должен быть boolean")
    if process_id in LIVE_AUDIO_IDS:
        inherit = False
    if process_id == "natal.matrix" and inherit:
        raise ValueError("Для матрицы нужен отдельный маршрут без наследования")
    if inherit and "provider_order" in spec.capabilities:
        raise ValueError("Порядок провайдеров не наследует модель пользователя")
    tier = value.get("service_tier", ServiceTier.DEFAULT.value)
    if not isinstance(tier, str) or tier not in {item.value for item in ServiceTier}:
        raise ValueError("Неизвестный тариф: выберите Standard или Flex")
    if tier == ServiceTier.FLEX.value and (
        not spec.supports_openai
        or inherit
        or not all(
            model.startswith("openai-direct/") and model.removeprefix("openai-direct/") in SUPPORTED_OPENAI_FLEX_MODELS
            for model in clean
        )
    ):
        raise ValueError(
            "Для Flex выберите поддерживаемые прямые модели OpenAI во всех строках и отключите наследование модели пользователя"
        )
    reasoning = value.get("reasoning_effort")
    if reasoning is not None:
        if not isinstance(reasoning, str) or reasoning not in {item.value for item in ReasoningEffort}:
            raise ValueError("Неизвестный reasoning effort: выберите none, low, medium или high")
        allowed_efforts = [openai_reasoning_efforts(model) for model in clean]
        if not spec.supports_openai or not all(allowed_efforts):
            raise ValueError(
                "Reasoning override поддерживается только планом из зарегистрированных прямых OpenAI GPT-6 моделей"
            )
        if not all(reasoning in efforts for efforts in allowed_efforts):
            raise ValueError("GPT-6.1 Sol не поддерживает reasoning none; выберите low или уберите переопределение")
    result = {"models": clean, "strategy": strategy, "inherit_user_model": inherit}
    if "service_tier" in value:
        result["service_tier"] = tier
    if "reasoning_effort" in value:
        result["reasoning_effort"] = reasoning
    return result


async def resolve_process(process_id: str, baseline: tuple[str, ...]) -> ResolvedPolicy:
    from app.runtime_settings.lifecycle import operation_snapshot
    from app.runtime_settings.live_routes import effective_policy_value

    if process_id not in PROCESSES:
        raise KeyError(process_id)
    snapshot = await operation_snapshot()
    raw = effective_policy_value(process_id, snapshot)
    return resolve_policy_value(process_id, raw, baseline, revision=snapshot.revision)


def resolve_policy_value(
    process_id: str,
    raw: Any,
    baseline: tuple[str, ...],
    *,
    revision: int = 0,
    allow_user_model: bool = True,
) -> ResolvedPolicy:
    """Pure resolution shared by runtime execution and admin preview."""
    if raw is None:
        return ResolvedPolicy(baseline, revision=revision)
    value = validate_policy(process_id, raw)
    models = tuple(value["models"])
    reasoning = value.get("reasoning_effort")
    if (
        value["inherit_user_model"]
        and baseline
        and allow_user_model
        and (reasoning is None or reasoning in openai_reasoning_efforts(baseline[0]))
    ):
        models = tuple(dict.fromkeys((baseline[0], *models)))
        validate_policy(process_id, {**value, "models": models[:1] if process_id == "image.pollinations" else models})
    return ResolvedPolicy(
        models,
        value["strategy"],
        True,
        revision,
        ServiceTier(value.get("service_tier", "default")),
        ReasoningEffort(reasoning) if reasoning is not None else None,
    )


async def list_processes() -> list[dict[str, Any]]:
    from app.config import SUPPORTED_OPENAI_CHAT_MODELS, research_baseline_model
    from app.runtime_settings.lifecycle import operation_snapshot
    from app.runtime_settings.live_routes import LIVE_PROCESS_IDS, active_provider, effective_policy_value
    from app.runtime_settings.process_evidence import process_evidence
    from app.runtime_settings.source_inventory import get_source_inventory

    snapshot = await operation_snapshot()
    inventory = get_source_inventory()
    openai_models = [f"openai-direct/{model}" for model in sorted(SUPPORTED_OPENAI_CHAT_MODELS)]
    rows = []
    for process_id, spec in PROCESSES.items():
        baseline = list(await baseline_models(process_id))
        value = effective_policy_value(process_id, snapshot)
        rows.append(
            {
                "id": process_id,
                "title": spec.title,
                "group": spec.group,
                "models": list(value["models"]) if isinstance(value, Mapping) else baseline,
                "baseline_models": baseline,
                "source": "admin" if value else "baseline",
                "execution": value.get("strategy", "legacy") if isinstance(value, Mapping) else "legacy",
                "strategy": value.get("strategy", "legacy") if isinstance(value, Mapping) else "legacy",
                "openai_model_choices": openai_models if spec.supports_openai else [],
                "service_tier": value.get("service_tier", "default") if isinstance(value, Mapping) else "default",
                "service_tiers": [tier.value for tier in ServiceTier] if spec.supports_openai else ["default"],
                "flex_standard_recovery": process_id in OPENAI_FLEX_RECOVERY_PROCESSES,
                "service_tier_explicit": isinstance(value, Mapping) and "service_tier" in value,
                "reasoning_effort": value.get("reasoning_effort") if isinstance(value, Mapping) else None,
                "reasoning_efforts": [effort.value for effort in ReasoningEffort] if spec.supports_openai else [],
                "reasoning_effort_explicit": isinstance(value, Mapping) and "reasoning_effort" in value,
                "inherit_user_model": bool(value.get("inherit_user_model"))
                if isinstance(value, Mapping) and process_id not in LIVE_AUDIO_IDS
                else False,
                "user_model_allowed": process_id != "natal.matrix"
                and process_id not in LIVE_AUDIO_IDS
                and (active_provider(snapshot) == "baseline" or process_id not in LIVE_PROCESS_IDS),
                "capabilities": list(spec.capabilities),
                "strategies": ["sequential", "hedged"] if spec.hedging else ["sequential"],
                "editable": spec.connected,
                "note": spec.note or ("" if spec.connected else "Подключение исполнителя ещё не завершено"),
                **(
                    {
                        "baseline_source": research_baseline_model()[1],
                        "note": "Без назначения процесса сначала учитывается модель запроса или индивидуальная модель Gemini, затем базовая модель из окружения.",
                    }
                    if process_id == "research"
                    else {}
                ),
                "apply": "new_session" if process_id in LIVE_AUDIO_IDS else "next_request",
                **(
                    {
                        "single_model": True,
                        "legacy_inherit_ignored": bool(isinstance(value, Mapping) and value.get("inherit_user_model")),
                        "model_options": list(
                            dict.fromkeys([*baseline, "gemini-3.8-live-extended-thinking"])
                            if process_id == "live"
                            else baseline
                        ),
                    }
                    if process_id in LIVE_AUDIO_IDS
                    else {}
                ),
                "registry_version": 1,
                **process_evidence(process_id),
                **(
                    {"evidence": [location.as_dict() for location in inventory.process_consumers[process_id]]}
                    if process_id in inventory.process_consumers
                    else {}
                ),
            }
        )
    for process_id in sorted(set(inventory.process_consumers) - set(PROCESSES)):
        rows.append(
            {
                "id": process_id,
                "title": process_id,
                "group": "Без регистрации",
                "models": [],
                "editable": False,
                "note": "Обнаружен вызов незарегистрированного маршрута. Добавьте описание и возможности в PROCESSES.",
                "evidence": [location.as_dict() for location in inventory.process_consumers[process_id]],
            }
        )
    return rows


async def baseline_models(process_id: str) -> tuple[str, ...]:
    """Describe legacy defaults from their actual readers, without applying overrides.

    User-selected models and adaptive routing are request inputs; these defaults
    describe an uncustomized request, rather than pretending to predict its winner.
    """
    from app.config import (
        GEMINI_ECONOMY_MODEL,
        GEMINI_PRIMARY_FALLBACK_MODEL,
        GEMINI_PRIMARY_MODEL,
        get_primary_provider,
        normalize_gemini_runtime_model,
        settings,
    )
    from app.repos.settings_repo import get_global_setting

    spec = PROCESSES[process_id]
    if process_id == "natal.matrix":
        return ()
    primary = getattr(settings, spec.setting, spec.fallback) if spec.setting else spec.fallback
    if process_id == "tts":
        return TTS_DEFAULT_MODELS
    if process_id == "tts.elevenlabs":
        return (settings.ELEVENLABS_MODEL,)
    if process_id == "tts.delivery":
        return ("elevenlabs", "gemini")
    if process_id == "asr.delivery":
        return ("pollinations", "gemini")
    if process_id == "asr":
        return (primary, "gemini-3.5-flash")
    if process_id == "media.intent":
        return (primary, "gemini-3.5-flash", "opencode-go/big-pickle")
    if process_id in {"chat", "chat.complex"}:
        from app.runtime_settings.provider_routing import chat_model, configured

        provider = await get_primary_provider()
        return (chat_model(provider if configured(provider) else "gemini"),)
    if process_id == "search":
        from app.runtime_settings.provider_routing import quick_search_models

        return quick_search_models(await get_primary_provider())
    if process_id == "research":
        from app.config import research_baseline_model

        return (research_baseline_model()[0],)
    if process_id == "daily.trivia":
        chosen = await get_global_setting("daily_trivia_llm_model", GEMINI_ECONOMY_MODEL)
        primary = normalize_gemini_runtime_model(chosen, fallback=GEMINI_ECONOMY_MODEL)
        return tuple(dict.fromkeys((primary, "gemini-3.6-flash", GEMINI_PRIMARY_FALLBACK_MODEL, GEMINI_ECONOMY_MODEL)))
    if process_id.startswith("crocodile."):
        from app.config import is_gemini_chat_model_id
        from app.games.daily_ai import get_daily_text_model
        from app.runtime_settings.legacy_models import read_value

        key = f"daily_croc_text_model_{process_id.partition('.')[2]}"
        selected = await get_global_setting(key, "")
        selected = await read_value(key, selected if is_gemini_chat_model_id(selected) else "")
        chosen = selected or await get_daily_text_model()
        return (chosen,) if chosen else ()
    if process_id == "embedding":
        from app.repos.memory_config import EMBEDDING_MODEL

        return (EMBEDDING_MODEL,)
    if process_id == "summary":
        from app.context.summarizer import SUMMARIZATION_MODEL

        return (SUMMARIZATION_MODEL,)
    if process_id == "board.synthesis":
        from app.handlers.inline import get_inline_model

        return (await get_inline_model(),)
    if process_id == "inline":
        primary = await get_global_setting("inline_model", settings.INLINE_MODEL)
        return tuple(dict.fromkeys((primary, "gemini-3.1-flash-lite")))
    if process_id == "memory.taxonomy":
        from app.repos.memory_config import get_taxonomy_model

        return (get_taxonomy_model(),)
    return (primary,)


async def execute_text_process(
    process_id: str,
    baseline: tuple[str, ...],
    history: list[dict[str, Any]],
    *,
    router: Any = None,
    resolved_policy: ResolvedPolicy | None = None,
    on_completed: Callable[[StreamCompleted], None] | None = None,
    system_instruction: str | None = None,
    user_id: int | None = None,
    chat_id: int | None = None,
    **legacy_options: Any,
) -> tuple[str, int | None]:
    """Adapt completed-text callers while preserving the unconfigured legacy path."""
    import asyncio
    from dataclasses import replace

    from app.providers import get_provider_router
    from app.providers.request_factory import generation_request_from_history
    from app.providers.stream_types import TextDelta, Workload

    router = router or get_provider_router()
    policy = resolved_policy or await resolve_process(process_id, baseline)
    if not policy.explicit:
        return await router.get_response(
            preferred_model=baseline[0],
            history=history,
            system_instruction=system_instruction,
            user_id=user_id,
            chat_id=chat_id,
            **legacy_options,
        )
    request = await generation_request_from_history(
        models=policy.models,
        history=history,
        system_instruction=system_instruction,
        user_id=user_id,
        chat_id=chat_id,
        allow_deferred=False,
        workload=Workload.INTERACTIVE,
        thinking_level=legacy_options.get("thinking_level"),
    )
    request = replace(
        request,
        allow_model_fallback=False,
        route_strategy=policy.strategy,
        policy_revision=policy.revision,
        service_tier=policy.service_tier,
        allow_standard_recovery=process_id in OPENAI_FLEX_RECOVERY_PROCESSES,
        thinking_level=policy_thinking_level(policy, request.thinking_level),
        openai_uses_model_default=getattr(policy, "reasoning_effort", None) is None,
    )
    chunks: list[str] = []
    async with asyncio.timeout(float(legacy_options.get("timeout") or 120.0)):
        async with aclosing(router.stream(request)) as events:
            async for event in events:
                if isinstance(event, TextDelta):
                    chunks.append(event.text)
                elif isinstance(event, StreamCompleted):
                    if on_completed:
                        on_completed(event)
                    return "".join(chunks), event.usage.total
                else:
                    raise RuntimeError("Configured model plan did not complete")
    raise RuntimeError("Configured model plan ended without completion")
