"""Give a disposable Mini App the same single settings store throughout its lifetime."""

from app.runtime_settings import models, store


def bind_miniapp_runtime(monkeypatch):
    runtime = store.RuntimeSettingsStore()
    get_snapshot = runtime.get_snapshot
    monkeypatch.setattr(store, "get_snapshot", get_snapshot)
    monkeypatch.setattr(models, "get_snapshot", get_snapshot)
    return runtime
