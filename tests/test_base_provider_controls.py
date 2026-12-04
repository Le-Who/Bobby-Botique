"""Prove the shared provider settings through web, Telegram and real policy readers."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.runtime_settings import store
from app.runtime_settings.lifecycle import runtime_settings_scope
from tests.test_runtime_settings_store import Database


async def test_base_and_numeric_settings_share_revision_and_restore(monkeypatch):
    from app import web_controls
    from app.config import get_primary_provider, settings
    from app.handlers.cmd_admin import set_provider_command
    from app.repos import keys, provider_keys, settings_repo
    from app.runtime_settings import models
    from app.runtime_settings.budgets import effective
    from app.web import quart_app

    backend = store.RuntimeSettingsStore()
    monkeypatch.setattr(store.db.db_manager, "pool", Database())
    for name in ("get_snapshot", "set_value", "reset_value"):
        monkeypatch.setattr(store, name, getattr(backend, name))
    monkeypatch.setattr(web_controls, "get_state", backend.get_state)
    monkeypatch.setattr(web_controls, "restore_revision", backend.restore_revision)
    monkeypatch.setattr(models, "get_snapshot", backend.get_snapshot)
    monkeypatch.setattr(keys, "get_model_daily_limits", AsyncMock(return_value={}))
    monkeypatch.setattr(settings, "PRIMARY_PROVIDER", "gemini")

    async def legacy(key, default=""):
        return {"primary_provider": "freetheai", "provider_key:pollinations": "synthetic-pollinations-secret"}.get(
            key, default
        )

    monkeypatch.setattr(settings_repo, "get_global_setting", legacy)
    monkeypatch.setattr(provider_keys, "get_global_setting", legacy)
    client = quart_app.test_client()
    async with client.session_transaction() as session:
        session.update(authenticated=True, controls_csrf="test-csrf")
    headers = {"X-CSRF-Token": "test-csrf"}

    async def save(section, identity, value, revision, *, reset=False):
        return await client.post(
            "/api/admin/controls",
            json={"section": section, "id": identity, "value": value, "expected_revision": revision, "reset": reset},
            headers=headers,
        )

    async def state():
        response = await client.get("/api/admin/controls")
        assert response.status_code == 200
        return await response.get_json()

    first = await state()
    assert first["base_provider"]["source"] == "legacy"
    assert first["base_provider"]["provider"] == await get_primary_provider() == "freetheai"
    assert first["base_provider"]["readiness"]["pollinations"] == {"configured": True, "source": "db"}
    assert "synthetic-pollinations-secret" not in str(first)
    assert (await save("provider", "base", "openrouter", 0)).status_code == 200
    assert await get_primary_provider() == "openrouter"

    update = SimpleNamespace(message=SimpleNamespace(reply_text=AsyncMock()), effective_user=SimpleNamespace(id=123))
    await set_provider_command.__wrapped__(update, SimpleNamespace(args=["opencode"]))
    update.message.reply_text.assert_awaited_once()
    assert (await state())["base_provider"]["provider"] == "opencode"
    assert (await save("budget", "research", {"max_pages": True}, 2)).status_code == 400
    assert (await save("budget", "research", {"max_pages": 0, "max_iterations": 2}, 2)).status_code == 200
    assert (await save("budget", "gemini-image", {"daily_per_key": 0}, 3)).status_code == 200
    assert (await save("budget", "heavy-callbacks", {"max_concurrent": 5}, 4)).status_code == 200
    assert (await save("budget", "research", {"max_pages": 3}, 4)).status_code == 409
    assert (await save("provider", "base", None, 5, reset=True)).status_code == 200
    assert await get_primary_provider() == "gemini"

    restore = await client.post(
        "/api/admin/controls/restore", headers=headers, json={"revision": 5, "expected_revision": 6}
    )
    assert restore.status_code == 200
    restored = await state()
    assert restored["base_provider"]["provider"] == "opencode"
    assert any(row["changed_keys"] == ["budget:heavy-callbacks"] for row in restored["history"])
    snapshot = await backend.get_snapshot()
    assert effective("research", snapshot)["max_pages"] == 0
    assert effective("gemini-image", snapshot)["daily_per_key"] == 0
    assert effective("heavy-callbacks", snapshot)["max_concurrent"] == 5


@pytest.mark.parametrize("process,transport", [("live", "standard"), ("live.vertex", "vertex_internet")])
async def test_live_transport_opens_saved_model_from_legacy_inheriting_plan(monkeypatch, process, transport):
    from app.web_miniapp import _resolve_live_transport

    client = object()
    monkeypatch.setattr("app.providers.gemini.get_live_api_client", lambda: client)
    monkeypatch.setattr("app.providers.gemini.get_vertex_live_client", lambda: client)
    monkeypatch.setattr("app.web_miniapp._get_live_model_cooldown_seconds", AsyncMock(return_value=0))
    model = "gemini-live-saved-test"
    snapshot = store.SettingsSnapshot(12, {f"process:{process}": {"models": [model], "inherit_user_model": True}})
    async with runtime_settings_scope(snapshot):
        actual, selected, _, error, _ = await _resolve_live_transport(
            transport_mode=transport,
            system_instruction="test",
            resumption_handle=None,
            voice_name="Rasalgethi",
            thinking_level="auto",
        )
    assert actual is client
    assert selected == model
    assert error is None
