"""Registered direct Telegram photo → visible chooser → the genuine button pressed by its owner."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from telegram import Update
from telegram.error import TimedOut
from telegram.ext import Application

from app import state
from app.handlers import agent, callbacks, messages, msg_media
from app.repos import chats
from app.runtime_settings import lifecycle
from app.runtime_settings.store import SettingsSnapshot
from tests.integration.contracts.test_group_regular_context import Wire, until
from tests.integration.contracts.test_group_regular_context import only_local_transports as only_local_transports

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.usefixtures("only_local_transports")]
UID = 914578
USER = {"id": UID, "is_bot": False, "first_name": "fixture", "language_code": "ru"}
LEGACY_BUTTONS = ["complex:vision_only", "complex:confirm", "complex:cancel"]
BUTTONS = [button + ":direct" for button in LEGACY_BUTTONS]


class PhotoWire(Wire):
    def __init__(self):
        super().__init__()
        self.deleted = []

    async def do_request(self, url, method, request_data=None, *args, **kwargs):
        if url.endswith("/deleteMessage"):
            self.deleted.append((request_data.parameters["chat_id"], request_data.parameters["message_id"]))
        return await super().do_request(url, method, request_data, *args, **kwargs)


@pytest.fixture
async def surface(db_conn, monkeypatch):
    await db_conn.execute("INSERT INTO users(user_id,is_authorized) VALUES($1,1)", UID)
    await db_conn.execute("INSERT INTO chats(user_id,model,ltm_enabled) VALUES($1,'gemini-2.5-flash',false)", UID)
    state.purge_user_runtime_state(UID)
    wire = PhotoWire()
    started = []
    scoped_descriptions = []
    album_release = asyncio.Event()
    app = (
        Application.builder()
        .token("123:local")
        .request(wire)
        .get_updates_request(wire)
        .updater(None)
        .job_queue(None)
        .build()
    )
    messages.register(app)
    callbacks.register(app)

    async def vision(placeholder, source, _state, **kwargs):
        started.append(("vision", source.message_id, source.caption))
        scoped_descriptions.append(isinstance(_state, chats.PhotoAppendOrigin))

    async def search(placeholder, source, prefix, *, direct_quick=False):
        assert direct_quick is (prefix == "?" and source.media_group_id is None)
        started.append((prefix, source.message_id, source.caption))

    async def album(_placeholder, _update, _context, items, caption, *, native_album):
        assert native_album
        started.append(("album", [m.message_id for m in items], caption))

    async def flush(group, context, _seconds):
        await album_release.wait()
        await msg_media._process_media_group(group, context)

    monkeypatch.setattr(agent, "_handle_photo", vision)
    monkeypatch.setattr(agent, "_handle_complex_agent_search", search)
    monkeypatch.setattr(agent, "process_media_group_request", album)
    monkeypatch.setattr(msg_media, "delayed_process_media_group", flush)
    monkeypatch.setattr(state, "_schedule_persist", lambda _s: None)
    snap = lifecycle._operation_snapshot.set(SettingsSnapshot(49, {}))

    async def photo(caption, mid=15, chat=UID, **fields):
        source = {
            "date": 1,
            "message_id": mid,
            "chat": {"id": chat, "type": "private" if chat > 0 else "supergroup"},
            "from": USER,
            "photo": [{"file_id": "photo", "file_unique_id": "fixture", "width": 8, "height": 8}],
            **fields,
        }
        if caption is not None:
            source["caption"] = caption
        await app.process_update(Update.de_json({"update_id": mid, "message": source}, app.bot))

        return source

    async def click(ref, which, cid, *, quoted=None, issued=None):
        response = dict(wire.out[ref])
        if quoted is not None:
            response["reply_to_message"] = quoted
        await app.process_update(
            Update.de_json(
                {
                    "update_id": 100 + cid,
                    "callback_query": {
                        "id": str(cid),
                        "chat_instance": "fixture",
                        "from": USER,
                        "data": issued if issued is not None else wire.keyboards[ref][which],
                        "message": response,
                    },
                },
                app.bot,
            )
        )
        await until(lambda: any(k == str(cid) for k, _ in wire.acks))

    try:
        async with app:
            await app.start()
            try:
                yield SimpleNamespace(
                    photo=photo,
                    click=click,
                    wire=wire,
                    started=started,
                    album_release=album_release,
                    scoped_descriptions=scoped_descriptions,
                )
            finally:
                album_release.set()
                await app.stop()
                if task := state.get_active_task(UID):
                    await asyncio.wait_for(task, 5)
                await msg_media.stop_media_groups_cleanup()
    finally:
        lifecycle._operation_snapshot.reset(snap)
        state.purge_user_runtime_state(UID)


async def menu(s, buttons=BUTTONS):
    await until(lambda: s.started or buttons in s.wire.keyboards.values())
    assert not s.started
    ref = next(r for r, k in reversed(s.wire.keyboards.items()) if k == buttons)
    assert "Обнаружен сложный запрос" in s.wire.out[ref]["text"]
    await until(lambda: not state.is_ordinary_request_busy(UID))
    return ref


@pytest.mark.parametrize("prefix", ["?", "??"])
@pytest.mark.parametrize("button", [0, 1, 2], ids=["description", "search", "cancel"])
async def test_direct_private_question_waits_for_its_real_choice(surface, db_conn, prefix, button):
    s = surface
    caption = f"{prefix} что это за цвет?"
    await s.photo(caption)
    ref = await menu(s)
    assert s.wire.acks == []
    assert not await db_conn.fetchval("SELECT EXISTS(SELECT 1 FROM active_chat_messages WHERE user_id=$1)", UID)
    await s.click(ref, button, 77)
    assert s.wire.acks == [("77", None)]
    if button == 2:
        await until(lambda: ref in s.wire.deleted)
        assert not s.started
    else:
        await until(lambda: bool(s.started))
        assert s.started == [("vision" if button == 0 else prefix, 15, caption)]
        assert s.scoped_descriptions == ([True] if button == 0 else [])


@pytest.mark.parametrize(
    "caption,chat,fields",
    [
        (None, UID, {}),
        ("какой цвет?", UID, {}),
        (" ? текст", UID, {}),
        ("? цвет", -1000161, {}),
        ("?? цвет", UID, {"forward_origin": {"type": "hidden_user", "sender_user_name": "fixture", "date": 1}}),
    ],
)
async def test_other_non_album_photos_keep_existing_dispatch(surface, caption, chat, fields):
    s = surface
    await s.photo(caption, chat=chat, **fields)
    await until(lambda: bool(s.started) or any(k == BUTTONS for k in s.wire.keyboards.values()))
    assert s.started == [("vision", 15, caption)]
    assert s.scoped_descriptions == [chat == UID and not fields]
    assert BUTTONS not in s.wire.keyboards.values()


@pytest.mark.parametrize(("count", "button"), [(1, 1), (2, None), (1, 0)], ids=["1", "2", "singleton-description"])
async def test_existing_native_album_dispatch_is_unchanged(surface, count, button):
    s = surface
    group = "fixture-album"
    caption = "?? это фото"
    original = await s.photo(caption, media_group_id=group)
    await until(lambda: group in msg_media.MEDIA_GROUPS)
    if count == 2:
        await s.photo(None, 16, media_group_id=group)
        await until(lambda: len(msg_media.MEDIA_GROUPS[group]["messages"]) == 2)
    s.album_release.set()
    if count == 1:
        ref = await menu(s, LEGACY_BUTTONS)
        await s.click(ref, button, 64, quoted=original)
        await until(lambda: bool(s.started))
        assert s.started == [("??" if button == 1 else "vision", 15, caption)]
        assert s.scoped_descriptions == ([] if button == 1 else [False])
    else:
        await until(lambda: bool(s.started))
        assert s.started == [("album", [15, 16], caption)]
        assert BUTTONS not in s.wire.keyboards.values()


async def test_old_chooser_cannot_select_a_new_photo_and_busy_does_not_start_work(surface):
    s = surface
    old_photo = await s.photo("? первая", 15)
    old = await menu(s)
    old_search = s.wire.keyboards[old][1]
    await s.photo("?? вторая", 16)
    await until(lambda: sum(k == BUTTONS for k in s.wire.keyboards.values()) == 2)
    current = await menu(s)
    assert current != old
    await s.click(old, 1, 71, quoted=old_photo, issued=old_search)
    assert not s.started
    async with state.get_user_lock(UID):
        await s.click(current, 1, 72)
        assert s.wire.acks[-1][1] and not s.started
    await s.click(current, 1, 73)
    await until(lambda: bool(s.started))
    assert s.started == [("??", 16, "?? вторая")]


@pytest.mark.parametrize("selected", [0, 1, 2], ids=["description", "search", "cancel"])
async def test_taps_from_same_displayed_menu_only_take_effect_once(surface, selected):
    s = surface
    original = await s.photo("? первая")
    ref = await menu(s)
    issued = list(s.wire.keyboards[ref])
    await s.click(ref, selected, 77, quoted=original, issued=issued[selected])
    if selected == 2:
        await until(lambda: ref in s.wire.deleted)
    else:
        await until(lambda: bool(s.started))
    await until(lambda: not state.is_ordinary_request_busy(UID))
    await s.click(
        ref, 1 if selected == 2 else selected, 78, quoted=original, issued=issued[1 if selected == 2 else selected]
    )
    assert s.wire.acks[0] == ("77", None) and s.wire.acks[-1][1]
    assert s.wire.deleted == ([ref] if selected == 2 else [])
    assert s.started == ([] if selected == 2 else [("vision" if selected == 0 else "?", 15, "? первая")])


async def test_second_tap_while_first_ack_in_flight_cannot_start_another_choice(surface, monkeypatch):
    s = surface
    original = await s.photo("?? первая")
    ref = await menu(s)
    issued = list(s.wire.keyboards[ref])
    arrived, release = asyncio.Event(), asyncio.Event()
    real = s.wire.do_request

    async def hold_first_ack(url, method, request_data=None, *args, **kwargs):
        if url.endswith("/answerCallbackQuery") and request_data.parameters["callback_query_id"] == "79":
            arrived.set()
            await release.wait()
        return await real(url, method, request_data, *args, **kwargs)

    monkeypatch.setattr(s.wire, "do_request", hold_first_ack)
    first = asyncio.create_task(s.click(ref, 1, 79, quoted=original, issued=issued[1]))
    try:
        await asyncio.wait_for(arrived.wait(), 4)
        await s.click(ref, 2, 80, quoted=original, issued=issued[2])
        assert s.wire.acks == [("80", "Этот выбор уже закрыт. Отправьте фото ещё раз.")]
        assert not s.wire.deleted and not s.started
    finally:
        release.set()
        await first
    await until(lambda: bool(s.started))
    assert s.started == [("??", 15, "?? первая")]


async def test_direct_menu_uses_one_send_no_history_or_worker_and_still_selects_its_source(surface, monkeypatch):
    s = surface
    writes = []
    full_reads = []
    queued = []
    direct_request = s.wire.do_request

    async def reject_menu_edits(url, method, request_data=None, *args, **kwargs):
        endpoint = url.rsplit("/", 1)[-1]
        if endpoint in ("sendMessage", "editMessageText"):
            writes.append(endpoint)
            if endpoint == "editMessageText":
                return 400, json.dumps(
                    {"ok": False, "error_code": 400, "description": "Bad Request: message to edit not found"}
                ).encode()
        return await direct_request(url, method, request_data, *args, **kwargs)

    real_query = chats.db_query

    async def observe(query, *args, **kwargs):
        if "from public.active_chat_messages" in query.casefold():
            full_reads.append(query)
        return await real_query(query, *args, **kwargs)

    real_submit = messages._submit_request_worker

    async def count_worker(*args, **kwargs):
        queued.append(True)
        return await real_submit(*args, **kwargs)

    monkeypatch.setattr(s.wire, "do_request", reject_menu_edits)
    monkeypatch.setattr(chats, "db_query", observe)
    monkeypatch.setattr(messages, "_submit_request_worker", count_worker)
    await s.photo("?? проверить")
    ref = await menu(s)
    assert writes == ["sendMessage"] and not full_reads and not queued
    assert state.get_last_bot_message(UID) == (ref[1], ref[0])
    monkeypatch.setattr(s.wire, "do_request", direct_request)
    await s.click(ref, 1, 74)
    await until(lambda: bool(s.started))
    assert s.started == [("??", 15, "?? проверить")]


@pytest.mark.parametrize("lost_ack", [False, True], ids=["refused", "lost-ack"])
async def test_unconfirmed_menu_send_never_replays_and_releases_owner_admission(surface, monkeypatch, lost_ack):
    s = surface
    attempts = []
    original = s.wire.do_request

    async def uncertain(url, method, request_data=None, *args, **kwargs):
        if url.endswith("/sendMessage"):
            attempts.append(1)
            if lost_ack:
                await original(url, method, request_data, *args, **kwargs)
                raise TimedOut("synthetic acknowledgement lost")
            return 400, json.dumps(
                {"ok": False, "error_code": 400, "description": "Bad Request: synthetic rejection"}
            ).encode()
        return await original(url, method, request_data, *args, **kwargs)

    monkeypatch.setattr(s.wire, "do_request", uncertain)
    await s.photo("? первая")
    await until(lambda: attempts and not state.is_ordinary_request_busy(UID))
    assert attempts == [1] and not s.started
    assert len(s.wire.keyboards) == int(lost_ack)
    monkeypatch.setattr(s.wire, "do_request", original)
    await s.photo("?? вторая", 16)
    await until(lambda: sum(k == BUTTONS for k in s.wire.keyboards.values()) == int(lost_ack) + 1)
    fresh = await menu(s)
    await s.click(fresh, 1, 75)
    await until(lambda: bool(s.started))
    assert s.started == [("??", 16, "?? вторая")]
