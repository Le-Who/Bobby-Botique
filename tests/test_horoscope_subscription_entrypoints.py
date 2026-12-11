from datetime import UTC, datetime, time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram import Bot, CallbackQuery, Chat, InaccessibleMessage, Location, Message, Update, User
from telegram.ext import CallbackQueryHandler, CommandHandler, ConversationHandler, MessageHandler

from app.handlers import horoscope_subscription as horoscope
from app.horoscope_signs import HOROSCOPE_SIGN_LABELS


@pytest.mark.asyncio
@pytest.mark.filterwarnings("error::telegram.warnings.PTBUserWarning")
@pytest.mark.parametrize(
    ("handler", "data"),
    [
        (horoscope.start_subscribe_horoscope, "start_horoscope"),
        (horoscope.horoscope_settings_callback, "horo_settings:start"),
        (horoscope.horoscope_now_callback, "horo_settings:now:today"),
    ],
)
async def test_inaccessible_horoscope_entry_answers_without_opening_flow(monkeypatch, handler, data):
    subscription = AsyncMock()
    monkeypatch.setattr(horoscope, "get_horoscope_subscription", subscription)
    bot = MagicMock(spec=Bot)
    user = User(id=42, first_name="Offline", is_bot=False)
    query = CallbackQuery(
        id="stale-horoscope-menu",
        from_user=user,
        chat_instance="chat",
        message=InaccessibleMessage(Chat(id=42, type=Chat.PRIVATE), 100),
        data=data,
    )
    query.set_bot(bot)
    context = SimpleNamespace(user_data={}, bot=bot)

    assert await handler(Update(update_id=1, callback_query=query), context) == ConversationHandler.END

    bot.answer_callback_query.assert_awaited_once()
    bot.edit_message_text.assert_not_awaited()
    bot.send_message.assert_not_awaited()
    subscription.assert_not_awaited()
    assert context.user_data == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["accessible", "inaccessible", "inline", "no_data"])
async def test_tomorrow_time_button_replaces_message_only_for_a_usable_choice(kind):
    bot = MagicMock(spec=Bot)
    chat = Chat(id=42, type=Chat.PRIVATE)
    user = User(id=42, first_name="Offline", is_bot=False)
    message = None
    if kind == "inaccessible":
        message = InaccessibleMessage(chat, 100)
    elif kind != "inline":
        message = Message(100, datetime(2026, 1, 1, tzinfo=UTC), chat)
        message.set_bot(bot)
    query = CallbackQuery(
        id="time-picker",
        from_user=user,
        chat_instance="chat",
        message=message,
        data="horo_time_tomorrow:20:00" if kind != "no_data" else None,
        game_short_name="offline-game" if kind == "no_data" else None,
        inline_message_id="offline-inline" if kind == "inline" else None,
    )
    query.set_bot(bot)
    context = SimpleNamespace(user_data={"horo_time_tomorrow": "19:00"}, bot=bot)

    result = await horoscope.on_time_tomorrow_btn(Update(update_id=1, callback_query=query), context)

    bot.answer_callback_query.assert_awaited_once()
    if kind == "accessible":
        assert result == horoscope.CHOOSE_TZ
        assert context.user_data["horo_time_tomorrow"] == "20:00"
        bot.delete_message.assert_awaited_once()
        bot.send_message.assert_awaited_once()
        assert bot.send_message.await_args.kwargs["chat_id"] == chat.id
    else:
        assert result == horoscope.CHOOSE_TIME_TOMORROW
        assert context.user_data["horo_time_tomorrow"] == "19:00"
        bot.delete_message.assert_not_awaited()
        bot.send_message.assert_not_awaited()


def make_update(entrypoint):
    messages = []

    async def reply_text(text, **kwargs):
        messages.append({"text": text, **kwargs})

    message = SimpleNamespace(reply_text=reply_text)
    query = None
    if entrypoint in ("start_horoscope", "horo_settings:start"):
        query = SimpleNamespace(data=entrypoint, answer=AsyncMock(), edit_message_text=reply_text)
    update = SimpleNamespace(
        effective_message=message,
        message=None if query else message,
        effective_user=SimpleNamespace(id=42),
        effective_chat=SimpleNamespace(id=42),
        callback_query=query,
    )
    context = SimpleNamespace(user_data={}, bot=SimpleNamespace(send_message=reply_text))
    if entrypoint == "deep_link":
        context.user_data["horo_payload"] = "subscribe_horoscope_leo"
    return update, context, messages


def entry_callback(entrypoint):
    if entrypoint == "/horoscope":
        handler = horoscope.build_horoscope_subscription_handler()
        commands = [
            item for item in handler.entry_points if isinstance(item, CommandHandler) and "horoscope" in item.commands
        ]
        assert len(commands) == 1, "/horoscope must be registered as a subscription entrypoint"
        return commands[0].callback
    if entrypoint == "гороскоп":
        return next(
            item.callback
            for item in horoscope.build_horoscope_subscription_handler().entry_points
            if isinstance(item, MessageHandler)
        )
    if entrypoint == "horo_settings:start":
        return horoscope.horoscope_settings_callback
    return horoscope.start_subscribe_horoscope


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entrypoint", ["/horoscope", "гороскоп", "start_horoscope", "horo_settings:start", "deep_link"]
)
@pytest.mark.parametrize("active", [True, False])
async def test_existing_subscription_entrypoints_show_management_not_setup(monkeypatch, entrypoint, active):
    subscription = {
        "user_id": 42,
        "sign": "aries",
        "time_today": time(8, 30),
        "time_tomorrow": None,
        "utc_offset": 2,
        "is_active": active,
    }
    monkeypatch.setattr(horoscope, "get_horoscope_subscription", AsyncMock(return_value=subscription))
    update, context, messages = make_update(entrypoint)
    original_user_data = dict(context.user_data)

    state = await entry_callback(entrypoint)(update, context)

    assert state == ConversationHandler.END
    assert len(messages) == 1
    assert "♈ Овен" in messages[0]["text"]
    assert "08:30" in messages[0]["text"]
    assert ("Активна" if active else "Приостановлена") in messages[0]["text"]
    buttons = [button for row in messages[0]["reply_markup"].inline_keyboard for button in row]
    assert [button.callback_data for button in buttons] == [
        "horo_settings:now:today",
        "horo_settings:now:tomorrow",
        "horo_settings:edit",
        "horo_settings:toggle",
        "horo_settings:delete",
    ]
    assert ("Приостановить" if active else "Возобновить") in buttons[3].text
    assert context.user_data == original_user_data


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "entrypoint", ["/horoscope", "гороскоп", "start_horoscope", "horo_settings:start", "deep_link"]
)
async def test_new_subscriber_entrypoints_still_open_sign_selection(monkeypatch, entrypoint):
    monkeypatch.setattr(horoscope, "get_horoscope_subscription", AsyncMock(return_value=None))
    update, context, messages = make_update(entrypoint)

    state = await entry_callback(entrypoint)(update, context)

    if entrypoint in ("/horoscope", "гороскоп"):
        assert state == ConversationHandler.END
        buttons = [button for row in messages[0]["reply_markup"].inline_keyboard for button in row]
        assert {button.callback_data for button in buttons} == {
            "horo_settings:now:today",
            "horo_settings:now:tomorrow",
            "start_horoscope",
        }
        return
    assert state == horoscope.CHOOSE_SIGN
    buttons = [button for row in messages[0]["reply_markup"].inline_keyboard for button in row]
    assert [(button.callback_data, button.text) for button in buttons] == [
        (f"horo_sign:{sign}", label) for sign, label in HOROSCOPE_SIGN_LABELS.items()
    ]


def test_subscription_sign_order_and_unknown_sign_fallback():
    assert tuple(HOROSCOPE_SIGN_LABELS) == (
        "aries",
        "taurus",
        "gemini",
        "cancer",
        "leo",
        "virgo",
        "libra",
        "scorpio",
        "sagittarius",
        "capricorn",
        "aquarius",
        "pisces",
    )
    assert "Знак: unknown-sign" in horoscope._summary_text("unknown-sign", None, None, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["start", "edit"])
async def test_setup_callbacks_enter_conversation_for_followup_sign_selection(monkeypatch, action):
    handler = horoscope.build_horoscope_subscription_handler()
    data = f"horo_settings:{action}"
    entries = [
        item for item in handler.entry_points if isinstance(item, CallbackQueryHandler) and item.pattern.match(data)
    ]
    assert len(entries) == 1, "Setup callbacks must belong to the conversation so their returned state is retained"
    monkeypatch.setattr(horoscope, "get_horoscope_subscription", AsyncMock(return_value=None))
    update, context, messages = make_update("horo_settings:start")
    update.callback_query.data = data

    state = await entries[0].callback(update, context)

    assert state == horoscope.CHOOSE_SIGN
    assert state in handler.states
    buttons = [button for row in messages[0]["reply_markup"].inline_keyboard for button in row]
    assert len(buttons) == 12


@pytest.mark.asyncio
async def test_location_message_uses_packaged_timezone_and_displays_the_subscription_summary():
    bot = MagicMock(spec=Bot)
    chat = Chat(id=42, type=Chat.PRIVATE)
    when = datetime(2026, 1, 1, tzinfo=UTC)
    placeholder = Message(101, when, chat)
    placeholder.set_bot(bot)
    bot.send_message.return_value = placeholder
    message = Message(100, when, chat, location=Location(longitude=139.70, latitude=35.69))
    message.set_bot(bot)
    context = SimpleNamespace(user_data={"horo_sign": "aries"})

    state = await horoscope.on_tz_location(Update(update_id=1, message=message), context)

    assert state == horoscope.CONFIRM
    assert context.user_data["horo_utc_offset"] == 9
    assert bot.send_message.await_count == 2
    bot.delete_message.assert_awaited_once()
    summary = bot.send_message.await_args.kwargs
    assert "UTC+9" in summary["text"]
    assert summary["reply_markup"].inline_keyboard[0][0].callback_data == "horo_confirm:yes"
