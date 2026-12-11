"""Real Telegram dispatch and real commits; the Bot API wire is the only substituted transport."""

import asyncio
from uuid import uuid4

import asyncpg
import pytest
from telegram import Update
from telegram.ext import Application

from app.database import db_manager
from app.handlers import callbacks, commands
from tests.integration.contracts.test_role_change_receipts import wait_for_lock
from tests.integration.contracts.test_telegram_settings_reads import MenuWire

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

UID = 812345


@pytest.fixture
async def control(monkeypatch):
    completed = asyncio.Event()

    class Wire(MenuWire):
        async def do_request(self, url, method, *args, **kwargs):
            out = await super().do_request(url, method, *args, **kwargs)
            if url.rsplit("/", 1)[-1] in {"sendMessage", "answerCallbackQuery"}:
                completed.set()
            return out

    wire = Wire()
    app = (
        Application.builder()
        .token("1:synthetic")
        .updater(None)
        .job_queue(None)
        .request(wire)
        .get_updates_request(wire)
        .build()
    )
    commands.register(app)
    callbacks.register(app)
    monkeypatch.setattr(db_manager, "_user_auth_cache", {})

    async def issue(kind, uid=UID):
        u = {"id": uid, "is_bot": False, "first_name": "Synthetic", "language_code": "ru"}
        m = {"date": 1, "message_id": 55, "from": u, "chat": {"id": uid, "type": "private"}}
        if kind == "button":
            body = {
                "callback_query": {
                    "id": "fixture",
                    "chat_instance": "test",
                    "data": "toggle_search",
                    "from": u,
                    "message": {**m, "text": "menu"},
                }
            }
        else:
            body = {"message": {**m, "text": "/res", "entities": [{"type": "bot_command", "offset": 0, "length": 4}]}}
        completed.clear()
        wire.calls.clear()
        await app.process_update(Update.de_json({"update_id": 77, **body}, app.bot))
        await asyncio.wait_for(completed.wait(), 3)
        return list(wire.calls)

    async with app:
        await app.start()
        try:
            yield issue
        finally:
            await app.stop()


async def seed(conn, uid=UID):
    await conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", uid)
    await conn.execute(
        """INSERT INTO chats(user_id,model,token_count,thinking_level,system_prompt,search_enabled)
                          VALUES($1,'old-model',37,'medium','old-prompt',false)""",
        uid,
    )
    await conn.execute(
        "INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','preserve history')", uid
    )


@pytest.mark.parametrize("kind", ["button", "command"])
async def test_atomic_toggle_does_not_overwrite_an_interleaved_setting(kind, db_conn, contract_pool, control):
    await seed(db_conn)
    async with contract_pool.acquire() as other, other.transaction():
        await other.execute(
            """UPDATE chats SET model='fresh-model',system_prompt='fresh-prompt',thinking_level='high',token_count=56
                               WHERE user_id=$1""",
            UID,
        )
        pid = await other.fetchval("SELECT pg_backend_pid()")
        pending = asyncio.create_task(control(kind))
        acquired = await wait_for_lock(db_conn, pid)
    calls = await pending
    assert acquired
    assert [name for name, _ in calls] == (
        ["editMessageText", "answerCallbackQuery"] if kind == "button" else ["sendMessage"]
    )
    row = await db_conn.fetchrow(
        """SELECT search_enabled,thinking_level,token_count,model,system_prompt FROM chats WHERE user_id=$1""", UID
    )
    assert tuple(row) == (True, "high", 56, "fresh-model", "fresh-prompt")
    assert (
        await db_conn.fetchval("SELECT content FROM active_chat_messages WHERE user_id=$1", UID) == "preserve history"
    )
    if kind == "button":
        assert (
            "fresh-model" in calls[0][1]["text"]
            and "fresh-prompt" in calls[0][1]["text"]
            and "🟢" in calls[0][1]["text"]
        )
        assert "old-model" not in calls[0][1]["text"] and "old-prompt" not in calls[0][1]["text"]
    else:
        assert "ВКЛЮЧЕН" in calls[0][1]["text"]


@pytest.mark.parametrize("kind", ["button", "command"])
async def test_refused_or_rolled_back_toggle_does_not_claim_success(kind, db_conn, control):
    await seed(db_conn)
    await db_conn.execute("UPDATE chats SET private_data_blocked=true WHERE user_id=$1", UID)
    for failure in ("blocked", "blocked_legacy", "commit"):
        if failure == "blocked_legacy":
            await db_conn.execute("UPDATE chats SET token_count=NULL WHERE user_id=$1", UID)
        elif failure == "commit":
            await db_conn.execute("UPDATE chats SET private_data_blocked=false,token_count=0 WHERE user_id=$1", UID)
            await db_conn.execute("""CREATE FUNCTION refuse_search_test() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN RAISE EXCEPTION 'synthetic deferred failure'; END $$""")
            await db_conn.execute("""CREATE CONSTRAINT TRIGGER search_refusal AFTER UPDATE ON chats
                DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION refuse_search_test()""")
        calls = await control(kind)
        assert [name for name, _ in calls] == (["answerCallbackQuery"] if kind == "button" else ["sendMessage"])
        assert "ВКЛЮЧЕН" not in calls[0][1]["text"] and "Не удалось" in calls[0][1]["text"]
        if kind == "button":
            assert calls[0][1]["show_alert"] is True
        assert not await db_conn.fetchval("SELECT search_enabled FROM chats WHERE user_id=$1", UID)


async def test_both_search_controls_work_without_history_privileges(
    db_conn, contract_database_url, monkeypatch, control
):
    uid = UID + 1
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", uid)
    role = "search_toggle_" + uuid4().hex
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
            first = await control("button", uid)
            assert [name for name, _ in first] == ["editMessageText", "answerCallbackQuery"] and "🟢" in first[0][1][
                "text"
            ]
            assert await db_conn.fetchval("SELECT search_enabled FROM chats WHERE user_id=$1", uid)
            second = await control("command", uid)
            assert [name for name, _ in second] == ["sendMessage"] and "ВЫКЛЮЧЕН" in second[0][1]["text"]
            assert not await db_conn.fetchval("SELECT search_enabled FROM chats WHERE user_id=$1", uid)
    finally:
        await db_conn.execute(f'DROP OWNED BY "{role}"')
        await db_conn.execute(f'DROP ROLE "{role}"')


@pytest.mark.parametrize("first", [False, True])
async def test_two_real_toggles_change_parity_twice_including_contended_first_insert(db_conn, contract_pool, first):
    from app.repos.chats import toggle_search_preference

    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", UID)
    if not first:
        await db_conn.execute("INSERT INTO chats(user_id,search_enabled) VALUES($1,NULL)", UID)
    async with contract_pool.acquire() as rival, rival.transaction():
        if first:
            await rival.execute("INSERT INTO chats(user_id,search_enabled) VALUES($1,NULL)", UID)
        else:
            await rival.execute("SELECT user_id FROM chats WHERE user_id=$1 FOR UPDATE", UID)
        pid = await rival.fetchval("SELECT pg_backend_pid()")
        pending = [asyncio.create_task(toggle_search_preference(UID)) for _ in range(2)]
        assert await wait_for_lock(db_conn, pid)
    states = await asyncio.gather(*pending)
    assert all(s is not None for s in states) and sorted(s.search_enabled for s in states) == [False, True]
    assert not await db_conn.fetchval("SELECT search_enabled FROM chats WHERE user_id=$1", UID)


@pytest.mark.parametrize("kind", ["button", "command"])
async def test_lost_ack_changes_search_once_and_reports_uncertainty(kind, db_conn, contract_pool, monkeypatch, control):
    from contextlib import asynccontextmanager

    from app.errors import DatabaseConnectionError
    from app.i18n import t

    await seed(db_conn)
    after_commit = []

    class LostAck:
        _closed = False

        @asynccontextmanager
        async def acquire(self):
            async with contract_pool.acquire() as conn:
                yield conn
            if await db_conn.fetchval("SELECT search_enabled FROM chats WHERE user_id=$1", UID):
                after_commit.append(True)
                raise DatabaseConnectionError("synthetic acknowledgement loss")

    monkeypatch.setattr(db_manager, "pool", LostAck())
    calls = await control(kind)
    assert after_commit == [True]
    assert [name for name, _ in calls] == (["answerCallbackQuery"] if kind == "button" else ["sendMessage"])
    assert calls[0][1]["text"] == t("search.unconfirmed", "ru")
    assert await db_conn.fetchval("SELECT search_enabled FROM chats WHERE user_id=$1", UID)


async def test_busy_check_is_specific_to_the_callback(db_conn, control, monkeypatch):
    from app import state

    await seed(db_conn)
    async with state.get_user_lock(UID):
        calls = await control("button")
        assert [name for name, _ in calls] == ["answerCallbackQuery"] and calls[0][1]["show_alert"] is True
        assert not await db_conn.fetchval("SELECT search_enabled FROM chats WHERE user_id=$1", UID)
        calls = await control("command")
        assert [name for name, _ in calls] == ["sendMessage"] and "ВКЛЮЧЕН" in calls[0][1]["text"]
        assert await db_conn.fetchval("SELECT search_enabled FROM chats WHERE user_id=$1", UID)
    await db_conn.execute("UPDATE users SET is_authorized=0 WHERE user_id=$1", UID)
    monkeypatch.setattr(db_manager, "_user_auth_cache", {UID: True})
    for kind in ("button", "command"):
        calls = await control(kind)
        assert "Не удалось" in calls[-1][1]["text"] and "ВЫКЛЮЧЕН" not in calls[-1][1]["text"]
        assert await db_conn.fetchval("SELECT search_enabled FROM chats WHERE user_id=$1", UID)


@pytest.mark.parametrize("kind", ["button", "command"])
@pytest.mark.parametrize("model,physical_search", [("legacy-model", True), (None, None), ("", False)])
async def test_visible_legacy_default_turns_on_before_normal_toggle_without_losing_preferences(
    kind, model, physical_search, db_conn, control
):
    from app.repos.chats import _default_model

    await seed(db_conn)
    await db_conn.execute(
        """UPDATE chats SET token_count=NULL,model=$2,search_enabled=$3,ltm_enabled=false,
                             thinking_level='high',temperature=0.7,tts_temperature=0.3,context_summary='saved summary'
                             WHERE user_id=$1""",
        UID,
        model,
        physical_search,
    )
    unchanged = "SELECT to_jsonb(c)-ARRAY['model','search_enabled','token_count'] FROM chats c WHERE user_id=$1"
    before = await db_conn.fetchval(unchanged, UID)
    for desired in (True, False):
        messages = await control(kind)
        sql = "SELECT token_count,search_enabled,model FROM chats WHERE user_id=$1"
        assert tuple(await db_conn.fetchrow(sql, UID)) == (0, desired, model or _default_model())
        assert await db_conn.fetchval(unchanged, UID) == before
        assert (
            await db_conn.fetchval("SELECT content FROM active_chat_messages WHERE user_id=$1", UID)
            == "preserve history"
        )
        if kind == "button":
            assert [n for n, _ in messages] == ["editMessageText", "answerCallbackQuery"]
            text = messages[0][1]["text"]
            assert (model or _default_model()) in text and "old-prompt" in text and ("🟢" if desired else "🔴") in text
        else:
            assert [n for n, _ in messages] == ["sendMessage"]
            assert ("ВКЛЮЧЕН" if desired else "ВЫКЛЮЧЕН") in messages[0][1]["text"]


@pytest.mark.parametrize("kind", ["button", "command"])
@pytest.mark.parametrize("change", ["replaced", "ltm_off"])
async def test_search_control_cannot_follow_a_replacement_generation(kind, change, db_conn, contract_pool, control):
    from app.i18n import t

    await seed(db_conn)
    epoch = await db_conn.fetchval("SELECT memory_epoch FROM chats WHERE user_id=$1", UID)
    async with contract_pool.acquire() as other, other.transaction():
        if change == "replaced":
            await other.execute("DELETE FROM chats WHERE user_id=$1", UID)
            await other.execute(
                "INSERT INTO chats(user_id,model,search_enabled,thinking_level) VALUES($1,'other-generation',false,'low')",
                UID,
            )
        else:
            await other.execute("UPDATE chats SET ltm_enabled=false WHERE user_id=$1", UID)
        pid = await other.fetchval("SELECT pg_backend_pid()")
        pending = asyncio.create_task(control(kind))
        blocked = await wait_for_lock(db_conn, pid)
    calls = await pending
    assert blocked
    assert [m for m, _ in calls] == (["answerCallbackQuery"] if kind == "button" else ["sendMessage"])
    assert calls[0][1]["text"] == t("search.unconfirmed", "ru")
    row = await db_conn.fetchrow(
        "SELECT memory_epoch,model,thinking_level,search_enabled FROM chats WHERE user_id=$1", UID
    )
    assert row["memory_epoch"] != epoch and row["search_enabled"] is False
    assert (row["model"], row["thinking_level"]) == (
        ("other-generation", "low") if change == "replaced" else ("old-model", "medium")
    )


async def test_cancelled_command_waiting_for_writer_does_not_commit_or_replay(db_conn, contract_pool, control):
    await seed(db_conn)
    async with contract_pool.acquire() as other, other.transaction():
        await other.execute("SELECT user_id FROM chats WHERE user_id=$1 FOR UPDATE", UID)
        pid = await other.fetchval("SELECT pg_backend_pid()")
        pending = asyncio.create_task(control("command"))
        assert await wait_for_lock(db_conn, pid)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    assert await db_conn.fetchval("SELECT search_enabled FROM chats WHERE user_id=$1", UID) is False


async def test_cancellation_after_sql_but_before_commit_rolls_back_search(db_conn, monkeypatch, control):
    from app.repos import chats

    await seed(db_conn)
    pending_commit = asyncio.Event()

    async def pause_before_commit(*, conn, raise_on_error):
        assert raise_on_error and await conn.fetchval("SELECT search_enabled FROM chats WHERE user_id=$1", UID)
        pending_commit.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(chats, "clear_user_context", pause_before_commit)
    pending = asyncio.create_task(control("command"))
    await asyncio.wait_for(pending_commit.wait(), 3)
    assert await db_conn.fetchval("SELECT search_enabled FROM chats WHERE user_id=$1", UID) is False
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert await db_conn.fetchval("SELECT search_enabled FROM chats WHERE user_id=$1", UID) is False
