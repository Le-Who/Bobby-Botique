"""Offline HTTP-boundary coverage for direct Responses and routing isolation."""

import asyncio
import hashlib
import json
from contextlib import aclosing
from dataclasses import replace
from types import SimpleNamespace
from typing import Literal
from unittest.mock import AsyncMock, Mock

import httpx2 as httpx
import pytest
from openai import AsyncOpenAI
from pydantic import BaseModel, Field

from app import agent_use_cases
from app.errors import ErrorCode, extract_error_code
from app.providers import openai
from app.providers.base import get_provider_for_model, is_openai_model, is_openrouter_model
from app.providers.router import ProviderRouter
from app.providers.stream_types import (
    FailurePhase,
    GenerationRequest,
    GroundingMode,
    ImagePart,
    KeyDisposition,
    PromptRole,
    PromptTurn,
    ProviderKind,
    RetryDisposition,
    ServiceTier,
    StreamCompleted,
    StreamFailed,
    TextDelta,
    TextPart,
    ThinkingLevel,
    Workload,
)

MODEL = "openai-direct/gpt-6.1-terra"


def request(**kwargs):
    return GenerationRequest(
        models=(MODEL,),
        turns=(PromptTurn(PromptRole.USER, (TextPart("synthetic input"),)),),
        allow_deferred=False,
        allow_key_race=False,
        **kwargs,
    )


def frame(kind, **kwargs):
    return ("data: " + json.dumps({"type": kind, **kwargs}) + "\n\n").encode()


def completed(**kwargs):
    return frame("response.completed", response={"status": "completed", "model": "gpt-6.1-terra", **kwargs})


def sdk_wire_chunks(chunks):
    """Complete synthetic Responses lifecycles for the real SDK stream accumulator."""
    if chunks and chunks[0].startswith(b"{"):
        return chunks
    output = []
    text = ""
    result = [
        frame(
            "response.created",
            response={"id": "resp_test", "status": "in_progress", "model": "gpt-6.1-terra", "output": []},
        )
    ]
    for chunk in chunks:
        if not chunk.startswith(b"data: "):
            result.append(chunk)
            continue
        try:
            event = json.loads(chunk[6:].strip())
        except ValueError:
            result.append(chunk)
            continue
        kind = event.get("type")
        event.setdefault("sequence_number", 1)
        if kind == "response.output_text.delta":
            event.update(output_index=0, content_index=0, item_id="msg_test", logprobs=[])
            if not output:
                output = [
                    {
                        "id": "msg_test",
                        "type": "message",
                        "role": "assistant",
                        "status": "in_progress",
                        "content": [{"type": "output_text", "text": "", "annotations": [], "logprobs": []}],
                    }
                ]
                result.append(frame("response.output_item.added", sequence_number=1, output_index=0, item=output[0]))
            if isinstance(event.get("delta"), str):
                text += event["delta"]
        if kind in {"response.completed", "response.failed", "response.incomplete", "response.created"}:
            response = event.get("response")
            if isinstance(response, dict):
                response.setdefault("id", "resp_test")
                response.setdefault("model", "gpt-6.1-terra")
                if kind == "response.completed":
                    final_output = response.setdefault("output", [])
                    if output:
                        message = dict(
                            output[0],
                            status="completed",
                            content=[{"type": "output_text", "text": text, "annotations": [], "logprobs": []}],
                        )
                        existing = next((item for item in final_output if item.get("type") == "message"), None)
                        if existing is not None:
                            message["content"][0]["annotations"] = existing.get("content", [{}])[0].get(
                                "annotations", []
                            )
                            final_output.remove(existing)
                        final_output.append(message)
        result.append(("data: " + json.dumps(event) + "\n\n").encode())
    return result


class Stream(httpx.AsyncByteStream):
    def __init__(self, chunks, *, delay=0, block=False):
        self.chunks = sdk_wire_chunks(chunks)
        self.delay = delay
        self.block = block
        self.waiting = asyncio.Event()
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            if self.delay:
                await asyncio.sleep(self.delay)
            yield chunk
        if self.block:
            self.waiting.set()
            await asyncio.Event().wait()

    async def aclose(self):
        self.closed = True


@pytest.fixture
async def transport(monkeypatch):
    clients = []
    calls = []

    def install(chunks, *, status=200, delay=0, block=False):
        stream = Stream(chunks, delay=delay, block=block)

        async def handler(native_request):
            calls.append(native_request)
            return httpx.Response(status, stream=stream, headers={"content-type": "text/event-stream"})

        http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        client = AsyncOpenAI(api_key="synthetic", max_retries=0, http_client=http_client)
        clients.append(client)
        monkeypatch.setattr(openai, "_get_sdk_client", lambda api_key: client.with_options(api_key=api_key))
        return stream

    yield install, calls
    for client in clients:
        await client.close()


async def collect(req=None):
    return [
        event
        async for event in openai.OpenAIProvider("fake-openai-test-key").stream(req or request(), model_name=MODEL)
    ]


async def test_responses_payload_stream_usage_and_direct_identity(transport):
    install, calls = transport
    stream = install(
        [
            b": keepalive\n\n",
            frame("response.created", response={"status": "in_progress"}),
            frame("response.output_text.delta", delta=" "),
            frame("response.output_text.delta", delta='{"ok":true}'),
            completed(
                usage={
                    "input_tokens": 8,
                    "output_tokens": 4,
                    "total_tokens": 12,
                    "input_tokens_details": {"cached_tokens": 3},
                }
            ),
        ]
    )
    events = await collect(request(system_instruction="synthetic system", thinking_level=ThinkingLevel.OFF))
    assert events[0] == TextDelta(' {"ok":true}')
    assert isinstance(events[1], StreamCompleted)
    assert events[1].usage.total == 12
    assert events[1].usage.cached == 3
    assert events[1].route.provider is ProviderKind.OPENAI
    payload = json.loads(calls[0].content)
    assert str(calls[0].url) == "https://api.openai.com/v1/responses"
    assert payload["model"] == "gpt-6.1-terra"
    assert payload["store"] is False
    assert payload["reasoning"] == {"effort": "none"}
    assert payload["instructions"] == "synthetic system"
    assert payload["input"][0]["content"][0]["type"] == "input_text"
    assert stream.closed
    assert is_openai_model(MODEL) and not is_openrouter_model(MODEL)
    assert isinstance(get_provider_for_model(MODEL, "synthetic"), openai.OpenAIProvider)
    assert is_openrouter_model("some-org/some-model")
    assert is_openrouter_model("openai/gpt-4o-mini")
    assert get_provider_for_model("openai/gpt-4o-mini", "synthetic").provider_name == "openrouter"


@pytest.mark.parametrize(
    "model,expected",
    [
        ("openai-direct/gpt-6-luna", "none"),
        ("openai-direct/gpt-6.1-terra", "none"),
        ("openai-direct/gpt-6.1-sol", "low"),
    ],
)
@pytest.mark.parametrize("override", ["absent", None])
async def test_saved_user_high_cannot_set_openai_reasoning_on_real_sdk_wire(transport, model, expected, override):
    from app.providers.request_factory import generation_request_from_history
    from app.runtime_settings.lifecycle import runtime_settings_scope
    from app.runtime_settings.store import SettingsSnapshot

    install, calls = transport
    install([frame("response.output_text.delta", delta="synthetic"), completed()])
    policy = {"models": [model]}
    if override is None:
        policy["reasoning_effort"] = None
    async with runtime_settings_scope(SettingsSnapshot(4, {"process:chat": policy})):
        req = await generation_request_from_history(
            process_id="chat",
            models=("gemini-stale-user",),
            history=[{"role": "user", "parts": ["synthetic"]}],
            thinking_level="high",
        )
    assert req.thinking_level is None
    events = [event async for event in openai.OpenAIProvider("synthetic-key").stream(req, model_name=model)]
    assert isinstance(events[-1], StreamCompleted)
    assert json.loads(calls[0].content)["reasoning"]["effort"] == expected


@pytest.mark.parametrize("primary_openai", [False, True])
async def test_mixed_factory_plan_keeps_gemini_user_high_but_openai_uses_model_default(transport, primary_openai):
    from app.providers.request_factory import generation_request_from_history

    install, calls = transport
    install([frame("response.output_text.delta", delta="synthetic"), completed()])
    models = (MODEL, "gemini-3.5-flash-lite") if primary_openai else ("gemini-3.5-flash-lite", MODEL)
    req = await generation_request_from_history(
        models=models,
        history=[{"role": "user", "parts": ["synthetic"]}],
        thinking_level="high",
    )
    assert req.thinking_level is ThinkingLevel.HIGH
    events = [event async for event in openai.OpenAIProvider("synthetic-key").stream(req, model_name=MODEL)]
    assert isinstance(events[-1], StreamCompleted)
    assert json.loads(calls[0].content)["reasoning"]["effort"] == "none"


@pytest.mark.parametrize("process_id", [None, "chat"])
async def test_explicit_admin_and_internal_typed_reasoning_are_preserved_on_sdk_wire(transport, process_id):
    from app.providers.request_factory import generation_request_from_history
    from app.runtime_settings.lifecycle import runtime_settings_scope
    from app.runtime_settings.store import SettingsSnapshot

    install, calls = transport
    install([frame("response.output_text.delta", delta="synthetic"), completed()])
    req = request(thinking_level=ThinkingLevel.HIGH)
    if process_id is not None:
        async with runtime_settings_scope(
            SettingsSnapshot(4, {"process:chat": {"models": [MODEL], "reasoning_effort": "high"}})
        ):
            req = await generation_request_from_history(
                process_id=process_id,
                models=(MODEL,),
                history=[{"role": "user", "parts": ["synthetic"]}],
                thinking_level="low",
            )
    events = await collect(req)
    assert isinstance(events[-1], StreamCompleted)
    assert json.loads(calls[0].content)["reasoning"]["effort"] == "high"


async def test_legacy_router_direct_openai_drops_user_thinking_before_typed_dispatch(monkeypatch):
    captured = []

    async def stream(_self, req):
        captured.append(req)
        yield StreamFailed(
            ErrorCode.OVERLOADED, FailurePhase.BEFORE_TEXT, RetryDisposition.DO_NOT_RETRY, KeyDisposition.UNCHANGED
        )

    monkeypatch.setattr(ProviderRouter, "stream", stream)
    await ProviderRouter().get_response(MODEL, [{"role": "user", "parts": ["synthetic"]}], thinking_level="high")
    assert captured[0].thinking_level is None


@pytest.mark.parametrize("value", [None, 0, 1, "true"])
def test_openai_model_default_provenance_is_a_strict_boolean(value):
    with pytest.raises(TypeError, match="openai_uses_model_default"):
        request(openai_uses_model_default=value)


async def test_grounding_images_and_model_history_are_preserved(transport):
    install, calls = transport
    stream = install(
        [
            frame("response.output_text.delta", delta="supported answer"),
            completed(
                output=[
                    {"type": "web_search_call", "status": "completed", "action": {"query": "synthetic query"}},
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "annotations": [
                                    {
                                        "type": "url_citation",
                                        "url": "https://example.org/source",
                                        "title": "Synthetic source",
                                    },
                                ],
                            }
                        ],
                    },
                ]
            ),
        ]
    )
    req = GenerationRequest(
        models=(MODEL,),
        turns=(
            PromptTurn(PromptRole.MODEL, (TextPart("earlier answer"),)),
            PromptTurn(PromptRole.USER, (TextPart("question"), ImagePart(b"synthetic-png", "image/png"))),
        ),
        grounding=GroundingMode.PROVIDER_SEARCH_REQUIRED,
    )
    events = await collect(req)
    terminal = events[-1]
    assert isinstance(terminal, StreamCompleted)
    assert terminal.grounding.sources[0].url == "https://example.org/source"
    assert terminal.grounding.search_queries == ("synthetic query",)
    payload = json.loads(calls[0].content)
    assert payload["tool_choice"] == {"type": "web_search"}
    assert payload["input"][0]["role"] == "assistant"
    assert payload["input"][0]["content"] == [{"type": "output_text", "text": "earlier answer", "annotations": []}]
    assert payload["input"][1]["content"][1]["image_url"].startswith("data:image/png;base64,")
    assert stream.closed


@pytest.mark.parametrize("tier", [ServiceTier.DEFAULT, ServiceTier.FLEX])
@pytest.mark.parametrize("grounding", [GroundingMode.PROVIDER_SEARCH, GroundingMode.PROVIDER_SEARCH_REQUIRED])
async def test_quick_native_search_caps_sdk_tool_invocations(transport, tier, grounding):
    install, calls = transport
    stream = install(
        [
            frame("response.output_text.delta", delta="synthetic search answer"),
            completed(
                service_tier=tier.value,
                output=[
                    {
                        "type": "web_search_call",
                        "status": "completed",
                        "action": {"type": "search", "query": "synthetic query"},
                    }
                ],
            ),
        ]
    )
    events = await collect(request(workload=Workload.QUICK_SEARCH, grounding=grounding, service_tier=tier))
    assert isinstance(events[-1], StreamCompleted)
    payload = json.loads(calls[0].content)
    assert payload["max_tool_calls"] == 1
    assert payload["tools"] == [{"type": "web_search"}]
    assert payload["service_tier"] == tier.value
    assert payload["reasoning"] == {"effort": "none"}
    if grounding is GroundingMode.PROVIDER_SEARCH_REQUIRED:
        assert payload["tool_choice"] == {"type": "web_search"}
    else:
        assert "tool_choice" not in payload
    assert stream.closed


@pytest.mark.parametrize(
    "workload,grounding",
    [
        (Workload.INTERACTIVE, GroundingMode.NONE),
        (Workload.INLINE, GroundingMode.PROVIDER_SEARCH),
        (Workload.QUICK_SEARCH, GroundingMode.NONE),
        (Workload.QUICK_SEARCH, GroundingMode.PROVIDED_CONTEXT),
    ],
)
async def test_tool_invocation_cap_skips_other_workloads_and_modes(workload, grounding):
    payload = await openai.responses_payload(request(workload=workload, grounding=grounding), MODEL)
    assert "max_tool_calls" not in payload


@pytest.mark.parametrize(
    "chunks,code",
    [
        ([b"data: broken\n\n"], ErrorCode.INVALID_RESPONSE),
        ([frame("response.created", response={})], ErrorCode.INVALID_RESPONSE),
        ([completed()], ErrorCode.EMPTY_RESPONSE),
        ([frame("response.incomplete", response={"status": "incomplete"})], ErrorCode.INVALID_RESPONSE),
        ([frame("response.output_text.delta", delta=42)], ErrorCode.INVALID_RESPONSE),
        ([frame("response.failed", response={"error": {"code": "rate_limit_exceeded"}})], ErrorCode.RATE_LIMIT),
        ([b"data: {}"], ErrorCode.INVALID_RESPONSE),
    ],
)
async def test_protocol_failures_are_terminal_and_close(transport, chunks, code):
    install, _ = transport
    stream = install(chunks)
    events = await collect()
    assert len(events) == 1
    assert isinstance(events[0], StreamFailed)
    assert events[0].code is code
    assert stream.closed


@pytest.mark.parametrize(
    "status,error_code,expected,key",
    [
        (401, None, ErrorCode.INVALID_KEY, KeyDisposition.INVALID),
        (429, "rate_limit_exceeded", ErrorCode.RATE_LIMIT, KeyDisposition.RATE_LIMITED),
        (429, "insufficient_quota", ErrorCode.QUOTA_EXCEEDED, KeyDisposition.EXHAUSTED),
        (400, None, ErrorCode.INVALID_REQUEST, KeyDisposition.UNCHANGED),
        (503, None, ErrorCode.OVERLOADED, KeyDisposition.TRANSIENT_FAILURE),
    ],
)
async def test_http_errors_are_classified_without_body_disclosure(transport, status, error_code, expected, key):
    install, _ = transport
    stream = install(
        [json.dumps({"error": {"code": error_code, "message": "sensitive synthetic body"}}).encode()], status=status
    )
    failure = (await collect())[0]
    assert failure.code is expected
    assert failure.key is key
    assert "sensitive" not in failure.diagnostic
    assert stream.closed


async def test_first_visible_deadline_includes_continuous_metadata(transport, monkeypatch):
    install, _ = transport
    monkeypatch.setattr(GenerationRequest, "first_text_timeout_seconds", property(lambda self: 1.0))
    stream = install([frame("response.created", response={})] * 30, delay=0.05)
    events = await collect()
    assert events[0].code is ErrorCode.TIMEOUT
    assert events[0].phase is FailurePhase.BEFORE_TEXT
    assert stream.closed


@pytest.mark.parametrize("deliver_between_pulls", [False, True], ids=["waiting-for-provider", "consumer-delivery"])
async def test_overall_deadline_survives_visible_text(transport, monkeypatch, deliver_between_pulls):
    install, _ = transport
    install([frame("response.output_text.delta", delta="warm"), completed()])
    assert isinstance((await collect())[-1], StreamCompleted)

    timeout = 0.5
    monkeypatch.setattr(GenerationRequest, "provider_timeout_seconds", property(lambda self: timeout))
    stream = install([frame("response.output_text.delta", delta="answer")], block=True)

    async with aclosing(openai.OpenAIProvider("synthetic").stream(request(), model_name=MODEL)) as events:
        assert await anext(events) == TextDelta("answer")
        if deliver_between_pulls:
            await asyncio.sleep(timeout)
        failure = await anext(events)
        assert isinstance(failure, StreamFailed)
        assert failure.code is ErrorCode.TIMEOUT
        assert failure.phase is FailurePhase.AFTER_TEXT
        assert failure.retry is RetryDisposition.DO_NOT_RETRY
        assert failure.key is KeyDisposition.UNCHANGED
        with pytest.raises(StopAsyncIteration):
            await anext(events)

    assert stream.closed


async def test_owner_cancel_and_early_close_release_http_stream(transport):
    install, _ = transport
    stream = install([], block=True)
    task = asyncio.create_task(collect())
    await stream.waiting.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stream.closed
    stream = install([frame("response.output_text.delta", delta="answer")], block=True)
    async with aclosing(openai.OpenAIProvider("synthetic").stream(request(), model_name=MODEL)) as events:
        assert await anext(events) == TextDelta("answer")
    assert stream.closed


def block_transport_close(monkeypatch, stream):
    close_started = asyncio.Event()

    async def close():
        close_started.set()
        await asyncio.Event().wait()

    close_stream = AsyncMock(side_effect=close)
    monkeypatch.setattr(stream, "aclose", close_stream)
    return close_stream, close_started


@pytest.mark.parametrize("visible", [False, True])
async def test_blocked_transport_close_cannot_extend_the_active_deadline(transport, monkeypatch, visible):
    install, _ = transport
    monkeypatch.setattr(GenerationRequest, "first_text_timeout_seconds", property(lambda self: 1.0))
    monkeypatch.setattr(GenerationRequest, "provider_timeout_seconds", property(lambda self: 1.0 if visible else 10))
    stream = install([frame("response.output_text.delta", delta="answer")] if visible else [], block=True)
    close_stream, _ = block_transport_close(monkeypatch, stream)

    events = await asyncio.wait_for(collect(), timeout=3)

    close_stream.assert_awaited_once()
    assert events[:-1] == ([TextDelta("answer")] if visible else [])
    failure = events[-1]
    assert isinstance(failure, StreamFailed)
    assert failure.code is ErrorCode.TIMEOUT
    assert failure.phase is (FailurePhase.AFTER_TEXT if visible else FailurePhase.BEFORE_TEXT)


@pytest.mark.parametrize("interrupted_at", ["pending-read", "delivery", "teardown"])
async def test_blocked_transport_close_does_not_replace_owner_cancellation(transport, monkeypatch, interrupted_at):
    install, _ = transport
    monkeypatch.setattr(GenerationRequest, "provider_timeout_seconds", property(lambda self: 1.25))
    frames = [frame("response.output_text.delta", delta="answer")]
    if interrupted_at == "teardown":
        frames.append(completed())
    stream = install(frames, block=True)
    close_stream, close_started = block_transport_close(monkeypatch, stream)
    delivery_started = asyncio.Event()

    async def deliver():
        async with aclosing(openai.OpenAIProvider("synthetic").stream(request(), model_name=MODEL)) as events:
            assert await anext(events) == TextDelta("answer")
            delivery_started.set()
            await asyncio.Event().wait()

    owner = asyncio.create_task(deliver() if interrupted_at == "delivery" else collect())
    interrupted = {
        "pending-read": stream.waiting,
        "delivery": delivery_started,
        "teardown": close_started,
    }[interrupted_at]
    try:
        async with asyncio.timeout(3):
            await interrupted.wait()
            owner.cancel()
            with pytest.raises(asyncio.CancelledError):
                await owner
    finally:
        if not owner.done():
            owner.cancel()
        await asyncio.gather(owner, return_exceptions=True)

    close_stream.assert_awaited_once()


async def test_failure_after_text_never_retries_or_penalizes_key(transport):
    install, _ = transport
    install([frame("response.output_text.delta", delta="partial"), frame("error", error={"code": "invalid_api_key"})])
    events = await collect()
    assert events[-1].phase is FailurePhase.AFTER_TEXT
    assert events[-1].retry is RetryDisposition.DO_NOT_RETRY
    assert events[-1].key is KeyDisposition.UNCHANGED


async def test_unsupported_images_rejected_without_transport(transport):
    _, calls = transport
    req = GenerationRequest(
        models=(MODEL,), turns=(PromptTurn(PromptRole.USER, (ImagePart(b"file", "application/pdf"),)),)
    )
    assert (await collect(req))[0].code is ErrorCode.INVALID_REQUEST
    assert not calls


async def test_required_search_cannot_succeed_without_search(transport):
    install, _ = transport
    install([frame("response.output_text.delta", delta="answer"), completed()])
    events = await collect(request(grounding=GroundingMode.PROVIDER_SEARCH_REQUIRED))
    assert isinstance(events[-1], StreamFailed)
    assert events[-1].phase is FailurePhase.AFTER_TEXT


async def test_direct_key_pool_and_legacy_router_rotate_without_gemini(transport, monkeypatch):
    install, calls = transport
    agent_use_cases._openai_key_health.clear()
    monkeypatch.setattr(agent_use_cases, "_openai_key_cursor", 0)
    monkeypatch.setattr(
        agent_use_cases, "settings", SimpleNamespace(OPENAI_API_KEYS=["synthetic-one", "synthetic-two"])
    )
    monkeypatch.setattr(
        agent_use_cases, "get_available_gemini_key", AsyncMock(side_effect=AssertionError("Gemini fallback"))
    )
    monkeypatch.setattr(
        agent_use_cases, "get_available_openrouter_key", AsyncMock(side_effect=AssertionError("OpenRouter collision"))
    )
    try:
        install([frame("response.failed", response={"error": {"code": "invalid_api_key"}})])
        result, tokens = await ProviderRouter().get_response(MODEL, [{"role": "user", "parts": ["synthetic question"]}])
        assert extract_error_code(result) is ErrorCode.INVALID_KEY
        assert tokens is None
        assert len(calls) == 2
        assert len({call.headers["authorization"] for call in calls}) == 2
        assert len(agent_use_cases._openai_key_health) == 2
        key_hash = hashlib.sha256(b"synthetic-one").hexdigest()[:16]
        assert key_hash in agent_use_cases._openai_key_health
    finally:
        agent_use_cases._openai_key_health.clear()


def test_inline_budget_is_bounded_and_direct_reasoning_default_is_none():
    req = request(workload=Workload.INLINE)
    assert req.first_text_timeout_seconds == 6.0
    assert req.provider_timeout_seconds == 12.0


@pytest.mark.parametrize(
    "model,reasoning",
    [
        ("gpt-6-luna", {"effort": "none"}),
        ("gpt-6.1-terra", {"effort": "none"}),
        ("gpt-6.1-sol", {"effort": "low"}),
        ("gpt-4.1-mini", None),
        ("gpt-4o-mini", None),
    ],
)
async def test_model_reasoning_capabilities_are_explicit(model, reasoning):
    payload = await openai.responses_payload(request(), f"openai-direct/{model}")
    assert payload.get("reasoning") == reasoning


async def test_unsupported_model_and_legacy_search_fail_before_http(transport):
    _, calls = transport
    provider = openai.OpenAIProvider("synthetic")
    events = [event async for event in provider.stream(request(), model_name="openai-direct/unlisted")]
    assert events[0].code is ErrorCode.INVALID_REQUEST
    events = [
        event
        async for event in provider.stream(
            request(grounding=GroundingMode.PROVIDER_SEARCH), model_name="openai-direct/gpt-4o-mini"
        )
    ]
    assert events[0].code is ErrorCode.INVALID_REQUEST
    assert not calls


async def test_malformed_terminal_usage_fails_after_text(transport):
    install, _ = transport
    install([frame("response.output_text.delta", delta="partial"), completed(usage={"total_tokens": -1})])
    events = await collect()
    assert isinstance(events[-1], StreamFailed)
    assert events[-1].phase is FailurePhase.AFTER_TEXT
    assert events[-1].code is ErrorCode.INVALID_RESPONSE


async def test_paid_direct_route_rotates_sequentially_without_key_race(transport, monkeypatch):
    install, calls = transport
    install([frame("response.output_text.delta", delta="answer"), completed()])
    monkeypatch.setattr(agent_use_cases, "settings", SimpleNamespace(OPENAI_API_KEYS=["synthetic-a", "synthetic-b"]))
    req = GenerationRequest(models=(MODEL,), turns=request().turns, allow_deferred=False)
    assert req.allow_key_race
    events = [event async for event in ProviderRouter().stream(req)]
    assert isinstance(events[-1], StreamCompleted)
    assert len(calls) == 1


async def test_three_turn_chat_uses_responses_output_text_for_assistant(transport):
    install, calls = transport
    install([frame("response.output_text.delta", delta="final answer"), completed()])
    req = GenerationRequest(
        models=(MODEL,),
        turns=(
            PromptTurn(PromptRole.USER, (TextPart("first question"),)),
            PromptTurn(PromptRole.MODEL, (TextPart("first answer"),)),
            PromptTurn(PromptRole.USER, (TextPart("follow-up"),)),
        ),
    )
    assert isinstance((await collect(req))[-1], StreamCompleted)
    wire_turns = json.loads(calls[0].content)["input"]
    assert wire_turns == [
        {"role": "user", "content": [{"type": "input_text", "text": "first question"}]},
        {"role": "assistant", "content": [{"type": "output_text", "text": "first answer", "annotations": []}]},
        {"role": "user", "content": [{"type": "input_text", "text": "follow-up"}]},
    ]


@pytest.mark.parametrize(
    "chunks,status",
    [
        ([frame("response.output_text.delta", delta="answer"), completed()], 200),
        ([frame("response.failed", response={"error": {"code": "invalid_api_key"}})], 200),
        ([completed()], 200),
        ([frame("response.incomplete", response={"status": "incomplete"})], 200),
        ([b'{"error":{"code":"rate_limit_exceeded"}}'], 429),
    ],
)
async def test_http_cleanup_failure_cannot_publish_two_terminal_events(monkeypatch, chunks, status):
    class BrokenClose(Stream):
        async def aclose(self):
            self.closed = True
            raise httpx.ReadError("synthetic cleanup failure")

    stream = BrokenClose(chunks)

    async def handler(native_request):
        return httpx.Response(status, stream=stream)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        sdk = AsyncOpenAI(api_key="synthetic", max_retries=0, http_client=client)
        monkeypatch.setattr(openai, "_get_sdk_client", lambda api_key: sdk.with_options(api_key=api_key))
        events = await collect()
    terminals = [event for event in events if isinstance(event, (StreamFailed, StreamCompleted))]
    assert len(terminals) == 1
    assert isinstance(terminals[0], StreamFailed)
    assert terminals[0].code is ErrorCode.NETWORK
    assert stream.closed


async def test_sequential_key_rotation_shares_original_first_visible_deadline(monkeypatch):
    monkeypatch.setattr(GenerationRequest, "first_text_timeout_seconds", property(lambda self: 1.0))
    monkeypatch.setattr(agent_use_cases, "settings", SimpleNamespace(OPENAI_API_KEYS=["synthetic-c", "synthetic-d"]))
    streams = []

    async def handler(native_request):
        chunks = (
            [frame("response.failed", response={"error": {"code": "rate_limit_exceeded"}})]
            if not streams
            else [frame("response.output_text.delta", delta="too late"), completed()]
        )
        stream = Stream(chunks, delay=0.4 if not streams else 0.7)
        streams.append(stream)
        return httpx.Response(200, stream=stream)

    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            sdk = AsyncOpenAI(api_key="synthetic", max_retries=0, http_client=client)
            monkeypatch.setattr(openai, "_get_sdk_client", lambda api_key: sdk.with_options(api_key=api_key))
            events = [event async for event in ProviderRouter().stream(request())]
        assert len(streams) == 2
        assert not any(isinstance(event, TextDelta) for event in events)
        assert events[-1].code is ErrorCode.TIMEOUT
        assert all(stream.closed for stream in streams)
    finally:
        agent_use_cases._openai_key_health.clear()


class StructuredJudge(BaseModel):
    status: Literal["cold", "warm", "hot"]
    score: float = Field(ge=0.0, le=1.0)
    hint: str = Field(max_length=255)
    interpreted_domain: str | None = None
    ambiguity_flag: bool = False
    cached: bool = False


async def test_sdk_structured_stream_sends_strict_pydantic_schema(transport):
    install, calls = transport
    original_schema = StructuredJudge.model_json_schema()
    text = '{"status":"warm","score":0.5,"hint":"synthetic","interpreted_domain":null,"ambiguity_flag":false,"cached":false}'
    install([frame("response.output_text.delta", delta=text), completed()])
    events = await collect(request(response_schema=StructuredJudge))
    assert isinstance(events[-1], StreamCompleted)
    assert StructuredJudge.model_validate_json(events[0].text).status == "warm"
    wire_format = json.loads(calls[0].content)["text"]["format"]
    assert wire_format["type"] == "json_schema"
    assert wire_format["name"] == "StructuredJudge"
    assert wire_format["strict"] is True
    assert wire_format["schema"]["additionalProperties"] is False
    assert set(wire_format["schema"]["required"]) == set(wire_format["schema"]["properties"])
    assert StructuredJudge.model_json_schema() == original_schema


async def test_sdk_schema_rejects_prose_after_text_with_one_failure(transport):
    install, _ = transport
    install([frame("response.output_text.delta", delta="plain prose"), completed()])
    events = await collect(request(response_schema=StructuredJudge))
    assert events[0] == TextDelta("plain prose")
    assert len(events) == 2
    assert isinstance(events[-1], StreamFailed)
    assert events[-1].code is ErrorCode.INVALID_RESPONSE
    assert events[-1].phase is FailurePhase.AFTER_TEXT
    assert events[-1].retry is RetryDisposition.DO_NOT_RETRY


def test_schema_contract_requires_pydantic_model_class():
    with pytest.raises(TypeError, match="Pydantic model class"):
        request(response_schema={"type": "object"})


async def test_sdk_client_pool_disables_retries_pins_origin_and_closes(monkeypatch):
    monkeypatch.setenv("OPENAI_BASE_URL", "https://offline.invalid/not-direct")
    monkeypatch.setattr(openai, "_sdk_clients", {})
    first = openai._get_sdk_client("synthetic-one")
    second = openai._get_sdk_client("synthetic-two")
    assert openai._get_sdk_client("synthetic-one") is first
    assert first.max_retries == second.max_retries == 0
    assert str(first.base_url) == "https://api.openai.com/v1/"
    await openai.close_http_clients()
    assert first.is_closed() and second.is_closed()
    assert not openai._sdk_clients


@pytest.mark.parametrize("tier", [ServiceTier.DEFAULT, ServiceTier.FLEX])
async def test_sdk_explicit_service_tier_and_actual_tier_are_distinct(transport, tier):
    install, calls = transport
    install([frame("response.output_text.delta", delta="answer"), completed(service_tier="priority")])
    terminal = (await collect(request(service_tier=tier)))[-1]
    assert isinstance(terminal, StreamCompleted)
    assert json.loads(calls[0].content)["service_tier"] == tier.value
    assert terminal.route.requested_service_tier is tier
    assert terminal.route.actual_service_tier == "priority"


@pytest.mark.parametrize("workload", [Workload.INTERACTIVE, Workload.QUICK_SEARCH])
def test_flex_has_fifteen_second_first_visible_budget(workload):
    assert request(service_tier=ServiceTier.FLEX, workload=workload).first_text_timeout_seconds == 15.0
    assert request(service_tier=ServiceTier.FLEX, workload=workload).provider_timeout_seconds == 120.0


@pytest.mark.parametrize(
    "level,effort",
    [
        (None, "none"),
        (ThinkingLevel.OFF, "none"),
        (ThinkingLevel.LOW, "low"),
        (ThinkingLevel.MEDIUM, "medium"),
        (ThinkingLevel.HIGH, "high"),
    ],
)
@pytest.mark.parametrize("tier", [ServiceTier.DEFAULT, ServiceTier.FLEX])
async def test_service_tier_never_changes_explicit_or_default_thinking(level, effort, tier):
    payload = await openai.responses_payload(request(service_tier=tier, thinking_level=level), MODEL)
    assert payload["reasoning"] == {"effort": effort}
    assert payload["service_tier"] == tier.value


@pytest.mark.parametrize("status", [200, 429])
@pytest.mark.parametrize("error_field", ["code", "type"])
async def test_flex_capacity_failure_preserves_key_for_standard_recovery(transport, monkeypatch, status, error_field):
    install, calls = transport
    chunks = (
        [frame("response.failed", response={"error": {"code": None, error_field: "resource_unavailable"}})]
        if status == 200
        else [
            json.dumps(
                {"error": {"code": None, error_field: "resource_unavailable", "message": "private body"}}
            ).encode()
        ]
    )
    stream = install(chunks, status=status)
    monkeypatch.setattr(
        agent_use_cases, "settings", SimpleNamespace(OPENAI_API_KEYS=["synthetic-one", "synthetic-two"])
    )
    suspend = Mock()
    monkeypatch.setattr(agent_use_cases, "suspend_openai_key", suspend)
    monkeypatch.setattr(
        agent_use_cases, "get_available_gemini_key", AsyncMock(side_effect=AssertionError("Gemini fallback"))
    )
    before = dict(agent_use_cases._openai_key_health)
    events = await collect(request(service_tier=ServiceTier.FLEX))
    assert len(events) == len(calls) == 1
    failure = events[0]
    assert failure.code is ErrorCode.OVERLOADED
    assert failure.retry is RetryDisposition.RETRY_LATER
    assert failure.key is KeyDisposition.UNCHANGED
    assert failure.route.requested_service_tier is ServiceTier.FLEX
    assert failure.route.actual_service_tier is None
    assert "private body" not in failure.diagnostic
    assert agent_use_cases._openai_key_health == before
    suspend.assert_not_called()
    assert stream.closed


async def test_actual_tier_from_created_survives_missing_completed_tier(transport):
    install, _ = transport
    install(
        [
            frame(
                "response.created",
                response={"id": "resp_test", "status": "in_progress", "output": [], "service_tier": "flex"},
            ),
            frame("response.output_text.delta", delta="answer"),
            completed(),
        ]
    )
    terminal = (await collect(request(service_tier=ServiceTier.FLEX)))[-1]
    assert isinstance(terminal, StreamCompleted)
    assert terminal.route.requested_service_tier is ServiceTier.FLEX
    assert terminal.route.actual_service_tier == "flex"


async def test_router_uses_one_flex_deadline_despite_metadata(transport, monkeypatch):
    from app.providers import router as router_module

    install, calls = transport
    stream = install([b": keepalive\n\n"] * 50, delay=0.02)
    real_deadline = router_module._deadline_after
    budgets = []

    def accelerated_deadline(seconds):
        budgets.append(seconds)
        return real_deadline(0.06 if seconds in {15.0, 20.0} else seconds)

    monkeypatch.setattr(router_module, "_deadline_after", accelerated_deadline)
    monkeypatch.setattr(
        agent_use_cases, "settings", SimpleNamespace(OPENAI_API_KEYS=["synthetic-one", "synthetic-two"])
    )
    events = [event async for event in ProviderRouter().stream(request(service_tier=ServiceTier.FLEX))]
    assert events[-1].code is ErrorCode.TIMEOUT
    assert events[-1].phase is FailurePhase.BEFORE_TEXT
    assert budgets.count(15.0) == 1
    assert budgets.count(20.0) == 1
    assert len(calls) == 2
    assert stream.closed


@pytest.fixture
async def tier_transport(monkeypatch):
    clients = []

    def install(
        flex_chunks,
        standard_chunks,
        *,
        flex_status=200,
        standard_status=200,
        flex_delay=0,
        standard_block=False,
        search_chunks=None,
        expert_chunks=None,
    ):
        calls, streams = [], []

        async def handler(native_request):
            payload = json.loads(native_request.content)
            calls.append(payload)
            is_flex = payload["service_tier"] == "flex"
            if is_flex and isinstance(flex_chunks, Exception):
                raise flex_chunks
            chunks = flex_chunks if is_flex else standard_chunks
            if expert_chunks is not None and payload["model"] == "gpt-6.1-terra":
                chunks = expert_chunks
            if search_chunks is not None and payload.get("tools"):
                chunks = search_chunks
            stream = Stream(
                chunks,
                delay=flex_delay if is_flex else 0,
                block=standard_block and not is_flex,
            )
            streams.append(stream)
            return httpx.Response(
                flex_status if is_flex else standard_status,
                stream=stream,
                headers={"content-type": "text/event-stream"},
            )

        client = AsyncOpenAI(
            api_key="synthetic", max_retries=0, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
        )
        clients.append(client)
        monkeypatch.setattr(openai, "_get_sdk_client", lambda api_key: client.with_options(api_key=api_key))
        monkeypatch.setattr(agent_use_cases, "settings", SimpleNamespace(OPENAI_API_KEYS=["synthetic-one"]))
        monkeypatch.setattr(agent_use_cases, "_openai_key_health", {})
        monkeypatch.setattr(
            agent_use_cases, "get_available_gemini_key", AsyncMock(side_effect=AssertionError("Gemini fallback"))
        )
        return calls, streams

    yield install
    for client in clients:
        await client.close()


@pytest.mark.parametrize("tier,effort", [("default", "high"), ("flex", "medium")])
async def test_inline_settings_reach_openai_wire(tier_transport, monkeypatch, tier, effort):
    from app.handlers import inline
    from app.runtime_settings.lifecycle import runtime_settings_scope
    from app.runtime_settings.store import SettingsSnapshot

    chunks = [frame("response.output_text.delta", delta="Fast answer"), completed()]
    calls, _ = tier_transport(chunks, chunks)
    monkeypatch.setattr("app.providers.router.get_provider_router", ProviderRouter)
    monkeypatch.setattr(inline, "get_global_setting", AsyncMock(return_value="off"))
    policy = {"models": [MODEL], "service_tier": tier, "reasoning_effort": effort}
    async with runtime_settings_scope(SettingsSnapshot(19, {"process:inline": policy})):
        text, _ = await inline._stream_inline_fast("gemini-user-model", [{"parts": ["Prompt"]}], None, 42)

    assert text == "Fast answer"
    assert len(calls) == 1
    assert calls[0]["model"] == MODEL.removeprefix("openai-direct/")
    assert calls[0]["service_tier"] == tier
    assert calls[0]["reasoning"] == {"effort": effort}


@pytest.mark.parametrize("process_id", ["roles.generate", "roles.edit"])
@pytest.mark.parametrize("tier,effort", [("default", None), ("flex", "high")])
async def test_role_instruction_settings_reach_openai_wire(tier_transport, monkeypatch, process_id, tier, effort):
    from app import state
    from app.handlers import msg_roles
    from app.runtime_settings.lifecycle import runtime_settings_scope
    from app.runtime_settings.store import SettingsSnapshot
    from tests.interaction_fakes import install_private_interaction_fakes

    install_private_interaction_fakes(monkeypatch)
    monkeypatch.setattr("app.providers.get_provider_router", ProviderRouter)
    monkeypatch.setattr("app.state._schedule_persist", lambda _: None)
    monkeypatch.setattr(msg_roles, "get_user_chat", AsyncMock(return_value=SimpleNamespace(model="gemini-user-model")))
    user_id = 42
    user_state = state.get_user_state(user_id)
    user_state._loaded_from_db = True
    user_state.awaiting_custom_role_input = True
    text = "Build a science teacher"
    progress = SimpleNamespace(message_id=101, edit_text=AsyncMock())
    update = SimpleNamespace(message=SimpleNamespace(text=text, reply_text=AsyncMock(return_value=progress)))
    context = SimpleNamespace(user_data={"edit_prompt_ai_role_id": 17, "edit_prompt_ai_current": "Old instruction"})
    answer = (
        '{"title":"Science Teacher","purpose":"Teach science","prompt":"Use experiments","style":[]}'
        if process_id == "roles.generate"
        else "Use experiments to teach science"
    )
    chunks = [frame("response.output_text.delta", delta=answer), completed()]
    calls, _ = tier_transport(chunks, chunks)
    policy = {"models": [MODEL], "service_tier": tier, "reasoning_effort": effort}

    async with runtime_settings_scope(SettingsSnapshot(19, {f"process:{process_id}": policy})):
        if process_id == "roles.generate":
            assert await msg_roles.handle_custom_role_generation(update, context, user_id, user_id, text)
            assert state.get_generated_role(user_id)["prompt"] == "Use experiments"
        else:
            assert await msg_roles.handle_edit_prompt(update, context, user_id)
            assert context.user_data["edit_prompt_ai_preview"] == answer

    assert len(calls) == 1
    assert calls[0]["model"] == MODEL.removeprefix("openai-direct/")
    assert calls[0]["service_tier"] == tier
    assert calls[0]["reasoning"] == {"effort": effort or "none"}


async def test_role_flex_uses_configured_models_without_switching_tiers(tier_transport):
    from app.process_policies import execute_text_process
    from app.runtime_settings.lifecycle import runtime_settings_scope
    from app.runtime_settings.store import SettingsSnapshot

    calls, _ = tier_transport(
        [frame("response.failed", response={"error": {"code": "resource_unavailable"}})],
        [frame("response.output_text.delta", delta="Unexpected Standard answer"), completed()],
    )
    backup = "openai-direct/gpt-6-luna"
    policy = {"models": [MODEL, backup], "service_tier": "flex", "reasoning_effort": "medium"}
    async with runtime_settings_scope(SettingsSnapshot(19, {"process:roles.generate": policy})):
        with pytest.raises(RuntimeError, match="Configured model plan did not complete"):
            await execute_text_process(
                "roles.generate", ("gemini-user-model",), [{"parts": ["Prompt"]}], router=ProviderRouter()
            )

    assert [(call["model"], call["service_tier"], call["reasoning"]["effort"]) for call in calls] == [
        ("gpt-6.1-terra", "flex", "medium"),
        ("gpt-6-luna", "flex", "medium"),
    ]


@pytest.mark.parametrize("workload", [Workload.INTERACTIVE, Workload.QUICK_SEARCH])
@pytest.mark.parametrize("failure", ["resource_unavailable", "server_error", "http_503", "network", "timeout"])
async def test_flex_transient_failure_recovers_once_on_standard(tier_transport, monkeypatch, workload, failure):
    flex_chunks = [frame("response.failed", response={"error": {"code": failure}})]
    flex_status, flex_delay = 200, 0
    if failure == "http_503":
        flex_status = 503
        flex_chunks = [json.dumps({"error": {"code": "server_error", "message": "private body"}}).encode()]
    elif failure == "network":
        flex_chunks = httpx.ConnectError("synthetic connection failure")
    elif failure == "timeout":
        flex_chunks, flex_delay = [b": metadata\n\n"] * 20, 0.01
        original = GenerationRequest.first_text_timeout_seconds.fget
        monkeypatch.setattr(
            GenerationRequest,
            "first_text_timeout_seconds",
            property(lambda self: 0.025 if self.service_tier is ServiceTier.FLEX else original(self)),
        )
    calls, streams = tier_transport(
        flex_chunks,
        [frame("response.output_text.delta", delta="Recovered"), completed(service_tier="default")],
        flex_status=flex_status,
        flex_delay=flex_delay,
    )
    suspend = Mock()
    monkeypatch.setattr(agent_use_cases, "suspend_openai_key", suspend)
    captured = []
    monkeypatch.setattr("app.observability.events.emit", lambda event, **fields: captured.append((event, fields)))
    req = request(service_tier=ServiceTier.FLEX, workload=workload, thinking_level=ThinkingLevel.LOW)
    events = [event async for event in ProviderRouter().stream(req)]

    assert [payload["service_tier"] for payload in calls] == ["flex", "default"]
    assert calls[1] == {**calls[0], "service_tier": "default"}
    assert events[0] == TextDelta("Recovered")
    assert len(events) == 2 and isinstance(events[-1], StreamCompleted)
    assert events[-1].route.requested_service_tier is ServiceTier.DEFAULT
    assert events[-1].route.actual_service_tier == "default"
    assert req.service_tier is ServiceTier.FLEX
    assert all(stream.closed for stream in streams)
    suspend.assert_not_called()
    fallback_events = [fields for event, fields in captured if event == "provider.service_tier_fallback"]
    assert len(fallback_events) == 1
    assert fallback_events[0]["requested_service_tier"] == "flex"
    assert fallback_events[0]["fallback_service_tier"] == "default"


@pytest.mark.parametrize("ending", ["WS] Текст", "ED_WEB]", "ED_WEB ]\n[SUGGESTIONS: Дальше | Ещё]"])
async def test_chat_can_request_a_single_web_check_before_any_visible_text(tier_transport, monkeypatch, ending):
    from app.providers.stream_types import RequestScope

    router = ProviderRouter()
    need_search = ending.startswith("ED_WEB")
    admission = AsyncMock(return_value=True)
    monkeypatch.setattr(router._rate_limiter, "check_rate_limit", admission)
    calls, streams = tier_transport(
        [
            frame("response.output_text.delta", delta="[NE"),
            frame("response.output_text.delta", delta=ending),
            completed(),
        ],
        [],
        search_chunks=[
            frame("response.output_text.delta", delta="Проверенный ответ"),
            completed(
                output=[
                    {"type": "web_search_call", "status": "completed", "action": {"type": "search", "query": "test"}}
                ]
            ),
        ],
    )
    req = request(
        scope=RequestScope(user_id=7, chat_id=7),
        system_instruction="use knowledge",
        search_fallback_instruction="use search",
        service_tier=ServiceTier.FLEX,
    )
    events = [event async for event in router.stream(req)]
    assert "tools" not in calls[0]
    assert len(calls) == (2 if need_search else 1)
    if need_search:
        assert calls[1]["tools"] == [{"type": "web_search"}]
        assert calls[1]["tool_choice"] == {"type": "web_search"}
        assert calls[1]["max_tool_calls"] == 1
        assert calls[1]["instructions"] == "use search"
        assert calls[0]["input"] == calls[1]["input"]
    assert events[:-1] == [TextDelta("Проверенный ответ" if need_search else "[NEWS] Текст")]
    assert isinstance(events[-1], StreamCompleted)
    assert all(stream.closed for stream in streams)
    admission.assert_awaited_once_with(7)


@pytest.mark.parametrize(
    "query, answer, retry",
    [
        (
            "Альвенто это",
            "Возможно, вы имеете в виду Альвенто как название лекарства. "
            "По одному названию нельзя надёжно определить препарат. Проверьте на упаковке действующее вещество.",
            True,
        ),
        ("alvento eto", "Это может быть бренд или компания. Где вы встретили это название?", True),
        ("alvento eto", "Мне неизвестен этот бренд. Где вы встретили это название?", True),
        ("Кто такой Питер Спилберк?", "Без контекста точно определить нельзя. Уточните имя.", True),
        ("Альвенто это", "Вероятно, это название препарата X. Действующее вещество — Y. Сверьте упаковку.", False),
        ("Питер Спилберк", "Вероятно, речь о Стивене Спилберге, режиссёре «Челюстей».", False),
        ("Привет", "Где вы встретили это название?", False),
        ("Переведи: I don't know the answer", "Я не знаю ответа", False),
        ("Альвенто это", "Без контекста сложно сказать. " + "Подробности. " * 40, False),
        ("Альвенто это", "Это препарат с действующим веществом X. По названию нельзя подтвердить состав.", False),
    ],
)
async def test_short_identification_rechecks_only_unanswered_questions(tier_transport, query, answer, retry):
    calls, streams = tier_transport(
        [
            frame("response.output_text.delta", delta=answer[:10]),
            frame("response.output_text.delta", delta=answer[10:]),
            completed(),
        ],
        [],
        search_chunks=[
            frame("response.output_text.delta", delta="Проверенный ответ"),
            completed(output=[{"type": "web_search_call", "status": "completed"}]),
        ],
    )
    req = GenerationRequest(
        models=(MODEL,),
        turns=(PromptTurn(PromptRole.USER, (TextPart(query),)),),
        allow_deferred=False,
        allow_key_race=False,
        search_fallback_instruction="use search",
        service_tier=ServiceTier.FLEX,
    )
    events = [event async for event in ProviderRouter().stream(req)]
    assert len(calls) == (2 if retry else 1)
    assert "tools" not in calls[0]
    if retry:
        assert calls[1]["tool_choice"] == {"type": "web_search"}
    assert "".join(e.text for e in events if isinstance(e, TextDelta)) == ("Проверенный ответ" if retry else answer)
    assert isinstance(events[-1], StreamCompleted)
    assert all(stream.closed for stream in streams)


@pytest.mark.parametrize(
    "first,second,expected",
    [
        ("Ответ Luna", "", ["luna"]),
        ("[NEED_WEB]", "Ответ Terra", ["luna", "terra"]),
        ("По одному названию нельзя определить препарат.", "Ответ Terra", ["luna", "terra"]),
        ("[NEED_WEB]", "[NEED_WEB]", ["luna", "terra", "luna"]),
        ("[NEED_WEB]", "Без контекста сложно сказать.", ["luna", "terra", "luna"]),
    ],
)
async def test_luna_terra_web_owns_one_visible_answer(tier_transport, monkeypatch, first, second, expected):
    from app.providers.stream_types import RequestScope

    def answer(text):
        return [frame("response.output_text.delta", delta=text), completed()]

    calls, streams = tier_transport(
        answer(first),
        [],
        expert_chunks=answer(second),
        search_chunks=[
            frame("response.output_text.delta", delta="Ответ Web"),
            completed(output=[{"type": "web_search_call", "status": "completed"}]),
        ],
    )
    router = ProviderRouter()
    admission = AsyncMock(return_value=True)
    monkeypatch.setattr(router._rate_limiter, "check_rate_limit", admission)
    expert = GenerationRequest(
        models=(MODEL,),
        turns=(PromptTurn(PromptRole.USER, (TextPart("Альвенто это"),)),),
        scope=RequestScope(user_id=7, chat_id=7),
        service_tier=ServiceTier.FLEX,
        thinking_level=ThinkingLevel.LOW,
        allow_deferred=False,
    )
    req = replace(
        expert,
        models=("openai-direct/gpt-6-luna",),
        thinking_level=ThinkingLevel.MEDIUM,
        search_fallback_instruction="web",
        knowledge_fallback=expert,
    )
    events = [event async for event in router.stream(req)]
    assert [p["model"].split("-")[-1] for p in calls] == expected
    assert [p["reasoning"]["effort"] for p in calls] == ["medium", "low", "medium"][: len(expected)]
    assert all(p["input"] == calls[0]["input"] for p in calls)
    assert not any("tools" in p for p in calls[:2])
    if len(expected) == 3:
        assert calls[-1]["tool_choice"] == {"type": "web_search"}
    assert events[:-1] == [TextDelta([first, second, "Ответ Web"][len(expected) - 1])]
    assert isinstance(events[-1], StreamCompleted)
    assert all(stream.closed for stream in streams)
    admission.assert_awaited_once_with(7)


@pytest.mark.parametrize("offline,transient", [(True, False), (False, True), (False, False)])
async def test_chat_uses_expert_for_a_gap_or_transient_failure_without_repeating_admission(
    monkeypatch, offline, transient
):
    from app.providers.stream_types import FinishReason, GroundingReport, RouteUsed, TokenUsage

    router = ProviderRouter()
    calls = []
    expert = request(thinking_level=ThinkingLevel.LOW)
    primary = replace(
        expert,
        models=("openai-direct/gpt-6-luna",),
        knowledge_fallback=expert,
        search_fallback_instruction=None if offline else "search",
    )

    async def attempt(req, *, check_rate_limit):
        calls.append((req.models, req.grounding, check_rate_limit))
        if check_rate_limit and transient:
            yield StreamFailed(
                ErrorCode.TIMEOUT,
                FailurePhase.BEFORE_TEXT,
                RetryDisposition.DO_NOT_RETRY,
                KeyDisposition.UNCHANGED,
                "timeout",
            )
            return
        if check_rate_limit:
            yield TextDelta("Я не")
            yield TextDelta(" знаю ответа на этот вопрос.")
        else:
            yield TextDelta("Ответ эксперта")
        yield StreamCompleted(
            FinishReason.from_raw("stop"), TokenUsage(), GroundingReport(), RouteUsed(ProviderKind.OPENAI, MODEL, MODEL)
        )

    monkeypatch.setattr(router, "_stream_answer", attempt)
    events = [event async for event in router.stream(primary)]
    assert events[:-1] == [TextDelta("Ответ эксперта")]
    assert calls == [(primary.models, GroundingMode.NONE, True), (expert.models, GroundingMode.NONE, False)]


async def test_failed_search_signal_never_reaches_chat_or_starts_web_request(tier_transport):
    calls, streams = tier_transport(
        [
            frame("response.output_text.delta", delta="[ NEED_WEB ]"),
            frame("response.failed", response={"error": {"code": "server_error"}}),
        ],
        [],
    )
    req = request(search_fallback_instruction="verify", service_tier=ServiceTier.FLEX)
    events = [event async for event in ProviderRouter().stream(req)]
    assert len(events) == 1 and isinstance(events[0], StreamFailed)
    assert events[0].phase is FailurePhase.BEFORE_TEXT
    assert len(calls) == 1 and streams[0].closed


async def test_flex_recovery_makes_only_one_standard_attempt_and_one_admission(tier_transport, monkeypatch):
    failed = [frame("response.failed", response={"error": {"code": "server_error"}})]
    calls, streams = tier_transport(failed, failed)
    monkeypatch.setattr(
        agent_use_cases, "settings", SimpleNamespace(OPENAI_API_KEYS=["synthetic-one", "synthetic-two"])
    )
    router = ProviderRouter()
    admission = AsyncMock(return_value=True)
    monkeypatch.setattr(router._rate_limiter, "check_rate_limit", admission)
    from app.providers.stream_types import RequestScope

    req = request(service_tier=ServiceTier.FLEX, scope=RequestScope(user_id=7, chat_id=7))
    events = [event async for event in router.stream(req)]

    assert [payload["service_tier"] for payload in calls] == ["flex", "default"]
    assert len(events) == 1 and isinstance(events[0], StreamFailed)
    assert events[0].code is ErrorCode.OVERLOADED
    assert events[0].route.requested_service_tier is ServiceTier.DEFAULT
    admission.assert_awaited_once_with(7)
    assert all(stream.closed for stream in streams)


@pytest.mark.parametrize("code", ["invalid_api_key", "insufficient_quota", "rate_limit_exceeded"])
async def test_flex_permanent_or_account_failure_does_not_retry_standard(tier_transport, code):
    calls, _ = tier_transport(
        [frame("response.failed", response={"error": {"code": code}})],
        [frame("response.output_text.delta", delta="unexpected"), completed()],
    )
    events = [event async for event in ProviderRouter().stream(request(service_tier=ServiceTier.FLEX))]
    assert len(events) == 1 and isinstance(events[0], StreamFailed)
    assert [payload["service_tier"] for payload in calls] == ["flex"]


async def test_flex_failure_after_text_does_not_restart_on_standard(tier_transport):
    calls, streams = tier_transport(
        [
            frame("response.output_text.delta", delta="Partial"),
            frame("response.failed", response={"error": {"code": "server_error"}}),
        ],
        [],
    )
    events = [event async for event in ProviderRouter().stream(request(service_tier=ServiceTier.FLEX))]
    assert events[0] == TextDelta("Partial")
    assert events[-1].phase is FailurePhase.AFTER_TEXT
    assert [payload["service_tier"] for payload in calls] == ["flex"]
    assert all(stream.closed for stream in streams)


async def test_cancellation_during_standard_recovery_closes_both_attempts(tier_transport):
    calls, streams = tier_transport(
        [frame("response.failed", response={"error": {"code": "resource_unavailable"}})],
        [],
        standard_block=True,
    )

    async def consume():
        return [event async for event in ProviderRouter().stream(request(service_tier=ServiceTier.FLEX))]

    task = asyncio.create_task(consume())
    try:
        async with asyncio.timeout(1):
            while len(streams) < 2 and not task.done():
                await asyncio.sleep(0)
            assert len(streams) == 2
            await streams[1].waiting.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert [payload["service_tier"] for payload in calls] == ["flex", "default"]
    assert all(stream.closed for stream in streams)


@pytest.mark.parametrize(
    "workload,grounding",
    [
        (Workload.QUICK_SEARCH, GroundingMode.PROVIDER_SEARCH_REQUIRED),
        (Workload.INTERACTIVE, GroundingMode.PROVIDER_SEARCH),
    ],
)
async def test_standard_recovery_preserves_native_search(tier_transport, workload, grounding):
    calls, streams = tier_transport(
        [frame("response.failed", response={"error": {"code": "resource_unavailable"}})],
        [
            frame("response.output_text.delta", delta="Search answer"),
            completed(
                service_tier="default",
                output=[
                    {
                        "type": "web_search_call",
                        "status": "completed",
                        "action": {"type": "search", "query": "synthetic query"},
                    }
                ],
            ),
        ],
    )
    req = request(
        service_tier=ServiceTier.FLEX,
        workload=workload,
        grounding=grounding,
        thinking_level=ThinkingLevel.LOW,
    )
    events = [event async for event in ProviderRouter().stream(req)]
    assert isinstance(events[-1], StreamCompleted)
    assert events[-1].grounding.search_queries == ("synthetic query",)
    assert calls[1] == {**calls[0], "service_tier": "default"}
    assert calls[1]["tools"] == [{"type": "web_search"}]
    if grounding is GroundingMode.PROVIDER_SEARCH_REQUIRED:
        assert calls[1]["tool_choice"] == {"type": "web_search"}
    else:
        assert "tool_choice" not in calls[1]
    assert calls[1]["max_tool_calls"] == 1
    assert all(stream.closed for stream in streams)


@pytest.mark.parametrize("success", [False, True])
async def test_successful_flex_and_invalid_requests_never_start_standard(tier_transport, success):
    chunks = (
        [frame("response.output_text.delta", delta="Flex answer"), completed(service_tier="flex")]
        if success
        else [json.dumps({"error": {"message": "synthetic invalid request"}}).encode()]
    )
    calls, streams = tier_transport(chunks, [], flex_status=200 if success else 400)
    events = [event async for event in ProviderRouter().stream(request(service_tier=ServiceTier.FLEX))]
    assert isinstance(events[-1], StreamCompleted if success else StreamFailed)
    if not success:
        assert events[-1].code is ErrorCode.INVALID_REQUEST
    assert [payload["service_tier"] for payload in calls] == ["flex"]
    assert all(stream.closed for stream in streams)


@pytest.mark.parametrize("native_code", ["resource_unavailable", "private synthetic error detail"])
async def test_response_failure_event_contains_only_allowlisted_provider_evidence(transport, monkeypatch, native_code):
    install, _ = transport
    install([frame("response.failed", response={"error": {"code": native_code, "message": "private response body"}})])
    captured = []
    monkeypatch.setattr(openai, "emit", lambda event, **fields: captured.append((event, fields)))
    await collect(request(service_tier=ServiceTier.FLEX))
    assert len(captured) == 1 and captured[0][0] == "provider.response_failed"
    evidence = captured[0][1]
    assert evidence["provider_error_code"] == (
        "resource_unavailable" if native_code == "resource_unavailable" else "unclassified"
    )
    assert evidence["key_suffix"] is None and evidence["key_fingerprint"]
    assert evidence["requested_service_tier"] == "flex"
    assert "fake-openai-test-key" not in repr(captured)
    assert "private" not in repr(captured)


async def test_flex_unsupported_model_rejected_before_transport(transport):
    _, calls = transport
    events = [
        event
        async for event in openai.OpenAIProvider("synthetic").stream(
            request(service_tier=ServiceTier.FLEX), model_name="openai-direct/gpt-4o-mini"
        )
    ]
    assert events[0].code is ErrorCode.INVALID_REQUEST
    assert not calls


async def test_request_factory_forwards_policy_tier_and_preserves_explicit_direct_request(monkeypatch):
    from app.providers.request_factory import generation_request_from_history

    policy = SimpleNamespace(
        models=(MODEL,), strategy="sequential", explicit=True, revision=7, service_tier=ServiceTier.FLEX
    )
    monkeypatch.setattr("app.process_policies.resolve_process", AsyncMock(return_value=policy))
    req = await generation_request_from_history(
        models=("gemini-original",), history=[{"parts": ["synthetic"]}], process_id="chat"
    )
    assert req.service_tier is ServiceTier.FLEX
    assert req.models == (MODEL,)
    assert req.allow_model_fallback is False
    req = await generation_request_from_history(
        models=(MODEL,), history=[{"parts": ["synthetic"]}], service_tier=ServiceTier.FLEX
    )
    assert req.service_tier is ServiceTier.FLEX
