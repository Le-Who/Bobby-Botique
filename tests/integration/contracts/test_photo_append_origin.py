"""Real owner-scoped photo inputs and durable append boundaries; no provider or network."""

import asyncio

import pytest

from app.database import clear_user_context, db_manager, set_user_context
from app.repos import chats
from app.repos.chat_turns import append_photo_turn, save_chat_turn
from tests.integration.contracts.test_private_photo_completion import owner_pool as owner_pool

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
UID = 917219


@pytest.mark.parametrize(
    "kind", ["no-account", "first", "legacy", "blank-model", "epoch-zero", "blocked", "established"]
)
async def test_photo_origin_matches_owner_preferences_without_any_messages(db_conn, owner_pool, kind):
    if kind != "no-account":
        await db_conn.execute("INSERT INTO users(user_id,is_authorized,is_deep_dive) VALUES($1,1,true)", UID)
    if kind not in ("no-account", "first"):
        await db_conn.execute(
            """INSERT INTO chats(user_id,token_count,model,thinking_level,ltm_enabled,private_data_blocked)
               VALUES($1,$2,$3,'high',false,$4)""",
            UID,
            None if kind == "legacy" else 24,
            "" if kind == "blank-model" else "stored model",
            kind == "blocked",
        )
        if kind == "epoch-zero":
            await db_conn.execute("UPDATE chats SET memory_epoch=0 WHERE user_id=$1", UID)
        await db_conn.execute(
            "INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','unneeded previous body')", UID
        )
    original = await chats.get_user_chat(UID)
    origin = await chats.get_photo_append_origin(UID)
    if kind == "no-account":
        assert origin is None and original._history_owner_id is None
        return
    assert origin.owner_id == UID and not hasattr(origin, "history") and not hasattr(origin, "_history_owner_id")
    assert origin._history_tail_id == original._history_tail_id and origin.model == original.model
    assert origin.thinking_level == original.thinking_level and origin.is_deep_dive == original.is_deep_dive
    assert origin.ltm_enabled == original.ltm_enabled
    assert origin._default_model_pending == original._default_model_pending
    assert origin._legacy_chat_origin == original._legacy_chat_origin
    assert origin.observed_epoch == await db_conn.fetchval("SELECT memory_epoch FROM chats WHERE user_id=$1", UID)
    epoch = await chats.ensure_chat_generation(UID, expected_epoch=origin.observed_epoch)
    if kind == "blocked":
        assert epoch is None and origin.private_data_blocked
        return
    assert epoch is not None
    if kind == "epoch-zero":
        assert epoch == 0
    assert await append_photo_turn(origin, expected_epoch=epoch, prompt="image", answer="description") == "saved"
    assert await db_conn.fetchval("SELECT model FROM chats WHERE user_id=$1", UID) == origin.model
    assert [
        r["content"]
        for r in await db_conn.fetch(
            "SELECT content FROM active_chat_messages WHERE user_id=$1 ORDER BY id DESC LIMIT 2", UID
        )
    ] == ["description", "image"]


@pytest.mark.parametrize(
    "change", ["append", "two-photos", "reset", "branch", "epoch", "replacement", "legacy-replacement"]
)
async def test_photo_origin_never_retargets_an_observed_nonempty_owner(db_conn, owner_pool, change):
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1),($2,1)", UID, UID + 1)
    await db_conn.execute(
        "INSERT INTO chats(user_id,token_count,ltm_enabled) VALUES($1,$2,true)",
        UID,
        None if change == "legacy-replacement" else 8,
    )
    await db_conn.execute("INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','old')", UID)
    await db_conn.execute(
        """INSERT INTO active_chat_messages(user_id,role,content)
           SELECT $1,'model','unrelated' FROM generate_series(1,2048)""",
        UID + 1,
    )
    origin = await chats.get_photo_append_origin(UID)
    previous = await chats.get_user_chat(UID)
    assert origin._history_tail_id == previous._history_tail_id
    epoch = await chats.ensure_chat_generation(UID, expected_epoch=origin.observed_epoch)
    assert epoch is not None
    if change == "append":
        before = len(previous.history)
        previous.history.extend(
            [{"role": "user", "parts": ["other question"]}, {"role": "model", "parts": ["other answer"]}]
        )
        previous.token_count = 73
        assert (
            await save_chat_turn(
                UID, previous, expected_epoch=epoch, previous_summary=previous.context_summary, input_length=before
            )
            == "saved"
        )
    elif change == "two-photos":
        other_origin = await chats.get_photo_append_origin(UID)
        assert await asyncio.gather(
            append_photo_turn(origin, expected_epoch=epoch, prompt="one", answer="first"),
            append_photo_turn(other_origin, expected_epoch=epoch, prompt="two", answer="second"),
        ) == ["saved", "saved"]
        cells = [
            r["content"]
            for r in await db_conn.fetch("SELECT content FROM active_chat_messages WHERE user_id=$1 ORDER BY id", UID)
        ]
        assert cells in (["old", "one", "first", "two", "second"], ["old", "two", "second", "one", "first"])
        return
    elif change == "branch":
        new_branch = await db_conn.fetchval(
            "INSERT INTO conversation_branches(user_id,label,snapshot_history) VALUES($1,'branch','[]') RETURNING id",
            UID,
        )
        previous.branch_id = new_branch
        assert await chats.update_user_chat(UID, previous)
    elif change == "reset":
        previous.history = []
        assert await chats.update_user_chat(UID, previous, rewrite_history=True)
    elif change == "epoch":
        assert await chats.set_ltm_enabled(UID, False) != epoch
    else:
        async with db_manager.pool.acquire() as conn, conn.transaction():
            await set_user_context(UID, False, conn=conn)
            await conn.execute("DELETE FROM chats WHERE user_id=$1", UID)
            replacement = await conn.fetchval(
                "INSERT INTO chats(user_id,model) VALUES($1,'new') RETURNING memory_epoch", UID
            )
            assert replacement != epoch
            await clear_user_context(conn=conn, raise_on_error=True)
        assert await chats.ensure_chat_generation(UID, expected_epoch=origin.observed_epoch) is None
        assert (
            await append_photo_turn(origin, expected_epoch=replacement, prompt="image", answer="description") == "stale"
        )
    retained = await db_conn.fetch("SELECT id,content FROM active_chat_messages WHERE user_id=$1 ORDER BY id", UID)
    receipt = await append_photo_turn(origin, expected_epoch=epoch, prompt="image", answer="description")
    rows = await db_conn.fetch("SELECT id,content FROM active_chat_messages WHERE user_id=$1 ORDER BY id", UID)
    if change == "append":
        assert (
            receipt == "saved"
            and rows[:-2] == retained
            and [r["content"] for r in rows[-2:]] == ["image", "description"]
        )
        assert await db_conn.fetchval("SELECT token_count FROM chats WHERE user_id=$1", UID) == 73
    else:
        assert receipt == "stale" and rows == retained
