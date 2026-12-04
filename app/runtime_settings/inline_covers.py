"""Versioned Telegram photo covers for inline image results."""

import asyncio
import contextlib
import io
import logging
import re
from collections.abc import Sequence
from functools import lru_cache
from hashlib import sha256

from PIL import Image, ImageDraw, ImageFont, ImageOps
from telegram import Bot, InputFile

from app.config import settings
from app.runtime_settings.store import SettingsSnapshot

PREFIX = "inline_cover:"
MAX_UPLOAD_BYTES = 5 * 1024 * 1024
_SIZE = (800, 450)
_FORMAT = ("JPEG", "PNG", "WEBP")
_FILE_ID = re.compile(r"[A-Za-z0-9_-]{1,512}={0,2}\Z")
_STYLES = {
    "img_turbo": ((13, 17, 23), (88, 166, 255), "⚡ Turbo"),
    "img_smart": ((13, 43, 13), (0, 230, 118), "🤖 Smart"),
    "img_art": ((26, 13, 46), (204, 119, 255), "🎨 Art"),
    "img_meme": ((43, 21, 0), (255, 170, 0), "🅰️ Meme"),
    "img_edit": ((26, 26, 13), (255, 224, 102), "🪄 Edit"),
}
PRESETS = tuple(_STYLES)
_builtin_ids: dict[tuple[int, str], str] = {}
_mint_lock = asyncio.Lock()
logger = logging.getLogger(__name__)


def cover_key(preset: str) -> str:
    if preset not in _STYLES:
        raise KeyError(preset)
    return PREFIX + preset


def validate_file_id(value: object) -> str:
    if not isinstance(value, str) or not _FILE_ID.fullmatch(value):
        raise ValueError("Некорректный идентификатор фотографии Telegram")
    return value


def file_id_for(snapshot: SettingsSnapshot, preset: str) -> str | None:
    value = snapshot.values.get(cover_key(preset))
    return value if isinstance(value, str) and _FILE_ID.fullmatch(value) else None


def status(snapshot: SettingsSnapshot) -> dict[str, str | None]:
    return {
        preset: sha256(file_id.encode()).hexdigest()[:16] if (file_id := file_id_for(snapshot, preset)) else None
        for preset in PRESETS
    }


@lru_cache(maxsize=len(PRESETS))
def builtin_photo(preset: str) -> bytes:
    background, foreground, label = _STYLES[preset]
    width, height = _SIZE
    image = Image.new("RGB", _SIZE, background)
    draw = ImageDraw.Draw(image)
    font_large = ImageFont.load_default(size=56)
    font_small = ImageFont.load_default(size=28)
    hint = "⏳ Генерация…"
    x1, y1, x2, y2 = draw.textbbox((0, 0), label, font=font_large)
    hx1, hy1, hx2, hy2 = draw.textbbox((0, 0), hint, font=font_small)
    gap = 18
    title_y = (height - (y2 - y1) - gap - (hy2 - hy1)) / 2
    draw.text(((width - (x2 - x1)) / 2, title_y), label, fill=foreground, font=font_large)
    draw.text(
        ((width - (hx2 - hx1)) / 2, title_y + (y2 - y1) + gap),
        hint,
        fill=tuple(max(0, color - 60) for color in foreground),
        font=font_small,
    )
    output = io.BytesIO()
    image.save(output, format="JPEG", quality=75)
    return output.getvalue()


def normalize_upload(data: bytes) -> bytes:
    if not data or len(data) > MAX_UPLOAD_BYTES:
        raise ValueError("Выберите изображение размером до 5 МБ")
    try:
        with Image.open(io.BytesIO(data), formats=_FORMAT) as image:
            width, height = image.size
            if max(width, height) > 4096 or width * height > 12_000_000:
                raise ValueError("Допустимо до 4096 пикселей по стороне и 12 мегапикселей")
            if getattr(image, "n_frames", 1) != 1:
                raise ValueError("Выберите изображение без анимации")
            photo = ImageOps.contain(ImageOps.exif_transpose(image).convert("RGBA"), _SIZE, Image.Resampling.LANCZOS)
    except (OSError, SyntaxError, Image.DecompressionBombError, Image.DecompressionBombWarning) as error:
        raise ValueError("Нужен корректный файл JPEG, PNG или WebP") from error

    canvas = Image.new("RGB", _SIZE, (13, 17, 23))
    canvas.paste(photo, ((_SIZE[0] - photo.width) // 2, (_SIZE[1] - photo.height) // 2), photo)
    output = io.BytesIO()
    canvas.save(output, format="JPEG", quality=88)
    return output.getvalue()


async def mint_photo(bot: Bot, preset: str, photo: bytes) -> str:
    admin_id = settings.ADMIN_ID
    if not admin_id or admin_id <= 0:
        raise ConnectionError("Private Telegram admin chat unavailable")
    msg = await bot.send_photo(chat_id=admin_id, photo=InputFile(photo, filename=f"{preset}.jpg"))
    try:
        return validate_file_id(msg.photo[-1].file_id) if msg.photo else ""
    finally:
        with contextlib.suppress(Exception):
            await bot.delete_message(chat_id=admin_id, message_id=msg.message_id)


async def resolve_photos(
    bot: Bot, presets: Sequence[str], snapshot: SettingsSnapshot, *, builtin_only: bool = False
) -> dict[str, str]:
    chosen = {} if builtin_only else {preset: file_id_for(snapshot, preset) for preset in presets}
    missing = [preset for preset in presets if not chosen.get(preset)]
    if not missing:
        return {preset: file_id for preset, file_id in chosen.items() if file_id}

    bot_id = bot.id
    if any((bot_id, preset) not in _builtin_ids for preset in missing):
        async with _mint_lock:

            async def mint(preset: str) -> None:
                key = (bot_id, preset)
                if key not in _builtin_ids:
                    try:
                        file_id = await mint_photo(bot, preset, await asyncio.to_thread(builtin_photo, preset))
                    except Exception as error:
                        logger.warning(
                            "Inline cover upload failed preset=%s error_type=%s", preset, type(error).__name__
                        )
                    else:
                        if file_id:
                            _builtin_ids[key] = file_id

            await asyncio.gather(*(mint(preset) for preset in missing))
    chosen.update({preset: _builtin_ids.get((bot_id, preset)) for preset in missing})
    return {preset: file_id for preset, file_id in chosen.items() if file_id}
