"""A confirmed Telegram answer is not a promise that its private history was committed."""

import logging
from unittest.mock import AsyncMock

import asyncpg
import pytest

from app import state
from app.errors import user_friendly_error
from app.handlers import agent, ai_chat, messages
from app.handlers.retry_requests import current_request
from app.middleware import dedup
from app.providers.stream_types import TextDelta
from app.repos import chat_turns
from app.response_delivery.delivery import TelegramResponseDelivery
from app.runtime_settings import lifecycle
from app.runtime_settings.store import SettingsSnapshot
from tests.integration.contracts.test_first_text_search_state import message
from tests.integration.contracts.test_group_regular_context import Wire, until
from tests.integration.contracts.test_group_regular_context import only_local_transports as only_local_transports
from tests.integration.contracts.test_private_photo_completion import owner_pool as owner_pool
from tests.integration.contracts.test_telegram_settings_reads import make_application
from tests.test_delivery_privacy_lifecycle import ScriptedRouter, completed

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.usefixtures("only_local_transports")]


@pytest.mark.parametrize("fault", ["none", "rollback", "lost-ack", "before-delivery", "unexpected"])
async def test_registered_text_distinguishes_delivery_from_history(
    db_conn, owner_pool, monkeypatch, caplog, single_text_windows, fault
):
    single_text_windows()
    caplog.set_level(logging.INFO, logger="app.observability")
    uid, model = 917205, "gemini-2.5-flash"
    question, answer = "Как играть вдвоём?", "Раздайте карты."
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", uid)
    await db_conn.execute(
        "INSERT INTO chats(user_id,model,token_count,ltm_enabled,search_enabled) VALUES($1,$2,11,false,false)",
        uid,
        model,
    )
    state.purge_user_runtime_state(uid)
    dedup.clear_user_dedup(uid)
    wire, router = Wire(), ScriptedRouter([TextDelta(answer), completed()])
    app = make_application(wire)
    messages.register(app)
    monkeypatch.setattr(
        ai_chat, "_resolve_ai_request", AsyncMock(return_value=({"api_key": "fixture"}, model, "direct"))
    )
    monkeypatch.setattr(
        "app.response_delivery.delivery.get_telegram_response_delivery", lambda: TelegramResponseDelivery(router)
    )
    # Save errors must be distinguished by type, not by these arbitrary contents.
    failure = (
        asyncpg.ConnectionFailureError("fixture-private-detail")
        if fault != "unexpected"
        else ValueError("fixture-private-detail")
    )
    if fault == "before-delivery":
        monkeypatch.setattr(agent, "get_direct_text_input", AsyncMock(side_effect=failure))
    elif fault == "rollback":
        # The native INSERT and usage update are atomic; the synthetic DB rejects the model row.
        await db_conn.execute("ALTER TABLE active_chat_messages ADD CHECK (role <> 'model') NOT VALID")
    elif fault in ("lost-ack", "unexpected"):
        write = chat_turns._write_turn

        async def interrupt_write(*args, **kwargs):
            if fault == "lost-ack":
                receipt, _ = await write(*args, **kwargs)
                assert receipt == "saved"
                assert (
                    await db_conn.fetchval(
                        "SELECT content FROM active_chat_messages WHERE user_id=$1 AND role='model'", uid
                    )
                    == answer
                )
            raise failure

        monkeypatch.setattr(chat_turns, "_write_turn", interrupt_write)

    snapshot = lifecycle._operation_snapshot.set(SettingsSnapshot(67, {}))
    try:
        async with app:
            await app.start()
            try:
                await app.process_update(message(app, uid, raw=question, number=41))
                await until(lambda: any(method == "editMessageText" for method, *_ in wire.ledger))
                await until(lambda: not state.get_active_task(uid))
            finally:
                await app.stop()
        [(address, final)] = wire.out.items()
        bot_message_id = address[1]
        buttons = wire.keyboards[address]
        assert len(router.requests) == int(fault != "before-delivery")
        if fault in ("before-delivery", "unexpected"):
            assert final["text"] == user_friendly_error(failure) and "retry_last" in buttons
        else:
            logical = current_request(uid)
            assert final["text"] == answer and logical.response_ref == (bot_message_id, uid)
            assert logical.source_ref == (41, uid) and logical.callback_data in buttons and "tts_reply" in buttons
            assert (logical.saved_tail_id is not None) == (fault == "none")
        rows = await db_conn.fetch("SELECT role,content FROM active_chat_messages WHERE user_id=$1 ORDER BY id", uid)
        persisted = fault in ("none", "lost-ack")
        assert [tuple(r) for r in rows] == ([("user", question), ("model", answer)] if persisted else [])
        assert await db_conn.fetchval("SELECT token_count FROM chats WHERE user_id=$1", uid) == (
            42 if persisted else 11
        )
        logs = [r for r in caplog.records if getattr(r, "_event_name", None) == "chat.history_save_unconfirmed"]
        unconfirmed = fault in ("lost-ack", "rollback")
        assert len(logs) == int(unconfirmed)
        if unconfirmed:
            [event] = logs
            assert event.getMessage() == "chat.history_save_unconfirmed" and event.exc_info is None
            assert event.error_type == ("CheckViolationError" if fault == "rollback" else "ConnectionFailureError")
            assert all(text not in repr(vars(event)) for text in (question, answer, str(failure)))
        finished = [r.outcome for r in caplog.records if getattr(r, "_event_name", None) == "request.finished"]
        assert finished == ["succeeded" if fault == "none" else "failed"]
    finally:
        lifecycle._operation_snapshot.reset(snapshot)
        state.purge_user_runtime_state(uid)
        dedup.clear_user_dedup(uid)
