"""Conversation-level guarantees for a bounded local summary, without a provider or database."""

import pytest

from app.context.assembler import ContextAssembler
from app.context.token_budget import SUMMARY_BUDGET
from app.prompt_registry import estimate_tokens_cyrillic


def msg(role, *parts):
    return {"role": role, "parts": list(parts)}


def assemble(dropped, old, *, budget=12_000):
    keep = [msg("user", f"keep {n}") for n in range(4)]
    return ContextAssembler().assemble(
        dropped + keep, "new question", "system", existing_summary=old, token_budget=budget
    )


def test_full_summary_retains_opening_recent_prior_and_all_new_textual_snippets_in_role_order():
    head = "Встреча в четверг. 初期の約束. "
    tail = "🗓 Previous open question: на каком вокзале?"
    middle = "z" * (SUMMARY_BUDGET * 3 - len((head + "\n" + tail).encode()))
    prior = head + middle + "\n" + tail
    dropped = [
        msg("user", {"text": "决定 🚲"}),
        msg("model", "Новый ответ"),
        msg("user", {"inline_data": {"data": "NEVER COPY MEDIA BYTES"}}, {"text": "Камера 2"}),
        msg("model", "[Фото]"),
        msg("user", {"file_data": {"file_uri": "DO NOT COPY FILE URI"}}),
        msg("unknown", "not a dialogue role"),
        msg("model", "🎥 [Видео]"),
    ]
    result = assemble(dropped, prior)
    summary = result.summary
    assert result.dropped_messages == dropped and result.messages_dropped == len(dropped)
    assert result.retained_history == [msg("user", f"keep {n}") for n in range(4)]
    assert summary.startswith(head) and tail in summary
    assert "…" in summary and "\ufffd" not in summary and estimate_tokens_cyrillic(summary) <= SUMMARY_BUDGET
    snippets = [tail, "Темы пользователя: 决定 🚲 | Камера 2", "Ключевые ответы: Новый ответ | [Фото] | 🎥 [Видео]"]
    assert all(x in summary for x in snippets)
    assert [summary.index(x) for x in snippets] == sorted(summary.index(x) for x in snippets)
    assert "NEVER COPY" not in summary and "DO NOT COPY" not in summary and "not a dialogue role" not in summary
    assert summary in result.history[0]["parts"][0]
    assert result.history[-1]["parts"][-1] == "new question"


def test_no_text_or_room_pressure_means_no_new_omission_and_no_fabricated_media():
    drops = [msg("user", {"inline_data": {"mime_type": "image/png", "data": "private_fixture"}})]
    prior = "A\nСтарая строка\n春"
    assert assemble(drops, prior).summary == prior
    assert assemble(drops, None).summary is None
    actual = assemble([msg("model", "ответ"), *drops, msg("user", "two"), msg("user", "three")], prior)
    assert actual.summary == prior + "\nТемы пользователя: two | three\nКлючевые ответы: ответ"
    assert actual.summary in actual.history[0]["parts"][0]


@pytest.mark.parametrize("budget,answer_width", [(18_000, 45), (128_000, 600)])
def test_recent_turns_are_still_recorded_after_many_small_compactions(budget, answer_width):
    assembler = ContextAssembler()
    history, summary, full_cycles = [], None, 0
    for i in range(110):
        question = f"Q{i:04} Место встречи " + "слова " * 24
        answer = f"A{i:04} Новый ответ " + "пример " * answer_width
        result = assembler.assemble(history, question, "system", existing_summary=summary, token_budget=budget)
        assert not result.llm_summarization_scheduled
        if result.messages_dropped and i >= 75:
            assert result.summary is not None
            for role in ("user", "model"):
                eligible = [m["parts"][0][:5] for m in result.dropped_messages if m["role"] == role]
                if eligible:
                    assert eligible[-1] in result.summary
            full_cycles += 1
        if result.summary:
            assert estimate_tokens_cyrillic(result.summary) <= SUMMARY_BUDGET
        assert result.retained_history == history[result.messages_dropped :]
        history = result.retained_history + [msg("user", question), msg("model", answer)]
        summary = result.summary
    assert full_cycles >= 20


@pytest.mark.parametrize("char", ["a", "ю", "界", "🪽"])
def test_maximal_mixed_role_payloads_stay_complete_under_the_estimator(char):
    older = "Anchor\n" + char * (SUMMARY_BUDGET * 3 // len(char.encode())) + "\nEnd"
    users = [f"U{i}" + char * 180 for i in range(7)]
    models = [f"M{i}" + char * 180 for i in range(5)]
    result = assemble([*(msg("user", v) for v in users), *(msg("model", v) for v in models)], older)
    summary = result.summary
    assert estimate_tokens_cyrillic(summary) <= SUMMARY_BUDGET
    assert "Темы пользователя: " + " | ".join(v[:150] + "..." for v in users[-5:]) in summary
    assert "Ключевые ответы: " + " | ".join(v[:150] + "..." for v in models[-3:]) in summary
    assert "U0" not in summary and "M0" not in summary


@pytest.mark.parametrize("old", [None, "Прежнее " * 50])
def test_even_a_future_smaller_cap_never_overflows(monkeypatch, old):
    from app.context import assembler as module

    monkeypatch.setattr(module, "SUMMARY_BUDGET", 16)
    result = assemble([msg("user", "Новое " * 40)], old)
    assert estimate_tokens_cyrillic(result.summary) <= 16


@pytest.mark.parametrize("prior", ["Небольшая память", "x" * (3 * SUMMARY_BUDGET)])
@pytest.mark.parametrize("envelope", ["parts", "content"])
def test_local_and_background_summaries_use_only_deliberate_text_parts(prior, envelope):
    from app.context.summarizer import split_into_chunks

    sensitive_marker = "DO_NOT_SERIALIZE_OPAQUE_FIXTURE"
    history = [
        {"role": "user", envelope: [{"inline_data": {"data": sensitive_marker}}, {"text": "雪の記録"}]},
        {
            "role": "model",
            envelope: [{"file_data": {"file_uri": sensitive_marker}}, {"type": "text", "text": "Свежий ответ"}],
        },
        {"role": "user", envelope: [{"type": "unknown-attachment", "text": sensitive_marker}]},
        {"role": "model", envelope: [{"type": "image_url", "text": sensitive_marker}]},
        {"role": "user", envelope: [{"text": {"not_text": sensitive_marker}}]},
        {"role": "user", envelope: [{"function_call": {"name": sensitive_marker}}]},
    ]
    result = assemble(history, prior)
    assert result.dropped_messages == history and result.summary is not None
    assert "雪の記録" in result.summary and "Свежий ответ" in result.summary
    assert sensitive_marker not in result.summary and sensitive_marker not in str(result.history)
    assert split_into_chunks(history) == ["user: 雪の記録\nmodel: Свежий ответ"]


def test_unknown_legacy_content_never_becomes_summary_text_or_displaces_recent_notes():
    from app.context.summarizer import split_into_chunks

    blank = msg("user", " " * 180)
    history = [msg("user", "Реальная деталь"), *([blank] * 6), msg("model", " " * 250 + "полезно")]
    history += [{"role": "user", "content": obj} for obj in (None, 19, {"opaque": "DO_NOT_COPY"}, b"DO_NOT_COPY")]
    result = assemble(history, "base")
    assert result.summary == "base\nТемы пользователя: Реальная деталь\nКлючевые ответы: полезно"
    assert split_into_chunks([{"role": "model", "content": {"text": "single safe text"}}]) == [
        "model: single safe text"
    ]
    assert split_into_chunks([blank, *history[-4:]]) == []


def test_nontext_legacy_attachment_is_neither_a_fake_token_cost_nor_an_llm_summary_trigger():
    from app.context.summarizer import split_into_chunks

    media = {"role": "user", "content": [{"file_data": {"file_uri": "opaque-fixture-" * 8_000}}]}
    canonical = {"role": "user", "parts": [{"file_data": {"file_uri": "opaque-fixture-" * 8_000}}]}
    assert split_into_chunks([media]) == split_into_chunks([canonical]) == []
    for m in (media, canonical):
        result = assemble([m, msg("user", "real small text")], "base")
        assert result.dropped_tokens < 30 and not result.llm_summarization_scheduled
        assert result.summary == "base\nТемы пользователя: real small text"
