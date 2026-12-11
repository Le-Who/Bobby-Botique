"""A real direct photo chooser sends its image once, and retries its derived query without a turn to edit."""

import base64
import json
from io import BytesIO

import pytest
from PIL import Image
from telegram import Update

from app import state
from app.handlers.retry_requests import StaleRetryRequest, begin_request, current_request, retry_history
from app.repos import chats, photo_quick_search
from tests.integration.contracts.test_first_text_search_state import ANSWER, OWNER, ROLE, dispatch, search_surface, seed
from tests.integration.contracts.test_group_regular_context import Wire, until
from tests.integration.contracts.test_group_regular_context import only_local_transports as only_local_transports

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.usefixtures("only_local_transports")]
CAPTION = "? Что это за знак на вазе?"
DERIVED = "учебный музей каталог знаков на вазах"
ACTOR = {"id": OWNER, "first_name": "Fixture", "is_bot": False}


class PhotoSearchWire(Wire):
    def __init__(self):
        super().__init__()
        png = BytesIO()
        Image.new("RGB", (12, 8), "green").save(png, "PNG")
        self.image = png.getvalue()
        self.downloads = 0

    async def do_request(self, url, method, request_data=None, *args, **kwargs):
        if url.endswith("/getFile"):
            return 200, json.dumps(
                {"ok": True, "result": {"file_path": "photos/p.png", "file_id": "p", "file_unique_id": "photo-id"}}
            ).encode()
        if url.endswith("/photos/p.png"):
            self.downloads += 1
            return 200, self.image
        return await super().do_request(url, method, request_data, *args, **kwargs)


def click(surface, ref, key, number):
    assert key in surface.wire.keyboards[ref]
    return Update.de_json(
        {
            "update_id": number,
            "callback_query": {
                "id": str(number),
                "chat_instance": "fixture",
                "from": ACTOR,
                "message": surface.wire.out[ref],
                "data": key,
            },
        },
        surface.app.bot,
    )


@pytest.mark.parametrize("size,kind", [(24, "modern"), (8192, "modern"), (1, "legacy-zero"), (1, "first")])
async def test_photo_quick_search_retries_exactly_its_derived_query_and_source(db_conn, monkeypatch, size, kind):
    await seed(db_conn, legacy=kind == "legacy-zero", missing=kind == "first", epoch=0 if kind == "legacy-zero" else 9)
    await db_conn.execute(
        """INSERT INTO active_chat_messages(user_id,role,content)
           SELECT $1,'model','unrelated-fixture-'||n FROM generate_series(2,$2::int) n""",
        OWNER,
        size,
    )
    read_columns = []
    real = photo_quick_search.db_query

    async def observe(sql, *args, **kwargs):
        rows = await real(sql, *args, **kwargs)
        if rows:
            read_columns.append(set(rows[0].keys()))
        return rows

    monkeypatch.setattr(photo_quick_search, "db_query", observe)
    async with search_surface(monkeypatch, wire=PhotoSearchWire(), vision_query=DERIVED) as surface:
        surface.reject.add(2)
        await surface.app.process_update(
            Update.de_json(
                {
                    "update_id": 1,
                    "message": {
                        "date": 1,
                        "message_id": 15,
                        "chat": {"id": OWNER, "type": "private"},
                        "from": ACTOR,
                        "photo": [{"file_id": "p", "file_unique_id": "photo-id", "width": 12, "height": 8}],
                        "caption": CAPTION,
                    },
                },
                surface.app.bot,
            )
        )
        await until(lambda: surface.wire.keyboards and not state.is_ordinary_request_busy(OWNER))
        menu, keys = next(iter(surface.wire.keyboards.items()))
        assert not read_columns and not surface.reads and not surface.sdk and not surface.wire.downloads
        key = next(k for k in keys if k == "complex:confirm:direct")
        await dispatch(surface, click(surface, menu, key, 2))
        request = current_request(OWNER)
        assert request and request.history_start is None and request.kind == "search"
        assert (request.user_text, request.search_query, request.source_ref, request.audience) == (
            CAPTION,
            DERIVED,
            (15, OWNER),
            None,
        )
        with pytest.raises(StaleRetryRequest):
            retry_history(request, object())
        assert request.generation == await db_conn.fetchval("SELECT memory_epoch FROM chats WHERE user_id=$1", OWNER)
        assert len(read_columns) == 1 and "branch_id" in read_columns[0] and "messages" not in read_columns[0]
        assert not surface.reads and surface.wire.downloads == 1
        vision, quick = surface.sdk
        image = next(part["inlineData"] for part in vision["contents"][0]["parts"] if "inlineData" in part)
        with Image.open(BytesIO(base64.urlsafe_b64decode(image["data"]))) as pixels:
            assert pixels.size == (12, 8) and pixels.convert("RGB").getpixel((0, 0))[1] > 100
        assert quick["contents"] == [{"role": "user", "parts": [{"text": DERIVED}]}]
        assert (ROLE in str(quick["systemInstruction"])) is (kind == "modern")
        assert quick["tools"] == [{"googleSearch": {}}] and request.response_ref
        ref = request.response_ref[::-1]
        await dispatch(surface, click(surface, ref, request.callback_data, 3))
        assert len(surface.sdk) == 3 and surface.sdk[2] == quick and surface.wire.downloads == 1
        assert request.response_ref[::-1] != ref and ANSWER in surface.wire.out[request.response_ref[::-1]]["text"]
        assert surface.reads == [(True, 0 if kind == "legacy-zero" else size)]
        with pytest.raises(StaleRetryRequest):
            begin_request(
                OWNER, "chat", CAPTION, await chats.get_user_chat(OWNER, include_history=False), retry=request
            )
    assert await db_conn.fetchval("SELECT count(*) FROM active_chat_messages WHERE user_id=$1", OWNER) == size


@pytest.mark.parametrize("epoch", [0, 83])
async def test_existing_legacy_photos_use_physical_generation_and_display_no_hidden_preferences(db_conn, epoch):
    await seed(db_conn, legacy=True, epoch=epoch)
    origin = await photo_quick_search.get_photo_quick_search_input(OWNER)
    assert origin and origin.memory_epoch == epoch and origin.owner_id == OWNER
    assert origin.system_prompt is None and origin.branch_id is None and not hasattr(origin, "history")


@pytest.mark.parametrize("change", ["display-name", "competing-chat", "owner-delete"])
async def test_new_chat_records_its_actual_owner_generation_before_releasing_the_account(db_conn, monkeypatch, change):
    import asyncpg

    from app.repos.crocodile_daily import update_user_display_name

    await seed(db_conn, missing=True)
    read = photo_quick_search.db_query

    async def while_first_owner_is_observed(*args, **kwargs):
        rows = await read(*args, **kwargs)
        assert rows and rows[0]["memory_epoch"] is None
        if change == "display-name":
            # The real Mini App also updates this row; it is not a new Telegram account.
            await update_user_display_name(OWNER, "Имя для таблицы игроков")
        elif change == "competing-chat":
            await db_conn.execute("INSERT INTO chats(user_id) VALUES($1)", OWNER)
        else:
            # A DELETE needs a conflicting row lock. NOWAIT proves exclusion without a wall-clock sleep.
            with pytest.raises(asyncpg.LockNotAvailableError):
                async with db_conn.transaction():
                    await db_conn.fetchval("SELECT user_id FROM users WHERE user_id=$1 FOR UPDATE NOWAIT", OWNER)
        return rows

    monkeypatch.setattr(photo_quick_search, "db_query", while_first_owner_is_observed)
    origin = await photo_quick_search.get_photo_quick_search_input(OWNER)
    actual = await db_conn.fetchval("SELECT memory_epoch FROM chats WHERE user_id=$1", OWNER)
    assert actual is not None
    if change == "competing-chat":
        assert origin is None
    else:
        assert origin and origin.memory_epoch == actual and origin.owner_id == OWNER
        if change == "display-name":
            assert (
                await db_conn.fetchval("SELECT display_name FROM users WHERE user_id=$1", OWNER)
                == "Имя для таблицы игроков"
            )
