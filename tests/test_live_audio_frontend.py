"""Real-page mic ownership with controlled browser device boundaries."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.browser


def _run_browser_probe(script: str, payload: dict) -> None:
    node = shutil.which("node")
    if node is None:
        if os.getenv("GEMAIBOT_REQUIRE_BROWSER_TESTS") == "1":
            pytest.fail("Required Live Audio regression needs Node.js")
        pytest.skip("Live Audio regression needs Node.js")
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [node, script],
        input=json.dumps({**payload, "html": (root / "app/templates/live_audio.html").read_text(encoding="utf-8")}),
        cwd=root / "tests/browser",
        capture_output=True,
        encoding="utf-8",
        timeout=25,
    )
    if result.returncode and "Cannot find module 'playwright'" in result.stderr:
        if os.getenv("GEMAIBOT_REQUIRE_BROWSER_TESTS") != "1":
            pytest.skip("Live Audio regression needs locked Playwright dependencies")
    assert result.returncode == 0, result.stdout + result.stderr


def _run_lifecycle(scenario: str, terminal: str | None = None, *, defer_settings: bool = False) -> None:
    _run_browser_probe(
        "live_audio_lifecycle_probe.cjs",
        {
            "scenario": scenario,
            "terminal": terminal,
            "defer_settings": defer_settings,
        },
    )


@pytest.mark.parametrize("scenario", ["permission_denied", "context_failure", "worklet_failure"])
def test_mic_startup_failure_restores_idle_and_releases_acquired_resources(scenario):
    _run_lifecycle(scenario)


@pytest.mark.parametrize("scenario", ["stop_pending_permission", "stop_pending_worklet", "end_pending_permission"])
def test_cancelled_start_cannot_activate_mic_after_the_browser_promise_resolves(scenario):
    _run_lifecycle(scenario)


@pytest.mark.parametrize("scenario", ["cancel_first_setup", "cancel_first_backoff", "cancel_first_restart"])
def test_explicit_cancel_abandons_only_the_initial_microphone_connection(scenario):
    _run_lifecycle(scenario)


def test_ending_a_call_keeps_both_speakers_partial_transcripts_when_the_next_call_starts():
    _run_lifecycle("end_transcript")


def test_ending_a_call_then_cancelling_another_preserves_the_partial_transcript():
    _run_lifecycle("cancel_transcript")


def test_stop_releases_mic_once_and_keeps_the_live_session_available():
    _run_lifecycle("normal_stop")


def test_previous_pending_capture_cannot_overwrite_a_new_recording():
    _run_lifecycle("superseded_start")


def test_automatic_turns_keep_capturing_and_resume_only_after_provider_setup():
    _run_lifecycle("automatic_turns")


@pytest.mark.parametrize("codec", ["native", "missing", "failed"])
def test_microphone_wire_is_identical_with_native_failed_or_missing_base64(codec):
    _run_lifecycle(f"pcm_wire_{codec}")


def test_manual_mode_still_uses_explicit_turn_boundaries():
    _run_lifecycle("manual_stop")


def test_go_away_uses_the_provided_remaining_time_or_defaults_if_it_is_not_a_number():
    _run_lifecycle("go_away")


def test_recording_meter_resumes_once_after_recovery_and_stops_on_pause_or_end():
    _run_lifecycle("meter_recovery")


def test_reconnect_backoff_grows_until_provider_setup_and_restarts_after_a_terminal_error():
    _run_lifecycle("setup_backoff")


def test_rejected_resume_handle_retries_fresh_once_and_restores_the_pending_mic():
    _run_lifecycle("rejected_resume")


def test_continuous_pcm_has_no_periodic_gain_dips_at_network_packet_boundaries():
    _run_browser_probe("live_audio_playback_probe.cjs", {})


@pytest.mark.parametrize("phase", ["permission", "worklet"])
@pytest.mark.parametrize("terminal", ["model_unavailable", "misconfigured", "server_capacity", "connect_failed"])
def test_terminal_or_fallback_event_cancels_the_pending_capture_before_late_resolution(phase, terminal):
    _run_lifecycle(f"terminal_pending_{phase}", terminal)


@pytest.mark.parametrize("phase", ["permission", "worklet"])
def test_fallback_cancels_pending_capture_when_startup_settings_arrive_after_navigation(phase):
    _run_lifecycle(f"terminal_pending_{phase}", "connect_failed", defer_settings=True)


@pytest.mark.parametrize("scenario", ["two_tabs", "local", "pending"])
def test_live_settings_save_sends_only_changes_made_in_that_sheet(scenario):
    _run_browser_probe("live_settings_save_probe.cjs", {"scenario": scenario})
