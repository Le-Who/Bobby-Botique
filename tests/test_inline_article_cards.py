"""Telegram article contracts for instant inline previews before a result is selected."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.handlers import inline
from app.i18n import t


async def _preview(query_text, lang):
    async def answer(results, *, cache_time, is_personal):
        assert not calls and cache_time == 0 and is_personal is True
        calls.extend(result.to_dict() for result in results)

    calls = []
    query = SimpleNamespace(query=query_text, from_user=SimpleNamespace(id=7, language_code=lang), answer=answer)
    await inline.handle_inline_query(
        SimpleNamespace(inline_query=query), SimpleNamespace(bot=SimpleNamespace(first_name="A<&B", username="fixture"))
    )
    return calls


@pytest.mark.parametrize("lang", ["ru", "en"])
@pytest.mark.parametrize("question", ["", "λ" * 101])
async def test_tarot_offers_immediate_fortune_and_only_unasked_daily_card(monkeypatch, lang, question):
    draw = Mock(return_value=("Future <&>", "Card <&>"))
    monkeypatch.setattr("app.tarot.get_fortune_cookie", draw)
    cards = await _preview(f"таро: {question}", lang)
    ids = [card["id"] for card in cards]
    assert ids == ([] if question else ["tarot_daily"]) + [
        "tarot_yesno",
        "tarot_love",
        "tarot",
        "tarot_celtic",
        "tarot_fortune",
    ]
    for card in cards:
        assert card["type"] == "article"
        assert card["input_message_content"]["parse_mode"] == "HTML"
        if card["id"] != "tarot_fortune":
            assert card["reply_markup"]["inline_keyboard"] == [
                [{"text": t("inline.tarot_btn", lang), "callback_data": "inline_noop"}]
            ]
            if question and card["id"] != "tarot":
                assert card["description"] == question[:80]
        else:
            assert "reply_markup" not in card
            assert "Future &lt;&amp;&gt;" in card["input_message_content"]["message_text"]
    classic = cards[ids.index("tarot")]
    assert classic["title"] == (f"Таро: {question[:40]}" if question else t("inline.tarot_classic_title", lang))
    draw.assert_called_once_with()


@pytest.mark.parametrize(
    ("cached", "question", "result_id"),
    [(None, "ask", "ctx_expired"), ({}, "", "ctx_hint"), ({}, "ask", "ctx_followup")],
)
async def test_followup_help_is_plain_but_a_selected_question_gets_a_placeholder(
    monkeypatch, cached, question, result_id
):
    lookup = AsyncMock(return_value=cached)
    monkeypatch.setattr(inline, "get_inline_context", lookup)
    [card] = await _preview(f"↪️ ABCDEF0000000000 {question}", "en")
    lookup.assert_awaited_once_with("abcdef0000000000")
    assert card["id"] == result_id
    content = card["input_message_content"]
    if result_id == "ctx_followup":
        assert content["parse_mode"] == "HTML"
        assert card["description"] == question
        assert "A&lt;&amp;B" in content["message_text"]
        assert card["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "inline_noop"
    else:
        assert "parse_mode" not in content
        assert content["message_text"] == card["description"]
        assert "reply_markup" not in card


async def test_board_selection_is_bound_to_pending_board_and_preserves_literal_topic():
    [card] = await _preview("board: <A&B>", "en")
    assert card["id"] == "board" and "<A&B>" in card["title"]
    assert "&lt;A&amp;B&gt;" in card["input_message_content"]["message_text"]
    assert card["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "board_link:pending"
