import asyncio
from collections import deque
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.natal import llm, reading_stats, service
from app.natal.local_reading import complete_chart_reading
from app.natal.models import Aspect, BirthInput, ReportSection, ReportType, TimePrecision
from app.natal.report_builder import build_hosted_report_html, build_telegraph_markdown
from scripts.natal_compare import synthetic_chart
from tests.natal_privacy_fakes import install_natal_privacy_database
from tests.test_natal_llm import _readable_response
from tests.test_natal_service import patch_report_dependencies


@pytest.fixture(autouse=True)
def natal_privacy(monkeypatch):
    return install_natal_privacy_database(monkeypatch)


PAIRS = """**Солнце и Сатурн — трин.** Вы возвращаетесь к делу, когда первый азарт проходит.

**Луна и Сатурн — оппозиция.** Вы отвечаете «я в порядке» раньше, чем успели понять, так ли это.

**Уран и Луна – квадратура.** Вы скучаете по друзьям, но уже через час ищете тихий уголок."""


@pytest.mark.asyncio
async def test_synonyms_and_reversed_planets_keep_three_stories_and_canonical_links():
    chart = await synthetic_chart()
    chapter = ReportSection(id="section-aspects", title="Связи", body_markdown=PAIRS)
    result = complete_chart_reading(chart, [chapter])
    text = result[-1].body_markdown
    assert "я в порядке" in text and "тихий уголок" in text
    assert "**Луна и Уран — квадрат.**" in text
    assert "квадратура" not in text
    assert complete_chart_reading(chart, result) == result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad",
    [
        "**Луна и Сатурн — трин.** Ошибка в расчёте.",
        "**Луна и Сатурн — оппозиция.** Вам суждено потерять работу.",
        "**Луна и Сатурн — оппозиция.** Солнце в Тельце определяет выбор.",
    ],
)
async def test_invalid_aspect_is_isolated_and_counted(monkeypatch, bad):
    chart = await synthetic_chart()
    monkeypatch.setattr(reading_stats, "_RECENT", deque(maxlen=5))
    rows = PAIRS.split("\n\n")
    rows[1] = bad
    raw = _readable_response() + "\n## section-aspects | Связи\n" + "\n\n".join(rows + [rows[0]])
    submit = AsyncMock(return_value=(raw, 100))
    monkeypatch.setattr("app.providers.get_provider_router", lambda: SimpleNamespace(get_response=submit))
    result = await llm.generate_interpretation(chart, 1, 2)
    submit.assert_awaited_once()
    text = result[-1].body_markdown
    assert "тихий уголок" in text and text.count("первый азарт") == 1 and bad not in text
    assert "Венера и Нептун — секстиль." in text
    (stats,) = reading_stats.reading_statistics()
    assert stats["aspect_original"] == 2 and stats["aspect_local"] == 1 and stats["first_pass"] == 0
    assert stats["reasons"]["aspect_invalid"] == 1


@pytest.mark.asyncio
async def test_single_aspect_alias_and_lunar_caution():
    chart = await synthetic_chart()
    chart.aspects = [Aspect(point_a="sun", point_b="moon", aspect="trine", orb=1)]
    chart.input_quality.moon_uncertainty = True
    part = ReportSection(
        id="section-aspects",
        title="Связь",
        body_markdown="**Луна и Солнце - тригон** Вы ищете тихое место для разговора.",
    )
    result = complete_chart_reading(chart, [part])
    assert "тихое место" in result[-1].body_markdown and "времени рождения" in result[-1].body_markdown
    assert complete_chart_reading(chart, result) == result


def combined():
    return BirthInput(birth_date="2000-01-01", time_precision=TimePrecision.UNKNOWN, report_type=ReportType.COMBINED)


@pytest.mark.asyncio
async def test_combined_starts_both_branches_preserves_order_and_saves_once(monkeypatch):
    saved = []
    patch_report_dependencies(monkeypatch, saved_reports=saved)
    natal_started = asyncio.Event()
    matrix_started = asyncio.Event()

    async def natal(chart, **kwargs):
        natal_started.set()
        await matrix_started.wait()
        assert chart.destiny_matrix is None
        return [ReportSection(id="section-summary", title="Портрет", body_markdown="Первый текст.")]

    async def matrix(chart, **kwargs):
        matrix_started.set()
        await natal_started.wait()
        assert not chart.planets and chart.destiny_matrix is not None
        chart.matrix_model_requested = True
        return [ReportSection(id="section-destiny-portrait", title="Что я заметил", body_markdown="Второй текст.")]

    monkeypatch.setattr(service, "generate_interpretation", natal)
    monkeypatch.setattr(service, "generate_matrix_interpretation", matrix)
    async with asyncio.timeout(2):
        result = await service.create_natal_report(combined(), 1, 2, "https://bot.example.com")
    assert [s.id for s in result.sections] == ["section-summary", "section-destiny-portrait"]
    assert len(saved) == 1 and saved[0].chart.matrix_model_requested and saved[0].chart.destiny_matrix
    for view in (build_hosted_report_html(result), build_telegraph_markdown(result)):
        assert "Первый текст" in view and "Второй текст" in view


@pytest.mark.asyncio
async def test_combined_cancellation_joins_both_branches_before_saving(monkeypatch):
    saved = []
    patch_report_dependencies(monkeypatch, saved_reports=saved)
    entered = asyncio.Event()
    active = set()

    async def block(chart, **kwargs):
        branch = bool(chart.planets)
        active.add(branch)
        if len(active) == 2:
            entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            active.remove(branch)

    monkeypatch.setattr(service, "generate_interpretation", block)
    monkeypatch.setattr(service, "generate_matrix_interpretation", block)
    task = asyncio.create_task(service.create_natal_report(combined(), 1, 2, "https://bot.example.com"))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not active and not saved


@pytest.mark.asyncio
async def test_access_rechecked_after_both_readings_before_publication(monkeypatch):
    saved = []
    state = patch_report_dependencies(monkeypatch, saved_reports=saved, telegraph_enabled=True)
    allowed = True

    async def guard():
        return allowed

    async def matrix(*args, **kwargs):
        nonlocal allowed
        allowed = False
        return []

    monkeypatch.setattr(service, "generate_matrix_interpretation", matrix)
    with pytest.raises(service.NatalAccessRevoked):
        await service.create_natal_report(combined(), 1, 2, "https://bot.example.com", access_guard=guard)
    assert not saved and state["telegraph_calls"] == 0


@pytest.mark.asyncio
async def test_bad_portrait_cannot_overwrite_local_topics(monkeypatch):
    from app.natal.destiny_matrix import build_destiny_matrix_sections, calculate_destiny_matrix
    from app.process_policies import resolve_policy_value

    matrix = calculate_destiny_matrix(combined().birth_date)
    chart = service._empty_matrix_chart(matrix)
    local = build_destiny_matrix_sections(matrix)
    policy = resolve_policy_value("natal.matrix", {"models": ["openai-direct/gpt-6-luna"]}, ())
    monkeypatch.setattr(llm, "resolve_process", AsyncMock(return_value=policy))
    monkeypatch.setattr("app.providers.get_provider_router", lambda: object())
    copied = "## section-destiny-portrait | Портрет\n" + local[0].body_markdown
    unsafe = "## section-destiny-portrait | Портрет\nВам суждено проиграть важный спор."
    send = AsyncMock(side_effect=[(copied, 30), (unsafe, 10)])
    monkeypatch.setattr(llm, "execute_text_process", send)
    assert await llm.generate_matrix_interpretation(chart, 1, 2) == local
    assert send.await_count == 2
    last = reading_stats._RECENT[-1]
    assert last.reasons["repetition"] == 1 and last.reasons["repair_unsafe"] == 1
    assert last.local == 1 and last.original == last.repaired == 0


@pytest.mark.asyncio
async def test_calculation_supplies_exact_aspect_headers_only_for_full_reading():
    chart = await synthetic_chart()
    prompt = llm.build_interpretation_prompt(chart, "ru", "general")
    for pair in ("**Луна и Уран — квадрат.**", "**Солнце и Сатурн — трин.**", "**Венера и Нептун — секстиль.**"):
        assert pair in prompt
        assert pair not in llm.build_interpretation_prompt(chart, "ru", "brief")
    assert "внутреннее противоречие" in prompt and "50–90" in prompt and "без указания рода" in prompt


@pytest.mark.asyncio
async def test_combined_matrix_provider_failure_keeps_full_natal_and_local_matrix(monkeypatch):
    from app.natal.destiny_matrix import build_destiny_matrix_sections
    from app.process_policies import resolve_policy_value

    saved = []
    patch_report_dependencies(monkeypatch, saved_reports=saved)
    monkeypatch.setattr(service, "generate_interpretation", llm.generate_interpretation)

    async def choose(key, base):
        return resolve_policy_value(key, {"models": ["openai-direct/gpt-6-luna"]}, ())

    async def generate(process, *args, **kwargs):
        if process == "natal.matrix":
            raise TimeoutError()
        return _readable_response(), 22

    monkeypatch.setattr(llm, "resolve_process", choose)
    monkeypatch.setattr(llm, "execute_text_process", generate)
    monkeypatch.setattr("app.providers.get_provider_router", lambda: object())
    report = await service.create_natal_report(combined(), 1, 2, "https://bot.example.com")
    assert "За ужином" in report.sections[0].body_markdown
    assert report.sections[10:] == build_destiny_matrix_sections(report.chart.destiny_matrix)
    assert saved == [report]
