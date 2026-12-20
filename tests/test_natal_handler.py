from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image
from telegram import CallbackQuery, Chat, Message, Update, User
from telegram.ext import CallbackQueryHandler, ConversationHandler

from app.handlers.natal_chart import (
    _NATAL_COVER_PATH,
    NATAL_CONFIRM,
    NATAL_COUNTRY,
    NATAL_DATE,
    NATAL_FOCUS,
    NATAL_PLACE,
    NATAL_TABLE,
    NATAL_TIME_VALUE,
    _confirmation_text,
    _mode_keyboard,
    build_natal_chart_handler,
    clear_natal_user_data,
    natal_command,
    on_confirm,
    on_country,
    on_country_selected,
    on_date,
    on_date_picker,
    on_focus,
    on_mode,
    on_place,
    on_place_missing,
    on_place_selected,
    on_table_input,
    on_time_picker,
    on_time_precision,
    on_time_value,
)
from app.natal.models import (
    BirthInput,
    ChartData,
    InputQuality,
    NatalReport,
    PlanetPosition,
    ReportSection,
    ReportType,
    TimePrecision,
)
from tests.natal_privacy_fakes import install_natal_privacy_database


@pytest.fixture(autouse=True)
def natal_database_boundary(monkeypatch):
    return install_natal_privacy_database(monkeypatch)


def test_natal_cover_asset_exists():
    assert _NATAL_COVER_PATH.exists()
    assert _NATAL_COVER_PATH.stat().st_size > 2_000_000
    with Image.open(_NATAL_COVER_PATH) as image:
        assert image.size == (1448, 1086)


def test_confirmation_text_displays_dotted_date_with_month_name():
    text = _confirmation_text(
        BirthInput(
            birth_date="1997-11-09",
            time_precision=TimePrecision.EXACT,
            birth_time="03:00",
            birth_place="Odesa, Odesa Oblast, Ukraine",
            focus="general",
        )
    )

    assert "09.11.1997" in text
    assert "9 ноября 1997" in text
    assert "1997-11-09" not in text


def test_mode_keyboard_uses_miniapp_form_when_https_base_is_configured(monkeypatch):
    monkeypatch.setattr(
        "app.config.settings",
        SimpleNamespace(WEBAPP_BASE_URL="https://bot.example.com"),
    )

    keyboard = _mode_keyboard()
    buttons = [button for row in keyboard.inline_keyboard for button in row]
    labels = [button.text for button in buttons]
    webapp_button = next(button for button in buttons if button.text == "Заполнить в приложении")

    assert labels == ["Заполнить в приложении", "Заполнить пошагово", "Отмена"]
    assert buttons[1].callback_data == "natal_mode:choose"
    assert webapp_button.web_app is not None
    assert webapp_button.web_app.url == "https://bot.example.com/webapp/natal-form"
    assert webapp_button.callback_data is None
    assert all(button.text != "Отправить таблицей" for button in buttons)
    assert all("Только матрица" not in button.text for button in buttons)
    assert all("на сайте" not in button.text for button in buttons)


class FakeMessage:
    def __init__(self, text: str = "") -> None:
        self.text = text
        self.replies = []
        self.edit_text = AsyncMock()
        self.delete = AsyncMock()
        self.last_reply_message = None

    async def reply_text(self, text, **kwargs):
        reply = FakeMessage(text)
        self.last_reply_message = reply
        self.replies.append((text, kwargs))
        return reply


class FakeCallbackQuery:
    def __init__(self, data: str) -> None:
        self.data = data
        self.message = FakeMessage()
        self.answer = AsyncMock()
        self.edit_message_text = AsyncMock()


def make_update(text: str = ""):
    return SimpleNamespace(
        message=FakeMessage(text),
        effective_user=SimpleNamespace(id=123),
        effective_chat=SimpleNamespace(id=456),
    )


def make_callback_update(data: str):
    return SimpleNamespace(
        message=None,
        callback_query=FakeCallbackQuery(data),
        effective_user=SimpleNamespace(id=123),
        effective_chat=SimpleNamespace(id=456),
    )


def make_context(bot=None):
    if bot is None:
        bot = SimpleNamespace(send_photo=AsyncMock(), send_message=AsyncMock())
    return SimpleNamespace(user_data={"natal_memory_epoch": 100}, bot=bot)


@pytest.mark.asyncio
async def test_natal_confirmation_without_user_data_does_not_generate(monkeypatch):
    update = make_callback_update("natal_confirm:yes")
    context = make_context()
    context.user_data = None
    generate = AsyncMock()
    monkeypatch.setattr("app.handlers.natal_chart.create_natal_report", generate)

    state = await on_confirm(update, context)

    assert state == ConversationHandler.END
    update.callback_query.answer.assert_awaited_once_with()
    update.callback_query.edit_message_text.assert_awaited_once_with("Данные не найдены. Запустите /natal заново.")
    generate.assert_not_awaited()


def first_callback_data(update, text_part: str) -> str:
    keyboard = update.message.replies[-1][1]["reply_markup"].inline_keyboard
    for row in keyboard:
        for button in row:
            if text_part in button.text:
                return button.callback_data
    raise AssertionError(f"No inline button containing {text_part!r}")


def edited_callback_data(context, text_part: str) -> str:
    flow_message = context.user_data["natal_flow_message"]
    keyboard = flow_message.edit_text.await_args.kwargs["reply_markup"].inline_keyboard
    for row in keyboard:
        for button in row:
            if text_part in button.text:
                return button.callback_data
    raise AssertionError(f"No edited inline button containing {text_part!r}")


def fake_natal_report(url: str) -> NatalReport:
    return NatalReport(
        report_id=url.rsplit("/", 1)[-1],
        user_id=123,
        chart=ChartData(
            input_quality=InputQuality(
                time_precision=TimePrecision.UNKNOWN,
                houses_available=False,
                angles_available=False,
            ),
            planets=[
                PlanetPosition(
                    key="sun",
                    label="Солнце",
                    longitude=325.0,
                    sign="Водолей",
                    degree_in_sign=25.0,
                )
            ],
            aspects=[],
        ),
        svg="<svg></svg>",
        sections=[ReportSection(id="section-sun", title="Солнце", body_markdown="body")],
        hosted_url=url,
    )


@pytest.mark.asyncio
async def test_natal_command_sends_mode_selection(monkeypatch):
    monkeypatch.setattr("app.handlers.natal_chart._natal_reports_enabled_for_handler", lambda: True)
    update = make_update()
    context = make_context()

    state = await natal_command(update, context)

    assert state == "NATAL_MODE"
    assert "Натальная карта и матрица судьбы" in update.message.replies[0][0]
    assert "достаточно даты" in update.message.replies[0][0]
    assert "точное время рождения" in update.message.replies[0][0]
    assert "Натальная карта строится" not in update.message.replies[0][0]
    assert "natal_flow_message" in context.user_data


@pytest.mark.asyncio
async def test_natal_command_accepts_start_callback_and_acknowledges_it(monkeypatch):
    monkeypatch.setattr("app.handlers.natal_chart._natal_reports_enabled_for_handler", lambda: True)
    query = FakeCallbackQuery("start_natal")
    update = SimpleNamespace(
        message=None,
        effective_message=query.message,
        callback_query=query,
        effective_user=SimpleNamespace(id=123),
        effective_chat=SimpleNamespace(id=456),
    )
    context = make_context()

    state = await natal_command(update, context)

    assert state == "NATAL_MODE"
    query.answer.assert_awaited_once()
    assert "Натальная карта и матрица судьбы" in query.message.replies[0][0]
    assert context.user_data["natal_flow_message"] is query.message.last_reply_message


@pytest.mark.asyncio
async def test_natal_command_acknowledges_deleted_start_without_replacing_current_input(monkeypatch):
    import app.handlers.natal_chart as natal_handlers

    bot = SimpleNamespace(answer_callback_query=AsyncMock(), send_message=AsyncMock())
    update = Update.de_json(
        {
            "update_id": 1,
            "callback_query": {
                "id": "expired-natal-menu",
                "chat_instance": "private-chat",
                "from": {"id": 123, "first_name": "Member", "is_bot": False},
                "data": "start_natal",
                "message": {"message_id": 2, "date": 0, "chat": {"id": 123, "type": "private"}},
            },
        },
        bot,
    )
    context = make_context()
    capture = AsyncMock()
    monkeypatch.setattr(natal_handlers, "capture_natal_epoch", capture)

    assert await natal_command(update, context) is None

    bot.answer_callback_query.assert_awaited_once()
    bot.send_message.assert_not_awaited()
    capture.assert_not_awaited()
    assert context.user_data == {"natal_memory_epoch": 100}


@pytest.mark.asyncio
async def test_natal_command_does_not_collect_birth_data_when_reports_disabled(monkeypatch):
    monkeypatch.setattr("app.handlers.natal_chart._natal_reports_enabled_for_handler", lambda: False)
    update = make_update()
    context = make_context()

    state = await natal_command(update, context)

    assert state == -1
    assert "временно недоступны" in update.message.replies[0][0]
    assert context.user_data == {}


@pytest.mark.asyncio
async def test_step_flow_edits_single_prompt_message_for_text_steps(monkeypatch):
    monkeypatch.setattr("app.handlers.natal_chart._natal_reports_enabled_for_handler", lambda: True)
    context = make_context()
    start_update = make_update()

    assert await natal_command(start_update, context) == "NATAL_MODE"
    flow_message = context.user_data["natal_flow_message"]

    assert await on_mode(make_callback_update("natal_mode:step"), context) == NATAL_DATE
    assert await on_date(make_update("14.02.1995"), context) == "NATAL_TIME_PRECISION"

    flow_message.edit_text.assert_awaited()
    assert "Время рождения" in flow_message.edit_text.await_args.args[0]


@pytest.mark.asyncio
async def test_step_flow_deletes_raw_text_inputs_after_processing(monkeypatch):
    monkeypatch.setattr("app.handlers.natal_chart._natal_reports_enabled_for_handler", lambda: True)
    context = make_context()

    date_update = make_update("14.02.1995")
    assert await on_date(date_update, context) == "NATAL_TIME_PRECISION"

    date_update.message.delete.assert_awaited_once()
    assert context.user_data["natal_date"] == "1995-02-14"
    assert "14.02.1995" in date_update.message.replies[-1][0]
    assert "удаляю" in date_update.message.replies[-1][0]


@pytest.mark.asyncio
async def test_date_picker_selects_november_ninth_without_text_input(monkeypatch):
    monkeypatch.setattr("app.handlers.natal_chart._natal_reports_enabled_for_handler", lambda: True)
    context = make_context()

    assert await on_mode(make_callback_update("natal_mode:step"), context) == NATAL_DATE
    assert await on_date_picker(make_callback_update("natal_date:day:9"), context) == NATAL_DATE
    assert await on_date_picker(make_callback_update("natal_date:month:11"), context) == NATAL_DATE
    assert await on_date_picker(make_callback_update("natal_date:year:1997"), context) == NATAL_DATE

    done_update = make_callback_update("natal_date:done")
    state = await on_date_picker(done_update, context)

    assert state == "NATAL_TIME_PRECISION"
    assert context.user_data["natal_date"] == "1997-11-09"
    text = done_update.callback_query.edit_message_text.await_args.args[0]
    assert "09.11.1997" in text
    assert "9 ноября 1997" in text


@pytest.mark.asyncio
async def test_date_picker_year_page_can_be_changed_with_buttons():
    context = make_context()
    context.user_data["natal_date_picker_view"] = "year"

    update = make_callback_update("natal_date:year_page:1970")
    state = await on_date_picker(update, context)

    assert state == NATAL_DATE
    keyboard = update.callback_query.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
    labels = [button.text for row in keyboard for button in row]
    assert "1970" in labels
    assert "1989" in labels


@pytest.mark.asyncio
async def test_step_flow_uses_buttons_for_time_precision_and_focus():
    context = make_context()

    update = make_update("14.02.1995")
    await on_date(update, context)
    _, kwargs = update.message.replies[-1]
    keyboard = kwargs["reply_markup"].inline_keyboard
    assert any(button.callback_data == "natal_time_precision:unknown" for row in keyboard for button in row)

    from app.natal.city_catalog import search_cities

    city = search_cities("Оде", limit=1, country_code="UA")[0]
    place_update = make_callback_update(f"natal_place:{city.geoname_id}")
    context.user_data["natal_country_code"] = "UA"

    assert await on_place_selected(place_update, context) == NATAL_FOCUS
    focus_keyboard = place_update.callback_query.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
    assert any(button.callback_data == "natal_focus:relationships" for row in focus_keyboard for button in row)


@pytest.mark.asyncio
async def test_exact_time_picker_selects_time_without_text_input():
    context = make_context()

    assert await on_time_precision(make_callback_update("natal_time_precision:exact"), context) == NATAL_TIME_VALUE
    assert await on_time_picker(make_callback_update("natal_time:hour:3"), context) == NATAL_TIME_VALUE
    assert await on_time_picker(make_callback_update("natal_time:minute:0"), context) == NATAL_TIME_VALUE

    done_update = make_callback_update("natal_time:done")
    state = await on_time_picker(done_update, context)

    assert state == NATAL_COUNTRY
    assert context.user_data["natal_time_precision"] == TimePrecision.EXACT
    assert context.user_data["natal_time_value"] == "03:00"
    text = done_update.callback_query.edit_message_text.await_args.args[0]
    assert "03:00" in text
    assert "Страна рождения" in text


@pytest.mark.asyncio
async def test_country_prompt_contains_fast_country_buttons():
    context = make_context()

    update = make_callback_update("natal_time_precision:unknown")
    assert await on_time_precision(update, context) == NATAL_COUNTRY

    keyboard = update.callback_query.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
    buttons = [button for row in keyboard for button in row]
    assert any(button.text == "Украина" and button.callback_data == "natal_country:UA" for button in buttons)
    assert any(button.text == "Россия" and button.callback_data == "natal_country:RU" for button in buttons)
    assert any(button.text == "Беларусь" and button.callback_data == "natal_country:BY" for button in buttons)


@pytest.mark.asyncio
async def test_country_selection_shows_fast_city_buttons_for_selected_country():
    context = make_context()

    update = make_callback_update("natal_country:UA")
    assert await on_country_selected(update, context) == NATAL_PLACE

    keyboard = update.callback_query.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
    labels = [button.text for row in keyboard for button in row]
    callbacks = [button.callback_data for row in keyboard for button in row]
    assert "Киев" in labels
    assert "Харьков" in labels
    assert "Львов" in labels
    assert any(callback and callback.startswith("natal_place:") for callback in callbacks)


@pytest.mark.asyncio
async def test_table_mode_stores_parsed_birth_input():
    update = make_update(
        """
        Дата рождения: 1995-02-14
        Время рождения: неизвестно
        Страна рождения: Украина
        Место рождения: Kyiv, Ukraine
        """
    )
    context = make_context()

    state = await on_table_input(update, context)

    assert state == NATAL_CONFIRM
    assert context.user_data["natal_birth_input"].time_precision == TimePrecision.UNKNOWN
    assert context.user_data["natal_birth_input"].birth_place_country_code == "UA"
    update.message.delete.assert_awaited_once()


@pytest.mark.asyncio
async def test_table_mode_embeds_local_city_coordinates_before_confirmation():
    update = make_update(
        """
        Дата рождения: 1995-02-14
        Время рождения: неизвестно
        Страна рождения: Украина
        Место рождения: Одесса
        """
    )
    context = make_context()

    state = await on_table_input(update, context)

    assert state == NATAL_CONFIRM
    birth_input = context.user_data["natal_birth_input"]
    assert birth_input.birth_place_display_name == "Odesa, Odesa Oblast, Ukraine"
    assert birth_input.birth_place_timezone == "Europe/Kyiv"
    assert birth_input.birth_place_latitude is not None
    assert birth_input.birth_place_longitude is not None


@pytest.mark.asyncio
async def test_table_mode_uses_region_hint_for_same_name_city():
    update = make_update(
        """
        Дата рождения: 1995-02-14
        Время рождения: неизвестно
        Страна рождения: США
        Место рождения: Reading, Massachusetts
        """
    )
    context = make_context()

    state = await on_table_input(update, context)

    assert state == NATAL_CONFIRM
    birth_input = context.user_data["natal_birth_input"]
    assert birth_input.birth_place_display_name == "Reading, Massachusetts, United States"


@pytest.mark.asyncio
async def test_table_mode_rejects_unknown_local_city_before_confirmation():
    update = make_update(
        """
        Дата рождения: 1995-02-14
        Время рождения: неизвестно
        Страна рождения: Украина
        Место рождения: Definitely Missing Natal City
        """
    )
    context = make_context()

    state = await on_table_input(update, context)

    assert state == NATAL_TABLE
    assert "Город не найден" in update.message.replies[0][0]
    assert "natal_birth_input" not in context.user_data


@pytest.mark.asyncio
async def test_table_mode_requires_birth_country():
    update = make_update(
        """
        Дата рождения: 1995-02-14
        Время рождения: неизвестно
        Место рождения: Kyiv, Ukraine
        """
    )
    context = make_context()

    state = await on_table_input(update, context)

    assert state == NATAL_TABLE
    assert "Страна рождения" in update.message.replies[0][0]


@pytest.mark.asyncio
async def test_step_mode_offers_all_formats_and_allows_edits_before_generating():
    context = make_context()
    choose = make_callback_update("natal_mode:choose")
    assert await on_mode(choose, context) == "NATAL_MODE"
    keyboard = choose.callback_query.edit_message_text.await_args.kwargs["reply_markup"]
    assert {b.callback_data for row in keyboard.inline_keyboard for b in row} == {
        "natal_mode:step",
        "natal_mode:combined",
        "natal_mode:matrix",
        "natal_mode:cancel",
    }
    assert await on_mode(make_callback_update("natal_mode:combined"), context) == NATAL_DATE
    assert await on_date(make_update("09.11.1997"), context) == "NATAL_TIME_PRECISION"
    assert await on_time_precision(make_update("диапазон"), context) == NATAL_TIME_VALUE
    assert await on_time_value(make_update("09:15–10:30"), context) == NATAL_COUNTRY
    country = make_callback_update("natal_country:UA")
    assert await on_country_selected(country, context) == NATAL_PLACE
    city = country.callback_query.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0]
    assert await on_place_selected(make_callback_update(city.callback_data), context) == NATAL_FOCUS
    focus = make_callback_update("natal_focus:relationships")
    assert await on_focus(focus, context) == NATAL_CONFIRM
    assert context.user_data["natal_birth_input"].report_type == ReportType.COMBINED
    message = focus.callback_query.edit_message_text.await_args
    assert "09:15–10:30" in message.args[0] and "отношения" in message.args[0]
    assert "Черновик" not in message.args[0]
    assert "матрица" in message.args[0].lower()
    buttons = [b.callback_data for row in message.kwargs["reply_markup"].inline_keyboard for b in row]
    assert "natal_confirm:date" in buttons and "natal_confirm:time" in buttons
    assert await on_confirm(make_callback_update("natal_confirm:date"), context) == NATAL_DATE
    assert "natal_birth_input" not in context.user_data
    assert await on_date(make_update("08.11.1997"), context) == NATAL_CONFIRM
    assert context.user_data["natal_birth_input"].birth_date == "1997-11-08"
    assert await on_confirm(make_callback_update("natal_confirm:time"), context) == "NATAL_TIME_PRECISION"
    assert await on_time_precision(make_update("не знаю"), context) == NATAL_CONFIRM
    birth = context.user_data["natal_birth_input"]
    assert birth.time_precision == TimePrecision.UNKNOWN
    assert birth.birth_time_range_start is None and birth.birth_place_geoname_id
    assert birth.focus == "relationships"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw", ["31.02.1997", "1899-01-01", "2999-01-01", "1997-W15-2"], ids=["invalid_day", "too_early", "future", "week"]
)
async def test_date_rejected_immediately_in_conversation(raw):
    context = make_context()
    update = make_update(raw)
    assert await on_date(update, context) == NATAL_DATE
    update.message.delete.assert_awaited_once()
    assert "natal_date" not in context.user_data
    assert update.message.replies[0][1]["reply_markup"]


@pytest.mark.asyncio
async def test_invalid_time_is_correctable_before_place_and_dst_error_before_confirm():
    context = make_context()
    context.user_data["natal_time_precision"] = TimePrecision.RANGE
    assert await on_time_value(make_update("23:30–02:00"), context) == NATAL_TIME_VALUE
    assert "natal_time_value" not in context.user_data
    context.user_data.update(
        natal_date="2024-03-10",
        natal_time_precision=TimePrecision.EXACT,
        natal_time_value="02:30",
        natal_place="New York",
        natal_country_code="US",
        natal_place_data={"timezone": "America/New_York"},
    )
    update = make_callback_update("natal_focus:career")
    assert await on_focus(update, context) == "NATAL_TIME_PRECISION"
    assert "natal_birth_input" not in context.user_data
    assert "местное время" in update.callback_query.edit_message_text.await_args.args[0]
    assert await on_time_precision(make_update("точное"), context) == NATAL_TIME_VALUE
    assert await on_time_value(make_update("03:30"), context) == NATAL_CONFIRM


@pytest.mark.asyncio
async def test_natal_command_invites_group_to_private_without_starting_form():
    update = make_update("/natal")
    update.effective_chat.type = "supergroup"
    context = make_context()
    context.user_data.clear()
    assert await natal_command(update, context) == ConversationHandler.END
    assert "личн" in update.message.replies[0][0]
    assert not context.user_data


@pytest.mark.asyncio
async def test_step_flow_exact_time_city_selection_generates_hosted_report(monkeypatch):
    captured = {}

    async def fake_create_natal_report(*, birth_input, user_id, chat_id, webhook_url, expected_epoch=None):
        captured.update(
            {
                "birth_input": birth_input,
                "user_id": user_id,
                "chat_id": chat_id,
                "webhook_url": webhook_url,
            }
        )
        return fake_natal_report(f"{webhook_url}/reports/natal/exact-report-id")

    monkeypatch.setenv("WEBHOOK_URL", "https://bot.example.com")
    monkeypatch.setattr("app.handlers.natal_chart.create_natal_report", fake_create_natal_report)
    monkeypatch.setattr(
        "app.handlers.natal_chart._get_natal_cover_photo", AsyncMock(return_value="natal-cover-file-id")
    )
    monkeypatch.setattr("app.handlers.natal_chart._remember_natal_cover_file_id", AsyncMock())

    context = make_context()
    update = make_callback_update("natal_mode:step")
    assert await on_mode(update, context) == NATAL_DATE

    update = make_update("14.02.1995")
    assert await on_date(update, context) == "NATAL_TIME_PRECISION"

    update = make_update("точное")
    assert await on_time_precision(update, context) == NATAL_TIME_VALUE

    update = make_update("06:30")
    assert await on_time_value(update, context) == NATAL_COUNTRY

    update = make_update("У")
    assert await on_country(update, context) == NATAL_COUNTRY
    update = make_callback_update(edited_callback_data(context, "UA"))
    assert await on_country_selected(update, context) == NATAL_PLACE

    update = make_update("Оде")
    assert await on_place(update, context) == NATAL_PLACE
    update = make_callback_update(edited_callback_data(context, "Odesa"))
    assert await on_place_selected(update, context) == NATAL_FOCUS

    update = make_update("отношения")
    assert await on_focus(update, context) == NATAL_CONFIRM
    birth_input = context.user_data["natal_birth_input"]
    assert birth_input.time_precision == TimePrecision.EXACT
    assert birth_input.birth_time == "06:30"
    assert birth_input.birth_place_display_name == "Odesa, Odesa Oblast, Ukraine"
    assert birth_input.birth_place_timezone == "Europe/Kyiv"

    update = make_callback_update("natal_confirm:yes")
    assert await on_confirm(update, context) == -1

    assert captured["user_id"] == 123
    assert captured["chat_id"] == 456
    assert captured["webhook_url"] == "https://bot.example.com"
    assert captured["birth_input"].birth_place_latitude is not None
    context.bot.send_photo.assert_awaited_once()
    sent = context.bot.send_photo.await_args.kwargs
    assert sent["photo"] == "natal-cover-file-id"
    assert "Натальная карта готова" in sent["caption"]
    assert "Солнце" in sent["caption"] and "Водолей" in sent["caption"]
    assert "отношения" in sent["caption"]
    assert "1995-02-14" not in sent["caption"]
    assert "Odesa" not in sent["caption"]
    buttons = [button for row in sent["reply_markup"].inline_keyboard for button in row]
    assert any(button.text == "Открыть полный разбор" for button in buttons)
    assert context.user_data == {}


@pytest.mark.asyncio
async def test_step_flow_unknown_time_city_selection_generates_limited_report(monkeypatch):
    captured = {}

    async def fake_create_natal_report(*, birth_input, user_id, chat_id, webhook_url, expected_epoch=None):
        captured["birth_input"] = birth_input
        return fake_natal_report(f"{webhook_url}/reports/natal/unknown-report-id")

    monkeypatch.setenv("WEBHOOK_URL", "https://bot.example.com")
    monkeypatch.setattr("app.handlers.natal_chart.create_natal_report", fake_create_natal_report)
    monkeypatch.setattr(
        "app.handlers.natal_chart._get_natal_cover_photo", AsyncMock(return_value="natal-cover-file-id")
    )
    monkeypatch.setattr("app.handlers.natal_chart._remember_natal_cover_file_id", AsyncMock())

    context = make_context()
    assert await on_date(make_update("14.02.1995"), context) == "NATAL_TIME_PRECISION"
    assert await on_time_precision(make_update("неизвестно"), context) == NATAL_COUNTRY

    country_update = make_update("У")
    assert await on_country(country_update, context) == NATAL_COUNTRY
    assert await on_country_selected(make_callback_update(edited_callback_data(context, "UA")), context) == NATAL_PLACE

    city_update = make_update("Оде")
    assert await on_place(city_update, context) == NATAL_PLACE
    assert await on_place_selected(make_callback_update(edited_callback_data(context, "Odesa")), context) == NATAL_FOCUS

    focus_update = make_update("общий")
    assert await on_focus(focus_update, context) == NATAL_CONFIRM
    confirmation_text = context.user_data["natal_flow_message"].edit_text.await_args.args[0]
    assert "Без точного времени" in confirmation_text

    confirm_update = make_callback_update("natal_confirm:yes")
    assert await on_confirm(confirm_update, context) == -1

    birth_input = captured["birth_input"]
    assert birth_input.time_precision == TimePrecision.UNKNOWN
    assert birth_input.birth_time is None
    assert birth_input.birth_place_timezone == "Europe/Kyiv"
    sent = context.bot.send_photo.await_args.kwargs
    assert "Без точного времени" in sent["caption"]
    assert "unknown-report-id" not in sent["caption"]


@pytest.mark.asyncio
async def test_matrix_only_mode_uses_date_and_focus_without_place(monkeypatch):
    captured = {}

    async def fake_create_natal_report(*, birth_input, user_id, chat_id, webhook_url, expected_epoch=None):
        captured["birth_input"] = birth_input
        return fake_natal_report(f"{webhook_url}/reports/natal/matrix-report-id")

    monkeypatch.setenv("WEBHOOK_URL", "https://bot.example.com")
    monkeypatch.setattr("app.handlers.natal_chart.create_natal_report", fake_create_natal_report)
    monkeypatch.setattr("app.handlers.natal_chart._get_natal_cover_photo", AsyncMock(return_value=None))

    context = make_context()

    assert await on_mode(make_callback_update("natal_mode:matrix"), context) == NATAL_DATE
    assert await on_date(make_update("1997-11-09"), context) == NATAL_FOCUS
    assert await on_focus(make_update("психология"), context) == NATAL_CONFIRM
    assert await on_confirm(make_callback_update("natal_confirm:yes"), context) == -1

    birth_input = captured["birth_input"]
    assert birth_input.report_type == ReportType.DESTINY_MATRIX
    assert birth_input.time_precision == TimePrecision.UNKNOWN
    assert birth_input.birth_place == ""
    sent = context.bot.send_message.await_args.kwargs
    assert "Матрица судьбы готова" in sent["text"]


def test_cancel_clears_natal_keys_from_user_data():
    data = {"natal_birth_input": object(), "natal_mode": "table", "other": 1}

    clear_natal_user_data(data)

    assert data == {"other": 1}


@pytest.mark.asyncio
async def test_unknown_time_skips_time_value_prompt():
    update = make_update("неизвестно")
    context = make_context()

    state = await on_time_precision(update, context)

    assert state == NATAL_COUNTRY
    assert context.user_data["natal_time_precision"] == TimePrecision.UNKNOWN


@pytest.mark.asyncio
async def test_invalid_time_precision_does_not_default_to_range():
    update = make_update("утром")
    context = make_context()

    state = await on_time_precision(update, context)

    assert state == "NATAL_TIME_PRECISION"
    assert "Время рождения известно?" in update.message.replies[0][0]
    keyboard = update.message.replies[0][1]["reply_markup"].inline_keyboard
    assert any(button.callback_data == "natal_time_precision:range" for row in keyboard for button in row)
    assert "natal_time_precision" not in context.user_data


@pytest.mark.asyncio
async def test_step_flow_normalizes_birth_input_date_and_focus():
    update = make_update("отношения")
    context = make_context()
    context.user_data.update(
        {
            "natal_date": "14.02.1995",
            "natal_time_precision": TimePrecision.UNKNOWN,
            "natal_country_code": "UA",
            "natal_country": "Ukraine (UA)",
            "natal_place": "Kyiv, Ukraine",
        }
    )

    state = await on_focus(update, context)

    assert state == NATAL_CONFIRM
    assert context.user_data["natal_birth_input"].birth_date == "1995-02-14"
    assert context.user_data["natal_birth_input"].focus == "relationships"


@pytest.mark.asyncio
async def test_step_flow_rejects_overnight_time_range_before_confirmation():
    update = make_update("общий")
    context = make_context()
    context.user_data.update(
        {
            "natal_date": "14.02.1995",
            "natal_time_precision": TimePrecision.RANGE,
            "natal_time_value": "23:30-01:30",
            "natal_country_code": "UA",
            "natal_country": "Ukraine (UA)",
            "natal_place": "Kyiv, Ukraine",
        }
    )

    state = await on_focus(update, context)

    assert state == NATAL_TIME_VALUE
    assert "Диапазон времени" in update.message.replies[0][0]
    assert "natal_birth_input" not in context.user_data


@pytest.mark.asyncio
async def test_step_flow_rejects_incomplete_time_range_before_confirmation():
    update = make_update("общий")
    context = make_context()
    context.user_data.update(
        {
            "natal_date": "14.02.1995",
            "natal_time_precision": TimePrecision.RANGE,
            "natal_time_value": "около 06:00",
            "natal_country_code": "UA",
            "natal_country": "Ukraine (UA)",
            "natal_place": "Kyiv, Ukraine",
        }
    )

    state = await on_focus(update, context)

    assert state == NATAL_TIME_VALUE
    assert "Диапазон времени" in update.message.replies[0][0]
    assert "natal_birth_input" not in context.user_data


@pytest.mark.asyncio
async def test_step_flow_rejects_approximate_time_without_value_before_confirmation():
    update = make_update("общий")
    context = make_context()
    context.user_data.update(
        {
            "natal_date": "14.02.1995",
            "natal_time_precision": TimePrecision.APPROXIMATE,
            "natal_time_value": "примерно утром",
            "natal_country_code": "UA",
            "natal_country": "Ukraine (UA)",
            "natal_place": "Kyiv, Ukraine",
        }
    )

    state = await on_focus(update, context)

    assert state == NATAL_TIME_VALUE
    assert "примерное время" in update.message.replies[0][0]
    assert "natal_birth_input" not in context.user_data


def test_conversation_handler_accepts_text_intent_entrypoint():
    handler = build_natal_chart_handler()

    assert len(handler.entry_points) >= 2


def test_conversation_handler_accepts_natal_command_aliases():
    handler = build_natal_chart_handler()
    command_sets = [set(getattr(entry, "commands", set()) or set()) for entry in handler.entry_points]

    assert any({"natal"}.issubset(commands) for commands in command_sets)
    assert len(handler.entry_points) >= 3


def test_conversation_handler_routes_start_natal_callback_to_natal_command():
    user = User(id=123, first_name="User", is_bot=False)
    chat = Chat(id=456, type="private")
    message = Message(
        message_id=10,
        date=datetime.now(UTC),
        chat=chat,
        from_user=user,
        text="Open natal",
    )
    update = Update(
        update_id=20,
        callback_query=CallbackQuery(
            id="start-natal-query",
            from_user=user,
            chat_instance="chat-instance",
            data="start_natal",
            message=message,
        ),
    )

    handler = build_natal_chart_handler()
    matched = handler.check_update(update)

    assert matched is not None
    _, key, entry_point, _ = matched
    assert key == (chat.id, user.id)
    assert isinstance(entry_point, CallbackQueryHandler)
    assert entry_point.callback is natal_command


@pytest.mark.asyncio
async def test_step_flow_embeds_selected_country_code_in_birth_input():
    from app.natal.city_catalog import search_cities

    city = search_cities("Оде", limit=1, country_code="UA")[0]
    update = make_update("отношения")
    context = make_context()
    context.user_data.update(
        {
            "natal_date": "14.02.1995",
            "natal_time_precision": TimePrecision.UNKNOWN,
            "natal_country_code": "UA",
            "natal_place": city.display_name,
            "natal_place_data": {
                "geoname_id": city.geoname_id,
                "display_name": city.display_name,
                "latitude": city.latitude,
                "longitude": city.longitude,
                "timezone": city.timezone,
            },
        }
    )

    state = await on_focus(update, context)

    assert state == NATAL_CONFIRM
    birth_input = context.user_data["natal_birth_input"]
    assert birth_input.birth_place_country_code == "UA"
    assert birth_input.birth_place_timezone == "Europe/Kyiv"


@pytest.mark.asyncio
async def test_country_prefix_returns_country_suggestions():
    update = make_update("У")
    context = make_context()

    state = await on_country(update, context)

    assert state == NATAL_COUNTRY
    reply_text, kwargs = update.message.replies[0]
    assert "Выберите страну" in reply_text
    keyboard = kwargs["reply_markup"].inline_keyboard
    assert any("Ukraine" in button.text or "UA" in button.text for row in keyboard for button in row)


@pytest.mark.asyncio
async def test_country_selection_stores_country_and_asks_city():
    update = make_callback_update("natal_country:UA")
    context = make_context()

    state = await on_country_selected(update, context)

    assert state == NATAL_PLACE
    assert context.user_data["natal_country_code"] == "UA"
    update.callback_query.edit_message_text.assert_awaited()
    text = update.callback_query.edit_message_text.await_args.args[0]
    assert "Город рождения" in text


@pytest.mark.asyncio
async def test_place_prefix_returns_city_suggestions_filtered_by_country():
    update = make_update("Оде")
    context = make_context()
    context.user_data["natal_country_code"] = "UA"

    state = await on_place(update, context)

    assert state == NATAL_PLACE
    reply_text, kwargs = update.message.replies[0]
    assert "Выберите город" in reply_text
    keyboard = kwargs["reply_markup"].inline_keyboard
    assert any("Odesa" in button.text or "Odessa" in button.text for row in keyboard for button in row)
    assert any("Нет в списке" in button.text for row in keyboard for button in row)


@pytest.mark.asyncio
async def test_place_prefix_requires_selected_country():
    update = make_update("Оде")
    context = make_context()

    state = await on_place(update, context)

    assert state == NATAL_COUNTRY
    assert "Сначала выберите страну" in update.message.replies[0][0]


@pytest.mark.asyncio
async def test_place_selection_stores_city_coordinates_and_asks_focus():
    from app.natal.city_catalog import search_cities

    city = search_cities("Оде", limit=1)[0]
    update = make_callback_update(f"natal_place:{city.geoname_id}")
    context = make_context()
    context.user_data["natal_country_code"] = "UA"

    state = await on_place_selected(update, context)

    assert state == NATAL_FOCUS
    assert context.user_data["natal_place"] == city.display_name
    assert context.user_data["natal_place_data"]["timezone"] == "Europe/Kyiv"
    update.callback_query.edit_message_text.assert_awaited()


@pytest.mark.asyncio
async def test_place_selection_requires_selected_country():
    from app.natal.city_catalog import search_cities

    city = search_cities("Оде", limit=1, country_code="UA")[0]
    update = make_callback_update(f"natal_place:{city.geoname_id}")
    context = make_context()

    state = await on_place_selected(update, context)

    assert state == NATAL_COUNTRY
    assert "Сначала выберите страну" in update.callback_query.edit_message_text.await_args.args[0]
    assert "natal_place_data" not in context.user_data


@pytest.mark.asyncio
async def test_place_selection_rejects_city_outside_selected_country():
    from app.natal.city_catalog import search_cities

    city = search_cities("Ottawa", limit=1, country_code="CA")[0]
    update = make_callback_update(f"natal_place:{city.geoname_id}")
    context = make_context()
    context.user_data["natal_country_code"] = "UA"

    state = await on_place_selected(update, context)

    assert state == NATAL_PLACE
    assert "natal_place_data" not in context.user_data
    update.callback_query.edit_message_text.assert_awaited()
    text = update.callback_query.edit_message_text.await_args.args[0]
    assert "выбранной стране" in text


@pytest.mark.asyncio
async def test_missing_place_callback_asks_for_nearest_large_city():
    update = make_callback_update("natal_place_missing")
    context = make_context()

    state = await on_place_missing(update, context)

    assert state == NATAL_PLACE
    update.callback_query.edit_message_text.assert_awaited()
    text = update.callback_query.edit_message_text.await_args.args[0]
    assert "ближайший крупный город" in text
