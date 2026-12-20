"""Opt-in comparison of two fixed routes. No report, message or settings writes."""

import argparse
import asyncio
import io
import logging
import sys
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import GEMINI_PRIMARY_MODEL, settings
from app.database import db_manager
from app.natal import llm
from app.natal.calculator import calculate_chart
from app.natal.models import BirthInput, ChartData, ResolvedBirthData, TimePrecision
from app.natal.reading_editor import edit_chapters, parse_sections, review
from app.natal.reading_stats import ReadingRun, failure_reason
from app.process_policies import resolve_policy_value
from app.runtime_settings.lifecycle import operation_snapshot, runtime_settings_scope


async def synthetic_chart() -> ChartData:
    day = "2000-01-01"
    instant = day + "T12:00:00+00:00"
    return await calculate_chart(
        ResolvedBirthData(
            birth_input=BirthInput(birth_date=day, birth_time="12:00", time_precision=TimePrecision.EXACT),
            latitude=51.5,
            longitude=0,
            timezone="UTC",
            local_datetime=instant,
            utc_datetime=instant,
            display_place="Synthetic",
        )
    )


async def compare(chart: ChartData, model: str) -> dict[str, int]:
    policy = resolve_policy_value("natal", {"models": [model]}, ())
    run = ReadingRun("natal")

    async def ask(prompt: str) -> str:
        return await llm._ask(run, policy, prompt, settings.ADMIN_ID, 0)

    async def repair(targets: dict[str, str], tasks: str) -> str:
        return await ask(llm._build_interpretation_repair_prompt(chart, "ru", "general", tasks, targets))

    def contradicts(section):
        return llm._contradiction(chart, section)

    first = await ask(llm.build_interpretation_prompt(chart, "ru", "general"))
    if not first.strip() or llm.is_error_message(first):
        return {"unavailable": 1}
    titles = llm._topics("general")
    drafts = {s.id: s for s in parse_sections(first) if s.id in titles}
    initial = review(titles, drafts, contradicts)
    simulated = not initial.issues
    if simulated:
        drafts.pop("section-growth")
    final = await edit_chapters(drafts, titles, llm.build_local_sections(chart), run, contradicts, repair)
    after = {s.id: s for s in final}
    changed = sum(after.get(k) != s for k, s in initial.chosen.items() if k in drafts and k not in initial.issues)
    return {
        "before_ok": len(titles) - len(initial.issues),
        "simulated_missing": int(simulated),
        "requested": run.requested,
        "fixed": run.repaired,
        "local": run.local,
        "kept": run.original,
        "changed_good": changed,
        "repair_tokens": run.repair_tokens if run.repair_tokens is not None else -1,
        **{key: value for key, value in run.reasons.items() if key.startswith("repair_")},
        "complete": int(len(after) == len(titles) and not changed and run.repaired == run.requested),
    }


async def run_comparison() -> dict[str, dict[str, int]]:
    chart = await synthetic_chart()
    await db_manager.create_pool()
    try:
        async with runtime_settings_scope():
            snapshot = await operation_snapshot()
            if snapshot.degraded:
                raise RuntimeError("Unavailable settings")
            results = {
                "prompts": {
                    name.replace(".", "_"): int("prompt:natal." + name in snapshot.values)
                    for name in ("interpretation", "repair", "matrix.interpretation", "matrix.repair")
                }
            }
            for label, model in (("gemini", GEMINI_PRIMARY_MODEL), ("gpt", "openai-direct/gpt-6-luna")):
                try:
                    results[label] = await compare(chart, model)
                except Exception as exc:
                    results[label] = {failure_reason(exc): 1}
            return results
    finally:
        await db_manager.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--live",
        action="store_true",
        required=True,
        help="Allow up to four billable generation requests plus provider retries.",
    )
    parser.parse_args(argv)
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            results = asyncio.run(run_comparison())
    except Exception:
        print("NATAL_COMPARE setup_error=1")
        return 1
    finally:
        logging.disable(previous)
    for label, counts in results.items():
        print("NATAL_COMPARE", label, *(f"{name}={value}" for name, value in counts.items()))
    return int(not all(results[key].get("complete") for key in ("gemini", "gpt")))


if __name__ == "__main__":
    raise SystemExit(main())
