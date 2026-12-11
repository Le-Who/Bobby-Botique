"""Real resolver contracts for model-scoped keys and hedged route ownership."""

from unittest.mock import AsyncMock

import pytest

from app.agent_use_cases import AgentRequestUseCase
from app.providers.router import ProviderRouter
from app.providers.stream_types import (
    FinishReason,
    GenerationRequest,
    GroundingReport,
    PromptRole,
    PromptTurn,
    ProviderKind,
    RouteUsed,
    StreamCompleted,
    TextDelta,
    TextPart,
    TokenUsage,
    Workload,
)

PRIMARY = "gemini-3.6-flash"
BACKUP = "gemini-3.5-flash"
LAST = "gemini-3.5-flash-lite"


def completion(model):
    return StreamCompleted(
        finish_reason=FinishReason.from_raw("STOP"),
        usage=TokenUsage(total=7),
        grounding=GroundingReport(),
        route=RouteUsed(provider=ProviderKind.GEMINI, requested_model=model, actual_model=model),
    )


def install_key_pool(monkeypatch, model_keys):
    """Replace only storage and provider transport; run the real key resolver."""
    lookups = []
    reservations = []
    calls = []

    async def lookup(model, *, excluded_hashes):
        lookups.append((model, frozenset(excluded_hashes)))
        for key in model_keys.get(model, ()):
            if key not in excluded_hashes:
                return {"api_key": key, "key_hash": key}
        return None

    async def reserve(key, model):
        reservations.append((key, model))
        return True

    class Provider:
        provider_name = "gemini"

        def __init__(self, key):
            self.key = key

        async def stream(self, request, *, model_name):
            calls.append((self.key, model_name))
            yield TextDelta(f"answer from {model_name}")
            yield completion(model_name)

    monkeypatch.setattr("app.agent_use_cases.get_available_gemini_key", lookup)
    monkeypatch.setattr("app.agent_use_cases.reserve_gemini_key_usage", reserve)
    monkeypatch.setattr("app.agent_use_cases.invalidate_key_cache", AsyncMock())
    monkeypatch.setattr("app.agent_use_cases.get_use_openrouter", lambda: False)
    monkeypatch.setattr(
        "app.agent_use_cases._gemini_fallback_priority",
        lambda model: {PRIMARY: [BACKUP, LAST], BACKUP: [LAST]}.get(model, []),
    )
    monkeypatch.setattr("app.repos.keys.get_key_status_manager", lambda: AsyncMock())
    monkeypatch.setattr("app.providers.base.get_provider_for_model", lambda model, key: Provider(key))
    return lookups, reservations, calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model_keys,expected_model,expected_key",
    [
        ({PRIMARY: ["primary-key"], BACKUP: ["backup-key"]}, PRIMARY, "primary-key"),
        ({BACKUP: ["backup-key"], LAST: ["last-key"]}, BACKUP, "backup-key"),
    ],
    ids=["usable-primary", "first-fallback"],
)
async def test_companion_key_lookup_cannot_replace_the_selected_model(
    monkeypatch, model_keys, expected_model, expected_key
):
    _lookups, reservations, calls = install_key_pool(monkeypatch, model_keys)
    request = GenerationRequest(
        models=(PRIMARY,),
        turns=(PromptTurn(PromptRole.USER, (TextPart("hello"),)),),
        workload=Workload.INLINE,
    )

    events = [event async for event in ProviderRouter().stream(request)]

    assert events == [TextDelta(f"answer from {expected_model}"), completion(expected_model)]
    assert calls == [(expected_key, expected_model)]
    assert reservations == [(expected_key, expected_model)]


@pytest.mark.asyncio
async def test_hedged_lanes_resolve_only_their_model_without_duplicate_fallback_attempts(monkeypatch):
    lookups, reservations, calls = install_key_pool(monkeypatch, {BACKUP: ["backup-key"]})
    monkeypatch.setattr("app.providers.router._ordered_gemini_fallback_models", lambda model: [])
    monkeypatch.setattr("app.providers.router.MODEL_HEDGE_DELAY_SECONDS", 0)
    attempt_events = []
    monkeypatch.setattr(
        "app.observability.provider_events.emit",
        lambda event, **fields: attempt_events.append((event, fields)),
    )
    request = GenerationRequest(
        models=(PRIMARY, BACKUP),
        turns=(PromptTurn(PromptRole.USER, (TextPart("hello"),)),),
        allow_deferred=False,
    )

    events = [event async for event in ProviderRouter().stream(request)]

    assert events == [TextDelta(f"answer from {BACKUP}"), completion(BACKUP)]
    assert calls == [("backup-key", BACKUP)]
    assert reservations == [("backup-key", BACKUP)]
    assert lookups == [(PRIMARY, frozenset()), (BACKUP, frozenset())]
    assert [
        (fields["requested_model"], fields["actual_model"])
        for event, fields in attempt_events
        if event == "provider.attempt_started"
    ] == [(BACKUP, BACKUP)]


@pytest.mark.asyncio
async def test_exact_openrouter_resolution_cannot_expand_an_explicit_model_plan(monkeypatch):
    lookups = []

    async def lookup(model, *, excluded_hashes):
        lookups.append(model)
        if model == "vendor/selected":
            return None
        return {"api_key": "fallback-key", "key_hash": "fallback-hash"}

    monkeypatch.setattr("app.agent_use_cases.get_available_openrouter_key", lookup)

    result = await AgentRequestUseCase().resolve_exact_ai_request("vendor/selected")

    assert result == (None, None, "all_exhausted")
    assert lookups == ["vendor/selected"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "role", "streaming"),
    [
        ("opencode-go/glm-5", "RESEARCH_MODEL", False),
        ("opencode-go/glm-5", "RESEARCH_MODEL", True),
        ("cat/test", "DEFAULT_MODEL", False),
    ],
    ids=["opencode-unary", "opencode-stream", "freetheai-unary"],
)
async def test_exhausted_provider_uses_live_role_through_real_sdk(monkeypatch, source, role, streaming):
    import hashlib
    import json
    from datetime import UTC, datetime, timedelta

    import httpx2 as httpx
    from google import genai

    from app import agent_use_cases as keys
    from app import config
    from app.providers import gemini
    from app.providers import router as routing
    from app.providers.stream_types import RequestScope

    key = "synthetic-exhausted-provider"
    digest = hashlib.sha256(key.encode()).hexdigest()[:16]
    pool = "freetheai" if source.startswith("cat/") else "opencode"
    monkeypatch.setattr(keys, f"get_{pool}_keys", lambda: [key])
    monkeypatch.setattr(keys, f"_{pool}_key_health", {digest: datetime.now(UTC) + timedelta(days=1)})
    monkeypatch.setattr(keys, "get_use_openrouter", lambda: False)
    lookups = AsyncMock(return_value={"api_key": "synthetic-fallback", "key_hash": "test-key"})
    reservations = AsyncMock(return_value=True)
    monkeypatch.setattr(keys, "get_available_gemini_key", lookups)
    monkeypatch.setattr(keys, "reserve_gemini_key_usage", reservations)
    monkeypatch.setattr("app.repos.keys.get_key_status_manager", lambda: AsyncMock())
    roles = config.Settings.model_construct(TELEGRAM_BOT_TOKEN="synthetic", DATABASE_URL="unused", ADMIN_ID=1)
    monkeypatch.setattr(config, "settings", roles)
    monkeypatch.setattr(config, "_settings_instance", roles)
    monkeypatch.setattr(config, "get_settings_safe", lambda: roles)
    monkeypatch.setattr(routing, "settings", roles)
    manager = config.ConfigManager()
    router = ProviderRouter()
    admitted = AsyncMock(return_value=True)
    monkeypatch.setattr(router._rate_limiter, "check_rate_limit", admitted)
    sent = []

    def reply(request):
        sent.append((request.method, request.url.path))
        body = {
            "candidates": [{"content": {"role": "model", "parts": [{"text": "ready"}]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 2, "totalTokenCount": 3},
        }
        if streaming:
            return httpx.Response(
                200, text="data: " + json.dumps(body) + "\n\n", headers={"content-type": "text/event-stream"}
            )
        return httpx.Response(200, json=body)

    models = ("gemini-route-one", "gemini-route-two")
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply), trust_env=False) as transport:
        real_client = genai.Client
        clients = []

        def offline_client(*, api_key, http_options):
            assert api_key == "synthetic-fallback"
            http_options.httpx_async_client = transport
            client = real_client(api_key=api_key, http_options=http_options)
            clients.append(client)
            return client

        monkeypatch.setattr(gemini, "_gemini_clients_cache", {})
        monkeypatch.setattr(genai, "Client", offline_client)
        try:
            for model in models:
                next_settings = roles.model_copy(update={role: model})
                monkeypatch.setattr(config, "load_settings", lambda incoming=next_settings: incoming)
                await manager.force_reload()
                if streaming:
                    request = GenerationRequest(
                        models=(source,),
                        turns=(PromptTurn(PromptRole.USER, (TextPart("synthetic"),)),),
                        scope=RequestScope(user_id=22),
                        route_strategy="sequential",
                        workload=Workload.INLINE,
                        allow_deferred=False,
                        allow_key_race=False,
                    )
                    head, end = [event async for event in router.stream(request)]
                    assert head == TextDelta("ready") and isinstance(end, StreamCompleted)
                    assert (end.route.actual_model, end.usage.total) == (model, 3)
                else:
                    reported = []
                    assert await router.get_response(
                        source, [{"role": "user", "parts": ["synthetic"]}], user_id=22, on_model_used=reported.append
                    ) == ("ready", 3)
                    assert reported == [model]
        finally:
            for client in clients:
                await client.aio.aclose()
                client.close()

    suffix = "streamGenerateContent" if streaming else "generateContent"
    assert sent == [("POST", f"/v1beta/models/{model}:{suffix}") for model in models]
    assert [call.args[0] for call in lookups.await_args_list] == list(models)
    assert [call.args for call in reservations.await_args_list] == [("test-key", model) for model in models]
    assert [call.args for call in admitted.await_args_list] == [(22,)] * (2 if streaming else 4)
