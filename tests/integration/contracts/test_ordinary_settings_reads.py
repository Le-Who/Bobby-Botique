"""Ordinary settings edit only metadata; verify the signed route, real SQL rows and public response."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from quart import Quart

from app import state, web_miniapp
from app.database import db_manager
from app.repos import chats
from tests.factories import make_valid_init_data

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture
async def settings_wire(db_conn, monkeypatch):
    user, peer = 705281, 705282
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1),($2,1)", user, peer)
    await db_conn.execute("INSERT INTO chats(user_id,system_prompt) VALUES($1,'other owner')", peer)
    await db_conn.execute(
        """INSERT INTO active_chat_messages(user_id, role, content)
           SELECT $1, 'user', 'synthetic row ' || i FROM generate_series(1,33) i""",
        user,
    )
    monkeypatch.setattr(db_manager, "_user_auth_cache", {})
    consent = AsyncMock(wraps=chats.set_ltm_enabled)
    monkeypatch.setattr(chats, "set_ltm_enabled", consent)
    original, ready, histories = chats.db_query, asyncio.Event(), []

    async def observe(sql, params=(), *, conn=None):
        rows = await original(sql, params, conn=conn)
        if sql.lstrip().upper().startswith("SELECT"):
            histories.extend(len(r["messages"]) for r in rows if r.get("messages") is not None)
            if "public.users" in sql:
                ready.set()
        return rows

    monkeypatch.setattr(chats, "db_query", observe)
    app = Quart(__name__)
    app.register_blueprint(web_miniapp.miniapp_blueprint, url_prefix="/webapp")
    client = app.test_client()
    signed = make_valid_init_data(web_miniapp.settings.TELEGRAM_BOT_TOKEN, user_id=user)

    async def patch(body):
        r = await client.patch("/webapp/api/settings", headers={"Authorization": "tma " + signed}, json=body)
        return r.status_code, await r.get_json()

    async def messages():
        return await db_conn.fetch(
            "SELECT id,role,content FROM active_chat_messages WHERE user_id=$1 ORDER BY id", user
        )

    return SimpleNamespace(
        user=user, peer=peer, patch=patch, messages=messages, ready=ready, histories=histories, consent=consent
    )


@pytest.mark.parametrize("shape", ["persisted", "zero_epoch", "first", "legacy", "blocked"])
async def test_prompt_save_does_not_materialize_or_rewrite_any_messages(settings_wire, db_conn, shape):
    f = settings_wire
    if shape != "first":
        await db_conn.execute(
            """INSERT INTO chats(user_id,token_count,private_data_blocked,system_prompt,ltm_enabled)
               VALUES($1,$2,$3,'before',false)""",
            f.user,
            None if shape == "legacy" else 30,
            shape == "blocked",
        )
    if shape == "zero_epoch":
        await db_conn.execute("UPDATE chats SET memory_epoch=0 WHERE user_id=$1", f.user)
    before = await f.messages()
    status, body = await f.patch({"system_prompt": "  after  "})
    assert (status, body) == ((409, {"error": "state_changed"}) if shape == "blocked" else (200, {"ok": True}))
    row = await db_conn.fetchrow("SELECT token_count,system_prompt,ltm_enabled FROM chats WHERE user_id=$1", f.user)
    assert (row["token_count"], row["system_prompt"]) == (
        (30, "before") if shape == "blocked" else (0 if shape in {"first", "legacy"} else 30, "after")
    )
    assert row["ltm_enabled"] is (shape == "first")
    assert await f.messages() == before
    assert await db_conn.fetchval("SELECT system_prompt FROM chats WHERE user_id=$1", f.peer) == "other owner"
    f.consent.assert_not_awaited()
    assert not any(f.histories), f.histories
    if shape == "zero_epoch":
        assert await db_conn.fetchval("SELECT memory_epoch FROM chats WHERE user_id=$1", f.user) == 0
    if shape == "persisted":
        full = await chats.get_user_chat(f.user)
        assert [m["parts"][0] for m in full.history] == [m["content"] for m in before]
        assert full._original_length == len(before) == f.histories[-1]


async def test_nullable_resets_rejection_and_explicit_consent_remain_separate(settings_wire, db_conn):
    f = settings_wire
    start = await db_conn.fetchval(
        """INSERT INTO chats(user_id,system_prompt,voice_id,temperature,tts_temperature,ltm_enabled)
           VALUES($1,'before','test',0.8,0.5,true) RETURNING memory_epoch""",
        f.user,
    )
    before = await f.messages()
    assert await f.patch({"ltm_enabled": "false", "system_prompt": "not accepted"}) == (
        400,
        {"error": "invalid_ltm_enabled"},
    )
    assert await f.patch({"voice_id": 17, "system_prompt": "not accepted"}) == (400, {"error": "invalid_voice_id"})
    assert await f.patch({"unknown": 13, "system_prompt": None}) == (200, {"ok": True, "note": "no_changes"})
    assert await f.patch({"system_prompt": "  ", "voice_id": None, "temperature": None, "tts_temperature": None}) == (
        200,
        {"ok": True},
    )
    assert tuple(
        await db_conn.fetchrow(
            "SELECT system_prompt,voice_id,temperature,tts_temperature,ltm_enabled,memory_epoch FROM chats WHERE user_id=$1",
            f.user,
        )
    ) == (None, None, None, None, True, start)
    f.consent.assert_not_awaited()
    assert await f.patch({"ltm_enabled": False}) == (200, {"ok": True})
    f.consent.assert_awaited_once_with(f.user, False)
    last = await db_conn.fetchrow("SELECT ltm_enabled,memory_epoch FROM chats WHERE user_id=$1", f.user)
    assert not last["ltm_enabled"] and last["memory_epoch"] > start
    assert await f.messages() == before and not any(f.histories), f.histories


@pytest.fixture
async def settings_route_profile(monkeypatch, request, contract_pool):
    """Bind the signed request to this test database's real route store, not another clone's cached policy."""
    from app.runtime_settings import store
    from app.runtime_settings.live_routes import active_provider, effective_policy_value

    policy_store = store.RuntimeSettingsStore()
    snapshot = await policy_store.get_snapshot(force=True)
    assert not snapshot.degraded and active_provider(snapshot) == "baseline"
    assert effective_policy_value("chat", snapshot) is None
    if request.param == "fixed-gemini":
        await policy_store.set_value(
            "process:chat",
            {"models": ["gemini-2.5-flash"], "strategy": "sequential", "inherit_user_model": False},
            expected_revision=snapshot.revision,
            actor="isolated-settings-test",
        )
    monkeypatch.setattr(store, "get_snapshot", policy_store.get_snapshot)
    return request.param


@pytest.mark.parametrize(
    ("reasoning", "settings_route_profile"),
    [(False, "baseline"), (True, "baseline"), (True, "fixed-gemini")],
    ids=["admitted-turn", "now-locked-model", "admin-keeps-gemini"],
    indirect=["settings_route_profile"],
)
async def test_settings_rechecks_current_metadata_after_user_lock(
    settings_wire, db_conn, reasoning, settings_route_profile
):
    f = settings_wire
    await db_conn.execute(
        "INSERT INTO chats(user_id,model,thinking_level,system_prompt) VALUES($1,'gemini-test','high','before')", f.user
    )
    before = await f.messages()
    lock = state.get_user_lock(f.user)
    async with lock:
        pending = asyncio.create_task(f.patch({"thinking_level": "low"} if reasoning else {"system_prompt": "after"}))
        try:
            await asyncio.wait_for(f.ready.wait(), 5)
            await db_conn.execute(
                "INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'model','new row')", f.user
            )
            await db_conn.execute(
                "UPDATE chats SET model=$2,token_count=91,context_summary='new summary' WHERE user_id=$1",
                f.user,
                "openai-direct/gpt-6-luna" if reasoning else "other-model",
            )
        except BaseException:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            raise
    status, body = await asyncio.wait_for(pending, 5)
    admin_keeps_gemini = settings_route_profile == "fixed-gemini"
    if reasoning and not admin_keeps_gemini:
        assert status == 403 and body["error"] == "thinking_readonly"
    else:
        assert (status, body) == (200, {"ok": True})
    row = await db_conn.fetchrow(
        "SELECT token_count,context_summary,system_prompt,thinking_level FROM chats WHERE user_id=$1", f.user
    )
    assert tuple(row) == (
        91,
        "new summary",
        "before" if reasoning else "after",
        "low" if admin_keeps_gemini else "high",
    )
    after = await f.messages()
    assert after[:-1] == before and after[-1]["content"] == "new row"
    f.consent.assert_not_awaited()
    assert not any(f.histories), f.histories
