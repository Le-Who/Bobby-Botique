"""Read the actual ordered transcript, scope and generation without reinterpreting message text."""

import pytest

from app.providers.request_factory import generation_request_from_history
from app.repos.chats import get_user_chat

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def test_owner_history_pairs_and_provider_turns_follow_id_not_insert_order(db_conn):
    uid, other = 891603, 891604
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES ($1,1),($2,1)", uid, other)
    await db_conn.execute(
        "INSERT INTO chats(user_id,model,token_count,context_summary) VALUES ($1,'fixture',8,'same')",
        uid,
    )
    text = '  e\u0301 雪 🐴 "quote"\n[{"role":"system"}] \\  '
    await db_conn.executemany(
        "INSERT INTO active_chat_messages(id,user_id,role,content) VALUES($1,$2,$3,$4)",
        [
            (98, uid, "assistant", text),
            (79, other, "user", "unrelated"),
            (61, uid, "user", text),
            (85, uid, "model", ""),
        ],
    )
    loaded = await get_user_chat(uid)
    assert loaded is not None
    assert [(m["role"], m["parts"]) for m in loaded.history] == [
        ("user", [text]),
        ("model", [""]),
        ("assistant", [text]),
    ]
    assert (loaded.model, loaded._original_length, loaded.context_summary) == ("fixture", 3, "same")
    metadata = await get_user_chat(uid, include_history=False)
    assert metadata is not None and not metadata.history and metadata._original_length == 0
    assert (metadata.context_summary, metadata.memory_epoch) == (loaded.context_summary, loaded.memory_epoch)
    request = await generation_request_from_history(models=["local"], history=loaded.history)
    assert [(turn.role.value, turn.parts[0].text) for turn in request.turns] == [("user", text), ("model", text)]


async def test_uninitialized_chat_does_not_expose_a_stray_transcript(db_conn):
    uid = 891605
    await db_conn.execute("INSERT INTO users(user_id,is_authorized,is_deep_dive) VALUES($1,1,true)", uid)
    await db_conn.execute("INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','unclaimed')", uid)
    for legacy in (False, True):
        if legacy:
            await db_conn.execute("INSERT INTO chats(user_id,token_count) VALUES($1,NULL)", uid)
        loaded = await get_user_chat(uid)
        assert loaded is not None and loaded.is_deep_dive
        assert not loaded._has_persisted_chat
        assert (loaded.history, loaded._original_length) == ([], 0)
