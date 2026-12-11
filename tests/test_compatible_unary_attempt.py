import asyncio

import httpx
import pytest

from app.errors import ErrorCode, extract_error_code
from app.providers import openrouter
from app.providers.base import get_provider_for_model


@pytest.mark.parametrize(("model", "messages"), [("org/fixture", False), ("opencode-go/minimax-m2.7", True)])
@pytest.mark.parametrize("outcome", ["timeout", "read", "bad-json", "cancel"])
async def test_unary_post_honors_single_dispatch_and_protocol_error_boundary(monkeypatch, model, messages, outcome):
    posts = []
    entered = asyncio.Event()

    async def respond(request):
        posts.append(request)
        entered.set()
        if outcome == "cancel":
            await asyncio.Event().wait()
        if outcome == "timeout":
            raise TimeoutError("fixture timeout")
        if outcome == "read":
            raise httpx.ReadError("fixture read failed", request=request)
        return httpx.Response(200, content=b"invalid json body")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False) as client:
        monkeypatch.setattr(openrouter, "_openrouter_http_client", client)
        provider = get_provider_for_model(model, "fixture-only")
        task = asyncio.create_task(
            provider._execute_request([{"role": "user", "parts": ["example"]}], model, None, None, None, 2)
        )
        await asyncio.wait_for(entered.wait(), 1)
        if outcome == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif outcome == "bad-json" and not messages:
            with pytest.raises(ValueError):
                await task
        else:
            answer = await task
            assert not answer.success and answer.error_message and answer.token_count == 0
            assert (answer.provider, answer.model) == (provider.provider_name, model)
            assert extract_error_code(answer.text) == (ErrorCode.TIMEOUT if outcome == "timeout" else ErrorCode.GENERIC)
    assert len(posts) == 1 and posts[0].method == "POST"
    assert posts[0].url.path.endswith("/messages" if messages else "/chat/completions")


@pytest.mark.parametrize(
    "model", ["org/fixture", "cat/unlisted-chat-model", "opencode-go/glm-5", "opencode-go/minimax-m2.7"]
)
async def test_successful_legacy_attempt_finishes_under_same_provider(monkeypatch, caplog, model):
    import logging

    payload = {"choices": [{"message": {"content": "ok"}}], "content": [{"type": "text", "text": "ok"}], "usage": {}}
    with caplog.at_level(logging.INFO, logger="api_logger"):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload)), trust_env=False
        ) as client:
            monkeypatch.setattr(openrouter, "_openrouter_http_client", client)
            provider = get_provider_for_model(model, "fixture-identity")
            answer = await provider._execute_request(
                [{"role": "user", "parts": ["example"]}], model, None, None, None, 2
            )
    assert answer.success and answer.text == "ok"
    events = [
        r for r in caplog.records if getattr(r, "_event_name", None) in {"api.request_started", "api.request_finished"}
    ]
    assert [r._event_name for r in events] == ["api.request_started", "api.request_finished"]
    assert events[0].attempt_id and events[0].attempt_id == events[1].attempt_id
    assert [r.api for r in events] == [answer.provider, answer.provider]
    assert [r.model for r in events] == [model, model]
    assert events[0].key_fingerprint == events[1].key_fingerprint and all(r.key_suffix is None for r in events)
