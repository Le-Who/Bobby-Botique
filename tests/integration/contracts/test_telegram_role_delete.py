"""The personal role menu must agree with the committed library and current chat instruction."""

import asyncio
from contextlib import asynccontextmanager
from itertools import count
from uuid import uuid4

import asyncpg
import pytest
from telegram import Update
from telegram.ext import Application

from app.database import db_manager, set_user_context
from app.handlers import callbacks, cb_roles, commands
from app.prompt_registry import DEFAULT_ROLES
from tests.integration.contracts.test_group_regular_context import Wire
from tests.integration.contracts.test_role_change_receipts import wait_for_lock

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@asynccontextmanager
async def owner_role_menu(db, url, monkeypatch, uid):
    role = "role_menu_delete_" + uuid4().hex
    await db.execute(f'CREATE ROLE "{role}" NOSUPERUSER NOBYPASSRLS NOLOGIN')
    try:
        await db.execute(
            f'GRANT USAGE ON SCHEMA public TO "{role}"; GRANT SELECT ON users,chats TO "{role}"; '
            f'GRANT UPDATE(system_prompt) ON chats TO "{role}"; GRANT SELECT,DELETE ON user_roles TO "{role}"'
        )

        async def assume_role(conn):
            await conn.execute(f'SET ROLE "{role}"')

        async with asyncpg.create_pool(url, min_size=1, max_size=3, setup=assume_role) as pool:
            assert not await pool.fetchval(
                "SELECT rolsuper OR rolbypassrls OR "
                "has_table_privilege(current_user,'active_chat_messages','SELECT') "
                "FROM pg_roles WHERE rolname=current_user"
            )
            monkeypatch.setattr(db_manager, "pool", pool)
            monkeypatch.setattr(db_manager, "_user_auth_cache", {})
            wire = Wire()
            app = (
                Application.builder()
                .token("123:fixture")
                .request(wire)
                .get_updates_request(wire)
                .job_queue(None)
                .updater(None)
                .build()
            )
            commands.register(app)
            callbacks.register(app)
            who = {"id": uid, "is_bot": False, "first_name": "Fixture"}
            numbers = count(100)

            async def click(mid, action, next_button=None):
                assert action in wire.keyboards[uid, mid]
                n = next(numbers)
                query = {
                    "id": str(n),
                    "chat_instance": "fixture",
                    "from": who,
                    "data": action,
                    "message": wire.out[uid, mid],
                }
                await app.process_update(Update.de_json({"update_id": n, "callback_query": query}, app.bot))
                async with asyncio.timeout(5):
                    while not any(cb == str(n) for cb, _ in wire.acks) or (
                        next_button and next_button not in wire.keyboards.get((uid, mid), ())
                    ):
                        await asyncio.sleep(0.001)
                return next(text for cb, text in wire.acks if cb == str(n))

            async with app:
                msg = {
                    "message_id": 10,
                    "date": 1,
                    "from": who,
                    "chat": {"id": uid, "type": "private"},
                    "text": "/roles",
                    "entities": [{"offset": 0, "length": 6, "type": "bot_command"}],
                }
                await app.start()
                try:
                    await app.process_update(Update.de_json({"update_id": 10, "message": msg}, app.bot))
                    mid = next(mid for owner, mid in wire.out if owner == uid)
                    yield wire, mid, click
                finally:
                    await app.stop()
    finally:
        await db.execute(f'DROP OWNED BY "{role}"; DROP ROLE "{role}"')


@pytest.mark.parametrize(
    "case",
    [
        "active",
        "inactive",
        "older-copy",
        "newer-copy",
        "builtin",
        "legacy",
        "cancel",
        "rollback",
        "lost-ack",
        "new-prompt",
        "already-removed",
        "refresh-failure",
    ],
)
async def test_telegram_role_delete_owns_only_the_visible_current_role(
    case, db_conn, contract_database_url, monkeypatch
):
    uid = 986247
    prompt = next(iter(DEFAULT_ROLES.values()))["prompt"] if case == "builtin" else "Prompt of a saved role."
    active = "An independent instruction." if case == "inactive" else prompt
    initial_tokens = None if case == "legacy" else 31
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", uid)
    await db_conn.execute(
        """INSERT INTO chats(user_id,token_count,system_prompt,model,thinking_level,search_enabled,context_summary)
           VALUES($1,$2,$3,'chosen','high',true,'summary')""",
        uid,
        initial_tokens,
        active,
    )
    await db_conn.execute("INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','kept')", uid)
    first, second = [
        await db_conn.fetchval(
            "INSERT INTO user_roles(user_id,title,prompt,created_at) VALUES($1,$2,$3,to_timestamp(17)) RETURNING id",
            uid,
            title,
            prompt if i == 0 or case in ("older-copy", "newer-copy") else "Another role.",
        )
        for i, title in enumerate(("First", "Second"))
    ]
    selected = second if case == "newer-copy" else first
    if case == "rollback":
        await db_conn.execute(
            """CREATE FUNCTION fail_role_commit() RETURNS trigger LANGUAGE plpgsql AS $$
                 BEGIN RAISE EXCEPTION 'synthetic deferred check' USING ERRCODE='23514'; END; $$;
               CREATE CONSTRAINT TRIGGER reject_role_deletion AFTER DELETE ON user_roles
                 DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION fail_role_commit()"""
        )
    lost = []
    if case == "lost-ack":
        remove = cb_roles.delete_telegram_role

        async def lose_response(role_id, user_id):
            assert await remove(role_id, user_id)
            assert not await db_conn.fetchval("SELECT EXISTS(SELECT FROM user_roles WHERE id=$1)", role_id)
            lost.append(True)
            raise OSError("simulated lost commit acknowledgement")

        monkeypatch.setattr(cb_roles, "delete_telegram_role", lose_response)
    async with owner_role_menu(db_conn, contract_database_url, monkeypatch, uid) as (wire, mid, click):
        await click(mid, "role_nav:my_roles", f"role_detail:user_role:{selected}")
        await click(mid, f"role_detail:user_role:{selected}")
        shown_active = "АКТИВНА" in wire.out[uid, mid]["text"]
        assert shown_active == (case not in ("inactive", "older-copy", "builtin", "legacy"))
        await click(mid, f"role_delete_ask:{selected}")
        if case == "cancel":
            assert await click(mid, f"role_delete_cancel:{selected}") is None
        else:
            if case == "new-prompt":
                # Current owner commits a replacement while the actual delete is queued on this chat tuple.
                async with db_manager.pool.acquire() as peer:
                    async with peer.transaction():
                        await set_user_context(uid, False, conn=peer)
                        pid = await peer.fetchval("SELECT pg_backend_pid()")
                        await peer.execute(
                            "UPDATE chats SET system_prompt='Use new instructions.' WHERE user_id=$1", uid
                        )
                        pending = asyncio.create_task(click(mid, f"role_delete_confirm:{selected}"))
                        blocked = await wait_for_lock(db_conn, pid)
                    answer = await asyncio.wait_for(pending, 5)
                    assert blocked
            else:
                if case == "already-removed":
                    assert await cb_roles.delete_telegram_role(selected, uid)
                elif case == "refresh-failure":

                    async def failed_refresh(*args, **kwargs):
                        raise ConnectionError("synthetic refresh error after commit")

                    monkeypatch.setattr(cb_roles.menus, "get_roles_menu_content", failed_refresh)
                answer = await click(mid, f"role_delete_confirm:{selected}")
            if case in ("lost-ack", "rollback"):
                assert "подтвердить" in answer
            elif case == "already-removed":
                assert answer == "Роль уже удалена или недоступна."
            else:
                assert answer == "🗑️ Роль удалена."
                if case != "refresh-failure":
                    assert f"role_detail:user_role:{selected}" not in wire.keyboards[uid, mid]
    should_delete = case not in ("rollback", "cancel")
    assert lost == ([True] if case == "lost-ack" else [])
    assert await db_conn.fetchval("SELECT EXISTS(SELECT FROM user_roles WHERE id=$1)", selected) == (not should_delete)
    assert await db_conn.fetchval("SELECT count(*) FROM user_roles WHERE user_id=$1", uid) == 2 - int(should_delete)
    saved = await db_conn.fetchrow(
        "SELECT system_prompt,token_count,model,thinking_level,search_enabled,context_summary FROM chats WHERE user_id=$1",
        uid,
    )
    expected = "Use new instructions." if case == "new-prompt" else None if shown_active and should_delete else active
    assert tuple(saved) == (expected, initial_tokens, "chosen", "high", True, "summary")
    assert await db_conn.fetchval("SELECT content FROM active_chat_messages WHERE user_id=$1", uid) == "kept"
