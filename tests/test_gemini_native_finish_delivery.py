"""Telegram outcomes use the actual reason decoded by the pinned Google SDK."""

import json
from contextlib import asynccontextmanager

import httpx
import pytest
from google import genai
from google.genai import types
from google.oauth2.credentials import Credentials

from app.providers import gemini
from app.providers.stream_types import FinishKind, GenerationRequest, PromptRole, PromptTurn, StreamCompleted, TextPart
from app.response_delivery.coordinator import AIStreamCoordinator
from app.response_delivery.outcomes import CompleteDelivery, PartialDelivery
from app.response_delivery.presentation import FixedPresentation
from tests.test_response_coordinator import FakeSession

MODEL = "gemini-3.8-flash"
ANSWER = "Текст до остановки."


@asynccontextmanager
async def local_provider(monkeypatch, response, vertex=False):
    async with httpx.AsyncClient(transport=httpx.MockTransport(response), trust_env=False) as client:
        options = types.HttpOptions(httpx_async_client=client)
        if vertex:
            sdk = genai.Client(
                vertexai=True,
                project="fixture",
                location="us-central1",
                credentials=Credentials(token="fixture"),
                http_options=options,
            )
        else:
            sdk = genai.Client(api_key="fixture", http_options=options)
        monkeypatch.setattr(gemini, "get_cached_genai_client", lambda _key: sdk)
        monkeypatch.setattr(gemini, "get_vertex_client", lambda: sdk)
        try:
            yield gemini.VertexGeminiProvider() if vertex else gemini.GeminiProvider("fixture")
        finally:
            await sdk.aio.aclose()
            sdk.close()


@pytest.mark.parametrize("vertex", [False, True], ids=["gemini", "vertex"])
@pytest.mark.parametrize(
    ("reason", "kind", "notice"),
    [
        ("STOP", FinishKind.STOP, ""),
        ("MAX_TOKENS", FinishKind.MAX_TOKENS, "ограничения длины"),
        ("SAFETY", FinishKind.SAFETY, "фильтром безопасности"),
        ("RECITATION", FinishKind.RECITATION, "фильтром безопасности"),
        ("BLOCKLIST", FinishKind.SAFETY, "фильтром безопасности"),
        ("LANGUAGE", FinishKind.OTHER, ""),
        pytest.param(
            "LENGTH",
            FinishKind.OTHER,
            "",
            marks=pytest.mark.filterwarnings("ignore:LENGTH is not a valid FinishReason:UserWarning"),
        ),
        (None, FinishKind.OTHER, ""),
    ],
)
async def test_google_wire_reason_survives_unspecified_tail_and_reaches_telegram(
    monkeypatch, reason, kind, notice, vertex
):
    calls = []

    def response(request):
        calls.append(request.url.path)
        frames = [{"candidates": [{"content": {"role": "model", "parts": [{"text": ANSWER}]}}]}]
        if reason:
            frames.append({"candidates": [{"finishReason": reason}]})
        frames.append(
            {"candidates": [{"finishReason": "FINISH_REASON_UNSPECIFIED"}], "usageMetadata": {"totalTokenCount": 17}}
        )
        return httpx.Response(
            200,
            text="".join("data: " + json.dumps(f) + "\n\n" for f in frames),
            headers={"content-type": "text/event-stream"},
        )

    request = GenerationRequest(models=(MODEL,), turns=(PromptTurn(PromptRole.USER, (TextPart("fixture"),)),))
    session = FakeSession()
    async with local_provider(monkeypatch, response, vertex) as adapter:

        class LocalRoute:
            async def stream(self, request):
                async for event in adapter.stream(request, model_name=MODEL):
                    yield event

        outcome = await AIStreamCoordinator(LocalRoute(), session, feedback_delay=60).run(request, FixedPresentation())

    assert len(calls) == 1 and calls[0].endswith(":streamGenerateContent")
    if notice:
        assert isinstance(outcome, PartialDelivery) and notice in outcome.displayed_text
        terminal = outcome.terminal
    else:
        assert isinstance(outcome, CompleteDelivery) and outcome.displayed_text == ANSWER
        terminal = outcome.completion
    assert outcome.content_text == ANSWER and outcome.displayed_text == session.finalize_calls[0]["displayed_text"]
    assert isinstance(terminal, StreamCompleted)
    assert terminal.finish_reason.kind is kind and terminal.finish_reason.raw == (
        "FinishReason.LENGTH" if reason == "LENGTH" else reason
    )
    assert terminal.usage.total == 17


@pytest.mark.parametrize(
    ("reason", "visible"),
    [
        ("MAX_TOKENS", "максимальную длину"),
        ("SAFETY", "фильтром безопасности"),
        ("RECITATION", "совпадения с защищённым контентом"),
        ("LANGUAGE", "пустой ответ"),
    ],
)
async def test_empty_unary_response_explains_native_reason_without_claiming_success(monkeypatch, reason, visible):
    def response(request):
        assert request.url.path.endswith(":generateContent")
        return httpx.Response(200, json={"candidates": [{"finishReason": reason}]})

    async with local_provider(monkeypatch, response) as adapter:
        result = await adapter.get_response([{"role": "user", "parts": ["fixture"]}], model_name=MODEL)
    assert not result.success and result.error_message and visible in result.error_message
