"""Typed values shared by provider streaming and its non-UI consumers.

This module intentionally contains no Telegram or provider SDK imports.  It is
the stable boundary between routing/provider code and response delivery.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from io import StringIO

from pydantic import BaseModel

from app.errors import ErrorCode


class ProviderStreamProtocolError(RuntimeError):
    """A provider adapter violated the typed stream event contract."""


class PromptRole(StrEnum):
    USER = "user"
    MODEL = "model"


class ThinkingLevel(StrEnum):
    AUTO = "auto"
    OFF = "off"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


SEARCH_SIGNAL = "[NEED_WEB]"


class GroundingMode(StrEnum):
    NONE = "none"
    PROVIDED_CONTEXT = "provided_context"
    PROVIDER_SEARCH = "provider_search"
    PROVIDER_SEARCH_REQUIRED = "provider_search_required"


class Workload(StrEnum):
    INTERACTIVE = "interactive"
    QUICK_SEARCH = "quick_search"
    DEFERRED_RETRY = "deferred_retry"
    INLINE = "inline"


class ProviderKind(StrEnum):
    OPENAI = "openai"
    GEMINI = "gemini"
    VERTEX = "vertex"
    OPENROUTER = "openrouter"
    OPENCODE = "opencode"
    FREETHEAI = "freetheai"


class ServiceTier(StrEnum):
    DEFAULT = "default"
    FLEX = "flex"


class FinishKind(StrEnum):
    STOP = "stop"
    MAX_TOKENS = "max_tokens"
    SAFETY = "safety"
    RECITATION = "recitation"
    OTHER = "other"


class FailurePhase(StrEnum):
    BEFORE_TEXT = "before_text"
    AFTER_TEXT = "after_text"


class RetryDisposition(StrEnum):
    TRY_NEXT_KEY = "try_next_key"
    TRY_NEXT_MODEL = "try_next_model"
    RETRY_LATER = "retry_later"
    DO_NOT_RETRY = "do_not_retry"


class KeyDisposition(StrEnum):
    UNCHANGED = "unchanged"
    TRANSIENT_FAILURE = "transient_failure"
    RATE_LIMITED = "rate_limited"
    EXHAUSTED = "exhausted"
    INVALID = "invalid"


@dataclass(frozen=True, slots=True)
class TextPart:
    text: str

    def __post_init__(self) -> None:
        if not isinstance(self.text, str) or not self.text.strip():
            raise ValueError("TextPart.text must contain visible text")


@dataclass(frozen=True, slots=True)
class ImagePart:
    data: bytes
    mime_type: str
    needs_compression: bool = False
    cache_key: str | None = None
    task_type: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.data, bytes) or not self.data:
            raise ValueError("ImagePart.data must be non-empty bytes")
        if not isinstance(self.mime_type, str) or not self.mime_type.strip():
            raise ValueError("ImagePart.mime_type must be non-empty")
        if self.cache_key is not None and not self.cache_key.strip():
            raise ValueError("ImagePart.cache_key cannot be blank")
        if self.task_type is not None and not self.task_type.strip():
            raise ValueError("ImagePart.task_type cannot be blank")


type PromptPart = TextPart | ImagePart


@dataclass(frozen=True, slots=True)
class PromptTurn:
    role: PromptRole
    parts: tuple[PromptPart, ...]

    def __post_init__(self) -> None:
        normalized = tuple(self.parts)
        if not normalized:
            raise ValueError("PromptTurn.parts must not be empty")
        if not all(isinstance(part, (TextPart, ImagePart)) for part in normalized):
            raise TypeError("PromptTurn.parts must contain typed prompt parts")
        object.__setattr__(self, "parts", normalized)


@dataclass(frozen=True, slots=True)
class RequestScope:
    user_id: int | None = None
    chat_id: int | None = None
    privacy_epoch: int | None = None
    operation_id: str | None = None


@dataclass(frozen=True, slots=True)
class GenerationRequest:
    models: tuple[str, ...]
    turns: tuple[PromptTurn, ...]
    system_instruction: str | None = None
    scope: RequestScope = field(default_factory=RequestScope)
    thinking_level: ThinkingLevel | None = None
    grounding: GroundingMode = GroundingMode.NONE
    workload: Workload = Workload.INTERACTIVE
    allow_deferred: bool = True
    route_strategy: str = "legacy"
    allow_model_fallback: bool = True
    policy_revision: int = 0
    allow_key_race: bool = True
    response_schema: type[BaseModel] | None = None
    service_tier: ServiceTier = ServiceTier.DEFAULT
    openai_uses_model_default: bool = False
    allow_standard_recovery: bool = True
    search_fallback_instruction: str | None = None
    knowledge_fallback: GenerationRequest | None = None

    def __post_init__(self) -> None:
        expert = self.knowledge_fallback
        if expert is not None and (
            self.workload is not Workload.INTERACTIVE
            or self.allow_deferred
            or self.grounding is not GroundingMode.NONE
            or expert.workload is not self.workload
            or expert.allow_deferred
            or expert.grounding is not GroundingMode.NONE
            or expert.knowledge_fallback is not None
            or expert.search_fallback_instruction is not None
            or expert.scope != self.scope
            or expert.turns != self.turns
            or expert.policy_revision != self.policy_revision
        ):
            raise ValueError("A second opinion requires the same ungrounded interactive chat turn")
        if self.search_fallback_instruction is not None and (
            self.workload is not Workload.INTERACTIVE
            or self.grounding is not GroundingMode.NONE
            or self.allow_deferred
            or not self.search_fallback_instruction.strip()
        ):
            raise ValueError("A search fallback requires an ungrounded, non-deferred chat turn")
        if type(self.openai_uses_model_default) is not bool:
            raise TypeError("GenerationRequest.openai_uses_model_default must be a boolean")
        if not isinstance(self.service_tier, ServiceTier):
            raise TypeError("GenerationRequest.service_tier must be a ServiceTier")
        if self.response_schema is not None and (
            not isinstance(self.response_schema, type) or not issubclass(self.response_schema, BaseModel)
        ):
            raise TypeError("GenerationRequest.response_schema must be a Pydantic model class")
        if self.route_strategy not in {"legacy", "sequential", "hedged"}:
            raise ValueError("Unknown route strategy")
        models: list[str] = []
        seen: set[str] = set()
        for model in self.models:
            if not isinstance(model, str) or not model.strip():
                raise ValueError("GenerationRequest.models cannot contain blank names")
            normalized = model.strip()
            if normalized not in seen:
                models.append(normalized)
                seen.add(normalized)
        if not models:
            raise ValueError("GenerationRequest.models must not be empty")

        turns = tuple(self.turns)
        if not turns:
            raise ValueError("GenerationRequest.turns must not be empty")
        if not all(isinstance(turn, PromptTurn) for turn in turns):
            raise TypeError("GenerationRequest.turns must contain PromptTurn values")

        instruction = self.system_instruction
        if instruction is not None and not instruction.strip():
            instruction = None

        object.__setattr__(self, "models", tuple(models))
        object.__setattr__(self, "turns", turns)
        object.__setattr__(self, "system_instruction", instruction)

    @property
    def provider_timeout_seconds(self) -> float:
        """Transport/completion budget; silent first-text waits have a separate cap."""
        if self.workload is Workload.INLINE:
            return (
                20.0
                if self.grounding in {GroundingMode.PROVIDER_SEARCH, GroundingMode.PROVIDER_SEARCH_REQUIRED}
                else 12.0
            )
        return 120.0

    @property
    def first_text_timeout_seconds(self) -> float | None:
        """Interactive calls finish on provider outcome or owner cancellation."""
        if self.service_tier is ServiceTier.FLEX and self.workload in {Workload.INTERACTIVE, Workload.QUICK_SEARCH}:
            return 15.0
        if self.models[0].startswith("openai-direct/") and self.workload is Workload.INTERACTIVE:
            return 20.0
        if self.workload is Workload.INTERACTIVE:
            return None
        grounded = self.grounding in {GroundingMode.PROVIDER_SEARCH, GroundingMode.PROVIDER_SEARCH_REQUIRED}
        if self.workload is Workload.INLINE:
            return 10.0 if grounded else 6.0
        if grounded or self.workload is Workload.QUICK_SEARCH:
            return 20.0
        if self.thinking_level is ThinkingLevel.HIGH:
            return 30.0
        if all(model.removeprefix("models/").startswith("gemini-") and "flash" in model for model in self.models):
            return 12.0 if self.thinking_level in {ThinkingLevel.LOW, ThinkingLevel.OFF} else 20.0
        return 30.0

    @property
    def key_hedge_delay_seconds(self) -> float:
        return 1.0 if self.workload is Workload.INLINE else 3.0

    @property
    def recovers_transient_errors(self) -> bool:
        """Keep caller-owned Lite chats alive through temporary provider failures."""
        return (
            self.workload is Workload.INTERACTIVE
            and not self.allow_deferred
            and self.first_text_timeout_seconds is None
            and all(
                model.removeprefix("models/") in {"gemini-3.1-flash-lite", "gemini-3.5-flash-lite"}
                for model in self.models
            )
        )

    @property
    def stream_idle_timeout_seconds(self) -> float | None:
        """Maximum silence between visible chunks once streaming has started."""
        if self.workload is Workload.INTERACTIVE:
            return None
        return 5.0 if self.workload is Workload.INLINE else 10.0

    @property
    def key_attempt_rounds(self) -> int:
        """Preserve the established inline key-rotation budget."""
        return 4 if self.workload is Workload.INLINE else 3


@dataclass(frozen=True, slots=True)
class TextDelta:
    text: str

    def __post_init__(self) -> None:
        if not isinstance(self.text, str) or not self.text.strip():
            raise ValueError("TextDelta.text must contain visible text")


class VisibleTextBuffer:
    """Preserve semantic whitespace without allowing it to win a provider race."""

    __slots__ = ("_pending",)
    _INLINE_PREFIX_CHARS = 64

    def __init__(self) -> None:
        self._pending: str | StringIO = ""

    def push(self, text: str) -> TextDelta | None:
        if not isinstance(text, str):
            raise TypeError("Provider text chunks must be strings")
        if not text:
            return None
        pending = self._pending
        if str.isspace(text):
            if isinstance(pending, str):
                if len(pending) < self._INLINE_PREFIX_CHARS:
                    self._pending = pending + text
                    return None
                self._pending = writer = StringIO()
                writer.write(pending)
            else:
                writer = pending
            writer.write(text)
            return None
        if isinstance(pending, str):
            text = pending + text
        else:
            pending.write(text)
            text = pending.getvalue()
        self._pending = ""
        return TextDelta(text)


@dataclass(frozen=True, slots=True)
class FinishReason:
    kind: FinishKind
    raw: str | None = None

    @classmethod
    def from_raw(cls, raw: str | None) -> FinishReason:
        normalized = raw.upper().strip() if isinstance(raw, str) else None
        if normalized in {"STOP", "1", "END_TURN", "FINISH_REASON_STOP"}:
            kind = FinishKind.STOP
        elif normalized in {
            "MAX_TOKENS",
            "3",
            "LENGTH",
            "FINISH_REASON_MAX_TOKENS",
        }:
            kind = FinishKind.MAX_TOKENS
        elif normalized in {
            "SAFETY",
            "BLOCKLIST",
            "PROHIBITED_CONTENT",
            "SPII",
            "MALFORMED_FUNCTION_CALL",
        }:
            kind = FinishKind.SAFETY
        elif normalized == "RECITATION":
            kind = FinishKind.RECITATION
        else:
            kind = FinishKind.OTHER
        return cls(kind=kind, raw=raw)


@dataclass(frozen=True, slots=True)
class TokenUsage:
    prompt: int | None = None
    completion: int | None = None
    total: int | None = None
    cached: int | None = None

    def __post_init__(self) -> None:
        for name in ("prompt", "completion", "total", "cached"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 0):
                raise ValueError(f"TokenUsage.{name} must be a non-negative integer or None")


@dataclass(frozen=True, slots=True)
class GroundingSource:
    url: str
    title: str

    def __post_init__(self) -> None:
        if not isinstance(self.url, str) or not self.url.strip():
            raise ValueError("GroundingSource.url must be non-empty")
        if not isinstance(self.title, str) or not self.title.strip():
            raise ValueError("GroundingSource.title must be non-empty")


@dataclass(frozen=True, slots=True)
class GroundingReport:
    sources: tuple[GroundingSource, ...] = ()
    search_queries: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        sources = tuple(self.sources)
        queries = tuple(query for query in self.search_queries if query.strip())
        if not all(isinstance(source, GroundingSource) for source in sources):
            raise TypeError("GroundingReport.sources must contain GroundingSource values")
        object.__setattr__(self, "sources", sources)
        object.__setattr__(self, "search_queries", queries)


@dataclass(frozen=True, slots=True)
class RouteUsed:
    provider: ProviderKind
    requested_model: str
    actual_model: str
    requested_service_tier: ServiceTier | None = None
    actual_service_tier: str | None = None

    def __post_init__(self) -> None:
        if self.requested_service_tier is not None and not isinstance(self.requested_service_tier, ServiceTier):
            raise TypeError("RouteUsed.requested_service_tier must be a ServiceTier")
        if self.actual_service_tier is not None and (
            not isinstance(self.actual_service_tier, str) or not self.actual_service_tier.strip()
        ):
            raise ValueError("RouteUsed.actual_service_tier must be a non-empty string")
        if not self.requested_model.strip() or not self.actual_model.strip():
            raise ValueError("RouteUsed model names must be non-empty")


@dataclass(frozen=True, slots=True)
class StreamCompleted:
    finish_reason: FinishReason
    usage: TokenUsage
    grounding: GroundingReport
    route: RouteUsed


@dataclass(frozen=True, slots=True)
class StreamFailed:
    code: ErrorCode
    phase: FailurePhase
    retry: RetryDisposition
    key: KeyDisposition
    diagnostic: str
    route: RouteUsed | None = None
    error_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.diagnostic, str) or not self.diagnostic.strip():
            raise ValueError("StreamFailed.diagnostic must be non-empty")


@dataclass(frozen=True, slots=True)
class StreamDeferred:
    task_id: str
    admission_uncertain: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.task_id, str) or not self.task_id.strip():
            raise ValueError("StreamDeferred.task_id must be non-empty")


type GenerationTerminalEvent = StreamCompleted | StreamFailed | StreamDeferred
type GenerationEvent = TextDelta | GenerationTerminalEvent


def is_terminal_event(event: GenerationEvent) -> bool:
    return isinstance(event, (StreamCompleted, StreamFailed, StreamDeferred))


__all__ = [
    "FailurePhase",
    "FinishKind",
    "FinishReason",
    "GenerationEvent",
    "GenerationRequest",
    "GenerationTerminalEvent",
    "GroundingMode",
    "GroundingReport",
    "GroundingSource",
    "ImagePart",
    "KeyDisposition",
    "PromptPart",
    "PromptRole",
    "PromptTurn",
    "ProviderKind",
    "ProviderStreamProtocolError",
    "RequestScope",
    "RetryDisposition",
    "RouteUsed",
    "ServiceTier",
    "StreamCompleted",
    "StreamDeferred",
    "StreamFailed",
    "TextDelta",
    "TextPart",
    "ThinkingLevel",
    "TokenUsage",
    "VisibleTextBuffer",
    "Workload",
    "is_terminal_event",
]
