"""Public download payloads, including multi-write and mutable SDK inputs."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import File

from app.utils import tg_file


@pytest.mark.parametrize("payload", [b"", b"x", bytes(range(16))])
async def test_cloud_payload_preserves_bytes_even_if_reported_size_is_wrong(monkeypatch, payload):
    monkeypatch.setattr(tg_file, "MAX_TELEGRAM_FILE_BYTES", 16)
    request = SimpleNamespace(retrieve=AsyncMock(return_value=payload))
    bot = SimpleNamespace(local_mode=False, request=request)
    file = File("id", "unique", file_size=4096, file_path="https://fixture.invalid/café.ogg")
    file.set_bot(bot)
    result = await tg_file.get_file_bytes(bot, file)
    assert type(result) is bytes and result == payload
    assert request.retrieve.await_count == 1
    assert request.retrieve.await_args.args == ("https://fixture.invalid/caf%C3%A9.ogg",)


async def test_repeated_writes_preserve_mutable_input_and_enforce_limit_before_copy(monkeypatch):
    monkeypatch.setattr(tg_file, "MAX_TELEGRAM_FILE_BYTES", 6)

    async def write(output):
        assert output.write(b"") == 0
        assert output.write(b"ab") == 2
        mutable = bytearray(b"cd")
        assert output.write(mutable) == 2
        mutable[:] = b"xx"
        assert output.write(memoryview(b"ef")) == 2
        with pytest.raises(ValueError, match="Telegram file is too large"):
            output.write(memoryview(b"gh"))
        assert output.tell() == 6

    data = await tg_file.get_file_bytes(SimpleNamespace(local_mode=False), SimpleNamespace(download_to_memory=write))
    assert data == b"abcdef"


async def test_first_mutable_view_is_snapshotted_and_limits_count_bytes_not_elements(monkeypatch):
    from array import array

    monkeypatch.setattr(tg_file, "MAX_TELEGRAM_FILE_BYTES", 4)
    words = array("H", [0x0102, 0x0304])
    original = words.tobytes()

    async def write(output):
        assert output.write(memoryview(words)) == len(original)
        words[0] = 0
        with pytest.raises(ValueError, match="Telegram file is too large"):
            output.write(b"!")

    data = await tg_file.get_file_bytes(SimpleNamespace(local_mode=False), SimpleNamespace(download_to_memory=write))
    assert data == original
