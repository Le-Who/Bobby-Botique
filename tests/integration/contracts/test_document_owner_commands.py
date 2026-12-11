"""Committed delete receipts under fault injection on a disposable PostgreSQL database."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import asyncpg
import pytest

from app import database
from app.documents import repository
from app.handlers import cb_documents
from app.i18n import t

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize("failures", [1, 4])
async def test_document_button_acknowledges_only_committed_delete(
    contract_database_url, db_conn, monkeypatch, failures
):
    uid = 731001
    await db_conn.execute("INSERT INTO users (user_id) VALUES($1)", uid)
    own, retained = [
        await db_conn.fetchval(
            "INSERT INTO user_documents(user_id,filename,content) VALUES($1,$2,'fixture') RETURNING id", uid, name
        )
        for name in ("selected.pdf", "retained.pdf")
    ]
    role = "document_commit_test_" + uuid4().hex
    await db_conn.execute(f'CREATE ROLE "{role}" NOSUPERUSER NOBYPASSRLS NOLOGIN')
    try:
        await db_conn.execute(f'GRANT USAGE ON SCHEMA public TO "{role}"')
        await db_conn.execute(f'GRANT SELECT,DELETE ON user_documents TO "{role}"')

        async def assume_role(conn):
            await conn.execute(f'SET ROLE "{role}"')

        async with asyncpg.create_pool(contract_database_url, min_size=1, max_size=1, setup=assume_role) as pool:
            assert not await pool.fetchval("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user")
            monkeypatch.setattr(database.db_manager, "pool", pool)
            monkeypatch.setattr(cb_documents, "ensure_state_loaded", AsyncMock())
            monkeypatch.setattr(cb_documents.state, "cancel_interaction", AsyncMock())
            monkeypatch.setattr(cb_documents, "get_selected_document_id", lambda user: own)
            cleared = Mock()
            monkeypatch.setattr(cb_documents, "clear_document_state", cleared)
            monkeypatch.setattr(database.asyncio, "sleep", AsyncMock())
            query = SimpleNamespace(
                data=f"doc:delete_document:{own}",
                from_user=SimpleNamespace(id=uid),
                answer=AsyncMock(),
                edit_message_text=AsyncMock(),
            )
            actual_query = database.db_query
            deletes = 0
            awaiting_cleanup = None

            async def fail_cleanup(sql, *args, conn=None, **kwargs):
                nonlocal deletes, awaiting_cleanup
                if awaiting_cleanup is conn and conn is not None and "set_config('app.user_id', '', true)" in sql:
                    awaiting_cleanup = None
                    if deletes <= failures:
                        assert conn.is_in_transaction()
                        await conn.execute("SELECT 1 / 0")
                result = await actual_query(sql, *args, conn=conn, **kwargs)
                if sql.lstrip().startswith("DELETE FROM user_documents"):
                    assert len(result) == 1 and result[0]["id"] == own
                    deletes += 1
                    awaiting_cleanup = conn
                return result

            monkeypatch.setattr(database, "db_query", fail_cleanup)
            await cb_documents.document_callback(SimpleNamespace(callback_query=query), SimpleNamespace(user_data={}))
            exists = await db_conn.fetchval("SELECT EXISTS(SELECT 1 FROM user_documents WHERE id=$1)", own)
            succeeded = failures == 1
            assert exists is not succeeded
            assert cleared.call_count == query.edit_message_text.await_count == int(succeeded)
            assert query.answer.await_args.args == (
                ("🗑️ Документ 'selected.pdf' удален." if succeeded else t("doc.delete_error")),
            )
            assert deletes == min(failures + 1, 4)
            assert await repository.has_document_content(retained, uid)
    finally:
        await db_conn.execute(f'DROP OWNED BY "{role}"')
        await db_conn.execute(f'DROP ROLE "{role}"')
