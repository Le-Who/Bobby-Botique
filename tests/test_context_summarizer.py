"""Tests for app.context.summarizer — pure chunking and text extraction logic."""

from contextlib import asynccontextmanager
from types import MappingProxyType
from unittest.mock import AsyncMock, patch

import pytest

from app.context.summarizer import (
    SummarizationInputTooLarge,
    _extract_text,
    _run_llm_summarization,
    split_into_chunks,
)
from app.errors import ErrorCode, tag_error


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


class TestExtractText:
    """_extract_text should handle various message dict formats."""

    def test_string_parts(self):
        msg = {"role": "user", "parts": ["Hello", "World"]}
        assert _extract_text(msg) == "Hello World"

    def test_dict_parts_with_text(self):
        msg = {"role": "model", "parts": [{"text": "Response"}]}
        assert _extract_text(msg) == "Response"

    def test_content_field_fallback(self):
        msg = {"role": "user", "content": "Fallback content"}
        assert _extract_text(msg) == "Fallback content"

    def test_content_list_fallback(self):
        msg = {"role": "user", "content": ["part1", "part2"]}
        result = _extract_text(msg)
        assert "part1" in result
        assert "part2" in result

    def test_empty_parts(self):
        msg = {"role": "user", "parts": []}
        result = _extract_text(msg)
        assert result == ""

    def test_mixed_parts(self):
        msg = {"parts": ["text1", {"text": "text2"}, {"image": "data"}]}
        result = _extract_text(msg)
        assert "text1" in result
        assert "text2" in result


class TestSplitIntoChunks:
    """split_into_chunks should split messages into ~CHUNK_SIZE token chunks."""

    @pytest.mark.parametrize("body", ["ab", "Я", "🛶"])
    def test_cost_includes_separators_and_partial_tokens(self, monkeypatch, body):
        monkeypatch.setattr("app.context.summarizer.CHUNK_SIZE", 12)
        chunks = split_into_chunks([{"role": "user", "parts": [body]}] * 6)
        assert "\n".join(chunks) == "\n".join([f"user: {body}"] * 6)
        assert all(_estimated_tokens(chunk) <= 12 for chunk in chunks)

    def test_multibyte_split_keeps_every_character(self, monkeypatch):
        monkeypatch.setattr("app.context.summarizer.CHUNK_SIZE", 4)
        text = "🛶Ж文" * 5
        chunks = split_into_chunks([{"role": "user", "parts": [text]}])
        assert "".join(chunks) == f"user: {text}"
        assert all(_estimated_tokens(chunk) <= 4 for chunk in chunks)

    def test_empty_messages(self):
        assert split_into_chunks([]) == []

    def test_single_short_message(self):
        messages = [{"role": "user", "parts": ["Hello"]}]
        chunks = split_into_chunks(messages)
        assert len(chunks) == 1
        assert "user: Hello" in chunks[0]

    def test_role_labels_preserved(self):
        messages = [
            {"role": "user", "parts": ["Question"]},
            {"role": "model", "parts": ["Answer"]},
        ]
        chunks = split_into_chunks(messages)
        joined = "\n".join(chunks)
        assert "user: Question" in joined
        assert "model: Answer" in joined

    def test_messages_without_text_skipped(self):
        messages = [
            {"role": "user", "parts": ["Hello"]},
            {"role": "model", "parts": []},
        ]
        chunks = split_into_chunks(messages)
        joined = "\n".join(chunks)
        assert "model:" not in joined

    def test_max_chunks_respected(self):
        from app.context.token_budget import MAX_CHUNKS

        messages = [{"role": "user", "parts": ["x" * 5000]} for _ in range(MAX_CHUNKS + 5)]
        chunks = split_into_chunks(messages)
        assert len(chunks) <= MAX_CHUNKS

    def test_large_messages_split_into_multiple_chunks(self):
        from app.context.token_budget import CHUNK_SIZE

        big_msg = "a" * (CHUNK_SIZE * 3)
        messages = [
            {"role": "user", "parts": [big_msg]},
            {"role": "user", "parts": ["short"]},
        ]
        chunks = split_into_chunks(messages)
        assert len(chunks) >= 1
        assert all(CHUNK_SIZE >= _estimated_tokens(chunk) for chunk in chunks)

    def test_refuses_more_bounded_chunks_than_cost_limit(self, monkeypatch):
        import app.context.summarizer as summarizer

        monkeypatch.setattr(summarizer, "CHUNK_SIZE", 5)
        monkeypatch.setattr(summarizer, "MAX_CHUNKS", 2)

        with pytest.raises(SummarizationInputTooLarge):
            summarizer.split_into_chunks([{"role": "user", "parts": ["long-message-" + "x" * 100]}])


async def test_no_eligible_text_keeps_the_bounded_local_summary(monkeypatch):
    provider = AsyncMock()
    monkeypatch.setattr("app.context.summarizer.execute_text_process", provider)
    callback = AsyncMock()
    await _run_llm_summarization(123, 7, [{"role": "user", "parts": [b"attachment"]}], "x" * 90000, callback)
    provider.assert_not_awaited()
    callback.assert_not_awaited()


@pytest.mark.parametrize("invalid", ["", "   ", tag_error(ErrorCode.TIMEOUT, "timeout")])
@pytest.mark.parametrize("steps", [1, 2])
async def test_invalid_refinement_never_replaces_local_summary(monkeypatch, invalid, steps):
    monkeypatch.setattr("app.context.summarizer.CHUNK_SIZE", 4)
    provider = AsyncMock(side_effect=[(invalid, None), ("later", None)])
    monkeypatch.setattr("app.context.summarizer.execute_text_process", provider)
    callback = AsyncMock()
    await _run_llm_summarization(123, 7, [{"role": "user", "parts": ["one"]}] * steps, "prior", callback)
    provider.assert_awaited_once()
    callback.assert_not_awaited()


@pytest.mark.asyncio
async def test_oversized_input_keeps_local_summary_without_external_call(monkeypatch):
    import app.context.summarizer as summarizer

    monkeypatch.setattr(summarizer, "CHUNK_SIZE", 5)
    monkeypatch.setattr(summarizer, "MAX_CHUNKS", 1)
    callback = AsyncMock()

    with patch(
        "app.context.summarizer.execute_text_process",
        new_callable=AsyncMock,
    ) as external_summary:
        await _run_llm_summarization(
            123,
            7,
            [{"role": "user", "parts": ["long-message-" + "x" * 100]}],
            "previous summary",
            callback,
        )

    external_summary.assert_not_awaited()
    callback.assert_not_awaited()


@pytest.mark.asyncio
async def test_stale_summary_lease_never_sends_conversation_to_provider(monkeypatch):
    leases = []

    @asynccontextmanager
    async def denied_lease(user_id, epoch, **kwargs):
        leases.append((user_id, epoch, kwargs))
        yield False

    monkeypatch.setattr("app.repos.memory_consent.private_data_lease", denied_lease)
    provider = AsyncMock(return_value=("should not be generated", None))
    monkeypatch.setattr("app.context.summarizer.execute_text_process", provider)
    callback = AsyncMock()
    await _run_llm_summarization(123, 7, [{"role": "user", "parts": ["private conversation"]}], None, callback)
    assert leases == [(123, 7, {"purpose": "conversation:summary", "require_ltm": False})]
    provider.assert_not_awaited()
    callback.assert_not_awaited()


@pytest.mark.asyncio
async def test_llm_summary_cap_is_utf8_token_aware():
    from app.context.token_budget import SUMMARY_BUDGET
    from app.prompt_registry import estimate_tokens_cyrillic

    callback = AsyncMock()
    oversized = ("Пам'ять 🔮 " * 10_000).strip()

    with (
        patch("app.context.summarizer.split_into_chunks", return_value=["small chunk"]),
        patch(
            "app.context.summarizer.execute_text_process",
            new_callable=AsyncMock,
            return_value=(oversized, None),
        ),
    ):
        await _run_llm_summarization(
            123,
            7,
            [{"role": "user", "parts": ["small"]}],
            None,
            callback,
        )

    delivered = callback.await_args.args[0]
    assert delivered.endswith("...")
    assert estimate_tokens_cyrillic(delivered) <= SUMMARY_BUDGET


def _estimated_tokens(text: str) -> int:
    from app.prompt_registry import estimate_tokens_cyrillic

    return estimate_tokens_cyrillic(text)


@pytest.mark.asyncio
async def test_summary_refine_keeps_literal_template_names_in_conversation_data():
    previous = 'Discussed {max_tokens}, {conversation_chunk} and {refine_instruction}; JSON: {"x": 1}'
    chunk = 'user: Keep literal {previous_summary} and {max_tokens}; JSON: {"value": "{conversation_chunk}"}'
    provider = AsyncMock(return_value=("Updated summary", None))
    callback = AsyncMock()
    with (
        patch("app.context.summarizer.split_into_chunks", return_value=[chunk]),
        patch("app.context.summarizer.execute_text_process", provider),
    ):
        await _run_llm_summarization(123, 7, [], previous, callback)

    sent = provider.await_args.args[2][0]["parts"][0]
    assert previous in sent
    assert chunk in sent
    callback.assert_awaited_once_with("Updated summary")
