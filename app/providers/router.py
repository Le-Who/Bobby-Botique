"""
ProviderRouter — routes AI requests with key rotation and health scoring.

Also provides the module-level convenience functions:
- get_provider_router() → singleton
- get_ai_response()     → backward-compat wrapper
"""

import asyncio
import inspect
import logging
import math
import re
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from contextlib import aclosing
from dataclasses import replace
from enum import Enum, auto
from typing import Any, TypeVar

from app.config import (
    CURRENT_GEMINI_MODELS,
    DEFAULT_GEMINI_MODELS,
    GEMINI_ECONOMY_MODEL,
    GEMINI_GROUNDING_FALLBACK_MODEL,
    GEMINI_GROUNDING_MODEL,
    GEMINI_PRIMARY_MODEL,
    is_gemini_chat_model_id,
    normalize_gemini_chat_model,
    normalize_gemini_runtime_model,
    settings,
)
from app.errors import (
    ErrorCode,
    classify_key_error,
    extract_error_code,
    extract_retry_after_seconds,
    is_error_message,
    is_key_related_error,
    is_retryable_error,
    tag_error,
    user_friendly_error,
)
from app.observability.provider_events import observe_provider_stream
from app.observability.redaction import provider_key_reference_fields, register_provider_credential, sanitize_event
from app.observability.request_metrics import observe_generation, record_race_outcome
from app.observability.schema import Fingerprint
from app.providers.base import AIResponse, is_freetheai_model, is_openai_model, is_opencode_model
from app.providers.openrouter import _has_multimodal_content
from app.providers.stream_tasks import drain_provider_tasks
from app.providers.stream_types import (
    SEARCH_SIGNAL,
    FailurePhase,
    FinishKind,
    GenerationEvent,
    GenerationRequest,
    GroundingMode,
    KeyDisposition,
    ProviderStreamProtocolError,
    RetryDisposition,
    ServiceTier,
    StreamCompleted,
    StreamDeferred,
    StreamFailed,
    TextDelta,
    TextPart,
    Workload,
    is_terminal_event,
)
from app.thinking_classifier import is_identification_query, is_text_transform

_ParsedResponse = TypeVar("_ParsedResponse")
MODEL_HEDGE_DELAY_SECONDS = 3.0
KEY_RACE_HEDGE_DELAY_SECONDS = 3.0
KEY_HEALTH_UPDATE_TIMEOUT_SECONDS = 1.0
_IDENTIFICATION_WINDOW = 480
_KNOWLEDGE_GAPS = (
    "я не знаю ответа",
    "не знаю ответа",
    "у меня нет достоверных данных",
    "у меня нет точной информации",
    "мне неизвестен ответ",
    "i don't know the answer",
    "i do not know the answer",
)
_UNRESOLVED = re.compile(
    r"(?:нельзя|невозможно|не (?:могу|уда[её]тся|получается)) (?:\w+ ){0,3}(?:определить|понять|сказать|установить)"
    r"|без контекста.{0,45}(?:нельзя|сложно|трудно|неясно)"
    r"|где (?:вы |ты )?(?:встретил|увидел|слышал)|(?:уточните|пришлите|укажите) (?:имя|контекст|название)"
    r"|(?:need more context|where did you (?:see|hear)|can(?:not|['’]t) (?:reliably )?identify)",
    re.I,
)
_CONCRETE_ANSWER = re.compile(
    r"действующ(?:им веществом|ее вещество\s*[:—–-])|содержит |\bизвест(?:ен|на) |(?:режисс[её]р|автор) (?:фильма|«)"
    r"|active ingredient (?:is|:)",
    re.I,
)


def _unanswered_identification(text: str) -> bool:
    body = text.split("[", 1)[0]
    return bool(_UNRESOLVED.search(body) and not _CONCRETE_ANSWER.search(body))


def _legacy_health_failure(response_text: str, provider_error: AIResponse | None) -> tuple[str, str, dict[str, int]]:
    """Keep provider evidence separate from the localized legacy presentation."""
    source = provider_error.error_message if provider_error is not None else None
    category = classify_key_error(source or response_text)
    retry_after = extract_retry_after_seconds(source or response_text)
    diagnostic = user_friendly_error(source) if source else response_text
    options = {"retry_after_seconds": retry_after} if source and retry_after is not None else {}
    return category, _safe_health_diagnostic(diagnostic), options


def _safe_health_diagnostic(value: str) -> str:
    return str(sanitize_event({"diagnostic": value})["diagnostic"])[:200]


class _ReservePhase(Enum):
    DISABLED = auto()
    WAITING = auto()
    PREPARING = auto()
    EXHAUSTED = auto()


def _interactive_retry_delay(recovery_round: int) -> float:
    return float(min(15, 2 ** min(recovery_round, 4)))


def _retryable_interactive_failure(failure: StreamFailed) -> bool:
    if failure.phase is not FailurePhase.BEFORE_TEXT:
        return False
    if failure.code is ErrorCode.RATE_LIMIT and failure.key is KeyDisposition.UNCHANGED:
        return False
    return (
        failure.code is ErrorCode.KEYS_EXHAUSTED
        or failure.key is KeyDisposition.RATE_LIMITED
        or failure.retry is RetryDisposition.RETRY_LATER
        or (
            failure.code in {ErrorCode.OVERLOADED, ErrorCode.TIMEOUT, ErrorCode.NETWORK}
            and failure.retry is not RetryDisposition.DO_NOT_RETRY
        )
    )


def _deadline_after(timeout: float | None) -> float:
    return math.inf if timeout is None else asyncio.get_running_loop().time() + timeout


def _remaining_timeout(deadline: float) -> float | None:
    return None if math.isinf(deadline) else max(0.0, deadline - asyncio.get_running_loop().time())


def _setting(name: str, fallback: str) -> str:
    value = getattr(settings, name, None) if settings is not None else None
    return value if isinstance(value, str) and value.strip() else fallback


def _gemini_setting(name: str, fallback: str) -> str:
    return normalize_gemini_chat_model(_setting(name, fallback), fallback=fallback)


def _available_models() -> list[str]:
    value = getattr(settings, "AVAILABLE_MODELS", None) if settings is not None else None
    return value if isinstance(value, list) else DEFAULT_GEMINI_MODELS


def _runtime_gemini_models() -> list[str]:
    """Return configured and internal Gemini runtime candidates without static eligibility checks."""
    configured = _available_models()
    role_models = [
        getattr(settings, name, None) for name in ("RESEARCH_MODEL", "DEFAULT_MODEL", "QNA_MODEL", "INLINE_MODEL")
    ]
    normalized = [
        normalize_gemini_runtime_model(model, fallback="") for model in _dedupe_models([*configured, *role_models])
    ]
    return [model for model in _dedupe_models(normalized) if is_gemini_chat_model_id(model)]


_OPENCODE_FALLBACK_ROLES: dict[str, str | None] = {
    "opencode-go/glm-5": "RESEARCH_MODEL",
    "opencode-go/glm-5.1": "RESEARCH_MODEL",
    "opencode-go/kimi-k2.5": "RESEARCH_MODEL",
    "opencode-go/kimi-k2.6": "RESEARCH_MODEL",
    "opencode-go/mimo-v2-pro": "DEFAULT_MODEL",
    "opencode-go/mimo-v2-omni": None,
    "opencode-go/mimo-v2.5-pro": "DEFAULT_MODEL",
    "opencode-go/mimo-v2.5": "DEFAULT_MODEL",
    "opencode-go/minimax-m2.5": "DEFAULT_MODEL",
    "opencode-go/minimax-m2.7": "DEFAULT_MODEL",
    "opencode-go/qwen3.5-plus": "QNA_MODEL",
    "opencode-go/qwen3.6-plus": "RESEARCH_MODEL",
    "opencode-go/deepseek-v4-pro": "RESEARCH_MODEL",
    "opencode-go/deepseek-v4-flash": "DEFAULT_MODEL",
    "opencode-go/big-pickle": "DEFAULT_MODEL",
}


def _opencode_gemini_fallback(model: str) -> str:
    """Resolve only this model's live role; unknown models retain the unnormalized default."""
    if model not in _OPENCODE_FALLBACK_ROLES:
        return _setting("DEFAULT_MODEL", GEMINI_PRIMARY_MODEL)
    role = _OPENCODE_FALLBACK_ROLES[model]
    if role is None:
        return GEMINI_PRIMARY_MODEL
    return _gemini_setting(role, GEMINI_ECONOMY_MODEL if role == "QNA_MODEL" else GEMINI_PRIMARY_MODEL)


def _dedupe_models(models: Iterable[str | None], *, exclude: str | None = None) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for model in models:
        if not isinstance(model, str) or not model.strip():
            continue
        normalized = model.strip()
        if normalized == exclude or normalized in seen:
            continue
        seen.add(normalized)
        result.append(normalized)
    return result


def _ordered_gemini_fallback_models(failed_model: str) -> list[str]:
    """Return configured Gemini fallbacks following the 3.6-flash -> 3.5-flash -> 3.5-flash-lite -> 3.1-flash-lite chain."""
    runtime_failed_model = normalize_gemini_runtime_model(failed_model)
    if runtime_failed_model == GEMINI_GROUNDING_MODEL:
        return [GEMINI_GROUNDING_FALLBACK_MODEL]
    if runtime_failed_model == GEMINI_GROUNDING_FALLBACK_MODEL:
        return []

    failed_model_norm = normalize_gemini_chat_model(runtime_failed_model, fallback=failed_model)

    chain = list(CURRENT_GEMINI_MODELS)

    preferred: list[str] = []
    if failed_model_norm in chain:
        idx = chain.index(failed_model_norm)
        preferred = chain[idx + 1 :]
    else:
        preferred = [m for m in chain if m != failed_model_norm]

    preferred.extend(
        [
            _setting("RESEARCH_MODEL", GEMINI_PRIMARY_MODEL),
            _setting("DEFAULT_MODEL", GEMINI_PRIMARY_MODEL),
            _setting("QNA_MODEL", GEMINI_ECONOMY_MODEL),
            _setting("INLINE_MODEL", GEMINI_ECONOMY_MODEL),
        ]
    )
    preferred.extend(_available_models())
    normalized = [normalize_gemini_runtime_model(model, fallback="") for model in preferred]
    return [model for model in _dedupe_models(normalized, exclude=failed_model_norm) if is_gemini_chat_model_id(model)]


def _provider_label(model_name: str | None, use_openrouter: bool | None) -> str:
    if model_name and is_openai_model(model_name):
        return "openai"
    if model_name and is_opencode_model(model_name):
        return "opencode"
    if model_name and is_freetheai_model(model_name):
        return "freetheai"
    if use_openrouter is True or (use_openrouter is None and isinstance(model_name, str) and "/" in model_name):
        return "openrouter"
    return "gemini"


def _log_key_request(
    key_reference: Fingerprint,
    model_name: str | None,
    use_openrouter: bool | None,
    *,
    attempt: int | None = None,
    max_attempts: int | None = None,
) -> None:
    from app.observability.events import emit

    provider = _provider_label(model_name, use_openrouter)
    emit(
        "provider.key_selected",
        operation="provider.request",
        provider=provider,
        requested_model=model_name,
        attempt_number=attempt,
        max_attempts=max_attempts,
        **provider_key_reference_fields(key_reference),
    )


def _log_key_answered(
    key_reference: Fingerprint,
    model_name: str | None,
    use_openrouter: bool | None,
    token_count: int | None,
) -> None:
    from app.observability.events import emit

    provider = _provider_label(model_name, use_openrouter)
    emit(
        "provider.key_answered",
        operation="provider.request",
        provider=provider,
        actual_model=model_name,
        token_count=token_count,
        **provider_key_reference_fields(key_reference),
    )


class ProviderRouter:
    """
    Routes AI requests to the right provider with key rotation and health scoring.

    Uses DB-backed KeyStatusManager for persistent per-model key health tracking.
    Keys are suspended with error-category-aware cooldowns and automatically
    recover into the eligible pool after their cooldown expires.
    """

    def __init__(self, rate_limit_per_minute: int = 20) -> None:
        from app.security import RateLimiter

        self._rate_limiter = RateLimiter(max_requests=rate_limit_per_minute, window_seconds=60)

    async def get_response(
        self,
        preferred_model: str,
        history: list,
        system_instruction: str | None = None,
        user_id: int | None = None,
        chat_id: int | None = None,
        use_openrouter: bool | None = None,
        max_key_retries: int = 3,
        thinking_level: str | None = None,
        timeout: float | None = None,
        *,
        _is_fallback: bool = False,
        on_model_used: Callable[[str], None] | None = None,
        preserve_transient_errors: bool = False,
    ) -> tuple[str, int | None]:
        """
        Get AI response with automatic key rotation and health-aware selection.

        Delegates to AgentRequestUseCase for key resolution, which uses
        recent selection pressure and daily usage to pick eligible keys.
        On failure, classifies the error and suspends the key with appropriate
        cooldown. On success, promotes the key back to active.
        """
        from app.agent_use_cases import AgentRequestUseCase
        from app.repos.keys import get_key_status_manager

        if user_id and not await self._rate_limiter.check_rate_limit(user_id):
            return (
                tag_error(
                    ErrorCode.RATE_LIMIT,
                    "⏳ Слишком много запросов. Пожалуйста, подождите минуту.",
                ),
                None,
            )

        if is_openai_model(preferred_model):
            from app.providers.request_factory import generation_request_from_history

            try:
                request = await generation_request_from_history(
                    models=(preferred_model,),
                    history=history,
                    system_instruction=system_instruction,
                    thinking_level=thinking_level,
                    allow_deferred=False,
                    allow_key_race=False,
                )
                async with asyncio.timeout(timeout), aclosing(self.stream(request)) as events:
                    chunks: list[str] = []
                    async for event in events:
                        if isinstance(event, TextDelta):
                            chunks.append(event.text)
                        elif isinstance(event, StreamCompleted):
                            if on_model_used is not None:
                                on_model_used(event.route.actual_model)
                            return "".join(chunks), event.usage.total
                        elif isinstance(event, StreamFailed):
                            return tag_error(event.code, "❌ OpenAI сейчас недоступен. Попробуйте позже."), None
            except TimeoutError:
                return tag_error(ErrorCode.TIMEOUT, "⏳ Превышено время ожидания OpenAI."), None
            except ValueError, TypeError:
                return tag_error(ErrorCode.INVALID_REQUEST, "❌ Неподдерживаемый запрос OpenAI."), None
            return tag_error(ErrorCode.INVALID_RESPONSE, "❌ Некорректный ответ OpenAI."), None

        if use_openrouter is None and _has_multimodal_content(history) and not is_opencode_model(preferred_model):
            use_openrouter = False

        use_case = AgentRequestUseCase()
        status_mgr = get_key_status_manager()
        failed_keys: set[str] = set()
        all_permanent: bool = True
        had_transient: bool = False
        last_transient: str | None = None
        had_nontransient_failure = False
        last_nontransient: str | None = None
        provider_error: AIResponse | None = None

        def capture_provider_error(response: AIResponse) -> None:
            nonlocal provider_error
            provider_error = response

        def note_failure(response: str) -> None:
            nonlocal last_transient, had_nontransient_failure, last_nontransient
            if extract_error_code(response) in {ErrorCode.TIMEOUT, ErrorCode.NETWORK, ErrorCode.OVERLOADED}:
                last_transient = response
            else:
                had_nontransient_failure = True
                last_nontransient = response

        def retained_transient() -> str | None:
            return last_transient if preserve_transient_errors and not had_nontransient_failure else None

        def recovery_failure() -> str | None:
            return (last_nontransient or last_transient) if preserve_transient_errors else None

        for attempt in range(max_key_retries):
            key_data, model_used, resolution = await use_case.resolve_ai_request(
                preferred_model,
                use_openrouter=use_openrouter,
                excluded_key_hashes=failed_keys,
            )

            if not key_data:
                if resolution == "all_exhausted" and not _is_fallback:
                    gemini_fallback = None
                    if is_opencode_model(preferred_model):
                        gemini_fallback = _opencode_gemini_fallback(preferred_model)
                        logging.warning(
                            "Opencode keys exhausted for %s, falling back to Gemini %s",
                            preferred_model,
                            gemini_fallback,
                        )
                    elif is_freetheai_model(preferred_model):
                        logging.warning(
                            "FreeTheAI keys exhausted for %s, falling back to Gemini %s",
                            preferred_model,
                            _setting("DEFAULT_MODEL", GEMINI_PRIMARY_MODEL),
                        )
                        gemini_fallback = _setting("DEFAULT_MODEL", GEMINI_PRIMARY_MODEL)
                    if gemini_fallback is not None:
                        return await self.get_response(
                            gemini_fallback,
                            history,
                            system_instruction=system_instruction,
                            user_id=user_id,
                            chat_id=chat_id,
                            use_openrouter=False,
                            max_key_retries=max_key_retries,
                            thinking_level=thinking_level,
                            timeout=timeout,
                            _is_fallback=True,
                            on_model_used=on_model_used,
                            preserve_transient_errors=preserve_transient_errors,
                        )
                if resolution == "no_keys":
                    return (
                        tag_error(
                            ErrorCode.NO_KEYS,
                            "❌ Выбранная модель сейчас недоступна. Попробуйте позже или выберите другую.",
                        ),
                        None,
                    )
                if resolution == "decryption_failed":
                    return (
                        tag_error(
                            ErrorCode.DECRYPTION_FAILED,
                            (
                                "⚠️ Не удалось подготовить безопасное подключение. Попробуйте позже; "
                                "если ошибка повторится, сообщите администратору."
                            ),
                        ),
                        None,
                    )
                if failure := recovery_failure():
                    return failure, None
                return (
                    tag_error(
                        ErrorCode.KEYS_EXHAUSTED,
                        "🚫 Выбранная модель сейчас недоступна. Попробуйте позже или выберите другую.",
                    ),
                    None,
                )

            assert model_used is not None
            try:
                reserved = await use_case.reserve_key_usage(
                    key_data["key_hash"],
                    model_used,
                    use_openrouter,
                )
            except Exception as exc:
                logging.warning("Failed to reserve provider usage before request: %s", exc)
                reserved = False
            if not reserved:
                note_failure(tag_error(ErrorCode.GENERIC, "Provider usage admission unavailable"))
                failed_keys.add(key_data["key_hash"])
                logging.info(
                    "KEY_EVENT key_reservation_rejected key=%s… model=%s",
                    key_data["key_hash"][:8],
                    model_used,
                )
                continue
            reference = register_provider_credential(key_data["api_key"])
            _log_key_request(
                reference,
                model_used,
                use_openrouter,
                attempt=attempt + 1,
                max_attempts=max_key_retries,
            )
            try:
                provider_error = None
                response_text, token_count = await use_case.get_ai_response(
                    key_data["api_key"],
                    history,
                    model_used,
                    system_instruction,
                    user_id,
                    chat_id,
                    use_openrouter,
                    thinking_level=thinking_level,
                    timeout=timeout,
                    provider_max_retries=1,
                    on_provider_error=capture_provider_error,
                )
            except Exception as exc:
                failed_keys.add(key_data["key_hash"])
                response_text = user_friendly_error(exc)
                note_failure(response_text)
                error_category, diagnostic, suspension_options = _legacy_health_failure(response_text, provider_error)
                if error_category == "transient":
                    had_transient = True
                if error_category != "permanent":
                    all_permanent = False
                try:
                    if not is_opencode_model(model_used) and not is_freetheai_model(model_used):
                        await status_mgr.suspend_key(
                            key_data["key_hash"],
                            model_used,
                            error_category,
                            diagnostic,
                            **suspension_options,
                        )
                except Exception as suspend_exc:
                    logging.warning("Non-critical: failed to suspend key after exception: %s", suspend_exc)
                logging.warning(
                    "Key %s… raised %s (category=%s, attempt %d/%d). Retrying with another key.",
                    key_data["key_hash"][:8],
                    type(exc).__name__,
                    error_category,
                    attempt + 1,
                    max_key_retries,
                )
                continue

            if (
                response_text
                and is_error_message(response_text)
                and (is_key_related_error(response_text) or is_retryable_error(response_text))
            ):
                failed_keys.add(key_data["key_hash"])
                error_category, diagnostic, suspension_options = _legacy_health_failure(response_text, provider_error)

                note_failure(response_text)
                if error_category == "transient":
                    had_transient = True
                if error_category != "permanent":
                    all_permanent = False

                try:
                    if not is_opencode_model(model_used) and not is_freetheai_model(model_used):  # type: ignore[arg-type]
                        await status_mgr.suspend_key(
                            key_data["key_hash"],
                            model_used,  # type: ignore[arg-type]
                            error_category,
                            diagnostic,
                            **suspension_options,
                        )
                except Exception as e:
                    logging.warning(
                        "Non-critical: failed to suspend key: %s",
                        e,
                    )

                logging.warning(
                    "Key %s… failed (category=%s, attempt %d/%d).",
                    key_data["key_hash"][:8],
                    error_category,
                    attempt + 1,
                    max_key_retries,
                )
                continue

            if response_text and not is_error_message(response_text):
                try:
                    if not is_opencode_model(model_used) and not is_freetheai_model(model_used):  # type: ignore[arg-type]
                        await status_mgr.record_success(
                            key_data["key_hash"],
                            model_used,  # type: ignore[arg-type]
                        )
                except Exception as e:
                    logging.debug("Non-critical: record_success failed: %s", e)

                _log_key_answered(reference, model_used, use_openrouter, token_count)
                if on_model_used is not None:
                    on_model_used(model_used)

            return response_text, token_count

        if not _is_fallback and had_transient:
            fallback_model = self._pick_transient_fallback_model(preferred_model, use_openrouter)
            if fallback_model:
                logging.info(
                    "Cascade fallback: %s → %s (all keys returned transient errors)",
                    preferred_model,
                    fallback_model,
                )
                fallback_result = await self.get_response(
                    fallback_model,
                    history,
                    system_instruction=system_instruction,
                    user_id=user_id,
                    chat_id=chat_id,
                    use_openrouter=use_openrouter,
                    max_key_retries=2,
                    thinking_level=thinking_level,
                    timeout=timeout,
                    _is_fallback=True,
                    on_model_used=on_model_used,
                    preserve_transient_errors=preserve_transient_errors,
                )
                if preserve_transient_errors and last_nontransient and is_error_message(fallback_result[0]):
                    return last_nontransient, None
                if (transient := retained_transient()) and extract_error_code(
                    fallback_result[0]
                ) == ErrorCode.KEYS_EXHAUSTED:
                    return transient, None
                return fallback_result

        if all_permanent and failed_keys:
            permanent_fallback_result = await self._try_model_fallback(
                preferred_model,
                history,
                system_instruction,
                user_id,
                chat_id,
                use_openrouter,
                use_case,
                status_mgr,
                on_model_used=on_model_used,
            )
            if permanent_fallback_result is not None:
                return permanent_fallback_result

        if failure := recovery_failure():
            return failure, None

        is_or = (
            use_openrouter
            if use_openrouter is not None
            else (
                "/" in preferred_model
                and not is_opencode_model(preferred_model)
                and not is_freetheai_model(preferred_model)
            )
        )
        provider_name = (
            "Opencode Go"
            if is_opencode_model(preferred_model)
            else ("FreeTheAI" if is_freetheai_model(preferred_model) else ("OpenRouter" if is_or else "Gemini"))
        )
        return (
            tag_error(
                ErrorCode.KEYS_EXHAUSTED,
                f"🚫 Все доступные ключи {provider_name} не сработали ({max_key_retries} попыток). Попробуйте позже.",
            ),
            None,
        )

    async def execute_gemini_model_plan(
        self,
        model_plan: list[str] | tuple[str, ...],
        history: list,
        *,
        parse_response: Callable[[str], _ParsedResponse],
        system_instruction: str | None = None,
        user_id: int | None = None,
        chat_id: int | None = None,
        thinking_level: str | None = None,
        timeout: float | None = None,
        max_keys: int | None = None,
        on_model_used: Callable[[str], None] | None = None,
        on_tokens: Callable[[int | None], None] | None = None,
    ) -> _ParsedResponse:
        """Execute an explicit Gemini model sequence on each key before rotation.

        This is intended for background jobs whose latency budget allows model
        alternation. It deliberately bypasses the interactive router fallback
        order while retaining health tracking and atomic RPD accounting.
        """
        from app.agent_use_cases import AgentRequestUseCase
        from app.repos.keys import get_available_gemini_key, get_key_status_manager

        normalized_plan = [normalize_gemini_runtime_model(model, fallback="") for model in model_plan]
        if not normalized_plan or any(not is_gemini_chat_model_id(model) for model in normalized_plan):
            raise ValueError("model_plan must contain Gemini chat model IDs")

        use_case = AgentRequestUseCase()
        status_mgr = get_key_status_manager()
        excluded_keys: set[str] = set()
        attempted_keys = 0
        last_error: Exception | None = None
        provider_error: AIResponse | None = None

        def capture_provider_error(response: AIResponse) -> None:
            nonlocal provider_error
            provider_error = response

        while max_keys is None or attempted_keys < max_keys:
            key_data = None
            for selection_model in _dedupe_models(normalized_plan):
                key_data = await get_available_gemini_key(selection_model, excluded_hashes=excluded_keys)
                if key_data:
                    break
            if not key_data:
                break

            attempted_keys += 1
            key_hash = key_data["key_hash"]
            api_key = key_data["api_key"]
            switch_key = False

            for attempt, model_name in enumerate(normalized_plan, start=1):
                try:
                    reserved = await use_case.reserve_key_usage(key_hash, model_name, False)
                except Exception as exc:
                    last_error = exc
                    logging.warning(
                        "Trivia model plan could not reserve RPD key=%s… model=%s: %s",
                        key_hash[:8],
                        model_name,
                        exc,
                    )
                    continue
                if not reserved:
                    from app.repos.keys import reserve_available_gemini_key

                    replacement = await reserve_available_gemini_key(
                        model_name, excluded_hashes=excluded_keys | {key_hash}
                    )
                    if not replacement:
                        last_error = RuntimeError(f"Local quota limit reached for {model_name}")
                        continue
                    excluded_keys.add(key_hash)
                    key_hash, api_key = replacement["key_hash"], replacement["api_key"]

                reference = register_provider_credential(api_key)
                _log_key_request(
                    reference,
                    model_name,
                    False,
                    attempt=attempt,
                    max_attempts=len(normalized_plan),
                )
                try:
                    provider_error = None
                    response_text, token_count = await use_case.get_ai_response(
                        api_key,
                        history,
                        model_name,
                        system_instruction,
                        user_id,
                        chat_id,
                        False,
                        thinking_level=thinking_level,
                        timeout=timeout,
                        provider_max_retries=1,
                        on_provider_error=capture_provider_error,
                    )
                except Exception as exc:
                    last_error = exc
                    response_text = user_friendly_error(exc)

                if is_error_message(response_text):
                    error_category, diagnostic, suspension_options = _legacy_health_failure(
                        response_text, provider_error
                    )
                    last_error = RuntimeError(response_text)
                    if error_category in {"permanent", "quota"} or is_retryable_error(response_text):
                        try:
                            await status_mgr.suspend_key(
                                key_hash,
                                model_name,
                                error_category,
                                diagnostic,
                                **suspension_options,
                            )
                        except Exception as exc:
                            logging.warning("Non-critical: failed to suspend planned key: %s", exc)
                    if error_category in {"permanent", "quota"}:
                        switch_key = True
                        break
                    continue

                try:
                    parsed = parse_response(response_text)
                    if inspect.isawaitable(parsed):
                        parsed = await parsed
                except Exception as exc:
                    last_error = exc
                    logging.warning(
                        "Gemini model plan response rejected key=%s… model=%s attempt=%d/%d: %s",
                        key_hash[:8],
                        model_name,
                        attempt,
                        len(normalized_plan),
                        exc,
                    )
                    continue

                try:
                    await status_mgr.record_success(key_hash, model_name)
                except Exception as exc:
                    logging.debug("Non-critical: planned request record_success failed: %s", exc)
                _log_key_answered(reference, model_name, False, token_count)
                if on_model_used is not None:
                    on_model_used(model_name)
                if on_tokens is not None:
                    on_tokens(token_count)
                return parsed

            excluded_keys.add(key_hash)
            if switch_key:
                logging.info("Trivia model plan rotating invalid/exhausted key=%s…", key_hash[:8])

        if last_error is not None:
            raise last_error
        raise RuntimeError("No Gemini keys available for the requested model plan")

    @observe_generation
    async def stream(self, request: GenerationRequest):
        """Own one logical response, including recovery before its first text."""
        expert = request.knowledge_fallback
        web = request.search_fallback_instruction
        attempts = [replace(request, knowledge_fallback=None)] if expert else [request]
        if expert:
            attempts.append(expert)
        if web:
            attempts.append(
                replace(
                    request,
                    system_instruction=web,
                    grounding=GroundingMode.PROVIDER_SEARCH_REQUIRED,
                    knowledge_fallback=None,
                    search_fallback_instruction=None,
                )
            )
        final = attempts.pop()
        for index, candidate_request in enumerate(attempts):
            parts = candidate_request.turns[-1].parts
            query = parts[0].text if len(parts) == 1 and isinstance(parts[0], TextPart) else ""
            identify = is_identification_query(query)
            check_gap = bool(query) and not is_text_transform(query)
            prefix: str | None = ""
            async with aclosing(self._stream_answer(candidate_request, check_rate_limit=index == 0)) as events:
                async for event in events:
                    if (
                        index == 0
                        and expert is not None
                        and prefix == ""
                        and isinstance(event, StreamFailed)
                        and event.phase is FailurePhase.BEFORE_TEXT
                        and event.code in {ErrorCode.OVERLOADED, ErrorCode.TIMEOUT, ErrorCode.NETWORK}
                    ):
                        break
                    if prefix is None:
                        yield event
                        continue
                    if isinstance(event, TextDelta):
                        if prefix == SEARCH_SIGNAL:
                            continue
                        prefix += event.text
                        candidate = "".join(prefix[:64].split()).upper()
                        if candidate.startswith(SEARCH_SIGNAL):
                            prefix = SEARCH_SIGNAL
                            continue
                        if len(prefix) < 64 and SEARCH_SIGNAL.startswith(candidate):
                            continue
                        if check_gap and len(prefix) < _IDENTIFICATION_WINDOW:
                            opening = prefix.lstrip().lower()
                            if (
                                identify
                                or opening.startswith(_KNOWLEDGE_GAPS)
                                or any(gap.startswith(opening) for gap in _KNOWLEDGE_GAPS)
                            ):
                                continue
                        yield TextDelta(prefix)
                        prefix = None
                        continue
                    if (
                        isinstance(event, StreamCompleted)
                        and event.finish_reason.kind is FinishKind.STOP
                        and (
                            (identify and _unanswered_identification(prefix))
                            or (check_gap and prefix.lstrip().lower().startswith(_KNOWLEDGE_GAPS))
                        )
                    ):
                        break
                    if prefix == SEARCH_SIGNAL:
                        if isinstance(event, StreamCompleted) and event.finish_reason.kind is FinishKind.STOP:
                            break
                        if isinstance(event, StreamFailed):
                            yield replace(event, phase=FailurePhase.BEFORE_TEXT)
                        else:
                            yield StreamFailed(
                                ErrorCode.INVALID_RESPONSE,
                                FailurePhase.BEFORE_TEXT,
                                RetryDisposition.DO_NOT_RETRY,
                                KeyDisposition.UNCHANGED,
                                "Incomplete chat search decision",
                            )
                        return
                    if prefix:
                        yield TextDelta(prefix)
                    yield event
                else:
                    return
        async with aclosing(self._stream_answer(final, check_rate_limit=not attempts)) as events:
            async for event in events:
                yield event

    async def _stream_answer(self, request: GenerationRequest, *, check_rate_limit: bool):
        if (
            request.allow_standard_recovery
            and request.service_tier is ServiceTier.FLEX
            and request.workload in {Workload.INTERACTIVE, Workload.QUICK_SEARCH}
            and is_openai_model(request.models[0])
        ):
            async with aclosing(
                self._stream_flex_with_standard_recovery(request, check_rate_limit=check_rate_limit)
            ) as events:
                async for event in events:
                    yield event
            return
        first_text_deadline = _deadline_after(request.first_text_timeout_seconds)
        hedge_models = self._interactive_hedge_models(request)
        recovery_round = 0
        visible_text = False
        while True:
            retry_failure: StreamFailed | None = None
            source = (
                self._stream_hedged(
                    request,
                    hedge_models,
                    first_text_deadline,
                    check_rate_limit=check_rate_limit and recovery_round == 0,
                )
                if hedge_models
                else self._stream_serial(
                    request,
                    enable_model_fallback=request.allow_model_fallback,
                    first_text_deadline=first_text_deadline,
                    check_rate_limit=check_rate_limit and recovery_round == 0,
                )
            )
            async with aclosing(source) as events:
                async for event in events:
                    if isinstance(event, TextDelta):
                        visible_text = True
                    if (
                        request.recovers_transient_errors
                        and not visible_text
                        and isinstance(event, StreamFailed)
                        and _retryable_interactive_failure(event)
                    ):
                        retry_failure = event
                        break
                    yield event
            if retry_failure is None:
                return
            recovery_round += 1
            delay = _interactive_retry_delay(recovery_round)
            from app.observability.events import emit

            emit(
                "provider.recovery_scheduled",
                operation="provider.request",
                actual_model=request.models[0],
                recovery_round=recovery_round,
                retry_delay_seconds=delay,
                reason_code=retry_failure.code.value,
            )
            await asyncio.sleep(delay)

    async def _stream_flex_with_standard_recovery(self, request: GenerationRequest, *, check_rate_limit: bool):
        """Try Flex once, then the same model once on Standard before any text."""
        from app.observability.events import emit

        for tier in (ServiceTier.FLEX, ServiceTier.DEFAULT):
            attempt = replace(
                request,
                models=(request.models[0],),
                service_tier=tier,
                allow_deferred=False,
                allow_model_fallback=False,
                allow_key_race=False,
            )
            recoverable_failure: StreamFailed | None = None
            source = self._stream_serial(
                attempt,
                check_rate_limit=check_rate_limit and tier is ServiceTier.FLEX,
                enable_model_fallback=False,
                first_text_deadline=_deadline_after(attempt.first_text_timeout_seconds),
                primary_key_race=False,
                allow_key_hedge=False,
                max_key_attempts=1,
            )
            async with aclosing(source) as events:
                async for event in events:
                    if (
                        tier is ServiceTier.FLEX
                        and isinstance(event, StreamFailed)
                        and event.phase is FailurePhase.BEFORE_TEXT
                        and event.code in {ErrorCode.OVERLOADED, ErrorCode.TIMEOUT, ErrorCode.NETWORK}
                    ):
                        recoverable_failure = event
                        break
                    yield event
            if recoverable_failure is None:
                return
            emit(
                "provider.service_tier_fallback",
                operation="provider.request",
                provider="openai",
                actual_model=request.models[0],
                workload=request.workload.value,
                requested_service_tier=ServiceTier.FLEX.value,
                fallback_service_tier=ServiceTier.DEFAULT.value,
                reason_code=recoverable_failure.code.value,
                upstream_error_id=recoverable_failure.error_id,
            )

    @staticmethod
    def _interactive_hedge_models(request: GenerationRequest) -> list[str]:
        if (
            request.route_strategy == "sequential"
            or request.workload is not Workload.INTERACTIVE
            or request.allow_deferred
            or request.grounding not in {GroundingMode.NONE, GroundingMode.PROVIDER_SEARCH}
            or not all(is_gemini_chat_model_id(model) for model in request.models)
        ):
            return []
        models = _dedupe_models(
            [
                *request.models,
                *(_ordered_gemini_fallback_models(request.models[0]) if request.allow_model_fallback else []),
            ]
        )
        return models if len(models) > 1 else []

    async def _stream_hedged(
        self,
        request: GenerationRequest,
        models: list[str],
        first_text_deadline: float,
        *,
        check_rate_limit: bool = True,
    ):
        """Start a backup after a short delay, and keep at most two model lanes."""
        scope = request.scope
        if check_rate_limit and scope.user_id and not await self._rate_limiter.check_rate_limit(scope.user_id):
            yield StreamFailed(
                code=ErrorCode.RATE_LIMIT,
                phase=FailurePhase.BEFORE_TEXT,
                retry=RetryDisposition.RETRY_LATER,
                key=KeyDisposition.UNCHANGED,
                diagnostic="Per-user provider rate limit rejected request",
            )
            return

        queue: asyncio.Queue[tuple[str, GenerationEvent | None, BaseException | None, bool]] = asyncio.Queue()
        active: dict[str, asyncio.Task[None]] = {}
        all_tasks: list[asyncio.Task[None]] = []
        failures: list[StreamFailed] = []
        next_index = 0
        winner: str | None = None
        late_losers: set[str] = set()

        async def run_model(model: str, primary: bool) -> None:
            try:
                async with aclosing(
                    self._stream_serial(
                        request,
                        model_plan=(model,),
                        check_rate_limit=False,
                        enable_model_fallback=False,
                        first_text_deadline=first_text_deadline,
                        primary_key_race=primary,
                        allow_key_hedge=False,
                        max_key_attempts=2 if primary and not request.recovers_transient_errors else None,
                    )
                ) as events:
                    async for event in events:
                        queue.put_nowait((model, event, None, False))
            except asyncio.CancelledError:
                raise
            except BaseException as exc:
                queue.put_nowait((model, None, exc, False))
            finally:
                queue.put_nowait((model, None, None, True))

        def start_next() -> None:
            nonlocal next_index
            model = models[next_index]
            next_index += 1
            task = asyncio.create_task(run_model(model, primary=next_index == 1))
            active[model] = task
            all_tasks.append(task)

        def can_start_next() -> bool:
            return next_index < len(models) and not any(lane != models[0] for lane in active)

        start_next()
        hedge_deadline = asyncio.get_running_loop().time() + MODEL_HEDGE_DELAY_SECONDS
        try:
            while True:
                if winner is None and not active and next_index >= len(models):
                    if failures:
                        yield failures[-1]
                    else:
                        yield StreamFailed(
                            code=ErrorCode.KEYS_EXHAUSTED,
                            phase=FailurePhase.BEFORE_TEXT,
                            retry=RetryDisposition.RETRY_LATER,
                            key=KeyDisposition.EXHAUSTED,
                            diagnostic="No provider model produced a response",
                        )
                    return

                timeout = _remaining_timeout(first_text_deadline) if winner is None else None
                if winner is None and can_start_next():
                    if next_index == 1:
                        timeout = _remaining_timeout(min(hedge_deadline, first_text_deadline))
                    else:
                        start_next()
                        continue
                try:
                    lane, event, error, done = (
                        await asyncio.wait_for(queue.get(), timeout=timeout)
                        if timeout is not None
                        else await queue.get()
                    )
                except TimeoutError:
                    if asyncio.get_running_loop().time() >= first_text_deadline:
                        yield StreamFailed(
                            code=ErrorCode.TIMEOUT,
                            phase=FailurePhase.BEFORE_TEXT,
                            retry=RetryDisposition.RETRY_LATER,
                            key=KeyDisposition.UNCHANGED,
                            diagnostic="Provider route deadline expired before first text",
                        )
                        return
                    if winner is None and can_start_next():
                        start_next()
                    continue

                if winner is not None:
                    if lane != winner:
                        if isinstance(event, TextDelta) and lane not in late_losers:
                            late_losers.add(lane)
                            record_race_outcome(lane, "late_loser", kind="model")
                        continue
                    if error is not None:
                        raise error
                    if done:
                        raise ProviderStreamProtocolError("Winning model ended without terminal delivery")
                    assert event is not None
                    yield event
                    if is_terminal_event(event):
                        return
                    continue

                if error is not None:
                    raise error
                if done:
                    active.pop(lane, None)
                    if can_start_next():
                        start_next()
                    continue
                if isinstance(event, TextDelta):
                    winner = lane
                    record_race_outcome(lane, "winner", kind="model")
                    for other_lane, task in active.items():
                        if other_lane != winner:
                            task.cancel()
                    yield event
                    continue
                if isinstance(event, StreamFailed):
                    if event.retry is RetryDisposition.DO_NOT_RETRY and event.key is KeyDisposition.UNCHANGED:
                        yield event
                        return
                    failures.append(event)
                    continue
                if isinstance(event, StreamDeferred):
                    yield event
                    return
                if isinstance(event, StreamCompleted):
                    failures.append(
                        StreamFailed(
                            code=ErrorCode.EMPTY_RESPONSE,
                            phase=FailurePhase.BEFORE_TEXT,
                            retry=RetryDisposition.TRY_NEXT_KEY,
                            key=KeyDisposition.TRANSIENT_FAILURE,
                            diagnostic="Model completed before visible text",
                            route=event.route,
                        )
                    )
        finally:
            for task in all_tasks:
                if not task.done() and not task.cancelling():
                    task.cancel()
            await drain_provider_tasks(all_tasks)

    async def _stream_serial(
        self,
        request: GenerationRequest,
        *,
        model_plan: tuple[str, ...] | None = None,
        check_rate_limit: bool = True,
        enable_model_fallback: bool = True,
        first_text_deadline: float | None = None,
        primary_key_race: bool = True,
        allow_key_hedge: bool = True,
        max_key_attempts: int | None = None,
    ):
        """Route one typed stream with existing key races and optional model fallback."""
        from app.agent_use_cases import AgentRequestUseCase
        from app.providers.base import get_provider_for_model
        from app.providers.request_factory import deferred_history_from_request
        from app.repos.keys import get_key_status_manager

        scope = request.scope
        if check_rate_limit and scope.user_id and not await self._rate_limiter.check_rate_limit(scope.user_id):
            yield StreamFailed(
                code=ErrorCode.RATE_LIMIT,
                phase=FailurePhase.BEFORE_TEXT,
                retry=RetryDisposition.RETRY_LATER,
                key=KeyDisposition.UNCHANGED,
                diagnostic="Per-user provider rate limit rejected request",
            )
            return

        use_case = AgentRequestUseCase()
        if first_text_deadline is None:
            first_text_deadline = _deadline_after(request.first_text_timeout_seconds)
        model_deadline = first_text_deadline
        status_mgr = get_key_status_manager()
        model_queue = list(model_plan or request.models)
        attempted_models: set[str] = set()
        overall_had_transient = False
        last_failure: StreamFailed | None = None
        primary_attempt = True
        _VERTEX_KH = "__vertex_ai__"

        def _failure_category(failure: StreamFailed) -> str:
            return {
                KeyDisposition.INVALID: "permanent",
                KeyDisposition.EXHAUSTED: "quota",
                KeyDisposition.RATE_LIMITED: "rate_limit",
                KeyDisposition.TRANSIENT_FAILURE: "transient",
                KeyDisposition.UNCHANGED: "transient",
            }[failure.key]

        async def _record_success(key_data: dict, model_name: str) -> None:
            key_hash = key_data["key_hash"]
            try:
                if (
                    key_hash != _VERTEX_KH
                    and not is_openai_model(model_name)
                    and not is_opencode_model(model_name)
                    and not is_freetheai_model(model_name)
                ):
                    async with asyncio.timeout(_remaining_timeout(first_text_deadline)):
                        await status_mgr.record_success(key_hash, model_name)
            except Exception as exc:
                logging.debug("Non-critical typed-stream stats update failed: %s", exc)

        async def _record_failure(
            key_data: dict,
            model_name: str,
            failure: StreamFailed,
        ) -> str:
            if failure.key is KeyDisposition.UNCHANGED:
                return "unchanged"
            category = _failure_category(failure)
            key_hash = key_data["key_hash"]
            try:
                if key_hash == _VERTEX_KH:
                    from app.providers.gemini import report_vertex_error

                    report_vertex_error(RuntimeError(failure.diagnostic))
                elif is_openai_model(model_name):
                    from app.agent_use_cases import suspend_openai_key

                    suspend_openai_key(key_hash, category)
                elif not is_opencode_model(model_name) and not is_freetheai_model(model_name):
                    async with asyncio.timeout(_remaining_timeout(model_deadline)):
                        await status_mgr.suspend_key(
                            key_hash,
                            model_name,
                            category,
                            _safe_health_diagnostic(failure.diagnostic),
                        )
            except Exception as exc:
                logging.warning("Failed to apply typed-stream key disposition: %s", exc)
            return category

        async def _record_winner_health(
            winner_key: dict, model_name: str, failures: list[tuple[dict, StreamFailed]]
        ) -> None:
            try:
                async with asyncio.timeout(KEY_HEALTH_UPDATE_TIMEOUT_SECONDS):
                    for key_data, failure in failures:
                        await _record_failure(key_data, model_name, failure)
                    await _record_success(winner_key, model_name)
            except TimeoutError:
                logging.debug("Typed-stream winner key-health update exceeded its best-effort budget")

        def _first_text_timeout(model_name: str, race_id: str, *, timeout_seconds: float | None = None) -> StreamFailed:
            from app.observability.events import emit

            emit(
                "provider.race_timed_out",
                level="warning",
                operation="provider.request",
                race_id=race_id,
                actual_model=model_name,
                reason_code=ErrorCode.TIMEOUT.value,
                timeout_seconds=request.first_text_timeout_seconds if timeout_seconds is None else timeout_seconds,
                route_timeout_seconds=request.first_text_timeout_seconds,
            )
            return StreamFailed(
                code=ErrorCode.TIMEOUT,
                phase=FailurePhase.BEFORE_TEXT,
                retry=RetryDisposition.TRY_NEXT_KEY,
                key=KeyDisposition.UNCHANGED,
                diagnostic="Provider model deadline expired before first text",
            )

        while model_queue:
            preferred_model = model_queue.pop(0)
            if asyncio.get_running_loop().time() >= first_text_deadline:
                last_failure = _first_text_timeout(preferred_model, uuid.uuid4().hex)
                overall_had_transient = True
                break
            if preferred_model in attempted_models:
                continue
            attempted_models.add(preferred_model)

            has_configured_backup = (
                request.route_strategy == "sequential"
                and request.workload is Workload.INTERACTIVE
                and not request.allow_deferred
                and bool(model_queue)
                and not request.recovers_transient_errors
            )
            model_deadline = first_text_deadline
            model_timeout_seconds = _remaining_timeout(model_deadline)

            failed_keys: set[str] = set()
            model_had_transient = False
            model_all_permanent = True
            resolution_status: str | None = None
            key_attempt_limit = max_key_attempts or 2 * request.key_attempt_rounds
            remaining_key_attempts = key_attempt_limit

            for attempt in range(2 * request.key_attempt_rounds):
                if remaining_key_attempts <= 0 or asyncio.get_running_loop().time() >= model_deadline:
                    break
                keys_to_race: list[dict] = []
                resolved_model: str | None = None
                race_id = uuid.uuid4().hex
                racing_primary = (
                    primary_attempt
                    and primary_key_race
                    and request.allow_key_race
                    and not is_openai_model(preferred_model)
                    and preferred_model == request.models[0]
                )
                key_count = min(2 if racing_primary else 1, remaining_key_attempts)

                try:
                    async with asyncio.timeout(_remaining_timeout(model_deadline)):
                        for _race_idx in range(key_count):
                            if resolved_model is not None and resolved_model != preferred_model:
                                break
                            excluded = failed_keys | {key["key_hash"] for key in keys_to_race}
                            if (
                                resolved_model is not None
                                or not enable_model_fallback
                                or not request.allow_model_fallback
                            ):
                                key_data, model_used, resolution_status = await use_case.resolve_exact_ai_request(
                                    resolved_model or preferred_model, excluded_key_hashes=excluded
                                )
                            else:
                                key_data, model_used, resolution_status = await use_case.resolve_ai_request(
                                    preferred_model, use_openrouter=None, excluded_key_hashes=excluded
                                )
                            if not key_data or not model_used:
                                break
                            keys_to_race.append(key_data)
                            resolved_model = model_used

                        if resolved_model is not None and resolved_model != request.models[0]:
                            racing_primary = False
                            key_count = 1
                        vertex_model = resolved_model or preferred_model
                        if "gemini-3.1-flash-lite" in vertex_model:
                            from app.providers.gemini import is_vertex_client_available

                            if is_vertex_client_available() and _VERTEX_KH not in failed_keys:
                                vertex_key = {"api_key": "vertex", "key_hash": _VERTEX_KH}
                                if key_count == 2:
                                    keys_to_race = [*keys_to_race[:1], vertex_key]
                                    resolved_model = vertex_model
                                elif not keys_to_race or failed_keys:
                                    keys_to_race = [vertex_key]
                                    resolved_model = vertex_model

                        if keys_to_race and resolved_model:
                            reserved_keys: list[dict] = []
                            for key_data in keys_to_race:
                                key_hash = key_data["key_hash"]
                                if key_hash == _VERTEX_KH:
                                    reserved_keys.append(key_data)
                                    continue
                                try:
                                    reserved = await use_case.reserve_key_usage(key_hash, resolved_model, None)
                                except Exception as exc:
                                    logging.warning(
                                        "Typed stream RPD reservation failed key=%s… model=%s: %s",
                                        key_hash[:8],
                                        resolved_model,
                                        exc,
                                    )
                                    reserved = False
                                if reserved:
                                    reserved_keys.append(key_data)
                                else:
                                    failed_keys.add(key_hash)
                                    from app.repos.keys import reserve_available_gemini_key

                                    replacement = await reserve_available_gemini_key(
                                        resolved_model,
                                        excluded_hashes=failed_keys
                                        | {candidate["key_hash"] for candidate in keys_to_race}
                                        | {candidate["key_hash"] for candidate in reserved_keys},
                                    )
                                    if replacement:
                                        reserved_keys.append(replacement)
                            keys_to_race = reserved_keys

                except TimeoutError:
                    last_failure = _first_text_timeout(
                        resolved_model or preferred_model, race_id, timeout_seconds=model_timeout_seconds
                    )
                    model_had_transient = True
                    model_all_permanent = False
                    break

                if not keys_to_race or not resolved_model:
                    if resolution_status == "decryption_failed":
                        last_failure = StreamFailed(
                            code=ErrorCode.DECRYPTION_FAILED,
                            phase=FailurePhase.BEFORE_TEXT,
                            retry=RetryDisposition.DO_NOT_RETRY,
                            key=KeyDisposition.UNCHANGED,
                            diagnostic="Provider key decryption failed during routing",
                        )
                    elif last_failure is None:
                        last_failure = StreamFailed(
                            code=ErrorCode.KEYS_EXHAUSTED,
                            phase=FailurePhase.BEFORE_TEXT,
                            retry=RetryDisposition.RETRY_LATER,
                            key=KeyDisposition.EXHAUSTED,
                            diagnostic=f"No usable keys resolved for {preferred_model}",
                        )
                    break

                model_used = resolved_model
                racing_primary &= model_used == request.models[0]
                logging.info(
                    "Typed stream route: model=%s keys=%s attempt=%d/%d",
                    model_used,
                    [key["key_hash"][:8] for key in keys_to_race],
                    attempt + 1,
                    key_attempt_limit,
                )

                queue: asyncio.Queue[tuple[int, GenerationEvent | None, BaseException | None, bool]] = asyncio.Queue()
                race_keys = dict(enumerate(keys_to_race))

                async def _race_provider(
                    idx: int,
                    key_data: dict,
                    *,
                    race_model: str,
                    requested_model: str,
                    attempt_number: int,
                    provider_race_id: str,
                    race_queue: asyncio.Queue[tuple[int, GenerationEvent | None, BaseException | None, bool]],
                    attempt_limit: int = key_attempt_limit,
                ) -> None:
                    terminal: GenerationEvent | None = None
                    try:
                        provider = get_provider_for_model(race_model, key_data["api_key"])
                        observed_events = observe_provider_stream(
                            provider.stream(request, model_name=race_model),
                            provider=getattr(provider, "provider_name", _provider_label(race_model, None)),
                            requested_model=requested_model,
                            actual_model=race_model,
                            key_reference=(
                                None
                                if key_data["key_hash"] == _VERTEX_KH
                                else register_provider_credential(key_data["api_key"])
                            ),
                            attempt_number=attempt_number,
                            max_attempts=attempt_limit,
                            race_id=provider_race_id,
                            key_source=key_data.get("source"),
                            requested_service_tier=request.service_tier.value if is_openai_model(race_model) else None,
                        )
                        async with aclosing(observed_events):
                            async for event in observed_events:
                                if terminal is not None:
                                    raise ProviderStreamProtocolError(
                                        f"{provider.provider_name} emitted an event after terminal"
                                    )
                                if isinstance(event, TextDelta):
                                    race_queue.put_nowait((idx, event, None, False))
                                elif is_terminal_event(event):
                                    terminal = event
                                else:
                                    raise ProviderStreamProtocolError(
                                        f"Unsupported provider event: {type(event).__name__}"
                                    )
                        if terminal is None:
                            raise ProviderStreamProtocolError(f"{provider.provider_name} ended without terminal event")
                        race_queue.put_nowait((idx, terminal, None, False))
                    except asyncio.CancelledError:
                        raise
                    except BaseException as provider_error:
                        race_queue.put_nowait((idx, None, provider_error, False))
                    finally:
                        race_queue.put_nowait((idx, None, None, True))

                async def run_key(
                    index: int,
                    *,
                    candidates: dict[int, dict] = race_keys,
                    race_model: str = model_used,
                    requested_model: str = preferred_model,
                    attempt_number: int = attempt + 1,
                    provider_race_id: str = race_id,
                    race_queue: asyncio.Queue = queue,
                ) -> None:
                    await _race_provider(
                        index,
                        candidates[index],
                        race_model=race_model,
                        requested_model=requested_model,
                        attempt_number=attempt_number,
                        provider_race_id=provider_race_id,
                        race_queue=race_queue,
                    )

                tasks = [asyncio.create_task(run_key(index)) for index in range(len(keys_to_race))]
                remaining_key_attempts -= len(tasks)
                primary_attempt = False
                winner_idx: int | None = None
                late_key_losers: set[int] = set()
                pre_text_terminals: dict[int, GenerationEvent] = {}
                race_timeout: StreamFailed | None = None
                done: set[int] = set()
                next_model_failure: tuple[int, StreamFailed] | None = None

                def live_key_count(
                    candidates: dict[int, dict] = race_keys,
                    terminals: dict[int, GenerationEvent] = pre_text_terminals,
                    finished: set[int] = done,
                ) -> int:
                    return sum(index not in terminals and index not in finished for index in candidates)

                hedge_deadline = asyncio.get_running_loop().time() + min(
                    KEY_RACE_HEDGE_DELAY_SECONDS, request.key_hedge_delay_seconds
                )
                rolling_recovery = request.recovers_transient_errors and request.allow_key_race
                parallel_key_limit = key_attempt_limit if allow_key_hedge else (2 if primary_key_race else 1)
                initial_key_slots = len(keys_to_race)
                reserve_phase = (
                    _ReservePhase.WAITING
                    if remaining_key_attempts > 0
                    and (
                        (racing_primary and allow_key_hedge)
                        or (rolling_recovery and live_key_count() < parallel_key_limit)
                    )
                    else _ReservePhase.DISABLED
                )
                health_task: asyncio.Task[None] | None = None
                winner_finished = False

                async def run_reserve(
                    index: int,
                    reason_code: str,
                    *,
                    candidates: dict[int, dict] = race_keys,
                    excluded_keys: set[str] = failed_keys,
                    race_model: str = model_used,
                    deadline: float = model_deadline,
                    provider_race_id: str = race_id,
                    attempt_number: int = attempt + 1,
                    race_tasks: list[asyncio.Task[None]] = tasks,
                    done_indices: set[int] = done,
                    race_queue: asyncio.Queue = queue,
                    run: Callable[[int], Awaitable[None]] = run_key,
                    rolling: bool = rolling_recovery,
                    live: Callable[[], int] = live_key_count,
                    parallel_limit: int = parallel_key_limit,
                ) -> None:
                    nonlocal remaining_key_attempts, reserve_phase, hedge_deadline
                    started = False
                    try:
                        while True:
                            excluded = excluded_keys | {key["key_hash"] for key in candidates.values()}
                            key_data, backup_model, _ = await use_case.resolve_exact_ai_request(
                                race_model, excluded_key_hashes=excluded
                            )
                            if not key_data or backup_model != race_model:
                                return
                            reserved = await use_case.reserve_key_usage(key_data["key_hash"], race_model, None)
                            if reserved:
                                break
                            if not rolling:
                                return
                            excluded_keys.add(key_data["key_hash"])
                        if asyncio.get_running_loop().time() >= deadline:
                            return
                        candidates[index] = key_data
                        remaining_key_attempts -= 1
                        from app.observability.events import emit

                        emit(
                            "provider.race_hedge_started",
                            operation="provider.request",
                            race_id=provider_race_id,
                            actual_model=race_model,
                            attempt_number=attempt_number,
                            active_attempts=sum(not task.done() for task in race_tasks),
                            reason_code=reason_code,
                        )
                        started = True
                        reserve_phase = (
                            _ReservePhase.WAITING
                            if rolling and remaining_key_attempts > 0 and live() < parallel_limit
                            else _ReservePhase.DISABLED
                        )
                        hedge_deadline = asyncio.get_running_loop().time() + min(
                            KEY_RACE_HEDGE_DELAY_SECONDS, request.key_hedge_delay_seconds
                        )
                        race_queue.put_nowait((index, None, None, False))
                        await run(index)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        if started:
                            raise
                        logging.warning("Typed stream reserve-key resolution or usage reservation failed")
                    finally:
                        if not started:
                            reserve_phase = (
                                _ReservePhase.WAITING
                                if rolling and remaining_key_attempts > 0 and live() < parallel_limit
                                else _ReservePhase.EXHAUSTED
                            )
                            hedge_deadline = asyncio.get_running_loop().time() + min(
                                KEY_RACE_HEDGE_DELAY_SECONDS, request.key_hedge_delay_seconds
                            )
                            race_queue.put_nowait((index, None, None, True))

                def start_reserve(
                    reason_code: str = "soft_wait",
                    race_tasks: list[asyncio.Task[None]] = tasks,
                    reserve: Callable[[int, str], Coroutine[Any, Any, None]] = run_reserve,
                    live: Callable[[], int] = live_key_count,
                    parallel_limit: int = parallel_key_limit,
                    recovering: bool = rolling_recovery,
                    candidates: dict[int, dict] = race_keys,
                    dispatch_limit: int = len(race_keys) + remaining_key_attempts,
                ) -> None:
                    nonlocal reserve_phase
                    if (
                        recovering
                        and reserve_phase is _ReservePhase.DISABLED
                        and len(candidates) < dispatch_limit
                        and live() < parallel_limit
                    ):
                        reserve_phase = _ReservePhase.WAITING
                    if reserve_phase is not _ReservePhase.WAITING:
                        return
                    reserve_phase = _ReservePhase.PREPARING
                    race_tasks.append(asyncio.create_task(reserve(len(race_tasks), reason_code)))

                try:
                    while winner_idx is None and (live_key_count() or reserve_phase is _ReservePhase.PREPARING):
                        try:
                            deadline = (
                                min(model_deadline, hedge_deadline)
                                if reserve_phase is _ReservePhase.WAITING
                                else model_deadline
                            )
                            race_idx, race_event, race_error, race_done = await asyncio.wait_for(
                                queue.get(), timeout=_remaining_timeout(deadline)
                            )
                        except TimeoutError:
                            if (
                                reserve_phase is _ReservePhase.WAITING
                                and hedge_deadline < model_deadline
                                and asyncio.get_running_loop().time() < model_deadline
                            ):
                                start_reserve()
                                continue
                            timeout_failure = _first_text_timeout(
                                model_used, race_id, timeout_seconds=model_timeout_seconds
                            )
                            race_timeout = timeout_failure
                            for index in race_keys:
                                pre_text_terminals.setdefault(index, timeout_failure)
                            break
                        if race_done:
                            done.add(race_idx)
                            continue
                        if race_error is not None:
                            raise race_error
                        if race_event is None:
                            if rolling_recovery and live_key_count() < initial_key_slots:
                                start_reserve("key_slot_available")
                            continue
                        assert race_event is not None
                        if isinstance(race_event, TextDelta):
                            winner_idx = race_idx
                            record_race_outcome(model_used, "winner", kind="key")
                            first_delta = race_event
                            break
                        if isinstance(race_event, StreamFailed) and race_event.phase is FailurePhase.AFTER_TEXT:
                            raise ProviderStreamProtocolError("Provider reported AFTER_TEXT before text")
                        if (
                            isinstance(race_event, StreamFailed)
                            and race_event.retry is not RetryDisposition.TRY_NEXT_KEY
                        ):
                            if race_event.retry is RetryDisposition.TRY_NEXT_MODEL:
                                next_model_failure = (race_idx, race_event)
                                break
                            await _record_failure(race_keys[race_idx], model_used, race_event)
                            yield race_event
                            return
                        pre_text_terminals[race_idx] = race_event
                        if rolling_recovery:
                            start_reserve(
                                race_event.code.value
                                if isinstance(race_event, StreamFailed)
                                else ErrorCode.EMPTY_RESPONSE.value
                            )

                    if next_model_failure is not None:
                        failure_index, last_failure = next_model_failure
                        await _record_failure(race_keys[failure_index], model_used, last_failure)
                        model_all_permanent = False
                        break

                    if winner_idx is None:
                        deferred = next(
                            (event for event in pre_text_terminals.values() if isinstance(event, StreamDeferred)),
                            None,
                        )
                        if deferred is not None:
                            yield deferred
                            return

                        for index, key_data in race_keys.items():
                            terminal = pre_text_terminals.get(index)
                            if isinstance(terminal, StreamCompleted):
                                terminal = StreamFailed(
                                    code=ErrorCode.EMPTY_RESPONSE,
                                    phase=FailurePhase.BEFORE_TEXT,
                                    retry=RetryDisposition.TRY_NEXT_KEY,
                                    key=KeyDisposition.TRANSIENT_FAILURE,
                                    diagnostic="Raced provider completed without visible text",
                                    route=terminal.route,
                                )
                            if not isinstance(terminal, StreamFailed):
                                terminal = StreamFailed(
                                    code=ErrorCode.EMPTY_RESPONSE,
                                    phase=FailurePhase.BEFORE_TEXT,
                                    retry=RetryDisposition.TRY_NEXT_KEY,
                                    key=KeyDisposition.TRANSIENT_FAILURE,
                                    diagnostic="Raced provider ended without visible text",
                                )
                            failed_keys.add(key_data["key_hash"])
                            category = await _record_failure(
                                key_data,
                                model_used,
                                terminal,
                            )
                            model_had_transient |= category == "transient" or terminal.code is ErrorCode.TIMEOUT
                            model_all_permanent &= category == "permanent"
                            last_failure = terminal
                        if race_timeout is not None:
                            last_failure = race_timeout
                            model_had_transient = True
                            model_all_permanent = False
                        if has_configured_backup and any(
                            isinstance(terminal, StreamFailed) and terminal.code is ErrorCode.OVERLOADED
                            for terminal in pre_text_terminals.values()
                        ):
                            break
                        continue

                    for index, task in enumerate(tasks):
                        if index != winner_idx:
                            task.cancel()
                    winner_key = race_keys[winner_idx]
                    health_task = asyncio.create_task(
                        _record_winner_health(
                            winner_key,
                            model_used,
                            [
                                (race_keys[index], terminal)
                                for index, terminal in pre_text_terminals.items()
                                if isinstance(terminal, StreamFailed)
                            ],
                        )
                    )
                    idle_deadline = _deadline_after(request.stream_idle_timeout_seconds)
                    yield first_delta

                    while True:
                        try:
                            winner_event = (
                                queue.get_nowait()
                                if not queue.empty()
                                else await asyncio.wait_for(queue.get(), timeout=_remaining_timeout(idle_deadline))
                            )
                        except TimeoutError:
                            yield StreamFailed(
                                code=ErrorCode.TIMEOUT,
                                phase=FailurePhase.AFTER_TEXT,
                                retry=RetryDisposition.DO_NOT_RETRY,
                                key=KeyDisposition.UNCHANGED,
                                diagnostic="Winning provider stalled after visible text",
                            )
                            return
                        winner_event_idx, terminal_event, winner_error, is_done = winner_event
                        if winner_event_idx != winner_idx:
                            if isinstance(terminal_event, TextDelta) and winner_event_idx not in late_key_losers:
                                late_key_losers.add(winner_event_idx)
                                record_race_outcome(model_used, "late_loser", kind="key")
                            continue
                        if winner_error is not None:
                            raise winner_error
                        if is_done:
                            raise ProviderStreamProtocolError("Winning provider ended before terminal delivery")
                        assert terminal_event is not None
                        if isinstance(terminal_event, TextDelta):
                            idle_deadline = _deadline_after(request.stream_idle_timeout_seconds)
                            yield terminal_event
                            continue
                        if isinstance(terminal_event, StreamDeferred):
                            raise ProviderStreamProtocolError("Winning provider deferred after visible text")
                        if (
                            isinstance(terminal_event, StreamFailed)
                            and terminal_event.phase is not FailurePhase.AFTER_TEXT
                        ):
                            raise ProviderStreamProtocolError("Winning provider reported BEFORE_TEXT after text")
                        winner_finished = True
                        yield terminal_event
                        return
                finally:
                    for task in tasks:
                        if not task.done() and not task.cancelling():
                            task.cancel()
                    if (
                        health_task is not None
                        and not winner_finished
                        and not health_task.done()
                        and not health_task.cancelling()
                    ):
                        health_task.cancel()
                    await drain_provider_tasks([*tasks, *([health_task] if health_task is not None else [])])

            overall_had_transient |= model_had_transient

            if enable_model_fallback and is_opencode_model(preferred_model):
                gemini_fallback = _opencode_gemini_fallback(preferred_model)
                if gemini_fallback not in attempted_models and gemini_fallback not in model_queue:
                    model_queue.append(gemini_fallback)

            if enable_model_fallback and model_had_transient:
                transient_fallback = self._pick_transient_fallback_model(
                    preferred_model,
                    None,
                )
                if (
                    transient_fallback
                    and transient_fallback not in attempted_models
                    and transient_fallback not in model_queue
                ):
                    model_queue.append(transient_fallback)

            if (
                enable_model_fallback
                and not is_openai_model(preferred_model)
                and model_all_permanent
                and last_failure is not None
            ):
                for fallback in _ordered_gemini_fallback_models(preferred_model):
                    if fallback not in attempted_models and fallback not in model_queue:
                        model_queue.append(fallback)

        if (
            request.allow_deferred
            and request.workload is not Workload.DEFERRED_RETRY
            and scope.user_id
            and scope.chat_id
            and scope.privacy_epoch is not None
            and scope.operation_id
            and overall_had_transient
        ):
            from app.queue_contracts import QueueAdmissionUnconfirmed

            try:
                from app.deferred_response import enqueue_deferred_generation

                task_id = await enqueue_deferred_generation(
                    user_id=scope.user_id,
                    chat_id=scope.chat_id,
                    history=deferred_history_from_request(request),
                    model_name=request.models[0],
                    system_instruction=request.system_instruction,
                    expected_epoch=scope.privacy_epoch,
                    operation_id=scope.operation_id,
                )
                if task_id:
                    yield StreamDeferred(task_id=task_id)
                    return
            except QueueAdmissionUnconfirmed as exc:
                if exc.task_id:
                    yield StreamDeferred(task_id=exc.task_id, admission_uncertain=True)
                    return
                raise
            except Exception as exc:
                logging.warning("Typed deferred queue fallback failed: %s", exc)

        if last_failure is not None:
            if last_failure.retry is RetryDisposition.TRY_NEXT_MODEL:
                yield last_failure
                return
            yield StreamFailed(
                code=last_failure.code,
                phase=FailurePhase.BEFORE_TEXT,
                retry=(RetryDisposition.RETRY_LATER if overall_had_transient else RetryDisposition.DO_NOT_RETRY),
                key=last_failure.key,
                diagnostic=last_failure.diagnostic,
                route=last_failure.route,
                error_id=last_failure.error_id,
            )
            return

        yield StreamFailed(
            code=ErrorCode.KEYS_EXHAUSTED,
            phase=FailurePhase.BEFORE_TEXT,
            retry=RetryDisposition.RETRY_LATER,
            key=KeyDisposition.EXHAUSTED,
            diagnostic="All provider routes exhausted without a terminal response",
        )

    def _pick_transient_fallback_model(
        self,
        failed_model: str,
        use_openrouter: bool | None,
    ) -> str | None:
        """Pick a lighter fallback model for transient (503) errors.

        Maps heavy models to their lite counterparts. Returns None if
        the failed model is already the lightest available.
        """
        if is_openai_model(failed_model):
            return None

        _GEMINI_CASCADE = {
            GEMINI_GROUNDING_MODEL: GEMINI_GROUNDING_FALLBACK_MODEL,
        }

        if is_opencode_model(failed_model):
            gemini_fallback = _opencode_gemini_fallback(failed_model)
            if gemini_fallback in _runtime_gemini_models():
                return gemini_fallback
            return None

        is_or = (
            use_openrouter
            if use_openrouter is not None
            else ("/" in failed_model and not is_opencode_model(failed_model))
        )
        if is_or:
            return None

        gemini_failed_model = normalize_gemini_runtime_model(failed_model)
        fallback = _GEMINI_CASCADE.get(gemini_failed_model)
        if fallback is None:
            ordered_fallbacks = _ordered_gemini_fallback_models(gemini_failed_model)
            fallback = ordered_fallbacks[0] if ordered_fallbacks else None
        if fallback:
            if fallback in (GEMINI_GROUNDING_FALLBACK_MODEL,):
                return fallback
            return fallback

        return None

    async def _try_model_fallback(
        self,
        failed_model: str,
        history: list,
        system_instruction: str | None,
        user_id: int | None,
        chat_id: int | None,
        use_openrouter: bool | None,
        use_case,
        status_mgr,
        *,
        on_model_used: Callable[[str], None] | None = None,
    ) -> tuple[str, int | None] | None:
        """Try fallback models when all keys fail with permanent errors for one model.

        Returns (response_text, token_count) on success, or None if no fallback works.
        """
        from app.errors import is_error_message

        _is_or = (
            use_openrouter
            if use_openrouter is not None
            else ("/" in failed_model and not is_opencode_model(failed_model))
        )

        fallback_models = _ordered_gemini_fallback_models(failed_model)

        for fallback_model in fallback_models:
            if fallback_model == failed_model:
                continue

            key_data, model_used, _ = await use_case.resolve_ai_request(
                fallback_model,
                use_openrouter=use_openrouter,
            )
            if not key_data:
                continue

            logging.info(
                "Model fallback: trying %s instead of %s (all keys rejected by API for original model)",
                fallback_model,
                failed_model,
            )

            try:
                reserved = await use_case.reserve_key_usage(
                    key_data["key_hash"],
                    model_used,
                    use_openrouter,
                )
            except Exception as exc:
                logging.warning("Model fallback RPD reservation failed: %s", exc)
                reserved = False
            if not reserved:
                if is_gemini_chat_model_id(model_used):
                    from app.repos.keys import reserve_available_gemini_key

                    key_data = await reserve_available_gemini_key(model_used, excluded_hashes={key_data["key_hash"]})
                    if not key_data:
                        continue
                else:
                    continue

            reference = register_provider_credential(key_data["api_key"])
            _log_key_request(reference, model_used, use_openrouter)
            response_text, token_count = await use_case.get_ai_response(
                key_data["api_key"],
                history,
                model_used,
                system_instruction,
                user_id,
                chat_id,
                use_openrouter,
                provider_max_retries=1,
            )

            if response_text and not is_error_message(response_text):
                logging.info(
                    "Model fallback succeeded: %s → %s",
                    failed_model,
                    model_used,
                )
                try:
                    await status_mgr.record_success(key_data["key_hash"], model_used)
                except Exception as e:
                    logging.debug("Non-critical: record_success failed: %s", e)
                _log_key_answered(reference, model_used, use_openrouter, token_count)
                if on_model_used is not None:
                    on_model_used(model_used)
                return response_text, token_count

            logging.warning(
                "Model fallback %s also failed (reason=%s)",
                fallback_model,
                (extract_error_code(response_text or "") or ErrorCode.GENERIC).value,
            )

        return None


_provider_router: ProviderRouter | None = None


def get_provider_router() -> ProviderRouter:
    """Get the singleton ProviderRouter instance."""
    global _provider_router
    if _provider_router is None:
        _provider_router = ProviderRouter()
    return _provider_router


async def get_ai_response(
    api_key: str,
    history: list[dict[str, Any]],
    model_name: str,
    system_instruction: str | None = None,
    user_id: int | None = None,
    chat_id: int | None = None,
    max_retries: int = 3,
) -> tuple[str, int | None]:
    """
    Unified entry point for AI responses.

    Automatically selects the appropriate provider based on model name.
    Returns tuple (response_text, token_count) for backwards compatibility.

    Args:
        api_key: API key for the provider
        history: Message history
        model_name: Model identifier (Gemini or OpenRouter format)
        system_instruction: Optional system prompt
        user_id: User ID for logging
        chat_id: Chat ID for logging
        max_retries: Maximum retry attempts

    Returns:
        Tuple of (response_text, token_count)
    """
    from app.providers.base import get_provider_for_model

    provider = get_provider_for_model(model_name, api_key)

    response = await provider.get_response(
        history=history,
        model_name=model_name,
        system_instruction=system_instruction,
        user_id=user_id,
        chat_id=chat_id,
        max_retries=max_retries,
    )

    return response.text, response.token_count if response.success else None
