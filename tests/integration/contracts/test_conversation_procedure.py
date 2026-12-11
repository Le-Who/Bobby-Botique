"""Stored conversation export preserves turns and enforces target ownership."""

import pytest

from app.repos import chats, conversations

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.usefixtures("force_test_db_conn")]


async def test_save_conversation_keeps_model_and_legacy_assistant_turns_in_order(db_conn_with_user, test_user_id):
    state = await chats.get_user_chat(test_user_id)
    assert state is not None
    state.history = [
        {"role": "user", "parts": ["First question"]},
        {"role": "model", "parts": ["First reply"]},
        {"role": "user", "parts": ["/start"]},
        {"role": "assistant", "parts": ["Legacy reply"]},
        {"role": "system", "parts": ["Internal context"]},
        {"role": "user", "parts": ["Second question"]},
        {"role": "model", "parts": ["Second reply"]},
    ]
    assert await chats.update_user_chat(test_user_id, state)

    conversation_id = await conversations.save_conversation(test_user_id, "Exported chat")
    assert conversation_id is not None
    saved = await conversations.get_conversation_messages(conversation_id, test_user_id)
    assert saved is not None
    assert [(row["role"], row["content"]) for row in saved] == [
        ("user", "First question"),
        ("model", "First reply"),
        ("assistant", "Legacy reply"),
        ("user", "Second question"),
        ("model", "Second reply"),
    ]


async def test_export_procedure_cannot_append_to_another_users_conversation(db_conn_with_user, test_user_id):
    conversation_id = await conversations.save_conversation(test_user_id, "Owner's empty chat")
    assert conversation_id is not None
    other_user_id = 888889
    await db_conn_with_user.execute("INSERT INTO users (user_id) VALUES ($1)", other_user_id)
    other_state = await chats.get_user_chat(other_user_id)
    assert other_state is not None
    other_state.history = [{"role": "user", "parts": ["Other user's private turn"]}]
    assert await chats.update_user_chat(other_user_id, other_state)

    await db_conn_with_user.execute(
        "CALL save_chat_to_conversation($1::bigint, $2::integer)", other_user_id, conversation_id
    )

    assert await conversations.get_conversation_messages(conversation_id, test_user_id) == []
    assert await conversations.get_conversation_messages(conversation_id, other_user_id) is None


async def test_independent_snapshot_does_not_join_or_commit_the_callers_transaction(db_conn_with_user, test_user_id):
    actor = db_conn_with_user
    await actor.execute("INSERT INTO chats(user_id) VALUES($1)", test_user_id)
    await actor.execute(
        "INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','committed')", test_user_id
    )
    await actor.execute(
        """ALTER TABLE conversations ADD CHECK (current_setting('transaction_isolation') = 'repeatable read')"""
    )

    tx = actor.transaction(isolation="read_committed")
    await tx.start()
    try:
        assert await actor.fetchval("SHOW transaction_isolation") == "read committed"
        await actor.execute(
            "INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'model','not committed')", test_user_id
        )
        saved = await conversations.save_conversation(test_user_id, None)
        assert saved is not None
        assert (
            await actor.fetchval("SELECT title FROM conversations WHERE id=$1 AND user_id=$2", saved, test_user_id)
            == "committed"
        )
    finally:
        await tx.rollback()
    assert [row["content"] for row in await conversations.get_conversation_messages(saved, test_user_id)] == [
        "committed"
    ]
    assert await actor.fetchval("SELECT count(*) FROM active_chat_messages WHERE user_id=$1", test_user_id) == 1


async def test_failed_copy_rolls_back_header_and_turns_without_erasing_sources(db_conn_with_user, test_user_id):
    db = db_conn_with_user
    await db.execute("INSERT INTO chats(user_id) VALUES($1)", test_user_id)
    await db.execute(
        "INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','visible'),($1,'model','reject copy')",
        test_user_id,
    )
    await db.execute("ALTER TABLE conversation_messages ADD CHECK (content <> 'reject copy')")
    assert await conversations.save_conversation(test_user_id, "cannot copy") is None
    assert await db.fetchval("SELECT count(*) FROM conversations WHERE user_id=$1", test_user_id) == 0
    assert await db.fetchval("SELECT count(*) FROM conversation_messages WHERE owner_user_id=$1", test_user_id) == 0
    assert await db.fetchval("SELECT count(*) FROM active_chat_messages WHERE user_id=$1", test_user_id) == 2
