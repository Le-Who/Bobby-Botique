"""Tests for app.handlers.cb_branches — conversation branching callbacks."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telegram import Message


def _make_update(user_id: int = 42):
    """Build a mock Update with callback_query for branch tests."""
    update = MagicMock()
    update.effective_user.id = user_id
    query = MagicMock()
    query.from_user = update.effective_user
    query.answer = AsyncMock()
    query.message = MagicMock(spec=Message)
    query.message.reply_text = AsyncMock()
    update.callback_query = query
    return update, query


class TestBranchCreateCallback:
    @pytest.mark.asyncio
    async def test_creates_branch_and_sets_id(self):
        from app.handlers.cb_branches import branch_create_callback

        update, query = _make_update()
        with patch(
            "app.handlers.cb_branches.fork_current_chat", new_callable=AsyncMock, return_value="created"
        ) as fork:
            await branch_create_callback(update, MagicMock())

        fork.assert_awaited_once_with(42)
        query.message.reply_text.assert_awaited_once()
        assert "Ветка создана" in query.message.reply_text.call_args.args[0]
        assert (
            query.message.reply_text.call_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
            == "branch_return"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("receipt", "text"),
        [
            ("already", "уже в ветке"),
            ("missing", "не найден"),
            ("changed", "сохранить"),
            ("unconfirmed", "Не удалось подтвердить"),
        ],
    )
    async def test_refused_or_unknown_fork_does_not_claim_success(self, receipt, text):
        from app.handlers.cb_branches import branch_create_callback

        update, query = _make_update()
        with (
            patch("app.handlers.cb_branches.fork_current_chat", new_callable=AsyncMock, return_value=receipt) as fork,
            patch("app.state.clear_retry_request") as clear,
        ):
            await branch_create_callback(update, MagicMock())

        fork.assert_awaited_once_with(42)
        assert text in query.answer.await_args.args[0]
        assert query.answer.await_args.kwargs == {"show_alert": True}
        query.message.reply_text.assert_not_awaited()
        clear.assert_not_called()


class TestBranchReturnCallback:
    @pytest.mark.asyncio
    async def test_restores_original_history(self):
        from app.handlers.cb_branches import branch_return_callback

        update, query = _make_update()
        with (
            patch(
                "app.handlers.cb_branches.return_to_main", new_callable=AsyncMock, return_value="restored"
            ) as restore,
            patch("app.state.clear_retry_request") as clear,
        ):
            await branch_return_callback(update, MagicMock())

        restore.assert_awaited_once_with(42)
        clear.assert_called_once_with(42)
        assert "Вернулись" in query.message.reply_text.await_args.args[0]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("receipt", "text"),
        [
            ("main", "уже в основной"),
            ("missing", "не найден"),
            ("changed", "Не удалось восстановить"),
            ("invalid", "Не удалось восстановить"),
            ("unconfirmed", "Не удалось подтвердить возврат"),
        ],
    )
    async def test_rejected_or_uncertain_return_preserves_retry_and_never_claims_success(self, receipt, text):
        from app.handlers.cb_branches import branch_return_callback

        update, query = _make_update()
        with (
            patch("app.handlers.cb_branches.return_to_main", new_callable=AsyncMock, return_value=receipt) as restore,
            patch("app.state.clear_retry_request") as clear,
        ):
            await branch_return_callback(update, MagicMock())

        restore.assert_awaited_once_with(42)
        clear.assert_not_called()
        assert text in query.answer.await_args.args[0]
        assert query.answer.await_args.kwargs == {"show_alert": True}
        query.message.reply_text.assert_not_awaited()


class TestExports:
    def test_all_exports(self):
        from app.handlers.cb_branches import __all__

        assert "branch_create_callback" in __all__
        assert "branch_return_callback" in __all__
