"""Registered private ?? on synthetic model/Telegram, with committed ordinary-owner PostgreSQL writes."""

import asyncio
from contextlib import asynccontextmanager
from uuid import UUID

import pytest

from app import state
from app.core.agentic import AgenticResult
from app.database import db_manager
from app.errors import DatabaseConnectionError
from app.handlers import ai_search, messages
from app.middleware import debounce, dedup
from app.repos import chats
from app.repos.chat_reset import reset_active_topic
from app.repos.chat_turns import save_chat_turn
from app.repos.research_input import DirectResearchInput, get_direct_research_input
from app.runtime_settings import lifecycle
from app.runtime_settings.store import SettingsSnapshot
from tests.integration.contracts.test_first_text_search_state import message
from tests.integration.contracts.test_group_regular_context import Wire, until
from tests.integration.contracts.test_group_regular_context import only_local_transports as only_local_transports
from tests.integration.contracts.test_private_photo_completion import owner_pool as owner_pool
from tests.integration.contracts.test_telegram_settings_reads import make_application

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.usefixtures("only_local_transports")]
UID = 917230
QUERY = "Почему вчера открыли мост?"
ANSWER = "Мост открыли после осмотра."


@pytest.mark.parametrize(
    "change",
    ["first", "settings-turn", "topic-reset", "thread-changed", "exit", "same-thread-start", "rollback", "lost-ack"],
)
async def test_direct_research_commits_only_its_current_exchange(db_conn, owner_pool, monkeypatch, change):
    first = change == "first"
    await db_conn.execute(
        "INSERT INTO users(user_id,is_authorized,is_deep_dive,deep_dive_thread_id) VALUES($1,1,$2,$3)",
        UID,
        change == "exit",
        None if first else "original-thread",
    )
    if not first:
        await db_conn.execute(
            "INSERT INTO chats(user_id,model,token_count,ltm_enabled) VALUES($1,'gemini-2.5-flash',31,false)", UID
        )
        await db_conn.execute("INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'model','prior')", UID)

    reached, release, faults, inputs = asyncio.Event(), asyncio.Event(), [], []
    wire = Wire()
    app = make_application(wire)
    messages.register(app)

    class Backend:
        def __init__(self, **kwargs):
            pass

        async def run(self, *, query, history, **kwargs):
            inputs.append((query, [m["parts"][0] for m in history or ()]))
            reached.set()
            await release.wait()
            return AgenticResult(answer=ANSWER)

    async def local_key(model):
        return {"api_key": "fixture", "key_hash": "fixture"}

    pool = db_manager.pool

    class FaultAfterDelivery:
        def __getattr__(self, name):
            return getattr(pool, name)

        @asynccontextmanager
        async def acquire(self):
            async with pool.acquire() as conn:
                if faults or not any(text == ANSWER for _, _, _, text in wire.ledger):
                    yield conn
                elif change == "lost-ack":
                    yield conn
                    if await db_conn.fetchval(
                        "SELECT EXISTS(SELECT FROM active_chat_messages WHERE user_id=$1 AND content=$2)", UID, ANSWER
                    ):
                        faults.append("committed")
                        raise DatabaseConnectionError("Synthetic lost ACK")
                else:
                    async with conn.transaction():
                        yield conn
                        from app.database import set_user_context

                        await set_user_context(UID, False, conn=conn)
                        if await conn.fetchval(
                            "SELECT EXISTS(SELECT FROM active_chat_messages WHERE user_id=$1 AND content=$2)",
                            UID,
                            ANSWER,
                        ):
                            faults.append("rolled back")
                            raise DatabaseConnectionError("Synthetic rollback")

    if change in ("rollback", "lost-ack"):
        monkeypatch.setattr(db_manager, "pool", FaultAfterDelivery())
    monkeypatch.setattr("app.repos.keys.get_available_gemini_key", local_key)
    monkeypatch.setattr(ai_search, "AgenticSearch", Backend)
    monkeypatch.setattr(debounce, "_DEFAULT_WINDOW_S", 0)
    monkeypatch.setattr(state, "_schedule_persist", lambda _: None)
    snapshot = lifecycle._operation_snapshot.set(SettingsSnapshot(57, {}))
    try:
        async with app:
            await app.start()
            try:
                await app.process_update(message(app, UID, raw="?? " + QUERY))
                await asyncio.wait_for(reached.wait(), 5)
                if change == "settings-turn":
                    prefs = await chats.get_ordinary_preferences_row(UID)
                    assert await chats.update_ordinary_preferences(
                        prefs,
                        {"search_enabled": True, "voice_id": "new voice", "system_prompt": "new prompt"},
                        require_authorization=True,
                    )
                    turn = await chats.get_user_chat(UID)
                    n = len(turn.history)
                    turn.history.extend(
                        [{"role": "user", "parts": ["adjacent"]}, {"role": "model", "parts": ["reply"]}]
                    )
                    turn.token_count, turn.context_summary = 113, "new summary"
                    assert (
                        await save_chat_turn(
                            UID, turn, expected_epoch=turn.memory_epoch, previous_summary=None, input_length=n
                        )
                        == "saved"
                    )
                elif change == "topic-reset":
                    assert await reset_active_topic(UID, research="keep") is True
                elif change in ("thread-changed", "exit", "same-thread-start"):
                    current = await chats.get_user_chat(UID)
                    current.is_deep_dive = change != "exit"
                    if change == "thread-changed":
                        current.deep_dive_thread_id = "next-thread"
                    assert await chats.update_user_chat(UID, current)
                release.set()
                await until(lambda: any(text == ANSWER for _, _, _, text in wire.ledger))
                await until(lambda: not state.get_user_state(UID).is_processing)
            finally:
                release.set()
                await app.stop()
    finally:
        lifecycle._operation_snapshot.reset(snapshot)
        state.purge_user_runtime_state(UID)
        dedup.clear_user_dedup(UID)
    assert inputs == [(QUERY, [] if first else ["prior"])]
    assert wire.ledger[-1][3] == ANSWER
    assert list(wire.keyboards.values())[-1] == ["open_roles:from_response", "deepdive:new_topic"]
    assert faults == (["rolled back"] if change == "rollback" else ["committed"] if change == "lost-ack" else [])
    saved = await chats.get_user_chat(UID)
    history = [m["parts"][0] for m in saved.history]
    if change in ("topic-reset", "thread-changed", "exit", "rollback"):
        assert history == ([] if change == "topic-reset" else ["prior"])
        assert (saved.is_deep_dive, saved.deep_dive_thread_id) == (
            (True, "next-thread") if change == "thread-changed" else (False, "original-thread")
        )
    else:
        assert history == ([] if first else ["prior"]) + (
            ["adjacent", "reply"] if change == "settings-turn" else []
        ) + [QUERY, ANSWER]
        assert saved.is_deep_dive
        assert UUID(saved.deep_dive_thread_id).version == 4 if first else saved.deep_dive_thread_id == "original-thread"
    if change == "settings-turn":
        assert (
            saved.token_count,
            saved.context_summary,
            saved.search_enabled,
            saved.system_prompt,
            saved.voice_id,
        ) == (113, "new summary", True, "new prompt", "new voice")


@pytest.mark.parametrize("change", ["first", "competing-first", "replaced-user", "legacy-zero", "legacy-nonzero"])
async def test_origin_distinguishes_missing_and_physical_legacy(db_conn, owner_pool, change):
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", UID)
    if change.startswith("legacy"):
        await db_conn.execute("INSERT INTO chats(user_id,token_count) VALUES($1,NULL)", UID)
        stamp = 0 if change == "legacy-zero" else 912
        await db_conn.execute("UPDATE chats SET memory_epoch=$2 WHERE user_id=$1", UID, stamp)
    chat = await get_direct_research_input(UID)
    assert isinstance(chat, DirectResearchInput) and chat.owner_id == UID and not isinstance(chat, chats.ChatState)
    if change.startswith("legacy"):
        assert chat.observed_epoch is not None and chat._legacy_chat_origin and chat.first_owner is None
        assert chat.observed_epoch == stamp and chat.recent == []
        return
    assert chat.observed_epoch is None and chat.first_owner is not None
    if change == "competing-first":
        assert await chats.ensure_chat_generation(UID, expected_epoch=None) is not None
    elif change == "replaced-user":
        await db_conn.execute("DELETE FROM users WHERE user_id=$1", UID)
        await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", UID)
    result = await chats.ensure_chat_generation(UID, expected_epoch=None, first_owner=chat.first_owner)
    assert (result is not None) is (change == "first")
    assert await db_conn.fetchval("SELECT EXISTS(SELECT FROM chats WHERE user_id=$1)", UID) is (
        change != "replaced-user"
    )


@pytest.mark.parametrize("reset", [False, True])
async def test_legacy_hidden_tail_is_pinned_without_sending_its_body(db_conn, owner_pool, reset):
    from app.repos.chat_turns import append_research_turn

    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", UID)
    await db_conn.execute("INSERT INTO chats(user_id,token_count) VALUES($1,NULL)", UID)
    await db_conn.execute(
        "INSERT INTO active_chat_messages(id,user_id,role,content) VALUES(0,$1,'model','hidden')", UID
    )
    chat = await get_direct_research_input(UID)
    assert chat.recent == [] and chat._history_tail_id == 0
    if reset:
        assert await reset_active_topic(UID, research="keep")
    assert await append_research_turn(UID, chat, expected_epoch=chat.observed_epoch, question=QUERY, answer=ANSWER) == (
        "stale" if reset else "saved"
    )
    current = await chats.get_user_chat(UID)
    assert [m["parts"][0] for m in current.history] == ([] if reset else ["hidden", QUERY, ANSWER])
    assert current.is_deep_dive is not reset
