"""Offline provider factory benchmark. Excludes message dispatch, network and SDK client creation."""

import json
import os
import statistics
import sys
from pathlib import Path
from timeit import repeat
from unittest.mock import patch

CASES = (
    ("gemini-3.5-flash", "benchmark-only", "gemini"),
    ("gemini-3.5-flash", "vertex", "gemini-vertex"),
    ("openai-direct/example", "benchmark-only", "openai"),
    ("openai/example", "benchmark-only", "openrouter"),
    ("opencode-go/example", "benchmark-only", "opencode"),
    ("cat/example", "benchmark-only", "freetheai"),
)


def bench_routing(batches: int = 1000, repeats: int = 9) -> dict:
    from app.providers import get_provider_for_model

    if batches < 1 or repeats < 1:
        raise ValueError("batches and repeats must be positive")
    sentinel = object()

    def route_batch():
        return [get_provider_for_model(model, key).provider_name for model, key, _ in CASES]

    with (
        patch("app.providers.gemini.get_cached_genai_client", new=lambda _key: sentinel),
        patch("app.providers.gemini.get_vertex_client", new=lambda: sentinel),
    ):
        expected = [name for _, _, name in CASES]
        if route_batch() != expected:
            raise RuntimeError("Production provider factory returned unexpected routes")
        samples = [
            elapsed * 1e6 / (batches * len(CASES)) for elapsed in repeat(route_batch, number=batches, repeat=repeats)
        ]
    return {
        "target": "provider factory only, synthetic clients",
        "providers": expected,
        "calls_per_sample": batches * len(CASES),
        "us_per_call_samples": samples,
        "median_us_per_call": statistics.median(samples),
    }


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from artifacts.perf.bench_startup import offline_env

    with patch.dict(os.environ, offline_env(), clear=True):
        print(json.dumps(bench_routing(), indent=2))
