"""Utility for transparently downloading Telegram files in cloud and local API modes.

In local_mode (Local Bot API Server): file_path is an absolute filesystem path
readable directly from the shared Docker volume — e.g.
/var/lib/telegram-bot-api/xxx/file.ogg. We read it with zero network copy.

In cloud mode (default): downloads through PTB, which buffers the HTTP response.
"""

import asyncio
import logging
from collections.abc import Buffer
from io import SEEK_END, BytesIO
from pathlib import Path, PurePosixPath

from telegram import Bot, File

MAX_TELEGRAM_FILE_BYTES = 20 * 1024 * 1024


class _TelegramFileBuffer(BytesIO):
    """Bound writes; CPython can share an immutable PTB response used to initialize BytesIO."""

    def write(self, data: Buffer, /) -> int:
        position = self.tell()
        if position + memoryview(data).nbytes > MAX_TELEGRAM_FILE_BYTES:
            raise ValueError("Telegram file is too large")
        if position == 0 and isinstance(data, bytes) and data and not self.getvalue():
            super().__init__(data)
            return self.seek(0, SEEK_END)
        return super().write(data)


def _extract_local_path(file_path: str) -> str | None:
    """Extract a local filesystem path from a file_path value.

    The Local Bot API Server always stores files under /var/lib/telegram-bot-api/.
    PTB may return either:
      - A raw local path: /var/lib/telegram-bot-api/.../file.ogg
      - A URL with the local path embedded: http://tg-api:8081/file/bot.../var/lib/...
    This helper handles both cases.
    """
    marker = "/var/lib/telegram-bot-api/"
    idx = file_path.find(marker)
    if idx != -1:
        candidate = file_path[idx:]
        if ".." in PurePosixPath(candidate).parts:
            return None
        return candidate
    return None


def _read_local_file(local_path: Path) -> bytes | None:
    """Read a shared-volume file off-loop and cap bytes even if it grows."""
    if not local_path.is_file():
        return None
    if local_path.stat().st_size > MAX_TELEGRAM_FILE_BYTES:
        raise ValueError("Telegram file is too large")
    with local_path.open("rb") as source:
        content = source.read(MAX_TELEGRAM_FILE_BYTES + 1)
    if len(content) > MAX_TELEGRAM_FILE_BYTES:
        raise ValueError("Telegram file is too large")
    logging.debug("get_file_bytes: local read (%d bytes)", len(content))
    return content


async def get_file_bytes(bot: Bot, tg_file: File) -> bytes:
    """Return raw bytes for a Telegram File object.

    Works transparently in both cloud and local API modes.

    Priority order:
      1. local_mode + shared volume mounted  → read from disk (zero-copy)
      2. local_mode + volume NOT mounted     → fetch via HTTP from local Bot API server
      3. cloud mode                          → download via api.telegram.org

    Args:
        bot:     PTB Bot instance (checked for local_mode flag).
        tg_file: Resolved telegram.File (from .get_file()).

    Returns:
        Raw bytes of the file content.
    """
    if getattr(bot, "local_mode", False) and tg_file.file_path:
        local_path_str = _extract_local_path(tg_file.file_path)
        if local_path_str:
            content = await asyncio.to_thread(_read_local_file, Path(local_path_str))
            if content is not None:
                return content

            logging.warning("get_file_bytes: local path unavailable; trying local Bot API server HTTP")
            try:
                import httpx

                file_url: str = bot.base_file_url + local_path_str
                async with (
                    httpx.AsyncClient(timeout=30.0, follow_redirects=False) as client,
                    client.stream("GET", file_url) as resp,
                ):
                    if resp.status_code == 200:
                        declared = int(resp.headers.get("content-length", "0") or 0)
                        if declared > MAX_TELEGRAM_FILE_BYTES:
                            raise ValueError("Telegram file is too large")
                        chunks: list[bytes] = []
                        total = 0
                        async for chunk in resp.aiter_bytes():
                            total += len(chunk)
                            if total > MAX_TELEGRAM_FILE_BYTES:
                                raise ValueError("Telegram file is too large")
                            chunks.append(chunk)
                        logging.debug("get_file_bytes: local server HTTP ok (%d bytes)", total)
                        return b"".join(chunks)
                    logging.warning("get_file_bytes: local server HTTP failed status=%d", resp.status_code)
            except Exception as exc:
                if isinstance(exc, ValueError):
                    raise
                logging.warning("get_file_bytes: local server HTTP error (%s)", type(exc).__name__)
        else:
            logging.warning("get_file_bytes: unsafe local file path; falling back to network download")

    with _TelegramFileBuffer() as output:
        await tg_file.download_to_memory(output)
        return output.getvalue()
