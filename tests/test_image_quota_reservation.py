"""Admission counts attempts, including failures, instead of counting results."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.providers import imagen_provider as images
from app.runtime_settings.lifecycle import runtime_settings_scope
from app.runtime_settings.store import SettingsSnapshot


@pytest.mark.asyncio
async def test_image_minute_refusal_rotates_without_daily_charge(monkeypatch):
    import hashlib

    from app.providers.gemini_quota import GeminiMinuteQuota
    from app.repos import keys

    monkeypatch.setattr("app.cache.redis_client", None)
    limiter = GeminiMinuteQuota()
    monkeypatch.setattr(keys, "gemini_minute_quota", limiter)
    monkeypatch.setattr(keys, "get_model_minute_limit", AsyncMock(return_value=1))
    monkeypatch.setattr(images, "_KEY_DAY_BUCKET", {})
    monkeypatch.setattr(images.settings, "GEMINI_API_KEYS", ["full", "free"])
    monkeypatch.setattr(images.settings, "IMAGE_GEN_MAX_RETRIES", 1)
    await keys.reserve_gemini_minute_usage(hashlib.sha256(b"full").hexdigest(), images.GEMINI_IMAGE_MODEL)
    used = []
    client = SimpleNamespace(
        aio=SimpleNamespace(interactions=SimpleNamespace(create=AsyncMock(side_effect=TimeoutError())))
    )
    monkeypatch.setattr(images, "get_cached_genai_client", lambda key: used.append(key) or client)
    await images.ImagenProvider().generate("cat")
    assert used == ["free"]
    assert await images._get_key_usage("full") == 0


@pytest.mark.asyncio
async def test_local_key_reservation_admits_only_remaining_slots(monkeypatch):
    monkeypatch.setattr("app.cache.redis_client", None)
    monkeypatch.setattr(images, "_KEY_DAY_BUCKET", {})
    monkeypatch.setattr(images.settings, "IMAGE_GEN_RPD_PER_KEY", 2)
    results = await asyncio.gather(*(images._reserve_key_usage("test-key") for _ in range(20)))
    assert sum(results) == 2
    assert await images._get_key_usage("test-key") == 2


@pytest.mark.asyncio
async def test_failed_sdk_attempt_consumes_reserved_slot(monkeypatch):
    monkeypatch.setattr("app.cache.redis_client", None)
    monkeypatch.setattr(images, "_KEY_DAY_BUCKET", {})
    monkeypatch.setattr(images.settings, "IMAGE_GEN_RPD_PER_KEY", 1)
    monkeypatch.setattr(images.settings, "GEMINI_API_KEYS", ["test-key"])
    monkeypatch.setattr(images.settings, "IMAGE_GEN_MAX_RETRIES", 1)
    client = SimpleNamespace(
        aio=SimpleNamespace(interactions=SimpleNamespace(create=AsyncMock(side_effect=TimeoutError())))
    )
    monkeypatch.setattr(images, "get_cached_genai_client", lambda _: client)
    provider = images.ImagenProvider()
    assert (await provider.generate("cat")).error_message == "timeout"
    assert (await provider.generate("cat")).error_message == "quota_exhausted"
    client.aio.interactions.create.assert_awaited_once()


@pytest.mark.asyncio
async def test_redis_reservation_and_expiry_use_one_atomic_script(monkeypatch):
    redis = SimpleNamespace(eval=AsyncMock(return_value=1))
    monkeypatch.setattr("app.cache.redis_client", redis)
    assert await images._reserve_key_usage("test-key")
    args = redis.eval.await_args.args
    assert args[0] == images._RESERVE_QUOTA
    assert args[1] == 1
    assert args[-1] == images._next_midnight_ts()
    assert "test-key" not in args[2]


@pytest.mark.asyncio
@pytest.mark.parametrize("user_id", [None, 123])
async def test_unavailable_quota_store_is_not_reported_as_exhausted(monkeypatch, user_id):
    monkeypatch.setattr("app.cache.redis_client", SimpleNamespace(eval=AsyncMock(side_effect=ConnectionError())))
    monkeypatch.setattr(images.settings, "GEMINI_API_KEYS", ["test-key"])
    monkeypatch.setattr(images.settings, "IMAGE_GEN_DAILY_LIMIT", 3)
    client = AsyncMock()
    monkeypatch.setattr(images, "get_cached_genai_client", client)
    result = await images.ImagenProvider().generate("cat", user_id=user_id)
    assert result.error_message == "quota_unavailable"
    client.assert_not_called()


@pytest.mark.asyncio
async def test_gemini_budget_caps_attempts_per_model_and_counts_one_user_operation(monkeypatch):
    from app.repos import keys

    monkeypatch.setattr("app.cache.redis_client", None)
    monkeypatch.setattr(keys, "get_model_minute_limit", AsyncMock(return_value=None))
    monkeypatch.setattr(images, "_KEY_DAY_BUCKET", {})
    monkeypatch.setattr(images, "_USER_DAY_BUCKET", {})
    monkeypatch.setattr(images.settings, "GEMINI_API_KEYS", ["test-key-one", "test-key-two"])
    sent = []

    def client_for(key):
        async def create(*, model, **kwargs):
            sent.append((key, model))
            if model == "gemini-primary-image":
                raise RuntimeError("synthetic overloaded")
            return SimpleNamespace(output_image=SimpleNamespace(data="aW1hZ2U="))

        return SimpleNamespace(aio=SimpleNamespace(interactions=SimpleNamespace(create=create)))

    monkeypatch.setattr(images, "get_cached_genai_client", client_for)
    snapshot = SettingsSnapshot(
        12,
        {
            "budget:gemini-image": {"daily_per_key": 1, "daily_per_user": 1, "max_attempts_per_model": 1},
            "process:image.gemini": {"models": ["gemini-primary-image", "gemini-reserve-image"]},
        },
    )
    provider = images.ImagenProvider()
    async with runtime_settings_scope(snapshot):
        result = await provider.generate("A penguin", user_id=123)
        assert result.success and result.model_used == "gemini-reserve-image"
        assert (await provider.generate("A penguin", user_id=123)).error_message == "user_daily_limit"
        assert (await provider.generate("A penguin", user_id=124)).error_message == "quota_exhausted"
    assert sent == [("test-key-one", "gemini-primary-image"), ("test-key-two", "gemini-reserve-image")]
    assert await images._get_key_usage("test-key-one") == 1
    assert await images._get_key_usage("test-key-two") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "error"), [("daily_per_key", "quota_exhausted"), ("max_attempts_per_model", "image_attempts_disabled")]
)
async def test_gemini_budget_zero_stops_inherited_route_before_reservation(monkeypatch, field, error):
    monkeypatch.setattr(images.settings, "GEMINI_API_KEYS", ["test-key"])
    reserve = AsyncMock()
    monkeypatch.setattr(images, "_consume_user_daily_quota", reserve)
    dispatch = AsyncMock()
    monkeypatch.setattr(images, "get_cached_genai_client", dispatch)
    async with runtime_settings_scope(SettingsSnapshot(3, {"budget:gemini-image": {field: 0}})):
        result = await images.ImagenProvider().generate("A penguin", user_id=1)
    assert result.error_message == error
    reserve.assert_not_awaited()
    dispatch.assert_not_called()
