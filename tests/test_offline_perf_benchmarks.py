import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from artifacts.perf import bench_startup

ROOT = Path(__file__).resolve().parents[1]


def test_startup_uses_current_interpreter_and_only_synthetic_configuration(tmp_path, monkeypatch):
    monkeypatch.setenv("BATCH_BENCHMARK_TEST_SENTINEL", "should-not-reach-bot")
    (tmp_path / "artifacts/perf").mkdir(parents=True)
    (tmp_path / "bot.py").write_text(
        "import os, sys\n"
        "from pathlib import Path\n"
        "assert 'BATCH_BENCHMARK_TEST_SENTINEL' not in os.environ\n"
        "assert os.environ['GEMINI_API_KEYS'] == 'benchmark-only'\n"
        "settings = object()\n"
        "with Path('interpreters').open('a', encoding='utf-8') as out: print(sys.executable, file=out)\n",
        encoding="utf-8",
    )
    result = bench_startup.run_bench(tmp_path, repeats=2)
    assert (tmp_path / "interpreters").read_text(encoding="utf-8").splitlines() == [sys.executable] * 3
    assert json.loads((tmp_path / "artifacts/perf/baseline_import.json").read_text(encoding="utf-8")) == result
    assert len(result["times"]) == result["repeats"] == 2


@pytest.mark.parametrize("broken_import", ["raise RuntimeError('broken import')", "settings = None"])
def test_failed_startup_cannot_replace_good_baseline(tmp_path, broken_import):
    output = tmp_path / "artifacts/perf/baseline_import.json"
    output.parent.mkdir(parents=True)
    output.write_text("last good result", encoding="utf-8")
    (tmp_path / "bot.py").write_text(
        "from pathlib import Path\nif Path('warm').exists():\n"
        f"    {broken_import}\nelse:\n    Path('warm').touch()\n    settings = object()\n",
        encoding="utf-8",
    )
    with pytest.raises(subprocess.CalledProcessError):
        bench_startup.run_bench(tmp_path, repeats=1)
    assert output.read_text(encoding="utf-8") == "last good result"


def test_routing_cli_exercises_all_factory_branches_from_an_unrelated_working_directory(tmp_path):
    run = subprocess.run(
        [sys.executable, str(ROOT / "artifacts/perf/bench_routing.py")],
        cwd=tmp_path,
        env={**os.environ, "GEMINI_API_KEYS": "", "DATABASE_URL": ""},
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    report = json.loads(run.stdout)
    assert report["providers"] == ["gemini", "gemini-vertex", "openai", "openrouter", "opencode", "freetheai"]
    assert report["calls_per_sample"] == 6000
    assert len(report["us_per_call_samples"]) == 9 and min(report["us_per_call_samples"]) > 0
