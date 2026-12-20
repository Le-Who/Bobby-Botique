from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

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
from app.web import quart_app
from tests.factories import make_valid_init_data

_BOT_TOKEN = "1234567890:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"


def _auth_headers(user_id: int = 777) -> dict[str, str]:
    init_data = make_valid_init_data(_BOT_TOKEN, user_id=user_id)
    return {"Authorization": f"tma {init_data}"}


def _fake_report(url: str) -> NatalReport:
    return NatalReport(
        report_id=url.rsplit("/", 1)[-1],
        user_id=777,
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


@pytest.fixture(autouse=True)
def natal_miniapp_settings(monkeypatch):
    from tests.natal_privacy_fakes import install_natal_privacy_database

    install_natal_privacy_database(monkeypatch)
    settings = SimpleNamespace(
        TELEGRAM_BOT_TOKEN=_BOT_TOKEN,
        WEBAPP_BASE_URL="https://bot.example.com",
        NATAL_REPORTS_ENABLED=True,
    )
    monkeypatch.setattr("app.web_miniapp.settings", settings, raising=False)
    monkeypatch.setattr("app.config.settings", settings, raising=False)
    monkeypatch.setattr("app.repos.users.is_authorized", AsyncMock(return_value=True))
    monkeypatch.setenv("WEBHOOK_URL", "https://bot.example.com")
    quart_app.config["TESTING"] = True
    return settings


@pytest.mark.asyncio
async def test_disabled_natal_miniapp_never_collects_or_schedules_input(monkeypatch, natal_miniapp_settings):
    natal_miniapp_settings.NATAL_REPORTS_ENABLED = False
    monkeypatch.setattr("app.web_miniapp.get_bot", lambda: pytest.fail("disabled report reached the bot"))
    client = quart_app.test_client()
    response = await client.get("/webapp/natal-form")
    assert response.status_code == 503
    assert "<form" not in await response.get_data(as_text=True)
    for action in ("places", "submit"):
        response = await client.post(f"/webapp/api/natal/{action}", headers=_auth_headers(), json={})
        assert response.status_code == 503
        assert (await response.get_json())["error"] == "natal_disabled"


@pytest.mark.asyncio
async def test_place_search_requires_bot_access_and_returns_disambiguated_local_choices(monkeypatch):
    client = quart_app.test_client()
    path = "/webapp/api/natal/places"
    query = {"query": "Reading", "country_code": "US"}
    assert (await client.post(path, json=query)).status_code == 401
    countries = await client.post(path, headers=_auth_headers(), json={"query": "США"})
    assert (await countries.get_json())["items"][0]["id"] == "US"
    response = await client.post(path, headers=_auth_headers(), json=query)
    assert response.status_code == 200
    items = (await response.get_json())["items"]
    assert 2 <= len(items) <= 8
    assert all(set(item) == {"id", "label"} for item in items)
    assert len({item["id"] for item in items}) == len(items)
    for region in ("Massachusetts", "Pennsylvania"):
        assert any(region in item["label"] for item in items)
    assert "no-store" in response.headers["Cache-Control"]
    for invalid in ([], {"query": "a" * 140}, {"query": "Reading", "country_code": "USA"}):
        assert (await client.post(path, headers=_auth_headers(), json=invalid)).status_code == 400
    monkeypatch.setattr("app.repos.users.is_authorized", AsyncMock(return_value=False))
    assert (await client.post(path, headers=_auth_headers(), json=query)).status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize(("day", "clock"), [("2024-03-10", "02:30"), ("2024-11-03", "01:30")], ids=["gap", "fold"])
async def test_submit_rejects_clock_changes_before_accepting_the_form(monkeypatch, day, clock):
    monkeypatch.setattr("app.web_miniapp.get_bot", lambda: object())

    def reject_queue(coro):
        coro.close()
        pytest.fail("invalid time was queued")

    monkeypatch.setattr("app.web_miniapp.submit_task", reject_queue)
    response = await quart_app.test_client().post(
        "/webapp/api/natal/submit",
        headers=_auth_headers(),
        json={
            "birth_date": day,
            "time_precision": "exact",
            "birth_time": clock,
            "country_code": "US",
            "city_geoname_id": "5128581",
        },
    )
    assert response.status_code == 400
    result = await response.get_json()
    assert result["error"] == "invalid_birth_input" and "время" in result["detail"]
    assert day not in result["detail"]


@pytest.mark.asyncio
async def test_natal_form_page_returns_miniapp_shell():
    client = quart_app.test_client()

    response = await client.get("/webapp/natal-form")

    assert response.status_code == 200
    body = await response.get_data(as_text=True)
    assert "telegram-web-app.js" in body
    assert 'id="natal-form"' in body
    assert 'data-api="/webapp/api/natal/submit"' in body
    assert "Дата рождения" in body
    assert 'data-group="report_type"' in body
    assert "Натальная карта и матрица" in body
    assert 'data-places="/webapp/api/natal/places"' in body
    assert 'data-value="destiny_matrix"' in body and "Матрица судьбы" in body
    assert 'data-value="combined"' in body and "Два разбора в одном отчёте" in body
    assert 'data-value="natal"' in body
    assert 'id="country-results"' in body and 'id="city-results"' in body
    assert 'id="focus-chips"' in body and body.index('id="focus-chips"') > body.index('id="review-slide"')
    assert 'id="report-type-panel"' in body
    assert 'id="cancel-button"' in body
    assert 'data-rail-step="report" aria-current="step"' in body
    assert "Шаг 1 из 5" in body
    assert "Ваш разбор" in body
    assert 'id="progress-text" aria-live="polite"' in body
    assert "Что хотите узнать?" in body
    assert "Готовим ваш разбор" in body
    assert "Можете закрыть окно." in body
    assert "Пришлём результат в чат с ботом." in body
    assert '<link rel="stylesheet" href="/static/css/natal-form.css">' in body
    assert '<script src="/static/js/natal-form.js" defer></script>' in body
    assert 'class="form-slide"' in body
    assert 'data-slide="date"' in body
    assert 'data-slide="time"' in body
    assert 'data-slide="place"' in body
    assert 'data-slide="report"' in body
    assert 'data-slide="review"' in body
    assert 'id="next-button"' in body
    assert ">Далее<" in body
    assert "Создать разбор" in body
    assert 'class="step-card"' in body
    assert 'class="sticky-summary"' in body
    assert 'data-step="date"' in body
    assert 'data-step="place"' in body
    assert 'data-step="review"' in body
    assert "Дата рождения" in body
    assert "Место рождения" in body
    assert "Нажмите на строку" in body
    assert body.index("Дата рождения") < body.index("Страна рождения")
    assert body.index("Формат разбора") < body.index("Дата рождения")
    assert body.index("Что хотите узнать?") < body.index("Формат разбора")
    assert body.index("Формат разбора") < body.index('data-group="report_type"')
    assert 'id="done-box" role="status"' in body


@pytest.mark.asyncio
async def test_natal_form_uses_slide_order_without_single_long_questionnaire():
    client = quart_app.test_client()

    response = await client.get("/webapp/natal-form")

    assert response.status_code == 200
    body = await response.get_data(as_text=True)
    slide_order = [
        'data-slide="report"',
        'data-slide="date"',
        'data-slide="time"',
        'data-slide="place"',
        'data-slide="review"',
    ]
    assert [body.index(marker) for marker in slide_order] == sorted(body.index(marker) for marker in slide_order)
    assert body.count('class="form-slide"') == 5
    assert "Проверьте данные" in body
    assert 'id="submit-button" type="submit" hidden' in body
    assert 'id="next-button" type="button" disabled' in body


@pytest.mark.asyncio
async def test_natal_form_loads_shared_theme_and_labels_precision_choices():
    response = await quart_app.test_client().get("/webapp/natal-form")

    assert response.status_code == 200
    body = await response.get_data(as_text=True)
    assert '<link rel="stylesheet" href="/static/css/natal-theme.css">' in body
    assert '<script src="/static/js/natal-theme.js"></script>' in body
    assert body.index("natal-theme.js") < body.index("natal-form.css")
    assert 'id="step-rail"' in body
    for step in ("report", "date", "time", "place", "review"):
        assert f'data-rail-step="{step}"' in body
    for precision, label in (
        ("exact", "Точное"),
        ("approximate", "Примерное"),
        ("range", "Диапазон"),
        ("unknown", "Не знаю"),
    ):
        assert f'data-value="{precision}" data-label="{label}"' in body
    assert 'aria-labelledby="time-precision-label"' in body
    assert "--tg-theme-bg-color" not in body


@pytest.mark.asyncio
async def test_natal_form_keeps_questionnaire_lightweight():
    client = quart_app.test_client()

    response = await client.get("/webapp/natal-form")

    assert response.status_code == 200
    body = await response.get_data(as_text=True)
    assert "Что будет в отчёте" not in body
    assert "Расчёт строится локально" not in body
    assert "Для карты понадобится место рождения" in body
    assert "Для матрицы достаточно даты" in body
    assert body.index("Формат разбора") < body.index("Дата рождения")


@pytest.mark.asyncio
async def test_natal_form_uses_explicit_birth_date_selects_to_avoid_native_today_autofill():
    client = quart_app.test_client()

    response = await client.get("/webapp/natal-form")

    assert response.status_code == 200
    body = await response.get_data(as_text=True)
    assert 'id="birth-date"' not in body
    assert 'type="date"' not in body
    assert 'id="birth-day"' in body
    assert 'id="birth-month"' in body
    assert 'id="birth-year"' in body
    assert "День" in body
    assert "Месяц" in body
    assert "Год" in body
    assert 'aria-describedby="birth-date-hint birth-date-error" required' in body
    assert 'id="birth-date-error" role="status"' in body


@pytest.mark.asyncio
async def test_natal_submit_requires_webapp_auth():
    client = quart_app.test_client()

    response = await client.post("/webapp/api/natal/submit", json={})

    assert response.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("birth_date", "detail"),
    [
        ("2999-01-01", "Дата рождения не может быть в будущем."),
        ("1899-12-31", "Укажите дату рождения не раньше 1900 года."),
        ("20030630", "Дата рождения должна быть в формате YYYY-MM-DD."),
        ("2003-W27-1", "Дата рождения должна быть в формате YYYY-MM-DD."),
    ],
)
async def test_natal_submit_rejects_birth_dates_outside_supported_range(monkeypatch, birth_date, detail):
    monkeypatch.setattr("app.web_miniapp.get_bot", lambda: SimpleNamespace())
    monkeypatch.setattr("app.web_miniapp.submit_task", lambda task: task.close())

    response = await quart_app.test_client().post(
        "/webapp/api/natal/submit",
        headers=_auth_headers(),
        json={"birth_date": birth_date, "report_type": "destiny_matrix", "focus": "general"},
    )

    assert response.status_code == 400
    assert await response.get_json() == {"error": "invalid_birth_input", "detail": detail}


def test_natal_payload_accepts_first_supported_birth_date():
    from app.web_miniapp import _birth_input_from_natal_payload

    birth_input = _birth_input_from_natal_payload({"birth_date": "1900-01-01", "report_type": "destiny_matrix"})

    assert birth_input.birth_date == "1900-01-01"
    assert birth_input.report_type == ReportType.DESTINY_MATRIX


@pytest.mark.asyncio
async def test_natal_submit_configuration_error_hides_environment_names(monkeypatch):
    monkeypatch.setattr("app.web_miniapp.get_bot", lambda: SimpleNamespace())
    monkeypatch.setattr("app.web_miniapp._public_webapp_base_url", lambda: "")

    client = quart_app.test_client()
    response = await client.post(
        "/webapp/api/natal/submit",
        headers=_auth_headers(user_id=777),
        json={"birth_date": "1997-11-09", "report_type": "destiny_matrix"},
    )

    assert response.status_code == 500
    payload = await response.get_json()
    assert "WEBAPP_BASE_URL" not in payload.get("detail", "")
    assert "WEBHOOK_URL" not in payload.get("detail", "")
    assert "попробуйте позже" in payload["detail"].lower()


@pytest.mark.asyncio
async def test_natal_submit_accepts_form_before_report_is_ready(monkeypatch):
    sent = {}
    scheduled = {}

    async def fake_create_natal_report(
        *, birth_input, user_id, chat_id, webhook_url, access_guard=None, expected_epoch=None
    ):
        assert isinstance(birth_input, BirthInput)
        sent["birth_input"] = birth_input
        sent["user_id"] = user_id
        sent["chat_id"] = chat_id
        sent["webhook_url"] = webhook_url
        return _fake_report(f"{webhook_url}/reports/natal/webapp-report-id")

    def fake_submit_task(coro):
        scheduled["coro"] = coro
        return SimpleNamespace(done=lambda: False)

    bot = SimpleNamespace(send_photo=AsyncMock(), send_message=AsyncMock())

    monkeypatch.setattr("app.web_miniapp.create_natal_report", fake_create_natal_report)
    monkeypatch.setattr("app.web_miniapp.submit_task", fake_submit_task, raising=False)
    monkeypatch.setattr("app.web_miniapp.get_bot", lambda: bot)
    monkeypatch.setattr("app.web_miniapp.get_natal_cover_photo", AsyncMock(return_value=None))

    client = quart_app.test_client()
    response = await client.post(
        "/webapp/api/natal/submit",
        headers=_auth_headers(user_id=777),
        json={
            "birth_date": "1997-11-09",
            "time_precision": "exact",
            "birth_time": "03:00",
            "country_code": "UA",
            "city_geoname_id": "698740",
            "focus": "psychology",
        },
    )

    assert response.status_code == 200
    payload = await response.get_json()
    assert payload["ok"] is True
    assert payload["status"] == "accepted"
    assert "hosted_url" not in payload
    assert "coro" in scheduled
    bot.send_message.assert_not_awaited()

    await scheduled["coro"]

    assert sent["user_id"] == 777
    assert sent["chat_id"] == 777
    assert sent["webhook_url"] == "https://bot.example.com"
    assert sent["birth_input"].birth_place_country_code == "UA"
    assert sent["birth_input"].birth_place_geoname_id == "698740"
    assert sent["birth_input"].birth_place_timezone == "Europe/Kyiv"
    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.kwargs["chat_id"] == 777
    assert "Натальная карта готова" in bot.send_message.await_args.kwargs["text"]


@pytest.mark.asyncio
async def test_natal_submit_uses_same_canonical_record_for_search_and_selected_city_id(monkeypatch, tmp_path):
    from app.natal import city_catalog

    shared = {
        "name": "TestNacreVela",
        "country_code": "UA",
        "population": 100,
        "longitude": 30,
        "timezone": "Europe/Kyiv",
    }
    overrides = [
        {**shared, "geoname_id": "698740", "latitude": 1, "name": "TestEarlierVela"},
        {**shared, "geoname_id": "698740", "latitude": 49},
        {**shared, "geoname_id": "test-second", "latitude": 49},
    ]
    path = tmp_path / "city-overrides.json"
    path.write_text(json.dumps({"cities": overrides}), encoding="utf-8")
    monkeypatch.setenv("NATAL_CITY_OVERRIDES_PATH", str(path))
    city_catalog._catalog.cache_clear()
    captured = AsyncMock()
    queued = []
    monkeypatch.setattr("app.web_miniapp._build_and_send_natal_report", captured)
    monkeypatch.setattr("app.web_miniapp.submit_task", queued.append)
    monkeypatch.setattr("app.web_miniapp.get_bot", lambda: SimpleNamespace())
    try:
        matches = city_catalog.search_cities("TestNacreVela", country_code="UA")
        assert [match.geoname_id for match in matches] == ["698740", "test-second"]
        assert not city_catalog.search_cities("TestEarlierVela", country_code="UA")
        for choice, expected in [
            ({"city_geoname_id": matches[0].geoname_id}, "698740"),
            ({"city_geoname_id": matches[1].geoname_id}, "test-second"),
            ({"birth_place": "TestNacreVela"}, "698740"),
        ]:
            response = await quart_app.test_client().post(
                "/webapp/api/natal/submit",
                headers=_auth_headers(),
                json={"birth_date": "2001-02-14", "time_precision": "unknown", "country_code": "UA", **choice},
            )
            assert response.status_code == 200
            assert (await response.get_json())["status"] == "accepted"
            await queued.pop()
            birth = captured.await_args_list[-1].args[2]
            assert birth.birth_place_geoname_id == expected
            assert birth.birth_place.startswith("TestNacreVela,")
            assert (birth.birth_place_latitude, birth.birth_place_longitude, birth.birth_place_timezone) == (
                49,
                30,
                "Europe/Kyiv",
            )
    finally:
        city_catalog._catalog.cache_clear()


@pytest.mark.asyncio
async def test_natal_submit_matrix_only_requires_only_birth_date(monkeypatch):
    sent = {}
    scheduled = {}

    async def fake_create_natal_report(
        *, birth_input, user_id, chat_id, webhook_url, access_guard=None, expected_epoch=None
    ):
        sent["birth_input"] = birth_input
        sent["user_id"] = user_id
        sent["chat_id"] = chat_id
        return _fake_report(f"{webhook_url}/reports/natal/matrix-report-id")

    def fake_submit_task(coro):
        scheduled["coro"] = coro
        return SimpleNamespace(done=lambda: False)

    bot = SimpleNamespace(send_photo=AsyncMock(), send_message=AsyncMock())

    monkeypatch.setattr("app.web_miniapp.create_natal_report", fake_create_natal_report)
    monkeypatch.setattr("app.web_miniapp.submit_task", fake_submit_task, raising=False)
    monkeypatch.setattr("app.web_miniapp.get_bot", lambda: bot)
    monkeypatch.setattr("app.web_miniapp.get_natal_cover_photo", AsyncMock(return_value=None))

    client = quart_app.test_client()
    response = await client.post(
        "/webapp/api/natal/submit",
        headers=_auth_headers(user_id=777),
        json={
            "birth_date": "1997-11-09",
            "report_type": "destiny_matrix",
            "focus": "psychology",
        },
    )

    assert response.status_code == 200
    payload = await response.get_json()
    assert payload["ok"] is True
    assert "coro" in scheduled

    await scheduled["coro"]

    assert sent["birth_input"].report_type == ReportType.DESTINY_MATRIX
    assert sent["birth_input"].birth_date == "1997-11-09"
    assert sent["birth_input"].birth_place == ""
    assert bot.send_message.await_args.kwargs["chat_id"] == 777
    assert "Матрица судьбы готова" in bot.send_message.await_args.kwargs["text"]
