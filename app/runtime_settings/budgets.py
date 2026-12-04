"""Typed numeric operator overrides for bounded runtime work."""

from collections.abc import Mapping
from typing import NamedTuple

from app.runtime_settings import store
from app.runtime_settings.processes import snapshot_at_revision


class Field(NamedTuple):
    env: str
    default: int | float
    minimum: int
    maximum: int
    label: str


FIELDS = {
    "research": {
        "timeout_seconds": Field("AGENTIC_TIMEOUT_SECONDS", 90, 1, 600, "Время всей операции, с"),
        "max_tokens": Field("AGENTIC_MAX_TOKENS", 100_000, 1, 1_000_000, "Бюджет токенов"),
        "max_pages": Field("AGENTIC_MAX_PAGES", 3, 0, 100, "Страниц для чтения"),
        "max_iterations": Field("AGENTIC_MAX_ITERATIONS", 5, 1, 30, "Итераций на все попытки"),
        "page_content_limit": Field("AGENTIC_PAGE_CONTENT_LIMIT", 8192, 1, 100_000, "Символов с одной страницы"),
    },
    "gemini-image": {
        "daily_per_key": Field("IMAGE_GEN_RPD_PER_KEY", 25, 0, 1_000_000, "Запросов на ключ за сутки UTC"),
        "daily_per_user": Field("IMAGE_GEN_DAILY_LIMIT", 10, 0, 1_000_000, "Операций на пользователя за сутки UTC"),
        "timeout_seconds": Field("IMAGE_GEN_TIMEOUT", 60.0, 1, 300, "Время всей генерации, с"),
        "max_attempts_per_model": Field("IMAGE_GEN_MAX_RETRIES", 3, 0, 100, "Попыток отправки на одну модель"),
    },
    "heavy-callbacks": {
        "max_concurrent": Field(
            "MAX_CONCURRENT_HEAVY_CALLBACKS", 4, 1, 128, "Одновременных тяжёлых callback на экземпляр"
        ),
    },
}


def _baseline(identity: str) -> dict[str, int | float]:
    from app.config import settings

    return {key: getattr(settings, field.env, field.default) for key, field in FIELDS[identity].items()}


def validate(identity: str, raw: object) -> dict[str, int]:
    fields = FIELDS[identity]
    if not isinstance(raw, Mapping) or raw.keys() - fields.keys():
        raise ValueError("Неизвестное поле числовой настройки")
    result = {}
    for key, value in raw.items():
        field = fields[key]
        if type(value) is not int or not field.minimum <= value <= field.maximum:
            raise ValueError(f"{field.label}. Укажите целое число от {field.minimum} до {field.maximum}.")
        result[key] = value
    return result


def effective(identity: str, snapshot: store.SettingsSnapshot) -> dict[str, int | float]:
    return {**_baseline(identity), **validate(identity, snapshot.values.get(f"budget:{identity}", {}))}


def status(snapshot: store.SettingsSnapshot) -> dict:
    result = {}
    for identity, fields in FIELDS.items():
        baseline = _baseline(identity)
        overrides = validate(identity, snapshot.values.get(f"budget:{identity}", {}))
        result[identity] = {
            "baseline": baseline,
            "overrides": overrides,
            "effective": {**baseline, **overrides},
            "fields": {key: field._asdict() for key, field in fields.items()},
        }
    return result


async def save(identity: str, value: object, *, expected_revision: int, actor: str) -> store.SettingsSnapshot:
    clean = validate(identity, value)
    await snapshot_at_revision(expected_revision)
    key = f"budget:{identity}"
    if clean:
        return await store.set_value(key, clean, expected_revision=expected_revision, actor=actor)
    return await store.reset_value(key, expected_revision=expected_revision, actor=actor)
