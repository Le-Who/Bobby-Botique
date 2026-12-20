"""The manual synthetic comparison must stay opt-in and output only counters."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from scripts import natal_compare
from tests.test_natal_llm import _readable_response


@pytest.mark.asyncio
@pytest.mark.parametrize("clean", [True, False])
async def test_synthetic_editor_recovers_one_without_touching_the_other_nine(clean, monkeypatch):
    chart = await natal_compare.synthetic_chart()
    first = _readable_response()
    send = AsyncMock(side_effect=[first if clean else first.split("## section-growth")[0], first])
    monkeypatch.setattr(natal_compare.llm, "_ask", send)
    result = await natal_compare.compare(chart, natal_compare.GEMINI_PRIMARY_MODEL)
    assert result["complete"] == 1
    assert result["before_ok"] == 9 + int(clean)
    assert result["simulated_missing"] == int(clean)
    assert result["fixed"] == 1 and result["kept"] == 9 and result["changed_good"] == 0
    assert "## section-growth | " in send.await_args.args[2]
    assert send.await_count == 2 and "ужином" not in send.await_args.args[2]


@pytest.mark.asyncio
async def test_failed_edit_reports_the_rejection_without_text(monkeypatch):
    chart = await natal_compare.synthetic_chart()
    send = AsyncMock(side_effect=[_readable_response(), "## section-growth | Учёба\nВам суждено потерять работу."])
    monkeypatch.setattr(natal_compare.llm, "_ask", send)
    result = await natal_compare.compare(chart, natal_compare.GEMINI_PRIMARY_MODEL)
    assert result["complete"] == 0 and result["repair_unsafe"] == 1 and result["local"] == 1
    assert result["kept"] == 9 and "работу" not in str(result)


def test_error_codes_exclude_provider_text():
    from app.errors import ErrorCode, tag_error
    from app.natal.reading_stats import failure_reason

    assert failure_reason(RuntimeError("No Gemini keys available for the requested model plan")) == "no_keys"
    assert failure_reason(RuntimeError(tag_error(ErrorCode.RATE_LIMIT, "private"))) == "rate_limit"
    assert failure_reason(RuntimeError("private")) == "unavailable"


def test_compare_requires_live_flag_and_suppresses_private_errors(monkeypatch, capsys):
    async def offline():
        print("private response")
        raise RuntimeError("private error")

    monkeypatch.setattr(natal_compare, "run_comparison", offline)
    with pytest.raises(SystemExit):
        natal_compare.main([])
    capsys.readouterr()
    assert natal_compare.main(["--live"]) == 1
    output = capsys.readouterr()
    assert output.out.strip() == "NATAL_COMPARE setup_error=1" and not output.err


@pytest.mark.asyncio
async def test_failure_does_not_skip_second_provider_or_change_settings(monkeypatch):
    pool = SimpleNamespace(create_pool=AsyncMock(), close=AsyncMock())
    monkeypatch.setattr(natal_compare, "db_manager", pool)
    monkeypatch.setattr(
        natal_compare, "operation_snapshot", AsyncMock(return_value=SimpleNamespace(degraded=False, values={}))
    )
    from contextlib import nullcontext

    monkeypatch.setattr(natal_compare, "runtime_settings_scope", nullcontext)
    run = AsyncMock(side_effect=[TimeoutError("private"), {"complete": 1}])
    monkeypatch.setattr(natal_compare, "compare", run)
    result = await natal_compare.run_comparison()
    assert result["gemini"] == {"timeout": 1} and result["gpt"] == {"complete": 1}
    assert run.await_args_list[0].args[0] is run.await_args_list[1].args[0]
    pool.close.assert_awaited_once()


def test_manual_mode_has_no_scheduled_or_disabled_entry():
    file = Path(__file__).resolve().parents[1] / ".github/workflows/natal_smoke.yml"
    source = file.read_text(encoding="utf-8")
    assert "github.event_name == 'workflow_dispatch' && inputs.compare_readings" in source
    assert "default: false" in source
    assert (
        source.index('if [ "$(printf')
        < source.index('if [ "$COMPARE_READINGS"')
        < source.index("natal_compare.py --live")
        < source.index("natal_readiness.py")
    )
