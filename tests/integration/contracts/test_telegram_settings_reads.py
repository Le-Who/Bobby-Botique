"""Compare actual command/callback dispatch and Bot API payloads with the full-chat reader."""

import json

import pytest
from telegram import Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler
from telegram.request import BaseRequest

from app.handlers import cb_navigation, cb_roles, commands
from app.repos import chats

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


class MenuWire(BaseRequest):
    read_timeout = 1

    def __init__(self):
        self.calls = []

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, *args, **kwargs):
        endpoint = url.rsplit("/", 1)[-1]
        if endpoint == "getMe":
            result = {"id": 1, "is_bot": True, "first_name": "Fixture", "username": "fixture_bot"}
        else:
            assert request_data is not None and endpoint in {"sendMessage", "answerCallbackQuery", "editMessageText"}
            data = request_data.parameters
            self.calls.append((endpoint, data))
            result = (
                {"message_id": 55, "date": 1, "chat": {"id": data["chat_id"], "type": "private"}, "text": data["text"]}
                if endpoint == "sendMessage"
                else True
            )
        return 200, json.dumps({"ok": True, "result": result}).encode()


def make_application(wire):
    app = (
        Application.builder()
        .token("123:synthetic")
        .request(wire)
        .get_updates_request(wire)
        .updater(None)
        .job_queue(None)
        .build()
    )
    for cmd, callback in (
        ("start", commands.start_command),
        ("settings", commands.settings_command),
        ("model", commands.model_command),
        ("newchat", commands.new_chat_command),
    ):
        app.add_handler(CommandHandler(cmd, callback))
    app.add_handler(CallbackQueryHandler(cb_navigation.model_menu_callback, pattern="^model_menu$"))
    return app


async def dispatch(app, wire, uid, operation):
    user = {"id": uid, "is_bot": False, "first_name": "Fixture", "language_code": "ru"}
    msg: dict[str, object] = {
        "message_id": 17,
        "date": 1,
        "chat": {"id": uid, "type": "private"},
        "from": user,
        "text": "menu",
    }
    if operation in {"button", "back"}:
        body = {
            "callback_query": {
                "id": "fixture-click",
                "chat_instance": "fixture",
                "data": "model_menu" if operation == "button" else "start_menu",
                "from": user,
                "message": msg,
            }
        }
    else:
        cmd = operation.split()[0]
        msg.update(text="/" + operation, entities=[{"offset": 0, "length": len(cmd) + 1, "type": "bot_command"}])
        body = {"message": msg}
    update = Update.de_json({"update_id": 42, **body}, app.bot)
    wire.calls.clear()
    await app.process_update(update)
    assert [method for method, _ in wire.calls] == (
        ["answerCallbackQuery", "editMessageText"] if operation in {"button", "back"} else ["sendMessage"]
    )
    return json.dumps(
        [wire.calls, list(app.user_data.get(uid, {}).get("model_list", []))], sort_keys=True, ensure_ascii=False
    )


@pytest.mark.parametrize("profile", ["missing", "null_marker", "custom"])
async def test_menus_preserve_every_outgoing_field_without_reading_chat_history(profile, db_conn, monkeypatch):
    uid = 83231
    await db_conn.execute("INSERT INTO users(user_id, is_authorized) VALUES($1, 1)", uid)
    if profile != "missing":
        await db_conn.execute(
            """INSERT INTO chats(user_id, token_count, model, system_prompt, search_enabled, ltm_enabled, thinking_level)
               VALUES($1,$2,'gemini-custom','Профиль 🌿',true,false,'medium')""",
            uid,
            None if profile == "null_marker" else 11,
        )
        await db_conn.execute(
            "INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','synthetic historical message')",
            uid,
        )
    operations = ("start", "start unrecognized", "settings", "model", "button", "back")
    expected = {}
    for phase in ("oracle", "candidate"):
        wire = MenuWire()
        app = make_application(wire)
        app.add_handler(CallbackQueryHandler(cb_roles.start_menu_callback, pattern="^start_menu$"))
        full_reads = []

        async def full(owner):
            full_reads.append(owner)
            return await chats.get_user_chat(owner)

        with monkeypatch.context() as patch:
            for module in (commands, cb_navigation, cb_roles):
                patch.setattr(module, "get_user_chat", full)
                if phase == "oracle":
                    patch.setattr(module, "get_chat_settings", full, raising=False)
            async with app:
                for operation in operations:
                    payload = await dispatch(app, wire, uid, operation)
                    if phase == "oracle":
                        expected[operation] = payload
                    else:
                        assert payload == expected[operation]
        assert full_reads == ([uid] * len(operations) if phase == "oracle" else [])
    assert await db_conn.fetchval("SELECT count(*) FROM active_chat_messages WHERE user_id=$1", uid) == int(
        profile != "missing"
    )


async def test_new_chat_discards_both_history_forms_but_keeps_user_preferences(db_conn):
    uid = 83232
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", uid)
    await db_conn.execute(
        """INSERT INTO chats(user_id,token_count,context_summary,system_prompt,model,search_enabled,ltm_enabled)
           VALUES($1,31,'previous topic summary','previous role','preferred',true,false)""",
        uid,
    )
    await db_conn.execute("INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','old turn')", uid)
    wire = MenuWire()
    async with make_application(wire) as app:
        await dispatch(app, wire, uid, "newchat")
    assert any("Новый чат" in data.get("text", "") for endpoint, data in wire.calls if endpoint == "sendMessage")
    assert tuple(
        await db_conn.fetchrow(
            "SELECT token_count,context_summary,system_prompt,model,search_enabled,ltm_enabled FROM chats WHERE user_id=$1",
            uid,
        )
    ) == (0, None, None, "preferred", True, False)
    assert not await db_conn.fetchval("SELECT EXISTS(SELECT 1 FROM active_chat_messages WHERE user_id=$1)", uid)
