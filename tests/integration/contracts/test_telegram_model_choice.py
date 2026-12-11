import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from telegram import Update
from telegram.ext import Application

from app import state
from app.config import get_model_hash
from app.handlers import callbacks, cb_models, menus
from app.repos.chats import _set_chat_role
from tests.integration.contracts.test_telegram_settings_reads import MenuWire

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

MODEL = "opencode-go/synthetic-choice"
CATALOG = f"model:1:{get_model_hash(MODEL)}"
SUGGESTION = f"switch_model:{MODEL}"


@asynccontextmanager
async def surface(monkeypatch, uid):
    wire = MenuWire()
    app = (
        Application.builder()
        .token("123:synthetic")
        .request(wire)
        .get_updates_request(wire)
        .updater(None)
        .job_queue(None)
        .build()
    )
    cfg = SimpleNamespace(
        AVAILABLE_MODELS=["fixture-other"],
        OPENCODE_AVAILABLE_MODELS=[MODEL],
        OPENROUTER_AVAILABLE_MODELS=["org/key-only"],
        FREETHEAI_AVAILABLE_MODELS=[],
        OPENAI_AVAILABLE_MODELS=[],
    )
    errors = []

    async def on_error(update, context):
        errors.append(context.error)

    callbacks.register(app)
    app.add_error_handler(on_error)
    with monkeypatch.context() as patch:
        for module in (cb_models, menus):
            patch.setattr(module, "settings", cfg)
            patch.setattr(module, "get_openrouter_keys", list)
        try:
            async with app:
                await app.start()
                try:
                    yield app, wire
                finally:
                    await app.stop()
        finally:
            state.purge_user_runtime_state(uid)
    assert not errors, errors


def click(app, uid, data, *, room=None, serial=27):
    actor = {"id": uid, "first_name": "Fixture", "is_bot": False}
    chat = {"id": uid, "type": "private"} if room is None else {"id": room, "type": "supergroup", "title": "Fixture"}
    message = {
        "message_id": 77,
        "date": 1,
        "from": {"id": 1, "is_bot": True, "first_name": "Bot"},
        "chat": chat,
        "text": "menu",
    }
    if room is not None:
        message.update(message_thread_id=82, is_topic_message=True)
    return Update.de_json(
        {
            "update_id": serial,
            "callback_query": {
                "id": f"fixture-{serial}",
                "chat_instance": "fixture",
                "from": actor,
                "data": data,
                "message": message,
            },
        },
        app.bot,
    )


@pytest.mark.parametrize(("data", "room"), [(CATALOG, None), (SUGGESTION, -10087341)])
async def test_model_selection_keeps_newer_role_and_summary(data, room, db_conn, contract_pool, monkeypatch):
    uid = 85731
    peer_uid = uid + 1
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1),($2,1)", uid, peer_uid)
    await db_conn.execute(
        "INSERT INTO chats(user_id,model,token_count,system_prompt,context_summary) VALUES($1,'old',12,'old role','old summary'),($2,'neighbour',4,'neighbour role','neighbour summary')",
        uid,
        peer_uid,
    )
    await db_conn.execute("INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','retained')", uid)
    role = await db_conn.fetchval(
        "INSERT INTO user_roles(user_id,title,prompt) VALUES($1,'Fixture','new role') RETURNING id", uid
    )
    async with surface(monkeypatch, uid) as (app, wire), contract_pool.acquire() as peer:
        await state.ensure_state_loaded(uid)
        pid = peer.get_server_pid()
        async with peer.transaction():
            assert await _set_chat_role(peer, uid, f"user_role:{role}") == ("changed", "Fixture")
            await peer.execute("UPDATE chats SET context_summary='new summary' WHERE user_id=$1", uid)
            await app.process_update(click(app, uid, data, room=room))
            async with asyncio.timeout(4):
                while not await db_conn.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM pg_stat_activity WHERE $1=ANY(pg_blocking_pids(pid)))", pid
                ):
                    await asyncio.sleep(0.005)
    assert tuple(
        await db_conn.fetchrow("SELECT model,system_prompt,context_summary FROM chats WHERE user_id=$1", uid)
    ) == (MODEL, "new role", "new summary")
    assert tuple(
        await db_conn.fetchrow("SELECT model,system_prompt,context_summary FROM chats WHERE user_id=$1", peer_uid)
    ) == ("neighbour", "neighbour role", "neighbour summary")
    assert (
        await db_conn.fetchval("SELECT count(*) FROM active_chat_messages WHERE user_id=$1 AND content='retained'", uid)
        == 1
    )
    expected = ["answerCallbackQuery", "editMessageText"] + (["answerCallbackQuery"] if data == CATALOG else [])
    assert [m for m, _ in wire.calls] == expected
    assert wire.calls[1][1]["chat_id"] == (room or uid)
    assert "Synthetic Choice" in (wire.calls[-1][1].get("text") or "")


@pytest.mark.parametrize("initial", ["existing", "first", "legacy", "blocked", "missing", "epoch-zero"])
async def test_model_selection_reports_actual_write_and_owns_no_other_fields(initial, db_conn, monkeypatch):
    uid = 85732
    if initial != "missing":
        await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", uid)
    if initial not in {"missing", "first"}:
        await db_conn.execute(
            "INSERT INTO chats(user_id,model,token_count,memory_epoch,private_data_blocked,system_prompt,search_enabled,ltm_enabled) VALUES($1,'old',$2,$3,$4,'synthetic role',true,false)",
            uid,
            None if initial == "legacy" else 5,
            0 if initial == "epoch-zero" else 18,
            initial == "blocked",
        )
    async with surface(monkeypatch, uid) as (app, wire):
        await app.process_update(click(app, uid, SUGGESTION))
    row = await db_conn.fetchrow(
        "SELECT model,token_count,system_prompt,search_enabled,ltm_enabled FROM chats WHERE user_id=$1", uid
    )
    if initial in {"blocked", "missing"}:
        assert [name for name, _ in wire.calls] == ["answerCallbackQuery", "answerCallbackQuery"]
        assert wire.calls[-1][1]["show_alert"] and "Не удалось" in wire.calls[-1][1]["text"]
        assert row is None if initial == "missing" else row["model"] == "old"
    else:
        assert [name for name, _ in wire.calls] == ["answerCallbackQuery", "editMessageText"]
        assert wire.calls[-1][1]["text"] == "✅ Модель переключена на **Synthetic Choice**"
        expected = (
            (MODEL, 0, None, False, True)
            if initial == "first"
            else (MODEL, 0 if initial == "legacy" else 5, "synthetic role", True, False)
        )
        assert tuple(row) == expected
