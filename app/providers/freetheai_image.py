"""FreeTheAI image generation provider.

Uses ``https://api.freetheai.xyz/v1/images/generations`` with Bearer auth.

Supported models:
    vhr/gpt_image_2          — GPT Image 2 via FTA
    vhr/nano_banana_2        — NanoBanana v2
    vhr/bytedance_seedream_v4 — ByteDance SeedReam v4

Response may contain either ``b64_json`` or ``url`` — both are handled.
"""

from __future__ import annotations

import base64
import logging
from dataclasses import dataclass, field
from functools import partial

import httpx

from app.config import get_freetheai_keys
from app.providers.freetheai_media import FreeTheAIMediaEndpoint
from app.utils.media_download import (
    IMAGE_MIME_TYPES,
    MAX_IMAGE_DOWNLOAD_BYTES,
    MediaDownloadError,
    download_media,
)

logger = logging.getLogger(__name__)

FTA_IMAGE_MODELS: list[str] = [
    "vhr/gpt_image_2",
    "img/gpt-image-2",
    "vhr/nano_banana_2",
    "vhr/bytedance_seedream_v4",
]
FTA_IMAGE_DEFAULT: str = "vhr/gpt_image_2"

FTA_IMAGE_MODEL_LABELS: dict[str, str] = {
    "vhr/gpt_image_2": "🎨 GPT Image 2 (vhr)",
    "img/gpt-image-2": "🖼️ GPT Image 2 (img)",
    "vhr/nano_banana_2": "🍌 NanoBanana 2",
    "vhr/bytedance_seedream_v4": "🌀 SeedReam v4",
}

_FTA_IMAGES_URL = "https://api.freetheai.xyz/v1/images/generations"
_FTA_EDITS_URL = "https://api.freetheai.xyz/v1/images/edits"
_FTA_IMAGE_TIMEOUT = 180.0


@dataclass
class FTAImageResult:
    """Result of a FreeTheAI image generation call."""

    success: bool
    images: list[bytes] = field(default_factory=list)
    error_message: str = ""
    model_used: str = ""
    key_suffix: str = ""

    def output_fields(self) -> dict[str, int]:
        return {"result_count": len(self.images), "output_bytes": sum(map(len, self.images))}


_endpoint = FreeTheAIMediaEndpoint(
    "FTA Image", "image_generation", "freetheai_image", _FTA_IMAGE_TIMEOUT, logger, lambda: get_freetheai_keys()
)
_pick_key = _endpoint.pick_key
_suspend_fta_img_key = _endpoint.suspend
_fta_img_key_health = _endpoint.health


class FreeTheAIImageProvider:
    """Generates images via FreeTheAI's /v1/images/generations endpoint."""

    async def generate(
        self,
        prompt: str,
        model: str = FTA_IMAGE_DEFAULT,
        *,
        size: str | None = None,
        quality: str | None = None,
        image_base64: str | None = None,
    ) -> FTAImageResult:
        from app.runtime_settings.result_execution import run_result_process

        async def execute(candidate: str, explicit: bool) -> FTAImageResult:
            return await self._generate_one_model(
                prompt, candidate, size=size, quality=quality, image_base64=image_base64, _honor_model=explicit
            )

        return await run_result_process(
            "image.fta",
            model,
            execute,
            success=lambda result: result.success,
            terminal=lambda result: result.error_message in {"no_keys", "safety_blocked", "unauthorized"},
            timeout=180,
            on_timeout=lambda: FTAImageResult(False, error_message="timeout"),
        )

    async def _generate_one_model(
        self,
        prompt: str,
        model: str = FTA_IMAGE_DEFAULT,
        *,
        size: str | None = None,
        quality: str | None = None,
        image_base64: str | None = None,
        _honor_model: bool = False,
    ) -> FTAImageResult:
        """Generate or edit an image from a text prompt.

        Args:
            prompt: Text description of the desired image.
            model: One of FTA_IMAGE_MODELS.
            size: Optional size string (e.g. "1024x1024").
            quality: Optional quality string (e.g. "hd").
            image_base64: Optional base64 encoded image string for /edits.

        Returns:
            FTAImageResult with raw image bytes on success.
        """
        if not _honor_model and model not in FTA_IMAGE_MODELS:
            model = FTA_IMAGE_DEFAULT

        selected = _pick_key()
        if selected is None:
            logger.warning("FTA Image: no FreeTheAI keys available")
            return FTAImageResult(False, error_message="no_keys")
        payload: dict = {
            "model": model,
            "prompt": prompt,
        }
        if size:
            payload["size"] = size
        if quality:
            payload["quality"] = quality

        endpoint_url = _FTA_IMAGES_URL
        if image_base64:
            payload["image"] = image_base64
            endpoint_url = _FTA_EDITS_URL
        key = selected[0]
        make_result = partial(FTAImageResult, model_used=model, key_suffix=key[-4:] if len(key) >= 4 else "????")
        return await _endpoint.post(
            endpoint_url,
            payload,
            selected,
            len(prompt),
            make_result,
            _decode_images,
            input_image_chars=len(image_base64 or ""),
        )


async def _decode_images(
    data: dict, model: str, key_id: str, elapsed: float, make_result: partial[FTAImageResult]
) -> FTAImageResult:
    images_bytes: list[bytes] = []
    items = data.get("data") or []

    for item in items:
        b64 = item.get("b64_json")
        if b64:
            max_encoded_chars = ((MAX_IMAGE_DOWNLOAD_BYTES + 2) // 3) * 4
            if not isinstance(b64, str) or len(b64) > max_encoded_chars:
                logger.warning("FTA Image: rejected oversized b64 image")
                continue
            try:
                decoded = base64.b64decode(b64, validate=True)
            except ValueError, TypeError:
                logger.warning("FTA Image: rejected invalid b64 image")
                continue
            if len(decoded) > MAX_IMAGE_DOWNLOAD_BYTES:
                logger.warning("FTA Image: rejected oversized decoded image")
                continue
            images_bytes.append(decoded)
            continue
        url = item.get("url")
        if url:
            try:
                images_bytes.append(
                    await download_media(
                        url,
                        allowed_mime_types=IMAGE_MIME_TYPES,
                        max_bytes=MAX_IMAGE_DOWNLOAD_BYTES,
                        timeout=120.0,
                    )
                )
            except MediaDownloadError as dl_exc:
                logger.warning("FTA Image: media download failed (%s)", dl_exc.code)

    if not images_bytes:
        logger.warning("FTA Image: response contained no images (model=%s)", model)
        return make_result(False, error_message="empty_response")

    logger.info(
        "FTA Image: success — %d image(s) in %.1fs (model=%s key_id=%s)",
        len(images_bytes),
        elapsed,
        model,
        key_id,
    )
    return make_result(True, images=images_bytes)


_fta_image_provider: FreeTheAIImageProvider | None = None


def get_fta_image_provider() -> FreeTheAIImageProvider:
    """Return the singleton FreeTheAIImageProvider."""
    global _fta_image_provider
    if _fta_image_provider is None:
        _fta_image_provider = FreeTheAIImageProvider()
    return _fta_image_provider
