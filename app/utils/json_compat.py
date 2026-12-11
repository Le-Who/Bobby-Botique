"""Compact UTF-8 JSON for database, cache and application wire formats."""

from __future__ import annotations

import json as std_json
import math
from dataclasses import fields, is_dataclass
from datetime import date, datetime, time
from enum import Enum
from typing import Any
from uuid import UUID

from pydantic import ConfigDict, TypeAdapter

_WIRE = TypeAdapter(Any, config=ConfigDict(ser_json_inf_nan="null"))
_MIN_INT = -(1 << 63)
_MAX_INT = (1 << 64) - 1


class _DistinctMember(str):
    """Retain both original members if different keys spell the same JSON name."""

    __hash__ = object.__hash__

    def __eq__(self, other: object) -> bool:
        return self is other


def _scalar(value: Any) -> Any:
    if value is None or type(value) in (str, bool, float):
        return value
    if isinstance(value, int):
        if not _MIN_INT <= value <= _MAX_INT:
            raise TypeError("Integer exceeds 64-bit range")
        return int(value)
    if isinstance(value, Enum):
        return _scalar(value.value)
    if isinstance(value, str):
        return str.__str__(value)
    if type(value) is UUID:
        return str(value)
    if type(value) is datetime:
        local = value.replace(tzinfo=None).isoformat()
        offset = value.utcoffset()
        if offset is None:
            return local
        seconds = offset.total_seconds()
        hours, minutes = divmod(int((abs(seconds) + 30) // 60), 60)
        return f"{local}{'-' if seconds < 0 else '+'}{hours:02}:{minutes:02}"
    if type(value) is time and value.tzinfo is not None:
        raise TypeError("datetime.time must not have tzinfo set")
    if type(value) in (date, time):
        return value.isoformat()
    return NotImplemented


def _member(key: Any) -> str:
    scalar = _scalar(key)
    if scalar is NotImplemented:
        raise TypeError("Dict key must be str or a supported scalar")
    return scalar if isinstance(scalar, str) else _WIRE.dump_json(scalar).decode()


def _prepare(value: Any, sort_keys: bool, default: Any) -> Any:
    if isinstance(value, dict):
        obj = {}
        for key, child in value.items():
            name = key if type(key) is str else _member(key)
            obj[_DistinctMember(name) if name in obj else name] = _prepare(child, sort_keys, default)
        return dict(sorted(obj.items(), key=lambda item: item[0])) if sort_keys else obj
    if isinstance(value, list) or type(value) is tuple:
        return [_prepare(child, sort_keys, default) for child in value]
    if isinstance(value, Enum):
        return _prepare(value.value, sort_keys, default)
    scalar = _scalar(value)
    if scalar is not NotImplemented:
        return scalar
    if not isinstance(value, type) and is_dataclass(value) and "__dataclass_fields__" in vars(type(value)):
        members = (
            ((f.name, getattr(value, f.name)) for f in fields(value))
            if "__slots__" in vars(type(value))
            else vars(value).items()
        )
        return {name: _prepare(child, sort_keys, default) for name, child in members if not name.startswith("_")}
    if default is not None:
        try:
            converted = default(value)
        except Exception as exc:
            raise TypeError(f"Type is not JSON serializable: {type(value).__name__}") from exc
        return _prepare(converted, sort_keys, default)
    raise TypeError(f"Type is not JSON serializable: {type(value).__name__}")


def _encode(obj: Any, sort_keys: bool, indent: int | None, default: Any) -> bytes:
    try:
        return _WIRE.dump_json(_prepare(obj, sort_keys, default), indent=2 if indent else None)
    except (ValueError, RecursionError, OverflowError) as exc:
        raise TypeError("Value is not JSON serializable") from exc


def dumps(
    obj: Any,
    *,
    ensure_ascii: bool = False,
    indent: int | None = None,
    default: Any = None,
    separators: tuple[str, str] | None = None,
    sort_keys: bool = False,
) -> str:
    return _encode(obj, sort_keys, indent, default).decode()


def dumps_bytes(obj: Any, *, default: Any = None) -> bytes:
    return _encode(obj, False, None, default)


def _finite(token: str) -> float:
    value = float(token)
    if not math.isfinite(value):
        raise ValueError("Expected a finite JSON number")
    return value


def _integer(token: str) -> int | float:
    if len(token) <= 20:
        value = int(token)
        if _MIN_INT <= value <= _MAX_INT:
            return value
    return _finite(token)


_DECODER = std_json.JSONDecoder(parse_int=_integer, parse_float=_finite, parse_constant=_finite)


def loads(s: str | bytes | bytearray | memoryview) -> Any:
    if not isinstance(s, (str, bytes, bytearray, memoryview)):
        raise std_json.JSONDecodeError("Expected UTF-8 JSON text", "", 0)
    try:
        if isinstance(s, memoryview) and not s.c_contiguous:
            raise ValueError("Expected contiguous UTF-8 JSON")
        text = s if isinstance(s, str) else bytes(s).decode()
        if isinstance(s, str) and not text.isascii():
            text.encode()
        decoded = _DECODER.decode(text)
        if "\\ud" in text or "\\uD" in text:
            std_json.dumps(decoded, ensure_ascii=False).encode()
        return decoded
    except std_json.JSONDecodeError:
        raise
    except (ValueError, RecursionError) as exc:
        raise std_json.JSONDecodeError("Invalid UTF-8 JSON", "", 0) from exc


class _JsonNamespace:
    dumps = staticmethod(dumps)
    loads = staticmethod(loads)
    dumps_bytes = staticmethod(dumps_bytes)
    JSONDecodeError = std_json.JSONDecodeError


json = _JsonNamespace()
