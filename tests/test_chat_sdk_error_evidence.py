"""Chat provider diagnostics at real SDK request boundaries with a local transport."""

import hashlib
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from google import genai
from google.genai import types
from google.genai.errors import APIError
from openai import AsyncOpenAI

from app.errors import ErrorCode, extract_error_code, extract_retry_after_seconds
from app.providers import gemini, openai
from app.providers.base import get_provider_for_model
from app.providers.stream_types import FailurePhase, GenerationRequest, PromptRole, PromptTurn, StreamFailed, TextPart


@pytest.mark.parametrize("model", ["gemini-3.5-flash", "openai-direct/gpt-6.1-terra"])
@pytest.mark.parametrize("legacy", [True, False], ids=["compatibility", "typed"])
async def test_real_sdk_rate_limit_keeps_diagnostics_but_not_a_credential_or_body(caplog, monkeypatch, model, legacy):
    key = "privacyFixture-" + hashlib.sha256(f"{model}:{legacy}".encode()).hexdigest()[:20]
    body = "untrusted-upstream-private-detail"
    requests = []
    google = not model.startswith("openai-direct/")

    def reject(request):
        requests.append(request.headers.get("x-goog-api-key") or request.headers.get("authorization"))
        detail = {
            "code": 429 if google else "rate_limit_exceeded",
            "status": "RESOURCE_EXHAUSTED",
            "message": f"Rate limit, retryDelay: 47s; {body}; {key}",
            "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "47s"}],
        }
        return httpx.Response(429, json={"error": detail}, headers={"retry-after": "47"})

    with caplog.at_level(logging.INFO):
        async with httpx.AsyncClient(transport=httpx.MockTransport(reject), trust_env=False) as network:
            if google:
                sdk = genai.Client(
                    api_key=key,
                    http_options=types.HttpOptions(
                        api_version="v1beta",
                        base_url="https://localhost.invalid",
                        httpx_async_client=network,
                        retry_options=types.HttpRetryOptions(attempts=1),
                    ),
                )
                monkeypatch.setattr(gemini, "get_cached_genai_client", lambda selected: sdk)
            else:
                sdk = AsyncOpenAI(
                    api_key=key, base_url="https://localhost.invalid/v1", max_retries=0, http_client=network
                )
                monkeypatch.setattr(openai, "_get_sdk_client", lambda selected: sdk)
            try:
                provider = get_provider_for_model(model, key)
                if legacy:
                    result = await provider.get_response(
                        [{"role": "user", "parts": ["question"]}], model, max_retries=1
                    )
                    assert not result.success and extract_error_code(result.text) == ErrorCode.RATE_LIMIT
                    diagnostic = result.error_message
                else:
                    request = GenerationRequest(
                        models=(model,), turns=(PromptTurn(PromptRole.USER, (TextPart("question"),)),)
                    )
                    result = [item async for item in provider.stream(request, model_name=model)][-1]
                    assert isinstance(result, StreamFailed) and result.phase == FailurePhase.BEFORE_TEXT
                    assert result.code is ErrorCode.RATE_LIMIT
                    diagnostic = result.diagnostic
            finally:
                if google:
                    await sdk.aio.aclose()
                    sdk.close()
                else:
                    await sdk.close()
    assert requests == ([key] if google else [f"Bearer {key}"])
    assert key not in diagnostic and body not in diagnostic
    if google:
        assert extract_retry_after_seconds(diagnostic) == 47
    rows = [r for r in caplog.records if getattr(r, "key_present", False)]
    assert rows and all(row.key_fingerprint == hashlib.sha256(key.encode()).hexdigest()[:16] for row in rows)
    assert all(row.key_suffix is None for row in rows)
    assert all(key not in repr(vars(row)) and body not in repr(vars(row)) for row in caplog.records)


async def test_vertex_config_failure_preserves_cooldown_without_sdk_payload(monkeypatch, caplog):
    private = "sensitive-local-response"
    state = AsyncMock(side_effect=APIError(403, {"error": {"message": f"requires billing to be enabled / {private}"}}))
    client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content_stream=state)))
    monkeypatch.setattr(gemini, "get_cached_genai_client", lambda _: client)
    monkeypatch.setattr(gemini, "get_vertex_client", lambda: client)
    monkeypatch.setattr(gemini, "_vertex_disabled_until_monotonic", 0.0)
    monkeypatch.setattr(gemini.time, "monotonic", lambda: 100.0)
    model = "gemini-3.5-flash"
    request = GenerationRequest(models=(model,), turns=(PromptTurn(PromptRole.USER, (TextPart("question"),)),))
    with caplog.at_level(logging.INFO):
        events = [item async for item in get_provider_for_model(model, "vertex").stream(request, model_name=model)]
        result = events[-1]
        assert isinstance(result, StreamFailed) and result.error_id
        assert private not in result.diagnostic
        assert "requires billing to be enabled" in result.diagnostic
        gemini.report_vertex_error(RuntimeError(result.diagnostic), cooldown_seconds=123)
    assert gemini._vertex_disabled_until_monotonic == 223
    row = next(row for row in caplog.records if getattr(row, "_event_name", "") == "provider.call_failed")
    assert row.key_present is False and row.key_fingerprint is None and row.key_suffix is None
    assert private not in repr([vars(item) for item in caplog.records])
