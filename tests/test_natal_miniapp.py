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
    options = json.loads(body.split("const OPTIONS = ", 1)[1].split(";", 1)[0])
    report_types = {item["id"]: item for item in options["report_types"]}
    assert report_types["destiny_matrix"]["label"] == "Матрица судьбы"
    assert report_types["combined"]["badge"] == "Рекомендуем"
    assert report_types["combined"]["summary"] == "Два разбора в одном отчёте"
    assert 'id="report-type-panel"' in body
    assert 'id="cancel-button"' in body
    assert 'id="progress-meter"' in body
    assert 'id="progress-text"' in body
    assert "Шаг 1 из 5" in body
    assert "Ваш разбор" in body
    assert "Осталось заполнить" in body
    assert "Что хотите узнать?" in body
    assert "Готовим ваш разбор" in body
    assert "Можете закрыть окно." in body
    assert "Пришлём результат в чат с ботом." in body
    assert ".layout[hidden]" in body
    assert "scrollIntoView" in body
    assert "advanceToNextItem" in body
    assert 'class="slide-track"' in body
    assert 'class="form-slide"' in body
    assert 'data-slide="date"' in body
    assert 'data-slide="time"' in body
    assert 'data-slide="place"' in body
    assert 'data-slide="report"' in body
    assert 'data-slide="review"' in body
    assert 'id="next-button"' in body
    assert ">Далее<" in body
    assert "function goToSlide" in body
    assert "currentSlideIndex" in body
    assert "translateX(calc(var(--slide-index) * -100%))" in body
    assert "nextButton.disabled = !isCurrentSlideComplete()" in body
    assert "Создать разбор" in body
    assert 'class="step-card"' in body
    assert 'class="sticky-summary"' in body
    assert 'data-step="date"' in body
    assert 'data-step="place"' in body
    assert 'data-step="review"' in body
    assert "Дата рождения" in body
    assert "Место рождения" in body
    assert "Проверьте дату, время и место рождения" in body
    assert "Начните с типа разбора" in body
    assert body.index("Дата рождения") < body.index("Страна рождения")
    assert body.index("Формат разбора") < body.index("Дата рождения")
    assert body.index("Что хотите узнать?") < body.index("Формат разбора")
    assert body.index("Формат разбора") < body.index('data-group="report_type"')
    assert body.index("const response = await fetch") < body.index("showAcceptedState();")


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
    assert "submitButton.hidden = currentSlide.id !== 'review-slide'" in body
    assert "nextButton.hidden = currentSlide.id === 'review-slide'" in body


@pytest.mark.asyncio
async def test_natal_form_loads_shared_theme_and_labels_precision_choices():
    response = await quart_app.test_client().get("/webapp/natal-form")

    assert response.status_code == 200
    body = await response.get_data(as_text=True)
    assert '<link rel="stylesheet" href="/static/css/natal-theme.css">' in body
    assert '<script src="/static/js/natal-theme.js"></script>' in body
    assert body.index("natal-theme.js") < body.index("<style>")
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
    assert "Выберите формат и дату рождения" in body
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
    assert "function buildBirthDate" in body
    assert "birth_date: buildBirthDate()" in body
    assert "advanceFromBirthDateIfComplete" in body
    assert "birthDateParts.forEach" in body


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
