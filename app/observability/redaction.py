"""Bounded conversion and credential scrubbing for observability events."""

from __future__ import annotations

import re
import threading
from collections import deque
from collections.abc import Mapping
from itertools import islice
from typing import Any, cast

from app.observability.schema import Fingerprint, JsonValue, fingerprint

REDACTED = "[redacted]"
MAX_STRING_CHARS = 2048
MAX_COLLECTION_ITEMS = 32
MAX_EVENT_FIELDS = 128
MAX_DEPTH = 5
MAX_REGISTERED_SECRETS = 1024

_KNOWN_SECRETS: set[str] = set()
_SECRET_ORDER: deque[str] = deque()
_SECRET_LOCK = threading.Lock()
_CREDENTIAL_PATTERN = re.compile(r"(?i)(?:bearer\s+)?(?:sk[-_]|AIza|synthetic-provider-key-)[A-Za-z0-9_.-]{8,}")
_AUTH_PATTERN = re.compile(r"(?i)(authorization\s*[:=]\s*)[^\r\n]+")
_URL_CREDENTIAL_PATTERN = re.compile(r"(?i)(?<![a-z0-9+.-])([a-z][a-z0-9+.-]*://)[^/@\s:]*:[^/@\s]+@")
_QUERY_SECRET_PATTERN = re.compile(r"(?i)([?&](?:token|key|secret|password|signature)=)[^&#\s]+")
_TELEGRAM_BOT_TOKEN_PATTERN = re.compile(r"(?<!\d)\d{6,12}:[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])")
_LOWER_HEX = re.compile(r"[0-9a-f]+")
_FINGERPRINT_LENGTHS = {"content_fingerprint": (16,), "key_fingerprint": (12, 16), "message_fingerprint": (16,)}
_CORRELATION_LENGTHS = {
    "event_id": (32,),
    "instance_id": (32,),
    "request_id": (12, 32),
    "trace_id": (12, 32),
    "span_id": (16,),
    "parent_span_id": (16,),
}


def _register_secret(secret: str) -> None:
    if not secret:
        return
    with _SECRET_LOCK:
        if secret in _KNOWN_SECRETS:
            return
        _KNOWN_SECRETS.add(secret)
        _SECRET_ORDER.append(secret)
        while len(_SECRET_ORDER) > MAX_REGISTERED_SECRETS:
            expired = _SECRET_ORDER.popleft()
            _KNOWN_SECRETS.discard(expired)


def register_provider_credential(credential: str) -> Fingerprint:
    """Register for bounded exact-match scrubbing; never emit an event or retain a request."""
    _register_secret(credential)
    return fingerprint(credential.encode("utf-8"))


def provider_key_fields(
    provider: str,
    api_key: str | None,
    *,
    key_hash: str | None = None,
) -> dict[str, JsonValue]:
    """Return the mandatory, safe identity fields for a selected provider key."""
    del provider
    if not isinstance(api_key, str) or not api_key:
        return {
            "key_present": False,
            "key_suffix": None,
            "key_fingerprint": None,
        }
    canonical = register_provider_credential(api_key)
    key_fingerprint = key_hash[:16] if key_hash else canonical
    if len(key_fingerprint) in _FINGERPRINT_LENGTHS["key_fingerprint"] and canonical.startswith(key_fingerprint):
        key_fingerprint = Fingerprint(key_fingerprint)
    return {
        "key_present": True,
        "key_suffix": api_key[-4:],
        "key_fingerprint": key_fingerprint,
    }


def provider_key_reference_fields(reference: Fingerprint | None) -> dict[str, JsonValue]:
    """Accept only a canonical digest, not a credential or a user-supplied string."""
    if reference is None:
        return {"key_present": False, "key_suffix": None, "key_fingerprint": None}
    if not isinstance(reference, Fingerprint) or len(reference) != 16 or not _LOWER_HEX.fullmatch(reference):
        raise ValueError("Invalid provider key reference")
    return {"key_present": True, "key_suffix": None, "key_fingerprint": reference}


def register_sensitive_credential(kind: str, credential: str | None) -> dict[str, JsonValue]:
    """Register a non-provider secret for scrubbing without disclosing any part."""
    normalized_kind = re.sub(r"[^a-z0-9_]+", "_", kind.casefold()).strip("_")[:48] or "credential"
    present = isinstance(credential, str) and bool(credential)
    if isinstance(credential, str) and credential:
        _register_secret(credential)
    return {
        "credential_kind": normalized_kind,
        "credential_present": present,
    }


def _is_sensitive_field(name: str) -> bool:
    normalized = name.casefold()
    if normalized in {
        "key_suffix",
        "key_fingerprint",
        "key_present",
        "key_source",
        "key_disposition",
        "token_count",
        "prompt_tokens",
        "completion_tokens",
        "max_tokens",
    }:
        return False
    return any(
        marker in normalized
        for marker in (
            "api_key",
            "authorization",
            "password",
            "passwd",
            "secret",
            "cookie",
            "access_token",
            "refresh_token",
            "bot_token",
            "service_account_json",
        )
    )


def _scrub_text(value: str, *, suffixes: tuple[str, ...]) -> str:
    with _SECRET_LOCK:
        known = tuple(_KNOWN_SECRETS)
    scrubbed = value
    for secret in sorted(known, key=len, reverse=True):
        if secret:
            scrubbed = scrubbed.replace(secret, REDACTED)
    for suffix in sorted(suffixes, key=len, reverse=True):
        if suffix:
            scrubbed = scrubbed.replace(suffix, REDACTED)
    scrubbed = _AUTH_PATTERN.sub(r"\1[redacted]", scrubbed)
    scrubbed = _URL_CREDENTIAL_PATTERN.sub(r"\1[redacted]@", scrubbed)
    scrubbed = _QUERY_SECRET_PATTERN.sub(r"\1[redacted]", scrubbed)
    scrubbed = _TELEGRAM_BOT_TOKEN_PATTERN.sub(REDACTED, scrubbed)
    scrubbed = _CREDENTIAL_PATTERN.sub(REDACTED, scrubbed)
    if len(scrubbed) > MAX_STRING_CHARS:
        return f"{scrubbed[:MAX_STRING_CHARS]}…[truncated]"
    return scrubbed


def _convert(
    value: object,
    *,
    field_name: str,
    suffixes: tuple[str, ...],
    depth: int,
    seen: set[int],
    server_envelope: bool = False,
) -> JsonValue:
    if _is_sensitive_field(field_name):
        return REDACTED
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        if field_name == "key_suffix":
            return value[-4:]
        generated_digest = (
            isinstance(value, Fingerprint)
            and len(value) in _FINGERPRINT_LENGTHS.get(field_name, ())
            and _LOWER_HEX.fullmatch(value) is not None
        )
        correlation_id = (
            server_envelope
            and depth == 1
            and len(value) in _CORRELATION_LENGTHS.get(field_name, ())
            and _LOWER_HEX.fullmatch(value) is not None
        )
        scrubbed = _scrub_text(value, suffixes=() if generated_digest or correlation_id else suffixes)
        return value if generated_digest and scrubbed == value else scrubbed
    if isinstance(value, bytes):
        return {"type": "bytes", "size": len(value)}
    if depth >= MAX_DEPTH:
        return "[max-depth]"

    identity = id(value)
    if identity in seen:
        return "[cycle]"

    if type(value) is dict:
        mapping = cast(dict[object, object], value)
        seen.add(identity)
        try:
            field_limit = MAX_EVENT_FIELDS if depth == 0 else MAX_COLLECTION_ITEMS
            items = list(islice(mapping.items(), field_limit))
            mapping_result: dict[str, JsonValue] = {
                (key if isinstance(key, str) else f"<{type(key).__name__}>"): _convert(
                    item,
                    field_name=key if isinstance(key, str) else f"<{type(key).__name__}>",
                    suffixes=suffixes,
                    depth=depth + 1,
                    seen=seen,
                    server_envelope=server_envelope and depth == 0,
                )
                for key, item in items
            }
            if len(mapping) > len(items):
                mapping_result["truncated_fields"] = len(mapping) - len(items)
            return mapping_result
        finally:
            seen.remove(identity)

    if type(value) in (list, tuple, set, frozenset):
        collection = cast(list[object] | tuple[object, ...] | set[object] | frozenset[object], value)
        seen.add(identity)
        try:
            collection_items = list(islice(collection, MAX_COLLECTION_ITEMS))
            list_result: list[JsonValue] = [
                _convert(item, field_name=field_name, suffixes=suffixes, depth=depth + 1, seen=seen)
                for item in collection_items
            ]
            if len(collection) > len(collection_items):
                list_result.append(f"[truncated {len(collection) - len(collection_items)} items]")
            return list_result
        finally:
            seen.remove(identity)

    return f"<{type(value).__name__}>"


def sanitize_event(event: Mapping[str, Any], *, server_envelope: bool = False) -> dict[str, JsonValue]:
    """Scrub credentials, preserving canonical correlation only in a server-built envelope."""
    suffix = event.get("key_suffix")
    suffixes = (suffix,) if isinstance(suffix, str) and suffix else ()
    converted = _convert(
        event, field_name="event", suffixes=suffixes, depth=0, seen=set(), server_envelope=server_envelope
    )
    assert isinstance(converted, dict)
    return converted
