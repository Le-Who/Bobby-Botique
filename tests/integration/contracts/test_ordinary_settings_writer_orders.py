"""Independent ordering oracle at the public route; resident workers have separate process-local user locks."""

import asyncio
from collections import defaultdict
from contextvars import ContextVar
from types import SimpleNamespace

import asyncpg
import pytest
from quart import Quart

from app import state, web_miniapp
from app.database import db_manager
from app.repos import chats
from app.runtime_settings import store
from app.runtime_settings.live_routes import active_provider, effective_policy_value
from tests.factories import make_valid_init_data

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
UID = 497795
PEER = 497796
MODEL = "gemini-3.5-flash-lite"
LOCKED = "openai-direct/gpt-6-luna"


@pytest.fixture
async def ordered(db_conn, monkeypatch):
    """Give these workers the baseline policy of their own disposable database."""
    runtime = store.RuntimeSettingsStore()
    snapshot = await runtime.get_snapshot(force=True)
    assert not snapshot.degraded and active_provider(snapshot) == "baseline"
    assert effective_policy_value("chat", snapshot) is None
    monkeypatch.setattr(store, "get_snapshot", runtime.get_snapshot)
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1),($2,1)", UID, PEER)
    await db_conn.execute(
        "INSERT INTO chats(user_id,system_prompt,context_summary) VALUES($1,'other prompt','other summary')", PEER
    )
    worker = ContextVar("process", default="A")
    blocked, release = asyncio.Event(), asyncio.Event()
    original = state.cancel_interaction
    locks = defaultdict(asyncio.Lock)

    async def pause(owner, **kwargs):
        await original(owner, **kwargs)
        if worker.get() == "A":
            blocked.set()
            await asyncio.wait_for(release.wait(), 20)

    monkeypatch.setattr(state, "get_user_lock", lambda owner: locks[(worker.get(), owner)])
    monkeypatch.setattr(state, "cancel_interaction", pause)
    monkeypatch.setattr(db_manager, "_user_auth_cache", {})
    monkeypatch.setattr(web_miniapp.settings, "OPENAI_AVAILABLE_MODELS", [LOCKED])
    app = Quart("two_workers")
    app.register_blueprint(web_miniapp.miniapp_blueprint, url_prefix="/webapp")
    signed = make_valid_init_data(web_miniapp.settings.TELEGRAM_BOT_TOKEN, user_id=UID)

    async def patch(which, body):
        old = worker.set(which)
        try:
            r = await app.test_client().patch(
                "/webapp/api/settings", json=body, headers={"Authorization": "tma " + signed}
            )
            return r.status_code, await r.get_json()
        finally:
            worker.reset(old)

    async def overlap(first, intervening):
        task = asyncio.create_task(patch("A", first))
        try:
            await asyncio.wait_for(blocked.wait(), 6)
            await intervening()
        finally:
            release.set()
        return await asyncio.wait_for(task, 10)

    yield SimpleNamespace(overlap=overlap, patch=patch, a_lock=locks[("A", UID)], release=release)
    assert tuple(await db_conn.fetchrow("SELECT system_prompt,context_summary FROM chats WHERE user_id=$1", PEER)) == (
        "other prompt",
        "other summary",
    )


async def test_independent_durable_summary_history_search_and_search_consent(ordered, db_conn):
    epoch = await db_conn.fetchval(
        """INSERT INTO chats(user_id,model,token_count,context_summary,system_prompt,ltm_enabled)
              VALUES($1,$2,19,'before-summary','before-prompt',false) RETURNING memory_epoch""",
        UID,
        MODEL,
    )

    async def after_first_read():
        assert await ordered.patch("B", {"search_enabled": True, "temperature": 0.45}) == (200, {"ok": True})
        assert await chats.replace_context_summary(
            UID, expected_summary="before-summary", new_summary="new background summary", expected_epoch=epoch
        )
        assert await chats.append_chat_exchange(UID, "concurrent question", "concurrent answer")
        assert tuple(
            await db_conn.fetchrow("SELECT context_summary,search_enabled FROM chats WHERE user_id=$1", UID)
        ) == ("new background summary", True)

    assert await ordered.overlap({"system_prompt": "owner prompt"}, after_first_read) == (200, {"ok": True})
    row = await db_conn.fetchrow(
        "SELECT system_prompt,context_summary,search_enabled,temperature,ltm_enabled,memory_epoch,token_count FROM chats WHERE user_id=$1",
        UID,
    )
    assert [
        tuple(r)
        for r in await db_conn.fetch("SELECT role,content FROM active_chat_messages WHERE user_id=$1 ORDER BY id", UID)
    ] == [("user", "concurrent question"), ("model", "concurrent answer")]
    assert (
        row[3] == pytest.approx(0.45)
        and tuple(row[:3]) == ("owner prompt", "new background summary", True)
        and tuple(row[4:]) == (False, epoch, 19)
    )


async def test_reasoning_save_cannot_restore_model_changed_by_another_worker(ordered, db_conn):
    await db_conn.execute(
        "INSERT INTO chats(user_id,model,thinking_level,token_count,ltm_enabled) VALUES($1,$2,NULL,25,false)",
        UID,
        MODEL,
    )

    async def select_direct():
        assert await ordered.patch("B", {"model": LOCKED}) == (200, {"ok": True})
        assert await db_conn.fetchval("SELECT model FROM chats WHERE user_id=$1", UID) == LOCKED

    status, reply = await ordered.overlap({"thinking_level": "high"}, select_direct)
    assert status in (403, 409) and reply.get("error") in ("state_changed", "thinking_readonly")
    assert tuple(
        await db_conn.fetchrow("SELECT model,thinking_level,token_count,ltm_enabled FROM chats WHERE user_id=$1", UID)
    ) == (LOCKED, None, 25, False)


async def test_observed_missing_owner_cannot_overwrite_first_committed_generation(ordered, db_conn):
    async def first_other_writer():
        assert await ordered.patch("B", {"system_prompt": "first committed", "temperature": 0.77}) == (
            200,
            {"ok": True},
        )

    status, reply = await ordered.overlap({"search_enabled": True}, first_other_writer)
    row = await db_conn.fetchrow("SELECT system_prompt,temperature,search_enabled FROM chats WHERE user_id=$1", UID)
    assert row[0] == "first committed" and row[1] == pytest.approx(0.77)
    if status == 409:
        assert reply == {"error": "state_changed"} and row[2] is False
    else:
        assert (status, reply, row[2]) == (200, {"ok": True}, True)


async def test_earlier_epoch_real_optout_wins_over_stale_disjoint_edit(ordered, db_conn):
    epoch = await db_conn.fetchval(
        "INSERT INTO chats(user_id,model,system_prompt,ltm_enabled) VALUES($1,$2,'seed',true) RETURNING memory_epoch",
        UID,
        MODEL,
    )

    async def optout():
        assert await ordered.patch("B", {"ltm_enabled": False}) == (200, {"ok": True})

    assert await ordered.overlap({"system_prompt": "stale prompt"}, optout) == (409, {"error": "state_changed"})
    row = await db_conn.fetchrow("SELECT memory_epoch,ltm_enabled,system_prompt FROM chats WHERE user_id=$1", UID)
    assert row[0] > epoch and tuple(row[1:]) == (False, "seed")


@pytest.mark.parametrize("shape", ["legacy", "zero", "legacy_blocked"])
async def test_existing_physical_preferences_and_zero_are_not_defaults(ordered, db_conn, shape):
    token = 0 if shape == "zero" else None
    await db_conn.execute(
        """INSERT INTO chats(user_id,model,system_prompt,thinking_level,search_enabled,
                  temperature,ltm_enabled,context_summary,token_count,memory_epoch,private_data_blocked)
                  VALUES($1,$2,'before','medium',true,.73,false,'independent summary',$3,0,$4)""",
        UID,
        LOCKED,
        token,
        shape == "legacy_blocked",
    )
    status, body = await ordered.patch("B", {"system_prompt": "new prompt"})
    row = await db_conn.fetchrow(
        "SELECT model,system_prompt,thinking_level,search_enabled,temperature,ltm_enabled,context_summary,token_count,memory_epoch FROM chats WHERE user_id=$1",
        UID,
    )
    blocked = shape == "legacy_blocked"
    assert (status, body) == ((409, {"error": "state_changed"}) if blocked else (200, {"ok": True}))
    assert tuple(row[:4]) == (LOCKED, "before" if blocked else "new prompt", "medium", True)
    assert row[4] == pytest.approx(0.73) and tuple(row[5:]) == (False, "independent summary", None if blocked else 0, 0)


async def test_explicit_off_survives_later_reasoning_refusal(ordered, db_conn, monkeypatch):
    epoch = await db_conn.fetchval(
        "INSERT INTO chats(user_id,model,ltm_enabled,thinking_level) VALUES($1,$2,true,NULL) RETURNING memory_epoch",
        UID,
        MODEL,
    )
    reached = asyncio.Event()
    optout = chats.set_ltm_enabled

    async def signal(owner, enabled):
        result = await optout(owner, enabled)
        reached.set()
        return result

    monkeypatch.setattr(chats, "set_ltm_enabled", signal)
    async with ordered.a_lock:
        task = asyncio.create_task(ordered.patch("A", {"ltm_enabled": False, "thinking_level": "high"}))
        try:
            await asyncio.wait_for(reached.wait(), 5)
            assert await ordered.patch("B", {"model": LOCKED}) == (200, {"ok": True})
        finally:
            ordered.release.set()
    status, reply = await asyncio.wait_for(task, 8)
    assert status == 403 and reply["error"] == "thinking_readonly"
    row = await db_conn.fetchrow(
        "SELECT model,ltm_enabled,memory_epoch,thinking_level FROM chats WHERE user_id=$1", UID
    )
    assert (
        row["ltm_enabled"] is False
        and row["memory_epoch"] > epoch
        and row["thinking_level"] is None
        and row["model"] == LOCKED
    )


@pytest.mark.parametrize("read", [True, False], ids=["blocked-read", "blocked-write"])
async def test_cancellation_remains_visible_and_owner_expires(
    ordered, db_conn, contract_database_url, monkeypatch, read
):
    await db_conn.execute("INSERT INTO chats(user_id, system_prompt) VALUES($1, 'before')", UID)
    async with asyncpg.create_pool(contract_database_url, min_size=1, max_size=1) as worker:
        monkeypatch.setattr(db_manager, "pool", worker)
        row = await chats.get_ordinary_preferences_row(UID)
        pid = await worker.fetchval("SELECT pg_backend_pid()")
        async with db_conn.transaction():
            if read:
                await db_conn.execute("LOCK TABLE chats IN ACCESS EXCLUSIVE MODE")
                request = chats.get_ordinary_preferences_row(UID)
            else:
                await db_conn.fetchval("SELECT user_id FROM chats WHERE user_id=$1 FOR UPDATE", UID)
                request = chats.update_ordinary_preferences(row, {"system_prompt": "never persisted"})
            task = asyncio.create_task(request)
            try:
                async with asyncio.timeout(8):
                    while not await db_conn.fetchval("SELECT pg_backend_pid() = ANY(pg_blocking_pids($1))", pid):
                        await asyncio.sleep(0.01)
            finally:
                task.cancel()
                (outcome,) = await asyncio.gather(task, return_exceptions=True)
            assert isinstance(outcome, asyncio.CancelledError)
        async with worker.acquire() as connection:
            assert not connection.is_in_transaction()
            assert tuple(
                await connection.fetchrow(
                    """SELECT pg_backend_pid(), NULLIF(current_setting('app.user_id',true),''),
                   COALESCE(NULLIF(current_setting('app.is_admin',true),''),'false')"""
                )
            ) == (pid, None, "false")
    assert await db_conn.fetchval("SELECT system_prompt FROM chats WHERE user_id=$1", UID) == "before"


async def test_constraint_error_reaches_ordinary_settings_caller(ordered, db_conn):
    await db_conn.execute("INSERT INTO chats(user_id, system_prompt) VALUES($1, 'before')", UID)
    await db_conn.execute("ALTER TABLE chats ADD CONSTRAINT reject_test_prompt CHECK(system_prompt <> 'reject')")
    row = await chats.get_ordinary_preferences_row(UID)
    with pytest.raises(asyncpg.CheckViolationError) as error:
        await chats.update_ordinary_preferences(row, {"system_prompt": "reject"})
    assert error.value.constraint_name == "reject_test_prompt"
    assert await db_conn.fetchval("SELECT system_prompt FROM chats WHERE user_id=$1", UID) == "before"
