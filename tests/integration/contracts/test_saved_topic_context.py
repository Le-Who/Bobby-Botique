"""A restored topic must supply its own compressed memory to the next prompt, including a real absence."""

import json

import pytest

from app.context.assembler import ContextAssembler
from app.repos import chats
from app.repos import conversations as repo
from tests.integration.contracts.test_saved_role_snapshot import owner, switch, telegram, turns
from tests.integration.contracts.test_telegram_settings_reads import dispatch

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
UID = 836721
SAVED = "Синтетическая память темы А: «синий вагон» 🚃"
DEPARTING = "Синтетическая память темы Б: фиолетовое дерево"


async def set_topic(conn, uid, summary, message):
    await conn.execute("UPDATE chats SET context_summary=$2 WHERE user_id=$1", uid, summary)
    await conn.execute("DELETE FROM active_chat_messages WHERE user_id=$1", uid)
    await conn.execute("INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user',$2)", uid, message)


async def assembled_prompt(uid):
    state = await chats.get_user_chat(uid)
    prompt = ContextAssembler().assemble(
        state.history, "Новый вопрос", "Инструкция", existing_summary=state.context_summary
    )
    return state, json.dumps(prompt.history, ensure_ascii=False)


@pytest.mark.parametrize("button", [False, True], ids=["command", "button"])
async def test_restored_topic_is_the_only_compressed_context_of_the_next_prompt(db_conn, button):
    await owner(db_conn, UID, "Сохранённая роль")
    await owner(db_conn, UID + 1, "Чужая роль")
    await set_topic(db_conn, UID, SAVED, "Реплика А")
    await set_topic(db_conn, UID + 1, "Чужая память", "Чужая реплика")
    app, wire = telegram()
    async with app:
        wire_text = json.loads(await dispatch(app, wire, UID, "save Тема А" if button else "save"))[0][0][1]["text"]
        saved_id = await db_conn.fetchval("SELECT id FROM conversations WHERE user_id=$1", UID)
        assert wire_text == f"✅ Беседа сохранена с ID: {saved_id}"
        await set_topic(db_conn, UID, DEPARTING, "Реплика Б")
        await db_conn.execute("UPDATE chats SET system_prompt='Другая роль',voice_id='Kore' WHERE user_id=$1", UID)
        received = await switch(app, wire, UID, saved_id, button)
        assert any("✅" in str(fields["text"]) for _, fields in received)
        state, prompt = await assembled_prompt(UID)
        assert DEPARTING not in prompt and "Реплика Б" not in prompt
        assert state.context_summary == SAVED and SAVED in prompt and "Реплика А" in prompt
        assert state.system_prompt == "Сохранённая роль" and state.voice_id == "Kore"
        assert [r["summary"] for r in await repo.export_user_conversations(UID)] == [SAVED]
        refused = await switch(app, wire, UID + 1, saved_id, button)
        assert any("❌" in str(fields["text"]) for _, fields in refused)
        peer_state, peer_prompt = await assembled_prompt(UID + 1)
        assert (
            peer_state.context_summary == "Чужая память" and "Чужая реплика" in peer_prompt and SAVED not in peer_prompt
        )


@pytest.mark.parametrize("summary", [None, "", "Ранее сохранённая сводка"])
async def test_legacy_archive_summary_or_its_absence_never_inherits_departing_topic(db_conn, summary):
    await owner(db_conn, UID, "Текущая роль")
    await set_topic(db_conn, UID, DEPARTING, "Реплика Б")
    cid = await db_conn.fetchval(
        "INSERT INTO conversations(user_id,title,summary) VALUES($1,'Старый архив',$2) RETURNING id", UID, summary
    )
    assert await repo.switch_to_conversation(UID, cid)
    state, prompt = await assembled_prompt(UID)
    assert state.context_summary == summary and DEPARTING not in prompt and "Реплика Б" not in prompt
    if summary:
        assert summary in prompt
    assert state.system_prompt == "Текущая роль"


async def test_uninitialized_marker_is_not_an_archive_topic(db_conn):
    await owner(db_conn, UID)
    await set_topic(db_conn, UID, DEPARTING, "Старая реплика без маркера")
    await db_conn.execute("UPDATE chats SET token_count=NULL WHERE user_id=$1", UID)
    saved = await repo.save_conversation(UID, None)
    assert saved and await db_conn.fetchval("SELECT summary FROM conversations WHERE id=$1", saved) is None
    assert (await repo.get_conversation_messages(saved, UID)) == []
    await db_conn.execute("UPDATE chats SET token_count=7 WHERE user_id=$1", UID)
    assert await repo.switch_to_conversation(UID, saved)
    state, prompt = await assembled_prompt(UID)
    assert state.context_summary is None and DEPARTING not in prompt and not state.history


async def test_refused_or_rolled_back_switch_preserves_active_summary_and_turns(db_conn):
    await owner(db_conn, UID)
    await set_topic(db_conn, UID, DEPARTING, "Реплика Б")
    saved = await db_conn.fetchval(
        "INSERT INTO conversations(user_id,title,summary) VALUES($1,'Тема А',$2) RETURNING id", UID, SAVED
    )
    await db_conn.execute("UPDATE chats SET private_data_blocked=true WHERE user_id=$1", UID)
    assert await repo.save_conversation(UID, "Запрещено") is None
    assert not await repo.switch_to_conversation(UID, saved)
    await db_conn.execute("UPDATE chats SET private_data_blocked=false WHERE user_id=$1", UID)
    assert await db_conn.fetchval("SELECT context_summary FROM chats WHERE user_id=$1", UID) == DEPARTING
    await db_conn.execute(
        "ALTER TABLE chats ADD CHECK (context_summary IS DISTINCT FROM 'Синтетическая память темы А: «синий вагон» 🚃')"
    )
    assert not await repo.switch_to_conversation(UID, saved)
    assert await turns(db_conn, UID) == [("user", "Реплика Б")]
    assert await db_conn.fetchval("SELECT context_summary FROM chats WHERE user_id=$1", UID) == DEPARTING


async def test_first_restore_rehydrates_owned_memory_then_deleted_archive_cannot_override_it(db_conn):
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", UID)
    cid = await db_conn.fetchval(
        "INSERT INTO conversations(user_id,title,summary) VALUES($1,'topic',$2) RETURNING id", UID, SAVED
    )
    assert not await db_conn.fetchval("SELECT EXISTS(SELECT 1 FROM chats WHERE user_id=$1)", UID)
    assert await repo.switch_to_conversation(UID, cid)
    state, prompt = await assembled_prompt(UID)
    assert state.context_summary == SAVED and SAVED in prompt
    assert await repo.delete_conversation(UID, cid)
    await set_topic(db_conn, UID, DEPARTING, "Реплика Б")
    assert not await repo.switch_to_conversation(UID, cid)
    assert not await repo.export_user_conversations(UID)
    assert (await chats.get_user_chat(UID)).context_summary == DEPARTING
