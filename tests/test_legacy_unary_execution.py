import asyncio
import json

import httpx
import pytest

from app import circuit_breaker
from app.providers import openrouter
from app.providers.opencode import OpencodeGoProvider
from app.providers.stream_types import GenerationRequest, PromptRole, PromptTurn, StreamCompleted, TextDelta, TextPart
from app.request_context import clear_request_id, set_request_id
from app.resilience_policy import ResiliencePolicy

MODELS = ("opencode-go/glm-5", "opencode-go/minimax-m2.7")


def response_for(lane, streaming):
    usage = {"input_tokens": 3, "output_tokens": 4, "total_tokens": 7}
    if not streaming:
        return httpx.Response(
            200,
            json={
                "content": [{"type": "text", "text": lane}],
                "choices": [{"message": {"content": lane}}],
                "usage": usage,
            },
        )
    if lane.endswith("messages"):
        events = [
            {"type": "message_start", "message": {"usage": {"input_tokens": 3}}},
            {"type": "content_block_delta", "delta": {"type": "text_delta", "text": lane}},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 4}},
        ]
    else:
        events = [
            {
                "choices": [{"delta": {"content": lane}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
            }
        ]
    return httpx.Response(200, content="".join("data: " + json.dumps(e) + "\n\n" for e in events).encode())


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [None, "unary-chat", "unary-messages", "stream-chat", "stream-messages"])
async def test_one_instance_keeps_typed_and_legacy_owners_separate(monkeypatch, cancelled):
    provider = OpencodeGoProvider("fixture-only")
    lanes = ("unary-chat", "unary-messages", "stream-chat", "stream-messages")
    entered = {lane: asyncio.Event() for lane in lanes}
    release = {lane: asyncio.Event() for lane in lanes}
    closed = []

    async def receive(request):
        lane = request.headers["X-Request-ID"]
        data = json.loads(request.content)
        assert request.url.path.endswith("/messages" if lane.endswith("messages") else "/chat/completions")
        assert (request.headers.get("x-api-key") == "fixture-only") == lane.endswith("messages")
        assert (request.headers.get("authorization") == "Bearer fixture-only") == lane.endswith("chat")
        assert bool(data.get("stream")) == lane.startswith("stream")
        assert lane in str(data["messages"])
        entered[lane].set()
        try:
            await release[lane].wait()
            return response_for(lane, bool(data.get("stream")))
        finally:
            closed.append(lane)

    async def operation(lane):
        model = MODELS[lane.endswith("messages")]
        set_request_id(lane)
        try:
            if lane.startswith("unary"):
                result = await provider.get_response(
                    [{"role": "user", "parts": [lane]}], model, max_retries=1, timeout=3
                )
                assert result.success and result.model == model and result.provider == "opencode"
                return result.text, result.token_count
            req = GenerationRequest(models=(model,), turns=(PromptTurn(PromptRole.USER, (TextPart(lane),)),))
            events = [event async for event in provider.stream(req, model_name=model)]
            terminal = events[-1]
            assert isinstance(terminal, StreamCompleted) and terminal.route.actual_model == model
            return "".join(e.text for e in events if isinstance(e, TextDelta)), terminal.usage.total
        finally:
            clear_request_id()

    async with httpx.AsyncClient(transport=httpx.MockTransport(receive), trust_env=False) as client:
        monkeypatch.setattr(openrouter, "_openrouter_http_client", client)
        work = {lane: asyncio.create_task(operation(lane)) for lane in lanes}
        try:
            await asyncio.wait_for(asyncio.gather(*(e.wait() for e in entered.values())), 2)
            for lane in reversed(lanes):
                if lane == cancelled:
                    work[lane].cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await work[lane]
                else:
                    release[lane].set()
                    assert await work[lane] == (lane, 14 if lane == "unary-messages" else 7)
        finally:
            for gate in release.values():
                gate.set()
            await asyncio.gather(*work.values(), return_exceptions=True)
    assert sorted(closed) == sorted(lanes)


@pytest.mark.asyncio
@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("reason", ["transient-exception", "http503"])
async def test_retry_owner_distinguishes_returned_response_from_raised_exception(monkeypatch, model, reason):
    calls = 0

    async def receive(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            if reason == "transient-exception":
                raise RuntimeError("temporarily unavailable fixture")
            return httpx.Response(503, text="temporary fixture")
        return response_for("recovered", False)

    monkeypatch.setattr(circuit_breaker, "_circuit_breakers", {})
    monkeypatch.setattr(ResiliencePolicy, "compute_delay", lambda self, attempt: 0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(receive), trust_env=False) as client:
        monkeypatch.setattr(openrouter, "_openrouter_http_client", client)
        result = await OpencodeGoProvider("fixture-only").get_response(
            [{"role": "user", "parts": ["test"]}], model, max_retries=2, timeout=2
        )
    retry = reason == "transient-exception" and model == MODELS[0]
    assert calls == (2 if retry else 1)
    assert result.success == retry
    if retry:
        assert (result.text, result.token_count) == ("recovered", 7)
