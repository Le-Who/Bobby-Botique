"""Authenticated uploads and previews for the five inline image covers."""

import asyncio

from quart import Response, jsonify, request

from app import bot_instance
from app.runtime_settings import inline_covers, store
from app.runtime_settings.processes import snapshot_at_revision
from app.utils.tg_file import get_file_bytes

PATH = "/api/admin/controls/inline-covers/"


def register_inline_cover_routes(bp, require_auth, require_csrf) -> None:
    @bp.route(PATH + "<preset>", methods=["GET", "PUT", "DELETE"])
    @require_auth
    async def inline_cover(preset: str):
        reading = request.method in {"GET", "HEAD"}
        if not reading:
            require_csrf()
        try:
            key = inline_covers.cover_key(preset)
        except KeyError:
            return jsonify(error="Неизвестный режим inline"), 404

        if reading:
            return await _preview(preset)

        raw_revision = request.headers.get("X-Controls-Revision", "")
        if not raw_revision.isascii() or not raw_revision.isdecimal() or len(raw_revision) > 18:
            raise ValueError("Необходима ревизия настроек")
        revision = int(raw_revision)
        if request.method == "DELETE":
            try:
                saved = await store.reset_value(key, expected_revision=revision, actor="admin")
            except store.RevisionConflict:
                raise
            except Exception:
                return jsonify(error="Восстановление не подтверждено. Обновите настройки перед повтором."), 503
        else:
            try:
                await snapshot_at_revision(revision)
            except store.RevisionConflict:
                raise
            except Exception:
                return _rejected("Хранилище настроек недоступно. Обложка не изменена.")
            photo = await asyncio.to_thread(inline_covers.normalize_upload, await request.data)
            bot = bot_instance.get_bot()
            if bot is None:
                return _rejected("Telegram временно недоступен. Обложка не изменена.")
            try:
                file_id = await inline_covers.mint_photo(bot, preset, photo)
            except Exception:
                return _rejected("Не удалось загрузить обложку в Telegram. Обложка не изменена.", 502)
            if not file_id:
                return _rejected("Telegram не вернул фотографию. Обложка не изменена.", 502)
            try:
                saved = await store.set_value(key, file_id, expected_revision=revision, actor="admin")
            except store.RevisionConflict:
                raise
            except Exception:
                return jsonify(error="Сохранение не подтверждено. Обновите настройки перед повтором."), 503
        return jsonify(revision=saved.revision, inline_covers=inline_covers.status(saved))


def _rejected(message: str, status: int = 503):
    return jsonify(error=message, admission={"state": "rejected"}), status


async def _preview(preset: str):
    snapshot = await store.get_snapshot(force=True)
    if snapshot.degraded:
        return _rejected("Хранилище настроек недоступно.")
    file_id = inline_covers.file_id_for(snapshot, preset)
    if file_id is None:
        data = await asyncio.to_thread(inline_covers.builtin_photo, preset)
    else:
        bot = bot_instance.get_bot()
        if bot is None:
            return _rejected("Предпросмотр временно недоступен.")
        try:
            file = await bot.get_file(file_id)
            if file.file_size and file.file_size > inline_covers.MAX_UPLOAD_BYTES:
                raise ValueError("Invalid photo size")
            data = await get_file_bytes(bot, file)
            if not data.startswith(b"\xff\xd8\xff") or len(data) > inline_covers.MAX_UPLOAD_BYTES:
                raise ValueError("Invalid photo response")
        except Exception:
            return _rejected("Предпросмотр сохранённой обложки недоступен.", 502)
    return Response(
        data, mimetype="image/jpeg", headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
    )
