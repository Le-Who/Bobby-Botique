"""Tests for app.handlers.ai_chat — regular conversational AI chat."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.errors import ErrorCode
from app.handlers.ai_chat import _build_chat_response_markup, _handle_regular_chat
from app.providers.stream_types import (
    FailurePhase,
    FinishReason,
    GroundingReport,
    KeyDisposition,
    ProviderKind,
    RetryDisposition,
    RouteUsed,
    StreamCompleted,
    StreamFailed,
    TokenUsage,
)
from app.response_delivery.outcomes import (
    CompleteDelivery,
    FailedDelivery,
    PartialDelivery,
)
from app.response_delivery.presentation import PresentationFacts
from app.response_delivery.renderer import (
    DeliveryKind,
    DeliveryReceipt,
    TelegramMessageRef,
)
from tests.factories import make_chat_state, make_telegram_message


@pytest.fixture(autouse=True)
def _allow_durable_private_data_boundaries():
    """Unit tests isolate DB/provider orchestration from the durable gate."""

    @asynccontextmanager
    async def allowed_lease(*_args, **_kwargs):
        yield True

    async def current_generation(_user_id, *, expected_epoch):
        return 0 if expected_epoch is None else expected_epoch

    with (
        patch("app.repos.memory_consent.private_data_lease", allowed_lease),
        patch(
            "app.handlers.ai_chat.ensure_chat_generation",
            side_effect=current_generation,
        ),
    ):
        yield


def _receipt(message_id: int = 55) -> DeliveryReceipt:
    return DeliveryReceipt(
        kind=DeliveryKind.MESSAGE,
        message_ids=(message_id,),
        final_message=TelegramMessageRef(chat_id=456, message_id=message_id),
    )


def _completion(total_tokens: int = 42) -> StreamCompleted:
    return StreamCompleted(
        finish_reason=FinishReason.from_raw("STOP"),
        usage=TokenUsage(total=total_tokens),
        grounding=GroundingReport(),
        route=RouteUsed(
            provider=ProviderKind.GEMINI,
            requested_model="gemini-3.1-flash-lite",
            actual_model="gemini-3.1-flash-lite",
        ),
    )


@pytest.fixture
def mock_boundaries():
    """Setup external boundaries for AI Chat handler with strict AAA isolation.

    We ONLY mock the actual external dependencies:
    1. The turn persistence boundary (save_chat_turn)
    2. The typed Telegram response-delivery boundary
    3. The model resolution boundary (_resolve_ai_request) to simulate specific provider states
       without doing real DB lookups.
    4. Graph and fallback memory searches, stage updates, and metrics
    """

    with (
        patch("app.handlers.ai_chat.save_chat_turn", new_callable=AsyncMock) as m_update_chat,
        patch("app.handlers.ai_chat._resolve_ai_request", new_callable=AsyncMock) as m_resolve,
        patch("app.response_delivery.delivery.get_telegram_response_delivery") as get_delivery,
        patch("app.repos.memory.search_memories_with_graph", return_value=([], [], {})),
        patch("app.repos.memory.search_memories_with_llm_judge", return_value=[]),
        patch("app.handlers.ai_chat.update_stage", new_callable=AsyncMock),
        patch("app.metrics.role_conv_metrics.record_summarization", new_callable=AsyncMock),
    ):
        m_update_chat.return_value = "saved"
        m_resolve.return_value = (
            {"api_key": "k", "key_hash": "h"},
            "gemini-3.1-flash-lite",
            "direct",
        )

        delivery = MagicMock()
        delivery.stream = AsyncMock(
            return_value=CompleteDelivery(
                content_text="Hello world!",
                displayed_text="Hello world!",
                completion=_completion(),
                voice_requested=False,
                receipt=_receipt(),
            )
        )
        get_delivery.return_value = delivery
        yield {
            "resolve": m_resolve,
            "update_chat": m_update_chat,
            "delivery": delivery,
        }


@pytest.mark.asyncio
async def test_active_turn_does_not_mutate_the_source_or_grow_the_assemblers_retained_list(
    mock_boundaries, monkeypatch
):
    from app.context_assembler import get_assembler

    assembler = get_assembler()
    original_assemble = assembler.assemble
    control = []

    def capture(**kwargs):
        result = original_assemble(**kwargs)
        control.append(result)
        return result

    monkeypatch.setattr(assembler, "assemble", capture)
    placeholder = make_telegram_message(user_id=123, chat_id=123)
    placeholder.chat.type = "private"
    placeholder.get_bot = MagicMock(return_value=None)
    messages = [{"role": "user", "parts": ["первая заметка"]}, {"role": "model", "parts": ["первый ответ"]}]
    chat = make_chat_state(history=messages, ltm_enabled=False)

    await _handle_regular_chat(placeholder, 123, "следующий вопрос", chat)

    (ctx,) = control
    assert len(ctx.retained_history) == len(messages) == 2
    assert chat.history[:-2] == ctx.retained_history == messages
    assert chat.history[-2]["parts"] == ["следующий вопрос"] and chat.history[-1]["role"] == "model"
    messages[0]["parts"].append("внешнее изменение")
    assert chat.history[0]["parts"] == ctx.retained_history[0]["parts"] == ["первая заметка"]
    request = mock_boundaries["delivery"].stream.await_args.args[1]
    assert [p.text for t in request.turns for p in t.parts] == ["первая заметка", "первый ответ", "следующий вопрос"]


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [None, "Объясняй простыми словами."])
async def test_short_clarification_keeps_the_name_and_disambiguation_instructions(mock_boundaries, role):
    from app.providers.openai import responses_payload

    placeholder = make_telegram_message(user_id=123, chat_id=123)
    placeholder.chat.type = "private"
    placeholder.get_bot = MagicMock(return_value=None)
    chat = make_chat_state(
        history=[{"role": "user", "parts": ["Алвенто это"]}, {"role": "model", "parts": ["О чём речь?"]}],
        system_prompt=role,
        ltm_enabled=False,
    )
    await _handle_regular_chat(placeholder, 123, "таблетки", chat)

    request = mock_boundaries["delivery"].stream.await_args.args[1]
    payload = await responses_payload(request, "openai-direct/gpt-6-luna")
    assert [(turn["role"], turn["content"][0]["text"]) for turn in payload["input"]] == [
        ("user", "Алвенто это"),
        ("assistant", "О чём речь?"),
        ("user", "таблетки"),
    ]
    instructions = payload["instructions"].lower()
    assert "tools" not in payload
    assert request.search_fallback_instruction
    assert "опечат" in instructions and "транслит" in instructions
    assert "предыдущ" in instructions and "вероятн" in instructions
    assert "дозиров" in instructions


@pytest.mark.asyncio
@pytest.mark.parametrize("result", ["public evidence", "", TimeoutError()])
async def test_gateway_chat_uses_one_public_lookup_and_keeps_evidence_out_of_history(
    mock_boundaries, monkeypatch, result
):
    model = "opencode-go/qwen3.5-plus"
    mock_boundaries["resolve"].return_value = ({"api_key": "fake"}, model, "direct")
    search = AsyncMock(return_value=result)
    if isinstance(result, Exception):
        search.side_effect = result
    monkeypatch.setattr("app.search_jina.search_for_grounding", search)
    placeholder = make_telegram_message(user_id=123, chat_id=123)
    placeholder.get_bot = MagicMock(return_value=None)
    chat = make_chat_state(
        model=model,
        ltm_enabled=False,
        history=[
            {"role": "user", "parts": ["личная заметка"]},
            {"role": "model", "parts": ["ок"]},
        ],
    )
    text = "Погода в Париже сегодня"
    await _handle_regular_chat(placeholder, 123, text, chat)

    search.assert_awaited_once()
    assert search.await_args.args == (text,)
    request = mock_boundaries["delivery"].stream.await_args.args[1]
    assert request.models == (model,)
    assert request.grounding.value == ("provided_context" if result == "public evidence" else "none")
    assert ("public evidence" in str(request.turns)) == (result == "public evidence")
    assert chat.history[-2]["parts"] == [text]
    assert "public evidence" not in str(chat.history)


@pytest.mark.asyncio
@pytest.mark.parametrize("reasoning", [None, "auto", "low", "high"])
async def test_openai_profile_replaces_saved_gemini_model_and_ignores_user_reasoning(
    mock_boundaries, monkeypatch, reasoning
):
    from app.process_policies import ResolvedPolicy

    model = "openai-direct/test-chat"
    monkeypatch.setattr(
        "app.process_policies.resolve_process", AsyncMock(return_value=ResolvedPolicy((model,), "sequential", True, 42))
    )
    exact = AsyncMock(return_value=({"api_key": "test-openai", "key_hash": "hash"}, model, "direct"))
    monkeypatch.setattr("app.agent_use_cases.AgentRequestUseCase.resolve_exact_ai_request", exact)
    placeholder = make_telegram_message(user_id=123, chat_id=123)
    placeholder.chat.type = "private"
    placeholder.get_bot = MagicMock(return_value=None)
    chat_state = make_chat_state(model="gemini-previous-user-choice", ltm_enabled=False, thinking_level=reasoning)

    await _handle_regular_chat(placeholder, 123, "Explain this complex architecture", chat_state)

    request = mock_boundaries["delivery"].stream.await_args.args[1]
    assert request.models == (model,)
    assert request.allow_model_fallback is False
    assert request.thinking_level is None
    assert request.openai_uses_model_default is True
    assert chat_state.model == "gemini-previous-user-choice"
    assert chat_state.thinking_level == reasoning
    exact.assert_awaited_once_with(model)
    mock_boundaries["resolve"].assert_not_awaited()


@pytest.mark.parametrize("custom,credentials", [(False, True), (True, True), (False, False)])
async def test_base_provider_routes_inherited_chat_without_overwriting_choice(
    mock_boundaries, monkeypatch, custom, credentials
):
    from app.config import settings
    from app.runtime_settings.lifecycle import runtime_settings_scope
    from app.runtime_settings.store import SettingsSnapshot

    monkeypatch.setattr(settings, "FREETHEAI_API_KEYS", ["synthetic"] if credentials else [])
    monkeypatch.setattr(settings, "FREETHEAI_DEFAULT_MODEL", "cat/selected-test")
    monkeypatch.setattr(settings, "PRIMARY_PROVIDER", "gemini")
    selected = "gemini-personal" if custom else settings.DEFAULT_MODEL
    expected = "cat/selected-test" if credentials and not custom else selected
    resolver = mock_boundaries["resolve"]
    resolver.return_value = ({"api_key": "synthetic", "key_hash": "safe"}, expected, "direct")
    placeholder = make_telegram_message(user_id=123, chat_id=123)
    placeholder.get_bot = MagicMock(return_value=None)
    chat_state = make_chat_state(model=selected, ltm_enabled=False)
    async with runtime_settings_scope(SettingsSnapshot(42, {"live_route:base_provider": "freetheai"})):
        await _handle_regular_chat(placeholder, 123, "Give me an answer", chat_state)

    if credentials:
        resolver.assert_awaited_once_with(expected)
    else:
        resolver.assert_awaited_once_with(expected, use_openrouter=False)
    assert mock_boundaries["delivery"].stream.await_args.args[1].models == (expected,)
    assert chat_state.model == selected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model",
    ["openai-direct/test-chat", "opencode-go/qwen3.5-plus", "cat/selected-test", "google/gemini-3.1-flash-lite"],
)
async def test_external_chat_memory_recall_uses_separate_gemini_embedding_key(mock_boundaries, monkeypatch, model):
    from app.process_policies import ResolvedPolicy
    from app.repos.memory_config import EMBEDDING_MODEL

    monkeypatch.setattr(
        "app.process_policies.resolve_process", AsyncMock(return_value=ResolvedPolicy((model,), "sequential", True, 42))
    )
    monkeypatch.setattr(
        "app.agent_use_cases.AgentRequestUseCase.resolve_exact_ai_request",
        AsyncMock(return_value=({"api_key": "test-chat-provider", "key_hash": "hash"}, model, "direct")),
    )
    embedding = AsyncMock(return_value={"api_key": "test-gemini-embedding", "key_hash": "embedding"})
    monkeypatch.setattr("app.repos.keys.get_available_gemini_key", embedding)
    inject = AsyncMock(side_effect=lambda **kwargs: (kwargs["system_instruction"], {}))
    monkeypatch.setattr("app.context.compression.inject_memory_layers", inject)
    placeholder = make_telegram_message(user_id=123, chat_id=123)
    placeholder.chat.type = "private"
    placeholder.get_bot = MagicMock(return_value=None)
    await _handle_regular_chat(
        placeholder, 123, "A question about my project", make_chat_state(ltm_enabled=True), capture_text_memory=False
    )
    embedding.assert_awaited_once_with(model_name=EMBEDDING_MODEL)
    assert inject.await_args.kwargs["api_key"] == "test-gemini-embedding"


@pytest.mark.parametrize("recall", ["allowed", "revoked", "superseded"])
async def test_recalled_memory_counts_toward_the_sent_prompt_budget(mock_boundaries, monkeypatch, recall):
    from app.context.token_budget import RESPONSE_RESERVE
    from app.handlers.retry_requests import begin_request
    from app.prompt_registry import estimate_tokens_cyrillic

    @asynccontextmanager
    async def lease(*args, purpose, **kwargs):
        yield recall != "revoked" or purpose != "ltm:chat"

    async def inject(**kwargs):
        if recall == "superseded":
            begin_request(123, "chat", "newer request", chat)
            chat.history = [{"role": "user", "parts": ["newer request"]}]
            chat.context_summary = "newer summary"
        return kwargs["system_instruction"] + "memory " * 3000, {"l2_memories": 1}

    monkeypatch.setattr(
        "app.handlers.ai_chat._setting",
        lambda name, default: {"MODEL_CONTEXT_BUDGETS": {}, "DEFAULT_CONTEXT_BUDGET": 25000}.get(name, default),
    )
    monkeypatch.setattr("app.context.compression.inject_memory_layers", inject)
    monkeypatch.setattr("app.repos.memory_consent.private_data_lease", lease)
    placeholder = make_telegram_message(user_id=123, chat_id=123)
    placeholder.chat.type = "private"
    placeholder.get_bot = MagicMock(return_value=None)
    messages = [{"role": role, "parts": ["x" * 1200]} for _ in range(10) for role in ("user", "model")]
    chat = make_chat_state(history=messages, ltm_enabled=True)
    await _handle_regular_chat(placeholder, 123, "question", chat, capture_text_memory=False)
    if recall == "superseded":
        assert chat.history == [{"role": "user", "parts": ["newer request"]}]
        assert chat.context_summary == "newer summary"
        mock_boundaries["delivery"].stream.assert_not_awaited()
        return
    request = mock_boundaries["delivery"].stream.await_args.args[1]
    cost = sum(estimate_tokens_cyrillic(part.text) for turn in request.turns for part in turn.parts)
    assert request.system_instruction.endswith("memory " * 3000) is (recall == "allowed")
    if recall == "revoked":
        assert chat.history[:-2] == messages
    assert cost + estimate_tokens_cyrillic(request.system_instruction) + RESPONSE_RESERVE <= 25000


@pytest.mark.asyncio
async def test_successful_chat_response_appended_to_history(mock_boundaries):
    """
    Risk Covered: System fails to persist AI reply or token counts.
    Level: Unit.
    """
    user_id = 123
    placeholder = make_telegram_message(user_id=user_id, chat_id=user_id)
    placeholder.chat.type = "private"
    placeholder.get_bot = MagicMock(return_value=None)

    chat_state = make_chat_state(
        history=[
            {"role": "user", "parts": ["Earlier question"]},
            {"role": "model", "parts": ["Earlier answer"]},
        ]
    )

    await _handle_regular_chat(placeholder, user_id, "Hi", chat_state)

    mock_boundaries["update_chat"].assert_awaited()

    saved_state = mock_boundaries["update_chat"].call_args_list[-1][0][1]

    assert len(saved_state.history) == 4, "Expected one real user/model turn"
    assert saved_state.history[-2]["role"] == "user"
    assert saved_state.history[-1]["role"] == "model"
    assert "Hello world!" in saved_state.history[-1]["parts"][0]

    assert saved_state.token_count > 0, "Expected updated token count based on the assembled chunk"


@pytest.mark.asyncio
@pytest.mark.parametrize("succeeded", [True, False])
async def test_chat_completion_credits_only_a_visible_user_model_response(mock_boundaries, monkeypatch, succeeded):
    from datetime import datetime

    from app import metrics
    from tests.test_metrics_accounting import drain_events

    collector = metrics.MetricsCollector()
    monkeypatch.setattr(metrics, "metrics_collector", collector)
    await collector.record_api_call("gemini", "gemini-3.1-flash-lite")
    if not succeeded:
        mock_boundaries["delivery"].stream.return_value = FailedDelivery(
            error_code=ErrorCode.EMPTY_RESPONSE, displayed_text="No response", receipt=_receipt()
        )
    placeholder = make_telegram_message(user_id=123, chat_id=123)
    placeholder.chat.type = "private"
    placeholder.get_bot = MagicMock(return_value=None)

    await _handle_regular_chat(placeholder, 123, "Hi", make_chat_state(ltm_enabled=False))
    drain_events(collector)

    assert collector.metrics.api_calls == {"gemini": 1}
    assert collector.metrics.model_usage == {"gemini-3.1-flash-lite": 1}
    user = collector._user_daily[datetime.now(metrics.time_utils.get_kyiv_tz()).date().isoformat()][123]
    assert user["model_usage"] == ({"gemini-3.1-flash-lite": 1} if succeeded else {})
    assert user["request_count"] == 0, "The message owner records per-user requests"
    await collector.record_request("handle_message", 1, user_id=123)
    drain_events(collector)
    assert collector.metrics.request_count == 1
    assert collector.metrics.error_count == int(not succeeded)


@pytest.mark.asyncio
async def test_chat_keeps_private_lease_through_post_stream_side_effects(mock_boundaries):
    """Derived private output must remain leased through voice and persistence."""
    placeholder = make_telegram_message(user_id=123, chat_id=123)
    placeholder.chat.type = "private"
    placeholder.get_bot = MagicMock(return_value=None)
    chat_state = make_chat_state(ltm_enabled=False)
    chat_state.voice_id = None
    chat_state.tts_temperature = None
    lease_active = False
    observed: dict[str, bool] = {}

    @asynccontextmanager
    async def tracked_lease(*_args, **_kwargs):
        nonlocal lease_active
        lease_active = True
        try:
            yield True
        finally:
            lease_active = False

    async def stream_response(*_args, **_kwargs):
        observed["stream"] = lease_active
        return CompleteDelivery(
            content_text="Private answer",
            displayed_text="Private answer",
            completion=_completion(),
            voice_requested=True,
            receipt=_receipt(),
        )

    async def persist_chat(*_args, **_kwargs):
        observed["persist"] = lease_active
        return "saved"

    async def enqueue_voice(**_kwargs):
        observed["voice"] = lease_active

    def bind_provenance(*_args, **_kwargs):
        observed["provenance"] = lease_active

    mock_boundaries["delivery"].stream.side_effect = stream_response
    mock_boundaries["update_chat"].side_effect = persist_chat

    with (
        patch("app.repos.memory_consent.private_data_lease", tracked_lease),
        patch("app.repos.memory.bind_retrieved_edges_to_response", bind_provenance),
        patch("app.voice_engine.fire_voice_reply", new_callable=AsyncMock, side_effect=enqueue_voice),
    ):
        await _handle_regular_chat(placeholder, 123, "Private question", chat_state)

    assert observed == {
        "stream": True,
        "provenance": True,
        "voice": True,
        "persist": True,
    }
    assert lease_active is False


@pytest.mark.asyncio
async def test_custom_current_user_parts_persist_one_text_turn_without_binary_media(mock_boundaries):
    """Voice/image confirmation must not duplicate turns or persist raw media bytes."""
    placeholder = make_telegram_message(user_id=123, chat_id=123)
    placeholder.chat.type = "private"
    placeholder.get_bot = MagicMock(return_value=None)
    chat_state = make_chat_state(history=[])
    media_part = b"\x89PNG\r\n\x1a\n"
    user_parts = ["🎤 Voice transcript", media_part]

    await _handle_regular_chat(
        placeholder,
        123,
        "Voice transcript",
        chat_state,
        user_parts=user_parts,
    )

    saved_state = mock_boundaries["update_chat"].call_args_list[-1][0][1]
    assert [message["role"] for message in saved_state.history] == ["user", "model"]
    assert saved_state.history[0]["parts"] == ["🎤 Voice transcript"]
    assert media_part not in saved_state.history[0]["parts"]


@pytest.mark.asyncio
async def test_auto_routed_voice_passes_one_marked_text_turn_to_chat_pipeline():
    from app.handlers.msg_voice import _auto_route_to_chat
    from app.i18n import t

    placeholder = make_telegram_message(user_id=123, chat_id=123)
    placeholder.edit_text = AsyncMock()
    new_placeholder = make_telegram_message(user_id=123, chat_id=123)
    placeholder.reply_text = AsyncMock(return_value=new_placeholder)
    chat_state = make_chat_state(ltm_enabled=False)

    with (
        patch("app.handlers.msg_voice.get_user_chat", new_callable=AsyncMock, return_value=chat_state),
        patch(
            "app.voice_intent.detect_tts_intent",
            new_callable=AsyncMock,
            return_value=SimpleNamespace(explicit_tts=False),
        ),
        patch("app.handlers.ai_chat._handle_regular_chat", new_callable=AsyncMock) as handle_chat,
    ):
        await _auto_route_to_chat(
            placeholder,
            "Voice transcript",
            "ru",
            123,
            b"audio",
            SimpleNamespace(file_unique_id="voice-file"),
            placeholder,
        )

    handle_chat.assert_awaited_once()
    assert handle_chat.await_args.kwargs["user_parts"] == [f"{t('voice.history_marker', 'ru')}\nVoice transcript"]
    assert handle_chat.await_args.kwargs["capture_text_memory"] is False


@pytest.mark.asyncio
async def test_synthetic_summary_is_not_persisted_as_chat_history(mock_boundaries):
    placeholder = make_telegram_message(user_id=123, chat_id=123)
    placeholder.chat.type = "private"
    placeholder.get_bot = MagicMock(return_value=None)
    chat_state = make_chat_state(
        history=[
            {"role": "user", "parts": ["Earlier question"]},
            {"role": "model", "parts": ["Earlier answer"]},
        ],
        ltm_enabled=False,
    )
    chat_state.context_summary = "A synthetic summary that belongs only in the provider prompt"

    await _handle_regular_chat(placeholder, 123, "Real new question", chat_state)

    saved_state = mock_boundaries["update_chat"].call_args_list[-1][0][1]
    persisted_text = "\n".join(str(message.get("parts", "")) for message in saved_state.history)
    assert "Контекст предыдущей беседы" not in persisted_text
    assert "Понял, учитываю контекст" not in persisted_text
    assert [message["role"] for message in saved_state.history[-2:]] == ["user", "model"]
    assert "Real new question" in str(saved_state.history[-2]["parts"])


@pytest.mark.asyncio
async def test_ltm_disabled_does_not_submit_automatic_capture(mock_boundaries):
    placeholder = make_telegram_message(user_id=123, chat_id=123)
    placeholder.chat.type = "private"
    placeholder.get_bot = MagicMock(return_value=None)
    chat_state = make_chat_state(ltm_enabled=False)

    with patch("app.handlers.ai_chat._store_memory_in_background") as capture:
        await _handle_regular_chat(
            placeholder,
            123,
            "This request is deliberately long enough for automatic memory capture",
            chat_state,
        )

    capture.assert_not_called()


@pytest.mark.asyncio
async def test_media_route_can_disable_duplicate_text_capture(mock_boundaries):
    placeholder = make_telegram_message(user_id=123, chat_id=123)
    placeholder.chat.type = "private"
    placeholder.get_bot = MagicMock(return_value=None)
    chat_state = make_chat_state(ltm_enabled=True)

    with patch("app.handlers.ai_chat._store_memory_in_background") as capture:
        await _handle_regular_chat(
            placeholder,
            123,
            "Voice transcript stored by the media-specific pipeline",
            chat_state,
            capture_text_memory=False,
        )

    capture.assert_not_called()


@pytest.mark.asyncio
async def test_retrieved_edges_are_bound_explicitly_across_child_task(mock_boundaries):
    """Retrieval runs under gather(), so task-local provenance must be returned explicitly."""
    placeholder = make_telegram_message(user_id=123, chat_id=123)
    placeholder.chat.type = "private"
    placeholder.get_bot = MagicMock(return_value=None)
    chat_state = make_chat_state(ltm_enabled=True)

    with (
        patch(
            "app.context.compression.inject_memory_layers",
            new_callable=AsyncMock,
            return_value=("system with memory", {"l2_memories": 1}),
        ),
        patch(
            "app.repos.memory.get_current_retrieved_edge_ids",
            return_value=[701, 702],
        ) as current_edges,
        patch("app.repos.memory.bind_retrieved_edges_to_response") as bind_edges,
    ):
        await _handle_regular_chat(placeholder, 123, "What do you remember?", chat_state)

    current_edges.assert_called_once_with(123)
    bind_edges.assert_called_once_with(123, 55, edge_ids=[701, 702])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tag,labels",
    [
        ("[SUGGESTIONS: More details]", ["More details"]),
        (
            "[ SUGGESTIONS: Как проверить название | Где найти инструкцию | Что за вещество ]",
            ["Как проверить название", "Где найти инструкцию", "Что за вещество"],
        ),
    ],
    ids=["canonical", "spaced"],
)
async def test_streamed_chat_delegates_complete_keyboard_to_delivery(mock_boundaries, tag, labels):
    """Delivery owns the final keyboard so a long-read row cannot be overwritten."""
    placeholder = make_telegram_message(user_id=123, chat_id=123)
    placeholder.chat.type = "private"
    placeholder.get_bot = MagicMock(return_value=None)
    chat_state = make_chat_state(history=[{"role": "user", "parts": ["Hi"]}])

    await _handle_regular_chat(placeholder, 123, "Hi", chat_state)

    delivery = mock_boundaries["delivery"]
    presentation = delivery.stream.await_args.kwargs["presentation"]
    prepared = presentation.prepare(
        PresentationFacts(
            raw_content=f"Hello world!\n[INTENT:research]\n{tag}",
            terminal=_completion(),
            voice_requested=False,
        )
    )

    assert prepared.content_text == "Hello world!"
    assert prepared.actions is not None
    assert [button.text for button in prepared.actions.inline_keyboard[0]] == [f"✨ {label}" for label in labels]
    callback_data = [button.callback_data for row in prepared.actions.inline_keyboard for button in row]
    assert any(value and value.startswith("suggest:") for value in callback_data)
    assert "intent_route:research" in callback_data
    assert any(value and value.startswith("retry_last:") for value in callback_data)


def test_chat_response_markup_preserves_all_dynamic_actions():
    markup = _build_chat_response_markup(
        "```python\nprint('a sufficiently long code sample')\n```",
        intent="draw",
        suggestions=[{"id": "detail", "label": "Подробнее"}],
        lang="ru",
        branch_id="branch-1",
        is_deep_dive=True,
        is_forward_batch=True,
        memories_injected=2,
        graph_triples_count=3,
    )

    buttons = [button for row in markup.inline_keyboard for button in row]
    callback_data = [button.callback_data for button in buttons]
    assert "suggest:detail" in callback_data
    assert "intent_route:draw" in callback_data
    assert "branch_return" in callback_data
    assert "deepdive:new_topic" in callback_data
    assert "fwd_save" in callback_data
    assert "show_facts" in callback_data
    assert "feedback:reveal" in callback_data
    assert any(button.copy_text is not None for button in buttons)
    assert any(button.text == "📚 5 фактов" for button in buttons)


@pytest.mark.asyncio
async def test_interrupted_chat_delegates_recovery_keyboard_to_stream(mock_boundaries):
    """Recovery actions must be merged by the stream instead of replacing Reader."""
    placeholder = make_telegram_message(user_id=123, chat_id=123)
    placeholder.chat.type = "private"
    placeholder.reply_to_message = None
    placeholder.get_bot = MagicMock(return_value=None)
    chat_state = make_chat_state(history=[{"role": "user", "parts": ["Hi"]}])
    terminal = StreamFailed(
        code=ErrorCode.TIMEOUT,
        phase=FailurePhase.AFTER_TEXT,
        retry=RetryDisposition.RETRY_LATER,
        key=KeyDisposition.TRANSIENT_FAILURE,
        diagnostic="stream timeout",
    )
    mock_boundaries["delivery"].stream.return_value = PartialDelivery(
        content_text="Partial response",
        displayed_text="Partial response\n\n⚠️ timeout",
        terminal=terminal,
        voice_requested=False,
        receipt=_receipt(),
    )

    with patch("app.handlers.ai_chat.set_error_reaction", new_callable=AsyncMock):
        await _handle_regular_chat(placeholder, 123, "Hi", chat_state)

    presentation = mock_boundaries["delivery"].stream.await_args.kwargs["presentation"]
    interrupted_markup = presentation.recovery_actions
    assert interrupted_markup is not None
    callback_data = [button.callback_data for row in interrupted_markup.inline_keyboard for button in row]
    assert callback_data[0] == "continue_stream"
    assert callback_data[1].startswith("retry_last:")
    from app.utils.metrics_middleware import consume_operation_failure

    assert consume_operation_failure() is True


@pytest.mark.asyncio
async def test_exhausted_limits_shows_error_message(mock_boundaries):
    """
    Risk Covered: System crashes or hangs when API keys are exhausted.
    Level: Unit.
    """
    user_id = 123
    placeholder = make_telegram_message(user_id=user_id, chat_id=user_id)
    chat_state = make_chat_state()

    mock_boundaries["resolve"].return_value = (None, None, "all_exhausted")

    await _handle_regular_chat(placeholder, user_id, "Hi", chat_state)

    placeholder.edit_text.assert_awaited_once()
    edited_text = placeholder.edit_text.call_args[0][0].lower()
    assert "исчерпаны" in edited_text or "лимит" in edited_text
    mock_boundaries["delivery"].stream.assert_not_called()


@pytest.mark.asyncio
async def test_admin_chat_plan_bypasses_exhausted_legacy_preflight(mock_boundaries):
    from app.process_policies import ResolvedPolicy

    placeholder = make_telegram_message(user_id=123, chat_id=123)
    placeholder.chat.type = "private"
    placeholder.get_bot = MagicMock(return_value=None)
    state = make_chat_state()
    mock_boundaries["resolve"].return_value = (None, None, "all_exhausted")
    policy = ResolvedPolicy(("gemini-configured", "gemini-backup"), "sequential", True, 9)
    with (
        patch("app.process_policies.resolve_process", new=AsyncMock(return_value=policy)),
        patch(
            "app.agent_use_cases.AgentRequestUseCase.resolve_exact_ai_request",
            new=AsyncMock(return_value=(None, "gemini-configured", "all_exhausted")),
        ),
    ):
        await _handle_regular_chat(placeholder, 123, "Hi", state)
    mock_boundaries["resolve"].assert_not_awaited()
    mock_boundaries["delivery"].stream.assert_awaited_once()


@pytest.mark.asyncio
async def test_model_exhausted_prompts_fallback_confirmation(mock_boundaries):
    """
    Risk Covered: Silent failure when switching to fallback model instead of asking user.
    Level: Unit.
    """
    user_id = 123
    placeholder = make_telegram_message(user_id=user_id, chat_id=user_id)
    chat_state = make_chat_state()
    mock_boundaries["resolve"].return_value = (
        {"api_key": "fixed_key"},
        "gemini-3.1-flash-lite",
        "confirm_fallback",
    )

    await _handle_regular_chat(placeholder, user_id, "Hi", chat_state)

    placeholder.edit_text.assert_awaited_once()
    call_args, call_kwargs = placeholder.edit_text.call_args
    assert "reply_markup" in call_kwargs, "Expected inline keyboard for fallback confirmation"
    assert "gemini-3.1-flash-lite" in call_args[0], "Expected fallback model name in prompt"
    mock_boundaries["delivery"].stream.assert_not_called()


@pytest.mark.asyncio
async def test_empty_response_rolls_back_history(mock_boundaries):
    """
    Risk Covered: Storing empty AI responses clutters history and causes errors on next turn.
    Level: Unit.
    """
    user_id = 123
    placeholder = make_telegram_message(user_id=user_id, chat_id=user_id)

    chat_state = make_chat_state(
        history=[
            {"role": "user", "parts": ["Hi"]},
            {"role": "model", "parts": ["Hello"]},
        ]
    )

    mock_boundaries["delivery"].stream.return_value = FailedDelivery(
        error_code=ErrorCode.EMPTY_RESPONSE,
        displayed_text="Не удалось получить ответ от API.",
        receipt=_receipt(),
    )

    with patch("app.errors.build_retry_and_roles_keyboard", return_value=None):
        await _handle_regular_chat(placeholder, user_id, "Hi", chat_state)

    mock_boundaries["update_chat"].assert_awaited()
    saved_state = mock_boundaries["update_chat"].call_args_list[-1][0][1]

    assert saved_state.history[-1]["role"] == "model", "Should roll back to the previous model message"

    placeholder.edit_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_truncated_request_rolls_back_summary_and_does_not_schedule_llm(mock_boundaries):
    placeholder = make_telegram_message(user_id=123, chat_id=123)
    placeholder.get_bot = MagicMock(return_value=None)
    original_history = [
        {"role": "user", "parts": ["Old question"]},
        {"role": "model", "parts": ["Old answer"]},
    ]
    chat_state = make_chat_state(history=list(original_history), ltm_enabled=False)
    chat_state.context_summary = "previous durable summary"
    assembled = SimpleNamespace(
        history=[{"role": "user", "parts": ["New question"]}],
        retained_history=[],
        summary="new request-local summary",
        was_truncated=True,
        messages_dropped=2,
        dropped_tokens=7,
        audit_hash="audit",
        llm_summarization_scheduled=True,
        dropped_messages=list(original_history),
    )
    assembler = MagicMock()
    assembler.assemble.return_value = assembled
    mock_boundaries["delivery"].stream.return_value = FailedDelivery(
        error_code=ErrorCode.EMPTY_RESPONSE,
        displayed_text="No response",
        receipt=_receipt(),
    )

    with (
        patch("app.context_assembler.get_assembler", return_value=assembler),
        patch("app.context.summarizer.schedule_llm_summarization") as schedule_summary,
    ):
        await _handle_regular_chat(placeholder, 123, "New question", chat_state)

    assert chat_state.history == original_history
    assert chat_state.context_summary == "previous durable summary"
    schedule_summary.assert_not_called()


@pytest.mark.asyncio
async def test_successful_async_summary_uses_context_only_compare_and_swap(mock_boundaries):
    placeholder = make_telegram_message(user_id=123, chat_id=123)
    placeholder.get_bot = MagicMock(return_value=None)
    dropped = [{"role": "user", "parts": ["Old question"]}]
    chat_state = make_chat_state(history=list(dropped), ltm_enabled=False)
    chat_state.context_summary = "previous summary"
    assembled = SimpleNamespace(
        history=[{"role": "user", "parts": ["New question"]}],
        retained_history=[],
        summary="local summary snapshot",
        was_truncated=True,
        messages_dropped=1,
        dropped_tokens=4,
        audit_hash="audit",
        llm_summarization_scheduled=True,
        dropped_messages=dropped,
    )
    assembler = MagicMock()
    assembler.assemble.return_value = assembled

    with (
        patch("app.context_assembler.get_assembler", return_value=assembler),
        patch("app.context.summarizer.schedule_llm_summarization") as schedule_summary,
        patch(
            "app.repos.chats.replace_context_summary",
            new_callable=AsyncMock,
            return_value=True,
            create=True,
        ) as replace_summary,
    ):
        await _handle_regular_chat(placeholder, 123, "New question", chat_state)
        callback = schedule_summary.call_args.kwargs["callback"]
        update_count = mock_boundaries["update_chat"].await_count
        await callback("refined LLM summary")

    replace_summary.assert_awaited_once_with(
        123,
        expected_summary="local summary snapshot",
        new_summary="refined LLM summary",
        expected_epoch=0,
    )
    assert mock_boundaries["update_chat"].await_count == update_count
    assert mock_boundaries["update_chat"].await_args.kwargs["dropped"] == 1


@pytest.mark.asyncio
async def test_graph_triples_do_not_shadow_translation_function(mock_boundaries):
    """
    Regression test for incident 2026-04-05:
    UnboundLocalError: cannot access local variable 't' where it is not associated with a value.

    Root cause: `for t in current_triples` loop in the graph injection block was
    shadowing `from app.i18n import t`, causing the translation function to become
    unreachable for the rest of _handle_regular_chat.

    This test verifies that when LTM returns both memories AND graph_triples, the
    handler completes without crashing and the final state is persisted normally.

    Risk Covered: Memory-recall queries crash silently mid-response with UnboundLocalError.
    Level: Unit.
    """
    user_id = 456
    user_message = "Напомни-ка, как зовут мою жену?"
    placeholder = make_telegram_message(user_id=user_id, chat_id=user_id)
    placeholder.chat.type = "private"
    placeholder.get_bot = MagicMock(return_value=None)

    chat_state = make_chat_state(ltm_enabled=True)

    mock_memories = [{"content": "wife: Anna", "similarity": 0.9}]
    mock_graph_triples = [
        "user HAS_WIFE Anna",
        "[SUPERSEDED] user HAS_WIFE Maria",
    ]

    with (
        patch(
            "app.repos.memory.search_memories_with_graph",
            new_callable=AsyncMock,
            return_value=(mock_memories, mock_graph_triples, {"user HAS_WIFE Anna": "My wife is Anna."}),
        ) as recall,
        patch("app.context.compression.build_l0_facts", new_callable=AsyncMock, return_value=""),
        patch("app.context.compression.build_l1_context", new_callable=AsyncMock, return_value=""),
        patch("app.handlers.ai_chat._store_memory_in_background"),
        patch(
            "app.handlers.chat_logic.format_memories_for_system_prompt",
            return_value="<memories>wife: Anna</memories>",
        ),
    ):
        await _handle_regular_chat(placeholder, user_id, user_message, chat_state)

    mock_boundaries["update_chat"].assert_awaited()
    recall.assert_awaited_once_with(user_id, user_message, "k", limit=5, min_similarity=0.60)
    request = mock_boundaries["delivery"].stream.await_args.args[1]
    assert "<knowledge_graph>" in request.system_instruction
    assert "user HAS_WIFE Anna" in request.system_instruction
    assert "<source_passage>My wife is Anna.</source_passage>" in request.system_instruction
    assert "<temporal_context>" in request.system_instruction
    assert "[SUPERSEDED] user HAS_WIFE Maria" in request.system_instruction

    saved_state = mock_boundaries["update_chat"].call_args_list[-1][0][1]
    assert saved_state.history[-1]["role"] == "model", (
        "Expected model response in history; crash before buttons would leave no model turn"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("owner", "room", "topic"), [(124, -100, 7), (123, -101, 7), (123, -100, 8), (123, 123, None)])
async def test_shared_turn_cannot_be_rerouted_to_a_different_recipient(monkeypatch, owner, room, topic):
    from app.handlers import ai_chat
    from app.repos.chats import SharedTurnState

    original = SharedTurnState([], "synthetic", 0, False, None, audience=(-100, 7), participant_id=123)
    message = SimpleNamespace(
        chat=SimpleNamespace(id=room, type="private" if room > 0 else "supergroup"),
        message_thread_id=topic,
        edit_text=AsyncMock(),
    )
    monkeypatch.setattr(ai_chat, "_retire_placeholder_notice", AsyncMock())
    generation = AsyncMock(side_effect=AssertionError("the mismatched turn must be refused before admission"))
    monkeypatch.setattr(ai_chat, "ensure_chat_generation", generation)
    await ai_chat._handle_regular_chat(message, owner, "ordinary question", original)
    generation.assert_not_awaited()
    message.edit_text.assert_awaited_once()
