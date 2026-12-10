"""Audio capture authorization starts with the voice input, not the end of ASR."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from quart import Quart

from app import web_miniapp
from app.database import db_manager
from app.handlers import msg_voice
from app.repos import memory, memory_autosave
from app.utils import multimodal_processor
from tests.factories import make_valid_init_data

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
USER = 453101
PEER = 453102
AUDIO = b"synthetic voice, not a recording"
FACT = "Synthetic memory fixture"


@pytest.mark.parametrize(
    ("initial", "updates", "scope", "shape", "expected_calls"),
    [
        (True, (), "private", "regular", 1),
        (False, (), "private", "regular", 0),
        (False, (True,), "private", "regular", 0),
        (True, (False,), "private", "regular", 0),
        (True, (False, True), "private", "regular", 0),
        (True, (), "supergroup", "regular", 0),
        (False, (True,), "private", "zero-legacy", 0),
        (True, (), "private", "zero-legacy", 1),
        (False, (), "private", "zero-legacy", 0),
        (None, (True,), "private", "zero-legacy", 0),
        (None, (), "private", "first", 1),
    ],
    ids=[
        "on",
        "off",
        "new-opt-in",
        "opt-out",
        "new-generation",
        "group",
        "legacy-refusal",
        "legacy-on",
        "legacy-off",
        "legacy-unknown",
        "first-chat-default",
    ],
)
async def test_voice_capture_keeps_ingress_consent_through_delayed_asr(
    db_conn, monkeypatch, initial, updates, scope, shape, expected_calls
):
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1),($2,1)", USER, PEER)
    await db_conn.execute("INSERT INTO chats(user_id,ltm_enabled,token_count) VALUES($1,true,0)", PEER)
    if shape == "regular":
        await db_conn.execute("INSERT INTO chats(user_id,ltm_enabled,token_count) VALUES($1,$2,0)", USER, initial)
    elif shape == "zero-legacy":
        await db_conn.execute(
            "INSERT INTO chats(user_id,ltm_enabled,token_count,memory_epoch) VALUES($1,$2,NULL,0)", USER, initial
        )
    monkeypatch.setattr(db_manager, "_user_auth_cache", {})
    app = Quart(__name__)
    app.register_blueprint(web_miniapp.miniapp_blueprint, url_prefix="/webapp")
    signed = {"Authorization": "tma " + make_valid_init_data(web_miniapp.settings.TELEGRAM_BOT_TOKEN, USER)}
    started = asyncio.Event()
    release = asyncio.Event()
    processed = []

    async def asr(data, *, mime_type):
        assert data == AUDIO and mime_type == "audio/ogg"
        started.set()
        await release.wait()
        return "Fixture transcript", "transcription", None

    async def capture(data, key, *, mime_type):
        assert data == AUDIO and mime_type == "audio/ogg"
        processed.append(data)
        return FACT

    monkeypatch.setattr(msg_voice, "get_file_bytes", AsyncMock(return_value=AUDIO))
    monkeypatch.setattr(multimodal_processor, "transcribe_voice", asr)
    monkeypatch.setattr(multimodal_processor, "_transcribe_voice_for_ltm", capture)
    monkeypatch.setattr(multimodal_processor, "_get_api_key_for_media", AsyncMock(return_value=("test-only", None)))
    monkeypatch.setattr(memory, "_get_embedding", AsyncMock(return_value=[0.1] * 768))
    voice = SimpleNamespace(get_file=AsyncMock(), file_unique_id="fixture-voice", duration=1)
    chat = SimpleNamespace(id=USER if scope == "private" else -1035, type=scope)
    update = SimpleNamespace(
        effective_chat=chat,
        effective_user=SimpleNamespace(id=USER),
        message=SimpleNamespace(voice=voice, chat=chat, reply_to_message=None),
    )
    placeholder = SimpleNamespace(chat=chat, edit_text=AsyncMock())
    context = SimpleNamespace(bot=object())
    task = asyncio.create_task(msg_voice.handle_voice_inline(placeholder, update, context))
    try:
        await asyncio.wait_for(started.wait(), 4)
        row = await db_conn.fetchrow("SELECT memory_epoch,ltm_enabled FROM chats WHERE user_id=$1", USER)
        admitted_epoch = row["memory_epoch"]
        assert row["ltm_enabled"] is (True if shape == "first" else initial)
        if shape == "zero-legacy":
            assert admitted_epoch == 0
        assert (
            await db_conn.fetchval(
                "SELECT count(*) FROM private_data_leases WHERE user_id=$1 AND memory_epoch=$2 AND purpose='conversation:voice-ingress'",
                USER,
                admitted_epoch,
            )
            == 1
        )
        for enabled in updates:
            res = await app.test_client().patch("/webapp/api/settings", headers=signed, json={"ltm_enabled": enabled})
            assert (res.status_code, await res.get_json()) == (200, {"ok": True})
        release.set()
        await asyncio.wait_for(task, 4)
        await memory_autosave.drain_pending_memory_writes()
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await memory_autosave.cancel_user_memory_tasks(USER)
    assert any("Fixture transcript" in call.args[0] for call in placeholder.edit_text.await_args_list)
    rows = [tuple(row) for row in await db_conn.fetch("SELECT user_id,content FROM long_term_memory")]
    assert (len(processed), rows) == (expected_calls, [(USER, FACT)] if expected_calls else [])
    assert await db_conn.fetchval("SELECT count(*) FROM private_data_leases") == 0


@pytest.mark.parametrize("owner", ["missing", "blocked"])
async def test_voice_origin_refuses_missing_or_blocked_owner_without_creating_data(db_conn, owner):
    from app.repos.chats import get_voice_capture_origin

    if owner == "blocked":
        await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", USER)
        await db_conn.execute("INSERT INTO chats(user_id,private_data_blocked) VALUES($1,true)", USER)
    assert await get_voice_capture_origin(USER) is None
    assert await db_conn.fetchval("SELECT count(*) FROM chats WHERE user_id=$1", USER) == int(owner == "blocked")
    assert await db_conn.fetchval("SELECT count(*) FROM private_data_leases") == 0
