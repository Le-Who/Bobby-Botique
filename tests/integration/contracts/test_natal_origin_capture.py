"""An explicit report uses its own account generation, not conversation history or the LTM switch."""

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import asyncpg
import pytest
from telegram import Update
from telegram.ext import CommandHandler

from app import web_miniapp
from app.database import db_manager
from app.handlers import natal_chart
from app.repos import chats
from app.web import quart_app
from tests.factories import make_valid_init_data
from tests.integration.contracts.test_telegram_settings_reads import MenuWire, make_application

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
OWNER, NEIGHBOUR = 940193, 940194
TOKEN = "123:synthetic"


@pytest.fixture
def client(monkeypatch):
    db_manager._user_auth_cache.pop(OWNER, None)
    db_manager._user_auth_cache.pop(NEIGHBOUR, None)
    cfg = SimpleNamespace(
        TELEGRAM_BOT_TOKEN=TOKEN, NATAL_REPORTS_ENABLED=True, WEBAPP_BASE_URL="https://example.invalid"
    )
    monkeypatch.setattr(web_miniapp, "settings", cfg)
    monkeypatch.setattr("app.config.settings", cfg)
    monkeypatch.setattr(web_miniapp, "get_bot", lambda: object())
    scheduled, observed, history = [], [], []
    monkeypatch.setattr(web_miniapp, "submit_task", scheduled.append)

    async def local_sink(bot, uid, birth, url, epoch):
        observed.append((uid, birth.birth_date, epoch))

    monkeypatch.setattr(web_miniapp, "_build_and_send_natal_report_leased", local_sink)
    execute = chats.db_query

    async def observe(statement, args=None, **kw):
        rows = await execute(statement, args, **kw)
        if args == (OWNER,) and "jsonb_agg" in statement and "active_chat_messages" in statement:
            history.append(len(rows[0]["messages"]) if rows else 0)
        return rows

    monkeypatch.setattr(chats, "db_query", observe)

    async def post(owner=OWNER):
        return await quart_app.test_client().post(
            "/webapp/api/natal/submit",
            headers={"Authorization": "tma " + make_valid_init_data(TOKEN, owner)},
            json={"birth_date": "2000-01-01", "report_type": "destiny_matrix"},
        )

    yield SimpleNamespace(post=post, scheduled=scheduled, observed=observed, history=history)
    for coro in scheduled:
        coro.close()
    db_manager._user_auth_cache.pop(OWNER, None)
    db_manager._user_auth_cache.pop(NEIGHBOUR, None)


async def seed(conn, profile):
    await conn.execute(
        "INSERT INTO users(user_id,is_authorized) VALUES($1,$2),($3,1)",
        OWNER,
        int(profile != "unauthorized"),
        NEIGHBOUR,
    )
    await conn.execute("INSERT INTO chats(user_id,system_prompt) VALUES($1,'neighbour')", NEIGHBOUR)
    if profile.startswith("fresh") or profile == "unauthorized":
        return None
    stamp = await conn.fetchval(
        """INSERT INTO chats(user_id,token_count,memory_epoch,ltm_enabled,private_data_blocked)
           VALUES($1,$2,$3,false,$4) RETURNING memory_epoch""",
        OWNER,
        None if profile.startswith("legacy") else 1,
        0 if profile == "legacy-zero" else 290,
        profile == "blocked",
    )
    await conn.execute(
        """INSERT INTO active_chat_messages(user_id,role,content)
                          SELECT $1,'user','synthetic note ' || i FROM generate_series(1,127)i""",
        OWNER,
    )
    return stamp


async def replace_owner(conn, *, initialize=True):
    await conn.execute("DELETE FROM users WHERE user_id=$1", OWNER)
    await conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", OWNER)
    if not initialize:
        return None
    return await conn.fetchval("INSERT INTO chats(user_id,ltm_enabled) VALUES($1,false) RETURNING memory_epoch", OWNER)


@pytest.mark.parametrize(
    "profile", ["fresh", "regular", "legacy", "legacy-zero", "blocked", "unauthorized", "stale-worker"]
)
async def test_signed_form_to_actual_delivery_lease(profile, db_conn, client):
    expected = await seed(db_conn, profile)
    response = await client.post()
    if profile in {"blocked", "unauthorized"}:
        assert response.status_code == (403 if profile == "unauthorized" else 409)
        assert not client.scheduled
    else:
        assert (response.status_code, await response.get_json()) == (200, {"ok": True, "status": "accepted"})
        assert len(client.scheduled) == 1
        if profile == "fresh":
            expected = await db_conn.fetchval("SELECT memory_epoch FROM chats WHERE user_id=$1", OWNER)
            assert isinstance(expected, int) and expected > 0
        if profile == "stale-worker":
            assert await replace_owner(db_conn) != expected
        await client.scheduled.pop()
        assert client.observed == ([] if profile == "stale-worker" else [(OWNER, "2000-01-01", expected)])
    assert not await db_conn.fetchval("SELECT count(*) FROM private_data_leases")
    assert await db_conn.fetchval("SELECT system_prompt FROM chats WHERE user_id=$1", NEIGHBOUR) == "neighbour"
    assert not client.history, client.history


@pytest.mark.parametrize(
    ("profile", "operation"),
    [
        ("regular", "replace"),
        ("legacy", "replace"),
        ("legacy-zero", "replace"),
        ("fresh", "replace"),
        ("fresh", "replace-uninitialized"),
        ("regular", "unchanged"),
        ("legacy-zero", "unchanged"),
        ("regular", "block"),
        ("legacy", "rotate"),
    ],
)
async def test_contended_form_preserves_first_observed_generation(profile, operation, db_conn, client):
    original = await seed(db_conn, profile)
    # Use actual separate connections and the same application advisory lock, not patched reads.
    async with db_conn.transaction():
        await db_conn.execute("SELECT pg_advisory_xact_lock($1)", OWNER)
        pid = await db_conn.fetchval("SELECT pg_backend_pid()")
        pending = asyncio.create_task(client.post())
        try:
            async with asyncio.timeout(4):
                while not pending.done() and not await db_conn.fetchval(
                    """SELECT EXISTS (SELECT 1 FROM pg_locks l WHERE l.locktype='advisory'
                    AND l.objid=$1 AND NOT l.granted AND $2=ANY(pg_blocking_pids(l.pid)))""",
                    OWNER,
                    pid,
                ):
                    await asyncio.sleep(0.005)
            assert not pending.done() or original is None
            if operation.startswith("replace"):
                replacement = await replace_owner(db_conn, initialize=operation != "replace-uninitialized")
                assert original != replacement or operation == "replace-uninitialized"
            elif operation == "block":
                await db_conn.execute("UPDATE chats SET private_data_blocked=true WHERE user_id=$1", OWNER)
            elif operation == "rotate":
                await db_conn.execute("UPDATE chats SET ltm_enabled=true WHERE user_id=$1", OWNER)
                rotated = await db_conn.fetchval(
                    "UPDATE chats SET ltm_enabled=false WHERE user_id=$1 RETURNING memory_epoch", OWNER
                )
                assert rotated != original
        except BaseException:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            raise
    response = await asyncio.wait_for(pending, 4)
    for work in list(client.scheduled):
        client.scheduled.remove(work)
        await work
    if operation == "unchanged":
        assert (response.status_code, client.observed) == (200, [(OWNER, "2000-01-01", original)])
    else:
        assert (response.status_code, await response.get_json(), client.observed) == (
            409,
            {"error": "account_unavailable"},
            [],
        )
    assert not client.history, client.history


@pytest.mark.parametrize("barrier", ["after_snapshot_before_origin_read", "after_origin_read"])
@pytest.mark.parametrize("change", ["replace", "fresh_to_created", "fresh_to_fresh", "rotate", "unchanged"])
async def test_scheduling_between_real_sql_operations_cannot_rebind_the_origin(
    db_conn, contract_database_url, client, monkeypatch, barrier, change
):
    original = await seed(db_conn, "fresh" if change.startswith("fresh") else "legacy-zero")
    observed, resume = asyncio.Event(), asyncio.Event()

    class ScheduledConnection(asyncpg.Connection):
        async def fetch(self, query, *args, **kwargs):
            result = await super().fetch(query, *args, **kwargs)
            if (
                barrier == "after_snapshot_before_origin_read"
                and not observed.is_set()
                and "set_config('app.user_id'" in query
                and args == (str(OWNER), "false")
                and await super().fetchval("SHOW transaction_isolation") == "repeatable read"
            ):
                observed.set()
                await resume.wait()
            return result

        async def fetchrow(self, query, *args, **kwargs):
            result = await super().fetchrow(query, *args, **kwargs)
            if barrier == "after_origin_read" and not observed.is_set() and query == chats._SUBMISSION_ORIGIN:
                observed.set()
                await resume.wait()
            return result

    async with asyncpg.create_pool(
        contract_database_url, min_size=1, max_size=3, connection_class=ScheduledConnection
    ) as pool:
        monkeypatch.setattr(db_manager, "pool", pool)
        work = None
        try:
            async with db_conn.transaction():
                if barrier == "after_origin_read":
                    await db_conn.execute("SELECT pg_advisory_xact_lock($1)", OWNER)
                work = asyncio.create_task(client.post())
                await asyncio.wait_for(observed.wait(), 4)
                if barrier == "after_snapshot_before_origin_read":
                    await db_conn.execute("SELECT pg_advisory_xact_lock($1)", OWNER)
                if change in {"replace", "fresh_to_created", "fresh_to_fresh"}:
                    await replace_owner(db_conn, initialize=change != "fresh_to_fresh")
                elif change == "rotate":
                    await db_conn.execute("UPDATE chats SET ltm_enabled=true WHERE user_id=$1", OWNER)
                    await db_conn.execute("UPDATE chats SET ltm_enabled=false WHERE user_id=$1", OWNER)
            resume.set()
            response = await asyncio.wait_for(work, 4)
            while client.scheduled:
                await client.scheduled.pop()
            expected = (200, [(OWNER, "2000-01-01", original)]) if change == "unchanged" else (409, [])
            assert (response.status_code, client.observed) == expected
        finally:
            resume.set()
            if work is not None and not work.done():
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)


async def test_ambiguous_first_signed_request_can_resubmit_under_the_newly_visible_account(db_conn, client):
    assert await seed(db_conn, "fresh") is None
    async with db_conn.transaction():
        await db_conn.execute("LOCK public.chats IN SHARE MODE")
        pending = [asyncio.create_task(client.post()) for _ in range(2)]
        try:
            # Both submissions actually reached competing SQL, rather than one starting after the other.
            async with asyncio.timeout(4):
                while (
                    await db_conn.fetchval(
                        """SELECT count(DISTINCT pid) FROM pg_locks WHERE NOT granted
                       AND (relation='public.chats'::regclass OR (locktype='advisory' AND objid=$1))""",
                        OWNER,
                    )
                    < 2
                ):
                    await asyncio.sleep(0.005)
        except BaseException:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            raise
    responses = await asyncio.wait_for(asyncio.gather(*pending), 4)
    assert sorted(r.status_code for r in responses) == [200, 409]
    denied = next(r for r in responses if r.status_code == 409)
    assert await denied.get_json() == {"error": "account_unavailable"}
    assert len(client.scheduled) == 1  # The rejected form has not queued anything.
    assert (await client.post()).status_code == 200
    assert len(client.scheduled) == 2
    while client.scheduled:
        await client.scheduled.pop()
    epoch = await db_conn.fetchval("SELECT memory_epoch FROM chats WHERE user_id=$1", OWNER)
    assert isinstance(epoch, int) and epoch > 0
    assert client.observed == [(OWNER, "2000-01-01", epoch)] * 2
    assert not client.history


@pytest.mark.parametrize("profile", ["fresh", "regular", "legacy-zero", "blocked"])
async def test_registered_telegram_command_keeps_exact_form_generation(profile, db_conn, client):
    original = await seed(db_conn, profile)
    wire = MenuWire()
    app = make_application(wire)
    app.add_handler(CommandHandler("natal", natal_chart.natal_command))
    msg = {
        "message_id": 80,
        "date": 1,
        "chat": {"id": OWNER, "type": "private"},
        "from": {"id": OWNER, "first_name": "fixture", "is_bot": False},
        "text": "/natal",
        "entities": [{"type": "bot_command", "offset": 0, "length": 6}],
    }
    async with app:
        await app.process_update(Update.de_json({"update_id": 81, "message": msg}, app.bot))
    assert len(wire.calls) == 1 and wire.calls[0][0] == "sendMessage"
    data = app.user_data[OWNER]
    if profile == "blocked":
        assert "natal_memory_epoch" not in data and "Не удалось начать" in wire.calls[0][1]["text"]
    else:
        actual = await db_conn.fetchval("SELECT memory_epoch FROM chats WHERE user_id=$1", OWNER)
        assert data["natal_memory_epoch"] == actual and (original is None or actual == original)
        assert data["natal_flow_message"].chat_id == OWNER
    assert not client.history, client.history


async def test_signed_form_on_minimal_database_role_without_history_or_consent_read(
    db_conn, contract_database_url, client, monkeypatch
):
    await seed(db_conn, "fresh")
    role = f"natal_submit_{uuid4().hex}"
    await db_conn.execute(f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS')
    try:
        await db_conn.execute(f'GRANT USAGE ON SCHEMA public TO "{role}"')
        await db_conn.execute(f'GRANT SELECT(user_id,is_authorized) ON users TO "{role}"')
        await db_conn.execute(
            f'GRANT SELECT(user_id,memory_epoch,private_data_blocked), INSERT(user_id) ON chats TO "{role}"'
        )
        await db_conn.execute(f'GRANT USAGE ON SEQUENCE memory_consent_epoch_seq TO "{role}"')

        async def assume(callback_conn):
            await callback_conn.execute(f'SET ROLE "{role}"')

        async with asyncpg.create_pool(contract_database_url, min_size=1, max_size=2, setup=assume) as restricted:
            assert not await restricted.fetchval(
                """SELECT rolsuper OR rolbypassrls OR has_table_privilege(current_user,'active_chat_messages','SELECT')
                    OR has_column_privilege(current_user,'chats','ltm_enabled','SELECT')
                    OR has_column_privilege(current_user,'chats','system_prompt','SELECT')
                    OR has_column_privilege(current_user,'users','user_id','UPDATE')
                    FROM pg_roles WHERE rolname=current_user"""
            )
            with monkeypatch.context() as m:
                m.setattr(db_manager, "pool", restricted)
                for _ in range(2):
                    assert (await client.post()).status_code == 200
                await db_conn.execute("UPDATE chats SET private_data_blocked=true WHERE user_id=$1", OWNER)
                assert (await client.post()).status_code == 409
        assert len(client.scheduled) == 2
        while client.scheduled:
            await client.scheduled.pop()
        assert not client.observed  # The real delivery lease sees the newer block.
        assert not client.history
    finally:
        await db_conn.execute(f'DROP OWNED BY "{role}"; DROP ROLE "{role}"')
