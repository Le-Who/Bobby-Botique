"""OpenRouter AI provider — self-contained execution logic."""

import asyncio
import base64
import logging
from typing import Any

import httpx
from google.genai.errors import APIError
from PIL import Image

from app.errors import ErrorCode, classify_error_from_exception, tag_error
from app.metrics import metrics_collector
from app.observability.provider_events import record_provider_exception, record_provider_validation_failure
from app.observability.redaction import register_provider_credential, sanitize_event
from app.observability.schema import ExceptionEvidence, fingerprint
from app.providers.base import AIResponse, BaseAIProvider
from app.providers.http_stream_policy import status_failure, stream_failure
from app.providers.sse import json_sse_events
from app.providers.stream_types import (
    FailurePhase,
    FinishReason,
    GenerationRequest,
    GroundingReport,
    KeyDisposition,
    ProviderKind,
    RetryDisposition,
    RouteUsed,
    StreamCompleted,
    ThinkingLevel,
    TokenUsage,
    VisibleTextBuffer,
)
from app.providers.typed_payloads import anthropic_messages_payload, openai_messages
from app.request_context import get_request_id
from app.utils.api_logger import api_logger
from app.utils.image_utils import TaggedImage, save_image_as_bytes
from app.utils.network import NetworkErrorHandler

_openrouter_http_client: httpx.AsyncClient | None = NetworkErrorHandler.create_robust_http_client()


def _optional_int_item(source: dict[str, Any], name: str) -> int | None:
    value = source.get(name)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


async def close_http_clients() -> None:
    """Close module-level HTTP clients on shutdown (prevents resource warnings)."""
    global _openrouter_http_client
    if _openrouter_http_client is not None:
        await _openrouter_http_client.aclose()
        _openrouter_http_client = None
        logging.info("OpenRouter HTTP client closed")


class OpenRouterProvider(BaseAIProvider):
    """OpenRouter AI provider — self-contained execution logic.

    Subclasses may override ``_get_url()``, ``_get_headers()``, and
    ``_strip_model_prefix()`` to adapt this class to other OpenAI-compatible
    endpoints (e.g. OpencodeGoProvider).
    """

    provider_name = "openrouter"

    def __init__(self, api_key: str):
        super().__init__(api_key)
        self._key_reference = register_provider_credential(self.api_key)

    def _safe_diagnostic(self, value: str) -> str:
        """Remove the selected credential before any diagnostic length bound."""
        scrubbed = value.replace(self.api_key, "[redacted]")
        return str(sanitize_event({"diagnostic": scrubbed})["diagnostic"])[:500]

    def _provider_kind(self) -> ProviderKind:
        if self.provider_name == "opencode":
            return ProviderKind.OPENCODE
        if self.provider_name == "freetheai":
            return ProviderKind.FREETHEAI
        return ProviderKind.OPENROUTER

    def _messages_stream_limit(self, model_name: str) -> int | None:
        return None

    def _get_url_for_model(self, model_name: str) -> str:
        return self._get_url()

    def _get_headers_for_model(self, model_name: str) -> dict[str, str]:
        return self._get_headers()

    async def stream(self, request: GenerationRequest, *, model_name: str):
        route = RouteUsed(self._provider_kind(), request.models[0], model_name)
        limit = self._messages_stream_limit(model_name)
        is_messages = limit is not None
        payload: dict[str, Any]
        if limit is None:
            messages = await openai_messages(request)
        else:
            payload = await anthropic_messages_payload(
                request, api_model=self._strip_model_prefix(model_name), max_tokens=limit
            )
            messages = payload["messages"]
        if not messages:
            record_provider_validation_failure(
                provider=self.provider_name,
                requested_model=route.requested_model,
                actual_model=model_name,
                key_reference=self._key_reference,
                validation_code="empty_messages",
            )
            diagnostic = "Opencode message" if is_messages else "OpenAI-compatible message"
            yield stream_failure(
                route,
                False,
                ErrorCode.INVALID_REQUEST,
                f"{diagnostic} conversion produced no messages",
                RetryDisposition.DO_NOT_RETRY,
                KeyDisposition.UNCHANGED,
            )
            return
        client = _openrouter_http_client
        if client is None:
            source = "Opencode" if is_messages else "OpenRouter"
            yield stream_failure(
                route,
                False,
                ErrorCode.NETWORK,
                f"{source} HTTP client is not initialized",
                RetryDisposition.RETRY_LATER,
                KeyDisposition.UNCHANGED,
            )
            return
        if is_messages:
            payload["stream"] = True
        else:
            level = request.thinking_level
            thinking = level.value if level is not None and level is not ThinkingLevel.AUTO else None
            payload = {
                "model": self._strip_model_prefix(model_name),
                "messages": messages,
                "stream": True,
                "stream_options": {"include_usage": True},
            }
            payload.update(self._extra_payload_params(model_name, thinking))
        text_emitted = False
        finish_reason = FinishReason.from_raw(None)
        usage = TokenUsage()
        text_buffer = VisibleTextBuffer()
        try:
            await metrics_collector.record_api_call(self.provider_name, model_name)
            async with client.stream(
                "POST",
                self._get_url_for_model(model_name) if is_messages else self._get_url(),
                json=payload,
                headers=self._get_headers_for_model(model_name) if is_messages else self._get_headers(),
                timeout=request.provider_timeout_seconds,
            ) as response:
                response.raise_for_status()
                if is_messages:
                    prompt_tokens: int | None = None
                    completion_tokens: int | None = None
                    cached_tokens: int | None = None
                    async for current_event, data in json_sse_events(response.aiter_bytes(), chat_completions=False):
                        event_type = current_event or data.get("type")
                        native_usage = data.get("usage")
                        if not isinstance(native_usage, dict):
                            message = data.get("message")
                            native_usage = message.get("usage") if isinstance(message, dict) else None
                        if isinstance(native_usage, dict):
                            value = native_usage.get("input_tokens")
                            if isinstance(value, int) and not isinstance(value, bool):
                                prompt_tokens = value
                            value = native_usage.get("output_tokens")
                            if isinstance(value, int) and not isinstance(value, bool):
                                completion_tokens = value
                            value = native_usage.get("cache_read_input_tokens")
                            if isinstance(value, int) and not isinstance(value, bool):
                                cached_tokens = value

                        if event_type == "content_block_delta":
                            delta = data.get("delta", {})
                            if isinstance(delta, dict) and delta.get("type") == "text_delta":
                                text = delta.get("text")
                                if isinstance(text, str) and (visible := text_buffer.push(text)) is not None:
                                    text_emitted = True
                                    yield visible
                        elif event_type == "message_delta":
                            delta = data.get("delta", {})
                            if isinstance(delta, dict) and delta.get("stop_reason"):
                                finish_reason = FinishReason.from_raw(str(delta["stop_reason"]))
                        elif event_type == "error":
                            error = data.get("error", {})
                            message = str(error.get("message", "")) if isinstance(error, dict) else str(error)
                            error_type = str(error.get("type", "")) if isinstance(error, dict) else ""
                            lowered = f"{error_type} {message}".lower()
                            if "rate" in lowered or "limit" in lowered:
                                code = ErrorCode.RATE_LIMIT
                                key = KeyDisposition.RATE_LIMITED
                            elif "overload" in lowered:
                                code = ErrorCode.OVERLOADED
                                key = KeyDisposition.TRANSIENT_FAILURE
                            else:
                                code = ErrorCode.GENERIC
                                key = KeyDisposition.TRANSIENT_FAILURE
                            yield stream_failure(
                                route, text_emitted, code, f"Opencode SSE error; reason={code.value}", key=key
                            )
                            return
                else:
                    async for _, data in json_sse_events(response.aiter_bytes(), chat_completions=True):
                        if "error" in data:
                            error = data["error"]
                            status = error.get("code") if isinstance(error, dict) else None
                            status = status if isinstance(status, int) and not isinstance(status, bool) else 0
                            yield status_failure(
                                route,
                                text_emitted,
                                status,
                                str(error),
                                f"OpenAI-compatible SSE error; status={status or 'unknown'}",
                                messages=False,
                                model_denied=self._is_model_access_denied,
                                embedded=True,
                            )
                            return

                        native_usage = data.get("usage")
                        if isinstance(native_usage, dict):
                            usage = TokenUsage(
                                prompt=_optional_int_item(native_usage, "prompt_tokens"),
                                completion=_optional_int_item(native_usage, "completion_tokens"),
                                total=_optional_int_item(native_usage, "total_tokens"),
                                cached=_optional_int_item(native_usage, "cached_tokens"),
                            )

                        choices = data.get("choices") or []
                        if not choices:
                            continue
                        choice = choices[0]
                        raw_finish = choice.get("finish_reason")
                        if raw_finish:
                            finish_reason = FinishReason.from_raw(str(raw_finish))
                        text = choice.get("delta", {}).get("content", "")
                        delta = text_buffer.push(text) if isinstance(text, str) else None
                        if delta is not None:
                            text_emitted = True
                            yield delta
            if is_messages and text_emitted:
                total = (
                    prompt_tokens + completion_tokens
                    if prompt_tokens is not None and completion_tokens is not None
                    else None
                )
                usage = TokenUsage(
                    prompt=prompt_tokens, completion=completion_tokens, total=total, cached=cached_tokens
                )
        except Exception as exc:
            error_id = record_provider_exception(
                ExceptionEvidence.capture(exc),
                provider=self.provider_name,
                model=model_name,
                key_reference=self._key_reference,
                failure_phase=(FailurePhase.AFTER_TEXT if text_emitted else FailurePhase.BEFORE_TEXT).value,
            )
            if isinstance(exc, httpx.HTTPStatusError):
                body = ""
                response_chars = None
                body_error_type = "none"
                try:
                    await exc.response.aread()
                    body = exc.response.text
                    response_chars = len(body)
                except Exception as body_error:
                    body_error_type = type(body_error).__name__
                status = exc.response.status_code
                prefix = "Opencode " if is_messages else ""
                diagnostic = (
                    f"{prefix}HTTP {status}; response_chars={response_chars}; body_error_type={body_error_type}"
                )
                yield status_failure(
                    route,
                    text_emitted,
                    status,
                    body,
                    diagnostic,
                    messages=is_messages,
                    model_denied=self._is_model_access_denied,
                    error_id=error_id,
                )
            else:
                yield stream_failure(
                    route,
                    text_emitted,
                    classify_error_from_exception(exc),
                    self._safe_diagnostic(f"{type(exc).__name__}: {exc}"),
                    error_id=error_id,
                )
            return
        if not text_emitted:
            source = "Opencode messages" if is_messages else "OpenAI-compatible"
            yield stream_failure(
                route, False, ErrorCode.EMPTY_RESPONSE, f"{source} stream completed without visible text"
            )
            return
        yield StreamCompleted(finish_reason, usage, GroundingReport(), route)

    def _is_model_access_denied(self, status: int, response_text: str) -> bool:
        """Allow compatible endpoints to distinguish model access from bad auth."""
        return False

    def _get_url(self) -> str:
        """Return the chat completions endpoint URL."""
        return "https://openrouter.ai/api/v1/chat/completions"

    def _get_headers(self) -> dict[str, str]:
        """Return request headers for this provider."""
        headers: dict[str, str] = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://t.me/gemaibotv2",
            "X-Title": "GeminiBot v2",
        }
        request_id = get_request_id()
        if request_id:
            headers["X-Request-ID"] = request_id
        return headers

    def _strip_model_prefix(self, model_name: str) -> str:
        """Strip any internal routing prefix before sending to the API.

        OpenRouter uses full slugs (e.g. ``stepfun/step-3.5-flash:free``),
        so no stripping is needed here.  Overridden by ``OpencodeGoProvider``
        to remove the ``opencode-go/`` prefix.
        """
        return model_name

    def _extra_payload_params(self, model_name: str, thinking_level: str | None) -> dict:
        """Extra OpenAI-compatible payload params (hook for subclasses).

        Base implementation returns an empty dict.
        OpencodeGoProvider overrides this to inject reasoning_effort for supporting models.
        """
        return {}

    def _build_http_error_tag(
        self,
        status: int,
        response_text: str,
        model_name: str,
    ) -> str:
        """Map provider HTTP errors to tagged user-facing messages."""
        if status == 429:
            return tag_error(
                ErrorCode.RATE_LIMIT,
                "⏱️ Превышен лимит запросов. Подождите немного.",
            )
        if status == 401:
            return tag_error(ErrorCode.INVALID_KEY, "🔑 Неверный API ключ. Проверьте настройки.")
        if status == 402:
            return tag_error(ErrorCode.QUOTA_EXCEEDED, "💳 Недостаточно средств на счету OpenRouter.")
        if status == 503:
            return tag_error(
                ErrorCode.OVERLOADED,
                "🔄 Сервер OpenRouter перегружен. Попробуйте позже.",
            )
        return tag_error(ErrorCode.GENERIC, f"❌ Ошибка API: {status}")

    async def _execute_request(
        self,
        history: list[dict[str, Any]],
        model_name: str,
        system_instruction: str | None,
        user_id: int | None,
        chat_id: int | None,
        timeout: float,
        thinking_level: str | None = None,
        *,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
    ) -> AIResponse:
        start_time = None

        try:
            start_time = api_logger.log_request(
                self.provider_name,
                model=model_name,
                key_reference=self._key_reference,
                transport="chat_completions",
            )

            messages = await self._build_messages(history, system_instruction)
            if not messages:
                msg = "Failed to create valid messages for OpenRouter API"
                logging.error(msg)
                await metrics_collector.record_error("openrouter_content_creation", msg)
                return AIResponse(
                    text=f"❌ {msg}",
                    token_count=0,
                    success=False,
                    error_message=msg,
                    provider=self.provider_name,
                    model=model_name,
                )

            url = self._get_url()
            headers = self._get_headers()
            api_model = self._strip_model_prefix(model_name)
            payload: dict = {"model": api_model, "messages": messages}
            payload.update(self._extra_payload_params(model_name, thinking_level))
            if tools:
                payload["tools"] = tools
                if tool_choice:
                    payload["tool_choice"] = tool_choice
            logging.debug(
                "%s: sending %d messages to %s (api_model=%s)",
                self.provider_name,
                len(messages),
                model_name,
                api_model,
            )

            try:
                if _openrouter_http_client is None:
                    raise RuntimeError("OpenRouter HTTP client not initialized")
                await metrics_collector.record_api_call(self.provider_name, model_name)
                response = await asyncio.wait_for(
                    _openrouter_http_client.post(url, json=payload, headers=headers),
                    timeout=90.0,
                )
                response.raise_for_status()
                response_data = response.json()
            except httpx.HTTPStatusError as e:
                return await self._handle_http_error(e, model_name, start_time, user_id, chat_id)
            except TimeoutError as error:
                self._record_legacy_error(error, model_name)
                msg = f"OpenRouter API request timed out for model {model_name}"
                logging.error(msg)
                await metrics_collector.record_error("openrouter_timeout", msg)
                self._log_failure(start_time, model_name, msg, user_id, chat_id)
                return AIResponse(
                    text=tag_error(
                        ErrorCode.TIMEOUT,
                        "⏰ Превышено время ожидания ответа от API. Попробуйте позже.",
                    ),
                    token_count=0,
                    success=False,
                    error_message=msg,
                    provider=self.provider_name,
                    model=model_name,
                )
            except (APIError, httpx.HTTPError) as e:
                self._record_legacy_error(e, model_name)
                msg = self._safe_diagnostic(f"OpenRouter API error: {type(e).__name__}: {e}")
                logging.error(msg)
                await metrics_collector.record_error("openrouter_api", msg)
                self._log_failure(start_time, model_name, msg, user_id, chat_id)
                return AIResponse(
                    text=tag_error(ErrorCode.GENERIC, f"❌ Ошибка API: {msg}"),
                    token_count=0,
                    success=False,
                    error_message=msg,
                    provider=self.provider_name,
                    model=model_name,
                )

            if not response_data or "choices" not in response_data or not response_data["choices"]:
                msg = "OpenRouter API returned invalid response"
                logging.error(msg)
                await metrics_collector.record_error("openrouter_invalid_response", msg)
                self._log_failure(start_time, model_name, msg, user_id, chat_id)
                return AIResponse(
                    text=tag_error(
                        ErrorCode.INVALID_RESPONSE,
                        "❌ API вернул некорректный ответ. Попробуйте еще раз.",
                    ),
                    token_count=0,
                    success=False,
                    error_message=msg,
                    provider=self.provider_name,
                    model=model_name,
                )

            response_text = response_data["choices"][0].get("message", {}).get("content", "")
            if not response_text:
                msg = "OpenRouter API returned empty response"
                logging.error(msg)
                await metrics_collector.record_error("openrouter_empty_response", msg)
                self._log_failure(start_time, model_name, msg, user_id, chat_id)
                return AIResponse(
                    text=tag_error(
                        ErrorCode.EMPTY_RESPONSE,
                        "❌ API вернул пустой ответ. Попробуйте еще раз.",
                    ),
                    token_count=0,
                    success=False,
                    error_message=msg,
                    provider=self.provider_name,
                    model=model_name,
                )

            usage_data = response_data.get("usage") or {}
            token_count = usage_data.get("total_tokens", 0)
            cached_tokens = usage_data.get("prompt_tokens_details", {}).get("cached_tokens", 0) or usage_data.get(
                "cache_read_input_tokens", 0
            )
            if cached_tokens:
                logging.debug(
                    "%s prompt cache hit: model=%s cached=%d total=%d",
                    self.provider_name,
                    model_name,
                    cached_tokens,
                    token_count,
                )

            if start_time is not None:
                api_logger.log_response(
                    "openrouter",
                    start_time,
                    model=model_name,
                    response_length=len(response_text),
                    token_count=token_count,
                )

            return AIResponse(
                text=response_text,
                token_count=token_count,
                success=True,
                provider=self.provider_name,
                model=model_name,
            )

        except (APIError, httpx.HTTPError) as e:
            self._record_legacy_error(e, model_name)
            msg = self._safe_diagnostic(str(e))
            logging.error("OpenRouter API generic error: %s", msg)
            await metrics_collector.record_error("openrouter_api", msg)
            self._log_failure(start_time, model_name, msg, user_id, chat_id)
            return AIResponse(
                text=tag_error(ErrorCode.GENERIC, f"❌ Произошла непредвиденная ошибка API: {msg}"),
                token_count=0,
                success=False,
                error_message=msg,
                provider=self.provider_name,
                model=model_name,
            )

    async def _build_messages(self, history: list, system_instruction: str | None) -> list:
        """Convert Gemini-format history → OpenAI-format messages."""
        messages = []
        if system_instruction:
            content = str(system_instruction).strip()
            if content:
                messages.append({"role": "system", "content": content})

        image_tasks = []
        for item in history:
            if not isinstance(item, dict):
                continue
            parts = item.get("parts", [])
            if not isinstance(parts, list):
                parts = [parts] if parts is not None else []

            for part in parts:
                if isinstance(part, TaggedImage) and not part.pre_compressed:
                    image_tasks.append(
                        save_image_as_bytes(part.data, cache_key=part.cache_key, task_type=part.task_type)
                    )
                elif isinstance(part, (bytes, bytearray, Image.Image)):
                    image_data = bytes(part) if isinstance(part, bytearray) else part
                    image_tasks.append(save_image_as_bytes(image_data))

        processed_images = []
        if image_tasks:
            processed_images = await asyncio.gather(*image_tasks, return_exceptions=True)

        img_idx = 0
        for item in history:
            if not isinstance(item, dict):
                continue
            role = item.get("role", "user")
            if role == "model":
                role = "assistant"

            parts = item.get("parts", [])
            if not isinstance(parts, list):
                parts = [parts] if parts is not None else []

            content_parts = []
            for part in parts:
                img_bytes: bytes | None = None

                if isinstance(part, TaggedImage):
                    if part.pre_compressed:
                        img_bytes = part.data
                    else:
                        res = processed_images[img_idx]
                        img_idx += 1
                        img_bytes = res if not isinstance(res, BaseException) else None

                    if img_bytes:
                        img_b64 = await asyncio.to_thread(lambda b=img_bytes: base64.b64encode(b).decode("utf-8"))  # type: ignore[misc]
                        content_parts.append(
                            {
                                "type": "image_url",
                                "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"},
                            }
                        )
                elif isinstance(part, (bytes, bytearray, Image.Image)):
                    res = processed_images[img_idx]
                    img_idx += 1
                    img_bytes = res if not isinstance(res, BaseException) else None
                    if img_bytes:
                        img_b64 = await asyncio.to_thread(lambda b=img_bytes: base64.b64encode(b).decode("utf-8"))  # type: ignore[misc]
                        content_parts.append(
                            {
                                "type": "image_url",
                                "image_url": {"url": f"data:image/jpeg;base64,{img_b64}"},
                            }
                        )
                else:
                    text = str(part)
                    if text.strip():
                        content_parts.append({"type": "text", "text": text})

            if content_parts:
                if len(content_parts) == 1 and content_parts[0].get("type") == "text":
                    messages.append({"role": role, "content": content_parts[0]["text"]})  # type: ignore[dict-item]
                else:
                    messages.append({"role": role, "content": content_parts})  # type: ignore[dict-item]

        return messages

    async def _handle_http_error(
        self,
        e: httpx.HTTPStatusError,
        model: str,
        start_time,
        user_id,
        chat_id,
    ) -> AIResponse:
        error_id = self._record_legacy_error(e, model)
        request_id = e.response.headers.get("x-request-id")
        msg = f"OpenRouter API HTTP error: {e.response.status_code}"
        logging.error(
            "OpenRouter API HTTP error",
            extra={
                "_event_name": "provider.http_error",
                "provider": self.provider_name,
                "model": model,
                "status_code": e.response.status_code,
                "response_chars": len(e.response.text),
                "provider_request_id_fingerprint": fingerprint(request_id.encode("utf-8")) if request_id else None,
                "error_id": error_id,
            },
        )
        await metrics_collector.record_error("openrouter_http", msg)
        self._log_failure(start_time, model, msg, user_id, chat_id)

        status = e.response.status_code
        text = self._build_http_error_tag(status, e.response.text, model)

        return AIResponse(
            text=text,
            token_count=0,
            success=False,
            error_message=msg,
            provider=self.provider_name,
            model=model,
        )

    def _record_legacy_error(self, error: Exception, model: str) -> str:
        return api_logger.log_error(
            self.provider_name,
            ExceptionEvidence.capture(error),
            context={
                "key_reference": self._key_reference,
                "model": model,
                "failure_phase": "request",
            },
        )

    def _log_failure(self, start_time, model, msg, user_id, chat_id):
        if start_time is not None:
            api_logger.log_response(
                self.provider_name,
                start_time,
                model=model,
                response_length=0,
                success=False,
                error_message=msg,
            )


def _has_multimodal_content(history: list) -> bool:
    """Detect if history contains multimodal (image) parts."""
    for message in history:
        parts = message.get("parts", [])
        for part in parts:
            if isinstance(part, (Image.Image, TaggedImage)):
                return True
            if isinstance(part, (bytes, bytearray)):
                return True
    return False
