"""The duplicate-upload and list choices select the same document with different controls."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import InlineKeyboardMarkup

from app import state
from app.handlers import cb_documents


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["select", "use_existing"])
async def test_document_selection_preserves_origin_and_metadata(monkeypatch, action):
    uid, did = 992833, 7
    current = state.UserState(uid)
    current._loaded_from_db = True
    monkeypatch.setattr(state, "get_user_state", lambda _: current)
    monkeypatch.setattr(state, "_schedule_persist", lambda _: None)
    document = {"id": did, "filename": "Карты & даты.pdf", "pages": 3, "created_at": "2026-02-19T09:15:00"}
    read = AsyncMock(return_value=document)
    monkeypatch.setattr(cb_documents, "get_document_by_id", read)
    query = SimpleNamespace(
        data=f"doc:{action}:{did}", from_user=SimpleNamespace(id=uid), answer=AsyncMock(), edit_message_text=AsyncMock()
    )
    await cb_documents.document_callback(SimpleNamespace(callback_query=query), SimpleNamespace(user_data={}))
    read.assert_awaited_once_with(did, uid)
    assert current.document_mode and current.selected_document_id == did
    (text,), options = query.edit_message_text.await_args
    heading = "Выбран документ" if action == "select" else "Используется существующий документ"
    assert text.startswith(f"✅ <b>{heading}</b>\n\n📄 <b>Карты &amp; даты.pdf</b>")
    assert "📊 Страниц: 3\n📅 Загружен: 2026-02-19" in text
    assert options["parse_mode"] == "HTML"
    assert [row[0].callback_data for row in options["reply_markup"].inline_keyboard] == (
        ["doc:select_document", "doc:cancel"] if action == "select" else ["doc:cancel"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("deleted", [False, True])
async def test_picker_after_delete_keeps_its_action_and_all_row_pairs(monkeypatch, deleted):
    uid = 992834
    current = state.UserState(uid)
    current._loaded_from_db = True
    monkeypatch.setattr(state, "get_user_state", lambda _: current)
    monkeypatch.setattr(state, "_schedule_persist", lambda _: None)
    docs = [{"id": i, "filename": str(i) + "ё" * 35} for i in range(12, 0, -1)]
    monkeypatch.setattr(cb_documents, "get_user_documents", AsyncMock(return_value=docs))
    monkeypatch.setattr(cb_documents, "get_document_by_id", AsyncMock(return_value={"filename": "removed.pdf"}))
    monkeypatch.setattr(cb_documents, "delete_user_document", AsyncMock(return_value=True))
    query = SimpleNamespace(
        data="doc:delete_document:13" if deleted else "doc:select_document",
        from_user=SimpleNamespace(id=uid),
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    await cb_documents.document_callback(SimpleNamespace(callback_query=query), SimpleNamespace(user_data={}))
    (text,), options = query.edit_message_text.await_args
    tag = "i" if deleted else "b"
    assert f"<{tag}>Выберите документ для работы:</{tag}>" in text
    markup = options["reply_markup"]
    assert options["parse_mode"] == "HTML" and isinstance(markup, InlineKeyboardMarkup)
    *rows, tail = markup.inline_keyboard
    assert [(row[0].text, row[0].callback_data, row[1].callback_data) for row in rows] == [
        (f"📄 {doc['filename'][:30]}...", f"doc:select:{doc['id']}", f"doc:delete_document:{doc['id']}")
        for doc in docs[:10]
    ]
    assert [(button.text, button.callback_data) for button in tail] == (
        [("❌ Отмена", "doc:cancel")] if deleted else [("↩️ Назад", "doc:list")]
    )
