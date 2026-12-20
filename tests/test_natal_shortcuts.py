import json

from app.handlers.natal_chart import NATAL_PLACE, on_country_selected
from app.natal import city_catalog
from app.natal.city_catalog import CityCatalog, CityRecord
from app.web import quart_app
from tests.test_natal_handler import make_callback_update, make_context


async def click(country):
    update = make_callback_update(f"natal_country:{country}")
    state = await on_country_selected(update, make_context())
    assert state == NATAL_PLACE
    rows = update.callback_query.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
    return [(button.text, button.callback_data) for row in rows for button in row]


def make_catalog(ident):
    return CityCatalog([CityRecord(ident, "Киев", "UA", "", 50.4, 30.5, "Europe/Kyiv", 2)])


async def test_two_clients_reuse_fixed_places_without_caching_personal_search_or_old_catalog(monkeypatch):
    monkeypatch.setattr("app.web_miniapp.settings.NATAL_REPORTS_ENABLED", True)
    active = [make_catalog("city-A")]
    monkeypatch.setattr(city_catalog, "_catalog", lambda: active[0])
    original = CityCatalog.search
    calls = []

    def counted(self, query, *args, **kwargs):
        calls.append(query)
        return original(self, query, *args, **kwargs)

    monkeypatch.setattr(CityCatalog, "search", counted)
    assert (await click("DE")) == [("Введите другой город сообщением", "natal_input:city")]
    assert (await click("ua")) == [("Введите другой город сообщением", "natal_input:city")]
    assert not calls
    assert (await click("UA"))[0] == ("Киев", "natal_place:city-A")
    assert calls == ["Киев", "Львов", "Харьков"]
    response = await quart_app.test_client().get("/webapp/natal-form")
    text = await response.get_data(as_text=True)
    assert response.status_code == 200 and "city-A" in text
    assert len(calls) == 9
    assert (await click("RU")) == [("Введите другой город сообщением", "natal_input:city")]
    await quart_app.test_client().get("/webapp/natal-form")
    assert len(calls) == 9
    for _ in range(2):
        assert city_catalog.search_cities("not a fixed option", country_code="UA") == []
    assert calls.count("not a fixed option") == 2
    active[0] = make_catalog("city-B")
    assert (await click("UA"))[0] == ("Киев", "natal_place:city-B")
    refreshed = await quart_app.test_client().get("/webapp/natal-form")
    refreshed_text = await refreshed.get_data(as_text=True)
    assert "city-A" not in refreshed_text and "city-B" in refreshed_text


async def test_place_picker_and_rendered_page_agree_on_three_shipped_country_shortcuts(monkeypatch):
    monkeypatch.setattr("app.web_miniapp.settings.NATAL_REPORTS_ENABLED", True)
    from app.web_miniapp import _natal_form_options

    response = await quart_app.test_client().get("/webapp/natal-form")
    page = await response.get_data(as_text=True)
    options = _natal_form_options()
    assert list(options["cities"]) == ["UA", "RU", "BY"]
    assert options["countries"] == [
        {"code": "UA", "label": "Украина"},
        {"code": "RU", "label": "Россия"},
        {"code": "BY", "label": "Беларусь"},
    ]
    for country, options_for_country in options["cities"].items():
        buttons = await click(country)
        assert buttons[:-1] == [(place["label"], f"natal_place:{place['id']}") for place in options_for_country]
        assert len(options_for_country) == 3
        for place in options_for_country:
            assert place["id"] in page
            assert place["label"] in page or json.dumps(place["label"])[1:-1] in page
