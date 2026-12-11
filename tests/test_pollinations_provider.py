import json
from unittest.mock import AsyncMock

import httpx
import pytest

from app.providers import pollinations
from app.repos import provider_keys


@pytest.mark.asyncio
async def test_missing_key_stops_before_generation(monkeypatch):
    monkeypatch.setattr(provider_keys, "get_provider_key", AsyncMock(return_value=""))
    post = AsyncMock(return_value=pollinations.PollinationsResult(success=True))
    monkeypatch.setattr(pollinations.PollinationsProvider, "_try_post", post)
    result = await pollinations.PollinationsProvider().generate("cat")
    assert result.error_message == "unauthorized"
    post.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "error"),
    [(401, "unauthorized"), (403, "unauthorized"), (402, "paid_tier_required"), (None, "timeout"), (429, "http_429")],
)
async def test_generation_failure_never_retries_anonymously_or_changes_request(monkeypatch, status, error):
    monkeypatch.setattr(provider_keys, "get_provider_key", AsyncMock(return_value="test-key"))
    requests = []

    def respond(request):
        requests.append(request)
        if status is None:
            raise httpx.ReadTimeout("fixture timeout", request=request)
        return httpx.Response(status, json={})

    client = httpx.AsyncClient
    monkeypatch.setattr(
        pollinations.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw)
    )
    result = await pollinations.PollinationsProvider().generate("cat", model="qwen/qwen-image-3")
    assert result.error_message == error
    assert [(r.method, r.url.path) for r in requests] == [("POST", "/v1/images/generations")]
    assert requests[0].headers["authorization"] == "Bearer test-key"
    assert json.loads(requests[0].content) == {
        "model": "qwen/qwen-image-3",
        "prompt": "cat",
        "response_format": "b64_json",
        "seed": 0,
        "size": "1024x1024",
    }


@pytest.mark.asyncio
async def test_catalog_preserves_aliases_and_filters_video(monkeypatch):
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            json=[
                {
                    "name": "qwen/qwen-image",
                    "aliases": ["qwen-image"],
                    "publisher": "Qwen",
                    "output_modalities": ["image"],
                    "supported_endpoints": ["/v1/images/generations"],
                },
                {"name": "video/model", "output_modalities": ["video"]},
            ],
        )
    )
    original = httpx.AsyncClient
    monkeypatch.setattr(pollinations.httpx, "AsyncClient", lambda **kw: original(transport=transport, **kw))
    models = await pollinations.fetch_models("image")
    assert [m["id"] for m in models] == ["qwen/qwen-image"]
    assert models[0]["aliases"] == ["qwen-image"]
    assert models[0]["publisher"] == "Qwen"


@pytest.mark.asyncio
async def test_transcription_uses_authenticated_current_endpoint(monkeypatch):
    monkeypatch.setattr(provider_keys, "get_provider_key", AsyncMock(return_value="test-key"))
    requests = []

    def respond(request):
        requests.append(request)
        if request.url.path.endswith("transcriptions"):
            return httpx.Response(200, json={"text": "hello"})
        return httpx.Response(200, json={"choices": [{"message": {"content": "answer"}}]})

    original = httpx.AsyncClient
    monkeypatch.setattr(
        pollinations.httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(respond), **kw)
    )
    provider = pollinations.PollinationsProvider()
    assert await provider.transcribe_audio(b"audio") == "hello"
    assert [r.url.path for r in requests] == ["/v1/audio/transcriptions"]
    assert all(r.headers["Authorization"] == "Bearer test-key" for r in requests)
    assert all(r.url.host == "gen.pollinations.ai" for r in requests)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "error_code", "details_name", "message_prefix", "expected_error", "expected_kind"),
    [
        (400, "BAD_REQUEST", "ValidationError", "", "http_400", "request_validation"),
        (400, "BAD_REQUEST", "UpstreamError", "", "http_400", "upstream_rejection"),
        (400, "unsupported_parameter", "UpstreamError", "", "http_400", "unsupported_parameter"),
        (422, "content_policy_violation", "UpstreamError", "", "safety_blocked", "content_policy_violation"),
        (
            400,
            "BAD_REQUEST",
            "UpstreamError",
            "Prompt contains unsafe content: ",
            "safety_blocked",
            "content_policy_violation",
        ),
        (400, "unrecognized_code", "Unrecognized", "", "http_400", None),
    ],
)
async def test_image_rejection_emits_only_safe_classification(
    monkeypatch, caplog, status, error_code, details_name, message_prefix, expected_error, expected_kind
):
    monkeypatch.setattr(provider_keys, "get_provider_key", AsyncMock(return_value="test-key"))
    private_text = "private synthetic provider text"
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            status,
            json={
                "error": {
                    "code": error_code,
                    "message": message_prefix + private_text,
                    "details": {"name": details_name, "upstreamBody": private_text},
                }
            },
        )
    )
    original = httpx.AsyncClient
    monkeypatch.setattr(pollinations.httpx, "AsyncClient", lambda **kw: original(transport=transport, **kw))

    result = await pollinations.PollinationsProvider().generate("synthetic prompt", model="gptimage", enhance=True)

    assert result.error_message == expected_error
    [terminal] = [
        record for record in caplog.records if record.__dict__.get("_event_name") == "workload.attempt_finished"
    ]
    assert terminal.__dict__["status_code"] == status
    assert terminal.__dict__.get("provider_error_kind") == expected_kind
    assert private_text not in str(terminal.__dict__)
