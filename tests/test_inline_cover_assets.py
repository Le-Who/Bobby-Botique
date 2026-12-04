"""Packaged illustrations and their Telegram photo transport."""

import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from app.runtime_settings import inline_covers, store


def test_all_inline_covers_decode_as_webp_and_telegram_jpeg():
    asset_dir = Path(inline_covers.__file__).with_name("assets") / "inline_covers"
    expected = {"img_auto", "img_turbo", "img_smart", "img_art", "img_meme", "img_edit"}
    assert {asset.stem for asset in asset_dir.glob("*.webp")} == set(inline_covers.PRESETS) == expected
    photos = set()
    for preset in expected:
        with Image.open(asset_dir / f"{preset}.webp") as source:
            assert (source.format, source.size, source.n_frames) == ("WEBP", (800, 450), 1)
            source.load()
        data = inline_covers.builtin_photo(preset)
        with Image.open(io.BytesIO(data)) as photo:
            assert (photo.format, photo.size) == ("JPEG", (800, 450))
            photo.load()
        photos.add(data)
    assert len(photos) == len(expected)


@pytest.mark.asyncio
async def test_inline_auto_jpeg_does_not_remint_an_admin_override(monkeypatch):
    monkeypatch.setattr(inline_covers, "_builtin_ids", {})
    bot = SimpleNamespace(
        id=42,
        send_photo=AsyncMock(return_value=SimpleNamespace(photo=[SimpleNamespace(file_id="auto-ready")], message_id=1)),
        delete_message=AsyncMock(),
    )
    snapshot = store.SettingsSnapshot(4, {inline_covers.cover_key("img_smart"): "saved-smart"})
    resolved = await inline_covers.resolve_photos(bot, ("img_auto", "img_smart"), snapshot)

    assert resolved == {"img_auto": "auto-ready", "img_smart": "saved-smart"}
    bot.send_photo.assert_awaited_once()
    photo = bot.send_photo.await_args.kwargs["photo"]
    assert photo.filename == "img_auto.jpg"
    assert photo.mimetype == "image/jpeg"
    assert photo.input_file_content == inline_covers.builtin_photo("img_auto")
