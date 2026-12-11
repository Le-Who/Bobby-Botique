"""A Telegram burst belongs to its original sender, chat and forum topic."""

import asyncio

import pytest
from telegram import Message

from app.middleware import debounce

pytestmark = pytest.mark.asyncio


def source(sender, room, topic, text, sequence=1, *, photo=False):
    values = {
        "date": 1,
        "message_id": sequence,
        "chat": {"type": "supergroup" if room < 0 else "private", "id": room},
        "from": {"id": sender, "is_bot": False, "first_name": "Fixture"},
    }
    if topic is not None:
        values.update(message_thread_id=topic, is_topic_message=True)
    if photo:
        values.update(
            caption=text,
            photo=[{"file_id": "opaque", "file_unique_id": "size", "width": 20, "height": 20}],
            forward_origin={"type": "hidden_user", "sender_user_name": "Fixture", "date": 1},
        )
    else:
        values["text"] = text
    return Message.de_json(values, None)


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(debounce, "_debounce_slots", {})
    monkeypatch.setattr(debounce, "_DEFAULT_WINDOW_S", 60)
    monkeypatch.setattr(debounce, "_FORWARD_WINDOW_S", 60)
    return debounce._debounce_slots


@pytest.mark.parametrize(
    ("other", "same"),
    [
        ((21, -1001, 5), True),
        ((21, -1001, 6), False),
        ((21, -1002, 5), False),
        ((21, 21, None), False),
        ((22, -1001, 5), False),
        ((21, -1001, None), False),
    ],
)
async def test_only_same_audience_is_coalesced(windows, other, same):
    a = source(21, -1001, 5, "alpha")
    b = source(*other, "beta", 2)
    first = asyncio.create_task(debounce.debounce_message(21, a))
    second = None
    try:
        await asyncio.sleep(0)
        assert len(windows) == 1
        second = asyncio.create_task(debounce.debounce_message(other[0], b))
        await asyncio.sleep(0)
        for slot in list(windows.values()):
            slot.ready_event.set()
        results = await asyncio.wait_for(asyncio.gather(first, second), 2)
        observed = [
            (x.chat_id, x.message_thread_id, r.build_llm_context()) for x, r in zip((a, b), results, strict=True) if r
        ]
        assert observed == (
            [(a.chat_id, 5, "alpha\nbeta")]
            if same
            else [(a.chat_id, 5, "alpha"), (b.chat_id, b.message_thread_id, "beta")]
        )
        assert not windows
    finally:
        for task in (first, second):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(*(x for x in (first, second) if x is not None), return_exceptions=True)


@pytest.mark.parametrize(
    ("room", "topic", "same"), [(-1001, 5, True), (-1002, 5, False), (-1001, 6, False), (21, None, False)]
)
async def test_forwarded_photo_joins_only_its_own_existing_window(windows, room, topic, same):
    task = asyncio.create_task(debounce.debounce_message(21, source(21, -1001, 5, "alpha")))
    try:
        await asyncio.sleep(0)
        assert len(windows) == 1
        picture = source(21, room, topic, "ordinary picture", 2, photo=True)
        accepted = await debounce.inject_forwarded_photo(21, picture)
        next(iter(windows.values())).ready_event.set()
        result = await asyncio.wait_for(task, 2)
        assert (accepted, result.forwarded_photo_messages) == (same, [picture] if same else [])
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
