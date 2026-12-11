"""Tests for app.handlers.ai_document — document question handling."""

import asyncio
import gc
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app.config as config
from app.errors import ErrorCode
from app.metrics import MetricsCollector
from app.providers.stream_types import (
    FinishReason,
    GroundingReport,
    ProviderKind,
    RouteUsed,
    StreamCompleted,
    TokenUsage,
)
from app.response_delivery.outcomes import CompleteDelivery, FailedDelivery
from app.response_delivery.renderer import (
    DeliveryKind,
    DeliveryReceipt,
    TelegramMessageRef,
)
from tests.test_metrics_accounting import drain_events


def _receipt() -> DeliveryReceipt:
    return DeliveryReceipt(
        kind=DeliveryKind.MESSAGE,
        message_ids=(1,),
        final_message=TelegramMessageRef(chat_id=456, message_id=1),
    )


def _completion(actual_model: str = "gemini-3.1-flash-lite") -> StreamCompleted:
    return StreamCompleted(
        finish_reason=FinishReason.from_raw("STOP"),
        usage=TokenUsage(total=10),
        grounding=GroundingReport(),
        route=RouteUsed(
            provider=ProviderKind.GEMINI,
            requested_model="gemini-3.1-flash-lite",
            actual_model=actual_model,
        ),
    )


@pytest.fixture(autouse=True)
def document_test_settings(monkeypatch) -> SimpleNamespace:
    settings = SimpleNamespace(
        ADMIN_ID=1,
        AVAILABLE_MODELS=["gemini-3.1-flash-lite"],
        DAILY_LIMITS={},
        DEFAULT_MODEL="gemini-3.1-flash-lite",
        GEMINI_API_KEYS=["fake-api-key-123"],
        LIMIT_THRESHOLD_PERCENT=0.7,
        QNA_MODEL="gemini-3.1-flash-lite",
        RESEARCH_MODEL="gemini-3.1-flash-lite",
        TAVILY_LIMIT_THRESHOLD_PERCENT=0.8,
        TAVILY_MONTHLY_CREDIT_LIMIT=1000.0,
        TELEGRAM_BOT_TOKEN="test-token",
    )
    monkeypatch.setattr(config, "settings", settings, raising=False)
    monkeypatch.setattr(config.config_manager, "_settings", settings, raising=False)
    monkeypatch.setattr("app.handlers.ai_document.settings", settings)
    return settings


@pytest.fixture(autouse=True)
def document_privacy_boundary_defaults():
    """Keep legacy behavior tests focused while the boundary is fail-closed."""

    @asynccontextmanager
    async def allowed_lease(*_args, **_kwargs):
        yield True

    async def current_generation(_user_id, *, expected_epoch):
        return 0 if expected_epoch is None else expected_epoch

    with (
        patch(
            "app.handlers.ai_document.ensure_chat_generation",
            side_effect=current_generation,
            create=True,
        ),
        patch("app.repos.memory_consent.private_data_lease", allowed_lease),
    ):
        yield


def make_placeholder():
    msg = MagicMock()
    msg.edit_text = AsyncMock()
    msg.reply_text = AsyncMock(return_value=MagicMock(edit_text=AsyncMock()))
    msg.chat.id = 456
    msg.chat_id = 456
    msg.from_user.id = 123
    msg.get_bot.return_value = MagicMock()
    return msg


@pytest.mark.parametrize("available", [True, False])
async def test_explicit_document_selection_never_answers_from_newest_file(available):
    placeholder = make_placeholder()
    delivery = MagicMock(
        stream=AsyncMock(
            return_value=FailedDelivery(error_code=ErrorCode.EMPTY_RESPONSE, displayed_text="", receipt=_receipt())
        )
    )
    with (
        patch(
            "app.document_processor.get_user_documents",
            new_callable=AsyncMock,
            return_value=[{"id": 9, "filename": "newest.txt"}],
        ),
        patch(
            "app.document_processor.get_document_by_id",
            new_callable=AsyncMock,
            return_value={"id": 7, "filename": "selected.txt"} if available else None,
        ),
        patch(
            "app.document_processor.get_document_content",
            new_callable=AsyncMock,
            side_effect=lambda doc_id, user_id: "Selected content" if doc_id == 7 and user_id == 123 else "WRONG FILE",
        ) as content,
        patch("app.response_delivery.delivery.get_telegram_response_delivery", return_value=delivery),
    ):
        from app.handlers.ai_document import _handle_document_question

        await _handle_document_question(
            placeholder, 123, "Question", expected_epoch=0, thinking_level=None, document_id=7
        )
    if available:
        content.assert_awaited_once_with(7, 123)
        assert delivery.stream.await_args.kwargs["presentation"].long_read_title == "selected.txt"
    else:
        content.assert_not_awaited()
        delivery.stream.assert_not_awaited()
        assert placeholder.reply_text.await_args.kwargs["reply_markup"] is not None


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("ready", "stream"),
        ("no-row", "reply-not-found"),
        ("empty", "reply-unavailable"),
        ("stale-epoch", "silent"),
        ("lease-denied", "leased-error"),
        ("deleted-after-check", "leased-not-found"),
        ("emptied-after-check", "leased-unavailable"),
    ],
)
async def test_message_document_content_is_only_fetched_inside_current_lease(monkeypatch, case, expected):
    from app.handlers.msg_document import handle_document_question
    from app.i18n import t

    message = make_placeholder()
    message.text = "Summarize the selected file"
    update = SimpleNamespace(effective_user=SimpleNamespace(id=123), message=message)
    selected = {"id": 7, "filename": "selected.txt"}
    in_lease = False
    body_reads = []

    @asynccontextmanager
    async def lease(user_id, epoch, *, purpose, require_ltm):
        nonlocal in_lease
        assert (user_id, epoch, purpose, require_ltm) == (123, 4, "conversation:document", False)
        in_lease = case != "lease-denied"
        try:
            yield in_lease
        finally:
            in_lease = False

    async def read_metadata(doc_id, user_id, *, raise_on_error=False):
        assert raise_on_error is (not in_lease)
        assert (doc_id, user_id) == (7, 123)
        return None if case == "no-row" or (in_lease and case == "deleted-after-check") else selected

    async def read_body(doc_id, user_id):
        body_reads.append((doc_id, user_id, in_lease))
        return "" if case in {"empty", "emptied-after-check"} else "REPLACEMENT FACT" if in_lease else "STALE FACT"

    availability = AsyncMock(return_value=case != "empty")
    cleared = MagicMock()
    delivery = MagicMock(stream=AsyncMock(return_value=None))
    request = AsyncMock(return_value=SimpleNamespace(models=("test",)))
    generation = AsyncMock(return_value=None if case == "stale-epoch" else 4)
    monkeypatch.setattr("app.documents.repository.has_document_content", availability, raising=False)
    monkeypatch.setattr("app.documents.repository.get_document_by_id", read_metadata)
    monkeypatch.setattr("app.document_processor.get_document_content", read_body)
    monkeypatch.setattr("app.repos.memory_consent.private_data_lease", lease)
    monkeypatch.setattr("app.handlers.ai_document.ensure_chat_generation", generation)
    monkeypatch.setattr(
        "app.handlers.msg_document.get_ordinary_preferences_row",
        AsyncMock(return_value=SimpleNamespace(epoch=0, legacy=False, thinking_level=None)),
    )
    monkeypatch.setattr("app.providers.request_factory.generation_request_from_history", request)
    monkeypatch.setattr("app.response_delivery.delivery.get_telegram_response_delivery", lambda: delivery)
    selection = SimpleNamespace(selected_document_id=7)
    monkeypatch.setattr("app.state.get_user_state", {123: selection}.__getitem__)
    monkeypatch.setattr("app.state.clear_document_state", cleared)
    await handle_document_question(update, SimpleNamespace(), 7)

    assert body_reads == ([(7, 123, True)] if case in {"ready", "emptied-after-check"} else [])
    if case == "no-row":
        availability.assert_not_awaited()
        cleared.assert_called_once_with(123, if_current=selection)
    else:
        availability.assert_awaited_once_with(7, 123)
        cleared.assert_not_called()
    assert delivery.stream.await_count == request.await_count == int(expected == "stream")
    message.edit_text.assert_not_awaited()
    if expected == "stream":
        assert delivery.stream.await_args.args[0].placeholder_message is message.reply_text.return_value
        prompt = request.await_args.kwargs["history"][0]["parts"][0]
        assert "REPLACEMENT FACT" in prompt and "STALE FACT" not in prompt
        assert delivery.stream.await_args.kwargs["presentation"].long_read_title == "selected.txt"
    elif expected == "silent":
        message.reply_text.assert_not_awaited()
        message.edit_text.assert_not_awaited()
    elif expected.startswith("reply"):
        text = t("doc.not_found") if expected == "reply-not-found" else t("doc.content_unavailable")
        assert message.reply_text.await_args.args == (text,)
        assert (
            message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "open_documents"
        )
    else:
        text = {
            "leased-not-found": t("doc.not_found"),
            "leased-error": t("doc.error_question"),
            "leased-unavailable": "❌ Не удалось получить содержимое документа.",
        }[expected]
        assert message.reply_text.await_args.args == (text,)


@pytest.mark.asyncio
async def test_document_question_holds_exact_epoch_lease_through_private_delivery():
    """Private document text cannot outlive its exact conversation generation."""
    placeholder = make_placeholder()
    ensure_generation = AsyncMock(return_value=37)
    boundary = {
        "lease_active": False,
        "request_inside_lease": False,
        "delivery_inside_lease": False,
        "private_content": False,
        "allow_deferred": None,
    }
    lease_calls = []

    @asynccontextmanager
    async def tracked_lease(user_id, expected_epoch, *, purpose, require_ltm):
        lease_calls.append((user_id, expected_epoch, purpose, require_ltm))
        boundary["lease_active"] = True
        try:
            yield True
        finally:
            boundary["lease_active"] = False

    async def build_request(**kwargs):
        boundary["request_inside_lease"] = boundary["lease_active"]
        boundary["allow_deferred"] = kwargs["allow_deferred"]
        return SimpleNamespace(models=kwargs["models"])

    async def stream_response(target, _request, **_kwargs):
        boundary["delivery_inside_lease"] = boundary["lease_active"]
        boundary["private_content"] = target.private_content
        return CompleteDelivery(
            content_text="Private answer",
            displayed_text="Private answer",
            completion=_completion(),
            voice_requested=False,
            receipt=_receipt(),
        )

    delivery = MagicMock()
    delivery.stream = AsyncMock(side_effect=stream_response)

    with (
        patch(
            "app.handlers.ai_document.ensure_chat_generation",
            ensure_generation,
            create=True,
        ),
        patch("app.repos.memory_consent.private_data_lease", tracked_lease),
        patch(
            "app.document_processor.get_user_documents",
            new_callable=AsyncMock,
            return_value=[{"id": 1, "filename": "private.txt"}],
        ),
        patch(
            "app.document_processor.get_document_content",
            new_callable=AsyncMock,
            return_value="Private document content",
        ),
        patch(
            "app.providers.request_factory.generation_request_from_history",
            side_effect=build_request,
        ),
        patch(
            "app.response_delivery.delivery.get_telegram_response_delivery",
            return_value=delivery,
        ),
        patch("app.handlers.ai_document.metrics_collector") as mock_metrics,
    ):
        mock_metrics.record_model_response = AsyncMock()

        from app.handlers.ai_document import _handle_document_question

        await _handle_document_question(placeholder, 123, "Private question", expected_epoch=37, thinking_level=None)

    ensure_generation.assert_awaited_once_with(123, expected_epoch=37)
    assert lease_calls == [(123, 37, "conversation:document", False)]
    assert boundary == {
        "lease_active": False,
        "request_inside_lease": True,
        "delivery_inside_lease": True,
        "private_content": True,
        "allow_deferred": False,
    }


@pytest.mark.asyncio
async def test_document_question_denied_lease_never_reaches_provider_or_delivery():
    """An invalidated generation fails closed before private document egress."""
    placeholder = make_placeholder()
    provider_request = AsyncMock()
    delivery = MagicMock()
    delivery.stream = AsyncMock()

    @asynccontextmanager
    async def denied_lease(*_args, **_kwargs):
        yield False

    with (
        patch(
            "app.handlers.ai_document.ensure_chat_generation",
            new_callable=AsyncMock,
            return_value=11,
            create=True,
        ),
        patch("app.repos.memory_consent.private_data_lease", denied_lease),
        patch(
            "app.document_processor.get_user_documents",
            new_callable=AsyncMock,
            return_value=[{"id": 1, "filename": "private.txt"}],
        ),
        patch(
            "app.document_processor.get_document_content",
            new_callable=AsyncMock,
            return_value="Private document content",
        ),
        patch(
            "app.providers.request_factory.generation_request_from_history",
            provider_request,
        ),
        patch(
            "app.response_delivery.delivery.get_telegram_response_delivery",
            return_value=delivery,
        ),
    ):
        from app.handlers.ai_document import _handle_document_question

        await _handle_document_question(placeholder, 123, "Private question", expected_epoch=11, thinking_level=None)

    provider_request.assert_not_awaited()
    delivery.stream.assert_not_awaited()
    placeholder.reply_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_document_question_success():
    """Successfully answers through the typed response-delivery boundary."""
    placeholder = make_placeholder()
    collector = MetricsCollector()
    await collector.record_api_call("gemini", "gemini-3.1-flash-lite")
    delivery = MagicMock()
    delivery.stream = AsyncMock(
        return_value=CompleteDelivery(
            content_text="Python is great!",
            displayed_text="Python is great!",
            completion=_completion(),
            voice_requested=False,
            receipt=_receipt(),
        )
    )

    with (
        patch(
            "app.document_processor.get_user_documents",
            new_callable=AsyncMock,
            return_value=[{"id": 1, "filename": "test.txt"}],
        ),
        patch(
            "app.document_processor.get_document_content",
            new_callable=AsyncMock,
            return_value="Python is a programming language.",
        ),
        patch(
            "app.response_delivery.delivery.get_telegram_response_delivery",
            return_value=delivery,
        ),
        patch("app.handlers.ai_document.metrics_collector", collector),
    ):
        from app.handlers.ai_document import _handle_document_question

        await _handle_document_question(placeholder, 123, "What is Python?", expected_epoch=0, thinking_level=None)

    request = delivery.stream.await_args.args[1]
    assert request.models == ("gemini-3.1-flash-lite",)
    reply_markup = delivery.stream.await_args.kwargs["presentation"].actions
    assert reply_markup is not None
    labels = [button.text for row in reply_markup.inline_keyboard for button in row]
    assert labels == [
        "📄 Загрузить другой документ",
        "📋 Выбрать документ",
        "❌ Отменить работу с документами",
        "🎭 Выбрать роль ИИ",
        "✨ Начать новую тему",
    ]
    drain_events(collector)
    assert collector.metrics.api_calls == {"gemini": 1}
    assert collector.metrics.model_usage == {"gemini-3.1-flash-lite": 1}
    assert [users[123]["model_usage"] for users in collector._user_daily.values()] == [{"gemini-3.1-flash-lite": 1}]


@pytest.mark.asyncio
async def test_document_question_no_documents():
    """Shows error when user has no uploaded documents."""
    placeholder = make_placeholder()

    with (
        patch(
            "app.document_processor.get_user_documents",
            new_callable=AsyncMock,
            return_value=[],
        ),
    ):
        from app.handlers.ai_document import _handle_document_question

        await _handle_document_question(placeholder, 123, "What is this?", expected_epoch=0, thinking_level=None)

    placeholder.reply_text.assert_awaited_once()
    text = placeholder.reply_text.call_args[0][0]
    assert "нет" in text.lower() and "документ" in text.lower()


@pytest.mark.asyncio
async def test_document_question_content_missing():
    """Handles case when document content cannot be retrieved."""
    placeholder = make_placeholder()

    with (
        patch(
            "app.document_processor.get_user_documents",
            new_callable=AsyncMock,
            return_value=[{"id": 1, "filename": "test.txt"}],
        ),
        patch(
            "app.document_processor.get_document_content",
            new_callable=AsyncMock,
            return_value=None,
        ),
    ):
        from app.handlers.ai_document import _handle_document_question

        await _handle_document_question(placeholder, 123, "Question", expected_epoch=0, thinking_level=None)

    placeholder.reply_text.assert_awaited_once()
    text = placeholder.reply_text.call_args[0][0]
    assert "содержимое" in text.lower() or "не удалось" in text.lower()


@pytest.mark.asyncio
async def test_document_question_empty_ai_response():
    """Does not render a second error after typed delivery handled it."""
    placeholder = make_placeholder()

    delivery = MagicMock()
    delivery.stream = AsyncMock(
        return_value=FailedDelivery(
            error_code=ErrorCode.EMPTY_RESPONSE,
            displayed_text="Пустой ответ",
            receipt=_receipt(),
        )
    )

    with (
        patch(
            "app.document_processor.get_user_documents",
            new_callable=AsyncMock,
            return_value=[{"id": 1, "filename": "test.txt"}],
        ),
        patch(
            "app.document_processor.get_document_content",
            new_callable=AsyncMock,
            return_value="Some document content",
        ),
        patch(
            "app.response_delivery.delivery.get_telegram_response_delivery",
            return_value=delivery,
        ),
    ):
        from app.handlers.ai_document import _handle_document_question

        await _handle_document_question(placeholder, 123, "Question", expected_epoch=0, thinking_level=None)

    delivery.stream.assert_awaited_once()
    placeholder.edit_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_document_question_records_actual_routed_model():
    """Metrics use the exact model reported by the typed route terminal."""
    placeholder = make_placeholder()
    collector = MetricsCollector()
    await collector.record_api_call("opencode", "opencode-go/qwen3.5-plus")

    delivery = MagicMock()
    delivery.stream = AsyncMock(
        return_value=CompleteDelivery(
            content_text="Fallback answer",
            displayed_text="Fallback answer",
            completion=_completion("opencode-go/qwen3.5-plus"),
            voice_requested=False,
            receipt=_receipt(),
        )
    )

    with (
        patch(
            "app.document_processor.get_user_documents",
            new_callable=AsyncMock,
            return_value=[{"id": 1, "filename": "test.txt"}],
        ),
        patch(
            "app.document_processor.get_document_content",
            new_callable=AsyncMock,
            return_value="Some document content",
        ),
        patch(
            "app.response_delivery.delivery.get_telegram_response_delivery",
            return_value=delivery,
        ),
        patch("app.handlers.ai_document.metrics_collector", collector),
    ):
        from app.handlers.ai_document import _handle_document_question

        await _handle_document_question(placeholder, 123, "Question", expected_epoch=0, thinking_level=None)

    drain_events(collector)
    assert collector.metrics.api_calls == {"opencode": 1}
    assert collector.metrics.model_usage == {"opencode-go/qwen3.5-plus": 1}
    assert [users[123]["model_usage"] for users in collector._user_daily.values()] == [{"opencode-go/qwen3.5-plus": 1}]


@pytest.mark.asyncio
async def test_document_question_exception():
    """Handles general exception during document processing."""
    placeholder = make_placeholder()

    with (
        patch(
            "app.document_processor.get_user_documents",
            new_callable=AsyncMock,
            side_effect=Exception("DB connection lost"),
        ),
    ):
        from app.handlers.ai_document import _handle_document_question

        await _handle_document_question(placeholder, 123, "Question", expected_epoch=0, thinking_level=None)

    placeholder.reply_text.assert_awaited()
    text = placeholder.reply_text.call_args[0][0]
    assert "ошибка" in text.lower()


@pytest.mark.parametrize("changed_at", ["lookup", "reply", "cancel", "evicted", "retired", "purged"])
async def test_missing_document_finishes_only_its_current_selection(monkeypatch, changed_at):
    from app import state
    from app.handlers.msg_document import handle_document_question
    from app.i18n import t

    uid = 123
    writes = []
    monkeypatch.setattr(state, "USER_STATES", state._UserStateStore(1))
    monkeypatch.setattr(state, "_schedule_persist", lambda s: writes.append((s.document_mode, s.selected_document_id)))
    state.set_document_mode(uid, True, 7)
    message = make_placeholder()
    message.text = "Which document?"
    update = SimpleNamespace(effective_user=SimpleNamespace(id=uid), message=message)

    async def missing(doc, owner, *, raise_on_error):
        assert (doc, owner, raise_on_error) == (7, uid, True)
        if changed_at == "lookup":
            state.set_document_mode(uid, True, 8)
        if changed_at == "evicted":
            state.get_user_state(0)
            assert uid not in state.USER_STATES._states
            gc.collect()

    async def reply(text, *, reply_markup):
        assert text == t("doc.not_found")
        assert reply_markup.inline_keyboard[0][0].callback_data == "open_documents"
        if changed_at in {"retired", "purged"}:
            state.purge_user_runtime_state(uid)
        if changed_at == "purged":
            state.get_user_state(0)
        if changed_at in {"reply", "retired"}:
            state.set_document_mode(uid, True, 8)
        if changed_at == "cancel":
            raise asyncio.CancelledError

    monkeypatch.setattr("app.documents.repository.get_document_by_id", missing)
    message.reply_text.side_effect = reply
    if changed_at == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await handle_document_question(update, SimpleNamespace(), 7)
    else:
        await handle_document_question(update, SimpleNamespace(), 7)
    message.reply_text.assert_awaited_once()
    if changed_at == "purged":
        assert list(state.USER_STATES._states) == [0] and uid not in state.USER_STATES
        assert writes == [(True, 7)]
        return
    final = (False, None) if changed_at == "evicted" else (True, 7 if changed_at == "cancel" else 8)
    assert writes == ([(True, 7)] if changed_at == "cancel" else [(True, 7), final])
    assert (state.is_in_document_mode(uid), state.get_selected_document_id(uid)) == final
