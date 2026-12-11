"""A registered ordinary owner photo goes through actual PTB, the image pipeline and local PostgreSQL."""

import asyncio
import json
from io import BytesIO
from uuid import uuid4

import asyncpg
import pytest
from PIL import Image
from telegram import Update
from telegram.ext import Application

from app import state
from app.database import db_manager
from app.errors import DatabaseConnectionError
from app.handlers import ai_photo, callbacks, messages
from app.providers.stream_types import (
    ErrorCode,
    FailurePhase,
    FinishReason,
    GroundingReport,
    KeyDisposition,
    ProviderKind,
    RetryDisposition,
    RouteUsed,
    StreamCompleted,
    StreamFailed,
    TextDelta,
    TokenUsage,
)
from app.repos import chats
from app.repos.chat_turns import append_photo_turn, save_chat_turn
from app.response_delivery.delivery import TelegramResponseDelivery
from app.runtime_settings import lifecycle
from app.runtime_settings.store import SettingsSnapshot
from tests.integration.contracts.test_group_regular_context import until
from tests.integration.contracts.test_ordinary_turn_persistence import Wire

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
UID = 917214
PROMPT = "Опиши изображение"
ANSWER = "Зелёный квадрат на фотографии."


class PhotoWire(Wire):
    def __init__(self):
        super().__init__()
        image = BytesIO()
        Image.new("RGB", (8, 8), "green").save(image, "PNG")
        self.png = image.getvalue()
        self.description_choice = None

    async def do_request(self, url, method, request_data=None, *args, **kwargs):
        if url.endswith("/getFile"):
            self.actions.append(("getFile", ""))
            return 200, json.dumps(
                {
                    "ok": True,
                    "result": {
                        "file_path": "photos/fixture.png",
                        "file_id": "image-fixture",
                        "file_unique_id": "photo-fixture",
                        "file_size": len(self.png),
                    },
                }
            ).encode()
        if url.endswith("/photos/fixture.png"):
            self.actions.append(("download", ""))
            return 200, self.png
        if url.endswith("/answerCallbackQuery"):
            self.actions.append(("answerCallbackQuery", request_data.parameters.get("text", "")))
            return 200, b'{"ok":true,"result":true}'
        status, body = await super().do_request(url, method, request_data, *args, **kwargs)
        if url.endswith("/sendMessage") and (markup := request_data.parameters.get("reply_markup")):
            for row in markup["inline_keyboard"]:
                for button in row:
                    if button["text"] == "🖼️ Только описать фото":
                        self.description_choice = json.loads(body)["result"], button["callback_data"]
        return status, body


@pytest.fixture
async def owner_pool(db_conn, contract_database_url, monkeypatch):
    role = "photo_owner_" + uuid4().hex
    await db_conn.execute(f'CREATE ROLE "{role}" NOSUPERUSER NOBYPASSRLS NOLOGIN')
    try:
        await db_conn.execute(f'GRANT USAGE ON SCHEMA public TO "{role}"')
        await db_conn.execute(f'GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA public TO "{role}"')
        await db_conn.execute(f'GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO "{role}"')

        async def setup(conn):
            await conn.execute(f'SET ROLE "{role}"')

        async with asyncpg.create_pool(contract_database_url, min_size=2, max_size=6, setup=setup) as pool:
            assert not await pool.fetchval("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user")
            monkeypatch.setattr(db_manager, "pool", pool)
            yield
    finally:
        await db_conn.execute(f'DROP OWNED BY "{role}"')
        await db_conn.execute(f'DROP ROLE "{role}"')


@pytest.mark.parametrize(
    ("choose", "scenario"),
    [
        pytest.param(choose, case, id=f"chosen-{case}" if choose else case)
        for choose in (False, True)
        for case in ("owner-change", "partial-owner-change", "reset", "rollback", "lost-ack")
    ],
)
async def test_direct_photo_completion_preserves_accepted_changes_and_the_visible_answer(
    db_conn, owner_pool, monkeypatch, choose, scenario
):
    state.purge_user_runtime_state(UID)
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", UID)
    await db_conn.execute(
        "INSERT INTO chats(user_id,model,token_count,context_summary,ltm_enabled) VALUES($1,'gemini-2.5-flash',43,'prior summary',false)",
        UID,
    )
    await db_conn.execute(
        "INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','initial question'),($1,'model','initial answer')",
        UID,
    )

    prep_columns = []
    real_db_query = chats.db_query

    async def observed_query(sql, *args, **kwargs):
        rows = await real_db_query(sql, *args, **kwargs)
        if rows and {"model", "thinking_level", "is_deep_dive"}.issubset(rows[0].keys()):
            prep_columns.append(frozenset(rows[0].keys()))
        return rows

    monkeypatch.setattr(chats, "db_query", observed_query)
    arrived = asyncio.Event()
    release = asyncio.Event()
    snapshot = lifecycle._operation_snapshot.set(SettingsSnapshot(42, {}))
    monkeypatch.setattr(state, "_schedule_persist", lambda _state: None)
    wire = PhotoWire()
    if scenario == "rollback":
        await db_conn.execute(
            "ALTER TABLE active_chat_messages ADD CONSTRAINT photo_receipt_fixture CHECK (content <> 'Зелёный квадрат на фотографии.')"
        )
    attempts = 0
    if scenario == "lost-ack":

        async def lose_receipt(*args, **kwargs):
            nonlocal attempts
            attempts += 1
            assert await append_photo_turn(*args, **kwargs) == "saved"
            raise DatabaseConnectionError("fixture: connection lost after committed write")

        monkeypatch.setattr(ai_photo, "append_photo_turn", lose_receipt)

    provider_calls = 0

    class Provider:
        async def stream(self, request):
            nonlocal provider_calls
            provider_calls += 1
            assert len(request.turns) == 1 and len(request.turns[0].parts) == 2
            arrived.set()
            await asyncio.wait_for(release.wait(), 5)
            yield TextDelta(ANSWER)
            if scenario == "partial-owner-change":
                yield StreamFailed(
                    ErrorCode.TIMEOUT,
                    FailurePhase.AFTER_TEXT,
                    RetryDisposition.DO_NOT_RETRY,
                    KeyDisposition.UNCHANGED,
                    "synthetic interruption",
                )
                return
            yield StreamCompleted(
                FinishReason.from_raw("STOP"),
                TokenUsage(total=777),
                GroundingReport(),
                RouteUsed(ProviderKind.GEMINI, "gemini-2.5-flash", "gemini-2.5-flash"),
            )

    monkeypatch.setattr(
        "app.response_delivery.delivery.get_telegram_response_delivery", lambda: TelegramResponseDelivery(Provider())
    )
    app = (
        Application.builder()
        .token("123:fixture")
        .request(wire)
        .get_updates_request(wire)
        .updater(None)
        .job_queue(None)
        .build()
    )
    messages.register(app)
    callbacks.register(app)

    async def data():
        return [
            tuple(r)
            for r in await db_conn.fetch(
                "SELECT id,role,content FROM active_chat_messages WHERE user_id=$1 ORDER BY id", UID
            )
        ]

    async def header():
        return await db_conn.fetchval("SELECT to_jsonb(c) FROM chats c WHERE user_id=$1", UID)

    try:
        async with app:
            await app.start()
            raw = {
                "date": 1,
                "message_id": 14,
                "from": {"id": UID, "is_bot": False, "first_name": "fixture"},
                "chat": {"id": UID, "type": "private"},
                "caption": "? " + PROMPT if choose else PROMPT,
                "photo": [{"file_id": "image-fixture", "file_unique_id": "photo-fixture", "height": 8, "width": 8}],
            }
            await app.process_update(Update.de_json({"update_id": 24, "message": raw}, app.bot))
            if choose:
                await until(lambda: wire.description_choice is not None and not state.is_ordinary_request_busy(UID))
                assert not arrived.is_set()
                button_message, choice = wire.description_choice
                await app.process_update(
                    Update.de_json(
                        {
                            "update_id": 25,
                            "callback_query": {
                                "id": "25",
                                "chat_instance": "fixture",
                                "from": raw["from"],
                                "message": button_message,
                                "data": choice,
                            },
                        },
                        app.bot,
                    )
                )
            try:
                await asyncio.wait_for(arrived.wait(), 5)
                assert len(prep_columns) == 1 and "tail_id" in prep_columns[0] and "messages" not in prep_columns[0]
                other = await chats.get_user_chat(UID)
                if scenario == "reset":
                    other.history = []
                    other.context_summary = None
                    other.token_count = 0
                    assert await chats.update_user_chat(UID, other, rewrite_history=True)
                elif scenario in ("owner-change", "partial-owner-change"):
                    row = await chats.get_ordinary_preferences_row(UID)
                    assert await chats.update_ordinary_preferences(
                        row,
                        {
                            "model": "owner's other model",
                            "system_prompt": "teacher",
                            "thinking_level": "high",
                            "search_enabled": True,
                            "temperature": 0.77,
                            "voice_id": "owner voice",
                            "tts_temperature": 0.81,
                        },
                    )
                    n = len(other.history)
                    previous = other.context_summary
                    other.history.extend(
                        [
                            {"role": "user", "parts": ["independent question"]},
                            {"role": "model", "parts": ["independent answer"]},
                        ]
                    )
                    other.context_summary = "independent summary"
                    other.token_count = 92
                    assert (
                        await save_chat_turn(
                            UID, other, expected_epoch=other.memory_epoch, previous_summary=previous, input_length=n
                        )
                        == "saved"
                    )
                retained = await data()
                expected = await header()
            finally:
                release.set()
                await app.stop()
                if job := state.get_active_task(UID):
                    await asyncio.wait_for(job, 5)
        assert provider_calls == 1
        visible = [text for action, text in wire.actions if action == "editMessageText"][-1]
        if scenario == "partial-owner-change":
            assert visible.startswith(ANSWER) and "таймаут" in visible
        else:
            assert visible == ANSWER
        assert not any(action == "sendMessage" and ANSWER in text for action, text in wire.actions)
        assert await header() == expected
        final = await data()
        if scenario == "rollback":
            assert final == retained
        elif scenario == "reset":
            assert not retained and not final
        else:
            if scenario == "lost-ack":
                assert attempts == 1
            assert final[:-2] == retained and [r[1] for r in final[-2:]] == ["user", "model"]
            assert PROMPT in final[-2][2] and final[-1][2] == ANSWER
    finally:
        lifecycle._operation_snapshot.reset(snapshot)
        state.purge_user_runtime_state(UID)
