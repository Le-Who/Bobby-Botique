import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.providers import pollinations
from app.runtime_settings import pollinations_images, store
from app.runtime_settings.lifecycle import runtime_settings_scope
from tests.test_runtime_settings_store import Database


@pytest.mark.asyncio
async def test_controls_validate_save_conflict_and_restore_pollinations_images(monkeypatch):
    from app import web_controls
    from app.repos import keys, settings_repo
    from app.web import quart_app

    db = Database()
    backend = store.RuntimeSettingsStore()
    monkeypatch.setattr(store.db.db_manager, "pool", db)
    for name in ("get_snapshot", "set_value", "reset_value"):
        monkeypatch.setattr(store, name, getattr(backend, name))
    monkeypatch.setattr(web_controls, "get_state", backend.get_state)
    monkeypatch.setattr(web_controls, "restore_revision", backend.restore_revision)
    monkeypatch.setattr(keys, "get_model_daily_limits", AsyncMock(return_value={}))
    monkeypatch.setattr(settings_repo, "get_global_setting", AsyncMock(return_value=None))
    catalog = AsyncMock(
        return_value=[
            {"id": "tongyi-mai/z-image-turbo", "aliases": ["zimage"], "title": "Z-Image Turbo", "paid_only": False},
            {"id": "openai/gpt-image-1-mini", "aliases": ["gptimage"], "title": "GPT Image Mini", "paid_only": True},
        ]
    )
    monkeypatch.setattr(pollinations, "fetch_models", catalog)

    client = quart_app.test_client()
    assert (await client.get("/api/admin/controls/pollinations-image-models")).status_code == 401
    async with client.session_transaction() as session:
        session.update(authenticated=True, controls_csrf="test-csrf")
    headers = {"X-CSRF-Token": "test-csrf"}
    assert (await client.get("/api/admin/controls/pollinations-image-models")).status_code == 200

    async def save(value, revision, *, section="image", identity="pollinations"):
        return await client.post(
            "/api/admin/controls",
            json={"section": section, "id": identity, "value": value, "expected_revision": revision},
            headers=headers,
        )

    assert (await save({"img_smart": "unlisted"}, 0)).status_code == 400
    assert (await save({"requests_per_hour": True}, 0)).status_code == 400
    assert (await save({"inline_manual_selection": "false"}, 0)).status_code == 400
    assert (await save({"inline_manual_selection": 0}, 0)).status_code == 400
    assert (await save({"draw_models": ["zimage", "tongyi-mai/z-image-turbo"]}, 0)).status_code == 400
    assert (
        await save({"models": ["zimage", "gptimage"]}, 0, section="process", identity="image.pollinations")
    ).status_code == 200
    assert (
        await save({"img_smart": "gptimage", "requests_per_hour": 2, "inline_manual_selection": False}, 1)
    ).status_code == 200
    assert (await save({"requests_per_hour": 1}, 1)).status_code == 409

    catalog.side_effect = httpx.ConnectError("catalog offline")
    assert (await save({"img_smart": "zimage"}, 2)).status_code == 503
    saved = {"img_smart": "openai/gpt-image-1-mini", "requests_per_hour": 0, "inline_manual_selection": False}
    assert (await save(saved, 2)).status_code == 200
    response = await client.get("/api/admin/controls")
    assert response.status_code == 200
    state = (await response.get_json())["pollinations_images"]
    assert state["legacy_models"] == ["tongyi-mai/z-image-turbo", "openai/gpt-image-1-mini"]
    assert state["draw_model_plan"] == state["legacy_models"]
    assert state["effective"]["img_turbo"] == "tongyi-mai/z-image-turbo"
    assert state["baseline"]["inline_manual_selection"] is True
    assert state["effective"]["inline_manual_selection"] is False
    assert state["overrides"] == saved

    restored = await client.post(
        "/api/admin/controls/restore", headers=headers, json={"revision": 1, "expected_revision": 3}
    )
    assert restored.status_code == 200
    persistent = await backend.get_snapshot(force=True)
    assert pollinations_images.KEY not in persistent.values
    assert pollinations_images.status(persistent)["effective"]["inline_manual_selection"] is True
    assert pollinations_images.image_model_plan("img_smart", persistent) == (
        "tongyi-mai/z-image-turbo",
        "openai/gpt-image-1-mini",
    )
    catalog.side_effect = None
    assert (await save({"img_smart": ["gptimage"] * 13}, 4)).status_code == 400
    assert (await save({"img_smart": ["gptimage", "missing"]}, 4)).status_code == 400
    assert (await save({"img_smart": ["gptimage", "gptimage", "zimage"], "img_art": "zimage"}, 4)).status_code == 200
    state = (await (await client.get("/api/admin/controls")).get_json())["pollinations_images"]
    assert state["inline_model_plans"]["img_smart"] == [
        "openai/gpt-image-1-mini",
        "openai/gpt-image-1-mini",
        "tongyi-mai/z-image-turbo",
    ]
    assert state["inline_model_plans"]["img_art"] == ["tongyi-mai/z-image-turbo"]
    restored = await client.post(
        "/api/admin/controls/restore", headers=headers, json={"revision": 3, "expected_revision": 5}
    )
    assert restored.status_code == 200
    restored_state = await backend.get_snapshot(force=True)
    assert pollinations_images.image_model_plan("img_smart", restored_state) == ("openai/gpt-image-1-mini",)
    assert pollinations_images.status(restored_state)["effective"]["inline_manual_selection"] is False

    reset = await client.post(
        "/api/admin/controls",
        json={"section": "image", "id": "pollinations", "reset": True, "expected_revision": 6},
        headers=headers,
    )
    assert reset.status_code == 200
    reset_state = await backend.get_snapshot(force=True)
    assert pollinations_images.status(reset_state)["effective"]["inline_manual_selection"] is True


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ({}, ["provider/baseline"]),
        (
            {"process:image.pollinations": {"models": ["provider/legacy", "provider/reserve"]}},
            ["provider/legacy", "provider/reserve"],
        ),
        (
            {"process:image.pollinations": {"models": ["provider/legacy"], "inherit_user_model": True}},
            ["provider/baseline", "provider/legacy"],
        ),
        (
            {
                "process:image.pollinations": {"models": ["provider/legacy", "provider/reserve"]},
                pollinations_images.KEY: {"draw_default": "provider/explicit", "requests_per_hour": 2},
            },
            ["provider/explicit"],
        ),
    ],
)
def test_pollinations_status_lists_active_draw_chain(monkeypatch, values, expected):
    monkeypatch.setattr(pollinations_images.settings, "POLLINATIONS_DEFAULT_IMAGE_MODEL", "provider/baseline")
    snapshot = store.SettingsSnapshot(3, values)

    state = pollinations_images.status(snapshot)
    assert state["draw_model_plan"] == expected
    assert state["effective"]["draw_default"] == expected[0]


@pytest.mark.asyncio
async def test_selected_and_inherited_models_hit_provider_under_one_attempt_budget(monkeypatch):
    from app import cache
    from app.repos import provider_keys

    monkeypatch.setattr(cache, "redis_client", None)
    monkeypatch.setattr(cache, "redis_url", None)
    monkeypatch.setattr(pollinations_images, "_local_hour", -1)
    monkeypatch.setattr(pollinations_images, "_local_count", 0)
    monkeypatch.setattr(provider_keys, "get_provider_key", AsyncMock(return_value="test-key"))
    calls = []

    def respond(request):
        assert request.url.path == "/v1/images/generations"
        payload = json.loads(request.content)
        calls.append(payload["model"])
        if payload["model"] == "provider/legacy-primary":
            return httpx.Response(503)
        return httpx.Response(200, json={"data": [{"b64_json": "aW1hZ2U="}]})

    original = httpx.AsyncClient
    monkeypatch.setattr(
        pollinations.httpx, "AsyncClient", lambda **kwargs: original(transport=httpx.MockTransport(respond), **kwargs)
    )
    snapshot = store.SettingsSnapshot(
        7,
        {
            pollinations_images.KEY: {"img_smart": "provider/smart", "requests_per_hour": 4},
            "process:image.pollinations": {"models": ["provider/legacy-primary", "provider/legacy-reserve"]},
        },
    )
    provider = pollinations.PollinationsProvider()
    async with runtime_settings_scope(snapshot):
        assert await pollinations_images.get_inline_image_model("img_smart") == "provider/smart"
        assert (await provider.generate("cat", preset="img_smart")).model_used == "provider/smart"
        assert (await provider.generate("cat", preset="draw_default")).model_used == "provider/legacy-reserve"
        assert (await provider.generate("cat", model="provider/explicit")).model_used == "provider/explicit"
        assert (await provider.generate("cat", preset="img_art")).error_message == "pollinations_quota_exhausted"
    assert calls == ["provider/smart", "provider/legacy-primary", "provider/legacy-reserve", "provider/explicit"]


@pytest.mark.asyncio
async def test_configured_redis_failure_never_resets_pollinations_to_process_counter(monkeypatch):
    from app import cache
    from app.repos import provider_keys

    monkeypatch.setattr(cache, "redis_url", "redis://test.invalid")
    monkeypatch.setattr(provider_keys, "get_provider_key", AsyncMock(return_value="test-key"))
    reserve = AsyncMock(side_effect=ConnectionError("synthetic"))
    monkeypatch.setattr(cache, "redis_client", SimpleNamespace(eval=reserve))
    provider = pollinations.PollinationsProvider()
    post = AsyncMock()
    monkeypatch.setattr(provider, "_try_post", post)
    snapshot = store.SettingsSnapshot(7, {pollinations_images.KEY: {"requests_per_hour": 5}})
    async with runtime_settings_scope(snapshot):
        assert (await provider.generate("cat")).error_message == "pollinations_quota_unavailable"
        monkeypatch.setattr(cache, "redis_client", None)
        assert (await provider.generate("cat")).error_message == "pollinations_quota_unavailable"
    reserve.assert_awaited_once()
    post.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("external_cancel", [False, True], ids=["timeout", "cancel"])
async def test_pollinations_deadline_and_cancellation_close_the_dispatched_attempt(
    monkeypatch, caplog, external_cancel
):
    from app.repos import provider_keys

    monkeypatch.setattr(provider_keys, "get_provider_key", AsyncMock(return_value="test-key"))
    started = asyncio.Event()
    stopped = asyncio.Event()
    calls = []

    async def respond(request):
        model = json.loads(request.content)["model"]
        calls.append(model)
        if model == "provider/primary":
            return httpx.Response(503)
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    original = httpx.AsyncClient
    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(pollinations.httpx, "AsyncClient", lambda **kwargs: original(transport=transport, **kwargs))
    provider = pollinations.PollinationsProvider()
    snapshot = store.SettingsSnapshot(
        7,
        {
            pollinations_images.KEY: {"timeout_seconds": 1},
            "process:image.pollinations": {"models": ["provider/primary", "provider/reserve"]},
        },
    )
    caplog.set_level(logging.INFO)
    async with runtime_settings_scope(snapshot):
        if external_cancel:
            operation = asyncio.create_task(provider.generate("cat", preset="draw_default"))
            await asyncio.wait_for(started.wait(), timeout=1)
            operation.cancel()
            with pytest.raises(asyncio.CancelledError):
                await operation
        else:
            result = await provider.generate("cat", preset="draw_default")
            assert result.error_message == "timeout"
            assert result.model_used == "provider/reserve"
    assert calls == ["provider/primary", "provider/reserve"]
    assert stopped.is_set()
    start, terminal = [
        record.__dict__
        for record in caplog.records
        if record.__dict__.get("model") == "provider/reserve"
        and record.__dict__.get("_event_name") in {"workload.attempt_started", "workload.attempt_finished"}
    ]
    assert start["_event_name"] == "workload.attempt_started"
    assert terminal["_event_name"] == "workload.attempt_finished"
    assert start["attempt_id"] == terminal["attempt_id"]
    assert terminal["reason_code"] == ("cancelled" if external_cancel else "timeout")
    assert terminal["outcome"] == ("cancelled" if external_cancel else "failed")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "error", "attempts"),
    [
        (503, None, ["provider/one", "provider/one", "provider/two"]),
        (400, None, ["provider/one", "provider/two"]),
        (400, {"code": "BAD_REQUEST", "details": {"name": "UpstreamError"}}, ["provider/one", "provider/two"]),
        (400, {"code": "unsupported_parameter"}, ["provider/one", "provider/two"]),
        (400, {"code": "BAD_REQUEST", "details": {"name": "ValidationError"}}, ["provider/one"]),
        (400, {"code": "content_policy_violation"}, ["provider/one"]),
        (400, {"type": "content_filter"}, ["provider/one"]),
        (400, "Content policy violation", ["provider/one"]),
        (402, None, ["provider/one"]),
        (403, None, ["provider/one"]),
        (422, None, ["provider/one"]),
    ],
)
async def test_explicit_inline_plan_retries_only_recoverable_requests(monkeypatch, status, error, attempts):
    from app import cache
    from app.repos import provider_keys

    monkeypatch.setattr(cache, "redis_client", None)
    monkeypatch.setattr(cache, "redis_url", None)
    monkeypatch.setattr(pollinations_images, "_local_hour", -1)
    monkeypatch.setattr(pollinations_images, "_local_count", 0)
    monkeypatch.setattr(provider_keys, "get_provider_key", AsyncMock(return_value="test-key"))
    bodies = []

    def respond(request):
        body = json.loads(request.content)
        bodies.append(body)
        if body["model"] != "provider/two":
            if isinstance(error, str):
                return httpx.Response(status, text=error)
            return httpx.Response(status, json={"error": error}) if error else httpx.Response(status)
        return httpx.Response(200, json={"data": [{"b64_json": "aW1hZ2U="}]})

    original = httpx.AsyncClient
    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(pollinations.httpx, "AsyncClient", lambda **kwargs: original(transport=transport, **kwargs))
    snapshot = store.SettingsSnapshot(
        9,
        {
            pollinations_images.KEY: {
                "img_smart": ["provider/one", "provider/one", "provider/two"],
                "requests_per_hour": 10,
            }
        },
    )
    async with runtime_settings_scope(snapshot):
        result = await pollinations.PollinationsProvider().generate(
            "A penguin", seed=-1, width=768, height=1024, enhance=True, negative_prompt="unused", preset="img_smart"
        )
    assert [body["model"] for body in bodies] == attempts
    assert result.success == (attempts[-1] == "provider/two")
    assert result.model_used == attempts[-1]
    first_seed = bodies[0]["seed"]
    assert 1 <= first_seed <= 2_147_483_647
    assert all(
        body
        == {
            "prompt": "A penguin",
            "model": model,
            "size": "768x1024",
            "response_format": "b64_json",
            "seed": first_seed,
        }
        for body, model in zip(bodies, attempts, strict=True)
    )
    assert pollinations_images._local_count == len(attempts)


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["timeout", "rate_limit"])
async def test_inline_attempt_budget_leaves_time_for_a_reserve_and_honors_retry_after(monkeypatch, first):
    from app.repos import provider_keys

    monkeypatch.setattr(provider_keys, "get_provider_key", AsyncMock(return_value="test-key"))
    calls = []

    async def respond(request):
        model = json.loads(request.content)["model"]
        calls.append(model)
        if model == "provider/one":
            if first == "timeout":
                await asyncio.Event().wait()
            return httpx.Response(429, headers={"Retry-After": "10"})
        return httpx.Response(200, json={"data": [{"b64_json": "aW1hZ2U="}]})

    original = httpx.AsyncClient
    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(pollinations.httpx, "AsyncClient", lambda **kwargs: original(transport=transport, **kwargs))
    snapshot = store.SettingsSnapshot(
        9,
        {
            pollinations_images.KEY: {
                "img_smart": ["provider/one", "provider/two"],
                "timeout_seconds": 1,
            }
        },
    )
    async with runtime_settings_scope(snapshot):
        result = await pollinations.PollinationsProvider().generate("A penguin", preset="img_smart")
    if first == "timeout":
        assert calls == ["provider/one", "provider/two"]
        assert result.success and result.model_used == "provider/two"
    else:
        assert calls == ["provider/one"]
        assert result.error_message == "http_429"


@pytest.mark.asyncio
@pytest.mark.parametrize("override, sends", [({}, 2), ({"img_turbo": "zimage"}, 1), ({"img_turbo": ["zimage"]}, 1)])
async def test_inline_default_retries_once_and_an_explicit_single_model_opts_out(monkeypatch, override, sends):
    from app.repos import provider_keys

    monkeypatch.setattr(provider_keys, "get_provider_key", AsyncMock(return_value="test-key"))
    provider = pollinations.PollinationsProvider()
    post = AsyncMock(return_value=pollinations.PollinationsResult(False, model_used="zimage", fallback="any"))
    monkeypatch.setattr(provider, "_try_post", post)
    async with runtime_settings_scope(store.SettingsSnapshot(2, {pollinations_images.KEY: override})):
        await provider.generate("A penguin", preset="img_turbo")
    assert [call.kwargs["model"] for call in post.await_args_list] == ["zimage"] * sends


@pytest.mark.asyncio
async def test_draw_uses_live_choices_within_telegram_callback_size_and_keeps_default_editable(monkeypatch):
    from app.handlers import cb_image, cmd_image

    canonical = "community/sharktide/inferenceport-ai-gpt-image-2.5-sunburst"
    namespaced = "community/sharktide/MAI-Image-2.7-Flash:azure"
    snapshot = store.SettingsSnapshot(
        1,
        {pollinations_images.KEY: {"draw_default": "tongyi-mai/z-image-turbo", "draw_models": [canonical, namespaced]}},
    )
    context = SimpleNamespace(user_data={"draw_state": {"model": "previous-model", "prompt": "cat"}})
    buttons = cmd_image._build_models_menu(context.user_data["draw_state"], snapshot).inline_keyboard
    callbacks = {button.callback_data for row in buttons for button in row}
    assert all(len(callback.encode()) <= 64 for callback in callbacks)
    assert "draw:set:model:" + namespaced in callbacks
    assert "draw:set:model:tongyi-mai/z-image-turbo" not in callbacks
    assert cmd_image._effective_draw_model(context.user_data["draw_state"], snapshot) == "tongyi-mai/z-image-turbo"
    assert not cmd_image._needs_translation("кот", "tongyi-mai/z-image-turbo")

    query = SimpleNamespace(
        data="draw:set:model:" + cmd_image._draw_model_callback_id(canonical),
        answer=AsyncMock(),
        from_user=SimpleNamespace(id=12),
        edit_message_reply_markup=AsyncMock(),
        edit_message_caption=AsyncMock(),
    )
    monkeypatch.setattr(cb_image, "editable_callback", AsyncMock(return_value=query))
    monkeypatch.setattr(cb_image, "_is_user_busy", lambda _: False)
    async with runtime_settings_scope(snapshot):
        await cb_image.draw_callback(None, context)
        assert context.user_data["draw_state"]["model"] == canonical
        query.data = "draw:set:model-default"
        await cb_image.draw_callback(None, context)
        assert context.user_data["draw_state"]["model"] is None
        query.data = "draw:cancel:prompt"
        await cb_image.draw_callback(None, context)
        assert "Z-Image" in query.edit_message_caption.await_args.kwargs["caption"]
        query.data = "draw:toggle:enhance"
        query.from_user.language_code = "en"
        await cb_image.draw_callback(None, context)
        assert "no longer available" in query.answer.await_args.args[0]
        markup = query.edit_message_reply_markup.await_args.kwargs["reply_markup"]
        assert all(button.callback_data != "draw:toggle:enhance" for row in markup.inline_keyboard for button in row)


def test_draw_reset_stops_using_a_removed_model_and_keeps_supported_providers(monkeypatch):
    from app import config
    from app.handlers import cmd_image

    custom = "provider/picker-only"
    state = {"model": custom}
    configured = store.SettingsSnapshot(1, {pollinations_images.KEY: {"draw_models": [custom]}})
    from_history = store.SettingsSnapshot(2, {})
    assert cmd_image._effective_draw_model(state, configured) == custom
    assert cmd_image._effective_draw_model(state, from_history) == config.settings.POLLINATIONS_DEFAULT_IMAGE_MODEL

    imagen = "gemini-3.1-flash-image"
    fta = "vhr/gpt_image_2"
    monkeypatch.setattr(config, "get_freetheai_keys", list)
    assert cmd_image._selected_draw_model({"model": imagen}, from_history) == imagen
    assert cmd_image._selected_draw_model({"model": fta}, from_history) is None
    monkeypatch.setattr(config, "get_freetheai_keys", lambda: ["test-key"])
    assert cmd_image._selected_draw_model({"model": fta}, from_history) == fta
