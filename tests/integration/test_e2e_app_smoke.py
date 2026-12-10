import pytest

pytestmark = pytest.mark.integration
"""Tests integration between Agent processor and the Application Stack."""

import contextlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import telegram

from app.database import db_manager
from app.handlers.agent import process_long_request
from app.response_delivery.outcomes import CompleteDelivery
from app.response_delivery.renderer import (
    DeliveryKind,
    DeliveryReceipt,
    TelegramMessageRef,
)

pytestmark = pytest.mark.integration


@pytest.fixture
def mock_db_manager(db_conn):
    """Patches db_manager to yield the test transactional connection (Integration boundary)."""

    @contextlib.asynccontextmanager
    async def mock_acquire():
        yield db_conn

    with (
        patch.object(db_manager, "pool", create=True) as mock_pool,
        patch.object(db_manager, "_is_pool_closed", return_value=False),
    ):
        mock_pool.acquire = mock_acquire
        mock_pool.close = AsyncMock()
        yield mock_pool


@pytest.fixture
def mock_external_network():
    """Mock external APIs (AI HTTP boundaries) to prevent real billing/network calls."""
    with (
        patch("app.handlers.ai_chat._resolve_ai_request", new_callable=AsyncMock) as mock_resolve,
        patch("app.response_delivery.delivery.get_telegram_response_delivery") as get_delivery,
    ):
        mock_resolve.return_value = (
            {"api_key": "mock_key", "key_hash": "h"},
            "gemini-2.5-flash",
            "direct",
        )
        delivery = MagicMock()
        delivery.stream = AsyncMock(
            return_value=CompleteDelivery(
                content_text="Integration answer from bot",
                displayed_text="Integration answer from bot",
                completion=None,
                voice_requested=False,
                receipt=DeliveryReceipt(
                    kind=DeliveryKind.MESSAGE,
                    message_ids=(123,),
                    final_message=TelegramMessageRef(chat_id=9100100, message_id=123),
                ),
            )
        )
        get_delivery.return_value = delivery

        yield {
            "resolve": mock_resolve,
            "delivery": delivery,
        }


@pytest.mark.asyncio
async def test_integration_full_message_flow(db_conn, mock_db_manager, mock_external_network):
    """
    Risk Covered: Disconnects between Telegram Dispatcher, Agent logic, and Database.
    Level: Integration.
    Tests the process_long_request flow using real DB queries but mocked external AI networks.
    """
    user_id = 9100100
    chat_id = 9100100
    user_text = "Привет, бот!"

    await db_conn.execute("INSERT INTO users (user_id) VALUES ($1) ON CONFLICT DO NOTHING", user_id)

    mock_update = MagicMock(spec=telegram.Update)
    mock_message = MagicMock(spec=telegram.Message)
    mock_user = MagicMock(spec=telegram.User)
    mock_chat = MagicMock(spec=telegram.Chat)

    mock_chat.id = chat_id
    mock_chat.type = "private"
    mock_user.id = user_id
    mock_user.username = "test_int_user"

    mock_message.chat = mock_chat
    mock_message.from_user = mock_user
    mock_message.text = user_text

    mock_message.photo = ()
    mock_message.document = None
    mock_message.voice = None
    mock_message.video = None

    mock_thinking_msg = MagicMock()
    mock_thinking_msg.edit_text = AsyncMock()
    mock_thinking_msg.id = mock_thinking_msg.message_id = 123
    mock_thinking_msg.chat = mock_chat
    mock_thinking_msg.chat_id = mock_chat.id
    mock_message.reply_text = AsyncMock(return_value=mock_thinking_msg)

    mock_update.message = mock_message
    mock_update.effective_user = mock_user
    mock_update.effective_message = mock_message

    mock_context = MagicMock()
    mock_context.user_data = {}
    mock_context.bot = MagicMock()
    mock_context.bot.send_message = AsyncMock(return_value=mock_thinking_msg)

    from app.state import ensure_state_loaded

    await ensure_state_loaded(user_id)

    with (
        patch("app.utils.background_tasks.submit_task"),
        patch("app.utils.background_tasks.submit_retryable"),
    ):
        await process_long_request(mock_thinking_msg, mock_update, mock_context)

    rows = await db_conn.fetch(
        "SELECT role, content FROM active_chat_messages WHERE user_id = $1 ORDER BY id ASC",
        user_id,
    )
    assert rows, "Integration: Messages should be stored in active_chat_messages"

    contents = [row["content"] for row in rows]

    assert any("Привет, бот!" in c for c in contents), f"User msg not persisted: {contents}"
    assert any("Integration answer from bot" in c for c in contents), f"AI msg not persisted: {contents}"
