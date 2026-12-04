"""
Gemini native image generation provider.

Uses the google-genai SDK's `client.aio.interactions.create()` endpoint.
Keys are selected from the same GEMINI_API_KEYS pool but tracked via an
*independent* in-memory RPD (requests-per-day) counter so that Imagen quota
exhaustion does NOT suspend keys for LLM chat or audio traffic.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import time
from collections.abc import Awaitable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, cast

from app.config import (
    GEMINI_IMAGE_MODEL,
    LEGACY_IMAGEN_MODELS,
    settings,
)
from app.observability.workload_events import start_workload_attempt
from app.process_policies import resolve_process
from app.providers.gemini import get_single_attempt_genai_client as get_cached_genai_client
from app.runtime_settings.budgets import effective
from app.runtime_settings.lifecycle import operation_snapshot, runtime_settings_scope

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)

SUPPORTED_ASPECT_RATIOS: tuple[str, ...] = (
    "1:1",
    "3:4",
    "4:3",
    "9:16",
    "16:9",
)

ASPECT_RATIO_LABELS: dict[str, str] = {
    "1:1": "◻️ 1:1",
    "3:4": "📱 3:4",
    "4:3": "🖥️ 4:3",
    "9:16": "📲 9:16",
    "16:9": "🎬 16:9",
}

MODEL_LABELS: dict[str, str] = {
    GEMINI_IMAGE_MODEL: "✨ Gemini Image",
    **dict.fromkeys(LEGACY_IMAGEN_MODELS, "✨ Gemini Image"),
}


import datetime as _datetime
import hashlib as _hashlib

_KEY_DAY_BUCKET: dict[str, dict] = {}
_KEY_BUCKET_LOCK = asyncio.Lock()
_USER_DAY_BUCKET: dict[int, dict[str, float | int]] = {}
_USER_BUCKET_LOCK = asyncio.Lock()
_RESERVE_QUOTA = """
local current = tonumber(redis.call('GET', KEYS[1]) or '0')
if current >= tonumber(ARGV[1]) then return 0 end
redis.call('INCR', KEYS[1])
redis.call('EXPIREAT', KEYS[1], ARGV[2])
return 1
"""


class QuotaReservationUnavailable(RuntimeError):
    """Quota storage did not confirm admission; do not bypass it locally."""


def _day_bucket_key(api_key: str) -> str:
    """Short, stable, non-reversible identifier for an API key."""
    return _hashlib.sha256(api_key.encode()).hexdigest()[:12]


def _next_midnight_ts() -> int:
    """UNIX timestamp of the next UTC midnight (integer, for Redis EXPIREAT)."""
    now = _datetime.datetime.now(_datetime.UTC)
    tomorrow = (now + _datetime.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return int(tomorrow.timestamp())


def _redis_imagen_key(api_key: str) -> str:
    return f"imagen:rpd:{_day_bucket_key(api_key)}"


async def _redis_get_usage(api_key: str) -> int | None:
    """Return usage count from Redis, or None if Redis is unavailable."""
    try:
        from app.cache import redis_client

        if redis_client is None:
            return None
        val = await redis_client.get(_redis_imagen_key(api_key))
        return int(val) if val is not None else 0
    except Exception as exc:
        logger.debug("Imagen Redis get failed (falling back to memory): %s", type(exc).__name__)
        return None


async def _redis_increment_usage(api_key: str) -> int | None:
    """Atomically increment Redis counter and set expiry. Returns new count or None."""
    try:
        from app.cache import redis_client

        if redis_client is None:
            return None
        rk = _redis_imagen_key(api_key)
        new_val: int = await redis_client.incr(rk)  # type: ignore[assignment]
        if new_val == 1:
            await redis_client.expireat(rk, _next_midnight_ts())
        return new_val
    except Exception as exc:
        logger.debug("Imagen Redis incr failed (falling back to memory): %s", type(exc).__name__)
        return None


async def _get_key_usage(api_key: str) -> int:
    """Return today's Imagen request count for the given key."""
    redis_result = await _redis_get_usage(api_key)
    if redis_result is not None:
        return redis_result

    async with _KEY_BUCKET_LOCK:
        bk = _day_bucket_key(api_key)
        entry = _KEY_DAY_BUCKET.get(bk)
        if entry is None:
            return 0
        if time.time() >= entry["reset_ts"]:
            _KEY_DAY_BUCKET[bk] = {"count": 0, "reset_ts": float(_next_midnight_ts())}
            return 0
        return entry["count"]


async def _reserve_generation_usage(api_key: str, model: str) -> bool:
    from app.repos.keys import gemini_minute_quota, get_model_minute_limit

    minute = None
    scope = f"{hashlib.sha256(api_key.encode()).hexdigest()}:{model}"
    try:
        async with asyncio.timeout(30):
            limit = await get_model_minute_limit(model)
            if limit is not None:
                minute, _ = await gemini_minute_quota.reserve(scope, limit, pending_for=30)
                if minute is None:
                    return False
            admitted = await _reserve_key_usage(api_key)
            if minute is not None:
                if admitted:
                    await gemini_minute_quota.commit(scope, minute)
                else:
                    await gemini_minute_quota.release_unsent(scope, minute)
            return admitted
    except Exception as error:
        raise QuotaReservationUnavailable from error


async def _reserve_key_usage(api_key: str) -> bool:
    """Reserve before an SDK attempt, counting failures and concurrent callers."""
    from app.cache import redis_client

    limit = int(effective("gemini-image", await operation_snapshot())["daily_per_key"])
    if redis_client is not None:
        try:
            async with asyncio.timeout(5.0):
                pending = redis_client.eval(_RESERVE_QUOTA, 1, _redis_imagen_key(api_key), limit, _next_midnight_ts())
                return bool(await cast(Awaitable[object], pending))
        except Exception as error:
            logger.warning("Imagen quota reservation unavailable: %s", type(error).__name__)
            raise QuotaReservationUnavailable from error
    async with _KEY_BUCKET_LOCK:
        key = _day_bucket_key(api_key)
        entry = _KEY_DAY_BUCKET.get(key)
        if entry is None or time.time() >= entry["reset_ts"]:
            entry = {"count": 0, "reset_ts": float(_next_midnight_ts())}
            _KEY_DAY_BUCKET[key] = entry
        if entry["count"] >= limit:
            return False
        entry["count"] += 1
        return True


async def _increment_key_usage(api_key: str) -> int:
    """Increment today's counter (Redis preferred) and return the new count."""
    redis_result = await _redis_increment_usage(api_key)
    if redis_result is not None:
        return redis_result

    async with _KEY_BUCKET_LOCK:
        bk = _day_bucket_key(api_key)
        now = time.time()
        entry = _KEY_DAY_BUCKET.get(bk)
        if entry is None or now >= entry["reset_ts"]:
            _KEY_DAY_BUCKET[bk] = {"count": 1, "reset_ts": float(_next_midnight_ts())}
            return 1
        entry["count"] += 1
        return entry["count"]


async def _redis_consume_user_quota(user_id: int, limit: int) -> bool | None:
    """Atomically consume one user generation slot, or return None without Redis."""
    try:
        from app.cache import redis_client

        if redis_client is None:
            return None
        key = f"imagen:user_daily:{user_id}:{_datetime.datetime.now(_datetime.UTC):%Y%m%d}"
        async with asyncio.timeout(5.0):
            pending = redis_client.eval(_RESERVE_QUOTA, 1, key, limit, _next_midnight_ts())
            return bool(await cast(Awaitable[object], pending))
    except Exception as exc:
        logger.warning("Imagen user quota reservation unavailable: %s", type(exc).__name__)
        raise QuotaReservationUnavailable from exc


async def _consume_user_daily_quota(user_id: int | None) -> bool:
    """Reserve one of the configured per-user Imagen generations for today."""
    limit = int(effective("gemini-image", await operation_snapshot())["daily_per_user"])
    if user_id is None or limit <= 0:
        return True

    redis_result = await _redis_consume_user_quota(user_id, limit)
    if redis_result is not None:
        return redis_result

    async with _USER_BUCKET_LOCK:
        now = time.time()
        entry = _USER_DAY_BUCKET.get(user_id)
        if entry is None or now >= float(entry["reset_ts"]):
            _USER_DAY_BUCKET[user_id] = {"count": 1, "reset_ts": float(_next_midnight_ts())}
            return True
        current = int(entry["count"])
        if current >= limit:
            return False
        entry["count"] = current + 1
        return True


@dataclass
class ImageGenResult:
    """Result of a single image generation call."""

    success: bool
    images: list[bytes] = field(default_factory=list)
    error_message: str = ""
    model_used: str = ""
    key_suffix: str = ""


class ImagenProvider:
    """
    Generates images via Gemini with automatic key rotation.

    Key selection strategy:
        1. Use the same GEMINI_API_KEYS pool (from settings).
        2. Skip any key that has reached IMAGE_GEN_RPD_PER_KEY today.
        3. On API error (quota / safety / overload), rotate to next key.
        4. Reserve one per-key request before every SDK attempt, including failures.

    This approach ensures Imagen quota exhaustion NEVER touches the
    `key_status` table used by LLM/streaming, preventing cross-service
    impact.
    """

    async def generate(
        self,
        prompt: str,
        model: str = GEMINI_IMAGE_MODEL,
        aspect_ratio: str = "1:1",
        number_of_images: int = 1,
        user_id: int | None = None,
    ) -> ImageGenResult:
        """Generate with the exact configured Gemini image chain, charging user quota once."""
        snapshot = await operation_snapshot()
        async with runtime_settings_scope(snapshot):
            policy = await resolve_process("image.gemini", (GEMINI_IMAGE_MODEL,))
            loop = asyncio.get_running_loop()
            deadline = loop.time() + effective("gemini-image", snapshot)["timeout_seconds"]
            model_plan = policy.models if policy.explicit else (model,)
            result = ImageGenResult(False, error_message="all_models_failed")
            for index, candidate in enumerate(model_plan):
                if loop.time() >= deadline:
                    return ImageGenResult(False, error_message="timeout", model_used=result.model_used or candidate)
                result = await self._generate_one_model(
                    prompt,
                    candidate,
                    aspect_ratio,
                    number_of_images,
                    user_id=user_id,
                    _consume_quota=index == 0,
                    _honor_model=policy.explicit,
                    deadline=deadline,
                )
                if result.success or result.error_message in {
                    "no_keys",
                    "user_daily_limit",
                    "quota_exhausted",
                    "quota_unavailable",
                    "paid_tier_required",
                    "safety_blocked",
                    "image_attempts_disabled",
                    "timeout",
                }:
                    break
            return result

    async def _generate_one_model(
        self,
        prompt: str,
        model: str = GEMINI_IMAGE_MODEL,
        aspect_ratio: str = "1:1",
        number_of_images: int = 1,
        user_id: int | None = None,
        *,
        _consume_quota: bool = True,
        _honor_model: bool = False,
        deadline: float,
    ) -> ImageGenResult:
        """
        Generate images from a text prompt.

        Args:
            prompt: Text description of the desired image.
            model: Current Gemini image model or a retired Imagen 4 alias.
            aspect_ratio: One of SUPPORTED_ASPECT_RATIOS.
            number_of_images: Legacy compatibility argument. The current
                Gemini endpoint issues one generation request per call.

        Returns:
            ImageGenResult with raw image bytes on success.
        """
        if aspect_ratio not in SUPPORTED_ASPECT_RATIOS:
            aspect_ratio = "1:1"
        if not _honor_model and model != GEMINI_IMAGE_MODEL:
            model = GEMINI_IMAGE_MODEL
        if number_of_images != 1:
            logger.info(
                "Gemini image generation supports one request result per call; ignoring number_of_images=%d",
                number_of_images,
            )

        keys: list[str] = list(settings.GEMINI_API_KEYS)
        if not keys:
            return ImageGenResult(success=False, error_message="no_keys")
        budget = effective("gemini-image", await operation_snapshot())
        max_retries = min(int(budget["max_attempts_per_model"]), len(keys))
        if max_retries <= 0:
            return ImageGenResult(False, error_message="image_attempts_disabled", model_used=model)
        daily_per_key = int(budget["daily_per_key"])
        if daily_per_key <= 0:
            return ImageGenResult(False, error_message="quota_exhausted", model_used=model)
        try:
            async with asyncio.timeout_at(deadline):
                user_admitted = not _consume_quota or await _consume_user_daily_quota(user_id)
        except TimeoutError:
            return ImageGenResult(False, error_message="timeout", model_used=model)
        except QuotaReservationUnavailable:
            return ImageGenResult(success=False, error_message="quota_unavailable")
        if not user_admitted:
            logger.info("Imagen user daily limit reached: user=%s", user_id)
            return ImageGenResult(success=False, error_message="user_daily_limit")
        last_error = ""
        for attempt_number in range(max_retries):
            if asyncio.get_running_loop().time() >= deadline:
                return ImageGenResult(False, error_message="timeout", model_used=model)
            selected_key: str | None = None
            try:
                async with asyncio.timeout_at(deadline):
                    for key in keys:
                        if await _reserve_generation_usage(key, model):
                            selected_key = key
                            break
            except TimeoutError:
                return ImageGenResult(False, error_message="timeout", model_used=model)
            except QuotaReservationUnavailable:
                return ImageGenResult(success=False, error_message="quota_unavailable")

            if selected_key is None:
                logger.warning(
                    "Imagen: all %d keys exhausted for today (RPD limit=%d)",
                    len(keys),
                    daily_per_key,
                )
                return ImageGenResult(
                    success=False,
                    error_message="quota_exhausted",
                )

            key_suffix = selected_key[-4:] if len(selected_key) >= 4 else "????"
            key_id = _day_bucket_key(selected_key)
            workload_attempt = start_workload_attempt(
                workload="image_generation",
                provider="gemini",
                model=model,
                api_key=selected_key,
                key_hash=key_id,
                origin="imagen_provider",
                attempt_number=attempt_number + 1,
                max_attempts=max_retries,
                aspect_ratio=aspect_ratio,
                prompt_chars=len(prompt),
            )
            logger.info(
                "Imagen: attempt=%d/%d model=%s ratio=%s key_id=%s",
                attempt_number + 1,
                max_retries,
                model,
                aspect_ratio,
                key_id,
            )

            client = get_cached_genai_client(selected_key)

            try:
                async with asyncio.timeout_at(deadline):
                    workload_attempt.record_dispatch()
                    response = await client.aio.interactions.create(
                        model=model,
                        input=prompt,
                        store=False,
                        response_format={
                            "type": "image",
                            "aspect_ratio": aspect_ratio,
                        },
                    )

                images_bytes: list[bytes] = []
                output_image = getattr(response, "output_image", None)
                encoded_data = getattr(output_image, "data", None)
                if encoded_data:
                    images_bytes.append(base64.b64decode(encoded_data, validate=True))

                if not images_bytes:
                    logger.warning(
                        "Imagen: response contained no images (model=%s key_id=%s)",
                        model,
                        key_id,
                    )
                    keys = [k for k in keys if k != selected_key]
                    last_error = "empty_response"
                    workload_attempt.finish(outcome="failed", level="warning", reason_code=last_error)
                    continue

                logger.info(
                    "Imagen: success — %d image(s) generated (model=%s key_id=%s)",
                    len(images_bytes),
                    model,
                    key_id,
                )
                workload_attempt.finish(
                    outcome="succeeded",
                    result_count=len(images_bytes),
                    output_bytes=sum(len(image) for image in images_bytes),
                )
                return ImageGenResult(
                    success=True,
                    images=images_bytes,
                    model_used=model,
                    key_suffix=key_suffix,
                )

            except TimeoutError as exc:
                logger.error(
                    "Imagen: timeout after %.0fs (model=%s key_id=%s)",
                    budget["timeout_seconds"],
                    model,
                    key_id,
                )
                workload_attempt.fail(exc, reason_code="timeout")
                last_error = "timeout"
                keys = [k for k in keys if k != selected_key]

            except asyncio.CancelledError:
                workload_attempt.finish(outcome="cancelled", level="warning", reason_code="cancelled")
                raise

            except Exception as exc:
                err_lower = str(exc).lower()
                status_code = getattr(exc, "status_code", None)
                if status_code is None:
                    status_code = getattr(exc, "code", None)
                logger.error(
                    "Imagen: API failure (key_id=%s status=%s error_type=%s)",
                    key_id,
                    status_code,
                    type(exc).__name__,
                )

                if "paid plan" in err_lower or "limit: 0" in err_lower:
                    reason_code = "paid_tier_required"
                elif status_code == 429 or "quota" in err_lower or "resource_exhausted" in err_lower:
                    reason_code = "quota"
                elif status_code == 400 or "safety" in err_lower or "block" in err_lower:
                    reason_code = "safety_blocked"
                elif status_code in {500, 502, 503, 504} or "unavailable" in err_lower or "overloaded" in err_lower:
                    reason_code = "overloaded"
                else:
                    reason_code = "unexpected"
                workload_attempt.fail(
                    exc,
                    reason_code=reason_code,
                    status_code=status_code if isinstance(status_code, int) else None,
                )

                if "paid plan" in err_lower or "limit: 0" in err_lower:
                    return ImageGenResult(
                        success=False,
                        error_message="paid_tier_required",
                        model_used=model,
                        key_suffix=key_suffix,
                    )
                elif (
                    status_code == 429
                    or "quota" in err_lower
                    or "resource_exhausted" in err_lower
                    or "429" in err_lower
                ):
                    last_error = "quota"
                    keys = [k for k in keys if k != selected_key]

                elif status_code == 400 or "safety" in err_lower or "block" in err_lower:
                    return ImageGenResult(
                        success=False,
                        error_message="safety_blocked",
                        model_used=model,
                        key_suffix=key_suffix,
                    )

                elif status_code in {500, 502, 503, 504} or "unavailable" in err_lower or "overloaded" in err_lower:
                    last_error = "overloaded"
                    keys = [k for k in keys if k != selected_key]

                else:
                    last_error = f"unexpected:{type(exc).__name__}"
                    keys = [k for k in keys if k != selected_key]

            if not keys:
                break

        return ImageGenResult(
            success=False,
            error_message=last_error or "all_keys_failed",
            model_used=model,
        )


_imagen_provider: ImagenProvider | None = None


def get_imagen_provider() -> ImagenProvider:
    """Return the singleton ImagenProvider."""
    global _imagen_provider
    if _imagen_provider is None:
        _imagen_provider = ImagenProvider()
    return _imagen_provider
