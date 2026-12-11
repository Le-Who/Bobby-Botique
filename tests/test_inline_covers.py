"""Inline covers through authenticated controls and Telegram query answers."""

import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image, PngImagePlugin
from telegram.error import BadRequest

from app.runtime_settings import inline_covers, store
from app.runtime_settings.lifecycle import runtime_settings_scope
from app.runtime_settings.pollinations_images import KEY as POLLINATIONS_IMAGE_SETTINGS
from tests.test_runtime_settings_store import Database


def _png(size=(120, 100)):
    output = io.BytesIO()
    metadata = PngImagePlugin.PngInfo()
    metadata.add_text("private", "fixture metadata")
    Image.new("RGBA", size, "blue").save(output, format="PNG", pnginfo=metadata)
    return output.getvalue()


@pytest.mark.asyncio
async def test_cover_upload_preview_cas_and_individual_reset(monkeypatch):
    from app import bot_instance
    from app.utils import tg_file
    from app.web import quart_app

    monkeypatch.setattr(store.db.db_manager, "pool", Database())
    backend = store.RuntimeSettingsStore()
    for name in ("get_snapshot", "set_value", "reset_value"):
        monkeypatch.setattr(store, name, getattr(backend, name))
    stored_image = inline_covers.builtin_photo("img_art")
    telegram_file = SimpleNamespace(
        file_size=len(stored_image),
        file_path="/var/lib/telegram-bot-api/test/photos/test.jpg",
        download_to_memory=AsyncMock(side_effect=lambda output: output.write(stored_image)),
    )
    bot = SimpleNamespace(
        local_mode=True,
        send_photo=AsyncMock(
            side_effect=[
                SimpleNamespace(photo=[SimpleNamespace(file_id="smart-photo")], message_id=2),
                SimpleNamespace(photo=[SimpleNamespace(file_id="edit-photo")], message_id=3),
            ]
        ),
        delete_message=AsyncMock(),
        get_file=AsyncMock(return_value=telegram_file),
    )
    monkeypatch.setattr(bot_instance, "get_bot", lambda: bot)
    local_photo = Mock(return_value=stored_image)
    monkeypatch.setattr(tg_file, "_read_local_file", local_photo)
    client = quart_app.test_client()
    base = "/api/admin/controls/inline-covers/"
    smart = base + "img_smart"
    assert (await client.get(smart)).status_code == 401
    assert (await client.put(smart, data=_png())).status_code == 401
    async with client.session_transaction() as session:
        session.update(authenticated=True, controls_csrf="test-csrf")

    async def put(path, revision, data):
        return await client.put(
            path, data=data, headers={"X-CSRF-Token": "test-csrf", "X-Controls-Revision": str(revision)}
        )

    assert (await client.put(smart, data=_png())).status_code == 403
    assert (await client.delete(smart)).status_code == 403
    assert (await client.get(base + "invalid")).status_code == 404
    assert (await put(smart, 0, b"<svg xmlns='http://www.w3.org/2000/svg'/> ")).status_code == 400
    assert (await put(smart, 0, b"x" * (inline_covers.MAX_UPLOAD_BYTES + 1))).status_code == 413
    assert (await put(smart, 4, _png())).status_code == 409
    bot.send_photo.assert_not_awaited()
    response = await client.get(smart)
    assert response.headers["Cache-Control"] == "private, no-store"
    assert await response.get_data() == inline_covers.builtin_photo("img_smart")

    uploaded = await put(smart, 0, _png())
    assert uploaded.status_code == 200
    body = await uploaded.get_json()
    assert body["revision"] == 1
    assert body["inline_covers"]["img_smart"] and not body["inline_covers"]["img_edit"]
    assert b"smart-photo" not in await uploaded.get_data()
    transfer = bot.send_photo.await_args.kwargs
    assert transfer["chat_id"] == 1
    with Image.open(io.BytesIO(transfer["photo"].input_file_content)) as photo:
        assert (photo.format, photo.size) == ("JPEG", (800, 450))
        assert "private" not in photo.info
    bot.delete_message.assert_awaited_once_with(chat_id=1, message_id=2)
    response = await client.get(smart + "?file_id=untrusted")
    bot.get_file.assert_awaited_once_with("smart-photo")
    local_photo.assert_called_once_with(Path(telegram_file.file_path))
    telegram_file.download_to_memory.assert_not_awaited()
    assert (response.content_type, await response.get_data()) == ("image/jpeg", stored_image)
    bot.local_mode = False
    assert await (await client.get(smart)).get_data() == stored_image
    telegram_file.download_to_memory.assert_awaited_once()
    bot.get_file.side_effect = BadRequest("synthetic private reference")
    unavailable = await client.get(smart)
    assert unavailable.status_code == 502
    assert b"synthetic private reference" not in await unavailable.get_data()
    assert (await put(base + "img_edit", 1, _png())).status_code == 200

    def reset(revision):
        return client.delete(smart, headers={"X-CSRF-Token": "test-csrf", "X-Controls-Revision": str(revision)})

    assert (await reset(1)).status_code == 409
    assert (await reset(2)).status_code == 200
    replica = await store.RuntimeSettingsStore().get_snapshot(force=True)
    assert replica.revision == 3
    assert inline_covers.file_id_for(replica, "img_smart") is None
    assert inline_covers.file_id_for(replica, "img_edit") == "edit-photo"

    async def concurrent_upload(**_):
        await backend.set_value(
            inline_covers.cover_key("img_smart"), "winning-photo", expected_revision=3, actor="test"
        )
        return SimpleNamespace(photo=[SimpleNamespace(file_id="stale-upload")], message_id=4)

    bot.send_photo.side_effect = concurrent_upload
    assert (await put(smart, 3, _png())).status_code == 409
    assert inline_covers.file_id_for(await backend.get_snapshot(force=True), "img_smart") == "winning-photo"
    assert bot.delete_message.await_args.kwargs == {"chat_id": 1, "message_id": 4}


@pytest.mark.asyncio
async def test_inline_choice_is_one_cached_photo_and_invalid_reference_uses_default(monkeypatch):
    from app.handlers import inline

    monkeypatch.setattr(inline_covers, "_builtin_ids", {})
    bot = SimpleNamespace(first_name="Test", id=10)

    async def mint_unused(bot, preset, data):
        assert data == inline_covers.builtin_photo(preset)
        return f"builtin-{preset}"

    mint = AsyncMock(side_effect=mint_unused)
    monkeypatch.setattr(inline_covers, "mint_photo", mint)
    query = SimpleNamespace(
        query="draw a detailed blue cat <b>&", from_user=SimpleNamespace(id=1, language_code="en"), answer=AsyncMock()
    )
    update = SimpleNamespace(inline_query=query)
    context = SimpleNamespace(bot=bot)
    snapshot = store.SettingsSnapshot(9, {inline_covers.cover_key("img_smart"): "saved-smart"})
    async with runtime_settings_scope(snapshot):
        await inline.handle_inline_query(update, context)
        [results] = query.answer.await_args.args
        assert [result.id for result in results] == [
            "img_auto:img_smart",
            "img_turbo",
            "img_smart",
            "img_art",
            "img_meme",
            "img_edit",
        ]
        assert [result.title.split(" ", 1)[1] for result in results] == [
            "Auto select",
            "Quick sketch",
            "Detailed scene",
            "Illustration",
            "Meme with text",
            "Edit with words",
        ]
        assert len({result.description for result in results[1:]}) == 5
        assert "Detailed scene" in results[0].description
        assert "blue cat" not in results[0].description
        assert "&lt;b&gt;&amp;" in results[0].caption
        assert results[0].photo_file_id == "builtin-img_auto"
        smart = results[2]
        assert smart.photo_file_id == "saved-smart"
        assert smart.input_message_content is None
        assert query.answer.await_args.kwargs == {"cache_time": 0, "is_personal": True}
        assert mint.await_count == 5

        query.answer.side_effect = [BadRequest("Wrong file identifier/HTTP URL specified"), None]
        await inline.handle_inline_query(update, context)
        [fallback] = query.answer.await_args.args
        assert [result.id for result in fallback] == [result.id for result in results]
        assert fallback[2].photo_file_id == "builtin-img_smart"
        assert mint.await_count == 6

    async with runtime_settings_scope(store.SettingsSnapshot(10, {})):
        query.answer.side_effect = None
        await inline.handle_inline_query(update, context)
    assert query.answer.await_args.args[0][2].photo_file_id == "builtin-img_smart"

    query.query = "измени фото кота"
    snapshot = store.SettingsSnapshot(11, {inline_covers.cover_key("img_edit"): "saved-edit"})
    async with runtime_settings_scope(snapshot):
        await inline.handle_inline_query(update, context)
    auto, *manual = query.answer.await_args.args[0]
    assert auto.id == "img_auto:img_edit"
    assert "Edit with words" in auto.description
    assert "Edit request detected" in auto.caption
    assert [result.id for result in manual] == ["img_turbo", "img_smart", "img_art", "img_meme", "img_edit"]
    assert manual[-1].photo_file_id == "saved-edit"
    assert "from your text alone" in manual[-1].description


@pytest.mark.asyncio
async def test_manual_picker_toggle_uses_current_snapshot_and_fetches_only_needed_covers(monkeypatch):
    from app.handlers import inline

    async def cover_ids(_bot, presets, _snapshot, *, builtin_only=False):
        return {preset: f"cover-{preset}" for preset in presets}

    covers = AsyncMock(side_effect=cover_ids)
    monkeypatch.setattr(inline, "resolve_photos", covers)
    query = SimpleNamespace(
        query='нарисуй кота с надписью "&<b>"',
        from_user=SimpleNamespace(id=1, language_code="ru"),
        answer=AsyncMock(),
    )
    update = SimpleNamespace(inline_query=query)
    context = SimpleNamespace(bot=SimpleNamespace(first_name="Test", id=10))
    async with runtime_settings_scope(store.SettingsSnapshot(20, {})):
        await inline.handle_inline_query(update, context)
    results = query.answer.await_args.args[0]
    assert [result.title.split(" ", 1)[1] for result in results] == [
        "Автовыбор",
        "Быстрый эскиз",
        "Детальная сцена",
        "Иллюстрация",
        "Мем с текстом",
        "Правка словами",
    ]
    assert results[0].id == "img_auto:img_meme"
    assert "Обнаружен текст в кавычках" in results[0].caption
    assert "&amp;&lt;b&gt;" in results[0].caption
    assert all("Обнаружен текст" not in result.caption for result in results[1:])

    async with runtime_settings_scope(
        store.SettingsSnapshot(21, {POLLINATIONS_IMAGE_SETTINGS: {"inline_manual_selection": False}})
    ):
        await inline.handle_inline_query(update, context)
    [auto] = query.answer.await_args.args[0]
    assert auto.id == "img_auto:img_meme"
    assert auto.photo_file_id == "cover-img_auto"
    assert covers.await_args.args[1] == ("img_auto",)
    assert query.answer.await_args.kwargs == {"cache_time": 0, "is_personal": True}

    covers.side_effect = [{}, {"img_meme": "cover-img_meme"}]
    async with runtime_settings_scope(
        store.SettingsSnapshot(22, {POLLINATIONS_IMAGE_SETTINGS: {"inline_manual_selection": False}})
    ):
        await inline.handle_inline_query(update, context)
    [auto_fallback] = query.answer.await_args.args[0]
    assert auto_fallback.id == "img_auto:img_meme"
    assert auto_fallback.photo_file_id == "cover-img_meme"
    assert [call.args[1] for call in covers.await_args_list[-2:]] == [("img_auto",), ("img_meme",)]

    covers.side_effect = cover_ids
    async with runtime_settings_scope(
        store.SettingsSnapshot(23, {POLLINATIONS_IMAGE_SETTINGS: {"inline_manual_selection": True}})
    ):
        await inline.handle_inline_query(update, context)
    assert [result.id for result in query.answer.await_args.args[0]] == [result.id for result in results]
