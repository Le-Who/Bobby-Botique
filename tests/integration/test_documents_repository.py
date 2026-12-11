"""Document retention and copy identity against the migrated PostgreSQL schema.

The existing disposable connection fixture owns the outer rollback. Repository
transactions use savepoints here; concurrent ownership has separate offline
barrier tests, and these cases do not claim commit-acknowledgment coverage.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import asyncpg
import pytest

from app.documents import repository

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


async def saved_documents(conn, user_id):
    rows = await conn.fetch(
        "SELECT id, filename, content, file_hash FROM user_documents WHERE user_id = $1 "
        "ORDER BY created_at DESC, id DESC",
        user_id,
    )
    return [dict(row) for row in rows]


async def test_retention_ties_duplicates_and_forced_copy_identity(db_conn_with_user, test_user_id, monkeypatch):
    conn = db_conn_with_user
    monkeypatch.setattr(repository.settings, "MAX_DOCUMENTS_PER_USER", 3)
    for name in ("alpha", "beta", "gamma"):
        assert await repository.save_document_content(test_user_id, name + ".pdf", name, 1, name) is None
    await conn.execute(
        "UPDATE user_documents SET created_at = TIMESTAMPTZ '2000-01-01 00:00:00+00' WHERE user_id = $1", test_user_id
    )
    original_gamma = (await saved_documents(conn, test_user_id))[0]

    await repository.save_document_content(test_user_id, "delta.pdf", "delta", 1, "delta")
    before = await saved_documents(conn, test_user_id)
    assert [row["filename"] for row in before] == ["delta.pdf", "gamma.pdf", "beta.pdf"]
    duplicate = await repository.save_document_content(test_user_id, "ordinary.pdf", "gamma", 1, "gamma")
    assert duplicate["id"] == original_gamma["id"]
    assert await saved_documents(conn, test_user_id) == before

    assert (
        await repository.save_document_content(
            test_user_id, "forced.pdf", "gamma", 1, "gamma", skip_duplicate_check=True
        )
        is None
    )
    copies = await saved_documents(conn, test_user_id)
    assert [row["filename"] for row in copies] == ["forced.pdf", "delta.pdf", "gamma.pdf"]
    assert copies[-1]["id"] == original_gamma["id"]
    assert copies[0]["file_hash"].startswith("gamma:copy:")
    assert copies[-1]["file_hash"] == "gamma"

    await conn.execute("DELETE FROM user_documents WHERE id = $1 AND user_id = $2", original_gamma["id"], test_user_id)
    duplicate = await repository.check_duplicate_file(test_user_id, "gamma", "ordinary.pdf")
    assert duplicate["id"] == copies[0]["id"]
    atomic_duplicate = await repository.save_document_content(test_user_id, "ordinary.pdf", "gamma", 1, "gamma")
    assert atomic_duplicate["id"] == copies[0]["id"]


@pytest.mark.parametrize("failure_after", ["INSERT INTO user_documents", "DELETE FROM user_documents"])
async def test_mutation_failure_rolls_back_insert_and_retention(
    db_conn_with_user, test_user_id, monkeypatch, failure_after
):
    conn = db_conn_with_user
    monkeypatch.setattr(repository.settings, "MAX_DOCUMENTS_PER_USER", 1)
    await repository.save_document_content(test_user_id, "saved.pdf", "saved", 1, "saved")
    before = await saved_documents(conn, test_user_id)
    real_query = repository.database.db_query

    async def fail_after_mutation(query, *args, **kwargs):
        result = await real_query(query, *args, **kwargs)
        if query.lstrip().startswith(failure_after):
            raise asyncpg.PostgresError("synthetic failure after real document mutation")
        return result

    monkeypatch.setattr(repository.database, "db_query", fail_after_mutation)
    with pytest.raises(asyncpg.PostgresError, match="synthetic failure"):
        await repository.save_document_content(test_user_id, "rejected.pdf", "rejected", 1, "rejected")
    assert await saved_documents(conn, test_user_id) == before


async def test_new_save_survives_retention_inside_an_earlier_opened_transaction(
    db_conn_with_user, test_user_id, monkeypatch
):
    conn = db_conn_with_user
    monkeypatch.setattr(repository.settings, "MAX_DOCUMENTS_PER_USER", 1)
    await conn.execute(
        "INSERT INTO user_documents(user_id, filename, content, file_hash, created_at) "
        "VALUES($1, 'existing.pdf', 'existing', 'existing', clock_timestamp())",
        test_user_id,
    )
    await repository.save_document_content(test_user_id, "new.pdf", "new", 1, "new")

    assert [row["filename"] for row in await saved_documents(conn, test_user_id)] == ["new.pdf"]


async def test_availability_matches_own_text_not_the_reported_file_size(db_conn_with_user, test_user_id):
    conn = db_conn_with_user
    for content, size in ((None, 77), ("", 77), (" \n\u00a0", 0), ("🧭Ж" * 50_000, None)):
        document_id = await conn.fetchval(
            "INSERT INTO user_documents (user_id, filename, content, file_size) VALUES ($1, 'fixture', $2, $3) RETURNING id",
            test_user_id,
            content,
            size,
        )
        assert await repository.has_document_content(document_id, test_user_id) is bool(content)
        assert await repository.get_document_content(document_id, test_user_id) == content
        assert not await repository.has_document_content(document_id, test_user_id + 1)
        assert await repository.get_document_content(document_id, test_user_id + 1) is None
        await conn.execute("DELETE FROM user_documents WHERE id = $1", document_id)
        assert not await repository.has_document_content(document_id, test_user_id)


@pytest.fixture
async def documents_as_nonowner(db_conn_with_user, test_user_id):
    conn = db_conn_with_user
    other = test_user_id + 1
    await conn.execute("INSERT INTO users(user_id) VALUES($1)", other)

    async def save(owner, filename):
        return await conn.fetchval(
            "INSERT INTO user_documents (user_id, filename, content) VALUES ($1,$2,'test text') RETURNING id",
            owner,
            filename,
        )

    first, retained, unrelated = (
        await save(test_user_id, "answer.pdf"),
        await save(test_user_id, "retained.pdf"),
        await save(other, "other.pdf"),
    )
    role = "document_reader_test_" + uuid4().hex
    await conn.execute(f'CREATE ROLE "{role}" NOSUPERUSER NOBYPASSRLS NOLOGIN')
    await conn.execute(f'GRANT USAGE ON SCHEMA public TO "{role}"')
    await conn.execute(f'GRANT SELECT, DELETE ON public.user_documents TO "{role}"')
    await conn.execute(f'SET LOCAL ROLE "{role}"')
    assert await conn.fetchval("SELECT NOT (rolsuper OR rolbypassrls) FROM pg_roles WHERE rolname = current_user")
    return conn, first, retained, unrelated


async def test_owned_document_metadata_preserves_tenant_and_projection(documents_as_nonowner, test_user_id):
    conn, own, _, unrelated = documents_as_nonowner
    metadata = await repository.get_document_by_id(own, test_user_id)
    assert metadata["filename"] == "answer.pdf"
    assert set(metadata) == {"id", "filename", "file_size", "file_hash", "pages", "created_at"}
    assert await repository.get_document_by_id(unrelated, test_user_id) is None
    assert await repository.get_document_by_id(own, test_user_id + 1) is None
    assert not await conn.fetchval("SELECT current_setting('app.user_id', true)")
    assert await conn.fetchval("SELECT current_setting('app.is_admin', true)") in (None, "", "false")


@pytest.mark.parametrize("case", ["owned", "foreign", "removed"])
async def test_delete_callback_confirms_only_its_own_returned_row(
    documents_as_nonowner, test_user_id, monkeypatch, case
):
    from app import database
    from app.handlers import cb_documents
    from app.i18n import t

    conn, own, retained, unrelated = documents_as_nonowner
    document = unrelated if case == "foreign" else own
    get_metadata = cb_documents.get_document_by_id

    async def metadata_before_delete(doc_id, uid):
        metadata = await get_metadata(doc_id, uid)
        if case == "removed":
            async with conn.transaction():
                await database.set_user_context(uid, False, conn=conn)
                await conn.execute("DELETE FROM user_documents WHERE id=$1 AND user_id=$2", doc_id, uid)
                await database.clear_user_context(conn=conn)
        return metadata

    cleared = Mock()
    monkeypatch.setattr(cb_documents, "ensure_state_loaded", AsyncMock())
    monkeypatch.setattr(cb_documents.state, "cancel_interaction", AsyncMock())
    monkeypatch.setattr(cb_documents, "clear_document_state", cleared)
    monkeypatch.setattr(cb_documents, "get_document_by_id", metadata_before_delete)
    monkeypatch.setattr(cb_documents, "get_selected_document_id", lambda _uid: own)
    query = SimpleNamespace(
        data=f"doc:delete_document:{document}",
        from_user=SimpleNamespace(id=test_user_id),
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    await cb_documents.document_callback(SimpleNamespace(callback_query=query), SimpleNamespace(user_data={}))
    expected = {
        "owned": "🗑️ Документ 'answer.pdf' удален.",
        "foreign": t("doc.not_found"),
        "removed": t("doc.delete_error"),
    }
    assert query.answer.await_args.args == (expected[case],)
    assert cleared.call_count == query.edit_message_text.await_count == int(case == "owned")
    assert await repository.has_document_content(own, test_user_id) is (case == "foreign")
    assert await repository.has_document_content(retained, test_user_id)
    assert await repository.has_document_content(unrelated, test_user_id + 1)
    assert not await repository.delete_document(unrelated, test_user_id)
    if case != "foreign":
        assert not await repository.delete_document(own, test_user_id)
    assert not await conn.fetchval("SELECT current_setting('app.user_id', true)")
