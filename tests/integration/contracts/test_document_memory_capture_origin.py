"""An explicit document upload and automatic private memory have different consent."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from docx import Document
from quart import Quart

from app import state, web_miniapp
from app.handlers import msg_document
from app.repos import memory, memory_autosave
from app.utils import multimodal_processor as media
from tests.factories import make_valid_init_data

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize(
    ("scope", "initial", "changes", "expect_memory"),
    [
        ("private", True, (), True),
        ("private", False, (True,), False),
        ("private", True, (False, True), False),
        ("private", True, (False,), False),
        ("supergroup", True, (), False),
        ("private", None, (), False),
    ],
    ids=["permitted", "later-opt-in", "revoke-and-reenable", "revoked", "group", "no-chat"],
)
async def test_docx_upload_keeps_document_but_only_captures_original_private_consent(
    db_conn, tmp_path, monkeypatch, scope, initial, changes, expect_memory
):
    uid = 710431
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", uid)
    if initial is not None:
        await db_conn.execute("INSERT INTO chats(user_id,ltm_enabled,token_count) VALUES($1,$2,0)", uid, initial)
    before = await db_conn.fetchval("SELECT memory_epoch FROM chats WHERE user_id=$1", uid)
    text = "Synthetic example for the local document test. " * 4
    source = tmp_path / "fixture.docx"
    fixture = Document()
    fixture.add_paragraph(text)
    fixture.save(source)
    entered, release = asyncio.Event(), asyncio.Event()

    async def local_download():
        entered.set()
        await release.wait()
        return SimpleNamespace(file_path=str(source))

    document = SimpleNamespace(
        file_name=source.name, file_size=source.stat().st_size, file_unique_id="test-doc", get_file=local_download
    )
    progress = SimpleNamespace(edit_text=AsyncMock())
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=uid),
        effective_chat=SimpleNamespace(type=scope),
        message=SimpleNamespace(document=document, reply_text=AsyncMock(return_value=progress)),
    )
    context = SimpleNamespace(user_data={}, bot=SimpleNamespace(local_mode=True))
    admissions = []

    async def summary(content, key):
        assert text.rstrip() in content
        admissions.append(
            await db_conn.fetchval(
                "SELECT memory_epoch FROM private_data_leases WHERE user_id=$1 AND purpose='ltm:media:document_text'",
                uid,
            )
        )
        return "Synthetic local summary"

    monkeypatch.setattr(media, "summarize_document_text", summary)
    monkeypatch.setattr(media, "_get_api_key_for_media", AsyncMock(return_value=("test-only", None)))
    monkeypatch.setattr(memory, "_get_embedding", AsyncMock(return_value=[0.1] * 768))
    app = Quart(__name__)
    app.register_blueprint(web_miniapp.miniapp_blueprint, url_prefix="/webapp")
    headers = {"Authorization": "tma " + make_valid_init_data(web_miniapp.settings.TELEGRAM_BOT_TOKEN, uid)}
    operation = asyncio.create_task(msg_document.handle_document(update, context))
    try:
        await asyncio.wait_for(entered.wait(), 4)
        for enabled in changes:
            receipt = await app.test_client().patch(
                "/webapp/api/settings", json={"ltm_enabled": enabled}, headers=headers
            )
            assert (receipt.status_code, await receipt.get_json()) == (200, {"ok": True})
        release.set()
        await asyncio.wait_for(operation, 4)
        await memory_autosave.drain_pending_memory_writes(timeout=5)
        assert state.is_in_document_mode(uid) and progress.edit_text.await_count == 1
        documents = await db_conn.fetch("SELECT user_id,filename,content FROM user_documents")
        assert (
            len(documents) == 1
            and tuple(documents[0])[:2] == (uid, source.name)
            and text.rstrip() in documents[0]["content"]
        )
        assert admissions == ([before] if expect_memory else [])
        memory_rows = [
            tuple(r) for r in await db_conn.fetch("SELECT user_id,source_type,content FROM long_term_memory")
        ]
        assert memory_rows == ([(uid, "document_text", "Synthetic local summary")] if expect_memory else [])
        if initial is None:
            assert await db_conn.fetchval("SELECT count(*) FROM chats WHERE user_id=$1", uid) == 0
    finally:
        release.set()
        if not operation.done():
            operation.cancel()
        await asyncio.gather(operation, return_exceptions=True)
        await memory_autosave.cancel_user_memory_tasks(uid)
        state.purge_user_runtime_state(uid)
