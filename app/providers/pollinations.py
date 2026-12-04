"""Authenticated Pollinations generation using the current gen.pollinations.ai API."""

from __future__ import annotations

import asyncio
import json
import logging
import random
import urllib.parse
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Literal

import httpx

from app.config import POLLINATIONS_BASE_URL, settings
from app.observability.schema import JsonValue
from app.observability.workload_events import start_workload_attempt
from app.utils.media_download import (
    IMAGE_MIME_TYPES,
    MAX_IMAGE_DOWNLOAD_BYTES,
    MediaDownloadError,
    download_media,
)

logger = logging.getLogger(__name__)

_NON_PHOTO_IMAGE_MODELS = frozenset(
    {
        "hotshotco/hotshot-xl",
        "ideogram-ai/ideogram-vector-1",
        "quiverai/arrow-2",
        "recraft/recraft-v4.1-vector",
        "recraft/recraft-v4.1-pro-vector",
    }
)
_CONTENT_REFUSAL_CODES = ("content_policy_violation", "content_filter", "moderation_blocked", "safety_violation")
_CONTENT_REFUSAL_MESSAGES = (
    "prompt contains unsafe content",
    "content policy violation",
    "violates our content policy",
)


def _reports_content_refusal(value: object) -> bool:
    if isinstance(value, dict):
        if value.get("code") in _CONTENT_REFUSAL_CODES or value.get("type") in _CONTENT_REFUSAL_CODES:
            return True
        value = value.get("message")
    return isinstance(value, str) and value.strip().casefold().startswith(_CONTENT_REFUSAL_MESSAGES)


def _image_rejection_kind(response: httpx.Response) -> str | None:
    if response.status_code == 422:
        return "content_policy_violation"
    if len(response.content) > 65_536:
        return None
    try:
        payload = response.json()
    except ValueError, RecursionError:
        return "content_policy_violation" if _reports_content_refusal(response.text) else None

    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return "content_policy_violation" if _reports_content_refusal(error or payload) else None
    code = error.get("code")
    if _reports_content_refusal(error):
        return "content_policy_violation"
    if isinstance(code, str) and code in {"unsupported_parameter", "model_not_found"}:
        return code
    if code in ("INSUFFICIENT_BALANCE", "KEY_BUDGET_EXHAUSTED", "QUEST_POLLEN_ONLY"):
        return "provider_quota"
    if code in ("UNAUTHORIZED", "FORBIDDEN", "invalid_api_key", "permission_denied"):
        return "provider_auth"

    details = error.get("details")
    if not isinstance(details, dict):
        return "request_validation" if error.get("type") == "invalid_request_error" else None
    if details.get("name") == "ValidationError":
        return "request_validation"
    if details.get("name") == "UpstreamError":
        message = error.get("message")
        if details.get("upstreamStatus") in (401, 403):
            return "provider_auth"
        if details.get("upstreamStatus") == 402:
            return "provider_quota"
        if details.get("upstreamStatus") == 422:
            return "content_policy_violation"
        upstream_body = details.get("upstreamBody")
        if isinstance(upstream_body, str):
            try:
                upstream = json.loads(upstream_body)
            except ValueError, RecursionError:
                upstream = None
            upstream_error = upstream.get("error") if isinstance(upstream, dict) else None
            if isinstance(upstream_error, dict):
                upstream_code = upstream_error.get("code")
                if _reports_content_refusal(upstream_error):
                    return "content_policy_violation"
                if upstream_code in ("model_not_found", "unsupported_parameter"):
                    return upstream_code
                if upstream_error.get("type") == "invalid_request_error":
                    return "request_validation"
        if isinstance(message, str) and message.startswith("Invalid parameters:"):
            return "request_validation"
        return "upstream_rejection"
    return None


def _retry_after(response: httpx.Response) -> float:
    value = response.headers.get("Retry-After", "")
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except ValueError, OverflowError:
        return 0.0
    return max(0.0, (when.replace(tzinfo=when.tzinfo or UTC) - datetime.now(UTC)).total_seconds())


async def fetch_models(kind: str) -> list[dict]:
    """Read the public catalog, retaining canonical IDs and legacy aliases."""
    if kind not in {"image", "text"}:
        raise ValueError("Unsupported catalog kind")
    async with httpx.AsyncClient(timeout=15.0) as client:
        response = await client.get(f"{POLLINATIONS_BASE_URL}/{kind}/models")
        response.raise_for_status()
    payload = response.json()
    entries = payload.get("data", []) if isinstance(payload, dict) else payload
    if not isinstance(entries, list):
        raise ValueError("Invalid Pollinations catalog")
    endpoint = "/v1/images/generations" if kind == "image" else "/v1/chat/completions"
    models = []
    for item in entries:
        if not isinstance(item, dict):
            continue
        model_id = item.get("name") or item.get("id")
        if not isinstance(model_id, str) or not model_id:
            continue
        if kind not in item.get("output_modalities", [kind]):
            continue
        if kind == "image" and (
            "text" not in item.get("input_modalities", ["text"]) or model_id in _NON_PHOTO_IMAGE_MODELS
        ):
            continue
        if endpoint not in item.get("supported_endpoints", [endpoint]):
            continue
        models.append(
            {
                "id": model_id,
                "title": item.get("title") or model_id,
                "aliases": [alias for alias in item.get("aliases", []) if isinstance(alias, str)],
                "publisher": item.get("publisher", ""),
                "paid_only": item.get("paid_only") is True,
            }
        )
    return models


_KNOWN_LABELS: dict[str, str] = {
    "flux": "✨ Flux (Универсальная)",
    "zimage": "⚡ Z-Image (Быстрая)",
    "gptimage": "🤖 GPT Image (Точная)",
    "gptimage-large": "💎 GPT Image HD",
    "kontext": "🖋️ Kontext",
    "klein": "🎨 Klein (Креативная)",
    "seedream5": "🌱 Seedream 5",
    "grok-imagine": "🚀 Grok",
    "grok-imagine-pro": "💠 Grok Pro",
    "p-image": "🟣 p-image",
    "nova-canvas": "☁️ Nova Canvas",
    "nanobanana": "🍌 NanoBanana",
    "nanobanana-2": "🍌² NanoBanana 2",
    "qwen-image": "🌏 Qwen (Аниме/Арт)",
    "wan-image": "🌟 Wan (Реализм)",
}


def get_model_label(model_id: str) -> str:
    """Return a human-readable label for a model id, auto-generating for unknowns."""
    if model_id == "tongyi-mai/z-image-turbo":
        model_id = "zimage"
    if model_id in _KNOWN_LABELS:
        return _KNOWN_LABELS[model_id]
    pretty = " ".join(w.capitalize() for w in model_id.replace("-", " ").split())
    return f"🎨 {pretty}"


@dataclass
class PollinationsResult:
    """Result of a single Pollinations image generation call."""

    success: bool
    images: list[bytes] = field(default_factory=list)
    error_message: str = ""
    model_used: str = ""
    warning: str = ""
    fallback: Literal["stop", "any", "different", "unclassified_400"] = "stop"
    retry_after: float = 0.0


class PollinationsProvider:
    """Async authenticated images and transcription; no anonymous fallback."""

    async def generate(
        self,
        prompt: str,
        model: str = "flux",
        width: int = 1024,
        height: int = 1024,
        seed: int = 0,
        enhance: bool = False,
        negative_prompt: str = "",
        *,
        preset: str | None = None,
    ) -> PollinationsResult:
        """Generate images; deprecated prompt options are accepted for existing callers."""
        from app.runtime_settings.lifecycle import operation_snapshot
        from app.runtime_settings.pollinations_images import INLINE_IMAGE_DEFAULTS, KEY, image_model_plan

        snapshot = await operation_snapshot()
        overrides = snapshot.values.get(KEY, {})
        timeout = overrides.get("timeout_seconds", settings.IMAGE_GEN_TIMEOUT)
        limit = overrides.get("requests_per_hour")
        allow_unclassified_400 = preset in INLINE_IMAGE_DEFAULTS and isinstance(overrides.get(preset), (list, tuple))
        models: tuple[str, ...]
        if preset is None:
            models = (model,)
        else:
            chosen = preset if preset in INLINE_IMAGE_DEFAULTS or preset == "draw_default" else "img_turbo"
            models = image_model_plan(chosen, snapshot)
        if seed == -1:
            seed = random.randint(1, 2_147_483_647)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        rejected_models: set[str] = set()
        result = PollinationsResult(False, error_message="timeout", model_used=models[0])
        for index, candidate in enumerate(models):
            if candidate in rejected_models:
                continue
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            attempts_left = len(models) - index
            attempt_deadline = min(deadline, loop.time() + remaining / attempts_left)
            result = await self._generate_one_model(
                prompt,
                candidate,
                width,
                height,
                seed,
                deadline=attempt_deadline,
                limit=limit,
            )
            if result.success or result.fallback == "stop":
                break
            if result.fallback == "unclassified_400" and not allow_unclassified_400:
                break
            if result.fallback in {"different", "unclassified_400"}:
                rejected_models.add(candidate)
            if result.retry_after and attempts_left > 1:
                if result.retry_after >= deadline - loop.time():
                    break
                await asyncio.sleep(result.retry_after)
        return result

    async def _generate_one_model(
        self,
        prompt: str,
        model: str = "flux",
        width: int = 1024,
        height: int = 1024,
        seed: int = 0,
        *,
        deadline: float,
        limit: int | None,
    ) -> PollinationsResult:
        """
        Generate a single image.

        Args:
            prompt:          Text description.
            model:           Pollinations model id (e.g. "flux", "zimage").
            width/height:    Output dimensions in pixels.
            seed:            Reproducibility seed for this operation.

        Returns:
            PollinationsResult with image bytes on success.
        """
        if not prompt or not prompt.strip():
            return PollinationsResult(success=False, error_message="empty_prompt")
        if (
            len(prompt.encode("utf-16-le")) > 64_000
            or not 1 <= min(width, height) <= max(width, height) < 10**15
            or not 0 <= seed <= 2_147_483_647
        ):
            return PollinationsResult(False, error_message="invalid_request", model_used=model)

        from app.repos.provider_keys import get_provider_key
        from app.runtime_settings.pollinations_images import RequestQuotaUnavailable, reserve_request

        if asyncio.get_running_loop().time() >= deadline:
            return PollinationsResult(success=False, error_message="timeout", model_used=model)
        try:
            async with asyncio.timeout_at(deadline):
                api_key = await get_provider_key("pollinations")
                if not api_key:
                    return PollinationsResult(success=False, error_message="unauthorized", model_used=model)
                if not await reserve_request(limit):
                    return PollinationsResult(
                        success=False, error_message="pollinations_quota_exhausted", model_used=model
                    )
        except TimeoutError:
            return PollinationsResult(success=False, error_message="timeout", model_used=model)
        except RequestQuotaUnavailable:
            return PollinationsResult(success=False, error_message="pollinations_quota_unavailable", model_used=model)
        return await self._try_post(
            prompt=prompt,
            model=model,
            width=width,
            height=height,
            seed=seed,
            api_key=api_key,
            deadline=deadline,
        )

    async def transcribe_audio(self, audio_bytes: bytes, model: str = "whisper", timeout: float = 60.0) -> str | None:
        from app.runtime_settings.result_execution import run_result_process

        async def execute(candidate: str, explicit: bool) -> str | None:
            return await self._transcribe_one_model(audio_bytes, candidate, timeout)

        return await run_result_process(
            "asr.pollinations", model, execute, success=bool, timeout=timeout, on_timeout=lambda: None
        )

    async def _transcribe_one_model(
        self,
        audio_bytes: bytes,
        model: str = "whisper",
        timeout: float = 60.0,
    ) -> str | None:
        """
        Transcribe audio using Pollinations OpenAI-compatible endpoint.

        Args:
            audio_bytes: Raw audio bytes (OGG, MP3, WAV).
            model: "whisper" or "whisper-large".
            timeout: Request timeout.

        Returns:
            Transcribed text or None on failure.
        """
        url = f"{POLLINATIONS_BASE_URL}/v1/audio/transcriptions"
        from app.repos.provider_keys import get_provider_key

        api_key = await get_provider_key("pollinations")
        if not api_key:
            return None
        attempt = start_workload_attempt(
            workload="stt",
            provider="pollinations",
            model=model,
            api_key=api_key,
            origin="pollinations_transcription",
            input_bytes=len(audio_bytes),
        )
        headers = {"Authorization": f"Bearer {api_key}"}

        files: dict[str, tuple[str, bytes, str]] = {"file": ("audio.ogg", audio_bytes, "audio/ogg")}
        data: dict[str, str] = {"model": model, "response_format": "text"}

        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                attempt.record_dispatch()
                resp = await client.post(url, data=data, files=files, headers=headers)

            if 200 <= resp.status_code < 300:
                content_type = resp.headers.get("content-type", "").lower()
                if "application/json" in content_type:
                    try:
                        js = resp.json()
                        if "choices" in js and isinstance(js["choices"], list):
                            logger.error("Pollinations whisper hallucinated a chat response.")
                            attempt.finish(outcome="failed", level="warning", reason_code="unexpected_chat_payload")
                            return None
                        result = js.get("text", "").strip() or None
                        attempt.finish(
                            outcome="succeeded" if result else "failed",
                            level="info" if result else "warning",
                            reason_code=None if result else "empty_transcript",
                            output_chars=len(result or ""),
                        )
                        return result
                    except Exception as exc:
                        logger.warning("Pollinations whisper JSON parse error (%s)", type(exc).__name__)
                        attempt.fail(exc, reason_code="invalid_response")
                        return None
                else:
                    text_res = resp.text.strip()
                    if not text_res or text_res.startswith(('{"id":', '{"choices":')):
                        logger.error("Pollinations whisper returned stringified JSON payload instead of text.")
                        attempt.finish(outcome="failed", level="warning", reason_code="invalid_response")
                        return None
                    attempt.finish(outcome="succeeded", output_chars=len(text_res))
                    return text_res
            else:
                logger.warning("Pollinations whisper HTTP error: %d", resp.status_code)
                attempt.finish(
                    outcome="failed",
                    level="warning",
                    reason_code="http_error",
                    status_code=resp.status_code,
                )
                return None
        except httpx.TimeoutException as exc:
            logger.warning("Pollinations whisper request timed out after %s s", timeout)
            attempt.fail(exc, reason_code="timeout")
            return None
        except Exception as exc:
            logger.error("Pollinations whisper request failed (error_type=%s)", type(exc).__name__)
            attempt.fail(exc, reason_code="request_failed")
            return None

    async def _try_post(
        self,
        prompt: str,
        model: str,
        width: int,
        height: int,
        seed: int,
        *,
        api_key: str,
        deadline: float,
    ) -> PollinationsResult:
        timeout = deadline - asyncio.get_running_loop().time()
        if timeout <= 0:
            return PollinationsResult(success=False, error_message="timeout", model_used=model)
        url = f"{POLLINATIONS_BASE_URL}/v1/images/generations"
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
        attempt = start_workload_attempt(
            workload="image_generation",
            provider="pollinations",
            model=model,
            api_key=api_key,
            origin="pollinations_post",
            prompt_chars=len(prompt),
            width=width,
            height=height,
        )

        def finish(result: PollinationsResult, **fields: JsonValue) -> PollinationsResult:
            attempt.finish(
                outcome="succeeded" if result.success else "failed",
                level="info" if result.success else "warning",
                reason_code=result.error_message or None,
                result_count=len(result.images),
                output_bytes=sum(len(image) for image in result.images),
                **fields,
            )
            return result

        payload: dict = {
            "prompt": prompt,
            "model": model,
            "size": f"{width}x{height}",
            "response_format": "b64_json",
            "seed": seed,
        }

        try:
            async with asyncio.timeout_at(deadline):
                async with httpx.AsyncClient(timeout=timeout) as client:
                    attempt.record_dispatch()
                    resp = await client.post(url, json=payload, headers=headers)

                if not (200 <= resp.status_code < 300):
                    rejection_kind = _image_rejection_kind(resp)
                    fallback: Literal["stop", "any", "different", "unclassified_400"] = "stop"
                    match resp.status_code:
                        case 401 | 403:
                            reason = "unauthorized"
                        case 402:
                            reason = "paid_tier_required"
                        case _ if rejection_kind == "content_policy_violation":
                            reason = "safety_blocked"
                        case _ if rejection_kind == "provider_auth":
                            reason = "unauthorized"
                        case _ if rejection_kind == "provider_quota":
                            reason = "paid_tier_required"
                        case _:
                            reason = f"http_{resp.status_code}"
                            if rejection_kind in {"unsupported_parameter", "model_not_found"}:
                                fallback = "different"
                            elif rejection_kind != "request_validation":
                                if resp.status_code == 400:
                                    fallback = "unclassified_400"
                                elif resp.status_code in (408, 429) or 500 <= resp.status_code < 600:
                                    fallback = "any"
                    return finish(
                        PollinationsResult(
                            False,
                            error_message=reason,
                            model_used=model,
                            fallback=fallback,
                            retry_after=_retry_after(resp) if resp.status_code == 429 else 0.0,
                        ),
                        status_code=resp.status_code,
                        provider_error_kind=rejection_kind,
                    )

                data = resp.json()
                images_bytes = await _extract_b64_or_url_bytes(data, timeout=timeout)

                if not images_bytes:
                    return finish(
                        PollinationsResult(False, error_message="empty_response", model_used=model, fallback="any")
                    )

                logger.info("Pollinations POST: success — model=%s size=%dx%d", model, width, height)
                return finish(PollinationsResult(success=True, images=images_bytes, model_used=model))

        except TimeoutError:
            return finish(PollinationsResult(False, error_message="timeout", model_used=model, fallback="any"))
        except asyncio.CancelledError:
            attempt.finish(outcome="cancelled", level="warning", reason_code="cancelled")
            raise
        except httpx.TimeoutException as exc:
            attempt.fail(exc, reason_code="timeout")
            return PollinationsResult(False, error_message="timeout", model_used=model, fallback="any")
        except Exception as exc:
            logger.debug("Pollinations POST error (error_type=%s)", type(exc).__name__)
            attempt.fail(exc, reason_code="post_error")
            return PollinationsResult(
                success=False,
                error_message=f"post_error:{type(exc).__name__}",
                model_used=model,
                fallback="any" if isinstance(exc, (httpx.TransportError, ValueError)) else "stop",
            )

    async def _try_get(
        self,
        prompt: str,
        model: str,
        width: int,
        height: int,
        seed: int,
        enhance: bool,
        negative_prompt: str,
        timeout: float,
    ) -> PollinationsResult:
        encoded_prompt = urllib.parse.quote(prompt, safe="")
        params: dict = {
            "model": model,
            "width": width,
            "height": height,
            "seed": seed,
            "enhance": str(enhance).lower(),
            "safe": "false",
            "nologo": "true",
        }
        if negative_prompt:
            params["negative_prompt"] = negative_prompt

        from app.repos.provider_keys import get_provider_key

        api_key = await get_provider_key("pollinations")
        if not api_key:
            return PollinationsResult(success=False, error_message="unauthorized", model_used=model)
        attempt = start_workload_attempt(
            workload="image_generation",
            provider="pollinations",
            model=model,
            api_key=api_key,
            origin="pollinations_get",
            prompt_chars=len(prompt),
            width=width,
            height=height,
        )

        url = f"{POLLINATIONS_BASE_URL}/image/{encoded_prompt}"

        try:
            request_url = str(httpx.URL(url, params=params))
            async with httpx.AsyncClient(headers={"Authorization": f"Bearer {api_key}"}) as client:
                attempt.record_dispatch()
                image_bytes = await download_media(
                    request_url,
                    allowed_mime_types=IMAGE_MIME_TYPES,
                    max_bytes=MAX_IMAGE_DOWNLOAD_BYTES,
                    timeout=timeout,
                    client=client,
                    max_redirects=0,
                )

            logger.info(
                "Pollinations GET fallback: success — model=%s size=%dx%d bytes=%d",
                model,
                width,
                height,
                len(image_bytes),
            )
            attempt.finish(outcome="succeeded", result_count=1, output_bytes=len(image_bytes))
            return PollinationsResult(success=True, images=[image_bytes], model_used=model)

        except MediaDownloadError as exc:
            logger.warning("Pollinations GET download failed (%s)", exc.code)
            attempt.fail(exc, reason_code=exc.code)
            return PollinationsResult(
                success=False,
                error_message=f"get_error:{exc.code}",
                model_used=model,
            )


async def _extract_b64_or_url_bytes(data: dict, timeout: float = 30.0) -> list[bytes]:
    """
    Parse the OpenAI-compatible response body.

    Handles both:
      {"data": [{"b64_json": "..."}]}
      {"data": [{"url": "https://..."}]}    ← rare; we fetch inline
    """
    import base64

    items: list = data.get("data") or []
    result: list[bytes] = []

    for item in items:
        b64 = item.get("b64_json")
        if b64:
            max_encoded_chars = ((MAX_IMAGE_DOWNLOAD_BYTES + 2) // 3) * 4
            if not isinstance(b64, str) or len(b64) > max_encoded_chars:
                logger.warning("Pollinations: rejected oversized b64_json")
                continue
            try:
                decoded = base64.b64decode(b64, validate=True)
                if len(decoded) > MAX_IMAGE_DOWNLOAD_BYTES:
                    logger.warning("Pollinations: rejected oversized decoded image")
                    continue
                result.append(decoded)
                continue
            except Exception:
                logger.warning("Pollinations: failed to decode b64_json")

        url_str = item.get("url")
        if url_str:
            try:
                result.append(
                    await download_media(
                        url_str,
                        allowed_mime_types=IMAGE_MIME_TYPES,
                        max_bytes=MAX_IMAGE_DOWNLOAD_BYTES,
                        timeout=timeout,
                    )
                )
            except MediaDownloadError as exc:
                logger.warning("Pollinations: media download failed (%s)", exc.code)

    return result


_pollinations_provider: PollinationsProvider | None = None


def get_pollinations_provider() -> PollinationsProvider:
    """Return the singleton PollinationsProvider."""
    global _pollinations_provider
    if _pollinations_provider is None:
        _pollinations_provider = PollinationsProvider()
    return _pollinations_provider
