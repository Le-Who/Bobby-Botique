"""Small handler-facing façade for streamed and already-completed responses."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

from app.errors import ErrorCode, user_message_for_error_code
from app.observability.delivery_events import delivery_outcome_fields
from app.observability.events import emit, record_exception
from app.observability.request_metrics import current_request
from app.providers.stream_types import GenerationRequest, StreamCompleted
from app.response_delivery.cooldown import TelegramWriteCooldown
from app.response_delivery.coordinator import AIStreamCoordinator
from app.response_delivery.outcomes import (
    CompleteDelivery,
    DeferredDelivery,
    FailedDelivery,
    TelegramResponseOutcome,
)
from app.response_delivery.presentation import PresentationFacts, TelegramPresentation
from app.response_delivery.renderer import (
    TelegramBotTransport,
    TelegramMessageTransport,
    TelegramRenderer,
)


@dataclass(frozen=True, slots=True)
class TelegramTarget:
    placeholder_message: Any | None = None
    bot: Any | None = None
    chat_id: int | None = None
    private_content: bool = False
    cooldown: TelegramWriteCooldown | None = None
    reply_source: Any | None = None


@dataclass(frozen=True, slots=True)
class CompletedResponse:
    content_text: str
    completion: StreamCompleted | None = None
    voice_requested: bool = False


@dataclass(frozen=True, slots=True)
class GenerationFailure:
    error_code: ErrorCode


@dataclass(frozen=True, slots=True)
class DeferredGeneration:
    task_id: str
    admission_uncertain: bool = False


class TelegramResponseDelivery:
    def __init__(self, router=None, *, renderer_factory=TelegramRenderer):
        self._router = router
        self._renderer_factory = renderer_factory

    @staticmethod
    def _transport(target: TelegramTarget):
        if target.placeholder_message is None:
            if target.reply_source is not None:
                return TelegramMessageTransport(
                    target.reply_source,
                    bot=target.bot,
                    chat_id=target.chat_id,
                    editable=False,
                    no_replay=True,
                )
            if target.bot is None or target.chat_id is None:
                raise ValueError("Send-only TelegramTarget requires bot and chat_id")
            return TelegramBotTransport(target.bot, chat_id=target.chat_id)
        return TelegramMessageTransport(
            target.placeholder_message,
            bot=target.bot,
            chat_id=target.chat_id,
            no_replay=target.reply_source is not None,
        )

    def _renderer(self, target: TelegramTarget) -> TelegramRenderer:
        transport = self._transport(target)
        if target.cooldown is None:
            return self._renderer_factory(transport, private_content=target.private_content)
        return self._renderer_factory(transport, private_content=target.private_content, cooldown=target.cooldown)

    @staticmethod
    async def _retire_heartbeat(target: TelegramTarget) -> None:
        if target.placeholder_message is None:
            return
        from app.utils.heartbeat import retire_heartbeat

        message = target.placeholder_message
        await retire_heartbeat(
            message.message_id,
            chat_id=target.chat_id or getattr(message, "chat_id", None),
        )

    async def stream(
        self,
        target: TelegramTarget,
        generation: GenerationRequest,
        *,
        presentation: TelegramPresentation,
    ) -> TelegramResponseOutcome:
        return await self._observe(
            "stream",
            self._stream_impl(target, generation, presentation=presentation),
        )

    async def _stream_impl(
        self,
        target: TelegramTarget,
        generation: GenerationRequest,
        *,
        presentation: TelegramPresentation,
    ) -> TelegramResponseOutcome:
        router = self._router
        if router is None:
            from app.providers import get_provider_router

            router = get_provider_router()
        session = self._renderer(target).open()

        async def _stop_heartbeat() -> None:
            await self._retire_heartbeat(target)

        coordinator = AIStreamCoordinator(
            router,
            session,
            on_first_text=_stop_heartbeat,
            on_before_terminal=_stop_heartbeat,
        )
        return await coordinator.run(generation, presentation)

    async def deliver(
        self,
        target: TelegramTarget,
        completed: CompletedResponse | GenerationFailure | DeferredGeneration,
        *,
        presentation: TelegramPresentation,
    ) -> TelegramResponseOutcome:
        return await self._observe(
            "completed",
            self._deliver_impl(target, completed, presentation=presentation),
        )

    async def _deliver_impl(
        self,
        target: TelegramTarget,
        completed: CompletedResponse | GenerationFailure | DeferredGeneration,
        *,
        presentation: TelegramPresentation,
    ) -> TelegramResponseOutcome:
        session = self._renderer(target).open()
        await self._retire_heartbeat(target)

        if isinstance(completed, CompletedResponse):
            prepared = presentation.prepare(
                PresentationFacts(
                    raw_content=completed.content_text,
                    terminal=completed.completion,
                    voice_requested=completed.voice_requested,
                )
            )
            content = prepared.content_text
            displayed = prepared.display_prefix + content
            if prepared.footer:
                displayed += prepared.footer if prepared.footer.startswith("\n") else f"\n\n{prepared.footer}"
            receipt = await session.finalize(
                displayed_text=displayed,
                title=prepared.long_read_title,
                actions=prepared.actions,
                model_content=content,
            )
            return CompleteDelivery(
                content_text=content,
                displayed_text=displayed,
                completion=completed.completion,
                voice_requested=completed.voice_requested,
                receipt=receipt,
            )

        prepared = presentation.prepare(
            PresentationFacts(
                raw_content="",
                terminal=None,
                voice_requested=False,
            )
        )
        if isinstance(completed, GenerationFailure):
            displayed = user_message_for_error_code(completed.error_code)
            receipt = await session.finalize(
                displayed_text=displayed,
                title=prepared.long_read_title,
                actions=prepared.failure_actions,
            )
            return FailedDelivery(
                error_code=completed.error_code,
                displayed_text=displayed,
                receipt=receipt,
            )

        displayed = (
            "⏳ Уточняется статус запроса. Подтверждения постановки в очередь пока нет."
            if completed.admission_uncertain
            else "⏳ Серверы AI временно перегружены. Я отправлю ответ, как только они освободятся."
        )
        receipt = await session.finalize(
            displayed_text=displayed,
            title=prepared.long_read_title,
            actions=None if completed.admission_uncertain else prepared.failure_actions,
        )
        return DeferredDelivery(
            task_id=completed.task_id,
            displayed_text=displayed,
            receipt=receipt,
            admission_uncertain=completed.admission_uncertain,
        )

    async def _observe(self, mode: str, operation) -> TelegramResponseOutcome:
        started_ns = time.monotonic_ns()
        emit(
            "delivery.started",
            operation="telegram.delivery",
            delivery_mode=mode,
        )
        try:
            outcome = await operation
        except asyncio.CancelledError:
            if observation := current_request():
                observation.set_outcome("cancelled")
            emit(
                "delivery.finished",
                level="warning",
                operation="telegram.delivery",
                delivery_mode=mode,
                delivery_status="cancelled",
                duration_ms=round((time.monotonic_ns() - started_ns) / 1_000_000, 2),
            )
            raise
        except Exception as error:
            if observation := current_request():
                observation.set_outcome("failed")
            error_id = record_exception(
                "delivery.transport_failed",
                error,
                operation="telegram.delivery",
                fields={"delivery_mode": mode},
            )
            emit(
                "delivery.finished",
                level="error",
                operation="telegram.delivery",
                delivery_mode=mode,
                delivery_status="transport_failed",
                error_id=error_id,
                duration_ms=round((time.monotonic_ns() - started_ns) / 1_000_000, 2),
            )
            raise

        fields = delivery_outcome_fields(outcome)
        if observation := current_request():
            observation.set_outcome(
                {
                    "partial": "partial",
                    "failure_notice_sent": "failed",
                    "transport_failed": "failed",
                    "deferred": "deferred",
                    "cancelled": "cancelled",
                }.get(str(fields["delivery_status"]), "succeeded")
            )
        emit(
            "delivery.finished",
            level="warning" if fields["delivery_status"] in {"partial", "failure_notice_sent"} else "info",
            operation="telegram.delivery",
            delivery_mode=mode,
            duration_ms=round((time.monotonic_ns() - started_ns) / 1_000_000, 2),
            **fields,
        )
        return outcome


_delivery: TelegramResponseDelivery | None = None


def get_telegram_response_delivery() -> TelegramResponseDelivery:
    global _delivery
    if _delivery is None:
        _delivery = TelegramResponseDelivery()
    return _delivery


__all__ = [
    "CompletedResponse",
    "DeferredGeneration",
    "GenerationFailure",
    "TelegramResponseDelivery",
    "TelegramTarget",
    "get_telegram_response_delivery",
]
