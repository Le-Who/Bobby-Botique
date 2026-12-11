"""Failure policy for a single compatible HTTP streaming attempt."""

from collections.abc import Callable

from app.errors import ErrorCode, classify_error_from_status_code
from app.providers.stream_types import (
    FailurePhase,
    KeyDisposition,
    RetryDisposition,
    RouteUsed,
    StreamFailed,
)


def stream_failure(
    route: RouteUsed,
    visible: bool,
    code: ErrorCode,
    diagnostic: str,
    retry: RetryDisposition = RetryDisposition.TRY_NEXT_KEY,
    key: KeyDisposition = KeyDisposition.TRANSIENT_FAILURE,
    error_id: str | None = None,
) -> StreamFailed:
    if visible:
        retry, key = RetryDisposition.DO_NOT_RETRY, KeyDisposition.UNCHANGED
    phase = FailurePhase.AFTER_TEXT if visible else FailurePhase.BEFORE_TEXT
    return StreamFailed(code, phase, retry, key, diagnostic, route, error_id)


def status_failure(
    route: RouteUsed,
    visible: bool,
    status: int,
    body: str,
    diagnostic: str,
    *,
    messages: bool,
    model_denied: Callable[[int, str], bool],
    embedded: bool = False,
    error_id: str | None = None,
) -> StreamFailed:
    code = classify_error_from_status_code(status)
    retry, key = RetryDisposition.TRY_NEXT_KEY, KeyDisposition.TRANSIENT_FAILURE
    if status == 429:
        key = KeyDisposition.RATE_LIMITED
    elif not messages and model_denied(status, body):
        code, retry, key = ErrorCode.INVALID_REQUEST, RetryDisposition.TRY_NEXT_MODEL, KeyDisposition.UNCHANGED
    elif status in {401, 403}:
        key = KeyDisposition.INVALID
    elif status == 402 and not messages:
        key = KeyDisposition.EXHAUSTED
    elif status == 400:
        retry, key = RetryDisposition.DO_NOT_RETRY, KeyDisposition.UNCHANGED
    elif not messages and not embedded and status not in {502, 503, 504}:
        code = ErrorCode.GENERIC
    return stream_failure(route, visible, code, diagnostic, retry, key, error_id)
