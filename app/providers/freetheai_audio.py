"""FreeTheAI audio generation provider — Lyria models.

Uses ``https://api.freetheai.xyz/v1/chat/completions`` with Lyria model slugs.

Supported models:
    or/google/lyria-3-pro-preview   — full song generation (~3 min)
    or/google/lyria-3-clip-preview  — short clip (~30s)

The FreeTheAI API wraps Google's Lyria music generation behind the standard
OpenAI-compatible chat completions endpoint.  The response may contain:
- Audio data as a URL in ``choices[0].message.content``
- Audio data as base64 inline
- A mix of text + audio link

We parse all variants and return raw audio bytes ready for Telegram ``send_audio()``.
"""

from __future__ import annotations

import base64
import logging
import re
from dataclasses import dataclass
from functools import partial
from urllib.parse import urlsplit

import httpx

from app.config import get_freetheai_keys
from app.providers.freetheai_media import FreeTheAIMediaEndpoint
from app.utils.media_download import (
    AUDIO_MIME_TYPES,
    MAX_AUDIO_DOWNLOAD_BYTES,
    MediaDownloadError,
    download_media,
)

logger = logging.getLogger(__name__)

LYRIA_MODELS: frozenset[str] = frozenset(
    {
        "or/google/lyria-3-pro-preview",
        "or/google/lyria-3-clip-preview",
    }
)

LYRIA_MODEL_LABELS: dict[str, str] = {
    "or/google/lyria-3-pro-preview": "🎵 Lyria Pro",
    "or/google/lyria-3-clip-preview": "🎶 Lyria Clip",
}

LYRIA_DEFAULT: str = "or/google/lyria-3-clip-preview"

_FTA_CHAT_URL = "https://api.freetheai.xyz/v1/chat/completions"
_AUDIO_TIMEOUT = 300.0


_AUDIO_URL_RE = re.compile(
    r'https?://[^\s"\'<>]+\.(?:mp3|wav|ogg|m4a|flac|webm|opus)(?:[?#][^\s"\'<>()]*)?',
    re.IGNORECASE,
)
_B64_AUDIO_RE = re.compile(
    r"data:audio/[a-z0-9]+;base64,([A-Za-z0-9+/=]+)",
    re.IGNORECASE,
)


def is_lyria_model(model_name: str) -> bool:
    """Check if a model is a Lyria audio generation model."""
    return model_name in LYRIA_MODELS


@dataclass
class AudioGenResult:
    """Result of a FreeTheAI audio generation call."""

    success: bool
    audio_bytes: bytes = b""
    mime_type: str = "audio/mpeg"
    text_content: str = ""
    error_message: str = ""
    model_used: str = ""
    duration_s: float = 0.0

    def output_fields(self) -> dict[str, int]:
        return {"output_bytes": len(self.audio_bytes or b"")}


_endpoint = FreeTheAIMediaEndpoint(
    "Lyria", "audio_generation", "freetheai_audio", _AUDIO_TIMEOUT, logger, lambda: get_freetheai_keys()
)
_pick_key = _endpoint.pick_key
_suspend_lyria_key = _endpoint.suspend
_lyria_key_health = _endpoint.health


def _extract_audio_from_response(content: str) -> tuple[bytes | None, str, str]:
    """Parse the response content to extract audio data.

    Returns:
        (audio_bytes, mime_type, remaining_text)
    """
    b64_match = _B64_AUDIO_RE.search(content)
    if b64_match:
        max_encoded_chars = ((MAX_AUDIO_DOWNLOAD_BYTES + 2) // 3) * 4
        if len(b64_match.group(1)) > max_encoded_chars:
            return None, "audio/mpeg", content.strip()
        try:
            audio_data = base64.b64decode(b64_match.group(1), validate=True)
            if len(audio_data) > MAX_AUDIO_DOWNLOAD_BYTES:
                return None, "audio/mpeg", content.strip()
            full_match = b64_match.group(0)
            if "audio/wav" in full_match:
                mime = "audio/wav"
            elif "audio/ogg" in full_match or "audio/opus" in full_match:
                mime = "audio/ogg"
            else:
                mime = "audio/mpeg"
            remaining = content[: b64_match.start()] + content[b64_match.end() :]
            return audio_data, mime, remaining.strip()
        except Exception:
            pass

    return None, "audio/mpeg", content.strip()


class FreeTheAIAudioProvider:
    """Music generation via FreeTheAI using Lyria models."""

    async def generate(self, prompt: str, model: str = LYRIA_DEFAULT) -> AudioGenResult:
        from app.runtime_settings.result_execution import run_result_process

        async def execute(candidate: str, explicit: bool) -> AudioGenResult:
            return await self._generate_one_model(prompt, candidate, _honor_model=explicit)

        return await run_result_process(
            "music.fta",
            model,
            execute,
            success=lambda result: result.success,
            terminal=lambda result: result.error_message in {"no_keys", "unauthorized"},
            timeout=300,
            on_timeout=lambda: AudioGenResult(False, error_message="timeout"),
        )

    async def _generate_one_model(
        self,
        prompt: str,
        model: str = LYRIA_DEFAULT,
        *,
        _honor_model: bool = False,
    ) -> AudioGenResult:
        """Generate music from a text prompt.

        Args:
            prompt: Text description of the desired music.
            model: One of LYRIA_MODELS.

        Returns:
            AudioGenResult with raw audio bytes on success.
        """
        if not _honor_model and model not in LYRIA_MODELS:
            model = LYRIA_DEFAULT

        selected = _pick_key()
        if selected is None:
            logger.warning("Lyria: no FreeTheAI keys available")
            return AudioGenResult(False, error_message="no_keys")
        payload = {
            "model": model,
            "messages": [
                {"role": "user", "content": prompt},
            ],
            "stream": False,
        }
        return await _endpoint.post(
            _FTA_CHAT_URL, payload, selected, len(prompt), partial(AudioGenResult, model_used=model), _decode_audio
        )


async def _decode_audio(
    data: dict, model: str, key_id: str, elapsed: float, make_result: partial[AudioGenResult]
) -> AudioGenResult:
    choices = data.get("choices", [])
    if not choices:
        logger.warning("Lyria: empty choices in response")
        return make_result(False, error_message="empty_response")

    message = choices[0].get("message", {})
    content = message.get("content", "")

    if not content:
        logger.warning("Lyria: empty content in response")
        return make_result(False, error_message="empty_content")

    audio_data, mime_type, remaining_text = _extract_audio_from_response(content)

    if audio_data:
        logger.info(
            "Lyria: success (inline) — %.1fKB in %.1fs (model=%s key_id=%s)",
            len(audio_data) / 1024,
            elapsed,
            model,
            key_id,
        )
        return make_result(
            True, audio_bytes=audio_data, mime_type=mime_type, text_content=remaining_text, duration_s=elapsed
        )

    url_match = _AUDIO_URL_RE.search(content)
    if url_match:
        audio_url = url_match.group(0)
        remaining = content[: url_match.start()] + content[url_match.end() :]
        try:
            audio_data = await download_media(
                audio_url,
                allowed_mime_types=AUDIO_MIME_TYPES,
                max_bytes=MAX_AUDIO_DOWNLOAD_BYTES,
                timeout=120.0,
            )

            url_lower = urlsplit(audio_url).path.lower()
            if url_lower.endswith(".wav"):
                mime_type = "audio/wav"
            elif url_lower.endswith((".ogg", ".opus")):
                mime_type = "audio/ogg"
            else:
                mime_type = "audio/mpeg"

            logger.info(
                "Lyria: success (URL download) — %.1fKB in %.1fs (model=%s)",
                len(audio_data) / 1024,
                elapsed,
                model,
            )
            return make_result(
                True, audio_bytes=audio_data, mime_type=mime_type, text_content=remaining.strip(), duration_s=elapsed
            )
        except MediaDownloadError as dl_exc:
            logger.error("Lyria: media download failed (%s)", dl_exc.code)
            return make_result(False, error_message="download_failed", text_content=remaining.strip())

    logger.warning("Lyria: response contained text but no audio data (model=%s)", model)
    return make_result(False, error_message="no_audio_in_response", text_content=content)


_lyria_provider: FreeTheAIAudioProvider | None = None


def get_lyria_provider() -> FreeTheAIAudioProvider:
    """Return the singleton FreeTheAIAudioProvider."""
    global _lyria_provider
    if _lyria_provider is None:
        _lyria_provider = FreeTheAIAudioProvider()
    return _lyria_provider
