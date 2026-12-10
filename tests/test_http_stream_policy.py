import json

import httpx
import pytest

from app.errors import ErrorCode
from app.providers import openrouter
from app.providers.base import get_provider_for_model
from app.providers.stream_types import (
    FailurePhase,
    GenerationRequest,
    KeyDisposition,
    PromptRole,
    PromptTurn,
    RetryDisposition,
    StreamFailed,
    TextDelta,
    TextPart,
)

_CHAT = "org/synthetic-chat"
_MESSAGES = "opencode-go/minimax-m2.7"


@pytest.mark.parametrize(
    ("model", "status", "body", "expected", "key", "retry"),
    [
        (_CHAT, 402, "", ErrorCode.QUOTA_EXCEEDED, KeyDisposition.EXHAUSTED, RetryDisposition.TRY_NEXT_KEY),
        (_MESSAGES, 402, "", ErrorCode.QUOTA_EXCEEDED, KeyDisposition.TRANSIENT_FAILURE, RetryDisposition.TRY_NEXT_KEY),
        (_CHAT, 500, "", ErrorCode.GENERIC, KeyDisposition.TRANSIENT_FAILURE, RetryDisposition.TRY_NEXT_KEY),
        (_MESSAGES, 500, "", ErrorCode.OVERLOADED, KeyDisposition.TRANSIENT_FAILURE, RetryDisposition.TRY_NEXT_KEY),
        (
            "cat/unlisted-chat-model",
            403,
            "model tier",
            ErrorCode.INVALID_REQUEST,
            KeyDisposition.UNCHANGED,
            RetryDisposition.TRY_NEXT_MODEL,
        ),
        (
            "cat/unlisted-chat-model",
            403,
            "invalid token for model",
            ErrorCode.INVALID_KEY,
            KeyDisposition.INVALID,
            RetryDisposition.TRY_NEXT_KEY,
        ),
    ],
)
async def test_http_policy_stays_protocol_specific(monkeypatch, model, status, body, expected, key, retry):
    calls = []

    def reject(request):
        calls.append(request)
        return httpx.Response(status, text=body)

    routed = GenerationRequest(models=(model,), turns=(PromptTurn(PromptRole.USER, (TextPart("fixture"),)),))
    async with httpx.AsyncClient(transport=httpx.MockTransport(reject), trust_env=False) as client:
        monkeypatch.setattr(openrouter, "_openrouter_http_client", client)
        items = [
            event async for event in get_provider_for_model(model, "synthetic-key").stream(routed, model_name=model)
        ]
    assert len(calls) == len(items) == 1
    result = items[0]
    assert isinstance(result, StreamFailed) and result.error_id
    assert (result.code, result.key, result.retry) == (expected, key, retry)
    assert result.phase is FailurePhase.BEFORE_TEXT
    assert result.route.actual_model == model


@pytest.mark.parametrize("model", [_CHAT, _MESSAGES])
@pytest.mark.parametrize("prefix", [" ", "ok"])
async def test_embedded_error_uses_first_visible_delta_not_first_bytes(monkeypatch, model, prefix):
    if model == _CHAT:
        text = {"choices": [{"delta": {"content": prefix}}]}
        error = {"error": {"code": 500}}
        code = ErrorCode.OVERLOADED
    else:
        text = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": prefix}}
        error = {"type": "error", "error": {"message": "rate limited"}}
        code = ErrorCode.RATE_LIMIT
    wire = "".join("data: " + json.dumps(item) + "\n\n" for item in (text, error))
    routed = GenerationRequest(models=(model,), turns=(PromptTurn(PromptRole.USER, (TextPart("fixture"),)),))
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, text=wire)), trust_env=False
    ) as client:
        monkeypatch.setattr(openrouter, "_openrouter_http_client", client)
        items = [
            event async for event in get_provider_for_model(model, "synthetic-key").stream(routed, model_name=model)
        ]
    result = items[-1]
    assert isinstance(result, StreamFailed) and result.code is code and result.error_id is None
    if prefix.strip():
        assert items[:-1] == [TextDelta(prefix)]
        assert (result.phase, result.retry, result.key) == (
            FailurePhase.AFTER_TEXT,
            RetryDisposition.DO_NOT_RETRY,
            KeyDisposition.UNCHANGED,
        )
    else:
        assert len(items) == 1
        key = KeyDisposition.TRANSIENT_FAILURE if model == _CHAT else KeyDisposition.RATE_LIMITED
        assert (result.phase, result.retry, result.key) == (
            FailurePhase.BEFORE_TEXT,
            RetryDisposition.TRY_NEXT_KEY,
            key,
        )
