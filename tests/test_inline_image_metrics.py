"""An inline image job owns one outcome across provider and Telegram delivery."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import metrics
from app.handlers import inline
from app.metrics import MetricsCollector
from app.providers.pollinations import PollinationsResult


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome", ["completed", "empty", "bad_request", "provider_error", "upload_error", "edit_error", "cancelled"]
)
async def test_inline_image_counts_its_completed_user_operation(monkeypatch, outcome):
    collector = MetricsCollector()
    monkeypatch.setattr(metrics, "metrics_collector", collector)
    image = PollinationsResult(success=True, images=[b"synthetic image"])
    if outcome in {"empty", "bad_request"}:
        image = PollinationsResult(success=False, error_message="http_400" if outcome == "bad_request" else "empty")
    generate = AsyncMock(return_value=image)
    if outcome in {"provider_error", "cancelled"}:
        generate.side_effect = (
            ValueError("synthetic provider failure") if outcome == "provider_error" else asyncio.CancelledError
        )
    monkeypatch.setattr(
        "app.providers.pollinations.get_pollinations_provider", lambda: SimpleNamespace(generate=generate)
    )
    uploaded = SimpleNamespace(photo=[SimpleNamespace(file_id="synthetic-file-id")], delete=AsyncMock())
    bot = SimpleNamespace(
        send_photo=AsyncMock(return_value=uploaded),
        edit_message_media=AsyncMock(),
        edit_message_caption=AsyncMock(),
    )
    if outcome == "upload_error":
        bot.send_photo.side_effect = ValueError("synthetic upload failure")
    elif outcome == "edit_error":
        bot.edit_message_media.side_effect = ValueError("synthetic edit failure")
    if outcome == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await inline._generate_and_swap_media(bot, "inline-id", "synthetic prompt", "img_turbo", 42)
    else:
        await inline._generate_and_swap_media(bot, "inline-id", "synthetic prompt", "img_turbo", 42)
    if outcome == "bad_request":
        bot.send_photo.assert_not_awaited()
        caption = bot.edit_message_caption.await_args.kwargs["caption"]
        assert "Pollinations отклонил запрос (HTTP 400)" in caption
        assert "выберите другой режим" in caption
    collector._drain_events()
    assert collector.metrics.request_count == int(outcome != "cancelled")
    assert collector.metrics.error_count == int(outcome not in {"completed", "cancelled"})
    assert sum(users.get(42, {}).get("request_count", 0) for users in collector._user_daily.values()) == int(
        outcome != "cancelled"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("result_id", ["img_smart", "img_auto:img_smart"])
async def test_smart_uses_configured_model_and_displays_actual_model(monkeypatch, result_id):
    from app.runtime_settings import pollinations_images, store
    from app.utils import background_tasks

    collector = MetricsCollector()
    monkeypatch.setattr(metrics, "metrics_collector", collector)
    get_snapshot = AsyncMock(
        return_value=store.SettingsSnapshot(
            1, {pollinations_images.KEY: {"img_smart": "configured/model", "inline_manual_selection": False}}
        )
    )
    monkeypatch.setattr(store, "get_snapshot", get_snapshot)

    async def generate_with_concurrent_save(**kwargs):
        get_snapshot.return_value = store.SettingsSnapshot(2, {pollinations_images.KEY: {"img_smart": "new/model"}})
        assert await pollinations_images.get_inline_image_model(kwargs["preset"]) == "configured/model"
        return PollinationsResult(success=True, images=[b"synthetic image"], model_used="actual<model>")

    generate = AsyncMock(side_effect=generate_with_concurrent_save)
    monkeypatch.setattr(
        "app.providers.pollinations.get_pollinations_provider", lambda: SimpleNamespace(generate=generate)
    )
    submitted = []
    monkeypatch.setattr(background_tasks, "get_task_manager", lambda: SimpleNamespace(submit=submitted.append))
    uploaded = SimpleNamespace(photo=[SimpleNamespace(file_id="synthetic-file-id")], delete=AsyncMock())
    bot = SimpleNamespace(send_photo=AsyncMock(return_value=uploaded), edit_message_media=AsyncMock())
    chosen = SimpleNamespace(
        inline_message_id="inline-id",
        query="нарисуй маяк",
        result_id=result_id,
        from_user=SimpleNamespace(id=42, language_code="ru"),
    )

    await inline.handle_chosen_inline_result(SimpleNamespace(chosen_inline_result=chosen), SimpleNamespace(bot=bot))
    [job] = submitted
    await job

    assert generate.await_args.kwargs["model"] == "configured/model"
    assert generate.await_args.kwargs["preset"] == "img_smart"
    assert "enhance" not in generate.await_args.kwargs
    assert "actual&lt;model&gt;" in bot.edit_message_media.await_args.kwargs["media"].caption
