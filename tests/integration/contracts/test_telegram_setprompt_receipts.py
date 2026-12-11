"""Registered Telegram /setprompt: actual user-visible receipts on isolated Postgres, no remote Bot API."""

import asyncio
import json
from html import escape
from uuid import uuid4
from xml.etree import ElementTree

import asyncpg
import pytest
from telegram import Update
from telegram.constants import MessageLimit
from telegram.ext import Application

from app import state
from app.database import db_manager
from app.handlers import commands
from tests.integration.contracts.test_role_change_receipts import wait_for_lock
from tests.integration.contracts.test_telegram_settings_reads import MenuWire

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
UID = 873245


@pytest.fixture
async def command(monkeypatch):
    class PreviewWire(MenuWire):
        async def do_request(self, url, method, request_data=None, *args, **kwargs):
            if not url.endswith("/sendDocument"):
                return await super().do_request(url, method, request_data, *args, **kwargs)
            fields = request_data.parameters
            self.calls.append(("sendDocument", {**fields, "files": request_data.multipart_data}))
            message = {"message_id": 55, "date": 1, "chat": {"id": fields["chat_id"], "type": "private"}}
            return 200, json.dumps({"ok": True, "result": message}).encode()

    wire = PreviewWire()
    app = (
        Application.builder()
        .token("123:fixture")
        .request(wire)
        .get_updates_request(wire)
        .updater(None)
        .job_queue(None)
        .build()
    )
    commands.register(app)
    monkeypatch.setattr(db_manager, "_user_auth_cache", {})
    monkeypatch.setattr(state, "_schedule_persist", lambda _state: None)

    async def send(suffix="", uid=UID, *, recording=False, chat_type="private"):
        m = {
            "date": 1,
            "message_id": 1,
            "from": {"id": uid, "is_bot": False, "first_name": "fixture", "language_code": "ru"},
            "chat": {"id": uid if chat_type == "private" else -100111, "type": chat_type},
            "text": "/setprompt" + (" " + suffix if suffix else ""),
            "entities": [{"type": "bot_command", "offset": 0, "length": 10}],
        }
        if chat_type == "supergroup":
            m.update(message_thread_id=7, is_topic_message=True)
        wire.calls.clear()
        await app.process_update(Update.de_json({"update_id": 37, "message": m}, app.bot))
        if recording:
            return list(wire.calls)
        assert [m for m, _ in wire.calls] == ["sendMessage"]
        return wire.calls[0][1]["text"]

    async with app:
        yield send


async def seed(db):
    await db.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", UID)
    await db.execute(
        "INSERT INTO chats(user_id,model,system_prompt,token_count,thinking_level,memory_epoch) VALUES($1,'before','initial instruction',11,'medium',0)",
        UID,
    )
    await db.execute("INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','original message')", UID)


@pytest.mark.parametrize("action,desired", [("set <new> 🔷", "set <new> 🔷"), ("clear", None)])
async def test_set_or_clear_preserves_changes_and_messages_committed_while_waiting(
    db_conn, contract_pool, command, action, desired
):
    await seed(db_conn)
    unchanged_sql = "SELECT to_jsonb(c)-'system_prompt' FROM chats c WHERE user_id=$1"
    async with contract_pool.acquire() as rival, rival.transaction():
        pid = await rival.fetchval("SELECT pg_backend_pid()")
        await rival.execute(
            """UPDATE chats SET model='independent',thinking_level='high',search_enabled=true,token_count=43,
                               temperature=0.75,context_summary='independent summary' WHERE user_id=$1""",
            UID,
        )
        await rival.execute(
            "INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'model','independent addition')", UID
        )
        preserved = await rival.fetchval(unchanged_sql, UID)
        pending = asyncio.create_task(command(action))
        observed = await wait_for_lock(db_conn, pid)
    text = await pending
    assert observed and "✅" in text
    assert await db_conn.fetchval("SELECT system_prompt FROM chats WHERE user_id=$1", UID) == desired
    assert await db_conn.fetchval(unchanged_sql, UID) == preserved
    assert [
        r[0] for r in await db_conn.fetch("SELECT content FROM active_chat_messages WHERE user_id=$1 ORDER BY id", UID)
    ] == ["original message", "independent addition"]


async def test_preview_busy_and_writes_need_no_history_access_and_preserve_ownership(
    db_conn, contract_database_url, command, monkeypatch
):
    await seed(db_conn)
    role = "setprompt_owner_" + uuid4().hex
    await db_conn.execute(f'CREATE ROLE "{role}" NOSUPERUSER NOBYPASSRLS NOLOGIN')
    try:
        await db_conn.execute(f'GRANT USAGE ON SCHEMA public TO "{role}"')
        await db_conn.execute(f'GRANT SELECT ON users TO "{role}"')
        await db_conn.execute(f'GRANT SELECT,INSERT,UPDATE ON chats TO "{role}"')
        await db_conn.execute(f'GRANT USAGE ON SEQUENCE memory_consent_epoch_seq TO "{role}"')

        async def assume(conn):
            await conn.execute(f'SET ROLE "{role}"')

        async with asyncpg.create_pool(contract_database_url, min_size=1, max_size=2, setup=assume) as pool:
            assert not await pool.fetchval("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user")
            assert not await pool.fetchval("SELECT has_table_privilege(current_user,'active_chat_messages','SELECT')")
            monkeypatch.setattr(db_manager, "pool", pool)
            async with state.get_user_lock(UID):
                assert "initial instruction" in await command()
                await db_conn.execute("UPDATE chats SET system_prompt=$2 WHERE user_id=$1", UID, "&" * 4000)
                [(method, fields)] = await command(recording=True)
                assert method == "sendDocument" and fields["files"]["document"][1] == b"&" * 4000
                assert await command("blocked by busy") == commands._BUSY_TOAST
            assert "✅" in await command("reset now")
            assert await db_conn.fetchval("SELECT system_prompt FROM chats WHERE user_id=$1", UID) == "reset now"
            assert "✅" in await command("RESET")
            assert await db_conn.fetchval("SELECT system_prompt FROM chats WHERE user_id=$1", UID) is None
            await db_conn.execute("UPDATE users SET is_authorized=0 WHERE user_id=$1", UID)
            monkeypatch.setattr(db_manager, "_user_auth_cache", {UID: True})
            assert "✅" not in await command("not authorized")
            assert await db_conn.fetchval("SELECT system_prompt FROM chats WHERE user_id=$1", UID) is None
    finally:
        await db_conn.execute(f'DROP OWNED BY "{role}"')
        await db_conn.execute(f'DROP ROLE "{role}"')


async def test_database_refusal_never_echoes_postgres_detail_or_delivers_success(db_conn, command, caplog):
    await seed(db_conn)
    secret = "SyntheticPromptMarker-8asf"
    await db_conn.execute(
        "ALTER TABLE chats ADD CONSTRAINT denied_prompt_fixture CHECK (system_prompt <> 'SyntheticPromptMarker-8asf')"
    )
    failure = await command(secret)
    assert "подтвердить" in failure and secret not in failure and secret not in caplog.text
    assert await db_conn.fetchval("SELECT system_prompt FROM chats WHERE user_id=$1", UID) == "initial instruction"


async def test_missing_first_insert_and_legacy_promotion_preserve_every_other_preference(db_conn, command):
    await seed(db_conn)
    first = UID + 1
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", first)
    assert "✅" in await command("first prompt", first)
    assert await db_conn.fetchval("SELECT system_prompt FROM chats WHERE user_id=$1", first) == "first prompt"
    await db_conn.execute(
        "UPDATE chats SET token_count=NULL,thinking_level='high',ltm_enabled=false WHERE user_id=$1", UID
    )
    fields = "SELECT to_jsonb(c)-ARRAY['system_prompt','token_count'] FROM chats c WHERE user_id=$1"
    previous = await db_conn.fetchval(fields, UID)
    assert "initial instruction" not in await command()
    assert "✅" in await command("clear")
    assert tuple(await db_conn.fetchrow("SELECT system_prompt,token_count FROM chats WHERE user_id=$1", UID)) == (
        None,
        0,
    )
    assert await db_conn.fetchval(fields, UID) == previous
    assert await db_conn.fetchval("SELECT system_prompt FROM chats WHERE user_id=$1", first) == "first prompt"


async def test_unchanged_authorized_refusal_on_generation_replacement_and_private_block(
    db_conn, contract_pool, command
):
    await seed(db_conn)
    async with contract_pool.acquire() as other, other.transaction():
        await other.execute("DELETE FROM chats WHERE user_id=$1", UID)
        await other.execute("INSERT INTO chats(user_id,system_prompt) VALUES($1,'other-generation')", UID)
        pid = await other.fetchval("SELECT pg_backend_pid()")
        pending = asyncio.create_task(command("stale edit"))
        blocked = await wait_for_lock(db_conn, pid)
    assert blocked and "подтвердить" in await pending
    assert await db_conn.fetchval("SELECT system_prompt FROM chats WHERE user_id=$1", UID) == "other-generation"
    await db_conn.execute("UPDATE chats SET private_data_blocked=true WHERE user_id=$1", UID)
    assert "подтвердить" in await command("clear")
    assert await db_conn.fetchval("SELECT system_prompt FROM chats WHERE user_id=$1", UID) == "other-generation"


async def test_prompt_preview_wire_is_literal_complete_and_limited_after_html_parsing(db_conn, command, caplog):
    await seed(db_conn)
    heading = "⚙️ <b>Текущая системная инструкция:</b>\n"
    footer = (
        "📝 <b>Как изменить:</b>\n<code>/setprompt Вы - опытный программист Python...</code>\n\n"
        "🧹 <b>Как сбросить:</b>\n<code>/setprompt clear</code>"
    )
    marker = "PrivatePreviewMarker"
    for prompt, inline in (
        (None, True),
        ("Просто <&> и кавычки ' \" 🐎", True),
        ("х" * 3966, True),
        ("х" * 3967, False),
        ("🧪" * 3966, True),
        ("🧪" * 3967, False),
        ("<&'\"" * 1000, False),
        (" ".join((marker, "**literal**", "`x`", "&amp;", "<b>\n> quote", "é", "👩‍🔬")), True),
        ("🧪" * 4000, False),
        ("к" * 10000, False),
        ("first second " * 400 + "X", False),
        ("start" + " " * 8600 + "end", False),
        ("start" + "\n" * 8600 + "end", False),
        (" " * 8200, False),
        ("  сохранить отступ\n", True),
        ("   ", True),
        ("👩‍🔬é \u2068abc\u2069", True),
        (marker + "\tand\r\nlayout", False),
        ("A\u030a B\u0333 C\u033f", False),
        ("line\u2028split", False),
        ("direction\u200e\u200fmark", False),
        ("one\u200emark", True),
    ):
        await db_conn.execute("UPDATE chats SET system_prompt=$2 WHERE user_id=$1", UID, prompt)
        [(method, fields)] = await command(recording=True)
        assert fields["chat_id"] == UID and fields["parse_mode"] == "HTML" and "reply_markup" not in fields
        if inline:
            display = f"<code>{escape(prompt)}</code>" if prompt else "<i>(не задана, используется стандартная)</i>"
            assert method == "sendMessage" and fields["text"] == heading + display + "\n\n" + footer
            assert len(fields["text"].encode("utf-8")) <= 32768
            root = ElementTree.fromstring(f"<root>{fields['text']}</root>")
            assert len("".join(root.itertext())) <= MessageLimit.MAX_TEXT_LENGTH
            if prompt:
                assert root.findtext("code") == prompt
        else:
            assert method == "sendDocument" and fields["files"] == {
                "document": ("system_prompt.txt", prompt.encode("utf-8"), "text/plain")
            }
            root = ElementTree.fromstring(f"<root>{fields['caption']}</root>")
            assert len("".join(root.itertext())) <= MessageLimit.CAPTION_LENGTH
            assert fields["caption"].endswith(footer) and prompt not in fields["caption"]
        assert await db_conn.fetchval("SELECT system_prompt FROM chats WHERE user_id=$1", UID) == prompt
    assert marker not in caplog.text


@pytest.mark.parametrize("room", ["group", "supergroup"])
async def test_long_prompt_in_group_requests_private_preview_without_upload(db_conn, command, room):
    await seed(db_conn)
    assert "initial instruction" in await command(chat_type=room)
    prompt = "SyntheticGroupPreviewMarker" * 202
    await db_conn.execute("UPDATE chats SET system_prompt=$2 WHERE user_id=$1", UID, prompt)
    [(method, fields)] = await command(recording=True, chat_type=room)
    assert method == "sendMessage" and fields["chat_id"] == -100111
    assert "личном чате" in fields["text"] and "/setprompt" in fields["text"]
    assert "SyntheticGroupPreviewMarker" not in fields["text"]
    if room == "supergroup":
        assert fields["message_thread_id"] == 7
