from __future__ import annotations

import hashlib
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Protocol

import httpx

from app.observability.workload_events import start_workload_attempt


class MediaOutput(Protocol):
    success: bool
    error_message: str

    def output_fields(self) -> dict[str, int]: ...


@dataclass
class FreeTheAIMediaEndpoint:
    label: str
    workload: str
    origin: str
    timeout: float
    logger: logging.Logger
    keys: Callable[[], list[str]]
    health: dict[str, datetime] = field(default_factory=dict)

    def pick_key(self) -> tuple[str, str] | None:
        keys = self.keys()
        if not keys:
            return None
        now = datetime.now(UTC)
        for key in keys:
            key_hash = hashlib.sha256(key.encode()).hexdigest()[:16]
            until = self.health.get(key_hash)
            if until is None or now >= until:
                return key, key_hash
        for key_hash, until in tuple(self.health.items()):
            if now >= until:
                del self.health[key_hash]
        return None

    def suspend(self, key_hash: str, cooldown: timedelta | None = None) -> None:
        if len(self.keys()) <= 1:
            self.logger.info("%s: single-key mode, skipping suspension for %s…", self.label, key_hash[:8])
            return
        duration = cooldown or timedelta(seconds=60)
        self.health[key_hash] = datetime.now(UTC) + duration
        self.logger.warning("%s key %s… suspended for %.0fs", self.label, key_hash[:8], duration.total_seconds())

    async def post[R: MediaOutput](
        self,
        url: str,
        payload: dict,
        selected: tuple[str, str],
        prompt_chars: int,
        make_result: partial[R],
        decode: Callable[[dict, str, str, float, partial[R]], Awaitable[R]],
        *,
        input_image_chars: int | None = None,
    ) -> R:
        model = payload["model"]
        key, key_hash = selected
        key_id = key_hash[:8]
        begin = partial(
            start_workload_attempt,
            workload=self.workload,
            provider="freetheai",
            model=model,
            api_key=key,
            key_hash=key_hash,
            origin=self.origin,
        )
        headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
        if input_image_chars is None:
            attempt = begin(prompt_chars=prompt_chars)
            metadata = ""
        else:
            present = bool(input_image_chars)
            attempt = begin(has_input_image=present, input_image_chars=input_image_chars, prompt_chars=prompt_chars)
            metadata = f" has_input_image={present} input_image_chars={input_image_chars}"
        self.logger.info("%s: model=%s key_id=%s prompt_len=%d%s", self.label, model, key_id, prompt_chars, metadata)
        started = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                attempt.record_dispatch()
                response = await client.post(url, json=payload, headers=headers)
            elapsed = time.monotonic() - started
            status = response.status_code
            if status == 200:
                result = await decode(response.json(), model, key_id, elapsed, make_result)
            else:
                self.logger.error(
                    "%s: HTTP %d after %.1fs (model=%s key_id=%s)", self.label, status, elapsed, model, key_id
                )
                if status == 429:
                    self.suspend(key_hash, timedelta(seconds=120))
                    reason = "rate_limited"
                elif status in (401, 403):
                    self.suspend(key_hash, timedelta(minutes=30))
                    reason = "auth_error"
                else:
                    reason = f"http_{status}"
                result = make_result(False, error_message=reason)
            attempt.finish(
                outcome="succeeded" if result.success else "failed",
                level="info" if result.success else "warning",
                reason_code=result.error_message or None,
                **result.output_fields(),
            )
            return result
        except TimeoutError as exc:
            self.logger.error("%s: timeout after %.0fs (model=%s)", self.label, self.timeout, model)
            attempt.fail(exc, reason_code="timeout")
            return make_result(False, error_message="timeout")
        except Exception as exc:
            error_type = type(exc).__name__
            self.logger.error("%s: unexpected error (error_type=%s)", self.label, error_type)
            attempt.fail(exc, reason_code="unexpected")
            return make_result(False, error_message=f"unexpected:{error_type}")
