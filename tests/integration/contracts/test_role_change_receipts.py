"""Apply/Clear receipts describe committed state; authorization and generation checks are never UI guesses."""

import asyncio
from uuid import uuid4

import asyncpg
import pytest
from telegram import Update
from telegram.ext import Application, CallbackQueryHandler

from app.database import db_manager
from app.handlers import cb_roles
from app.metrics import role_conv_metrics
from app.prompt_registry import DEFAULT_ROLES
from tests.test_inline_retry_dispatch import CallbackTransport

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
KEY, BUILTIN = next(iter(DEFAULT_ROLES.items()))


@pytest.fixture
async def click_role():
    wire = CallbackTransport()
    wire.release.set()
    app = (
        Application.builder()
        .token("123:fixture")
        .request(wire)
        .get_updates_request(wire)
        .updater(None)
        .job_queue(None)
        .build()
    )
    app.add_handler(CallbackQueryHandler(cb_roles.role_apply_callback, pattern="^role_apply:"))
    app.add_handler(CallbackQueryHandler(cb_roles.role_clear_callback, pattern="^role_clear$"))

    async def click(uid, key):
        user = {"id": uid, "first_name": "Fixture", "is_bot": False}
        msg = {"date": 1, "message_id": 8, "chat": {"id": uid, "type": "private"}, "text": "roles"}
        body = {"id": "click", "from": user, "chat_instance": "fixture", "data": key, "message": msg}
        wire.calls.clear()
        await app.process_update(Update.de_json({"update_id": 13, "callback_query": body}, app.bot))
        answers = [fields.get("text", "") for name, fields in wire.calls if name == "answerCallbackQuery"]
        assert len(answers) == 1, wire.calls
        return answers[0], [fields["text"] for name, fields in wire.calls if name == "editMessageText"]

    async with app:
        yield click


async def seed(db, uid, prompt, *, authorized=1, blocked=False):
    await db.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,$2)", uid, authorized)
    await db.execute(
        """INSERT INTO chats(user_id,token_count,system_prompt,private_data_blocked,search_enabled,context_summary)
           VALUES($1,17,$2,$3,true,'preserve')""",
        uid,
        prompt,
        blocked,
    )
    await db.execute("INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','preserve history')", uid)


@pytest.mark.parametrize("action", ["apply", "clear"])
@pytest.mark.parametrize("result", ["changed", "unchanged", "blocked", "failed_commit"])
async def test_role_receipt_matches_durable_commit(click_role, db_conn, action, result):
    uid = 720041
    desired = BUILTIN["prompt"] if action == "apply" else None
    initial = desired if result == "unchanged" else "original"
    await seed(db_conn, uid, initial, blocked=result == "blocked")
    if result == "failed_commit":
        await db_conn.execute("""CREATE FUNCTION test_role_rollback() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'synthetic commit rejection'; END $$""")
        await db_conn.execute("""CREATE CONSTRAINT TRIGGER test_role_failure AFTER UPDATE ON chats
            DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION test_role_rollback()""")

    def counter():
        m = role_conv_metrics.role_metrics
        return m.role_applications.get(KEY, 0) if action == "apply" else m.role_clears

    previous = counter()
    answer, edits = await click_role(uid, f"role_apply:{KEY}" if action == "apply" else "role_clear")
    row = await db_conn.fetchrow(
        "SELECT system_prompt, search_enabled, context_summary FROM chats WHERE user_id=$1", uid
    )
    assert tuple(row) == (desired if result in {"changed", "unchanged"} else initial, True, "preserve")
    assert (
        await db_conn.fetchval("SELECT content FROM active_chat_messages WHERE user_id=$1", uid) == "preserve history"
    )
    assert counter() - previous == int(result == "changed")
    if result in {"changed", "unchanged"}:
        assert len(edits) == 1 and (BUILTIN["title"] if action == "apply" else "Базовая") in edits[0]
        assert ("уже" in answer.casefold()) == (result == "unchanged")
        if result == "changed":
            assert ("применена" if action == "apply" else "сброшена") in answer
    else:
        assert not edits
        assert ("подтвердить" if result == "failed_commit" else "нельзя") in answer


async def test_role_selection_protects_owners_and_initializes_only_the_selected_prompt(click_role, db_conn):
    uid, other, denied = 720042, 720043, 720044
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", uid)
    await seed(db_conn, other, "foreign remains")
    await seed(db_conn, denied, "not enabled", authorized=0)
    own = await db_conn.fetchval(
        "INSERT INTO user_roles(user_id,title,prompt) VALUES($1,'Mine','mine') RETURNING id", uid
    )
    foreign = await db_conn.fetchval(
        "INSERT INTO user_roles(user_id,title,prompt) VALUES($1,'Other','foreign role') RETURNING id", other
    )
    missing, edits = await click_role(uid, f"role_apply:user_role:{foreign}")
    assert "не найдена" in missing and not edits
    assert not await db_conn.fetchval("SELECT EXISTS (SELECT FROM chats WHERE user_id=$1)", uid)
    denied_answer, edits = await click_role(denied, "role_clear")
    assert "нельзя" in denied_answer and not edits
    answer, edits = await click_role(uid, f"role_apply:user_role:{own}")
    assert "применена" in answer and "Mine" in edits[0]
    assert dict(
        await db_conn.fetch("SELECT user_id,system_prompt FROM chats WHERE user_id=ANY($1)", [uid, other, denied])
    ) == {
        uid: "mine",
        other: "foreign remains",
        denied: "not enabled",
    }


async def wait_for_lock(db, pid):
    for _ in range(200):
        if await db.fetchval(
            """SELECT EXISTS (SELECT FROM pg_stat_activity WHERE datname=current_database()
                                AND $1::integer=ANY(pg_blocking_pids(pid)))""",
            pid,
        ):
            return True
        await asyncio.sleep(0.01)
    return False


async def test_role_change_keeps_a_concurrently_saved_preference(click_role, db_conn, contract_pool):
    uid = 720045
    await seed(db_conn, uid, "original")
    async with contract_pool.acquire() as writer:
        async with writer.transaction():
            pid = await writer.fetchval("SELECT pg_backend_pid()")
            await writer.execute(
                "UPDATE chats SET search_enabled=false, context_summary='parallel' WHERE user_id=$1", uid
            )
            pending = asyncio.create_task(click_role(uid, f"role_apply:{KEY}"))
            saw_lock = await wait_for_lock(db_conn, pid)
            # Normal chat saves lock chats, then also update the owner's non-key fields.
            await writer.execute("UPDATE users SET is_deep_dive=is_deep_dive WHERE user_id=$1", uid)
        answer, edits = await asyncio.wait_for(pending, 5)
    assert saw_lock and "применена" in answer and len(edits) == 1
    assert tuple(
        await db_conn.fetchrow("SELECT system_prompt, search_enabled, context_summary FROM chats WHERE user_id=$1", uid)
    ) == (BUILTIN["prompt"], False, "parallel")


@pytest.mark.parametrize("blocked", [False, True])
async def test_concurrent_first_chat_uses_committed_metadata(click_role, db_conn, contract_pool, blocked):
    uid = 720046
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", uid)
    async with contract_pool.acquire() as init:
        async with init.transaction():
            await init.execute(
                """INSERT INTO chats(user_id,model,token_count,system_prompt,private_data_blocked,search_enabled)
                                VALUES($1,'chosen',37,'prior',$2,true)""",
                uid,
                blocked,
            )
            pid = await init.fetchval("SELECT pg_backend_pid()")
            pending = asyncio.create_task(click_role(uid, f"role_apply:{KEY}"))
            saw_lock = await wait_for_lock(db_conn, pid)
        answer, edits = await asyncio.wait_for(pending, 5)
    assert saw_lock
    assert tuple(
        await db_conn.fetchrow("SELECT model,token_count,system_prompt,search_enabled FROM chats WHERE user_id=$1", uid)
    ) == ("chosen", 37, "prior" if blocked else BUILTIN["prompt"], True)
    assert ("нельзя" in answer and not edits) if blocked else ("применена" in answer and len(edits) == 1)


@pytest.mark.parametrize("action", ["apply", "clear"])
async def test_legacy_role_choice_preserves_other_stored_preferences(click_role, db_conn, action):
    uid = 720047
    await seed(db_conn, uid, "hidden legacy prompt")
    await db_conn.execute("UPDATE chats SET token_count=NULL,model='chosen' WHERE user_id=$1", uid)
    answer, edits = await click_role(uid, f"role_apply:{KEY}" if action == "apply" else "role_clear")
    assert ("применена" in answer if action == "apply" else "уже" in answer) and len(edits) == 1
    assert tuple(
        await db_conn.fetchrow(
            "SELECT model,token_count,system_prompt,search_enabled,context_summary FROM chats WHERE user_id=$1", uid
        )
    ) == ("chosen", 0, BUILTIN["prompt"] if action == "apply" else None, True, "preserve")


async def test_lost_ack_after_commit_does_not_assert_noncommit_or_retry(click_role, db_conn, monkeypatch):
    from app.repos.chats import set_chat_role

    uid = 720048
    await seed(db_conn, uid, "original")
    calls = []

    async def lose_committed_response(*args):
        calls.append(await set_chat_role(*args))
        raise ConnectionError("synthetic post-commit reply loss")

    monkeypatch.setattr(cb_roles, "set_chat_role", lose_committed_response)
    answer, edits = await click_role(uid, f"role_apply:{KEY}")
    assert len(calls) == 1 and calls[0][0] == "changed" and not edits
    assert (
        "подтвердить" in answer
        and await db_conn.fetchval("SELECT system_prompt FROM chats WHERE user_id=$1", uid) == BUILTIN["prompt"]
    )


async def test_apply_clear_do_not_need_private_history_access(click_role, db_conn, contract_database_url, monkeypatch):
    uid, other = 720049, 720050
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1),($2,1)", uid, other)
    own = await db_conn.fetchval(
        "INSERT INTO user_roles(user_id,title,prompt) VALUES($1,'Mine','mine') RETURNING id", uid
    )
    foreign = await db_conn.fetchval(
        "INSERT INTO user_roles(user_id,title,prompt) VALUES($1,'Other','foreign') RETURNING id", other
    )
    role = "prompt_writer_" + uuid4().hex
    await db_conn.execute(f'CREATE ROLE "{role}" NOSUPERUSER NOBYPASSRLS NOLOGIN')
    try:
        await db_conn.execute(f'GRANT USAGE ON SCHEMA public TO "{role}"')
        await db_conn.execute(f'GRANT SELECT,UPDATE ON users TO "{role}"')
        await db_conn.execute(f'GRANT SELECT,INSERT,UPDATE ON chats TO "{role}"')
        await db_conn.execute(f'GRANT SELECT ON user_roles TO "{role}"')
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
            answer, edits = await click_role(uid, f"role_apply:user_role:{foreign}")
            assert "не найдена" in answer and not edits
            answer, edits = await click_role(uid, f"role_apply:user_role:{own}")
            assert "применена" in answer and "Mine" in edits[0]
            assert await db_conn.fetchval("SELECT system_prompt FROM chats WHERE user_id=$1", uid) == "mine"
            answer, edits = await click_role(uid, "role_clear")
            assert "сброшена" in answer and "Базовая" in edits[0]
            assert dict(
                await db_conn.fetch("SELECT user_id,system_prompt FROM chats WHERE user_id=ANY($1)", [uid, other])
            ) == {uid: None}
    finally:
        await db_conn.execute(f'DROP OWNED BY "{role}"')
        await db_conn.execute(f'DROP ROLE "{role}"')
