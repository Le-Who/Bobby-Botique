"""Factory-to-HTTP privacy boundary for OpenAI-compatible provider adapters."""

import hashlib
import json
import logging
from unittest.mock import Mock

import httpx
import pytest

from app.observability.events import emit
from app.providers import opencode, openrouter
from app.providers.base import get_provider_for_model
from app.providers.stream_types import (
    GenerationRequest,
    PromptRole,
    PromptTurn,
    StreamCompleted,
    StreamFailed,
    TextDelta,
    TextPart,
)

_MODELS = ("org/model", "opencode-go/glm-5", "cat/unlisted-chat-model", "opencode-go/minimax-m2.7")


def request_for(model: str) -> GenerationRequest:
    return GenerationRequest(models=(model,), turns=(PromptTurn(PromptRole.USER, (TextPart("fixture"),)),))


@pytest.mark.parametrize("model", _MODELS)
@pytest.mark.parametrize("legacy", [False, True], ids=["typed", "compatibility"])
@pytest.mark.parametrize("key", ["fixtureMarkerBeyondFormats", "q9Z!"], ids=["long", "short"])
async def test_credential_stays_on_transport_not_error_boundary(monkeypatch, caplog, model, legacy, key):
    provider = get_provider_for_model(model, key)
    actual_auth = []
    header_value = "private-server-request-field"
    body_marker = "private-upstream-response-field"

    def reject(request):
        actual_auth.append(request.headers.get("authorization") or request.headers.get("x-api-key"))
        return httpx.Response(503, headers={"x-request-id": header_value}, text=body_marker + key)

    owner = opencode if model.endswith("minimax-m2.7") else openrouter
    target = openrouter.api_logger if legacy else owner
    name = "log_error" if legacy else "record_provider_exception"
    observed = Mock(wraps=getattr(target, name))
    monkeypatch.setattr(target, name, observed)
    with caplog.at_level(logging.INFO):
        async with httpx.AsyncClient(transport=httpx.MockTransport(reject), trust_env=False) as client:
            monkeypatch.setattr(openrouter, "_openrouter_http_client", client)
            if legacy:
                answer = await provider._execute_request(
                    [{"role": "user", "parts": ["fixture"]}], model, None, None, None, 2
                )
                assert not answer.success
            else:
                events = [item async for item in provider.stream(request_for(model), model_name=model)]
                assert isinstance(events[-1], StreamFailed) and events[-1].error_id

    assert actual_auth == [key if model.endswith("minimax-m2.7") else f"Bearer {key}"]
    observed.assert_called_once()
    args, kwargs = observed.call_args
    snapshot = args[1 if legacy else 0]
    assert not isinstance(snapshot, BaseException)
    assert snapshot.snapshot["type"] == "HTTPStatusError" and snapshot.snapshot["stack"]
    assert snapshot.snapshot["message"] == "[redacted]"
    evidence = [row for row in caplog.records if getattr(row, "key_present", False)]
    assert evidence
    expected = hashlib.sha256(key.encode()).hexdigest()[:16]
    assert all(row.key_fingerprint == expected and row.key_suffix is None for row in evidence)
    if legacy:
        error = next(row for row in evidence if row._event_name == "api.request_failed")
        status = next(row for row in caplog.records if getattr(row, "_event_name", "") == "provider.http_error")
        assert status.error_id == error.error_id and status.status_code == 503
        assert status.provider_request_id_fingerprint == hashlib.sha256(header_value.encode()).hexdigest()[:16]
    for protected in [key, body_marker, header_value]:
        assert protected not in str(kwargs) and protected not in str(snapshot.snapshot)
        assert protected not in repr([vars(row) for row in caplog.records])


@pytest.mark.parametrize("model", _MODELS)
async def test_generic_failure_cannot_reveal_partial_key_at_truncation(monkeypatch, model):
    key = "opaqueFixturePrefixAndSuffixForBound"
    message = "x" * 474 + key + " response unavailable"

    def fail(request):
        raise httpx.ReadError(message, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail), trust_env=False) as client:
        monkeypatch.setattr(openrouter, "_openrouter_http_client", client)
        provider = get_provider_for_model(model, key)
        events = [item async for item in provider.stream(request_for(model), model_name=model)]
    result = events[-1]
    assert isinstance(result, StreamFailed) and result.error_id
    assert key[:12] not in result.diagnostic and "ReadError" in result.diagnostic


async def test_messages_sse_error_reveals_category_not_arbitrary_wire_strings(monkeypatch):
    model = "opencode-go/minimax-m2.7"
    mark = "private-content-sentinel"
    data = {"error": {"type": mark, "message": f"rate limit; {mark}"}}
    wire = "event: error\ndata: " + json.dumps(data) + "\n\n"

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, text=wire)), trust_env=False
    ) as client:
        monkeypatch.setattr(openrouter, "_openrouter_http_client", client)
        provider = get_provider_for_model(model, "fixture-only")
        events = [item async for item in provider.stream(request_for(model), model_name=model)]
    result = events[-1]
    assert isinstance(result, StreamFailed)
    assert result.code.name == "RATE_LIMIT" and mark not in result.diagnostic


@pytest.mark.parametrize("model", _MODELS)
@pytest.mark.parametrize("legacy", [False, True], ids=["typed", "compatibility"])
async def test_selected_credential_is_scrubbed_before_and_after_success(monkeypatch, caplog, model, legacy):
    key = "fixtureOnlyLaterAudit" + hashlib.sha256(f"{model}:{legacy}".encode()).hexdigest()[:12]
    is_messages = model.endswith("minimax-m2.7")

    def respond(_request):
        emit("application.synthetic_probe", diagnostic="unrelated event: " + key)
        if legacy:
            data = (
                {"content": [{"type": "text", "text": "ok"}], "usage": {}}
                if is_messages
                else {"choices": [{"message": {"content": "ok"}}], "usage": {}}
            )
            return httpx.Response(200, json=data)
        data = (
            {"delta": {"type": "text_delta", "text": "ok"}}
            if is_messages
            else {"choices": [{"delta": {"content": "ok"}}]}
        )
        wire = ("event: content_block_delta\n" if is_messages else "") + "data: " + json.dumps(data) + "\n\n"
        return httpx.Response(200, text=wire)

    with caplog.at_level(logging.INFO):
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False) as client:
            monkeypatch.setattr(openrouter, "_openrouter_http_client", client)
            provider = get_provider_for_model(model, key)
            if legacy:
                response = await provider._execute_request(
                    [{"role": "user", "parts": ["fixture"]}], model, None, None, None, 2
                )
                assert response.success and response.text == "ok"
            else:
                events = [item async for item in provider.stream(request_for(model), model_name=model)]
                assert events[0] == TextDelta("ok") and isinstance(events[-1], StreamCompleted)
        emit("application.synthetic_probe", diagnostic="unrelated event: " + key)
    rows = [record for record in caplog.records if getattr(record, "_event_name", "") == "application.synthetic_probe"]
    assert [row.diagnostic for row in rows] == ["unrelated event: [redacted]"] * 2
