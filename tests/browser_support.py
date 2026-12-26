"""Run an isolated Chromium regression with the local browser test dependencies."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

BROWSER_ROOT = Path(__file__).resolve().parent / "browser"


def run_browser_script(script: str, payload: dict) -> str:
    node = shutil.which("node")
    required = os.getenv("GEMAIBOT_REQUIRE_BROWSER_TESTS") == "1"
    if node is None:
        if required:
            pytest.fail("Required browser regression cannot run: Node.js is missing")
        pytest.skip("Node.js is needed for the optional browser regression")

    result = subprocess.run(
        [node, "-e", script],
        cwd=BROWSER_ROOT,
        input=json.dumps(payload),
        capture_output=True,
        encoding="utf-8",
        timeout=25,
    )
    if result.returncode:
        probe = subprocess.run(
            [node, "-e", "require.resolve('playwright')"],
            cwd=BROWSER_ROOT,
            capture_output=True,
            encoding="utf-8",
            timeout=10,
        )
        if probe.returncode:
            if required:
                pytest.fail("Required browser regression cannot run: install tests/browser dependencies with npm ci")
            pytest.skip("Playwright is needed for the optional browser regression")
        pytest.fail(f"Browser regression exited with {result.returncode}\n{result.stdout}{result.stderr}")
    return result.stdout
