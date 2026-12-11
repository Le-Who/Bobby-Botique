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
        ("thinking", commands.thinking_command),
        ("model", commands.model_command),
        ("newchat", commands.new_chat_command),
    ):
        app.add_handler(CommandHandler(cmd, callback))
    app.add_handler(CallbackQueryHandler(cb_navigation.model_menu_callback, pattern="^model_menu$"))
    app.add_handler(CallbackQueryHandler(cb_navigation.settings_thinking_callback, pattern="^settings_thinking$"))
    return app


async def dispatch(app, wire, uid, operation, *, refused=False):
    user = {"id": uid, "is_bot": False, "first_name": "Fixture", "language_code": "ru"}
    msg: dict[str, object] = {
        "message_id": 17,
        "date": 1,
        "chat": {"id": uid, "type": "private"},
        "from": user,
        "text": "menu",
    }
    callbacks = {"button": "model_menu", "back": "start_menu", "reasoning_button": "settings_thinking"}
    if operation in callbacks:
        body = {
            "callback_query": {
                "id": "fixture-click",
                "chat_instance": "fixture",
                "data": callbacks[operation],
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
        ["answerCallbackQuery"]
        if operation == "reasoning_button" and refused
        else ["editMessageText", "answerCallbackQuery"]
        if operation == "reasoning_button"
        else ["answerCallbackQuery", "editMessageText"]
        if operation in callbacks
        else ["sendMessage"]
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
    operations = (
        "start",
        "start unrecognized",
        "settings",
        "model",
        "button",
        "back",
        "thinking",
        "thinking invalid",
    )
    expected = {}
    for phase in ("oracle", "candidate"):
        wire = MenuWire()
        app = make_application(wire)
        app.add_handler(CallbackQueryHandler(cb_roles.start_menu_callback, pattern="^start_menu$"))
        full_reads = []

        async def full(owner, **kwargs):
            full_reads.append(owner)
            return await chats.get_user_chat(owner)

        with monkeypatch.context() as patch:
            for module in (commands, cb_navigation, cb_roles):
                patch.setattr(module, "get_user_chat", full)
                if phase == "oracle":
                    patch.setattr(module, "get_chat_settings", full, raising=False)
                    if hasattr(module, "get_thinking_settings"):
                        patch.setattr(module, "get_thinking_settings", full)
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


async def test_reasoning_writes_under_ordinary_role_only_confirm_commits(db_conn, contract_database_url, monkeypatch):
    from uuid import uuid4

    import asyncpg

    from app.database import db_manager
    from app.i18n import t

    uid, first, denied = 83235, 83236, 83237
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1),($2,1),($3,0)", uid, first, denied)
    await db_conn.execute(
        """INSERT INTO chats(user_id,model,thinking_level,memory_epoch,token_count,search_enabled,ltm_enabled,system_prompt)
           VALUES($1,'gemini-3.5-flash-lite','medium',0,37,true,false,'keep this')""",
        uid,
    )
    await db_conn.execute("INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','untouched')", uid)
    other_fields = "SELECT to_jsonb(c)-'thinking_level' FROM chats c WHERE user_id=$1"
    before = await db_conn.fetchval(other_fields, uid)
    level = "SELECT thinking_level FROM chats WHERE user_id=$1"
    role = "reasoning_owner_" + uuid4().hex
    await db_conn.execute(f'CREATE ROLE "{role}" NOSUPERUSER NOBYPASSRLS NOLOGIN')
    try:
        await db_conn.execute(f'GRANT USAGE ON SCHEMA public TO "{role}"')
        await db_conn.execute(f'GRANT SELECT ON users TO "{role}"')
        await db_conn.execute(f'GRANT SELECT,INSERT,UPDATE ON chats TO "{role}"')
        await db_conn.execute(f'GRANT USAGE ON SEQUENCE memory_consent_epoch_seq TO "{role}"')

        async def assume_role(conn):
            await conn.execute(f'SET ROLE "{role}"')

        async with asyncpg.create_pool(contract_database_url, min_size=1, max_size=2, setup=assume_role) as ordinary:
            assert not await ordinary.fetchval(
                "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user"
            )
            assert not await ordinary.fetchval(
                "SELECT has_table_privilege(current_user,'active_chat_messages','SELECT')"
            )
            monkeypatch.setattr(db_manager, "pool", ordinary)
            wire = MenuWire()
            async with make_application(wire) as app:

                async def check(owner, op, *, label=None):
                    await dispatch(app, wire, owner, op, refused=label is None)
                    payload = wire.calls[-1][1]
                    if label:
                        assert label in payload["text"]
                    else:
                        assert payload["text"] == t("thinking.save_unconfirmed", "ru")
                        if op == "reasoning_button":
                            assert payload["show_alert"] is True

                await check(uid, "thinking medium", label="Средний")
                assert await db_conn.fetchval(level, uid) == "medium"
                await check(uid, "thinking low", label="Низкий")
                assert await db_conn.fetchval(level, uid) == "low"
                await check(uid, "reasoning_button", label="Средний")
                assert await db_conn.fetchval(level, uid) == "medium"
                await check(uid, "thinking auto", label="Авто")
                assert await db_conn.fetchval(level, uid) is None
                await check(uid, "thinking auto", label="Авто")
                assert await db_conn.fetchval(level, uid) is None
                assert await db_conn.fetchval(other_fields, uid) == before
                await check(first, "thinking low", label="Низкий")
                assert await db_conn.fetchval(level, first) == "low"
                await check(denied, "reasoning_button")
                assert not await db_conn.fetchval("SELECT EXISTS (SELECT FROM chats WHERE user_id=$1)", denied)
                for op, handler in (("reasoning_button", cb_navigation), ("thinking high", commands)):
                    await db_conn.execute("UPDATE chats SET model='gemini-3.5-flash-lite' WHERE user_id=$1", uid)

                    async def switch_model(owner, **kwargs):
                        previously = await chats.get_thinking_settings(owner, **kwargs)
                        await db_conn.execute(
                            "UPDATE chats SET model='openai-direct/gpt-6-luna' WHERE user_id=$1", owner
                        )
                        return previously

                    with monkeypatch.context() as patch:
                        patch.setattr(handler, "get_thinking_settings", switch_model)
                        await check(uid, op)
                    assert await db_conn.fetchval(level, uid) is None
                await db_conn.execute("UPDATE chats SET model='gemini-3.5-flash-lite' WHERE user_id=$1", uid)
                for constraint in ("private_data_blocked=true", "private_data_blocked=false, token_count=NULL"):
                    await db_conn.execute(f"UPDATE chats SET {constraint} WHERE user_id=$1", uid)
                    snapshot = await db_conn.fetchval(other_fields, uid)
                    for op in ("thinking low", "reasoning_button"):
                        await check(uid, op)
                        assert await db_conn.fetchval(level, uid) is None
                    assert await db_conn.fetchval(other_fields, uid) == snapshot
                assert await db_conn.fetchval(level, first) == "low"
                await db_conn.execute("UPDATE chats SET token_count=37 WHERE user_id=$1", uid)
                await db_conn.execute("""CREATE FUNCTION test_reasoning_rollback() RETURNS trigger LANGUAGE plpgsql AS $$
                    BEGIN RAISE EXCEPTION 'synthetic commit rejection'; END $$""")
                await db_conn.execute("""CREATE CONSTRAINT TRIGGER test_reasoning_failure AFTER UPDATE ON chats
                    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION test_reasoning_rollback()""")
                for op in ("thinking high", "reasoning_button"):
                    await check(uid, op)
                    assert await db_conn.fetchval(level, uid) is None
                assert (
                    await db_conn.fetchval("SELECT content FROM active_chat_messages WHERE user_id=$1", uid)
                    == "untouched"
                )
    finally:
        await db_conn.execute(f'DROP OWNED BY "{role}"')
        await db_conn.execute(f'DROP ROLE "{role}"')


@pytest.mark.parametrize(
    "intervening", ["model", "generation", "thinking", "null_thinking", "authorization", "first_insert"]
)
async def test_stale_reasoning_click_never_rewrites_a_newer_decision(db_conn, intervening):
    uid = 83238
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", uid)
    if intervening != "first_insert":
        await db_conn.execute(
            "INSERT INTO chats(user_id,model,thinking_level) VALUES($1,'gemini-custom','medium')", uid
        )
    if intervening == "null_thinking":
        await db_conn.execute("UPDATE chats SET thinking_level=NULL WHERE user_id=$1", uid)
    observed = await chats.get_thinking_settings(uid)
    sql = {
        "model": "UPDATE chats SET model='openai-direct/gpt-6-luna' WHERE user_id=$1",
        "generation": "UPDATE chats SET memory_epoch=memory_epoch+1 WHERE user_id=$1",
        "thinking": "UPDATE chats SET thinking_level='off' WHERE user_id=$1",
        "null_thinking": "UPDATE chats SET thinking_level='low' WHERE user_id=$1",
        "authorization": "UPDATE users SET is_authorized=0 WHERE user_id=$1",
        "first_insert": "INSERT INTO chats(user_id,model,thinking_level) VALUES($1,'parallel','off')",
    }
    await db_conn.execute(sql[intervening], uid)
    stored = "SELECT to_jsonb(c) FROM chats c WHERE user_id=$1"
    expected = await db_conn.fetchval(stored, uid)
    assert not await chats.update_thinking_level(uid, "high", observed=observed)
    assert await db_conn.fetchval(stored, uid) == expected


@pytest.mark.parametrize("cause", ["connection timeout", "pool initialization failed", "rate limit"])
async def test_disconnect_after_read_yields_one_neutral_receipt_for_each_control(db_conn, monkeypatch, cause):
    import asyncpg

    from app.database import db_manager
    from app.i18n import t

    uid = 83239
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", uid)
    await db_conn.execute("INSERT INTO chats(user_id,model,thinking_level) VALUES($1,'gemini-fixture','low')", uid)

    wire = MenuWire()
    async with make_application(wire) as app:
        for op, handler in (("thinking high", commands), ("reasoning_button", cb_navigation)):
            attempts = []

            async def unavailable(**kwargs):
                attempts.append(True)
                raise RuntimeError(cause)

            with monkeypatch.context() as patch:

                async def disconnect_after_read(owner, **kwargs):
                    saved = await chats.get_thinking_settings(owner, **kwargs)
                    patch.setattr(db_manager, "pool", None)
                    return saved

                patch.setattr(handler, "get_thinking_settings", disconnect_after_read)
                patch.setattr(asyncpg, "create_pool", unavailable)
                await dispatch(app, wire, uid, op, refused=True)
                assert wire.calls[-1][1]["text"] == t("thinking.save_unconfirmed", "ru")
                assert len(attempts) == 1
            assert await db_conn.fetchval("SELECT thinking_level FROM chats WHERE user_id=$1", uid) == "low"
