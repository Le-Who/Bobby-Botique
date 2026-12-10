"""Time successful, process-cold imports of the bot after a warm-up, not service readiness."""

import json
import math
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def offline_env() -> dict[str, str]:
    return {
        **{key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR") if key in os.environ},
        "PYTHONUTF8": "1",
        "TELEGRAM_BOT_TOKEN": "1234567890:benchmark-only",
        "ADMIN_SECRET": "benchmark-only",
        "DATABASE_URL": "postgresql://benchmark@127.0.0.1:1/benchmark",
        "GEMINI_API_KEYS": "benchmark-only",
        "TAVILY_API_KEYS": "benchmark-only",
    }


def run_bench(root: Path = ROOT, repeats: int = 5) -> dict:
    if repeats < 1:
        raise ValueError("repeats must be positive")
    command = [sys.executable, "-c", "import bot; raise SystemExit(0 if bot.settings is not None else 'no settings')"]
    env = offline_env()
    times = []
    for _ in range(repeats + 1):
        started = time.perf_counter()
        subprocess.run(command, cwd=root, env=env, check=True, stdout=subprocess.DEVNULL, timeout=60)
        times.append(time.perf_counter() - started)
    times = sorted(times[1:])
    report = {
        "target": "bot.py import startup",
        "repeats": repeats,
        "times": times,
        "p95": times[math.ceil(repeats * 0.95) - 1],
        "p99": times[math.ceil(repeats * 0.99) - 1],
        "mean": statistics.mean(times),
    }
    (root / "artifacts/perf/baseline_import.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


if __name__ == "__main__":
    print(json.dumps(run_bench(), indent=2))
