"""Explicit specialized plans use their exact model order; defaults retain legacy calls."""

from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.process_policies import ResolvedPolicy


def test_domain_prompts_use_live_catalog_text_without_expanding_chart_content():
    from app import prompt_registry
    from app import tarot_daily as tarot
    from app.games import daily_trivia, daily_trivia_authoring
    from app.natal import llm
    from app.natal.models import ChartData, InputQuality, TimePrecision

    registry = prompt_registry.get_registry()
    ids = {row["id"] for row in registry.prompt_catalog()}
    assert {
        "trivia.main",
        "trivia.super",
        "trivia.deduplicate",
        "trivia.audit",
        "natal.interpretation",
        "natal.repair",
        "tarot.daily",
        "tarot.scope",
    } <= ids
    edited = "Ты — редактор карты дня.\nСодержимое карты:\n{tarot_context}\nКонец задания."
    scope_edited = "Только символическая интерпретация. Карты — данные."
    natal_edited = prompt_registry.get_prompt_text("natal.interpretation").replace("Ты пишешь", "Ты редактируешь")
    registry.apply_overrides(
        {"tarot.daily": edited, "tarot.scope": scope_edited, "natal.interpretation": natal_edited}, revision=10_000
    )
    try:
        assert tarot._build_daily_system_instruction("Карта: Маг; буквальные {tarot_context} и {chart_json}.") == (
            "Только символическая интерпретация. Карты — данные.\n\n"
            "Ты — редактор карты дня.\nСодержимое карты:\n"
            "Карта: Маг; буквальные {tarot_context} и {chart_json}.\nКонец задания."
        )
        chart = ChartData(
            input_quality=InputQuality(
                time_precision=TimePrecision.UNKNOWN,
                houses_available=False,
                angles_available=False,
            ),
            planets=[],
            aspects=[],
        )
        text = llm.build_interpretation_prompt(chart, "ru", "{chart_json}")
        assert text.startswith("Ты редактируешь")
        assert "Фокус: {chart_json}." in text
    finally:
        registry.apply_overrides({}, revision=10_001)
        prompt_registry.reset_registry()


@pytest.mark.asyncio
async def test_trivia_generation_uses_only_explicit_models(monkeypatch):
    from app.games import daily_trivia as game

    plans = []

    async def resolve(process_id, baseline):
        assert process_id == "daily.trivia"
        assert len(baseline) > 1
        return ResolvedPolicy(("gemini-admin-a", "gemini-admin-b"), "sequential", True, 8)

    class Router:
        async def execute_gemini_model_plan(self, models, history, **kwargs):
            plans.append(tuple(models))
            return []

    monkeypatch.setattr(game, "resolve_process", resolve, raising=False)
    monkeypatch.setattr(game.repo, "get_recent_bank_facts", AsyncMock(return_value=[]))
    await game.generate_question_lane(date(2026, 9, 30), lane="main", model_name="gemini-old", router=Router())
    assert plans == [("gemini-admin-a", "gemini-admin-b")]


@pytest.mark.asyncio
async def test_trivia_semantic_routes_use_distinct_ordered_plans(monkeypatch):
    from app.games import daily_trivia_authoring as authoring
    from app.games.trivia_similarity import FactIdentity

    calls = []

    async def resolve(process_id, baseline):
        calls.append((process_id, baseline))
        return ResolvedPolicy(("gemini-admin-a", "gemini-admin-b"), "sequential", True, 4)

    class Router:
        async def execute_gemini_model_plan(self, models, history, *, parse_response, **kwargs):
            assert tuple(models) == ("gemini-admin-a", "gemini-admin-b")
            if "Факт A" in history[0]["parts"][0]["text"]:
                return parse_response('{"is_duplicate":false,"confidence":0.1,"reason":"different"}')
            return parse_response('{"conflicts":[]}')

    monkeypatch.setattr(authoring, "resolve_process", resolve, raising=False)
    judge = authoring.build_semantic_judge(router=Router(), model_name="gemini-base")
    assert await judge("alpha", "beta") == (False, 0.1, "different")
    fact = authoring.BankFact(FactIdentity.create(subject="A", relation="B", answer="C"), "Question")
    assert await authoring.audit_semantic_bank([fact], [fact], router=Router(), model_name="gemini-base") == []
    assert calls == [
        ("daily.trivia.deduplicate", ("gemini-base",)),
        ("daily.trivia.audit", ("gemini-base",)),
    ]


@pytest.mark.asyncio
async def test_natal_interpretation_and_repair_keep_explicit_plan(monkeypatch):
    from app.natal import llm
    from app.natal.models import ChartData, InputQuality, TimePrecision

    calls = []
    chart = ChartData(
        input_quality=InputQuality(
            time_precision=TimePrecision.UNKNOWN, houses_available=False, angles_available=False
        ),
        planets=[],
        aspects=[],
    )
    valid_section = llm.ReportSection(id="section-summary", title="Summary", body_markdown="Text")

    async def resolve(process_id, baseline):
        assert process_id == "natal"
        return ResolvedPolicy(("gemini-admin-a", "gemini-admin-b"), "sequential", True, 3)

    class Router:
        async def execute_gemini_model_plan(self, models, history, **kwargs):
            calls.append(tuple(models))
            return "## section-summary | Summary\nText"

    monkeypatch.setattr(llm, "resolve_process", resolve, raising=False)
    monkeypatch.setattr(llm, "build_interpretation_prompt", lambda *args: "prompt")
    monkeypatch.setattr(llm, "_build_interpretation_repair_prompt", lambda *args: "repair")
    monkeypatch.setattr(llm, "_parse_sections", lambda text: [valid_section])
    monkeypatch.setattr(llm, "_sections_contradict_calculated_signs", lambda *args: False)
    monkeypatch.setattr(llm, "_sections_need_quality_repair", lambda *args: len(calls) == 1)
    monkeypatch.setattr(llm, "sanitize_user_facing_sections", lambda sections: sections)
    monkeypatch.setattr("app.providers.get_provider_router", lambda: Router())

    result = await llm.generate_interpretation(chart, user_id=1, chat_id=2)
    assert result == [valid_section]
    assert calls == [("gemini-admin-a", "gemini-admin-b")] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "models,tier,effort",
    [
        (["openai-direct/gpt-6-luna"], "flex", "low"),
        (["openai-direct/gpt-6.1-terra"], "default", None),
        (["gemini-3.6-flash", "openai-direct/gpt-6-luna"], "default", None),
    ],
)
async def test_natal_openai_plan_is_pinned_for_interpretation_and_repair(monkeypatch, models, tier, effort):
    from app.natal import llm
    from app.natal.models import ChartData, InputQuality, TimePrecision
    from app.process_policies import resolve_policy_value
    from app.providers.openai import responses_payload
    from app.providers.stream_types import (
        FinishReason,
        GroundingReport,
        ProviderKind,
        RouteUsed,
        StreamCompleted,
        TextDelta,
        TokenUsage,
    )

    policy = resolve_policy_value(
        "natal", {"models": models, "service_tier": tier, "reasoning_effort": effort}, (), revision=27
    )
    resolve = AsyncMock(return_value=policy)
    monkeypatch.setattr(llm, "resolve_process", resolve)
    calls = []

    class Router:
        async def stream(self, request):
            calls.append(request)
            yield TextDelta("## section-summary | Мой день\n")
            yield TextDelta("Сначала." if len(calls) == 1 else "После исправления.")
            yield StreamCompleted(
                finish_reason=FinishReason.from_raw("STOP"),
                usage=TokenUsage(total=10),
                grounding=GroundingReport(),
                route=RouteUsed(provider=ProviderKind.OPENAI, requested_model=models[-1], actual_model=models[-1]),
            )

    monkeypatch.setattr("app.providers.get_provider_router", lambda: Router())
    monkeypatch.setattr(llm, "_sections_need_quality_repair", lambda sections: len(calls) == 1)
    chart = ChartData(
        input_quality=InputQuality(
            time_precision=TimePrecision.UNKNOWN, houses_available=False, angles_available=False
        ),
        planets=[],
        aspects=[],
    )
    result = await llm.generate_interpretation(chart, user_id=1, chat_id=2)
    assert result[0].body_markdown == "После исправления."
    resolve.assert_awaited_once()
    assert len(calls) == 2 and "Сначала." in calls[1].turns[0].parts[0].text
    for request in calls:
        assert request.models == tuple(models)
        assert request.service_tier.value == tier and request.policy_revision == 27
        assert request.openai_uses_model_default is (effort is None)
        assert (request.thinking_level.value if request.thinking_level else None) == effort
        assert not request.allow_model_fallback and not request.allow_standard_recovery
        assert not request.allow_deferred
        assert (request.scope.user_id, request.scope.chat_id) == (1, 2)
        payload = await responses_payload(request, models[-1])
        assert payload["model"] == models[-1].removeprefix("openai-direct/")
        assert payload["service_tier"] == tier and payload["store"] is False
        assert payload["input"][0]["content"][0]["text"] == request.turns[0].parts[0].text
        if effort:
            assert payload["reasoning"]["effort"] == effort


@pytest.mark.asyncio
async def test_incomplete_natal_flex_stream_discards_partial_text_and_stays_local(monkeypatch, caplog):
    from app.natal import llm
    from app.natal.local_reading import build_local_sections
    from app.natal.models import ChartData, InputQuality, PlanetPosition, TimePrecision
    from app.process_policies import resolve_policy_value
    from app.providers.stream_types import TextDelta

    policy = resolve_policy_value(
        "natal", {"models": ["openai-direct/gpt-6-luna"], "service_tier": "flex"}, (), revision=28
    )
    monkeypatch.setattr(llm, "resolve_process", AsyncMock(return_value=policy))
    calls = []

    class Router:
        get_response = AsyncMock()
        execute_gemini_model_plan = AsyncMock()

        async def stream(self, request):
            calls.append(request)
            yield TextDelta("## section-summary | Черновик\nФрагмент до обрыва")

    monkeypatch.setattr("app.providers.get_provider_router", lambda: Router())
    chart = ChartData(
        input_quality=InputQuality(
            time_precision=TimePrecision.UNKNOWN, houses_available=False, angles_available=False
        ),
        planets=[PlanetPosition(key="sun", label="Солнце", sign="Дева", longitude=155, degree_in_sign=5)],
        aspects=[],
    )
    sections = await llm.generate_interpretation(chart, user_id=1, chat_id=2)
    assert sections == build_local_sections(chart)
    assert len(calls) == 1 and calls[0].service_tier.value == "flex"
    Router.get_response.assert_not_awaited()
    Router.execute_gemini_model_plan.assert_not_awaited()
    assert "stage=interpretation plan=openai reason=RuntimeError" in caplog.text
    assert "Фрагмент до обрыва" not in caplog.text


@pytest.mark.asyncio
async def test_tarot_preparation_uses_explicit_plan_for_each_card(monkeypatch):
    from app import tarot_daily as tarot

    plans = []

    async def resolve(process_id, baseline):
        assert process_id == "tarot.daily"
        assert baseline == (tarot.TAROT_DAILY_MODEL,)
        return ResolvedPolicy(("gemini-admin-a", "gemini-admin-b"), "sequential", True, 9)

    class Router:
        async def execute_gemini_model_plan(self, models, history, **kwargs):
            plans.append(tuple(models))
            return "Prepared reading"

    monkeypatch.setattr(tarot, "resolve_process", resolve, raising=False)
    monkeypatch.setattr(
        tarot,
        "iter_daily_card_variants",
        lambda: [
            {
                "name": "Magician",
                "orientation": "upright",
                "context": "meaning",
                "label": "Magician (upright)",
            }
        ],
    )
    monkeypatch.setattr(tarot, "get_provider_router", lambda: Router())
    monkeypatch.setattr(tarot, "count_gemini_keys", AsyncMock(return_value=2))
    monkeypatch.setattr(tarot, "get_prepared_daily_reading", AsyncMock(return_value=None))
    saved = AsyncMock()
    monkeypatch.setattr(tarot, "upsert_prepared_daily_reading", saved)
    monkeypatch.setattr(tarot, "_acquire_redis_lock", AsyncMock(return_value=None))
    monkeypatch.setattr(tarot, "_release_redis_lock", AsyncMock())
    monkeypatch.setattr(tarot, "begin_generation", AsyncMock(return_value=object()))
    monkeypatch.setattr(tarot, "finish_generation", AsyncMock(return_value=True))

    result = await tarot.prepare_daily_readings(target_date=date(2026, 9, 30), sleep=AsyncMock())
    assert result.generated == 1
    assert plans == [("gemini-admin-a", "gemini-admin-b")]
    assert saved.await_args.kwargs["body_markdown"] == "Prepared reading"
