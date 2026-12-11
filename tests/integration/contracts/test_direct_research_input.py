"""Real owner SQL projection and the provider's recent-message contract."""

import pytest

from app.database import ChatState
from app.repos.chats import get_user_chat
from app.repos.research_input import get_direct_research_input
from tests.integration.contracts.test_private_photo_completion import owner_pool as owner_pool

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
UID = 917232


@pytest.mark.parametrize("n", [0, 1, 9, 10, 11, 24, 257, 8192])
async def test_private_input_is_only_the_last_ten_but_the_normal_chat_remains_full(db_conn, owner_pool, n):
    await db_conn.execute(
        "INSERT INTO users(user_id,is_authorized,is_deep_dive,deep_dive_thread_id) VALUES($1,1,true,'my thread'),($2,1,false,NULL)",
        UID,
        UID + 1,
    )
    await db_conn.execute(
        """INSERT INTO chats(user_id,model,token_count,search_enabled,ltm_enabled,thinking_level,voice_id,tts_temperature,context_summary)
           VALUES($1,'my choice',42,true,false,'high','my voice',0.7,'not provider history')""",
        UID,
    )
    await db_conn.execute("UPDATE chats SET memory_epoch=0 WHERE user_id=$1", UID)
    await db_conn.execute(
        """INSERT INTO active_chat_messages(user_id,role,content)
           SELECT $1::bigint+k,CASE WHEN i%2=0 THEN 'model' ELSE 'user' END,
                  CASE WHEN k=0 THEN 'строка-' ELSE 'other-' END || i
           FROM generate_series(1,$2::integer) i CROSS JOIN (VALUES (0),(1)) AS others(k)
           ORDER BY i,k""",
        UID,
        n,
    )
    recent = await get_direct_research_input(UID)
    full = await get_user_chat(UID)
    assert recent is not None and not isinstance(recent, ChatState) and not hasattr(recent, "history")
    assert recent.owner_id == UID and recent.observed_epoch == 0 and recent.first_owner is None
    assert recent.deep_dive_thread_id == "my thread" and recent.is_deep_dive and not recent.ltm_enabled
    assert (recent.model, recent.thinking_level, recent.voice_id, recent.tts_temperature) == (
        "my choice",
        "high",
        "my voice",
        0.7,
    )
    tail = await db_conn.fetchval("SELECT max(id) FROM active_chat_messages WHERE user_id=$1", UID)
    assert recent._history_tail_id == tail and not recent._legacy_chat_origin and not recent._default_model_pending
    assert len(full.history) == n
    assert (
        recent.recent
        == full.history[-10:]
        == [{"role": "model" if i % 2 == 0 else "user", "parts": [f"строка-{i}"]} for i in range(max(1, n - 9), n + 1)]
    )
