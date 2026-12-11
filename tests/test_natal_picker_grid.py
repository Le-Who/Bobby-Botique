from app.handlers import natal_chart as natal
from app.natal.models import TimePrecision


def test_leap_year_and_century_page_keys_stay_attached_to_visible_day_and_year():
    state = {"natal_date_picker_view": "day", "natal_date_year": 2000, "natal_date_month": 2, "natal_date_day": 29}
    rows = natal._date_picker_keyboard(state).inline_keyboard
    assert [len(row) for row in rows] == [3, 7, 7, 7, 7, 1, 1]
    assert (rows[-2][0].text, rows[-2][0].callback_data) == ("[29]", "natal_date:day:29")
    assert (rows[-1][0].text, rows[-1][0].callback_data) == ("Далее: 29.02.2000 (29 февраля 2000)", "natal_date:done")

    state["natal_date_year"] = 1900
    rows = natal._date_picker_keyboard(state).inline_keyboard
    assert all(button.callback_data != "natal_date:day:29" for row in rows for button in row)
    assert rows[-1][0].callback_data == "natal_date:noop"

    state.update(natal_date_picker_view="year", natal_date_year_page=1900)
    rows = natal._date_picker_keyboard(state).inline_keyboard
    assert (rows[1][0].text, rows[1][0].callback_data) == ("[1900]", "natal_date:year:1900")
    assert [(b.text, b.callback_data) for b in rows[-2]] == [("1920-1939 >", "natal_date:year_page:1920")]


def test_minute_page_shows_range_target_and_raw_matching_button_values():
    state = {
        "natal_time_precision": TimePrecision.RANGE,
        "natal_time_picker_view": "minute",
        "natal_time_minute_page": 30,
        "natal_time_range_target": "end",
        "natal_time_range_start_hour": 13,
        "natal_time_range_start_minute": 9,
        "natal_time_range_end_hour": 13,
        "natal_time_range_end_minute": 30,
    }
    rows = natal._time_picker_keyboard(state).inline_keyboard
    assert [(b.text, b.callback_data) for b in rows[0]] == [
        ("С: 13:09", "natal_time:target:start"),
        (">До: 13:30", "natal_time:target:end"),
    ]
    assert [len(row) for row in rows[2:-2]] == [6] * 5
    assert (rows[2][0].text, rows[2][0].callback_data) == ("[30]", "natal_time:minute:30")
    assert (rows[-2][0].text, rows[-2][0].callback_data) == ("00-29", "natal_time:minute_page:0")
    assert (rows[-1][0].text, rows[-1][0].callback_data) == ("Далее: 13:09-13:30", "natal_time:done")
