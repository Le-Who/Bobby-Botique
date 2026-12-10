"""Cross a real browser, signed Quart settings routes and independently committed PostgreSQL."""

import asyncio
import json
import os
import shutil
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from hypercorn.asyncio import serve
from hypercorn.config import Config
from quart import Quart, request

from app import voice_engine, web_miniapp
from app.database import db_manager
from app.repos import chats, memory_autosave, memory_consent
from tests.factories import make_valid_init_data

pytestmark = [pytest.mark.integration, pytest.mark.browser, pytest.mark.asyncio]


@pytest.mark.parametrize("initial", [True, False], ids=["stale-on-after-peer-opt-out", "already-off"])
async def test_prompt_only_edit_never_mutates_memory_consent(
    contract_pool, db_conn, unused_tcp_port, monkeypatch, initial
):
    root = Path(__file__).resolve().parents[3]
    user, peer = 469281, 469282
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1),($2,1)", user, peer)
    await db_conn.execute(
        """INSERT INTO chats(user_id,ltm_enabled,system_prompt,token_count)
           VALUES($1,$3,'original prompt',17),($2,true,'other prompt',33)""",
        user,
        peer,
        initial,
    )
    await db_conn.execute("INSERT INTO active_chat_messages(user_id,role,content) VALUES($1,'user','history')", user)
    epoch = await db_conn.fetchval("SELECT memory_epoch FROM chats WHERE user_id=$1", user)
    monkeypatch.setattr(db_manager, "_user_auth_cache", {})
    spies = []
    for obj, method in [
        (chats, "set_ltm_enabled"),
        (memory_consent, "wait_for_private_data_leases"),
        (voice_engine.get_voice_reply_manager(), "purge_user_jobs"),
        (memory_autosave, "cancel_user_memory_tasks"),
    ]:
        spy = AsyncMock(wraps=getattr(obj, method))
        monkeypatch.setattr(obj, method, spy)
        spies.append(spy)

    app = Quart(__name__, template_folder=str(root / "app/templates"), static_folder=str(root / "app/static"))
    app.register_blueprint(web_miniapp.miniapp_blueprint, url_prefix="/webapp")
    observed = []

    @app.after_request
    async def record(response):
        if request.path == "/webapp/api/settings" and request.method == "PATCH":
            async with contract_pool.acquire() as db:
                row = await db.fetchrow(
                    "SELECT ltm_enabled,memory_epoch,system_prompt FROM chats WHERE user_id=$1", user
                )
            observed.append((await request.get_json(), tuple(row), [spy.await_count for spy in spies]))
        return response

    node = shutil.which("node")
    required = os.getenv("GEMAIBOT_REQUIRE_BROWSER_TESTS") == "1"
    if not node:
        if required:
            pytest.fail("Browser contract requires Node.js")
        pytest.skip("Browser contract requires Node.js")

    config = Config()
    config.bind = [f"127.0.0.1:{unused_tcp_port}"]
    config.accesslog = config.errorlog = None
    done = asyncio.Event()
    task = asyncio.create_task(serve(app, config, shutdown_trigger=done.wait))
    proc = None
    try:
        for _ in range(100):
            try:
                _, writer = await asyncio.open_connection("127.0.0.1", unused_tcp_port)
            except ConnectionRefusedError:
                await asyncio.sleep(0.01)
            else:
                writer.close()
                await writer.wait_closed()
                break
        else:
            pytest.fail("Local Mini App fixture did not open its socket")
        signed = make_valid_init_data(web_miniapp.settings.TELEGRAM_BOT_TOKEN, user_id=user)
        # Start Quart's lazy app imports before Chromium's interaction timeout.
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{unused_tcp_port}", trust_env=False) as client:
            assert (await client.get("/webapp/")).status_code == 200
            assert (
                await client.get("/webapp/api/settings", headers={"Authorization": "tma " + signed})
            ).status_code == 200
        proc = await asyncio.create_subprocess_exec(
            node,
            "miniapp_settings_consent.cjs",
            cwd=root / "tests/browser",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        payload = {"base": f"http://127.0.0.1:{unused_tcp_port}", "signed": signed, "initial": initial}
        stdout, _ = await asyncio.wait_for(proc.communicate(json.dumps(payload).encode()), 35)
        output = stdout.decode()
        if not required and "Cannot find module 'playwright'" in output:
            pytest.skip("Browser contract requires locked Playwright dependencies")
        assert proc.returncode == 0, output
    finally:
        if proc and proc.returncode is None:
            proc.kill()
            await proc.wait()
        done.set()
        await task
    assert len(observed) == (2 if initial else 1)
    consent_epoch = observed[0][1][1] if initial else epoch
    if initial:
        assert consent_epoch > epoch  # Global sequence, not previous epoch + 1.
    rows = [(row, calls) for _, row, calls in observed]
    assert rows[-1] == ((False, consent_epoch, "edited prompt"), [int(initial)] * 4), rows
    before_prompt = [({"ltm_enabled": False}, (False, consent_epoch, "original prompt"), [1] * 4)] if initial else []
    assert observed == [
        *before_prompt,
        ({"system_prompt": "edited prompt"}, (False, consent_epoch, "edited prompt"), [int(initial)] * 4),
    ], observed
    assert (
        await db_conn.fetchval("SELECT count(*) FROM active_chat_messages WHERE user_id=$1 AND content='history'", user)
        == 1
    )
    assert tuple(
        await db_conn.fetchrow("SELECT ltm_enabled,system_prompt,token_count FROM chats WHERE user_id=$1", peer)
    ) == (
        True,
        "other prompt",
        33,
    )
    assert await db_conn.fetchval("SELECT token_count FROM chats WHERE user_id=$1", user) == 17
