"""Base chat and quick-search routing with safe provider configuration status."""

import asyncio

from app.runtime_settings import store
from app.runtime_settings.lifecycle import operation_snapshot
from app.runtime_settings.processes import snapshot_at_revision

KEY = "live_route:base_provider"
PROVIDERS = ("gemini", "opencode", "openrouter", "freetheai")
_SEARCH_FIELDS = {
    "opencode": ("OPENCODE_QNA_MODEL", "opencode-go/qwen3.6-plus"),
    "openrouter": ("OPENROUTER_QNA_MODEL", "stepfun/step-3.5-flash:free"),
    "freetheai": ("FREETHEAI_DEFAULT_MODEL", "cat/claude-4-6-sonnet"),
}
_CHAT_FIELDS = {
    "gemini": "DEFAULT_MODEL",
    "opencode": "OPENCODE_DEFAULT_MODEL",
    "openrouter": "OPENROUTER_DEFAULT_MODEL",
    "freetheai": "FREETHEAI_DEFAULT_MODEL",
}
_KEY_FIELDS = {
    "gemini": "GEMINI_API_KEYS",
    "opencode": "OPENCODE_API_KEYS",
    "openrouter": "OPENROUTER_API_KEYS",
    "freetheai": "FREETHEAI_API_KEYS",
    "openai": "OPENAI_API_KEYS",
    "elevenlabs": "ELEVENLABS_API_KEYS",
}


def validate_provider(value: object) -> None:
    if value not in PROVIDERS:
        raise ValueError("Неизвестный базовый провайдер")


def env_provider() -> str:
    from app.config import settings

    provider = getattr(settings, "PRIMARY_PROVIDER", "opencode")
    return provider if provider in PROVIDERS else "opencode"


async def base_provider(snapshot: store.SettingsSnapshot | None = None) -> tuple[str, str]:
    current = snapshot if snapshot is not None else await operation_snapshot()
    if KEY in current.values:
        value = current.values[KEY]
        if value is None:
            return env_provider(), "env"
        validate_provider(value)
        return str(value), "admin"
    from app.repos.settings_repo import get_global_setting

    legacy = await get_global_setting("primary_provider", "")
    if legacy in PROVIDERS:
        return legacy, "legacy"
    return env_provider(), "env"


async def save(provider: str | None, *, expected_revision: int, actor: str) -> store.SettingsSnapshot:
    if provider is not None:
        validate_provider(provider)
    await snapshot_at_revision(expected_revision)
    return await store.set_value(KEY, provider, expected_revision=expected_revision, actor=actor)


def quick_search_models(provider: str) -> tuple[str, ...]:
    from app.config import GEMINI_ECONOMY_MODEL, GEMINI_PRIMARY_MODEL, settings

    if provider == "gemini":
        return GEMINI_ECONOMY_MODEL, GEMINI_PRIMARY_MODEL
    field, default = _SEARCH_FIELDS[provider]
    return (
        getattr(settings, field, default),
        getattr(settings, "QNA_MODEL", GEMINI_ECONOMY_MODEL),
    )


def chat_model(provider: str) -> str:
    from app.config import GEMINI_PRIMARY_MODEL, settings

    return getattr(settings, _CHAT_FIELDS[provider], GEMINI_PRIMARY_MODEL)


def configured(provider: str) -> bool:
    from app.config import settings

    return bool(getattr(settings, _KEY_FIELDS[provider], ()))


async def status(snapshot: store.SettingsSnapshot) -> dict:
    from app.games.crocodile_flags import is_live_audio_enabled
    from app.providers.gemini import vertex_live_readiness
    from app.repos.provider_keys import get_provider_readiness
    from app.runtime_settings.live_routes import active_provider, effective_policy_value

    provider, source = await base_provider(snapshot)
    search_policy = effective_policy_value("search", snapshot)
    key_availability = {name: configured(name) for name in _KEY_FIELDS}
    readiness: dict[str, dict[str, str | bool]] = {
        name: {"configured": available, "source": "env" if available else "missing"}
        for name, available in key_availability.items()
    }
    runtime_keys = ("pollinations", "jina", "weather", "exchange")
    readiness.update(
        zip(runtime_keys, await asyncio.gather(*(get_provider_readiness(name) for name in runtime_keys)), strict=True)
    )
    return {
        "provider": provider,
        "source": source,
        "env_provider": env_provider(),
        "providers": {
            name: {"chat": chat_model(name), "search": list(quick_search_models(name))} for name in PROVIDERS
        },
        "readiness": readiness,
        "live_audio": {
            "enabled": await is_live_audio_enabled(),
            "standard": "configured" if readiness["gemini"]["configured"] else "configuration_missing",
            "vertex": vertex_live_readiness(),
        },
        "active_for_chat": effective_policy_value("chat", snapshot) is None,
        "effective_chat": chat_model(provider if key_availability[provider] else "gemini"),
        "active_for_search": search_policy is None,
        "profile": active_provider(snapshot),
    }
