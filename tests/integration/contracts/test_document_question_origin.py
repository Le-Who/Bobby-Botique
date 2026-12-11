"""Check the read/lease boundary independently of the registered Bot API transport suite."""

from types import SimpleNamespace

import pytest

from app.handlers import ai_document, msg_document
from app.repos import chats

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize("legacy,changed", [(False, False), (True, False), (True, True)])
async def test_selected_question_uses_narrow_physical_origin(db_conn, monkeypatch, legacy, changed):
    uid = 645291
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", uid)
    await db_conn.execute(
        """INSERT INTO chats(user_id,token_count,thinking_level,context_summary,memory_epoch)
           VALUES($1,$2,'high','unrelated summary',0)""",
        uid,
        None if legacy else 9,
    )
    await db_conn.execute(
        "INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','unrelated prior text')", uid
    )
    doc = await db_conn.fetchval(
        "INSERT INTO user_documents(user_id,filename,content,file_hash) VALUES($1,'note','body','fixture') RETURNING id",
        uid,
    )
    read = chats.db_query
    selections, accepted = [], []

    async def observe(sql, *args, **kwargs):
        rows = await read(sql, *args, **kwargs)
        if rows and "thinking_level" in rows[0]:
            selections.append(set(rows[0]))
            if changed:
                await db_conn.execute("UPDATE chats SET memory_epoch=memory_epoch+1 WHERE user_id=$1", uid)
        return rows

    async def body(_, owner, question, thinking_level, *, document_id):
        epoch = await db_conn.fetchval("SELECT memory_epoch FROM private_data_leases WHERE user_id=$1", uid)
        accepted.append((owner, question, document_id, thinking_level, epoch))

    monkeypatch.setattr(chats, "db_query", observe)
    monkeypatch.setattr(ai_document, "_handle_document_question_leased", body)
    message = SimpleNamespace(text="Question")
    await msg_document.handle_document_question(
        SimpleNamespace(effective_user=SimpleNamespace(id=uid), message=message), None, doc
    )
    assert len(selections) == 1 and selections[0].isdisjoint({"messages", "context_summary", "system_prompt"})
    assert accepted == ([] if changed else [(uid, "Question", doc, None if legacy else "high", 0)])
