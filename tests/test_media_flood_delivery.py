"""A final Telegram refusal must not be retried as a handler error message."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import RetryAfter

from app import metrics
from app.handlers import ai_document, ai_photo, cb_ai_actions, msg_document
from app.observability.request_metrics import RequestObservation, current_request
from app.response_delivery.delivery import CompletedResponse, TelegramResponseDelivery, TelegramTarget
from app.response_delivery.presentation import FixedPresentation
from app.utils.metrics_middleware import consume_operation_failure
from tests.test_ai_photo import make_chat_state, make_original_message

ANSWER = "Synthetic final answer"


@pytest.fixture
def boundary(monkeypatch):
    monkeypatch.setenv("PTB_TIMEDELTA", "1")
    user = SimpleNamespace(id=42, is_bot=False)
    state = make_chat_state()
    after_refusal = []
    observed = []

    async def edit(text, **kwargs):
        if text == ANSWER or after_refusal:
            observed.append(current_request())
            after_refusal.append(("edit", text))
            raise RetryAfter(90)

    async def reply(text, **kwargs):
        after_refusal.append(("reply", text))

    message = SimpleNamespace(
        message_id=25,
        message_thread_id=None,
        chat=user,
        chat_id=user.id,
        text="question",
        get_bot=lambda: None,
        edit_text=edit,
        reply_text=reply,
    )
    original = make_original_message(caption="describe", user_id=user.id)
    original.from_user = user
    original.reply_text = reply
    message.reply_to_message = original
    collector = metrics.MetricsCollector()
    monkeypatch.setattr(metrics, "metrics_collector", collector)
    monkeypatch.setattr(ai_document, "metrics_collector", collector)
    lease_events = []

    @asynccontextmanager
    async def lease(*args, **kwargs):
        lease_events.append("opened")
        try:
            yield True
        finally:
            lease_events.append("closed")

    real_delivery = TelegramResponseDelivery()

    async def stream(target, request, *, presentation):
        return await real_delivery.deliver(target, CompletedResponse(ANSWER), presentation=presentation)

    async def publish_search(placeholder, *args, **kwargs):
        return await real_delivery.deliver(
            TelegramTarget(placeholder_message=placeholder, private_content=True),
            CompletedResponse(ANSWER),
            presentation=FixedPresentation(),
        )

    monkeypatch.setattr("app.repos.memory_consent.private_data_lease", lease)
    monkeypatch.setattr(
        "app.response_delivery.delivery.get_telegram_response_delivery", lambda: SimpleNamespace(stream=stream)
    )
    monkeypatch.setattr("app.providers.request_factory.generation_request_from_history", AsyncMock())
    for module in (ai_document, ai_photo):
        monkeypatch.setattr(module, "ensure_chat_generation", AsyncMock(return_value=0))
    for module in (msg_document, ai_photo):
        monkeypatch.setattr(module, "get_user_chat", AsyncMock(return_value=state))
    monkeypatch.setattr(
        "app.document_processor.get_document_by_id", AsyncMock(return_value={"id": 7, "filename": "sample"})
    )
    monkeypatch.setattr("app.document_processor.get_document_content", AsyncMock(return_value="sample content"))
    monkeypatch.setattr(ai_photo, "classify_vision_intent", AsyncMock(return_value="describe"))
    monkeypatch.setattr(ai_photo, "get_file_bytes", AsyncMock(return_value=b"img"))
    monkeypatch.setattr(ai_photo, "save_image_as_bytes", AsyncMock(return_value=b"img"))
    persist = AsyncMock()
    monkeypatch.setattr(ai_photo, "update_user_chat", persist)
    monkeypatch.setattr(ai_photo, "_download_images_concurrently", AsyncMock(return_value=[b"a", b"b"]))
    monkeypatch.setattr(ai_photo, "_get_ai_response_with_routing", AsyncMock(return_value=("synthetic query", {})))
    monkeypatch.setattr(ai_photo, "_handle_qna_search", publish_search)
    monkeypatch.setattr(ai_photo, "_handle_research_agent", publish_search)
    monkeypatch.setattr(cb_ai_actions.agent, "_handle_complex_agent_search", publish_search)
    monkeypatch.setattr("app.adapters.concurrency.ultra_heavy_semaphore", asyncio.Semaphore(1))
    return SimpleNamespace(
        p=message,
        u=user,
        photo=original,
        state=state,
        after=after_refusal,
        observed=observed,
        persist=persist,
        leases=lease_events,
        collector=collector,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["document", "photo", "album", "album-quick", "album-research", "photo-callback"])
async def test_media_delivery_cooldown_stops_error_ui_and_success_side_effects(kind, boundary, monkeypatch):
    b = boundary
    observation = RequestObservation()
    consume_operation_failure()
    with observation.bind():
        if kind == "document":
            await msg_document.handle_document_question(SimpleNamespace(effective_user=b.u, message=b.p), None, 7)
        elif kind == "photo":
            await ai_photo._handle_photo(b.p, b.photo, b.state)
        elif kind == "photo-callback":
            jobs = set()
            monkeypatch.setattr(cb_ai_actions, "_background_tasks", jobs)
            query = SimpleNamespace(
                from_user=b.u, id="local", data="complex_search:confirm", message=b.p, answer=AsyncMock()
            )
            await cb_ai_actions.complex_search_callback(
                SimpleNamespace(callback_query=query), SimpleNamespace(user_data={})
            )
            assert jobs
            await asyncio.gather(*tuple(jobs))
        else:
            caption = {"album": "describe", "album-quick": "? quick", "album-research": "?? research"}[kind]
            await ai_photo.process_media_group_request(
                b.p, SimpleNamespace(effective_user=b.u), None, [b.photo, b.photo], caption
            )
    assert b.after == [("edit", ANSWER)]
    (owner,) = b.observed
    assert owner is not None and owner.outcome == "failed" and not owner.visible
    if kind == "photo-callback":
        assert owner.finished
        b.collector._drain_events()
        assert b.collector.metrics.request_count == b.collector.metrics.error_count == 1
    else:
        assert owner is observation and consume_operation_failure()
        assert b.leases == ["opened", "closed"]
    assert b.state.history == []
    b.persist.assert_not_awaited()
