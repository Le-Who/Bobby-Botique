"""An actual manually entered Telegram role is created and applied exactly once per accepted preview."""

import asyncio
from itertools import count
from uuid import uuid4

import asyncpg
import pytest
from telegram import Update
from telegram.ext import Application

from app import state
from app.database import db_manager, set_user_context
from app.handlers import callbacks, cb_roles, commands, messages
from app.metrics import role_conv_metrics
from tests.integration.contracts.test_group_regular_context import Wire, until
from tests.integration.contracts.test_role_change_receipts import wait_for_lock

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
UID = 796710
TITLE = "Смотритель № 7"
PROMPT = "Назови дату и номер экспоната. " * 8 + "Задай один вопрос."


@pytest.fixture
async def bot(db_conn, contract_database_url, monkeypatch):
    role = "manual_role_" + uuid4().hex
    await db_conn.execute(f'CREATE ROLE "{role}" NOSUPERUSER NOBYPASSRLS NOLOGIN')
    try:
        await db_conn.execute(
            f'GRANT USAGE ON SCHEMA public TO "{role}"; '
            f'GRANT SELECT,INSERT,UPDATE,DELETE ON users,chats,user_roles,user_state,private_data_leases TO "{role}"; '
            f'GRANT INSERT ON active_chat_messages TO "{role}"; GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO "{role}"'
        )

        async def assume(conn):
            await conn.execute(f'SET ROLE "{role}"')

        async with asyncpg.create_pool(contract_database_url, min_size=1, max_size=5, setup=assume) as pool:
            assert not await pool.fetchval(
                "SELECT rolsuper OR rolbypassrls OR has_table_privilege(current_user,'active_chat_messages','SELECT') "
                "FROM pg_roles WHERE rolname=current_user"
            )
            monkeypatch.setattr(db_manager, "pool", pool)
            monkeypatch.setattr(db_manager, "_user_auth_cache", {})
            monkeypatch.setattr(state, "_schedule_persist", lambda _: None)

            class ManualWire(Wire):
                reject_next_receipt = False
                hold_next_ack = False

                async def do_request(self, url, method, request_data=None, *args, **kwargs):
                    fields = request_data.parameters if request_data else {}
                    if self.hold_next_ack and url.endswith("/answerCallbackQuery"):
                        self.hold_next_ack = False
                        self.ack_held.set()
                        await self.release_ack.wait()
                    if (
                        self.reject_next_receipt
                        and url.endswith("/editMessageText")
                        and "сохранена и применена" in fields.get("text", "")
                    ):
                        self.reject_next_receipt = False
                        return (
                            400,
                            b'{"ok":false,"error_code":400,"description":"Bad Request: message to edit not found"}',
                        )
                    return await super().do_request(url, method, request_data, *args, **kwargs)

            wire = ManualWire()
            wire.ack_held, wire.release_ack = asyncio.Event(), asyncio.Event()
            app = (
                Application.builder()
                .token("123:local")
                .request(wire)
                .get_updates_request(wire)
                .job_queue(None)
                .updater(None)
                .build()
            )
            commands.register(app)
            callbacks.register(app)
            messages.register(app)
            n = count(10)
            user = {"id": UID, "is_bot": False, "first_name": "Fixture", "language_code": "ru"}

            async def send(value, *, cmd=False):
                i = next(n)
                old = len(wire.out)
                msg = {"message_id": i, "date": 1, "chat": {"id": UID, "type": "private"}, "from": user, "text": value}
                if cmd:
                    msg["entities"] = [{"type": "bot_command", "offset": 0, "length": len(value)}]
                await app.process_update(Update.de_json({"update_id": i, "message": msg}, app.bot))
                await until(lambda: len(wire.out) > old)
                return max(mid for uid, mid in wire.out if uid == UID)

            def issued(mid, prefix):
                keys = [k for k in wire.keyboards[UID, mid] if k == prefix or k.startswith(prefix + ":")]
                assert len(keys) == 1
                return wire.out[UID, mid].copy(), keys[0]

            async def click(button):
                msg, key = button
                i = next(n)
                event = {"id": str(i), "from": user, "chat_instance": "fixture", "message": msg, "data": key}
                await app.process_update(Update.de_json({"update_id": i, "callback_query": event}, app.bot))
                await until(lambda: any(cb == str(i) for cb, _ in wire.acks))
                return next(t for cb, t in wire.acks if cb == str(i))

            async def draft(text):
                hub = await send("/roles", cmd=True)
                await click(issued(hub, "role_create_manual"))
                await until(lambda: any(k.startswith("role_manual_cancel:") for k in wire.keyboards[UID, hub]))
                title = await send(TITLE)
                assert TITLE in wire.out[UID, title]["text"]
                preview = await send(text)
                assert text[:200] in wire.out[UID, preview]["text"]
                return preview, issued(preview, "role_manual_save"), issued(preview, "role_manual_cancel")

            async with app:
                await app.start()
                try:
                    yield wire, draft, click
                finally:
                    await app.stop()
    finally:
        await db_conn.execute(f'DROP OWNED BY "{role}"; DROP ROLE "{role}"')


@pytest.mark.parametrize(
    "case",
    [
        "ordinary",
        "new-chat",
        "legacy",
        "repeat",
        "two-drafts",
        "cancel",
        "peer",
        "rollback",
        "unknown",
        "old-card",
        "cancel-during-ack",
        "save-during-ack",
    ],
)
async def test_manual_role_commit_agrees_with_real_preview_and_settings(db_conn, bot, monkeypatch, case):
    wire, draft, click = bot
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", UID)
    if case != "new-chat":
        await db_conn.execute(
            "INSERT INTO chats(user_id,token_count,system_prompt,thinking_level,context_summary,ltm_enabled) "
            "VALUES($1,$2,'prior','low','summary',false)",
            UID,
            None if case == "legacy" else 31,
        )
        await db_conn.execute("INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','older')", UID)
    if case == "rollback":
        await db_conn.execute("""CREATE FUNCTION reject_manual() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'synthetic deferred failure'; END $$;
            CREATE CONSTRAINT TRIGGER reject_manual_role AFTER INSERT ON user_roles DEFERRABLE INITIALLY DEFERRED
            FOR EACH ROW EXECUTE FUNCTION reject_manual()""")
    sent = []
    if case == "unknown":
        save = cb_roles.save_telegram_manual_role

        async def lose_ack(*a, **kw):
            assert await save(*a, **kw)
            assert await db_conn.fetchval("SELECT system_prompt FROM chats WHERE user_id=$1", UID) == PROMPT
            assert await db_conn.fetchval("SELECT count(*) FROM user_roles WHERE user_id=$1", UID) == 1
            sent.append("committed")
            raise OSError("synthetic lost acknowledgement")

        monkeypatch.setattr(cb_roles, "save_telegram_manual_role", lose_ack)
    before = role_conv_metrics.role_metrics.custom_roles_created
    preview, button, cancel = await draft(PROMPT)
    assert PROMPT not in wire.out[UID, preview]["text"]
    if case == "old-card":
        wire.reject_next_receipt = True
    if case in ("cancel-during-ack", "save-during-ack"):
        wire.hold_next_ack = True
        paused = asyncio.create_task(click(button))
        try:
            await asyncio.wait_for(wire.ack_held.wait(), 5)
            if case == "cancel-during-ack":
                assert "отменено" in await click(cancel)
                await until(lambda: "role_create_manual" in wire.keyboards[UID, preview])
            else:
                await click(button)
            confirmed_card = wire.out[UID, preview]["text"]
        finally:
            wire.release_ack.set()
        await asyncio.wait_for(paused, 5)
        assert wire.out[UID, preview]["text"] == confirmed_card
        assert "данные роли не найдены" not in confirmed_card.lower()
    elif case == "cancel":
        assert "отменено" in await click(cancel)
        assert "устарел" in await click(button)
    else:
        if case == "peer":
            async with db_manager.pool.acquire() as peer:
                async with peer.transaction():
                    await set_user_context(UID, False, conn=peer)
                    pid = await peer.fetchval("SELECT pg_backend_pid()")
                    await peer.execute(
                        "UPDATE chats SET thinking_level='high',context_summary='later' WHERE user_id=$1", UID
                    )
                    await peer.execute(
                        "INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','later')", UID
                    )
                    work = asyncio.create_task(click(button))
                    await until(lambda: bool(state.get_user_state(UID)._interaction_tasks))
                    assert await wait_for_lock(db_conn, pid)
                await work
        else:
            await click(button)
        await until(lambda: not state.get_user_state(UID)._interaction_tasks)
        received = wire.out[UID, preview]["text"]
        if case == "old-card":
            assert "сохранена и применена" not in received
            complete = [
                text
                for kind, chat, _, text in wire.ledger
                if kind == "sendMessage" and chat == UID and "сохранена и применена" in text
            ]
            assert len(complete) == 1 and not wire.reject_next_receipt
            received = complete[0]
            assert "устарел" in await click(button)
        assert ("сохранена и применена" in received) == (case not in ("rollback", "unknown"))
        assert ("подтвердить" in received) == (case in ("rollback", "unknown"))
        if case in ("repeat", "rollback", "unknown"):
            assert "устарел" in await click(button)
            assert wire.out[UID, preview]["text"] == received
        elif case == "two-drafts":
            _, again, _ = await draft("Независимая инструкция.")
            await click(again)
            await until(lambda: not state.get_user_state(UID)._interaction_tasks)
    rows = await db_conn.fetch("SELECT title,prompt FROM user_roles WHERE user_id=$1 ORDER BY id", UID)
    expected = [] if case in ("cancel", "cancel-during-ack", "rollback") else [[TITLE, PROMPT]]
    if case == "two-drafts":
        expected.append([TITLE, "Независимая инструкция."])
    assert [list(row) for row in rows] == expected
    assert await db_conn.fetchval("SELECT system_prompt FROM chats WHERE user_id=$1", UID) == (
        expected[-1][1] if expected else "prior"
    )
    assert role_conv_metrics.role_metrics.custom_roles_created - before == len(expected) - (case == "unknown")
    assert sent == (["committed"] if case == "unknown" else [])
    if case != "new-chat":
        fields = await db_conn.fetchrow(
            "SELECT token_count,thinking_level,context_summary,ltm_enabled FROM chats WHERE user_id=$1", UID
        )
        assert tuple(fields) == (
            0 if case == "legacy" else 31,
            "high" if case == "peer" else "low",
            "later" if case == "peer" else "summary",
            False,
        )
    assert [
        r[0] for r in await db_conn.fetch("SELECT content FROM active_chat_messages WHERE user_id=$1 ORDER BY id", UID)
    ] == ([] if case == "new-chat" else ["older", "later"] if case == "peer" else ["older"])
