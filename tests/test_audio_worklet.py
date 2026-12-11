"""Run the actual AudioWorklet with an independent continuous PCM oracle."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.browser


def _run_probe(script: str, payload: dict) -> dict:
    node = shutil.which("node")
    if node is None:
        if os.getenv("GEMAIBOT_REQUIRE_BROWSER_TESTS") == "1":
            pytest.fail("Required AudioWorklet regression needs Node.js")
        pytest.skip("AudioWorklet regression needs Node.js")
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [node, str(root / "tests/browser" / script)],
        input=json.dumps(payload),
        capture_output=True,
        encoding="utf-8",
        timeout=15,
        cwd=root,
    )
    if (
        result.returncode
        and "Cannot find module 'playwright'" in result.stderr
        and os.getenv("GEMAIBOT_REQUIRE_BROWSER_TESTS") != "1"
    ):
        pytest.skip("Native AudioWorklet regression needs locked Playwright dependencies")
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)


def _processor_probe(rate: int, blocks: list[int], *, empty_inputs: bool = False, kind: str = "ramp") -> dict:
    return _run_probe(
        "audio_processor_probe.cjs", {"rate": rate, "blocks": blocks, "emptyInputs": empty_inputs, "kind": kind}
    )


@pytest.mark.parametrize("rate", [16000, 44100, 48000])
@pytest.mark.parametrize("blocks", [[128], [64, 193, 17, 256]])
def test_one_second_produces_exactly_16000_samples_with_continuous_phase(rate, blocks):
    report = _processor_probe(rate, blocks)
    assert report["inputSamples"] == rate
    assert report["samples"] == 16000
    assert report["maximumPcmError"] <= 1, "render quantum boundaries must not reset the resampling phase"
    assert report["postedChunks"] > 0


def test_empty_inputs_preserve_phase_and_do_not_publish_audio():
    report = _processor_probe(44100, [1, 127, 256], empty_inputs=True)
    assert report["samples"] == 16000
    assert report["maximumPcmError"] <= 1
    assert report["emptyChecks"] >= 3


def test_pcm_conversion_clips_signed_endpoints_and_uses_the_first_channel():
    report = _processor_probe(16000, [1600])
    assert report["clippedPcm"] == [-32768, -32768, -16384, 0, 16383, 32767, 32767]
    assert abs(report["lastRampSample"] - int((-0.4 + 0.8 * 15999 / 16000) * 32767)) <= 1


@pytest.mark.parametrize(
    ("rate", "blocks"),
    [
        (8000, [1, 65536]),
        (192000, [128, 256, 511]),
        (11025, [31, 7, 163]),
        (22050, [1, 129, 63]),
        (96000, [193, 4096]),
        (16000, [16403]),
    ],
)
def test_each_wire_packet_matches_continuous_interpolation_and_ends_on_the_original_render_quantum(rate, blocks):
    report = _processor_probe(rate, blocks, empty_inputs=True, kind="mixed")
    assert 15998 <= report["samples"] <= 16000
    assert report["wireSamples"] >= report["samples"] >= report["postedBeforePadding"]


def test_real_offline_audio_worklet_transfers_exact_pcm_chunks_and_drops_unfinished_capture():
    assert _run_probe("audio_worklet_native_probe.cjs", {})["contexts"] == 5
