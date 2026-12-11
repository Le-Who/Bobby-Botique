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
from tests.integration.contracts.miniapp_runtime import bind_miniapp_runtime

pytestmark = [pytest.mark.integration, pytest.mark.browser, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def app_runtime(monkeypatch):
    return bind_miniapp_runtime(monkeypatch)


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

    await _run_browser(app, root, unused_tcp_port, user, initial=initial)
    assert len(observed) == (2 if initial else 1)
    consent_epoch = observed[0][1][1] if initial else epoch
    if initial:
        assert consent_epoch > epoch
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


async def _run_browser(app, root, unused_tcp_port, user, **scenario):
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
        payload = {"base": f"http://127.0.0.1:{unused_tcp_port}", "signed": signed, **scenario}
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


@pytest.mark.parametrize("scenario", ["model", "mixed", "pending-off"])
async def test_admin_managed_model_receipt_matches_persisted_state(
    contract_pool, db_conn, unused_tcp_port, monkeypatch, scenario, app_runtime
):
    root = Path(__file__).resolve().parents[3]
    user, model = 469283, "gemini-2.5-flash"
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", user)
    await db_conn.execute(
        """INSERT INTO chats(user_id,model,search_enabled,ltm_enabled,system_prompt,token_count)
           VALUES($1,$2,false,true,'original prompt',17)""",
        user,
        model,
    )
    monkeypatch.setattr(db_manager, "_user_auth_cache", {})
    app = Quart(__name__, template_folder=str(root / "app/templates"), static_folder=str(root / "app/static"))
    app.register_blueprint(web_miniapp.miniapp_blueprint, url_prefix="/webapp")
    observed = []

    @app.post("/fixture/admin-lock")
    async def lock_model():
        snapshot = await app_runtime.get_snapshot(force=True)
        newer = await app_runtime.set_value(
            "process:chat",
            {"models": [model], "strategy": "sequential", "inherit_user_model": False},
            expected_revision=snapshot.revision,
            actor="isolated-settings-test",
        )
        assert newer.revision > snapshot.revision
        return "", 204

    @app.after_request
    async def observe(response):
        if request.path == "/webapp/api/settings" and request.method == "PATCH":
            async with contract_pool.acquire() as db:
                state = await db.fetchrow(
                    "SELECT model,search_enabled,ltm_enabled,memory_epoch,token_count FROM chats WHERE user_id=$1", user
                )
            observed.append((await request.get_json(), await response.get_json(), tuple(state)))
        return response

    epoch = await db_conn.fetchval("SELECT memory_epoch FROM chats WHERE user_id=$1", user)
    await _run_browser(app, root, unused_tcp_port, user, initial=True, modelCase=scenario)
    mixed, pending_off = scenario != "model", scenario == "pending-off"
    assert len(observed) == 1 + pending_off
    (body, receipt, state), *followup = observed
    assert body.pop("model") != model
    assert body == ({"search_enabled": True} if mixed else {})
    expected = {"ok": True, "managed_model": model, "applied_fields": ["search_enabled"] if mixed else []}
    if not mixed:
        expected["note"] = "no_changes"
    assert receipt == expected
    assert state == (model, mixed, True, epoch, 17)
    if pending_off:
        ((body, receipt, state),) = followup
        assert body == {"ltm_enabled": False} and receipt == {"ok": True}
        assert state[:3] == (model, True, False) and state[3] > epoch and state[4] == 17


@pytest.mark.parametrize("endpoint", ["voices", "roles", "settings"])
async def test_partial_settings_load_preserves_only_the_explicit_draft(db_conn, unused_tcp_port, monkeypatch, endpoint):
    """Delay/lose one real HTTP response, then retry from the UI and verify the independently committed row."""
    root = Path(__file__).resolve().parents[3]
    user = 469284
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", user)
    await db_conn.execute(
        """INSERT INTO chats(user_id,model,system_prompt,temperature,voice_id,token_count)
           VALUES($1,'gemini-2.5-flash','original prompt',1.35,'Kore',17)""",
        user,
    )
    await db_conn.execute("INSERT INTO user_roles(user_id,title,prompt) VALUES($1,'Моя роль','Мой промпт')", user)
    monkeypatch.setattr(db_manager, "_user_auth_cache", {})
    app = Quart(__name__, template_folder=str(root / "app/templates"), static_folder=str(root / "app/static"))
    app.register_blueprint(web_miniapp.miniapp_blueprint, url_prefix="/webapp")
    patches = []

    @app.after_request
    async def record(response):
        if request.path == "/webapp/api/settings" and request.method == "PATCH":
            patches.append((await request.get_json(), response.status_code))
        return response

    await _run_browser(app, root, unused_tcp_port, user, partial=endpoint)
    assert patches == [({"temperature": 1.15}, 200)]
    assert tuple(
        await db_conn.fetchrow(
            "SELECT temperature,voice_id,system_prompt,token_count FROM chats WHERE user_id=$1", user
        )
    ) == (1.15, "Kore", "original prompt", 17)
