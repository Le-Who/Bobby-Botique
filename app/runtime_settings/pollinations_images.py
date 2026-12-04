"""Versioned model choices and request bounds for Pollinations images."""

import asyncio
from collections.abc import Awaitable, Mapping
from datetime import UTC, datetime
from typing import Any, cast

from app.config import settings
from app.process_policies import resolve_policy_value
from app.runtime_settings import store
from app.runtime_settings.lifecycle import operation_snapshot
from app.runtime_settings.processes import snapshot_at_revision

KEY = "image:pollinations"
LEGACY_PROCESS = "image.pollinations"
INLINE_IMAGE_DEFAULTS = {
    "img_turbo": "zimage",
    "img_smart": "gptimage",
    "img_art": "qwen-image",
    "img_meme": "wan-image",
    "img_edit": "klein",
}
_MODEL_FIELDS = {"draw_default", *INLINE_IMAGE_DEFAULTS}
_FIELDS = _MODEL_FIELDS | {"draw_models", "timeout_seconds", "requests_per_hour", "inline_manual_selection"}
_RESERVE_REQUEST = """
if tonumber(redis.call('GET', KEYS[1]) or '0') >= tonumber(ARGV[1]) then return 0 end
redis.call('INCR', KEYS[1])
redis.call('EXPIREAT', KEYS[1], ARGV[2])
return 1
"""
_local_hour: int = -1
_local_count: int = 0


class RequestQuotaUnavailable(ConnectionError):
    """An image attempt could not be admitted safely."""


class CatalogUnavailable(ConnectionError):
    """The catalog could not confirm new image model selections."""


def _model_id(value: Any) -> str:
    if not isinstance(value, str) or not 3 <= len(value) <= 200 or any(c.isspace() or ord(c) < 32 for c in value):
        raise ValueError("Некорректный ID модели Pollinations")
    return value


def _model_plan(value: str | list[str] | tuple[str, ...]) -> tuple[str, ...]:
    return (value,) if isinstance(value, str) else tuple(value)


def validate_overrides(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping) or set(value) - _FIELDS:
        raise ValueError("Неизвестные настройки изображений Pollinations")
    clean = dict(value)
    for field in _MODEL_FIELDS & clean.keys():
        model = clean[field]
        if field in INLINE_IMAGE_DEFAULTS and isinstance(model, (list, tuple)):
            if not 1 <= len(model) <= 12:
                raise ValueError("Для inline требуется от 1 до 12 попыток")
            clean[field] = [_model_id(item) for item in model]
        else:
            clean[field] = _model_id(model)
    if "draw_models" in clean:
        models = clean["draw_models"]
        if not isinstance(models, (list, tuple)) or not 1 <= len(models) <= 12:
            raise ValueError("Для /draw требуется от 1 до 12 моделей")
        ids = [_model_id(model) for model in models]
        if len(set(ids)) != len(ids):
            raise ValueError("Модели /draw не должны повторяться")
        clean["draw_models"] = ids
    if "timeout_seconds" in clean:
        timeout = clean["timeout_seconds"]
        if type(timeout) is not int or not 1 <= timeout <= 300:
            raise ValueError("Тайм-аут Pollinations должен быть целым числом от 1 до 300 секунд")
    quota = clean.get("requests_per_hour")
    if quota is not None and (type(quota) is not int or not 0 <= quota <= 10_000):
        raise ValueError("Лимит Pollinations должен быть целым числом от 0 до 10000 или null")
    if "inline_manual_selection" in clean and type(clean["inline_manual_selection"]) is not bool:
        raise ValueError("Ручной выбор inline должен быть true или false")
    return clean


def _baseline() -> dict[str, Any]:
    return {
        "draw_default": settings.POLLINATIONS_DEFAULT_IMAGE_MODEL,
        "draw_models": list(settings.POLLINATIONS_IMAGE_MODELS),
        **INLINE_IMAGE_DEFAULTS,
        "timeout_seconds": settings.IMAGE_GEN_TIMEOUT,
        "requests_per_hour": None,
        "inline_manual_selection": True,
    }


def image_model_plan(preset: str, snapshot: store.SettingsSnapshot) -> tuple[str, ...]:
    baseline = settings.POLLINATIONS_DEFAULT_IMAGE_MODEL if preset == "draw_default" else INLINE_IMAGE_DEFAULTS[preset]
    override = snapshot.values.get(KEY, {}).get(preset)
    if override is not None:
        return _model_plan(override)
    legacy = snapshot.values.get(f"process:{LEGACY_PROCESS}")
    if preset in INLINE_IMAGE_DEFAULTS and legacy is None:
        return baseline, baseline
    return resolve_policy_value("image.pollinations", legacy, (baseline,)).models


async def get_inline_image_model(result_id: str) -> str:
    preset = result_id if result_id in INLINE_IMAGE_DEFAULTS else "img_turbo"
    return image_model_plan(preset, await operation_snapshot())[0]


def status(snapshot: store.SettingsSnapshot) -> dict[str, Any]:
    from app.cache import redis_client, redis_url

    baseline = _baseline()
    overrides = validate_overrides(snapshot.values.get(KEY, {}))
    legacy = snapshot.values.get(f"process:{LEGACY_PROCESS}", {})
    plans = {field: image_model_plan(field, snapshot) for field in _MODEL_FIELDS}
    return {
        "baseline": baseline,
        "overrides": overrides,
        "effective": {
            **baseline,
            **overrides,
            **{field: plan[0] for field, plan in plans.items()},
        },
        "draw_model_plan": list(plans["draw_default"]),
        "inline_model_plans": {field: list(plans[field]) for field in INLINE_IMAGE_DEFAULTS},
        "legacy_models": list(legacy.get("models", ())),
        "legacy_inherit_user_model": legacy.get("inherit_user_model", False),
        "quota_scope": "shared" if redis_client is not None or redis_url else "process",
    }


async def _catalog_ids() -> dict[str, str]:
    from app.providers.pollinations import fetch_models

    try:
        catalog = await fetch_models("image")
        if not catalog:
            raise ValueError("empty catalog")
    except Exception as exc:
        raise CatalogUnavailable("Каталог моделей Pollinations недоступен. Настройки не изменены.") from exc
    ids = {alias: item["id"] for item in catalog for alias in item["aliases"]}
    ids.update({item["id"]: item["id"] for item in catalog})
    return ids


async def save_overrides(value: Any, *, expected_revision: int, actor: str) -> store.SettingsSnapshot:
    clean = validate_overrides(value)
    current = await snapshot_at_revision(expected_revision)
    previous = validate_overrides(current.values.get(KEY, {}))
    changed_models = _MODEL_FIELDS & {name for name in clean if previous.get(name) != clean[name]}
    known_plans = {field: set(image_model_plan(field, current)) for field in changed_models}
    if "draw_default" in changed_models and "draw_default" not in previous:
        known_plans["draw_default"].clear()
    new_model_fields = {field: set(_model_plan(clean[field])) - known_plans[field] for field in changed_models}
    saved_draw_models = set(previous.get("draw_models", settings.POLLINATIONS_IMAGE_MODELS))
    new_draw_models = set(clean.get("draw_models", [])) - saved_draw_models
    if any(new_model_fields.values()) or new_draw_models:
        ids = await _catalog_ids()
        try:
            for field, new_models in new_model_fields.items():
                if not new_models:
                    continue
                plan = [
                    ids[model] if model in new_models else ids.get(model, model) for model in _model_plan(clean[field])
                ]
                clean[field] = plan if isinstance(clean[field], list) else plan[0]
            if new_draw_models:
                clean["draw_models"] = [
                    ids[model] if model in new_draw_models else ids.get(model, model) for model in clean["draw_models"]
                ]
        except KeyError as exc:
            raise ValueError("Модель отсутствует в каталоге изображений Pollinations") from exc
        clean = validate_overrides(clean)
    if not clean:
        return await store.reset_value(KEY, expected_revision=expected_revision, actor=actor)
    return await store.set_value(KEY, clean, expected_revision=expected_revision, actor=actor)


async def save_legacy_policy(value: dict[str, Any], *, expected_revision: int, actor: str) -> store.SettingsSnapshot:
    from app.process_policies import validate_policy

    current = await snapshot_at_revision(expected_revision)
    key = f"process:{LEGACY_PROCESS}"
    previous_models = set(current.values.get(key, {}).get("models", ()))
    new_models = set(value["models"]) - previous_models
    if new_models:
        ids = await _catalog_ids()
        try:
            value = {
                **value,
                "models": [ids[model] if model in new_models else ids.get(model, model) for model in value["models"]],
            }
        except KeyError as exc:
            raise ValueError("Модель отсутствует в каталоге изображений Pollinations") from exc
        value = validate_policy(LEGACY_PROCESS, value)
    return await store.set_value(key, value, expected_revision=expected_revision, actor=actor)


async def reserve_request(limit: int | None) -> bool:
    """Reserve one outbound image request in the current UTC hour."""
    if limit is None:
        return True
    if limit == 0:
        return False

    from app.cache import redis_client, redis_url

    hour = int(datetime.now(UTC).timestamp()) // 3600
    if redis_client is not None:
        try:
            async with asyncio.timeout(5.0):
                pending = redis_client.eval(
                    _RESERVE_REQUEST, 1, f"pollinations:image_hour:{hour}", limit, (hour + 1) * 3600
                )
                return bool(await cast(Awaitable[object], pending))
        except Exception as exc:
            raise RequestQuotaUnavailable from exc
    if redis_url:
        raise RequestQuotaUnavailable

    global _local_hour, _local_count
    if _local_hour != hour:
        _local_hour, _local_count = hour, 0
    if _local_count >= limit:
        return False
    _local_count += 1
    return True
