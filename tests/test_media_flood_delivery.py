"""A final Telegram refusal must not be retried as a handler error message."""

import asyncio
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import Chat
from telegram.error import RetryAfter

from app import metrics
from app.handlers import ai_document, ai_photo, cb_ai_actions, msg_document
from app.observability.request_metrics import RequestObservation, current_request
from app.response_delivery.delivery import CompletedResponse, TelegramResponseDelivery, TelegramTarget
from app.response_delivery.presentation import FixedPresentation
from app.utils.metrics_middleware import consume_operation_failure
from tests.test_ai_photo import make_chat_state, make_original_message

ANSWER = "Synthetic final answer"
DOWNLOAD_IMAGES = ai_photo._download_images_concurrently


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
        chat=Chat(id=user.id, type="private"),
        chat_id=user.id,
        text="question",
        get_bot=lambda: None,
        edit_text=edit,
        reply_text=reply,
    )

    async def reply_to_question(text, **kwargs):
        if text == "📄 Читаю документ...":
            return message
        return await reply(text, **kwargs)

    source = SimpleNamespace(**(vars(message) | {"message_id": 24, "reply_text": reply_to_question}))
    original = make_original_message(caption="describe", user_id=user.id)
    original.from_user = user
    original.chat = message.chat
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
    monkeypatch.setattr(ai_photo, "get_user_chat", AsyncMock(return_value=state))
    monkeypatch.setattr(
        msg_document,
        "get_ordinary_preferences_row",
        AsyncMock(return_value=SimpleNamespace(epoch=0, legacy=False, thinking_level=state.thinking_level)),
    )
    document_reads = []

    def selected_field(name, value):
        async def read(doc_id, user_id, *, raise_on_error=False):
            assert raise_on_error is (name == "metadata" and not lease_events)
            document_reads.append((name, doc_id, user_id, tuple(lease_events)))
            return value if (doc_id, user_id) == (7, user.id) else None

        return read

    monkeypatch.setattr(
        "app.documents.repository.get_document_by_id", selected_field("metadata", {"id": 7, "filename": "sample"})
    )
    monkeypatch.setattr("app.documents.repository.has_document_content", selected_field("available", True))
    monkeypatch.setattr("app.document_processor.get_document_content", selected_field("body", "sample content"))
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
        source=source,
        u=user,
        photo=original,
        state=state,
        after=after_refusal,
        observed=observed,
        persist=persist,
        leases=lease_events,
        collector=collector,
        document_reads=document_reads,
    )


def assert_selected_document_reads(boundary, kind):
    assert boundary.document_reads == (
        [
            ("metadata", 7, boundary.u.id, ()),
            ("available", 7, boundary.u.id, ()),
            ("metadata", 7, boundary.u.id, ("opened",)),
            ("body", 7, boundary.u.id, ("opened",)),
        ]
        if kind == "document"
        else []
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["document", "photo", "album", "album-quick", "album-research", "photo-callback"])
async def test_media_delivery_cooldown_stops_error_ui_and_success_side_effects(kind, boundary, monkeypatch):
    b = boundary
    observation = RequestObservation()
    consume_operation_failure()
    with observation.bind():
        if kind == "document":
            await msg_document.handle_document_question(SimpleNamespace(effective_user=b.u, message=b.source), None, 7)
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
    assert_selected_document_reads(b, kind)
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


async def _run_staged_media(kind, b):
    if kind == "document":
        await msg_document.handle_document_question(SimpleNamespace(effective_user=b.u, message=b.source), None, 7)
    elif kind == "photo":
        await ai_photo._handle_photo(b.p, b.photo, b.state)
    else:
        await ai_photo.process_media_group_request(
            b.p, SimpleNamespace(effective_user=b.u), None, [b.photo, b.photo], "describe"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["document", "photo", "album"])
@pytest.mark.parametrize("mode", ["short", "long", "upstream-error"])
async def test_real_media_attempt_respects_stage_cooldown(kind, mode, boundary, monkeypatch):
    b = boundary
    writes = []

    async def refuse_once(text, **kwargs):
        writes.append((time.monotonic(), text))
        if len(writes) == 1:
            raise RetryAfter(1 if mode == "short" else 90)
        return b.p

    if kind == "document":
        b.source.reply_text = refuse_once
    else:
        b.p.edit_text = refuse_once
    generation = AsyncMock(side_effect=OSError("synthetic setup failure") if mode == "upstream-error" else None)
    monkeypatch.setattr("app.providers.request_factory.generation_request_from_history", generation)
    observation = RequestObservation()
    consume_operation_failure()
    with observation.bind():
        await _run_staged_media(kind, b)
    assert writes[0][1] != ANSWER and not b.after
    assert b.leases == ["opened", "closed"]
    generation.assert_awaited_once()
    assert_selected_document_reads(b, kind)
    if kind == "document":
        assert "sample content" in generation.await_args.kwargs["history"][0]["parts"][0]
        assert not generation.await_args.kwargs["allow_deferred"]
    if mode == "short":
        assert [text for _, text in writes[1:]] == [ANSWER]
        assert writes[1][0] >= writes[0][0] + 1
        assert observation.visible and not consume_operation_failure()
    else:
        assert len(writes) == 1 and not b.state.history
        assert observation.outcome == "failed" and not observation.visible and consume_operation_failure()
        b.persist.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("elapsed", "waits_expected"), [(88, [2]), (90, []), (95, [])])
async def test_final_waits_only_for_unexpired_stage_deadline(boundary, monkeypatch, elapsed, waits_expected):
    from app.response_delivery import cooldown, renderer

    b = boundary
    clock = SimpleNamespace(now=100.0)
    waits = []
    writes = []
    clock.monotonic = lambda: clock.now

    async def sleep(delay):
        waits.append(delay)
        clock.now += delay

    other_chat = SimpleNamespace(id=43)
    other = SimpleNamespace(**(vars(b.p) | {"chat": other_chat, "chat_id": other_chat.id, "edit_text": AsyncMock()}))

    async def make_request(**kwargs):
        await TelegramResponseDelivery().deliver(
            TelegramTarget(other), CompletedResponse("other chat"), presentation=FixedPresentation()
        )
        other.edit_text.assert_awaited_once()
        assert clock.now == 100 and not waits
        clock.now += elapsed

    async def refuse_once(text, **kwargs):
        writes.append((clock.now, text))
        if len(writes) == 1:
            raise RetryAfter(90)

    monkeypatch.setattr(cooldown, "time", clock)
    monkeypatch.setattr(renderer, "time", clock)
    monkeypatch.setattr(renderer, "asyncio", SimpleNamespace(sleep=sleep, CancelledError=asyncio.CancelledError))
    monkeypatch.setattr("app.providers.request_factory.generation_request_from_history", make_request)
    b.p.edit_text = refuse_once
    consume_operation_failure()
    await _run_staged_media("photo", b)
    assert [text for _, text in writes[1:]] == [ANSWER] and not b.after
    assert writes[1][0] == max(190, 100 + elapsed) and waits == waits_expected
    assert not consume_operation_failure() and b.leases == ["opened", "closed"]
    b.persist.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancel_during_stage_cooldown_does_not_send_or_persist(boundary, monkeypatch):
    from app.response_delivery import renderer

    b = boundary
    waiting = asyncio.Event()
    writes = []

    async def sleep(delay):
        assert 0 < delay <= 4
        waiting.set()
        await asyncio.Future()

    async def refuse_once(text, **kwargs):
        writes.append(text)
        if len(writes) == 1:
            raise RetryAfter(4)

    b.p.edit_text = refuse_once
    monkeypatch.setattr(renderer, "asyncio", SimpleNamespace(sleep=sleep, CancelledError=asyncio.CancelledError))
    task = asyncio.create_task(_run_staged_media("photo", b))
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert len(writes) == 1 and not b.after and not b.state.history
    assert b.leases == ["opened", "closed"]
    b.persist.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("downloaded", [False, True])
async def test_album_progress_stage_and_final_share_one_write_deadline(boundary, monkeypatch, downloaded):
    b = boundary
    writes = []
    release_downloads = asyncio.Event()
    pending_ticks = asyncio.Queue()
    allow_tick = asyncio.Queue()

    async def progress_timer(delay):
        pending_ticks.put_nowait(delay)
        await allow_tick.get()

    async def download(*args):
        await release_downloads.wait()
        if not downloaded:
            raise OSError("synthetic missing images")
        return b"test image"

    async def refuse_progress(text, **kwargs):
        writes.append(text)
        if len(writes) == 1:
            raise RetryAfter(90)

    b.p.edit_text = refuse_progress
    monkeypatch.setattr(ai_photo, "_download_images_concurrently", DOWNLOAD_IMAGES)
    monkeypatch.setattr(ai_photo, "get_file_bytes", download)
    monkeypatch.setattr(ai_photo, "asyncio", SimpleNamespace(**(vars(asyncio) | {"sleep": progress_timer})))
    task = asyncio.create_task(_run_staged_media("album", b))
    try:
        for _ in range(2):
            assert await asyncio.wait_for(pending_ticks.get(), 2) == 2
            allow_tick.put_nowait(None)
        assert await asyncio.wait_for(pending_ticks.get(), 2) == 2
        release_downloads.set()
        await asyncio.wait_for(task, 2)
    finally:
        release_downloads.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert len(writes) == 1 and "Загружено" in writes[0] and not b.after
    assert b.leases == ["opened", "closed"]
    b.persist.assert_not_awaited()
