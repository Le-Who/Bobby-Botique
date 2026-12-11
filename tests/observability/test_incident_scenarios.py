from __future__ import annotations

import json
import logging
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
import structlog

from app.observability.redaction import sanitize_event


@pytest.mark.parametrize("outcome", ["succeeded", "failed", "cancelled"])
async def test_direct_workload_emits_one_correlated_terminal(monkeypatch, caplog, outcome):
    import asyncio

    from app.observability import workload_events
    from app.observability.context import request_scope
    from app.observability.pipeline import normalize_event, remove_processor_meta
    from app.observability.schema import ExceptionEvidence

    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=[structlog.stdlib.ExtraAdder(), normalize_event],
        processors=[remove_processor_meta, structlog.processors.JSONRenderer()],
    )
    monkeypatch.setattr(caplog.handler, "formatter", formatter)
    record_exception = Mock(wraps=workload_events.record_exception)
    monkeypatch.setattr(workload_events, "record_exception", record_exception)
    marker = "private-SDK-receipt-fixture-2aa47"
    failure = RuntimeError(marker)
    key = "synthetic-key-1234"

    async def sdk_call():
        if outcome == "failed":
            raise failure
        if outcome == "cancelled":
            raise asyncio.CancelledError
        return "SDK result"

    with (
        request_scope(request_id="synthetic-workload-request"),
        caplog.at_level(logging.INFO, logger="app.observability"),
    ):
        observed = workload_events.observe_workload_call(
            sdk_call(), workload="embedding", provider="gemini", model="synthetic-model", api_key=key
        )
        if outcome == "failed":
            with pytest.raises(RuntimeError) as raised:
                await observed
            assert raised.value is failure
        elif outcome == "cancelled":
            with pytest.raises(asyncio.CancelledError):
                await observed
        else:
            assert await observed == "SDK result"

    rows = [
        row for line in caplog.text.splitlines() if (row := json.loads(line))["event"].startswith("workload.attempt_")
    ]
    assert [r["event"] for r in rows] == [
        "workload.attempt_started",
        *(["workload.attempt_failed"] if outcome == "failed" else []),
        "workload.attempt_finished",
    ]
    assert rows[0]["attempt_id"] and {r["attempt_id"] for r in rows} == {rows[0]["attempt_id"]}
    assert {r["request_id"] for r in rows} == {"synthetic-workload-request"}
    assert rows[-1]["outcome"] == outcome and rows[-1]["key_suffix"] == "1234"
    assert marker not in caplog.text and key not in caplog.text
    if outcome == "failed":
        record_exception.assert_called_once()
        evidence = record_exception.call_args.args[1]
        assert isinstance(evidence, ExceptionEvidence) and evidence.kind == "RuntimeError"
        assert rows[1]["exception"] == evidence.snapshot
        assert evidence.snapshot["message"] == "[redacted]" and any(
            frame["function"] == "sdk_call" for frame in evidence.snapshot["stack"]
        )
        assert rows[1]["operation"] == "embedding.request"
        assert rows[1]["error_id"] and rows[1]["error_id"] == rows[-1]["error_id"]
    else:
        record_exception.assert_not_called()


def test_synthetic_secret_never_survives_even_when_content_is_requested():
    secret = "fake-scenario-token-abcdef123456"
    event = sanitize_event(
        {
            "event": "workload.attempt_failed",
            "content_preview": f"Authorization: Bearer {secret}",
            "key_suffix": "3456",
        }
    )

    wire = json.dumps(event)
    assert secret not in wire
    assert event["key_suffix"] == "3456"


def test_benchmark_script_runs_with_synthetic_input_only():
    root = Path(__file__).resolve().parents[2]
    completed = subprocess.run(
        [
            sys.executable,
            "scripts/benchmark_logging.py",
            "--events",
            "100",
        ],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    result = json.loads(completed.stdout)
    assert result["events_submitted"] == 100
    assert result["events_written"] == 100
    assert result["drops"] == 0
