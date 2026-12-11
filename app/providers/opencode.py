"""Opencode Go provider with per-model transport selection.

OpenCode Go exposes a mixed transport surface:
- most models use an OpenAI-compatible ``/chat/completions`` endpoint
- MiniMax M2.5 / M2.7 use an Anthropic-compatible ``/messages`` endpoint

The router still selects one provider class for every ``opencode-go/*`` model,
so this provider must adapt the HTTP shape at request time based on the model.
"""

from __future__ import annotations

import asyncio
import base64
import logging
from typing import Any

from PIL import Image

from app.errors import ErrorCode, tag_error
from app.providers import openrouter as openrouter_provider
from app.providers.base import AIResponse
from app.providers.openrouter import OpenRouterProvider
from app.request_context import get_request_id
from app.utils.image_utils import TaggedImage, save_image_as_bytes


class OpencodeGoProvider(OpenRouterProvider):
    """Opencode Go AI provider.

    Uses standard Bearer auth for OpenAI-compatible models and Anthropic-style
    headers/payloads for MiniMax models routed through ``/v1/messages``.
    """

    provider_name = "opencode"

    _CHAT_URL = "https://opencode.ai/zen/go/v1/chat/completions"
    _MESSAGES_URL = "https://opencode.ai/zen/go/v1/messages"
    _ANTHROPIC_VERSION = "2023-06-01"
    _MESSAGES_MODELS = frozenset({"minimax-m2.5", "minimax-m2.7"})
    _MESSAGES_MAX_TOKENS = 8192

    def _messages_stream_limit(self, model_name: str) -> int | None:
        return self._MESSAGES_MAX_TOKENS if self._uses_messages_transport(model_name) else None

    _REASONING_EFFORT_MODELS = frozenset(
        {
            "deepseek-v4-pro",
            "deepseek-v4-flash",
        }
    )

    _TOOLS_MODELS = frozenset(
        {
            "glm-5",
            "glm-5.1",
            "kimi-k2.5",
            "kimi-k2.6",
            "mimo-v2-pro",
            "mimo-v2-omni",
            "mimo-v2.5-pro",
            "mimo-v2.5",
            "qwen3.5-plus",
            "qwen3.6-plus",
            "deepseek-v4-pro",
            "deepseek-v4-flash",
            "big-pickle",
        }
    )
    _THINKING_TO_EFFORT: dict[str, str] = {
        "low": "low",
        "medium": "high",
        "high": "high",
        "max": "max",
    }

    def _get_url(self) -> str:
        """Preserve OpenRouter template expectations for chat-completions models."""
        return self._CHAT_URL

    def _get_headers(self) -> dict[str, str]:
        """Preserve OpenRouter template expectations for chat-completions models."""
        return self._build_chat_headers()

    def _build_chat_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        request_id = get_request_id()
        if request_id:
            headers["X-Request-ID"] = request_id
        return headers

    def _build_messages_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {
            "x-api-key": self.api_key,
            "anthropic-version": self._ANTHROPIC_VERSION,
            "Content-Type": "application/json",
        }
        request_id = get_request_id()
        if request_id:
            headers["X-Request-ID"] = request_id
        return headers

    def _get_url_for_model(self, model_name: str) -> str:
        if self._uses_messages_transport(model_name):
            return self._MESSAGES_URL
        return self._CHAT_URL

    def _get_headers_for_model(self, model_name: str) -> dict[str, str]:
        if self._uses_messages_transport(model_name):
            return self._build_messages_headers()
        return self._build_chat_headers()

    def _strip_model_prefix(self, model_name: str) -> str:
        """Strip internal ``opencode-go/`` routing prefix before sending to API."""
        return model_name.removeprefix("opencode-go/")

    def _uses_messages_transport(self, model_name: str) -> bool:
        return self._strip_model_prefix(model_name) in self._MESSAGES_MODELS

    def _supports_reasoning_effort(self, model_name: str) -> bool:
        return self._strip_model_prefix(model_name) in self._REASONING_EFFORT_MODELS

    def _supports_tools(self, model_name: str) -> bool:
        """Return True if this model supports OpenAI-compatible function calling."""
        return (
            not self._uses_messages_transport(model_name) and self._strip_model_prefix(model_name) in self._TOOLS_MODELS
        )

    def _extra_payload_params(self, model_name: str, thinking_level: str | None) -> dict:
        """Inject supported reasoning_effort values for DeepSeek V4 models."""
        params: dict[str, Any] = {}
        if thinking_level and self._supports_reasoning_effort(model_name):
            effort = self._THINKING_TO_EFFORT.get(thinking_level)
            if effort:
                params["reasoning_effort"] = effort
        return params

    def _build_http_error_tag(
        self,
        status: int,
        response_text: str,
        model_name: str,
    ) -> str:
        """Avoid treating model-specific 401/403 responses as broken credentials.

        Opencode can reject a specific model with 401/403 while the same key still
        succeeds on other models. Only explicit invalid-key wording should map
        to INVALID_KEY; model-access failures should stay non-key-related so the
        router can cascade without labeling the key as permanently broken.
        """
        if status in {401, 403}:
            body = (response_text or "").lower()
            invalid_key_markers = (
                "invalid api key",
                "invalid key",
                "api key is invalid",
                "bad api key",
                "bad key",
                "invalid token",
                "token is invalid",
                "authentication failed",
                "auth failed",
            )
            model_access_markers = (
                "model",
                "access",
                "permission",
                "not allowed",
                "not available",
                "unsupported",
                "does not exist",
                "not found",
                "forbidden",
            )
            if any(marker in body for marker in invalid_key_markers):
                return tag_error(ErrorCode.INVALID_KEY, "🔑 Неверный API ключ. Проверьте настройки.")
            if any(marker in body for marker in model_access_markers):
                logging.warning(
                    "Opencode rejected model access without invalidating key: model=%s status=%s response_chars=%d",
                    model_name,
                    status,
                    len(response_text or ""),
                )
                return tag_error(
                    ErrorCode.INVALID_REQUEST,
                    "❌ Opencode отклонил доступ к этой модели для текущего ключа.",
                )
            logging.warning(
                "Opencode returned ambiguous auth error; treating as model/request access: "
                "model=%s status=%s response_chars=%d",
                model_name,
                status,
                len(response_text or ""),
            )
            return tag_error(
                ErrorCode.INVALID_REQUEST,
                "❌ Opencode отклонил этот запрос для текущего ключа или модели.",
            )
        return super()._build_http_error_tag(status, response_text, model_name)

    async def _execute_request(
        self,
        history: list[dict[str, Any]],
        model_name: str,
        system_instruction: str | None,
        user_id: int | None,
        chat_id: int | None,
        timeout: float,
        thinking_level: str | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
    ) -> AIResponse:
        if not self._uses_messages_transport(model_name):
            return await super()._execute_request(
                history=history,
                model_name=model_name,
                system_instruction=system_instruction,
                user_id=user_id,
                chat_id=chat_id,
                timeout=timeout,
                thinking_level=thinking_level,
                tools=tools if self._supports_tools(model_name) else None,
                tool_choice=tool_choice,
            )

        async def prepare():
            payload = await self._build_messages_payload(history, model_name, system_instruction)
            if not payload["messages"]:
                return None
            return self._get_url_for_model(model_name), self._get_headers_for_model(model_name), payload

        def decode(data):
            text = self._extract_messages_text(data)
            if not text:
                return "", 0, 0
            usage = data.get("usage") or {}
            tokens = self._messages_token_count(usage)
            cached = usage.get("cache_read_input_tokens", 0)
            return text, tokens, cached

        return await self._run_unary(model_name, user_id, chat_id, prepare, decode, messages=True)

    async def _build_messages_payload(
        self,
        history: list[dict[str, Any]],
        model_name: str,
        system_instruction: str | None,
    ) -> dict[str, Any]:
        api_model = self._strip_model_prefix(model_name)
        messages: list[dict[str, Any]] = []
        system_segments: list[str] = []

        system_text = str(system_instruction).strip() if system_instruction else ""
        if system_text:
            system_segments.append(system_text)

        for item in history:
            role = str(item.get("role", "user") or "user")
            if role == "model":
                role = "assistant"
            parts = item.get("parts", [])
            if not isinstance(parts, list):
                parts = [parts] if parts is not None else []

            content = await self._build_anthropic_content(parts)
            if not content:
                continue

            if role == "system":
                if isinstance(content, str):
                    system_segments.append(content)
                else:
                    system_segments.append(self._flatten_text_blocks(content))
                continue

            if role not in {"user", "assistant"}:
                role = "user"
            messages.append({"role": role, "content": content})

        payload: dict[str, Any] = {
            "model": api_model,
            "messages": messages,
            "max_tokens": self._MESSAGES_MAX_TOKENS,
        }
        if system_segments:
            payload["system"] = "\n\n".join(segment for segment in system_segments if segment.strip())
        return payload

    async def _build_anthropic_content(self, parts: list[Any]) -> str | list[dict[str, Any]] | None:
        content_blocks: list[dict[str, Any]] = []

        for part in parts:
            image_block = await self._build_anthropic_image_block(part)
            if image_block is not None:
                content_blocks.append(image_block)
                continue

            text = str(part)
            if text.strip():
                content_blocks.append({"type": "text", "text": text})

        if not content_blocks:
            return None
        if all(block.get("type") == "text" for block in content_blocks):
            return "\n".join(
                str(block.get("text", "")) for block in content_blocks if str(block.get("text", "")).strip()
            )
        return content_blocks

    async def _build_anthropic_image_block(self, part: Any) -> dict[str, Any] | None:
        img_bytes: bytes | None = None
        if isinstance(part, TaggedImage):
            if part.pre_compressed:
                img_bytes = part.data
            else:
                img_bytes = await save_image_as_bytes(
                    part.data,
                    cache_key=part.cache_key,
                    task_type=part.task_type,
                )
        elif isinstance(part, (bytes, bytearray, Image.Image)):
            image_data = bytes(part) if isinstance(part, bytearray) else part
            img_bytes = await save_image_as_bytes(image_data)

        if not img_bytes:
            return None

        img_b64 = await asyncio.to_thread(lambda b: base64.b64encode(b).decode("utf-8"), img_bytes)
        return {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": "image/jpeg",
                "data": img_b64,
            },
        }

    def _flatten_text_blocks(self, content_blocks: list[dict[str, Any]]) -> str:
        return "\n".join(
            str(block.get("text", ""))
            for block in content_blocks
            if isinstance(block, dict) and block.get("type") == "text" and str(block.get("text", "")).strip()
        )

    def _extract_messages_text(self, response_data: dict[str, Any]) -> str:
        content = response_data.get("content")
        if not isinstance(content, list):
            return ""
        text_parts: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text":
                text = str(block.get("text", ""))
                if text:
                    text_parts.append(text)
        return "".join(text_parts).strip()

    def _messages_token_count(self, usage: Any) -> int:
        if not isinstance(usage, dict):
            return 0
        total = 0
        for key, value in usage.items():
            if key.endswith("_tokens") and isinstance(value, int):
                total += value
        return total

    def _log_failure(
        self,
        start_time: Any,
        model: str,
        msg: str,
        user_id: Any,
        chat_id: Any,
    ) -> None:
        """Log provider-specific failure for Opencode Go requests."""
        logging.error(
            "Opencode Go request failed: model=%s user=%s chat=%s error=%s",
            model,
            user_id,
            chat_id,
            msg,
        )
