from __future__ import annotations

import asyncio
import logging
import os
import secrets
from collections.abc import Awaitable, Callable

from app.natal.calculator import calculate_chart
from app.natal.destiny_matrix import calculate_destiny_matrix, render_destiny_matrix_svg
from app.natal.geocoding import resolve_birth_data
from app.natal.llm import generate_interpretation, generate_matrix_interpretation
from app.natal.models import BirthInput, ChartData, InputQuality, NatalReport, ReportSection, ReportType, TimePrecision
from app.natal.private_work import capture_natal_epoch
from app.natal.report_builder import build_telegraph_markdown, report_title
from app.natal.storage import save_report
from app.natal.svg_renderer import render_chart_svg
from app.utils.telegraph import create_telegraph_page_from_markdown, is_safe_telegraph_url

logger = logging.getLogger(__name__)

_TELEGRAPH_MARKDOWN_MAX_CHARS = 60_000


class NatalReportError(RuntimeError):
    pass


class NatalConfigurationError(NatalReportError):
    pass


class NatalAccessRevoked(NatalReportError):
    pass


async def _check_access(access_guard: Callable[[], Awaitable[bool]] | None) -> None:
    if access_guard is not None and not await access_guard():
        raise NatalAccessRevoked("Natal report access revoked.")


async def create_natal_report(
    birth_input: BirthInput,
    user_id: int,
    chat_id: int,
    webhook_url: str,
    *,
    access_guard: Callable[[], Awaitable[bool]] | None = None,
    expected_epoch: int | None = None,
) -> NatalReport:
    if not _natal_reports_enabled():
        raise NatalConfigurationError("Natal reports are disabled.")
    _validate_webhook_url(webhook_url)
    from app.repos.memory_consent import is_private_data_snapshot_current, private_data_lease

    epoch = expected_epoch if expected_epoch is not None else await capture_natal_epoch(user_id)
    async with private_data_lease(user_id, epoch, purpose="natal:report", require_ltm=False) as current:
        if not current:
            raise NatalAccessRevoked("Natal report account generation is no longer current.")

        async def generation_access() -> bool:
            if not await is_private_data_snapshot_current(user_id, epoch, require_ltm=False):
                return False
            return access_guard is None or await access_guard()

        return await _create_natal_report_current(
            birth_input, user_id, chat_id, webhook_url, access_guard=generation_access
        )


async def _create_natal_report_current(
    birth_input: BirthInput,
    user_id: int,
    chat_id: int,
    webhook_url: str,
    *,
    access_guard: Callable[[], Awaitable[bool]],
) -> NatalReport:
    await _check_access(access_guard)
    report_type = birth_input.report_type
    matrix = calculate_destiny_matrix(birth_input.birth_date) if _includes_destiny_matrix(report_type) else None
    natal = _requires_natal_chart(report_type)
    if natal:
        resolved = await resolve_birth_data(birth_input, geocoder_provider=_natal_geocoder_provider())
        chart = await calculate_chart(resolved)
        svg = render_chart_svg(chart)
    else:
        chart = _empty_matrix_chart(matrix)
        svg = render_destiny_matrix_svg(matrix) if matrix is not None else ""

    async def read_chart() -> list[ReportSection]:
        return await generate_interpretation(
            chart, user_id=user_id, chat_id=chat_id, language=birth_input.language, focus=birth_input.focus
        )

    async def read_matrix(source: ChartData) -> list[ReportSection]:
        return await generate_matrix_interpretation(
            source, user_id=user_id, chat_id=chat_id, language=birth_input.language, focus=birth_input.focus
        )

    await _check_access(access_guard)
    if natal and matrix is not None:
        matrix_chart = _empty_matrix_chart(matrix)
        async with asyncio.TaskGroup() as group:
            natal_task = group.create_task(read_chart())
            matrix_task = group.create_task(read_matrix(matrix_chart))
        sections = natal_task.result() + matrix_task.result()
        chart.destiny_matrix = matrix
        chart.matrix_model_requested = matrix_chart.matrix_model_requested
    elif natal:
        sections = await read_chart()
    else:
        sections = await read_matrix(chart)
    report_id = secrets.token_urlsafe(16)
    hosted_url = f"{webhook_url.rstrip('/')}/reports/natal/{report_id}"
    report = NatalReport(
        report_id=report_id,
        user_id=user_id,
        chart=chart,
        svg=svg,
        sections=_focus_sections(sections, birth_input.focus),
        hosted_url=hosted_url,
    )
    await _check_access(access_guard)
    await save_report(report)
    if _telegraph_publication_enabled():
        await _check_access(access_guard)
        telegraph_url = await _try_publish_telegraph(report)
        if _is_safe_telegraph_url(telegraph_url):
            report.telegraph_url = telegraph_url
            await _check_access(access_guard)
            await save_report(report)
    return report


def _focus_sections(sections: list[ReportSection], focus: str) -> list[ReportSection]:
    if focus == "brief":
        short_ids = {
            "section-summary",
            "section-identity",
            "section-emotions",
            "section-growth",
            "section-destiny-portrait",
            "section-destiny-matrix",
            "section-destiny-relationships",
            "section-destiny-money",
            "section-destiny-periods",
        }
        short = []
        for is_matrix in (False, True):
            group = [item for item in sections if item.id.startswith("section-destiny-") == is_matrix]
            short.extend([item for item in group if item.id in short_ids] or group[:4])
        return short
    first = {
        "career": {"section-work-money", "section-destiny-money"},
        "relationships": {"section-relationships", "section-destiny-relationships"},
        "psychology": {"section-emotions", "section-destiny-self-search"},
    }.get(focus)
    if not first:
        return sections
    return sorted(
        sections,
        key=lambda item: (
            item.id.startswith("section-destiny-"),
            item.id != "section-destiny-portrait",
            item.id not in first,
        ),
    )


def _requires_natal_chart(report_type: ReportType) -> bool:
    return report_type in {ReportType.NATAL, ReportType.COMBINED}


def _includes_destiny_matrix(report_type: ReportType) -> bool:
    return report_type in {ReportType.DESTINY_MATRIX, ReportType.COMBINED}


def _empty_matrix_chart(matrix) -> ChartData:
    return ChartData(
        input_quality=InputQuality(
            time_precision=TimePrecision.UNKNOWN,
            houses_available=False,
            angles_available=False,
            calculation_engine="destiny-matrix-local",
            warnings=[],
        ),
        planets=[],
        aspects=[],
        destiny_matrix=matrix,
    )


def _validate_webhook_url(webhook_url: str) -> None:
    if not webhook_url:
        raise NatalConfigurationError("WEBHOOK_URL is required for hosted natal reports.")
    is_production = bool(os.getenv("DATABASE_URL"))
    if is_production and not webhook_url.startswith("https://"):
        raise NatalConfigurationError("HTTPS WEBHOOK_URL is required in production.")


def _natal_reports_enabled() -> bool:
    from app.config import settings

    return bool(getattr(settings, "NATAL_REPORTS_ENABLED", False))


def _natal_geocoder_provider() -> str:
    from app.config import settings

    return str(getattr(settings, "NATAL_GEOCODER_PROVIDER", "local") or "local").strip().lower()


def _telegraph_publication_enabled() -> bool:
    from app.config import settings

    return bool(getattr(settings, "TELEGRAPH_PUBLICATION_ENABLED", False))


async def _try_publish_telegraph(report: NatalReport) -> str | None:
    try:
        markdown = build_telegraph_markdown(report)
        if len(markdown) > _TELEGRAPH_MARKDOWN_MAX_CHARS:
            logger.info(
                "Skipping natal Telegraph mirror: markdown is too large (%d chars)",
                len(markdown),
            )
            return None
        return await create_telegraph_page_from_markdown(report_title(report), markdown)
    except Exception as exc:
        logger.warning("Natal Telegraph mirror creation failed type=%s", type(exc).__name__)
        return None


def _is_safe_telegraph_url(value: str | None) -> bool:
    return is_safe_telegraph_url(value)
