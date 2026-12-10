"""The same typed history has two deliberately different native forms."""

import asyncio
import base64
import json
from contextlib import aclosing
from io import BytesIO

import httpx
import pytest
from PIL import Image

from app.providers import openrouter, typed_payloads
from app.providers.base import get_provider_for_model
from app.providers.stream_types import GenerationRequest, ImagePart, PromptRole, PromptTurn, StreamCompleted, TextPart


def _request(model, turns):
    return GenerationRequest(models=(model,), turns=tuple(turns), system_instruction="система & <инструкция>")


async def _build(request, messages):
    if messages:
        return (await typed_payloads.anthropic_messages_payload(request, api_model="fixture", max_tokens=100))[
            "messages"
        ]
    return await typed_payloads.openai_messages(request)


@pytest.mark.parametrize("messages", [False, True], ids=["chat", "messages"])
async def test_native_http_body_preserves_dialect_parts_and_failed_image(monkeypatch, messages):
    model = "opencode-go/minimax-m2.7" if messages else "org/model"
    buffer = BytesIO()
    Image.new("RGB", (2, 1), color=(3, 7, 11)).save(buffer, format="PNG")
    png = buffer.getvalue()
    encoded = base64.b64encode(png).decode("ascii")
    failed = ImagePart(b"unavailable", "image/png", needs_compression=True)
    turns = [
        PromptTurn(PromptRole.USER, (TextPart(" один "), TextPart("два"))),
        PromptTurn(PromptRole.MODEL, (failed,)),
        PromptTurn(PromptRole.USER, (TextPart("начало"), failed, ImagePart(png, "image/png"), TextPart("конец"))),
        PromptTurn(PromptRole.MODEL, (TextPart("да"), failed)),
    ]
    request = _request(model, turns)
    calls, bodies = [], []

    async def unavailable(data, **kwargs):
        calls.append(data)
        return None

    def respond(sent):
        bodies.append(json.loads(sent.content))
        if messages:
            data = b'event: content_block_delta\ndata: {"delta":{"type":"text_delta","text":"ok"}}\n\n'
        else:
            data = b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n'
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=data)

    monkeypatch.setattr(typed_payloads, "save_image_as_bytes", unavailable)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False) as client:
        monkeypatch.setattr(openrouter, "_openrouter_http_client", client)
        provider = get_provider_for_model(model, "fixture-key")
        async with aclosing(provider.stream(request, model_name=model)) as stream:
            assert isinstance([piece async for piece in stream][-1], StreamCompleted)
    assert calls == [b"unavailable"] * 3 and len(bodies) == 1
    body = bodies[0]
    prefix = " один \nдва" if messages else [{"type": "text", "text": " один "}, {"type": "text", "text": "два"}]
    picture = (
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": encoded}}
        if messages
        else {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{encoded}"}}
    )
    assert body["messages"] == ([] if messages else [{"role": "system", "content": request.system_instruction}]) + [
        {"role": "user", "content": prefix},
        {"role": "user", "content": [{"type": "text", "text": "начало"}, picture, {"type": "text", "text": "конец"}]},
        {"role": "assistant", "content": "да"},
    ]
    assert body.get("system") == (request.system_instruction if messages else None)
    assert body["stream"] is True and request.turns == tuple(turns)


@pytest.mark.parametrize("messages", [False, True], ids=["chat", "messages"])
@pytest.mark.parametrize("outcome", ["complete", "cancel", "error"])
async def test_parallel_image_work_preserves_order_and_task_ownership(monkeypatch, messages, outcome):
    starts, ends = asyncio.Queue(), asyncio.Queue()
    release = {key: asyncio.Event() for key in (b"A", b"B", b"C")}

    async def prepare(part):
        key = part.data
        starts.put_nowait(key)
        try:
            await release[key].wait()
            if outcome == "error" and key == b"B":
                raise OSError("codec failed")
            return key.decode(), part.mime_type
        finally:
            ends.put_nowait(key)

    monkeypatch.setattr(typed_payloads, "_base64_image", prepare)
    images = [ImagePart(key, "image/png") for key in release]
    request = _request(
        "fixture", [PromptTurn(PromptRole.USER, tuple(images[:2])), PromptTurn(PromptRole.MODEL, (images[2],))]
    )
    task = asyncio.create_task(_build(request, messages))
    try:
        assert [await asyncio.wait_for(starts.get(), 1) for _ in range(2)] == [b"A", b"B"]
        assert starts.empty()
        if outcome == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert {await asyncio.wait_for(ends.get(), 1) for _ in range(2)} == {b"A", b"B"}
        else:
            release[b"B"].set()
            assert await asyncio.wait_for(ends.get(), 1) == b"B"
            assert starts.empty()
            if outcome == "error":
                with pytest.raises(OSError, match="codec failed"):
                    await task
                assert ends.empty()
            release[b"A"].set()
            assert await asyncio.wait_for(ends.get(), 1) == b"A"
            if outcome == "complete":
                assert await asyncio.wait_for(starts.get(), 1) == b"C"
                release[b"C"].set()
                rows = await asyncio.wait_for(task, 1)
                blocks = rows[-2]["content"]
                values = [p["source"]["data"] if messages else p["image_url"]["url"].split(",")[1] for p in blocks]
                assert values == ["A", "B"]
            else:
                assert starts.empty()
    finally:
        for event in release.values():
            event.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("messages", [False, True], ids=["chat", "messages"])
async def test_text_only_work_does_not_suspend_or_change_native_string_contract(messages):
    class Text(str):
        pass

    turn_text = Text("Привет")
    request = _request("fixture", [PromptTurn(PromptRole.USER, (TextPart(turn_text),))])
    turn_passed = asyncio.Event()
    asyncio.get_running_loop().call_soon(turn_passed.set)
    rows = await _build(request, messages)
    assert not turn_passed.is_set()
    result = rows[-1]["content"]
    assert result == turn_text and type(result) is (str if messages else Text)
