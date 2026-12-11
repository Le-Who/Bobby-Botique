"""A single private transcript may append, but cannot replace chat or user settings."""

import pytest

from app.repos import chats
from app.repos.chat_turns import append_voice_transcript, save_chat_turn
from tests.integration.contracts.test_private_photo_completion import owner_pool as owner_pool

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
UID = 791683


@pytest.mark.parametrize(
    "case", ["first", "legacy", "promoted", "model-selected", "enable-within-epoch", "changed-epoch", "changed-branch"]
)
async def test_transcript_only_appends_to_the_observed_chat(db_conn, owner_pool, case):
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", UID)
    if case != "first":
        await db_conn.execute(
            """INSERT INTO chats(user_id,token_count,model,ltm_enabled,system_prompt,context_summary,
                       live_voice_name,memory_epoch,search_enabled,thinking_level,temperature,voice_id,tts_temperature)
               VALUES($1,$2,$3,$5,'old prompt','old summary','Rasalgethi',$4,true,'high',0.6,'fixture voice',0.9)""",
            UID,
            None if case in ("legacy", "promoted") else 23,
            None if case == "model-selected" else "stored model",
            23 if case == "legacy" else 0,
            case == "changed-epoch",
        )
    unmaterialized = await chats.get_user_chat(UID, include_history=False) if case == "first" else None
    captured = await chats.get_voice_capture_origin(UID)
    assert captured is not None
    epoch, capture_enabled = captured
    assert capture_enabled is (case in ("first", "changed-epoch"))
    if unmaterialized is not None:
        assert await append_voice_transcript(UID, unmaterialized, expected_epoch=epoch, content="not owned") == "stale"
    if case not in ("legacy", "first"):
        assert epoch == 0
    metadata = await chats.get_user_chat(UID, include_history=False)
    assert metadata is not None and metadata._history_owner_id is None
    assert await save_chat_turn(UID, metadata, expected_epoch=epoch, previous_summary=None, input_length=0) == "stale"
    if case == "legacy":
        assert epoch == 23 and metadata.memory_epoch == 0
    if case == "changed-epoch":
        following = await chats.set_ltm_enabled(UID, False)
        assert following != epoch
        assert await append_voice_transcript(UID, metadata, expected_epoch=following, content="not owned") == "stale"
    elif case == "enable-within-epoch":
        assert await chats.set_ltm_enabled(UID, True) == epoch
    elif case == "changed-branch":
        branch = await db_conn.fetchval(
            "INSERT INTO conversation_branches(user_id,label,snapshot_history) VALUES($1,'new branch','[]') RETURNING id",
            UID,
        )
        await db_conn.execute("UPDATE chats SET branch_id=$2 WHERE user_id=$1", UID, branch)
    elif case in ("promoted", "model-selected"):
        await db_conn.execute(
            """UPDATE chats SET token_count=42,model='current model',system_prompt='current prompt',
                       context_summary='current summary',temperature=0.75 WHERE user_id=$1""",
            UID,
        )
        await db_conn.execute("UPDATE users SET is_deep_dive=true,deep_dive_thread_id='current' WHERE user_id=$1", UID)
    leading = await db_conn.fetchval(
        "INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'model','other append') RETURNING id", UID
    )

    async def settings():
        return dict(
            await db_conn.fetchrow(
                """SELECT c.*,u.is_deep_dive,u.deep_dive_thread_id
                   FROM chats c JOIN users u USING (user_id) WHERE c.user_id=$1""",
                UID,
            )
        )

    before = await settings()
    accepted = case not in ("changed-epoch", "changed-branch")
    assert await append_voice_transcript(UID, metadata, expected_epoch=epoch, content="one transcript") == (
        "saved" if accepted else "stale"
    )
    records = await db_conn.fetch("SELECT id,role,content FROM active_chat_messages WHERE user_id=$1 ORDER BY id", UID)
    assert tuple(records[0]) == (leading, "model", "other append")
    assert [tuple(r)[1:] for r in records[1:]] == ([("user", "one transcript")] if accepted else [])
    if case in ("first", "legacy"):
        before.update(
            model=metadata.model,
            token_count=0,
            search_enabled=False,
            system_prompt=None,
            context_summary=None,
            thinking_level=None,
            branch_id=None,
            temperature=None,
            voice_id=None,
            tts_temperature=None,
        )
    assert await settings() == before
