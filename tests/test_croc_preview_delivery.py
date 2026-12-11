"""The authorized Crocodile editor receives the image or a non-cacheable, safe error."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.web import quart_app


@pytest.mark.parametrize(
    ("case", "status", "code"),
    [
        ("success", 200, None),
        ("missing", 400, "missing file_id"),
        ("offline", 503, "bot_not_ready"),
        ("lookup_error", 502, "proxy_error"),
        ("read_error", 502, "proxy_error"),
    ],
)
async def test_authorized_croc_preview_is_private_and_its_error_is_safe(case, status, code, monkeypatch, caplog):
    file_id = "synthetic-file-reference"
    detail = "synthetic-service-detail"
    image = b"\xff\xd8\xff\xe0fixture bytes"
    remote = object()
    lookup = AsyncMock(return_value=remote)
    read = AsyncMock(return_value=image)
    bot = SimpleNamespace(get_file=lookup)
    if case == "lookup_error":
        lookup.side_effect = RuntimeError(detail)
    elif case == "read_error":
        read.side_effect = OSError(detail)
    monkeypatch.setattr("app.bot_instance.get_bot", lambda: None if case == "offline" else bot)
    monkeypatch.setattr("app.utils.tg_file.get_file_bytes", read)
    client = quart_app.test_client()
    async with client.session_transaction() as session:
        session["authenticated"] = True
    response = await client.get(
        "/api/admin/dailycroc/image", query_string={} if case == "missing" else {"file_id": file_id}
    )
    assert response.status_code == status
    policy = {value.strip().lower() for value in response.headers.get("Cache-Control", "").split(",")}
    assert policy == {"private", "no-store"}
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    if code is None:
        assert response.mimetype == "image/jpeg"
        assert await response.get_data() == image
    else:
        assert response.mimetype == "application/json"
        assert await response.get_json() == {"error": code}
    if case in ("offline", "missing"):
        lookup.assert_not_awaited()
    else:
        lookup.assert_awaited_once_with(file_id)
    if case in ("success", "read_error"):
        read.assert_awaited_once_with(bot, remote)
    else:
        read.assert_not_awaited()
    assert detail not in caplog.text
    assert file_id not in caplog.text
