"""A real unprefixed private input may enter research only while its own mode is selected."""

import asyncio

import pytest

from app import state
from app.core.agentic import AgenticResult
from app.handlers import ai_search, messages
from app.middleware import debounce, dedup
from app.repos import chats
from app.repos.chat_turns import save_chat_turn
from app.repos.research_input import DirectResearchInput, get_direct_text_input
from app.runtime_settings import lifecycle
from app.runtime_settings.store import SettingsSnapshot
from tests.integration.contracts.test_first_text_search_state import message
from tests.integration.contracts.test_group_regular_context import Wire, until
from tests.integration.contracts.test_group_regular_context import only_local_transports as only_local_transports
from tests.integration.contracts.test_private_photo_completion import owner_pool as owner_pool
from tests.integration.contracts.test_telegram_settings_reads import make_application

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.usefixtures("only_local_transports")]
UID = 963233
QUERY = "Почему  здесь два пробела\nи перенос строки?"
ANSWER = "Оба остались на месте."


@pytest.mark.parametrize("active,disable,save", [(False, False, True), (False, True, False), (True, True, True)])
async def test_unprefixed_research_keeps_later_owner_settings_and_chosen_thread(
    db_conn, owner_pool, monkeypatch, active, disable, save
):
    await db_conn.execute(
        "INSERT INTO users(user_id,is_authorized,is_deep_dive,deep_dive_thread_id) VALUES($1,1,$2,'chosen')",
        UID,
        active,
    )
    await db_conn.execute(
        """INSERT INTO chats(user_id,model,search_enabled,token_count,ltm_enabled)
           VALUES($1,'gemini-2.5-flash',true,31,false)""",
        UID,
    )
    await db_conn.execute(
        """INSERT INTO active_chat_messages(user_id,role,content)
           SELECT $1,'user',i::text FROM generate_series(0,10) i""",
        UID,
    )
    reached, finish = asyncio.Event(), asyncio.Event()
    sent = []

    class LocalAgent:
        def __init__(self, **kwargs):
            pass

        async def run(self, *, query, history, **kwargs):
            sent.append((query, [msg["parts"][0] for msg in history]))
            reached.set()
            await finish.wait()
            return AgenticResult(answer=ANSWER)

    async def key(model):
        return {"api_key": "fixture", "key_hash": "fixture"}

    monkeypatch.setattr("app.repos.keys.get_available_gemini_key", key)
    monkeypatch.setattr(ai_search, "AgenticSearch", LocalAgent)
    monkeypatch.setattr(debounce, "_DEFAULT_WINDOW_S", 0)
    monkeypatch.setattr(state, "_schedule_persist", lambda _: None)
    snapshot = lifecycle._operation_snapshot.set(SettingsSnapshot(63, {}))
    wire = Wire()
    app = make_application(wire)
    messages.register(app)
    try:
        async with app:
            await app.start()
            try:
                await app.process_update(message(app, UID, raw=QUERY))
                await asyncio.wait_for(reached.wait(), 5)
                prefs = await chats.get_ordinary_preferences_row(UID)
                assert await chats.update_ordinary_preferences(
                    prefs, {"search_enabled": not disable, "voice_id": "later"}
                )
                peer = await chats.get_user_chat(UID)
                n = len(peer.history)
                peer.context_summary, peer.token_count = "later summary", 113
                peer.history += [{"role": "user", "parts": ["peer"]}, {"role": "model", "parts": ["reply"]}]
                assert (
                    await save_chat_turn(
                        UID, peer, expected_epoch=peer.memory_epoch, previous_summary=None, input_length=n
                    )
                    == "saved"
                )
                finish.set()
                await until(lambda: any(text == ANSWER for _, _, _, text in wire.ledger))
                await until(lambda: not state.get_user_state(UID).is_processing)
            finally:
                finish.set()
                await app.stop()
    finally:
        lifecycle._operation_snapshot.reset(snapshot)
        state.purge_user_runtime_state(UID)
        dedup.clear_user_dedup(UID)
    assert sent == [(QUERY, [str(i) for i in range(1, 11)])]
    assert wire.ledger[-1][3] == ANSWER and sum(row[3] == ANSWER for row in wire.ledger) == 1
    assert list(wire.keyboards.values())[-1] == ["open_roles:from_response", "deepdive:new_topic"]
    current = await chats.get_user_chat(UID)
    assert (current.voice_id, current.token_count, current.context_summary, current.search_enabled) == (
        "later",
        113,
        "later summary",
        not disable,
    )
    assert (current.is_deep_dive, current.deep_dive_thread_id) == (save, "chosen")
    assert [m["parts"][0] for m in current.history] == [str(i) for i in range(11)] + ["peer", "reply"] + (
        [QUERY, ANSWER] if save else []
    )


@pytest.mark.parametrize("deep", [False, True])
async def test_physically_populated_legacy_uses_only_the_user_research_mode(db_conn, owner_pool, deep):
    await db_conn.execute("INSERT INTO users(user_id,is_authorized,is_deep_dive) VALUES($1,1,$2)", UID, deep)
    await db_conn.execute("INSERT INTO chats(user_id,search_enabled,token_count) VALUES($1,true,NULL)", UID)
    await db_conn.execute("INSERT INTO active_chat_messages(id,user_id,role,content) VALUES(0,$1,'user','hidden')", UID)
    state = await get_direct_text_input(UID)
    if deep:
        assert isinstance(state, DirectResearchInput)
        assert state.recent == [] and state._history_tail_id == 0 and not state.require_search_enabled
    else:
        assert isinstance(state, chats.ChatState)
        assert not state.search_enabled and not state.history and state._history_tail_id is None
