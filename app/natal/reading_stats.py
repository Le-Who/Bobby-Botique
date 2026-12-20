"""Content-free diagnostics for the most recent interpretations in this process."""

import logging
from collections import Counter, deque
from dataclasses import dataclass, field
from time import monotonic
from typing import Any

from app.errors import extract_error_code
from app.providers.stream_types import StreamCompleted


def failure_reason(exc: Exception) -> str:
    """Keep only known categories, never provider text or exception payloads."""
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, RuntimeError) and exc.args and isinstance(exc.args[0], str):
        message = exc.args[0]
        if code := extract_error_code(message):
            return code.value.lower()
        if message == "No Gemini keys available for the requested model plan":
            return "no_keys"
        if message.startswith("Local quota limit reached for "):
            return "quota_exceeded"
    if isinstance(exc, ConnectionError):
        return "network"
    if isinstance(exc, ValueError):
        return "invalid_request"
    return "unavailable"


@dataclass(slots=True)
class ReadingRun:
    process: str
    model: str = "local"
    tier: str = "default"
    repair_model: str = ""
    repair_tier: str = ""
    calls: int = 0
    aspect_original: int = 0
    aspect_local: int = 0
    original: int = 0
    requested: int = 0
    repaired: int = 0
    local: int = 0
    repair_tokens: int | None = None
    reasons: Counter[str] = field(default_factory=Counter)
    started: float = field(default_factory=monotonic)
    duration_ms: int = 0

    def used(self, name: str) -> None:
        if self.calls == 1:
            self.model = name
        else:
            self.repair_model = name

    def tokens(self, total: int | None) -> None:
        if self.calls > 1:
            self.repair_tokens = total

    def completed(self, event: StreamCompleted) -> None:
        self.used(event.route.actual_model)
        tier = event.route.actual_service_tier or self.tier
        if self.calls == 1:
            self.tier = tier
        else:
            self.repair_tier = tier

    def finish(self) -> None:
        self.duration_ms = round((monotonic() - self.started) * 1000)
        _RECENT.append(self)
        if self.reasons:
            logging.getLogger(__name__).info(
                "Reading process=%s calls=%d kept=%d corrected=%d local=%d reasons=%s",
                self.process,
                self.calls,
                self.original,
                self.repaired,
                self.local,
                dict(self.reasons),
            )


_RECENT: deque[ReadingRun] = deque(maxlen=500)


def reading_statistics() -> list[dict[str, Any]]:
    groups: dict[tuple[str, str, str, str, str], list[ReadingRun]] = {}
    for run in reversed(tuple(_RECENT)):
        groups.setdefault(
            (run.process, run.model, run.tier, run.repair_model or run.model, run.repair_tier or run.tier), []
        ).append(run)
    result = []
    for (process, model, tier, editor, editor_tier), runs in groups.items():
        reasons: Counter[str] = Counter()
        for run in runs:
            reasons.update(run.reasons)
        result.append(
            {
                "process": process,
                "model": model,
                "tier": tier,
                "editor": editor,
                "editor_tier": editor_tier,
                "count": len(runs),
                "first_pass": sum(r.calls == 1 and not r.local and not r.aspect_local for r in runs),
                "aspect_original": sum(r.aspect_original for r in runs),
                "aspect_local": sum(r.aspect_local for r in runs),
                "repairs": sum(r.calls > 1 for r in runs),
                "requested": sum(r.requested for r in runs),
                "repaired": sum(r.repaired for r in runs),
                "original": sum(r.original for r in runs),
                "local": sum(r.local for r in runs),
                "average_ms": round(sum(r.duration_ms for r in runs) / len(runs)),
                "repair_tokens": sum(r.repair_tokens or 0 for r in runs),
                "measured": sum(r.repair_tokens is not None for r in runs),
                "reasons": dict(reasons),
            }
        )
    return result
