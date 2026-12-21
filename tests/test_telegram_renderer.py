"""Interface-level tests for Telegram rendering and Long Read fallback."""

import asyncio
import html
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from markupsafe import Markup
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import RetryAfter

from app.response_delivery.renderer import (
    DeliveryKind,
    RendererProtocolError,
    TelegramBotTransport,
    TelegramDeliveryError,
    TelegramMessageRef,
    TelegramMessageTransport,
    TelegramRenderer,
)


class RecordingTransport:
    def __init__(self, *, edit_failures: int = 0, send_fails: bool = False):
        self.current_ref = TelegramMessageRef(chat_id=10, message_id=1)
        self.edit_failures = edit_failures
        self.send_fails = send_fails
        self.edits: list[dict] = []
        self.sends: list[dict] = []

    async def edit(self, text, *, parse_mode, reply_markup):
        self.edits.append({"text": text, "parse_mode": parse_mode, "reply_markup": reply_markup})
        if self.edit_failures:
            self.edit_failures -= 1
            raise RuntimeError("edit failed")

    async def send(self, text, *, parse_mode, reply_markup):
        self.sends.append({"text": text, "parse_mode": parse_mode, "reply_markup": reply_markup})
        if self.send_fails:
            raise RuntimeError("send failed")
        self.current_ref = TelegramMessageRef(
            chat_id=self.current_ref.chat_id,
            message_id=self.current_ref.message_id + 1,
        )
        return self.current_ref


def _actions() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("Action", callback_data="action")]])


@pytest.mark.asyncio
async def test_draft_hides_split_suggestions_without_hiding_markdown_links():
    transport = RecordingTransport()
    session = TelegramRenderer(transport, min_chunk_size=1, debounce_seconds=0).open()
    for piece in ("Ответ [", "Source](https://example.com)", "\n\n[ ", "SUGG", "ESTIONS: Один | ", "Два ]"):
        await session.append(piece)

    assert transport.edits
    assert any("Source" in edit["text"] for edit in transport.edits)
    assert all("SUGG" not in edit["text"] and "Один" not in edit["text"] for edit in transport.edits)


@pytest.mark.asyncio
async def test_short_final_response_is_authoritative_and_contains_actions():
    transport = RecordingTransport()
    renderer = TelegramRenderer(transport, message_limit=4000)
    session = renderer.open()

    await session.append("draft")
    receipt = await session.finalize(
        displayed_text="**Final** answer",
        title="Answer",
        actions=_actions(),
    )

    assert receipt.kind is DeliveryKind.MESSAGE
    assert receipt.final_message == TelegramMessageRef(chat_id=10, message_id=1)
    assert "Final" in transport.edits[-1]["text"]
    assert transport.edits[-1]["reply_markup"].inline_keyboard[0][0].callback_data == "action"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limit", "chunks"),
    [
        (12, ["  ", "&", "<", "🙂", "!"]),
        (16, ["  ", "Я", "\u00a0", "'", '"', "x"]),
        (4096, ["x" * 4090, "&", "🙂", "!"]),
        (5000, ["x" * 4090, "&", "<", "🙂", "🙂", "🙂", "🙂", "🙂", "🙂", "🙂"]),
    ],
)
async def test_literal_draft_freezes_at_the_full_formatter_boundary(limit, chunks):
    from app.utils.text_format import fits_telegram_html

    transport = RecordingTransport()
    renderer = TelegramRenderer(transport, message_limit=limit, min_chunk_size=1, debounce_seconds=0)
    session = renderer.open()
    prefix = ""
    expected = []
    frozen = False
    for chunk in chunks:
        prefix += chunk
        await session.append(chunk)
        if prefix.strip() and not frozen:
            escaped = html.escape(prefix)
            if fits_telegram_html(escaped, limit):
                expected.append(escaped + " ▌" if fits_telegram_html(escaped + " ▌", limit) else escaped)
            else:
                expected.append(
                    renderer._summary(prefix) + "\n\n... 📝 <i>[Текст получается очень длинным, формирую статью]</i>"
                )
                frozen = True
        assert [edit["text"] for edit in transport.edits] == expected
    assert frozen
    assert all(edit["parse_mode"] == "HTML" for edit in transport.edits)


@pytest.mark.asyncio
async def test_literal_deltas_escape_the_full_draft_only_when_emitting_an_edit(monkeypatch):
    from app.response_delivery import renderer as module

    tick = SimpleNamespace(monotonic=lambda: 1.0)
    escaped_lengths = []

    def escape(text):
        escaped_lengths.append(len(text))
        return html.escape(text)

    monkeypatch.setattr(module, "time", tick)
    monkeypatch.setattr(module, "html", SimpleNamespace(escape=escape))
    transport = RecordingTransport()
    session = TelegramRenderer(transport, min_chunk_size=4, debounce_seconds=0.5, message_limit=4000).open()

    for i in range(100):
        await session.append("a&")
        if i == 1:
            assert transport.edits[0]["text"] == "a&amp;a&amp; ▌"

    assert len(transport.edits) == 1
    assert sum(escaped_lengths) <= 204


@pytest.mark.asyncio
async def test_literal_stream_preserves_str_subclass_concatenation_semantics():
    from app.utils.text_format import fits_telegram_html

    transport = RecordingTransport()
    renderer = TelegramRenderer(transport, min_chunk_size=1, debounce_seconds=0)
    session = renderer.open()
    prefix = ""
    expected = []
    for chunk in ("&" * 400, Markup("данные"), "🙂", "&" * 80):
        prefix += chunk
        await session.append(chunk)
        escaped = html.escape(prefix)
        if fits_telegram_html(escaped, 4000):
            expected.append(escaped + " ▌")
        else:
            expected.append(
                renderer._summary(prefix) + "\n\n... 📝 <i>[Текст получается очень длинным, формирую статью]</i>"
            )
            break
    assert len(expected) == 2
    assert [edit["text"] for edit in transport.edits] == expected


@pytest.mark.asyncio
async def test_literal_draft_spanning_deltas_switches_to_full_markdown_rendering():
    from app.response_delivery.renderer import _formatted_html

    transport = RecordingTransport()
    session = TelegramRenderer(transport, min_chunk_size=1, debounce_seconds=0).open()
    prefix = "Деталь & текст\n\n"
    for chunk in (prefix, "-", "-", "-", "\n\n**после**"):
        await session.append(chunk)

    expected = [
        html.escape(prefix) + " ▌",
        html.escape(prefix + "-") + " ▌",
        html.escape(prefix + "--") + " ▌",
        _formatted_html(prefix + "---") + " ▌",
        _formatted_html(prefix + "---\n\n**после**") + " ▌",
    ]
    assert [edit["text"] for edit in transport.edits] == expected


@pytest.mark.asyncio
async def test_debounced_edits_keep_skipped_text_and_final_keyboard(monkeypatch):
    now = 1.0
    monkeypatch.setattr("app.response_delivery.renderer.time", SimpleNamespace(monotonic=lambda: now))
    transport = RecordingTransport()
    session = TelegramRenderer(transport, min_chunk_size=1).open()
    await session.append("Start ")
    await session.append("**bold")
    assert [edit["text"] for edit in transport.edits] == ["Start  ▌"]
    now += 1
    await session.append("**")
    assert transport.edits[-1]["text"] == "Start <b>bold</b> ▌"
    await session.append(" end")
    await session.finalize(displayed_text="Start **bold** end", title="Answer", actions=_actions())
    assert [edit["text"] for edit in transport.edits][-1] == "Start <b>bold</b> end"
    assert transport.edits[-1]["reply_markup"] == _actions()


@pytest.mark.asyncio
async def test_crossing_the_long_read_limit_freezes_the_draft_even_during_debounce(monkeypatch):
    monkeypatch.setattr("app.response_delivery.renderer.time", SimpleNamespace(monotonic=lambda: 10))
    transport = RecordingTransport()
    session = TelegramRenderer(transport).open()
    await session.append("a" * 24)
    await session.append("b" * 4000)
    await session.append("c" * 4000)
    assert len(transport.edits) == 2
    assert "формирую статью" in transport.edits[-1]["text"]
    assert len(transport.edits[-1]["text"]) <= 4000


@pytest.mark.asyncio
async def test_filtered_trace_crossing_the_raw_limit_respects_debounce(monkeypatch):
    monkeypatch.setattr("app.response_delivery.renderer.time", SimpleNamespace(monotonic=lambda: 10))
    transport = RecordingTransport()
    session = TelegramRenderer(transport, message_limit=30).open()
    await session.append("a" * 24)
    await session.append("\n[tool_code]\n")
    assert len(transport.edits) == 1


@pytest.mark.asyncio
async def test_draft_cursor_never_overflows_the_formatted_message_budget():
    transport = RecordingTransport()
    session = TelegramRenderer(transport, message_limit=30, min_chunk_size=1, debounce_seconds=0).open()
    await session.append("**" + "x" * 23 + "**")
    assert [edit["text"] for edit in transport.edits] == ["<b>" + "x" * 23 + "</b>"]


@pytest.mark.asyncio
async def test_final_response_splits_when_only_its_formatting_limit_is_exceeded(monkeypatch):
    from app.response_delivery import renderer as module

    formatter = MagicMock(wraps=module._formatted_html)
    monkeypatch.setattr(module, "_formatted_html", formatter)
    transport = RecordingTransport()
    renderer = TelegramRenderer(transport, private_content=True)
    actions = _actions()

    displayed = "**🧪** " * 101
    receipt = await renderer.open().finalize(displayed_text=displayed, title="Answer", actions=actions)
    formatter.assert_called_once_with(displayed)

    assert receipt.kind is DeliveryKind.SPLIT
    assert len(transport.edits) == 1 and len(transport.sends) == 1
    assert transport.edits[0]["reply_markup"] is None
    assert transport.sends[0]["reply_markup"] == actions
    chunks = [transport.edits[0]["text"], transport.sends[0]["text"]]
    assert sum(chunk.count("<b>🧪</b>") for chunk in chunks) == 101
    assert all(chunk.count("<b>") <= 100 for chunk in chunks)


@pytest.mark.asyncio
async def test_reader_storage_success_does_not_publish_public_copy_by_default():
    transport = RecordingTransport()
    actions = _actions()
    original_rows = actions.inline_keyboard
    submitted = []
    renderer = TelegramRenderer(
        transport,
        message_limit=100,
        webapp_base_url="https://bot.example.com",
        store_long_message=AsyncMock(return_value=True),
        create_telegraph_page=AsyncMock(return_value="https://telegra.ph/cold-copy"),
        store_telegraph_url=AsyncMock(return_value=True),
        submit_background=lambda coroutine: (submitted.append(coroutine), coroutine.close()),
    )

    receipt = await renderer.open().finalize(
        displayed_text="A" * 300,
        title="Answer",
        actions=actions,
    )

    assert receipt.kind is DeliveryKind.READER
    assert receipt.publication_url.startswith("https://bot.example.com/webapp/reader?id=")
    rows = transport.edits[-1]["reply_markup"].inline_keyboard
    assert rows[0][0].web_app.url == receipt.publication_url
    assert rows[1][0].callback_data == "action"
    assert actions.inline_keyboard == original_rows
    assert submitted == []


@pytest.mark.asyncio
async def test_reader_can_publish_telegraph_copy_when_explicitly_enabled():
    transport = RecordingTransport()
    submitted = []
    renderer = TelegramRenderer(
        transport,
        message_limit=100,
        webapp_base_url="https://bot.example.com",
        store_long_message=AsyncMock(return_value=True),
        create_telegraph_page=AsyncMock(return_value="https://telegra.ph/cold-copy"),
        store_telegraph_url=AsyncMock(return_value=True),
        submit_background=lambda coroutine: (submitted.append(coroutine), coroutine.close()),
        telegraph_publication_enabled=True,
    )

    receipt = await renderer.open().finalize(
        displayed_text="A" * 300,
        title="Answer",
        actions=_actions(),
    )

    assert receipt.kind is DeliveryKind.READER
    assert len(submitted) == 1


@pytest.mark.asyncio
async def test_reader_edit_failure_recovers_by_sending_new_message():
    transport = RecordingTransport(edit_failures=1)
    renderer = TelegramRenderer(
        transport,
        message_limit=100,
        webapp_base_url="https://bot.example.com",
        store_long_message=AsyncMock(return_value=True),
        create_telegraph_page=AsyncMock(return_value=None),
        store_telegraph_url=AsyncMock(return_value=False),
        submit_background=lambda coroutine: coroutine.close(),
    )

    receipt = await renderer.open().finalize(
        displayed_text="A" * 300,
        title="Answer",
        actions=_actions(),
    )

    assert receipt.kind is DeliveryKind.READER
    assert receipt.final_message.message_id == 2
    assert len(transport.edits) == 1
    assert len(transport.sends) == 1


@pytest.mark.asyncio
async def test_redis_failure_uses_synchronous_telegraph_fallback():
    transport = RecordingTransport()
    create_page = AsyncMock(return_value="https://telegra.ph/full-answer")
    renderer = TelegramRenderer(
        transport,
        message_limit=100,
        webapp_base_url="https://bot.example.com",
        telegraph_publication_enabled=True,
        store_long_message=AsyncMock(return_value=False),
        create_telegraph_page=create_page,
        store_telegraph_url=AsyncMock(),
    )

    receipt = await renderer.open().finalize(
        displayed_text="A" * 300,
        title="Answer",
        actions=_actions(),
    )

    assert receipt.kind is DeliveryKind.TELEGRAPH
    assert receipt.publication_url == "https://telegra.ph/full-answer"
    assert transport.edits[-1]["reply_markup"].inline_keyboard[0][0].url == receipt.publication_url
    create_page.assert_awaited_once()


@pytest.mark.asyncio
async def test_telegraph_failure_splits_full_answer_and_actions_only_on_last_message():
    transport = RecordingTransport()
    renderer = TelegramRenderer(
        transport,
        message_limit=100,
        webapp_base_url="",
        create_telegraph_page=AsyncMock(return_value=None),
    )

    receipt = await renderer.open().finalize(
        displayed_text=("paragraph " * 80),
        title="Answer",
        actions=_actions(),
    )

    assert receipt.kind is DeliveryKind.SPLIT
    calls = [*transport.edits, *transport.sends]
    assert len(calls) > 1
    assert all(call["reply_markup"] is None for call in calls[:-1])
    assert calls[-1]["reply_markup"].inline_keyboard[0][0].callback_data == "action"


@pytest.mark.asyncio
async def test_total_telegram_failure_raises_delivery_error():
    transport = RecordingTransport(edit_failures=20, send_fails=True)
    renderer = TelegramRenderer(
        transport,
        message_limit=100,
        webapp_base_url="",
        create_telegraph_page=AsyncMock(return_value=None),
    )

    with pytest.raises(TelegramDeliveryError):
        await renderer.open().finalize(
            displayed_text="A" * 300,
            title="Answer",
            actions=_actions(),
        )


@pytest.mark.asyncio
async def test_renderer_session_rejects_append_or_second_finalize_after_finalization():
    session = TelegramRenderer(RecordingTransport()).open()
    await session.finalize(displayed_text="done", title="Answer", actions=None)

    with pytest.raises(RendererProtocolError):
        await session.append("late")
    with pytest.raises(RendererProtocolError):
        await session.finalize(displayed_text="again", title="Answer", actions=None)


@pytest.mark.asyncio
async def test_send_only_transport_supports_deferred_delivery_without_placeholder():
    message = MagicMock(chat_id=10, message_id=77, message_thread_id=None)
    bot = MagicMock()
    bot.send_message = AsyncMock(return_value=message)
    renderer = TelegramRenderer(TelegramBotTransport(bot, chat_id=10))

    with patch("app.response_delivery.renderer.record_exception") as failures:
        receipt = await renderer.open().finalize(
            displayed_text="Deferred answer",
            title="Answer",
            actions=None,
        )

    failures.assert_not_called()
    assert receipt.final_message == TelegramMessageRef(chat_id=10, message_id=77)
    bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_reply_source_becomes_editable_only_after_first_send():
    reply = MagicMock(chat_id=10, message_id=77, message_thread_id=None, edit_text=AsyncMock())
    source = MagicMock(chat_id=10, message_id=3, reply_text=AsyncMock(return_value=reply))
    renderer = TelegramRenderer(TelegramMessageTransport(source, editable=False))

    with patch("app.response_delivery.renderer.record_exception") as failures:
        for text in ("First", "Replacement"):
            receipt = await renderer.open().finalize(displayed_text=text, title="Answer", actions=None)
            assert receipt.final_message.message_id == 77

    failures.assert_not_called()
    source.reply_text.assert_awaited_once()
    source.edit_text.assert_not_called()
    reply.edit_text.assert_awaited_once()


@pytest.mark.asyncio
async def test_metrics_failure_after_confirmed_edit_does_not_resend():
    transport = RecordingTransport()
    session = TelegramRenderer(transport).open()
    with patch("app.response_delivery.renderer.record_first_visible_text", side_effect=RuntimeError):
        receipt = await session.finalize(displayed_text="Answer", model_content="Answer", title="Answer", actions=None)

    assert receipt.message_ids == (1,)
    assert len(transport.edits) == 1
    assert not transport.sends


@pytest.mark.asyncio
async def test_transport_metric_cannot_turn_a_confirmed_edit_into_a_retry():
    message = MagicMock(
        chat_id=10, message_id=77, message_thread_id=None, edit_text=AsyncMock(), reply_text=AsyncMock()
    )
    session = TelegramRenderer(TelegramMessageTransport(message)).open()
    with patch("app.observability.request_metrics.record_stage", side_effect=RuntimeError) as stage:
        receipt = await session.finalize(displayed_text="Answer", title="Answer", actions=None)

    assert receipt.message_ids == (77,)
    stage.assert_called_once()
    message.edit_text.assert_awaited_once()
    message.reply_text.assert_not_awaited()


@pytest.fixture
def flood_clock(monkeypatch):
    from app.response_delivery import renderer as module

    monkeypatch.setenv("PTB_TIMEDELTA", "1")
    clock = SimpleNamespace(now=100.0, waits=[])

    async def sleep(delay):
        clock.waits.append(delay)
        clock.now += delay

    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(module, "asyncio", SimpleNamespace(sleep=sleep, CancelledError=asyncio.CancelledError))
    return clock


class FloodTransport(RecordingTransport):
    def __init__(self, clock, *, edits=(), sends=()):
        super().__init__()
        self.clock = clock
        self.errors = {"edit": iter(edits), "send": iter(sends)}
        self.calls = []

    def before(self, method, text):
        self.calls.append((method, self.clock.now, text))
        if error := next(self.errors[method], None):
            raise error

    async def edit(self, text, **kwargs):
        self.before("edit", text)
        return await super().edit(text, **kwargs)

    async def send(self, text, **kwargs):
        self.before("send", text)
        return await super().send(text, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("timedelta_mode", [False, True])
async def test_final_edit_waits_for_server_and_marks_text_only_after_delivery(flood_clock, monkeypatch, timedelta_mode):
    monkeypatch.setenv("PTB_TIMEDELTA", "1" if timedelta_mode else "0")
    error = RetryAfter(timedelta(seconds=5))
    assert isinstance(error.retry_after, timedelta if timedelta_mode else int)
    transport = FloodTransport(flood_clock, edits=[error])
    session = TelegramRenderer(transport).open()
    visible = []
    with patch(
        "app.response_delivery.renderer.record_first_visible_text",
        side_effect=lambda: visible.append(flood_clock.now),
    ):
        receipt = await session.finalize(
            displayed_text="answer", model_content="answer", title="Answer", actions=_actions()
        )
    assert transport.calls == [("edit", 100.0, "answer"), ("edit", 105.0, "answer")]
    assert flood_clock.waits == [5.0] and visible == [105.0]
    assert receipt.message_ids == (1,) and transport.edits[0]["reply_markup"] == _actions()


@pytest.mark.asyncio
async def test_legacy_flood_hint_waits_until_retry_after_and_preserves_final(flood_clock):
    transport = FloodTransport(flood_clock, edits=[RuntimeError("429 Too Many Requests retry_after=1")] * 2)
    receipt = await TelegramRenderer(transport).open().finalize(displayed_text="answer", title="Answer", actions=None)
    assert transport.calls == [("edit", t, "answer") for t in (100.0, 101.0, 102.0)]
    assert receipt.kind is DeliveryKind.MESSAGE


@pytest.mark.asyncio
@pytest.mark.parametrize("long_read", [False, True])
async def test_blocked_preview_skips_status_and_final_fallback_without_publication(flood_clock, long_read):
    transport = FloodTransport(flood_clock, edits=[RetryAfter(120)])
    publisher = AsyncMock(return_value="https://example.test/article")
    storage = AsyncMock(return_value=True)
    session = TelegramRenderer(
        transport,
        message_limit=50,
        webapp_base_url="https://example.test",
        store_long_message=storage,
        create_telegraph_page=publisher,
        telegraph_publication_enabled=True,
        debounce_seconds=0,
        min_chunk_size=1,
    ).open()
    with patch("app.response_delivery.renderer.record_first_visible_text") as mark:
        await session.append("preview")
        await session.show_status("please wait")
        await session.append("x" * 60)
        with pytest.raises(TelegramDeliveryError):
            await session.finalize(displayed_text="z" * (100 if long_read else 4), title="Answer", actions=None)
    assert transport.calls == [("edit", 100.0, "preview ▌")]
    assert flood_clock.waits == []
    mark.assert_not_called()
    storage.assert_not_awaited()
    publisher.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("errors", "times"),
    [((3, 3), [100.0, 103.0]), ((1, 1, 1), [100.0, 101.0, 102.0])],
)
async def test_final_flood_is_bounded_without_new_send_split_or_publication(flood_clock, errors, times):
    transport = FloodTransport(flood_clock, edits=[RetryAfter(x) for x in errors])
    publisher = AsyncMock()
    storage = AsyncMock(return_value=True)
    session = TelegramRenderer(
        transport,
        message_limit=50,
        webapp_base_url="https://example.test",
        store_long_message=storage,
        create_telegraph_page=publisher,
        telegraph_publication_enabled=True,
    ).open()
    with (
        patch("app.response_delivery.renderer.record_first_visible_text") as mark,
        pytest.raises(TelegramDeliveryError),
    ):
        await session.finalize(displayed_text="z" * 100, model_content="z", title="Answer", actions=None)
    assert [(method, t) for method, t, text in transport.calls] == [("edit", t) for t in times]
    storage.assert_awaited_once()
    publisher.assert_not_awaited()
    mark.assert_not_called()


@pytest.mark.asyncio
async def test_deleted_placeholder_retry_repeats_only_rejected_send(flood_clock):
    transport = FloodTransport(flood_clock, edits=[ValueError("placeholder removed")], sends=[RetryAfter(2)])
    receipt = (
        await TelegramRenderer(transport).open().finalize(displayed_text="final", title="Answer", actions=_actions())
    )
    assert [(m, t) for m, t, _ in transport.calls] == [("edit", 100.0), ("send", 100.0), ("send", 102.0)]
    assert receipt.message_ids == (2,) and transport.sends[0]["reply_markup"] == _actions()


@pytest.mark.asyncio
async def test_split_retries_only_rejected_part_and_preserves_action_rows(flood_clock):
    transport = FloodTransport(flood_clock, sends=[RetryAfter(2)])
    session = TelegramRenderer(transport, message_limit=50, private_content=True).open()
    receipt = await session.finalize(displayed_text="a" * 90, model_content="a", title="Answer", actions=_actions())
    assert [(m, t) for m, t, _ in transport.calls] == [("edit", 100.0), ("send", 100.0), ("send", 102.0)]
    assert transport.calls[1][2] == transport.calls[2][2]
    assert receipt.message_ids == (1, 2)
    assert transport.edits[0]["reply_markup"] is None and transport.sends[0]["reply_markup"] == _actions()


@pytest.mark.asyncio
async def test_preview_cooldown_can_expire_before_the_final_write(flood_clock):
    transport = FloodTransport(flood_clock, edits=[RetryAfter(20)])
    session = TelegramRenderer(transport, debounce_seconds=0, min_chunk_size=1).open()
    await session.append("before")
    flood_clock.now += 17
    await session.append(" after")
    with patch("app.response_delivery.renderer.record_first_visible_text") as mark:
        receipt = await session.finalize(displayed_text="final", model_content="final", title="Answer", actions=None)
    assert transport.calls == [("edit", 100.0, "before ▌"), ("edit", 120.0, "final")]
    assert flood_clock.waits == [3.0] and receipt.message_ids == (1,)
    mark.assert_called_once()


@pytest.mark.asyncio
async def test_split_shares_its_budget_and_does_not_replay_visible_parts(flood_clock):
    transport = FloodTransport(flood_clock, sends=[RetryAfter(3), None, RetryAfter(3)])
    session = TelegramRenderer(transport, message_limit=50, private_content=True).open()
    with (
        patch("app.response_delivery.renderer.record_first_visible_text") as mark,
        pytest.raises(TelegramDeliveryError),
    ):
        await session.finalize(displayed_text="a" * 120, model_content="a", title="Answer", actions=_actions())
    assert [(m, t) for m, t, _ in transport.calls] == [
        ("edit", 100.0),
        ("send", 100.0),
        ("send", 103.0),
        ("send", 103.0),
    ]
    assert len(transport.edits) == len(transport.sends) == 1 and flood_clock.waits == [3.0]
    mark.assert_called_once()


@pytest.mark.asyncio
async def test_rejected_telegraph_link_is_not_replaced_with_a_split_message(flood_clock):
    transport = FloodTransport(flood_clock, edits=[RetryAfter(120)])
    publish = AsyncMock(return_value="https://example.test/article")
    session = TelegramRenderer(
        transport,
        message_limit=50,
        webapp_base_url="",
        create_telegraph_page=publish,
        telegraph_publication_enabled=True,
    ).open()
    with pytest.raises(TelegramDeliveryError):
        await session.finalize(displayed_text="a" * 90, title="Answer", actions=None)
    publish.assert_awaited_once()
    assert [method for method, _, _ in transport.calls] == ["edit"]


@pytest.mark.asyncio
async def test_ambiguous_send_failure_is_not_replayed(flood_clock):
    transport = FloodTransport(
        flood_clock, edits=[RuntimeError("deleted")], sends=[TimeoutError("lost ack for chat 429")]
    )
    session = TelegramRenderer(transport).open()
    with pytest.raises(TelegramDeliveryError):
        await session.finalize(displayed_text="x", title="Answer", actions=None)
    assert transport.calls == [("edit", 100.0, "x"), ("send", 100.0, "x")]
    assert flood_clock.waits == []


@pytest.mark.asyncio
async def test_cancelling_a_server_flood_wait_does_not_send_a_fallback(flood_clock, monkeypatch):
    from app.response_delivery import renderer as module

    sleeping = asyncio.Event()

    async def wait(_):
        sleeping.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(module.asyncio, "sleep", wait)
    transport = FloodTransport(flood_clock, edits=[RetryAfter(2)])
    task = asyncio.create_task(
        TelegramRenderer(transport).open().finalize(displayed_text="x", title="Answer", actions=None)
    )
    await asyncio.wait_for(sleeping.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert transport.calls == [("edit", 100.0, "x")]


@pytest.mark.asyncio
async def test_long_read_threshold_is_based_on_formatted_html_length():
    transport = RecordingTransport()
    renderer = TelegramRenderer(
        transport,
        message_limit=20,
        webapp_base_url="",
        create_telegraph_page=AsyncMock(return_value=None),
    )

    receipt = await renderer.open().finalize(
        displayed_text="**" + ("A" * 15) + "**",
        title="Answer",
        actions=None,
    )

    assert receipt.kind is DeliveryKind.SPLIT


@pytest.mark.asyncio
async def test_split_chain_balances_and_reopens_html_formatting():
    transport = RecordingTransport()
    renderer = TelegramRenderer(
        transport,
        message_limit=60,
        webapp_base_url="",
        create_telegraph_page=AsyncMock(return_value=None),
    )

    receipt = await renderer.open().finalize(
        displayed_text="**" + ("word " * 80) + "**",
        title="Answer",
        actions=None,
    )

    assert receipt.kind is DeliveryKind.SPLIT
    chunks = [call["text"] for call in [*transport.edits, *transport.sends]]
    assert len(chunks) > 1
    assert all(chunk.count("<b>") == chunk.count("</b>") for chunk in chunks)


@pytest.mark.asyncio
async def test_message_transport_sends_directly_when_reply_target_was_deleted():
    placeholder = MagicMock(chat_id=10, message_id=1, message_thread_id=77)
    placeholder.chat.id = 10
    placeholder.reply_text = AsyncMock(side_effect=RuntimeError("Message to be replied not found"))
    sent = MagicMock(chat_id=10, message_id=2, message_thread_id=77)
    bot = MagicMock()
    bot.send_message = AsyncMock(return_value=sent)
    transport = TelegramMessageTransport(placeholder, bot=bot, chat_id=10)

    ref = await transport.send("answer", parse_mode="HTML", reply_markup=None)

    assert ref == TelegramMessageRef(chat_id=10, message_id=2, message_thread_id=77)
    bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "chunks",
    [
        ("Однажды, ", "научно-популярно: ", "«пять» & три < четырёх. ", 'It\'s "fine" 🙂\n'),
        ("пролог\n-", "-", "-", "\nготово"),
        ("Первая ", "*", "*звезда", "**", " и _буквы_", " конца."),
        ("О до", "кументе:\n#", "# Заголовок\n", "> цитата", "\n[ссылка](https://example.test)"),
        ("не ", "`", "`", "`py\nx > 0", "\n```", "\\! ~~правка~~"),
        ("  \n", "[tool_", "code]\n", "import google_search\n", "Ответ.", " > 1"),
    ],
)
async def test_streamed_edits_match_canonical_formatting_at_every_delta(chunks):
    from app.response_delivery.normalization import strip_hallucinated_tool_trace
    from app.response_delivery.renderer import _formatted_html

    transport = RecordingTransport()
    session = TelegramRenderer(transport, min_chunk_size=1, debounce_seconds=0).open()
    raw = ""
    expected = []
    for piece in chunks:
        raw += piece
        await session.append(piece)
        visible = strip_hallucinated_tool_trace(raw)
        if visible.strip():
            expected.append(_formatted_html(visible) + " ▌")
        assert [edit["text"] for edit in transport.edits] == expected


@pytest.mark.asyncio
async def test_literal_deltas_do_not_reparse_markdown_but_escaped_length_still_freezes_immediately():
    from app.response_delivery import renderer as module

    transport = RecordingTransport()
    session = TelegramRenderer(transport, message_limit=12, min_chunk_size=1000).open()
    with patch.object(module, "_formatted_html", wraps=module._formatted_html) as formatted:
        for piece in ("я", " ", "&", "-", "-", "да"):
            await session.append(piece)
        assert formatted.call_count == 0
        assert transport.edits == []
        await session.append('"')
        assert len(transport.edits) == 1
        assert "формирую статью" in transport.edits[0]["text"]
        await session.append("позже")
        assert len(transport.edits) == 1
