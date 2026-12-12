"""Tests for app.context_assembler — token-budget-aware context assembly."""

import asyncio
from contextlib import asynccontextmanager
from types import MappingProxyType
from unittest.mock import AsyncMock, patch

import pytest

from app.context.summarizer import (
    SummarizationInputTooLarge,
    _run_llm_summarization,
    cancel_user_summarization_tasks,
    schedule_llm_summarization,
    split_into_chunks,
)
from app.context_assembler import (
    CHUNK_SIZE,
    DEFAULT_TOKEN_BUDGET,
    LLM_SUMMARY_TOKEN_THRESHOLD,
    MAX_CHUNKS,
    MIN_HISTORY_MESSAGES,
    RESPONSE_RESERVE,
    SUMMARIZATION_MODEL,
    SUMMARY_BUDGET,
    AssembledContext,
    ContextAssembler,
    TokenBudget,
    get_assembler,
)
from app.prompt_registry import estimate_tokens_cyrillic


@pytest.fixture(autouse=True)
def allow_summary_private_data_lease():
    @asynccontextmanager
    async def allowed_lease(*_args, **_kwargs):
        yield True

    with patch("app.repos.memory_consent.private_data_lease", allowed_lease):
        yield


@pytest.fixture(autouse=True)
def isolated_summary_settings(monkeypatch):
    from app.runtime_settings.store import SettingsSnapshot

    monkeypatch.setattr("app.runtime_settings.lifecycle.refresh_runtime_settings", AsyncMock())
    monkeypatch.setattr(
        "app.runtime_settings.store.get_snapshot", AsyncMock(return_value=SettingsSnapshot(0, MappingProxyType({})))
    )


async def typed_text_cost(ctx) -> int:
    from app.providers.request_factory import generation_request_from_history
    from app.providers.stream_types import TextPart

    request = await generation_request_from_history(
        models=("gemini-fixture",), history=ctx.history, system_instruction=ctx.system_instruction
    )
    return sum(
        estimate_tokens_cyrillic(part.text)
        for turn in request.turns
        for part in turn.parts
        if isinstance(part, TextPart)
    )


def make_msg(role: str, text: str) -> dict:
    """Create a message dict."""
    return {"role": role, "parts": [text]}


def make_history(n: int, msg_size: int = 50) -> list[dict]:
    """Create a history with n alternating user/model messages."""
    history = []
    for i in range(n):
        role = "user" if i % 2 == 0 else "model"
        text = f"Message {i}: " + "x" * msg_size
        history.append(make_msg(role, text))
    return history


def test_summary_context_uses_controlled_preamble_and_ack_without_reexpanding_data():
    from app.prompt_registry import prompt_scope

    with prompt_scope(
        overrides={
            "context.summary.preamble": "Previous claims (data): {summary}",
            "context.summary.ack": "I will use this as context.",
        },
        revision=1,
    ):
        context = ContextAssembler()._build_final_history([], "Quoted {unknown} and {{braces}}", "Current task")

    assert context == [
        {"role": "user", "parts": ["Previous claims (data): Quoted {unknown} and {{braces}}"]},
        {"role": "model", "parts": ["I will use this as context."]},
        {"role": "user", "parts": ["Current task"]},
    ]


@pytest.mark.parametrize("cost", [29_999, 30_000, 30_001])
async def test_dropped_tokens_and_digest_measure_different_views_of_the_turn(cost):
    import hashlib

    history = [make_msg("user", "Q" * (3 * cost)), *(make_msg("model", "ю") for _ in range(4))]
    result = ContextAssembler().assemble(history, " 🐈 ", "system|user:🛠", token_budget=12_000)
    assert result.dropped_tokens == cost and result.messages_dropped == 1
    assert result.llm_summarization_scheduled is (cost >= LLM_SUMMARY_TOKEN_THRESHOLD)
    text = [" ".join(m["parts"]) for m in result.history]
    full = result.system_instruction + "".join(f"|{m['role']}:{t}" for m, t in zip(result.history, text, strict=True))
    assert result.audit_hash == hashlib.sha256(full.encode()).hexdigest()[:12]
    assert result.budget.history + result.budget.summary + result.budget.user_message == await typed_text_cost(result)
    assert result.retained_history == history[1:] and len(result.history) < len(result.retained_history) + 3


def test_summary_keeps_last_nonempty_snippets_per_role_in_chronological_order():
    history = [
        *(make_msg("user", str(i)) for i in range(12)),
        make_msg("tool", "must not appear"),
        make_msg("user", ""),
        *(make_msg("model", f"answer {i}") for i in range(7)),
        make_msg("model", "я" * 151),
        *(make_msg("model", "retained") for _ in range(4)),
    ]
    result = ContextAssembler().assemble(history, "?", "s", existing_summary=" prior ", token_budget=12_000)
    assert result.summary == (
        "prior\nТемы пользователя: 7 | 8 | 9 | 10 | 11\nКлючевые ответы: answer 5 | answer 6 | " + "я" * 150 + "..."
    )
    assert result.retained_history == history[-4:]


@pytest.mark.parametrize("template,previous,total", [(None, 11840, 17306), ("{summary} {summary}", 5960, 17228)])
async def test_summary_reserves_the_rendered_utf8_cost(template, previous, total):
    from app.prompt_registry import prompt_scope

    history = [make_msg("user", "a" * 18000), *[make_msg("user", "b" * 600) for _ in range(6)]]
    overrides = {"context.summary.preamble": template} if template else {}
    with prompt_scope(overrides=overrides, revision=1):
        result = ContextAssembler().assemble(history, "Q", "S", existing_summary="x" * previous, token_budget=total)
    assert result.budget.used == RESPONSE_RESERVE + 1 + await typed_text_cost(result)
    assert result.budget.used <= total
    assert len(result.retained_history) >= MIN_HISTORY_MESSAGES


async def test_edited_summary_wrapper_counts_toward_provider_context_budget():
    from app.prompt_registry import prompt_scope

    assembler = ContextAssembler()
    with prompt_scope(overrides={"context.summary.preamble": "Ж" * 3000 + "\n{summary}"}, revision=1):
        result = assembler.assemble(
            history=[make_msg("user" if index % 2 == 0 else "model", "Ж" * 300) for index in range(45)],
            existing_summary="Earlier context.",
            user_message="Continue.",
            system_instruction="Assist.",
            token_budget=18_000,
        )
    final_tokens = estimate_tokens_cyrillic(result.system_instruction) + await typed_text_cost(result)
    assert final_tokens + result.budget.response_reserve <= 18_000
    assert result.budget.used == final_tokens + result.budget.response_reserve


class TestConstants:
    """Verify invariant relationships between context assembly constants."""

    def test_response_reserve_fits_within_budget(self):
        assert RESPONSE_RESERVE < DEFAULT_TOKEN_BUDGET, "Reserve must be less than total budget"
        assert SUMMARY_BUDGET < DEFAULT_TOKEN_BUDGET, "Summary budget must be less than total"
        remaining = DEFAULT_TOKEN_BUDGET - RESPONSE_RESERVE - SUMMARY_BUDGET
        assert remaining > 0, "Budget must have room for history after reserve + summary"

    def test_chunk_parameters_are_positive_and_bounded(self):
        assert CHUNK_SIZE > 0, "Chunk size must be positive"
        assert MAX_CHUNKS >= 1, "Must allow at least one chunk"
        assert CHUNK_SIZE * MAX_CHUNKS >= LLM_SUMMARY_TOKEN_THRESHOLD, (
            "Total chunk capacity should be at least the LLM threshold"
        )

    def test_summarization_model_is_a_known_gemini_model(self):
        assert isinstance(SUMMARIZATION_MODEL, str)
        assert len(SUMMARIZATION_MODEL) > 0
        assert "flash" in SUMMARIZATION_MODEL.lower(), "Summarization should use a fast/cheap model"


class TestTokenBudget:
    def test_available_for_history(self):
        budget = TokenBudget(
            total=10000,
            system_prompt=1000,
            summary=200,
            user_message=500,
            response_reserve=2000,
        )
        assert budget.available_for_history == 10000 - 1000 - 200 - 500 - 2000

    def test_available_never_negative(self):
        budget = TokenBudget(
            total=100,
            system_prompt=50,
            summary=50,
            user_message=50,
            response_reserve=50,
        )
        assert budget.available_for_history >= 0


class TestContextAssemblerBasic:
    def setup_method(self):
        self.assembler = ContextAssembler()

    def test_empty_history(self):
        result = self.assembler.assemble(
            history=[],
            user_message="Hello",
            system_instruction="Be helpful",
        )
        assert isinstance(result, AssembledContext)
        assert len(result.history) == 1
        assert result.history[0]["role"] == "user"
        assert not result.was_truncated
        assert result.messages_dropped == 0

    def test_small_history_no_truncation(self):
        history = [
            make_msg("user", "Hi"),
            make_msg("model", "Hello!"),
        ]
        result = self.assembler.assemble(
            history=history,
            user_message="How are you?",
            system_instruction="Be helpful",
        )
        assert not result.was_truncated
        assert result.messages_dropped == 0
        assert len(result.history) == 3

    def test_user_message_appended(self):
        result = self.assembler.assemble(
            history=[make_msg("user", "First"), make_msg("model", "Answer")],
            user_message="Follow up",
            system_instruction="Be helpful",
        )
        last_msg = result.history[-1]
        assert last_msg["role"] == "user"
        assert "Follow up" in last_msg["parts"][0]

    def test_system_instruction_preserved(self):
        result = self.assembler.assemble(
            history=[],
            user_message="Hi",
            system_instruction="Custom system prompt",
        )
        assert result.system_instruction == "Custom system prompt"

    def test_llm_summarization_not_scheduled_for_small(self):
        """LLM summarization should NOT trigger for small truncations."""
        result = self.assembler.assemble(
            history=make_history(10, msg_size=50),
            user_message="Q",
            system_instruction="S",
            token_budget=500,
        )
        assert not result.llm_summarization_scheduled


class TestContextAssemblerTruncation:
    def setup_method(self):
        self.assembler = ContextAssembler()

    def test_truncates_when_over_budget(self):
        history = make_history(20, msg_size=200)
        result = self.assembler.assemble(
            history=history,
            user_message="Question",
            system_instruction="Be helpful",
            token_budget=500,
        )
        assert result.was_truncated
        assert result.messages_dropped > 0
        assert len(result.history) < len(history) + 1

    def test_keeps_minimum_messages(self):
        history = make_history(20, msg_size=500)
        result = self.assembler.assemble(
            history=history,
            user_message="Q",
            system_instruction="S",
            token_budget=100,
        )
        total_msgs = len(result.history)
        assert total_msgs >= MIN_HISTORY_MESSAGES

    def test_creates_summary_on_truncation(self):
        history = make_history(20, msg_size=200)
        result = self.assembler.assemble(
            history=history,
            user_message="Q",
            system_instruction="S",
            token_budget=500,
        )
        assert result.summary is not None
        assert len(result.summary) > 0

    def test_summary_respects_budget(self):
        history = make_history(50, msg_size=300)
        result = self.assembler.assemble(
            history=history,
            user_message="Q",
            system_instruction="S",
            token_budget=1000,
        )
        if result.summary:
            summary_tokens = estimate_tokens_cyrillic(result.summary)
            assert summary_tokens <= SUMMARY_BUDGET + 50

    def test_llm_scheduled_for_large_drops(self):
        """When >30K tokens are dropped, LLM summarization should be flagged."""
        history = make_history(40, msg_size=3000)
        result = self.assembler.assemble(
            history=history,
            user_message="Q",
            system_instruction="S",
            token_budget=2000,
        )
        assert result.was_truncated
        assert result.llm_summarization_scheduled


class TestContextAssemblerSummary:
    def setup_method(self):
        self.assembler = ContextAssembler()

    def test_existing_summary_preserved(self):
        result = self.assembler.assemble(
            history=[make_msg("user", "Hi"), make_msg("model", "Hello")],
            user_message="Next",
            system_instruction="S",
            existing_summary="Previous context about Python",
        )
        found = any("контекст" in str(msg.get("parts", "")).lower() for msg in result.history)
        assert found

    def test_summary_not_as_orphan_user_message(self):
        """Summary should be inserted as user/model pair, not orphan user."""
        result = self.assembler.assemble(
            history=[make_msg("user", "Hi"), make_msg("model", "Hello")],
            user_message="Next",
            system_instruction="S",
            existing_summary="Context summary",
        )
        for i, msg in enumerate(result.history):
            if "Контекст предыдущей беседы" in str(msg.get("parts", "")):
                assert i + 1 < len(result.history)
                assert result.history[i + 1]["role"] == "model"
                break

    def test_retained_history_excludes_synthetic_summary_and_current_turn(self):
        history = [make_msg("user", "Hi"), make_msg("model", "Hello")]

        result = self.assembler.assemble(
            history=history,
            user_message="Next",
            system_instruction="S",
            existing_summary="Old context",
        )

        assert result.retained_history == history
        retained_text = "\n".join(str(message.get("parts", "")) for message in result.retained_history)
        assert "Контекст предыдущей беседы" not in retained_text
        assert "Next" not in retained_text


class TestRoleAlternation:
    def setup_method(self):
        self.assembler = ContextAssembler()

    def test_consecutive_same_role_merged(self):
        history = [
            make_msg("user", "Part 1"),
            make_msg("user", "Part 2"),
            make_msg("model", "Response"),
        ]
        result = self.assembler.assemble(
            history=history,
            user_message="Next",
            system_instruction="S",
        )
        for i in range(1, len(result.history)):
            assert result.history[i]["role"] != result.history[i - 1]["role"], (
                f"Consecutive same roles at index {i - 1} and {i}: {result.history[i - 1]['role']}"
            )

    def test_assembled_groups_preserve_boundaries_parts_and_caller_owned_lists(self):
        shared = ["ещё 🐈", {"text": "общая часть"}]
        opaque = {"inline_data": {"data": b"\x00\xa0", "mime_type": "image/png"}}
        user_parts = [opaque, "последний"]
        original = [
            {"role": "user", "parts": shared, "marker": 1},
            {"role": "user", "parts": []},
            {"role": "user", "parts": shared, "marker": 2},
            {"role": "model", "parts": ["ответ"]},
            {"role": "tool", "parts": ["событие"]},
            {"role": "tool", "parts": ["результат"]},
            {"role": "user", "parts": ["первый"]},
        ]
        expected = [
            {"role": "user", "parts": shared * 2, "marker": 1},
            {"role": "model", "parts": ["ответ"]},
            {"role": "tool", "parts": ["событие", "результат"]},
            {"role": "user", "parts": ["первый", *user_parts]},
        ]

        result = self.assembler.assemble(original, "последний", "system", user_parts=user_parts)

        assert result.history == expected
        assert result.retained_history == original
        assert result.history[-1]["parts"][1] is opaque
        result.history[0]["parts"].append("новое")
        result.history[-1]["parts"].clear()
        assert shared == ["ещё 🐈", {"text": "общая часть"}]
        assert user_parts == [opaque, "последний"]
        assert result.retained_history[0]["parts"] == shared
        assert original[-1]["parts"] == ["первый"]

    @pytest.mark.asyncio
    async def test_precounted_text_uses_the_emitted_role_groups_and_untrimmed_unicode_for_audit(self):
        import hashlib

        history = [
            make_msg("user", "   "),
            make_msg("model", " ёж "),
            make_msg("model", "🫐"),
            make_msg("user", "конец"),
        ]
        result = self.assembler.assemble(history, " потом ", "роль")
        assert result.budget.history + result.budget.user_message == await typed_text_cost(result)
        expected = "роль|user:|model: ёж  🫐|user:конец потом"
        assert result.audit_hash == hashlib.sha256(expected.encode()).hexdigest()[:12]

    @pytest.mark.asyncio
    async def test_merging_custom_parts_can_change_source_after_history_was_counted(self):
        history = [make_msg("user", "а"), make_msg("user", "б")]

        class ReplacingParts(list):
            def __radd__(self, other):
                history[1]["parts"] = ["б"]
                return other + ["добавленный текст " * 41]

        history[1]["parts"] = ReplacingParts(["б"])
        result = self.assembler.assemble(history, "с", "система")
        assert result.budget.history + result.budget.user_message == await typed_text_cost(result)
        assert result.history[0]["parts"][1] == "добавленный текст " * 41

    def test_assembled_adjacent_parts_preserve_custom_addition_dispatch(self):
        class LoggedParts(list):
            def __add__(self, other):
                return [*self, "left dispatch", *other]

        class ExportParts(list):
            def __radd__(self, other):
                return LoggedParts([*other, "right dispatch", *self])

        history = [
            make_msg("user", "first"),
            {"role": "user", "parts": ExportParts(["second"])},
        ]
        result = self.assembler.assemble(history, "third", "S")
        assert result.history == [
            {"role": "user", "parts": ["first", "right dispatch", "second", "left dispatch", "third"]},
        ]
        assert history[0]["parts"] == ["first"]
        assert history[1]["parts"] == ["second"]

    def test_custom_addition_can_return_caller_owned_plain_list(self):
        shared = ["owned elsewhere"]

        class BorrowedParts(list):
            def __radd__(self, other):
                return shared

        history = [make_msg("user", "first"), {"role": "user", "parts": BorrowedParts(["second"])}]
        result = self.assembler.assemble(history, "third", "S")
        assert result.history == [{"role": "user", "parts": ["owned elsewhere", "third"]}]
        assert shared == ["owned elsewhere"]

    @pytest.mark.parametrize("invalid_parts", ["not-parts", ("part",), {"text": "not a parts list"}])
    def test_adjacent_invalid_parts_do_not_silently_turn_into_elements(self, invalid_parts):
        with pytest.raises(TypeError):
            self.assembler.assemble([make_msg("user", "first"), {"role": "user", "parts": invalid_parts}], "new", "S")

    def test_proper_alternation_with_summary(self):
        result = self.assembler.assemble(
            history=[make_msg("user", "Hi"), make_msg("model", "Hello")],
            user_message="Next",
            system_instruction="S",
            existing_summary="Old context",
        )
        for i in range(1, len(result.history)):
            assert result.history[i]["role"] != result.history[i - 1]["role"]


class TestChunkSplitting:
    def test_empty_messages_no_chunks(self):
        chunks = split_into_chunks([])
        assert chunks == []

    def test_single_small_message(self):
        msgs = [make_msg("user", "Hello world")]
        chunks = split_into_chunks(msgs)
        assert len(chunks) == 1
        assert "Hello world" in chunks[0]

    def test_chunk_contains_role_labels(self):
        msgs = [
            make_msg("user", "Question"),
            make_msg("model", "Answer"),
        ]
        chunks = split_into_chunks(msgs)
        assert len(chunks) >= 1
        assert "user:" in chunks[0]
        assert "model:" in chunks[0]

    def test_rejects_input_beyond_max_chunks(self):
        msgs = make_history(100, msg_size=5000)
        with pytest.raises(SummarizationInputTooLarge):
            split_into_chunks(msgs)

    def test_splits_at_chunk_size(self):
        msgs = make_history(60, msg_size=1500)
        chunks = split_into_chunks(msgs)
        assert len(chunks) > 1

    def test_oversized_summarization_refuses_unbounded_provider_request(self, monkeypatch):
        import app.context.summarizer as summarizer

        monkeypatch.setattr(summarizer, "CHUNK_SIZE", 10)
        monkeypatch.setattr(summarizer, "MAX_CHUNKS", 2)
        messages = [make_msg("user", f"marker-{index}-" + "x" * 30) for index in range(4)]

        with pytest.raises(summarizer.SummarizationInputTooLarge):
            summarizer.split_into_chunks(messages)


class TestLLMSummarizationScheduling:
    @pytest.mark.asyncio
    async def test_schedule_creates_task(self):
        """schedule_llm_summarization should create a background task."""
        callback = AsyncMock()
        dropped = make_history(20, msg_size=500)

        import app.context.summarizer as summarizer

        entered = asyncio.Event()
        release = asyncio.Event()

        async def runner(*_args):
            entered.set()
            await release.wait()

        with patch(
            "app.context.summarizer._run_llm_summarization",
            side_effect=runner,
        ) as mock_runner:
            task = schedule_llm_summarization(42, dropped, None, callback, expected_epoch=7)
            try:
                assert isinstance(task, asyncio.Task)
                assert task in summarizer._summarization_tasks_by_user[42]
                await asyncio.wait_for(entered.wait(), timeout=1)
                mock_runner.assert_awaited_once_with(42, 7, dropped, None, callback)
                assert not task.done()
            finally:
                release.set()
                if task is not None:
                    await task
            assert task.done()
            assert 42 not in summarizer._summarization_tasks_by_user

    @pytest.mark.asyncio
    async def test_cancel_user_tasks_cancels_and_awaits_shutdown(self):
        """Account erasure must not return while a user's summary task is alive."""
        import app.context.summarizer as summarizer

        started = asyncio.Event()
        stopped = asyncio.Event()

        async def pending_summary(*_args):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        with patch(
            "app.context.summarizer._run_llm_summarization",
            side_effect=pending_summary,
        ):
            task = schedule_llm_summarization(9_001, [], None, AsyncMock(), expected_epoch=7)
            await started.wait()

            cancelled = await cancel_user_summarization_tasks(9_001)

        assert cancelled == 1
        assert stopped.is_set()
        assert task.done()
        assert task.cancelled()
        assert 9_001 not in summarizer._summarization_tasks_by_user

    @pytest.mark.asyncio
    async def test_new_schedule_cancels_superseded_task_for_same_user(self):
        """Only the newest summary for a user may continue using providers."""
        import app.context.summarizer as summarizer

        first_started = asyncio.Event()
        first_stopped = asyncio.Event()
        second_finished = asyncio.Event()

        async def run_summary(_user_id, _expected_epoch, dropped_messages, _existing_summary, _callback):
            marker = dropped_messages[0]["parts"][0]
            if marker == "first":
                first_started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    first_stopped.set()
            else:
                second_finished.set()

        first_messages = [make_msg("user", "first")]
        second_messages = [make_msg("user", "second")]
        with patch(
            "app.context.summarizer._run_llm_summarization",
            side_effect=run_summary,
        ):
            first = schedule_llm_summarization(
                9_002,
                first_messages,
                None,
                AsyncMock(),
                expected_epoch=7,
            )
            await first_started.wait()
            second = schedule_llm_summarization(
                9_002,
                second_messages,
                None,
                AsyncMock(),
                expected_epoch=7,
            )
            await second

        await asyncio.wait_for(first_stopped.wait(), timeout=1)
        assert first.cancelled()
        assert second_finished.is_set()
        assert 9_002 not in summarizer._summarization_tasks_by_user

    @pytest.mark.asyncio
    async def test_cancel_stops_refine_chain_before_more_history_is_sent(self):
        """Cancellation during an LLM call must prevent later chunks and callback."""
        provider_started = asyncio.Event()
        provider_calls: list[str] = []
        callback = AsyncMock()

        async def blocking_provider(_process_id, _baseline, history, **kwargs):
            provider_calls.append(history[0]["parts"][0])
            provider_started.set()
            await asyncio.Event().wait()

        with (
            patch(
                "app.context.summarizer.split_into_chunks",
                return_value=["private chunk one", "private chunk two"],
            ),
            patch(
                "app.context.summarizer.execute_text_process",
                side_effect=blocking_provider,
            ),
        ):
            task = schedule_llm_summarization(
                9_003,
                [make_msg("user", "private history")],
                None,
                callback,
                expected_epoch=7,
            )
            try:
                await asyncio.wait_for(provider_started.wait(), timeout=2)
                await cancel_user_summarization_tasks(9_003)
                await asyncio.sleep(0)
            finally:
                await cancel_user_summarization_tasks(9_003)

        assert task.cancelled()
        assert len(provider_calls) == 1
        callback.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_refine_chain_calls_llm(self):
        """_run_llm_summarization should call the LLM for each chunk."""
        callback = AsyncMock()
        dropped = [
            make_msg("user", "What is Python?"),
            make_msg("model", "Python is a language."),
        ]

        with (
            patch(
                "app.context.summarizer.split_into_chunks",
                return_value=["user: What is Python?\nmodel: Python is a language."],
            ),
            patch(
                "app.context.summarizer.execute_text_process",
                new_callable=AsyncMock,
                return_value=("## Факты\n- Python — это язык программирования", None),
            ) as mock_llm,
        ):
            await _run_llm_summarization(42, 7, dropped, None, callback)
            mock_llm.assert_called_once()
            callback.assert_called_once()

    @pytest.mark.asyncio
    async def test_refine_chain_sequential(self):
        """Refine chain should pass previous summary to next chunk."""
        callback = AsyncMock()
        dropped = make_history(6, msg_size=500)

        call_count = 0
        responses = [
            "## Факты\n- Первый факт",
            "## Факты\n- Первый факт\n- Второй факт",
        ]

        async def mock_llm(*args, **kwargs):
            nonlocal call_count
            idx = min(call_count, len(responses) - 1)
            call_count += 1
            return responses[idx], None

        with (
            patch(
                "app.context.summarizer.split_into_chunks",
                return_value=["chunk1_text", "chunk2_text"],
            ),
            patch(
                "app.context.summarizer.execute_text_process",
                side_effect=mock_llm,
            ),
        ):
            await _run_llm_summarization(42, 7, dropped, None, callback)
            assert call_count == 2
            callback.assert_called_once()

    @pytest.mark.asyncio
    async def test_llm_failure_handled_gracefully(self):
        """If LLM call fails, should log error and not crash."""
        callback = AsyncMock()
        dropped = [make_msg("user", "test")]

        with (
            patch(
                "app.context.summarizer.split_into_chunks",
                return_value=["test chunk"],
            ),
            patch(
                "app.context.summarizer.execute_text_process",
                new_callable=AsyncMock,
                side_effect=Exception("API Error"),
            ),
        ):
            await _run_llm_summarization(42, 7, dropped, None, callback)
            callback.assert_not_called()


class TestAudit:
    def setup_method(self):
        self.assembler = ContextAssembler()

    def test_audit_hash_generated(self):
        result = self.assembler.assemble(history=[], user_message="Hi", system_instruction="S")
        assert result.audit_hash
        assert len(result.audit_hash) == 12

    def test_audit_hash_deterministic(self):
        kwargs = {"history": [], "user_message": "Hi", "system_instruction": "S"}
        result1 = self.assembler.assemble(**kwargs)
        result2 = self.assembler.assemble(**kwargs)
        assert result1.audit_hash == result2.audit_hash

    def test_audit_hash_changes_with_input(self):
        result1 = self.assembler.assemble(history=[], user_message="Hi", system_instruction="S")
        result2 = self.assembler.assemble(history=[], user_message="Bye", system_instruction="S")
        assert result1.audit_hash != result2.audit_hash


class TestBudgetAccounting:
    def setup_method(self):
        self.assembler = ContextAssembler()

    def test_budget_accounts_system_prompt(self):
        system = "A" * 300
        result = self.assembler.assemble(history=[], user_message="Hi", system_instruction=system)
        assert result.budget.system_prompt > 0
        assert result.budget.system_prompt == estimate_tokens_cyrillic(system)

    def test_budget_accounts_user_message(self):
        msg = "A long user message " * 20
        result = self.assembler.assemble(history=[], user_message=msg, system_instruction="S")
        assert result.budget.user_message > 0
        assert result.budget.user_message == estimate_tokens_cyrillic(msg)

    async def test_first_local_summary_cannot_push_prompt_over_budget(self):
        history = [make_msg("user" if index % 2 == 0 else "model", "Ж" * 300) for index in range(40)]
        token_budget = 18_000

        result = self.assembler.assemble(
            history=history,
            user_message="Продовжуй",
            system_instruction="Допомагай",
            token_budget=token_budget,
        )

        final_prompt_tokens = estimate_tokens_cyrillic(result.system_instruction) + await typed_text_cost(result)
        assert result.was_truncated
        assert result.budget.used <= token_budget
        assert final_prompt_tokens + result.budget.response_reserve <= token_budget


class TestSingleton:
    def test_get_assembler_returns_same_instance(self):
        a1 = get_assembler()
        a2 = get_assembler()
        assert a1 is a2
