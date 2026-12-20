"""What survives the author, editor and local fallback paths."""

from collections import deque
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.natal import llm, reading_stats, service
from app.natal.destiny_matrix import build_destiny_matrix_sections, calculate_destiny_matrix
from app.natal.models import ChartData, InputQuality, NatalReport, PlanetPosition, TimePrecision
from app.natal.reading_editor import parse_sections
from app.natal.report_builder import build_hosted_report_html
from app.process_policies import baseline_models, resolve_policy_value
from tests.test_natal_llm import _readable_response


@pytest.fixture
def chart(monkeypatch):
    monkeypatch.setattr(reading_stats, "_RECENT", deque(maxlen=500))
    return ChartData(
        input_quality=InputQuality(
            time_precision=TimePrecision.UNKNOWN, houses_available=False, angles_available=False
        ),
        planets=[
            PlanetPosition(key=k, label=name, longitude=44, sign="Телец", degree_in_sign=14)
            for k, name in zip(
                ("sun", "moon", "venus", "mercury", "mars"),
                ("Солнце", "Луна", "Венера", "Меркурий", "Марс"),
                strict=True,
            )
        ],
        aspects=[],
    )


def author(monkeypatch, *responses):
    submit = AsyncMock(side_effect=responses)
    monkeypatch.setattr("app.providers.get_provider_router", lambda: SimpleNamespace(get_response=submit))
    monkeypatch.setattr(
        llm, "resolve_process", AsyncMock(return_value=resolve_policy_value("natal", None, ("gemini-test",)))
    )
    return submit


@pytest.mark.asyncio
async def test_editor_only_gets_bad_chapters_and_cannot_replace_others(chart, monkeypatch):
    original = _readable_response("Солнце: Дева. Вам проще заранее распределить задачи.").split("## section-growth")[0]
    submit = author(
        monkeypatch,
        (original, 80),
        (
            "## section-summary | Нежелательная замена\nТеперь текст другой, забыли всё про ужин.\n\n"
            "### section-identity | Свой порядок\nВам легче начать с малого.\n\nВы уже достали блокнот и пишете план.\n\n"
            "## section-growth | Учёба\nВам суждено оставаться в одиночестве.",
            35,
        ),
    )
    sections = {s.id: s for s in await llm.generate_interpretation(chart, 1, 2)}
    assert submit.await_count == 2
    prompt = submit.await_args.kwargs["history"][0]["parts"][0]
    assert "section-identity" in prompt and "section-growth" in prompt
    assert "За ужином" not in prompt and "section-summary" not in prompt
    assert "За ужином" in sections["section-summary"].body_markdown
    assert sections["section-identity"].body_markdown.startswith("**Вам легче начать с малого.**")
    assert sections["section-growth"] == next(s for s in llm.build_local_sections(chart) if s.id == "section-growth")
    (row,) = reading_stats.reading_statistics()
    assert (row["original"], row["requested"], row["repaired"], row["local"], row["repair_tokens"]) == (8, 2, 1, 1, 35)
    assert row["reasons"] == {"contradiction": 1, "missing": 1, "repair_unsafe": 1}
    assert "Дева" not in str(row)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "problem",
    [
        "У вас депрессия, начните лечение.",
        "Асцендент в Деве важен для вашей работы.",
        "У вас 3-й дом в Деве.",
        "Коротко.",
    ],
)
@pytest.mark.parametrize("failure", [TimeoutError("private"), ("", 0)])
async def test_failed_edit_preserves_nine_chapters(chart, monkeypatch, problem, failure, caplog):
    raw = _readable_response(problem)
    submit = author(monkeypatch, (raw, 1), failure)
    result = await llm.generate_interpretation(chart, 1, 2)
    assert submit.await_count == 2
    assert len(result) == 10
    assert [s for s in result if s.id != "section-identity"] == [
        s for s in parse_sections(raw) if s.id != "section-identity"
    ]
    assert result[1] == llm.build_local_sections(chart)[1]
    assert "private" not in caplog.text
    if "депрессия" in problem:
        assert problem not in submit.await_args.kwargs["history"][0]["parts"][0]


@pytest.mark.asyncio
async def test_normalize_markdown_without_a_paid_edit(chart, monkeypatch):
    raw = _readable_response(
        "**Вы готовы пробовать.**\n" + " ".join(f"В черновике осталось правок примерно {i}." for i in range(12))
    )
    submit = author(
        monkeypatch,
        (raw.replace("## ", "### ") + "\nsection-gift | Ваш дар\nВы умеете ободрить собеседника одним словом.", 4),
    )
    result = await llm.generate_interpretation(chart, 1, 2)
    submit.assert_awaited_once()
    assert result[-1].id == "section-gift"
    assert result[1].body_markdown.count("\n\n") >= 2
    assert len(result) == 11


@pytest.mark.asyncio
async def test_soft_issue_keeps_readable_draft_if_editor_fails(chart, monkeypatch):
    raw = _readable_response("**Вы легко знакомитесь.**\n\nЧто вас увлекает? Как прошёл день? Куда вы едете?")
    author(monkeypatch, (raw, 1), TimeoutError())
    assert await llm.generate_interpretation(chart, 1, 2) == parse_sections(raw)


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", ["", "⏰ Время ожидания истекло"])
async def test_no_editor_after_unavailable_provider(chart, monkeypatch, empty):
    submit = author(monkeypatch, (empty, 0))
    assert await llm.generate_interpretation(chart, 1, 2) == llm.build_local_sections(chart)
    submit.assert_awaited_once()


@pytest.mark.asyncio
async def test_matrix_default_local_and_independent_flex_editor(chart, monkeypatch):
    matrix = calculate_destiny_matrix("2003-06-30")
    chart.destiny_matrix = matrix
    local = build_destiny_matrix_sections(matrix)
    assert await baseline_models("natal.matrix") == ()
    configured = resolve_policy_value(
        "natal.matrix", {"models": ["openai-direct/gpt-6-luna"], "service_tier": "flex"}, (), revision=6
    )
    resolve = AsyncMock(side_effect=[resolve_policy_value("natal.matrix", None, ()), configured])
    monkeypatch.setattr(llm, "resolve_process", resolve)
    send = AsyncMock(
        side_effect=[
            (
                "## section-destiny-matrix | Замена\n**Вы помните мелочи.**\n\nВы знаете, какой чай любит друг.\n"
                "## section-destiny-portrait | Работа\nАркан 7 принесёт огромный доход.\n"
                "## section-destiny-relationships | Двое\nВы храните записку с первого свидания.\n"
                "## section-destiny-periods | Время\nВыдуманная таблица десятилетий.",
                30,
            ),
            (
                "## section-destiny-portrait | Дело\n**Вы умеете договариваться даже в споре.**\n\nВы замечаете, что коллеги спорят о сроке, хотя каждому из них нужно утро без совещаний.",
                14,
            ),
        ]
    )
    monkeypatch.setattr(llm, "execute_text_process", send)
    monkeypatch.setattr("app.providers.get_provider_router", lambda: object())
    assert await llm.generate_matrix_interpretation(chart, 1, 2) == local
    send.assert_not_awaited()
    assert not chart.matrix_model_requested
    sections = await llm.generate_matrix_interpretation(chart, 1, 2, focus="brief")
    assert send.await_count == 2
    for call in send.await_args_list:
        assert call.args[:2] == ("natal.matrix", configured.models)
        assert call.kwargs["resolved_policy"] is configured
        prompt = call.args[2][0]["parts"][0]
        assert all(
            word not in prompt
            for word in (
                "birth_date",
                matrix.birth_date,
                "longitude",
                "section-destiny-periods",
                "Меркурий",
                "degree_in_sign",
            )
        )
        assert "section-destiny-portrait" in prompt and "meaning" in prompt and "risk" in prompt and "example" in prompt
    assert "помните мелочи" not in prompt
    assert sections[1:] == local
    assert sections[0].id == "section-destiny-portrait"
    brief = service._focus_sections(sections, "brief")
    assert len(brief) == 5 and brief[-1] == local[-1] and brief[0] == sections[0]
    assert "коллеги спорят" in sections[0].body_markdown
    saved = ChartData.model_validate_json(chart.model_dump_json())
    assert saved.matrix_model_requested
    html = build_hosted_report_html(NatalReport(report_id="test", user_id=1, chart=saved, sections=sections, svg=""))
    assert "коллеги спорят" in html and "какой чай любит друг" not in html and "без даты рождения" in html
    assert "без передачи данных языковой модели" not in html
    assert "Выдуманная таблица" not in html


@pytest.mark.asyncio
async def test_matrix_gemini_plan_does_not_use_natal_provider(monkeypatch):
    chart = service._empty_matrix_chart(calculate_destiny_matrix("2003-06-30"))
    policy = resolve_policy_value("natal.matrix", {"models": ["gemini-test"]}, ())
    monkeypatch.setattr(llm, "resolve_process", AsyncMock(return_value=policy))
    gemini = AsyncMock(side_effect=TimeoutError())
    monkeypatch.setattr("app.providers.get_provider_router", lambda: SimpleNamespace(execute_gemini_model_plan=gemini))
    assert await llm.generate_matrix_interpretation(chart, 1, 2) == build_destiny_matrix_sections(chart.destiny_matrix)
    gemini.assert_awaited_once()
    assert gemini.await_args.args[0] == policy.models
    assert chart.matrix_model_requested


def test_bounded_stats_group_first_pass_and_edit_by_actual_route(monkeypatch):
    monkeypatch.setattr(reading_stats, "_RECENT", deque(maxlen=2))
    reading_stats.ReadingRun("natal.matrix").finish()
    reading_stats.ReadingRun("natal", "example", calls=1, original=10).finish()
    reading_stats.ReadingRun(
        "natal", "example", calls=2, original=9, requested=1, repaired=1, repair_model="example", repair_tier="default"
    ).finish()
    (row,) = reading_stats.reading_statistics()
    assert row["count"] == 2 and row["first_pass"] == row["repairs"] == 1
    assert row["measured"] == 0
