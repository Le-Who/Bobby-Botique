from __future__ import annotations

import html
import math
import re
import xml.etree.ElementTree as ET
from urllib.parse import urlsplit

from app.natal.aspect_readings import aspect_meaning, aspect_reading, aspect_takeaway
from app.natal.calculator import ASPECT_ANGLES, zodiac_sign
from app.natal.destiny_matrix import (
    build_destiny_matrix_sections,
    can_refresh_matrix,
    matrix_calculations,
    matrix_line_reading,
    matrix_point_reading,
    render_destiny_matrix_svg,
)
from app.natal.local_reading import build_local_sections, reading_digest
from app.natal.models import ChartData, DestinyMatrixData, NatalReport, ReportSection, TimePrecision
from app.natal.placements import (
    HOUSE_TOPICS,
    POINT_MEANINGS,
    aspect_description,
    degree_text,
    planet_details,
    planet_reading,
    sign_label,
)
from app.natal.svg_renderer import apply_chart_palette, render_chart_svg
from app.natal.text_safety import plain_reading_text, strip_user_facing_blocked_notes
from app.utils.text_format import markdown_to_html

_GEONAMES_ATTRIBUTION_HTML = (
    'Данные городов: <a href="https://www.geonames.org/" rel="noopener noreferrer">GeoNames</a>, CC BY 4.0.'
)
_GEONAMES_ATTRIBUTION_MARKDOWN = "Данные городов: GeoNames (https://www.geonames.org/), CC BY 4.0."

_PLANET_SECTION_TARGETS = {
    "section-sun": "section-identity",
    "section-moon": "section-emotions",
    "section-mercury": "section-thinking",
    "section-venus": "section-love",
    "section-mars": "section-action",
    "section-jupiter": "section-growth",
    "section-saturn": "section-work-money",
    "section-uranus": "section-shadow-patterns",
    "section-neptune": "section-shadow-patterns",
    "section-pluto": "section-shadow-patterns",
}

_LEGACY_PERIOD_LINE_RE = re.compile(
    r"^-\s+\*\*(?P<age>[^—*]+?)\s+—\s+(?P<arcana>[^*]+)\*\*\.\s+"
    r"Возможные события периода:\s+(?P<events>.*?)\.\s+"
    r"Фокус десятилетия:\s+(?P<focus>.*?)\.\s+"
    r"Повторяющийся сюжет\s+—\s+(?P<theme>.*?);\s+"
    r"полезная стратегия\s+—\s+(?P<growth>.*?)\.?$"
)
_PERIOD_HEADING_RE = re.compile(r"^###\s+(?P<age>[^—\n]+?)\s+—\s+(?P<arcana>.+?)\s*$")
_PERIOD_FIELD_RE = re.compile(
    r"^\*\*(?P<label>Главный сюжет|Как это может проявиться|Теневой риск|Практичный ориентир|Что мешает|Что попробовать)\.\*\*\s*"
    r"(?P<value>.*)$"
)
_PERIOD_FIELD_KEYS = {
    "Главный сюжет": "story",
    "Как это может проявиться": "manifestation",
    "Теневой риск": "shadow",
    "Что мешает": "shadow",
    "Что попробовать": "guidance",
    "Практичный ориентир": "guidance",
}


_READING_NOTE = "Это символический разбор. Сравните примеры со своим опытом и возьмите то, что вам близко."


def build_hosted_report_html(report: NatalReport, *, script_nonce: str = "") -> str:
    display_sections = _display_sections(report)
    display_section_ids = {section.id for section in display_sections}
    full_sections: list[tuple[ReportSection, str]] = []
    footer_notes: list[str] = []
    for index, section in enumerate(display_sections):
        section_id = html.escape(section.id, quote=True)
        title = html.escape(plain_reading_text(section.title))
        category_raw = _section_category(section)
        body_markdown, notes = _prepare_hosted_section_markdown(section)
        footer_notes.extend(notes)
        body = _sanitize_hosted_body(_hosted_section_body_html(section, body_markdown))
        category = html.escape(category_raw)
        default_open = ' open data-default-open="true"' if index == 0 else ""
        aliases = "".join(
            _section_anchor(alias, section.id) for alias in _section_aliases(section.id, display_section_ids)
        )
        full_sections.append(
            (
                section,
                f'{aliases}<details id="{section_id}" class="reading-card reading-disclosure" '
                f'data-category="{category}"{default_open}>'
                f'<summary><span class="summary-kicker">{category}</span>'
                f'<span class="summary-title"><strong>{title}</strong></span>'
                f'<span class="disclosure-icon" aria-hidden="true">{_ui_icon("disclosure")}</span></summary>'
                f'<div class="reading-body">{body}</div></details>',
            )
        )

    telegraph = ""
    if report.telegraph_url and _is_safe_external_url(report.telegraph_url):
        url = html.escape(report.telegraph_url, quote=True)
        telegraph = f'<a class="mirror-link" href="{url}" rel="noopener noreferrer">Версия в Telegraph</a>'

    positions = _position_cards(report, display_sections)
    notes_html = "".join(_footer_note_html(note) for note in footer_notes)
    title = report_title(report)
    reading_html = _full_reading_html(full_sections)
    visual_layers = _visual_layers(report, display_sections, reading_html)
    digest = _digest_html(reading_digest(report.chart, display_sections))
    chapter_start = '<section class="chapters">' if digest else '<section class="chapters" id="full-reading">'
    result_shell = _result_shell(report, title, visual_layers, display_sections, digest=digest)
    positions_html = _positions_reference_html(positions)
    has_natal = bool(report.chart.planets)
    if report.chart.matrix_model_requested:
        privacy = "Числа матрицы рассчитаны локально. Для разбора модели передаются темы и значения символов без даты рождения."
    elif has_natal:
        privacy = "Конфиденциальность: интерпретация строится по расчетным данным натальной карты."
    elif report.chart.destiny_matrix is not None:
        privacy = "Конфиденциальность: матрица рассчитана локально, без передачи данных языковой модели."
    else:
        privacy = "Конфиденциальность: в отчете показаны только доступные расчетные данные."
    attribution_html = f'<p class="attribution">{_GEONAMES_ATTRIBUTION_HTML}</p>' if has_natal else ""
    nonce_attr = f' nonce="{html.escape(script_nonce, quote=True)}"' if script_nonce else ""

    return (
        '<!doctype html><html lang="ru" class="natal-page"><head>'
        '<meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">'
        f"<title>{html.escape(title)}</title>"
        '<link rel="icon" href="data:,">'
        f'<script src="https://telegram.org/js/telegram-web-app.js"{nonce_attr}></script>'
        f'<script src="/static/js/natal-theme.js"{nonce_attr}></script>'
        '<link rel="stylesheet" href="/static/css/natal-theme.css">'
        '<link rel="stylesheet" href="/static/css/natal-report.css">'
        "</head><body><main>"
        f"{result_shell}"
        f"{chapter_start}"
        '<div class="section-head" id="chapters"><h2>Полный разбор</h2><p>Нажмите на тему, чтобы прочитать пример.</p></div>'
        f"{reading_html}</section>"
        f"{positions_html}"
        f'<footer class="footer">{telegraph}'
        f'<p class="privacy">{privacy}</p>{attribution_html}{notes_html}</footer>'
        f'</main><script defer src="/static/js/natal-report.js"{nonce_attr}></script></body></html>'
    )


def _digest_html(items: list[tuple[str, str, str]]) -> str:
    if not items:
        return ""
    icons = {
        "section-identity": "spark",
        "section-emotions": "moon",
        "section-love": "heart",
        "section-work-money": "work",
        "section-aspects": "link",
        "section-destiny-portrait": "spark",
        "section-destiny-matrix": "sun",
        "section-destiny-relationships": "conversation",
        "section-destiny-money": "work",
        "section-destiny-comfort": "moon",
        "section-destiny-energy": "bolt",
    }
    rows = []
    for key, category, takeaway in items:
        symbol = _ui_icon(icons.get(key, "bolt"))
        rows.append(
            f'<a href="#{key}"><span class="digest-symbol">{symbol}</span>'
            f'<span class="digest-topic">{html.escape(category)}</span>'
            f"<strong>{html.escape(takeaway)}</strong>"
            f'<span class="point-arrow" aria-hidden="true">{_ui_icon("chevron")}</span></a>'
        )
    return (
        '<nav class="reading-digest" aria-labelledby="digest-title">'
        '<h2 id="digest-title">Главное за минуту</h2>'
        "<p>Выберите строчку, чтобы увидеть пример из жизни.</p>"
        f'<div class="digest-items">{"".join(rows)}</div></nav>'
    )


def _full_reading_html(full_sections: list[tuple[ReportSection, str]]) -> str:
    natal_sections = [
        section_html for section, section_html in full_sections if not _is_destiny_reading_section(section)
    ]
    destiny_sections = [section_html for section, section_html in full_sections if _is_destiny_reading_section(section)]
    groups: list[str] = []
    if natal_sections:
        groups.append(
            _reading_group_html(
                "natal",
                "Натальная карта",
                "Разбор натальной карты",
                "Как вы ведёте себя в работе, дружбе и любви.",
                natal_sections,
            )
        )
    if destiny_sections:
        groups.append(
            _reading_group_html(
                "destiny",
                "Матрица судьбы",
                "Разбор матрицы судьбы",
                "Здесь можно выбрать тему и посмотреть, как она проявляется в жизни.",
                destiny_sections,
            )
        )
    return f'<div class="full-reading">{"".join(groups)}</div>'


def _reading_group_html(kind: str, kicker: str, title: str, description: str, sections: list[str]) -> str:
    escaped_kind = html.escape(kind, quote=True)
    heading_id = f"reading-group-{escaped_kind}-title"
    return (
        f'<section class="reading-group reading-group-{escaped_kind}" aria-labelledby="{heading_id}">'
        '<div class="reading-group-head">'
        f'<span class="sr-only">{html.escape(kicker)}</span>'
        f'<h3 id="{heading_id}">{html.escape(title)}</h3>'
        f"<p>{html.escape(description)}</p>"
        "</div>"
        f"{''.join(sections)}</section>"
    )


def _is_destiny_reading_section(section: ReportSection) -> bool:
    return section.id.lower().startswith("section-destiny") or "матриц" in section.title.lower()


def _positions_reference_html(positions: str) -> str:
    return (
        '<details id="positions" class="reference-disclosure reading-card">'
        '<summary><span class="summary-kicker">Расчётные данные</span>'
        '<span class="summary-title"><strong>Все положения</strong></span>'
        f'<span class="disclosure-icon" aria-hidden="true">{_ui_icon("disclosure")}</span></summary>'
        '<div class="reading-body reference-body">'
        "<p>Откройте группу. Нажмите на выделенное название, чтобы перейти к разбору.</p>"
        f"{positions}</div></details>"
    )


def _prepare_hosted_section_markdown(section: ReportSection) -> tuple[str, list[str]]:
    markdown = plain_reading_text(strip_user_facing_blocked_notes(section.body_markdown))
    if not _is_aspect_section(section):
        return markdown, []

    markdown, notes = _extract_trailing_notes(markdown)
    return _separate_bold_blocks(markdown), notes


def _is_aspect_section(section: ReportSection) -> bool:
    section_id = section.id.lower()
    title = section.title.lower()
    return "aspect" in section_id or "аспект" in title or "внутренние связи" in title


def _extract_trailing_notes(markdown: str) -> tuple[str, list[str]]:
    match = re.search(
        r"(?is)(?:^|\s)(?:\*\*)?(?:примечание|note)(?:\*\*)?\s*[:：]\s*(?P<note>.+?)\s*$",
        markdown.strip(),
    )
    if not match:
        return markdown, []
    body = markdown[: match.start()].strip()
    note = match.group("note").strip()
    return body, [note] if note else []


def _separate_bold_blocks(markdown: str) -> str:
    stripped = markdown.strip()
    matches = list(re.finditer(r"\*\*[^*\n]{3,120}\*\*", stripped))
    if len(matches) < 2:
        return stripped

    blocks: list[str] = []
    preamble = stripped[: matches[0].start()].strip()
    if preamble:
        blocks.append(preamble)

    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(stripped)
        block = stripped[match.start() : end].strip()
        if block:
            blocks.append(block)
    return "\n\n".join(blocks)


def _hosted_markdown_to_html(markdown: str, *, separate_pairs: bool = False) -> str:
    converted = markdown_to_html(markdown).strip()
    blocks: list[str] = []
    reflection = None
    for block in re.split(r"\n{2,}", converted):
        clean = block.strip()
        if not clean:
            continue
        if clean.startswith(("<p", "<pre", "<blockquote", "<ul", "<ol")):
            blocks.append(clean)
            continue
        question = re.search(r"(?:^|(?<=[.!?])\s+)([А-ЯЁA-Z][^<>.!?]{22,210}\?)$", clean)
        if question:
            before = clean[: question.start()].strip()
            if before:
                blocks.append(f"<p>{before}</p>")
            if not separate_pairs and reflection is not None:
                blocks[reflection] = blocks[reflection].replace(' class="reflection"', "", 1)
            reflection = len(blocks)
            blocks.append(f'<p class="reflection">{question.group(1)}</p>')
        else:
            blocks.append(f"<p>{clean}</p>")
    return "".join(blocks)


def _hosted_section_body_html(section: ReportSection, markdown: str) -> str:
    if section.id == "section-destiny-periods":
        return _destiny_periods_to_html(markdown)
    return _hosted_markdown_to_html(markdown, separate_pairs=_is_aspect_section(section))


def _destiny_periods_to_html(markdown: str) -> str:
    intro_lines: list[str] = []
    cards: list[str] = []
    current: dict[str, str] | None = None
    current_field: str | None = None

    def flush_current() -> None:
        nonlocal current, current_field
        if current and _period_card_is_complete(current):
            cards.append(_period_card_html(current))
        current = None
        current_field = None

    for raw_line in markdown.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        heading_match = _PERIOD_HEADING_RE.match(line)
        if heading_match:
            flush_current()
            current = {
                "age": heading_match.group("age").strip(),
                "arcana": heading_match.group("arcana").strip(),
                "story": "",
                "manifestation": "",
                "shadow": "",
                "guidance": "",
            }
            continue

        if current is not None:
            field_match = _PERIOD_FIELD_RE.match(line)
            if field_match:
                field = _PERIOD_FIELD_KEYS[field_match.group("label")]
                current[field] = field_match.group("value").strip()
                current_field = field
                continue
            if current_field:
                current[current_field] = f"{current[current_field]} {line}".strip()
                continue

        legacy_match = _LEGACY_PERIOD_LINE_RE.match(line)
        if legacy_match:
            flush_current()
            cards.append(_period_card_html(_legacy_period_parts(legacy_match.groupdict())))
            continue

        if current is None:
            intro_lines.append(line)
        elif current_field:
            current[current_field] = f"{current[current_field]} {line}".strip()

    flush_current()

    if not cards:
        return _hosted_markdown_to_html(markdown)

    intro_html = _hosted_markdown_to_html(" ".join(intro_lines))
    return f'{intro_html}<div class="period-list">{"".join(cards)}</div>'


def _period_card_html(parts: dict[str, str]) -> str:
    age = html.escape(parts["age"].strip())
    arcana = html.escape(parts["arcana"].strip())
    match = re.match(r"^(\d{1,2})[-–]", age)
    anchor = f' id="period-{match.group(1)}"' if match else ""
    story = html.escape(re.sub(r"\*\*(.+?)\*\*", r"\1", parts["story"].strip()))
    manifestation = html.escape(parts["manifestation"].strip())
    shadow = html.escape(parts["shadow"].strip())
    guidance = html.escape(parts["guidance"].strip())
    return (
        f'<details class="period-card"{anchor}>'
        f"<summary><span>{age}</span><strong>{arcana}</strong></summary>"
        "<dl>"
        f"<div><dt>Главный сюжет</dt><dd>{story}</dd></div>"
        f"<div><dt>Как проявляется</dt><dd>{manifestation}</dd></div>"
        f"<div><dt>Где можно застрять</dt><dd>{shadow}</dd></div>"
        f"<div><dt>Что попробовать</dt><dd>{guidance}</dd></div>"
        "</dl></details>"
    )


def _period_card_is_complete(parts: dict[str, str]) -> bool:
    required = ("age", "arcana", "story", "manifestation", "shadow", "guidance")
    return all(parts.get(key, "").strip() for key in required)


def _legacy_period_parts(parts: dict[str, str]) -> dict[str, str]:
    return {
        "age": parts["age"],
        "arcana": parts["arcana"],
        "story": parts["theme"],
        "manifestation": f"{parts['events']} Фокус десятилетия: {parts['focus']}",
        "shadow": parts["theme"],
        "guidance": parts["growth"],
    }


_LEGACY_FALLBACK = (
    "Глубокая LLM-интерпретация временно недоступна, поэтому ниже приведен базовый разбор по расчетным точкам."
)


_PREVIOUS_READINGS = {
    "section-summary": ("Один день без планов", "Представьте, что завтра у вас вдруг освободился целый день."),
    "section-identity": ("Когда вы чувствуете себя собой", "Здесь речь о том, что хочется выбрать самому"),
    "section-emotions": ("Как вы приходите в себя после трудного дня", "По Луне смотрят, в какой обстановке"),
    "section-thinking": ("Как вы находите нужные слова", "По Меркурию можно поразмышлять"),
    "section-love": ("По каким мелочам вы узнаёте симпатию", "Венера рассказывает о вкусе и симпатии."),
    "section-action": ("Что помогает вам решиться", "Здесь интересно, как вы начинаете дело"),
    "section-work-money": ("Сколько стоит ваше время", "За этими минутами иногда стоят годы учёбы"),
    "section-shadow-patterns": (
        "Когда привычная защита мешает",
        "Попробуйте восстановить минуту перед привычной реакцией.",
    ),
    "section-relationships": ("Что для вас значит «я рядом»", "Спросите друг друга, какой знак внимания запомнился"),
    "section-growth": ("Чему хочется научиться дальше", "Выберите маленькую пробу."),
    "section-ascendant": ("Какими вас видят в первые пять минут", "Так называют знак, который восходил"),
    "section-aspects": ("Какие желания уживаются, а какие спорят", "У каждой планеты в этой истории своя роль."),
    "section-destiny-matrix": ("Что в вас замечают сразу", "Ваша центральная энергия —"),
    "section-destiny-comfort": ("К чему вы возвращаетесь за передышкой", "Вечер наконец свободен."),
    "section-destiny-relationships": ("Как вы договариваетесь о близости", "Это один из сюжетов линии отношений."),
    "section-destiny-money": ("За что на самом деле ценят вашу работу", "В матрице это ваш денежный канал"),
    "section-destiny-lineage": (
        "Какие семейные привычки остались с вами",
        "С таких мелочей удобно читать две диагонали",
    ),
    "section-destiny-self-search": ("Что даётся вам легче, чем кажется", "Поиск себя можно начать с переписки."),
    "section-destiny-socialization": ("Какую роль вы берёте в компании", "Вы с друзьями собираетесь за город."),
    "section-destiny-spiritual": ("Чем вы дорожите, когда приходится выбирать", "Духовная гармония звучит отвлечённо."),
    "section-destiny-energy": ("После каких дел остаются силы", "Чтобы заметить свой энергетический ритм"),
    "section-destiny-periods": ("Восемь десятилетий в вопросах", "Числа на схеме отмечают смену тем."),
}


def _previous_reading(section: ReportSection) -> bool:
    signature = _PREVIOUS_READINGS.get(section.id)
    return bool(signature and section.title == signature[0] and signature[1] in section.body_markdown)


def _display_sections(report: NatalReport) -> list[ReportSection]:
    """Refresh known built-in copy from the saved chart, preserving custom prose and topic selection."""
    old = {section.id for section in report.sections if _previous_reading(section)}
    raw = {
        section.id
        for section in report.sections
        if section.id in {"section-summary", "section-aspects"}
        and report.chart.planets
        and section.body_markdown.startswith(_LEGACY_FALLBACK)
    }
    if not old and not raw:
        return _merge_related_sections(report.sections)
    replacements: dict[str, ReportSection] = {}
    if report.chart.planets and (raw or any(not key.startswith("section-destiny-") for key in old)):
        replacements.update((s.id, s) for s in build_local_sections(report.chart))
    matrix = report.chart.destiny_matrix
    if matrix and any(key.startswith("section-destiny-") for key in old) and can_refresh_matrix(matrix):
        replacements.update((s.id, s) for s in build_destiny_matrix_sections(matrix))
    return _merge_related_sections(
        [
            replacements.get(s.id, s) if s.id in old or s.id in raw else s
            for s in report.sections
            if s.id not in raw or s.id in replacements
        ]
    )


def _merge_related_sections(sections: list[ReportSection]) -> list[ReportSection]:
    by_id = {section.id: section for section in sections}
    merged: list[ReportSection] = []
    for section in sections:
        target_id = _PLANET_SECTION_TARGETS.get(section.id)
        if target_id and target_id in by_id:
            continue

        support_sections = [
            source
            for source_id, merge_target_id in _PLANET_SECTION_TARGETS.items()
            if merge_target_id == section.id and (source := by_id.get(source_id)) is not None
        ]
        if not support_sections:
            merged.append(section)
            continue

        support_markdown = "".join(_support_section_markdown(support) for support in support_sections)
        chart_refs = list(
            dict.fromkeys([*section.chart_refs, *(ref for support in support_sections for ref in support.chart_refs)])
        )
        merged.append(
            ReportSection(
                id=section.id,
                title=section.title,
                body_markdown=f"{section.body_markdown.rstrip()}{support_markdown}",
                chart_refs=chart_refs,
            )
        )
    return merged


def _support_section_markdown(section: ReportSection) -> str:
    title = _compact_support_title(section.title)
    return f"\n\n**{title}**\n\n{section.body_markdown.strip()}"


def _compact_support_title(title: str) -> str:
    return re.sub(r"\s*\([^)]*\)\s*$", "", title).strip()


def _section_aliases(section_id: str, display_section_ids: set[str]) -> list[str]:
    aliases = [
        source_id
        for source_id, target_id in _PLANET_SECTION_TARGETS.items()
        if target_id == section_id and source_id not in display_section_ids
    ]
    return aliases


def _section_anchor(section_id: str, target_id: str) -> str:
    return (
        f'<span id="{html.escape(section_id, quote=True)}" class="section-anchor" '
        f'data-section-target="{html.escape(target_id, quote=True)}"></span>'
    )


def _footer_note_html(note: str) -> str:
    text = html.escape(_plain_text_excerpt(note, limit=1000))
    return f'<p class="report-note"><strong>Примечание:</strong> {text}</p>'


def _ui_icon(name: str) -> str:
    shapes = {
        "spark": '<path d="M10 3Q10 12 2 13Q10 14 10 22Q11 14 19 13Q11 12 10 3ZM18 2v6m-3-3h6"/>',
        "heart": '<path d="M12 21 4 13C-2 6 7 0 12 7C17 0 26 6 20 13Z"/>',
        "conversation": '<path d="M4 16Q2 14 2 10C2 1 18 1 18 10Q18 17 9 17L4 20ZM12 20Q15 21 17 20L21 22 20 18Q23 15 21 11"/>',
        "link": '<circle cx="8" cy="12" r="6"/><circle cx="16" cy="12" r="6"/>',
        "work": '<rect x="2" y="7" width="20" height="13" rx="3"/><path d="M8 7V4h8v3M3 12Q12 16 21 12M12 13v3"/>',
        "bolt": '<path d="m14 2-10 12h7l-1 8 10-12h-7Z"/>',
        "sun": '<circle cx="12" cy="12" r="8"/><circle cx="12" cy="12" r="1.5" fill="currentColor" stroke="none"/>',
        "moon": '<path d="M12 3A9 9 0 1 0 21 12A9 9 0 0 1 12 3Z"/>',
        "ascendant": '<path d="M12 21V3M7 8l5-5 5 5"/>',
        "chevron": '<path d="M8.5 6l7 6-7 6"/>',
        "disclosure": '<path d="M5 12h14"/><path class="disclosure-vertical" d="M12 5v14"/>',
    }
    return (
        '<svg class="natal-ui-icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false" '
        'fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round">'
        f"{shapes[name]}</svg>"
    )


def _result_shell(
    report: NatalReport, title: str, visual_layers: str, sections: list[ReportSection], *, digest: str
) -> str:
    diagram_label = (
        "Схемы"
        if report.chart.planets and report.chart.destiny_matrix
        else "Карта"
        if report.chart.planets
        else "Матрица"
    )
    if digest:
        links = (
            '<a href="#full-reading" aria-current="location">Главное</a>'
            f'<a href="#overview">{diagram_label}</a>'
            '<a href="#chapters">Разбор</a>'
        )
    else:
        links = '<a href="#overview" aria-current="location">Обзор</a><a href="#full-reading">Разбор</a>'
    intro = f'<section id="full-reading">{digest}</section>' if digest else ""
    heading = html.escape(title)
    if report.chart.planets and report.chart.destiny_matrix:
        heading = f'<span class="long-title">{heading}</span><span class="short-title">Карта и матрица</span>'
    return (
        f'<header class="report-masthead"><span class="brand-mark" aria-hidden="true">{_ui_icon("sun")}</span>'
        f'<h1 id="overview-title">{heading}</h1></header>'
        '<nav class="report-nav" aria-label="Разделы результата">'
        f'{links}<a href="#positions">Расчёты</a></nav>'
        f'<p class="matrix-note">{_READING_NOTE}</p>'
        f"{_calculation_note_html(report)}{intro}"
        '<section id="overview" class="result-shell" aria-labelledby="overview-title">'
        '<p class="sr-only">Ваш результат уже готов</p>'
        f"{visual_layers}"
        f"{_reading_path_html(report, sections)}"
        "</section>"
    )


def _quick_positions_html(report: NatalReport, sections: list[ReportSection]) -> str:
    section_ids = {section.id for section in sections}
    cards: list[str] = []
    for key in ("sun", "moon"):
        planet = next((point for point in report.chart.planets if point.key.lower() == key), None)
        if planet is None:
            continue
        raw_target = f"section-{key}"
        target = _PLANET_SECTION_TARGETS.get(raw_target, raw_target)
        reading_target: str | None = (
            target if target in section_ids else raw_target if raw_target in section_ids else None
        )
        cards.append(_quick_position_card(key, planet.label, sign_label(report.chart, planet), reading_target))
    quality = report.chart.input_quality
    ascendant = report.chart.angles.get("ascendant")
    if (
        report.chart.planets
        and quality.angles_available
        and quality.time_precision != TimePrecision.UNKNOWN
        and ascendant is not None
        and math.isfinite(ascendant)
    ):
        ascendant_target = next(
            (key for key in ("section-ascendant", "section-asc", "section-houses") if key in section_ids), None
        )
        sign = "Знак меняется" if quality.ascendant_changes_sign else zodiac_sign(ascendant)
        cards.append(_quick_position_card("ascendant", "Асцендент", sign, ascendant_target))
    return f'<div class="quick-positions" aria-label="Основные позиции">{"".join(cards)}</div>' if cards else ""


def _quick_position_card(key: str, label: str, sign: str, target: str | None) -> str:
    tag = "a" if target else "article"
    href = f' href="#{html.escape(target, quote=True)}"' if target else ""
    arrow = f'<span class="point-arrow" aria-hidden="true">{_ui_icon("chevron")}</span>' if target else ""
    return (
        f'<{tag} class="quick-position" data-point="{key}"{href}>'
        f'<span class="point-symbol" aria-hidden="true">{_ui_icon(key)}</span>'
        f'<span class="point-label">{html.escape(label)}</span>'
        f"<strong>{html.escape(sign)}</strong>"
        f"{arrow}</{tag}>"
    )


def _calculation_note_html(report: NatalReport) -> str:
    if not report.chart.planets:
        return ""
    quality = report.chart.input_quality
    notes: list[str] = []
    if quality.time_precision == TimePrecision.UNKNOWN:
        notes.append("Время рождения неизвестно. Карта на местный полдень, дома и Асцендент скрыты.")
    elif quality.time_precision == TimePrecision.APPROXIMATE:
        notes.append("Время рождения примерное. Дома и Асцендент приблизительны.")
    elif quality.time_precision == TimePrecision.RANGE:
        notes.append("Карта на середину интервала. Дома и Асцендент приблизительны.")
    if quality.ascendant_changes_sign:
        notes.append("За это время Асцендент меняет знак.")
    if quality.moon_uncertainty:
        span = "в указанном интервале" if quality.time_precision == TimePrecision.RANGE else "в течение дня"
        notes.append(f"Знак или аспекты Луны могут меняться {span}.")
    return f'<p class="calculation-note">{html.escape(" ".join(notes))}</p>' if notes else ""


def _reading_path_html(report: NatalReport, sections: list[ReportSection]) -> str:
    ids = {section.id for section in sections}
    links: list[tuple[str, str]] = []
    if report.chart.planets:
        if report.chart.destiny_matrix:
            links.append((_first_natal_section_id(sections), "Натальная карта"))
        else:
            links.extend(
                [
                    ("section-identity", "Личность"),
                    ("section-relationships", "Отношения"),
                    ("section-work-money", "Работа и деньги"),
                    ("section-aspects", "Аспекты"),
                ]
            )
    if report.chart.destiny_matrix:
        links.append(("section-destiny-matrix", "Матрица судьбы"))
        if not report.chart.planets:
            links.extend([("section-destiny-relationships", "Отношения"), ("section-destiny-money", "Денежный канал")])
        links.append(("section-destiny-periods", "Возрастные периоды"))
    anchors = "".join(f'<a href="#{html.escape(key, quote=True)}">{label}</a>' for key, label in links if key in ids)
    return f'<nav class="reading-path" aria-label="Быстрые переходы">{anchors}</nav>' if anchors else ""


def _first_natal_section_id(sections: list[ReportSection]) -> str:
    for section in sections:
        if not section.id.lower().startswith("section-destiny"):
            return section.id
    return "chapters"


def _position_group(key: str, title: str, cards: list[str], note: str = "") -> str:
    if not cards:
        return ""
    description = f"<p>{html.escape(note)}</p>" if note else ""
    return (
        f'<details id="positions-{key}" class="position-group">'
        f"<summary>{html.escape(title)}<span>{len(cards)}</span></summary>"
        f'{description}<div class="positions-grid">{"".join(cards)}</div></details>'
    )


def _position_cards(report: NatalReport, sections: list[ReportSection]) -> str:
    chart = report.chart
    section_ids = {section.id for section in sections}
    planets = [
        _position_card(
            _planet_target_section(p.key, section_ids),
            _point_meaning(p.key),
            p.label,
            planet_details(chart, p),
            key=f"planet-{p.key}",
            headline=sign_label(chart, p),
            reading=planet_reading(chart, p),
        )
        for p in chart.planets
    ]
    groups = [_position_group("planets", "Положения в знаках", planets)]
    labels = {planet.key: planet.label for planet in chart.planets}
    aspects = []
    for index, aspect in enumerate(sorted(chart.aspects, key=lambda item: item.orb)):
        pair, name, orb = aspect_description(aspect, labels)
        angle = ASPECT_ANGLES.get(aspect.aspect)
        note = f"Отклонение от {angle}° (орб) — {orb}" if angle is not None else f"Орб {orb}"
        if chart.input_quality.moon_uncertainty and "moon" in {aspect.point_a, aspect.point_b}:
            note += ". При другом времени рождения эта связь может измениться."
        aspects.append(
            _position_card(
                None,
                aspect_meaning(aspect),
                pair,
                name.capitalize(),
                key=f"aspect-{index}",
                headline=aspect_takeaway(aspect),
                reading=aspect_reading(aspect),
                formula=note,
                connection=(aspect.point_a, aspect.point_b, aspect.aspect),
            )
        )
    groups.append(
        _position_group(
            "aspects",
            "Аспекты",
            aspects,
            "Аспект — это угол между двумя планетами. Отклонение от точного угла называют орбом. Чем он меньше, тем выше пара в списке.",
        )
    )
    if chart.input_quality.time_precision != TimePrecision.UNKNOWN:
        groups.append(_houses_group(chart, section_ids))
    if chart.destiny_matrix:
        groups.append(_matrix_groups(chart.destiny_matrix, section_ids))
    return "".join(groups) or "<p>Расчётные данные для этого отчёта недоступны.</p>"


def _houses_group(chart: ChartData, section_ids: set[str]) -> str:
    quality = chart.input_quality
    cards = []
    if quality.angles_available:
        for angle, label, theme in (
            ("ascendant", "Асцендент", "Первое впечатление и начало дел"),
            ("mc", "Середина неба (MC)", "Роль в обществе и профессиональные цели"),
        ):
            longitude = chart.angles.get(angle)
            if longitude is not None and math.isfinite(longitude):
                target = next((key for key in (f"section-{angle}", "section-houses") if key in section_ids), None)
                cards.append(_position_card(target, theme, label, f"{zodiac_sign(longitude)} {degree_text(longitude)}"))
    if quality.houses_available:
        for house in chart.houses:
            cards.append(
                _position_card(
                    "section-houses" if "section-houses" in section_ids else None,
                    HOUSE_TOPICS.get(house.number, ""),
                    f"Дом {house.number}",
                    f"{house.sign} {degree_text(house.cusp_longitude)}",
                )
            )
    note = "Первый дом начинается на Асценденте. В равнодомной системе каждый дом занимает 30 градусов."
    if quality.time_precision == TimePrecision.RANGE:
        note += " Указаны положения на середину интервала."
        if quality.ascendant_changes_sign:
            note += " В пределах интервала меняется знак Асцендента."
    elif quality.time_precision == TimePrecision.APPROXIMATE:
        note += " При примерном времени границы домов могут смещаться."
    return _position_group("houses", "Углы и дома", cards, note)


def _matrix_groups(matrix: DestinyMatrixData, section_ids: set[str]) -> str:
    formulas = matrix_calculations(matrix)
    main: list[str] = []
    rays: list[str] = []
    for position in sorted(matrix.positions, key=lambda item: item.key != "center"):
        group = rays if position.kind == "intermediate" else main
        reading = matrix_point_reading(position)
        group.append(
            _position_card(
                _destiny_target_section(position.key, section_ids),
                position.theme,
                position.label,
                f"{position.arcana}. {position.arcana_label}",
                key=f"matrix-{position.key}",
                reading=reading,
                formula=formulas.get(position.key, ""),
            )
        )
    lines = []
    by_key = {p.key: p for p in matrix.positions}
    for line in matrix.lines:
        headline, reading = matrix_line_reading(line, by_key)
        target = {
            "love_line": "section-destiny-relationships",
            "money_line": "section-destiny-money",
            "karmic_tail": "section-destiny-energy",
        }.get(line.key, "section-destiny-lineage")
        lines.append(
            _position_card(
                target if target in section_ids else None,
                "",
                line.label,
                line.summary,
                key=f"line-{line.key}",
                headline=headline,
                reading=reading,
            )
        )
    return (
        _position_group(
            "matrix",
            "Числа матрицы",
            main,
            "В этой системе 22 аркана. Если число больше 22, складываем его цифры. Повторяем, пока не получим число от 1 до 22. Здесь 8 — Сила, 11 — Справедливость.",
        )
        + _position_group(
            "rays",
            "Точки на лучах",
            rays,
            "Сначала складываем числа в центре и на краю луча. Число в середине луча складываем по очереди с каждым из них.",
        )
        + _position_group("lines", "Линии матрицы", lines)
    )


def _position_card(
    section_id: str | None,
    category: str,
    title: str,
    detail: str,
    *,
    key: str = "",
    reading: str = "",
    formula: str = "",
    headline: str = "",
    connection: tuple[str, str, str] | None = None,
) -> str:
    tag = "a" if section_id else "article"
    href = f' href="#{html.escape(section_id, quote=True)}"' if section_id else ""
    anchor = f' id="{html.escape(key, quote=True)}"' if key else ""
    if headline:
        anchor += f' data-headline="{html.escape(headline, quote=True)}"'
    if connection:
        first, second, kind = (html.escape(value, quote=True) for value in connection)
        anchor += f' data-pair="{first} {second}" data-kind="{kind}"'
    hint = f"<span>{html.escape(category)}</span>" if category else ""
    note = f"<small>{html.escape(reading)}</small>" if reading else ""
    if formula:
        note += f'<div class="point-formula">{html.escape(formula)}</div>'
    return (
        f'<{tag} class="position-card"{href}{anchor}>{hint}<strong>{html.escape(title)}</strong>'
        f"<p>{html.escape(detail)}</p>{note}</{tag}>"
    )


def _planet_target_section(planet_key: str, section_ids: set[str]) -> str | None:
    raw = f"section-{planet_key.lower()}"
    target = _PLANET_SECTION_TARGETS.get(raw, raw)
    return next((key for key in (target, raw) if key in section_ids), None)


_CHAPTER_TOPICS = {
    "section-summary": "Главное",
    "section-gift": "Ваш дар",
    "section-hurt": "Уязвимость",
    "section-partner": "В паре",
    "section-advice": "Совет кота",
    "section-love": "Любовь",
    "section-destiny-portrait": "Взгляд кота",
    "section-destiny-matrix": "Сильная сторона",
    "section-destiny-comfort": "Отдых",
    "section-destiny-relationships": "Отношения",
    "section-destiny-money": "Работа и деньги",
    "section-destiny-lineage": "Семья",
    "section-destiny-self-search": "Первое впечатление",
    "section-destiny-socialization": "Дружба",
    "section-destiny-spiritual": "Ценности",
    "section-destiny-energy": "Усталость",
    "section-destiny-periods": "По десятилетиям",
}


def _section_category(section: ReportSection) -> str:
    section_id = section.id.lower()
    if section_id in _CHAPTER_TOPICS:
        return _CHAPTER_TOPICS[section_id]
    title = section.title.lower()
    if "destiny" in section_id or "матриц" in title:
        return "Матрица судьбы"
    if section_id == "section-identity":
        return "Характер"
    if section_id == "section-ascendant":
        return "Асцендент"
    if "work-money" in section_id or "деньг" in title or "работ" in title or "реализац" in title:
        return "Работа и деньги"
    if "relationship" in section_id or "отнош" in title or "близост" in title:
        return "Отношения"
    if "shadow" in section_id or "тен" in title or "сценари" in title:
        return "Привычки"
    if "emotion" in section_id or "эмоци" in title or "восстанов" in title:
        return "Эмоции"
    if "thinking" in section_id or "мышлен" in title or "реч" in title:
        return "Мышление"
    if "love" in section_id or "любов" in title or "ценност" in title:
        return "Ценности"
    if "action" in section_id or "действ" in title or "конфликт" in title:
        return "Действие"
    if "growth" in section_id or "рост" in title:
        return "Практика"
    if "aspect" in section_id or "аспект" in title:
        return "Внутренние связи"
    if "house" in section_id or "дом" in title or "asc" in section_id or "mc" in section_id:
        return "Сферы жизни"
    if "summary" in section_id or "резюме" in title:
        return "Главное"
    point_key = section_id.removeprefix("section-")
    return _point_meaning(point_key)


def _point_meaning(point_key: str) -> str:
    return POINT_MEANINGS.get(point_key.lower(), "Личная динамика")


def _excerpt(markdown: str, limit: int = 220) -> str:
    compact = re.sub(r"\s+", " ", markdown).strip()
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1].rstrip() + "…"


def _plain_text_excerpt(markdown: str, limit: int = 220) -> str:
    text = re.sub(r"!\[([^\]]*)\]\([^)]+\)", r"\1", markdown)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
    text = re.sub(r"__([^_]+)__", r"\1", text)
    text = re.sub(r"\*([^*]+)\*", r"\1", text)
    text = re.sub(r"_([^_]+)_", r"\1", text)
    text = re.sub(r"^\s{0,3}#{1,6}\s*", "", text, flags=re.MULTILINE)
    text = re.sub(r"<[^>]+>", "", text)
    return _excerpt(html.unescape(text), limit)


def build_telegraph_markdown(report: NatalReport) -> str:
    display_sections = _display_sections(report)
    lines = [f"# {report_title(report)}", "", _READING_NOTE, ""]
    if report.hosted_url:
        lines.extend([f"Интерактивная версия: {report.hosted_url}", ""])
    digest = reading_digest(report.chart, display_sections)
    if digest:
        lines.extend(["## Главное за минуту", ""])
        lines.extend(f"- **{topic}** — {takeaway}" for _, topic, takeaway in digest)
    for section in display_sections:
        lines.extend(
            [
                "",
                f"## {plain_reading_text(section.title)}",
                "",
                plain_reading_text(strip_user_facing_blocked_notes(section.body_markdown)),
            ]
        )
    if report.chart.planets:
        lines.extend(["", "## Детали расчёта", "", "## Планеты", "", "| Точка | Знак | Градус |", "|---|---:|---:|"])
        for planet in report.chart.planets:
            lines.append(
                f"| {planet.label} | {sign_label(report.chart, planet)} | {degree_text(planet.degree_in_sign) if planet.key not in report.chart.input_quality.possible_signs else '—'} |"
            )
    if report.chart.aspects:
        lines.extend(["", "## Аспекты", "", "| Точки | Аспект | Орб |", "|---|---:|---:|"])
        labels = {planet.key: planet.label for planet in report.chart.planets}
        for aspect in report.chart.aspects:
            pair, name, orb = aspect_description(aspect, labels)
            lines.append(f"| {pair} | {name} | {orb} |")
    if report.chart.destiny_matrix:
        lines.extend(["", "## Матрица судьбы", "", "| Позиция | Аркан | Тема |", "|---|---:|---|"])
        for position in report.chart.destiny_matrix.positions:
            if position.kind != "primary":
                continue
            lines.append(f"| {position.label} | {position.arcana}. {position.arcana_label} | {position.theme} |")
    if report.chart.planets:
        lines.extend(["", _GEONAMES_ATTRIBUTION_MARKDOWN])
    markdown = "\n".join(lines)
    markdown = re.sub(r"<\s*/?\s*svg\b.*?>", "", markdown, flags=re.IGNORECASE | re.DOTALL)
    markdown = re.sub(r"<\s*/?\s*script\b.*?>", "", markdown, flags=re.IGNORECASE | re.DOTALL)
    markdown = re.sub(r"javascript:", "", markdown, flags=re.IGNORECASE)
    return markdown


def _sanitize_hosted_body(value: str) -> str:
    def clean_link(match: re.Match[str]) -> str:
        url = re.sub(r"[\x00-\x20\x7f]+", "", html.unescape(match.group("url")))
        try:
            scheme = urlsplit(url).scheme.lower()
        except ValueError:
            return ""
        if scheme not in {"", "https", "http", "mailto", "tel", "tg"}:
            return ""
        return match.group(0)

    return re.sub(r'\s+href="(?P<url>[^"]*)"', clean_link, value, flags=re.IGNORECASE)


def _sanitize_hosted_svg(value: str, redirects: dict[str, str]) -> str:
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)", value, flags=re.IGNORECASE):
        return ""
    try:
        root = ET.fromstring(value)
    except ET.ParseError:
        return ""
    allowed_tags = {
        "svg",
        "g",
        "a",
        "title",
        "desc",
        "defs",
        "circle",
        "ellipse",
        "rect",
        "line",
        "polyline",
        "polygon",
        "path",
        "text",
        "tspan",
        "radialGradient",
        "linearGradient",
        "stop",
        "filter",
        "feGaussianBlur",
        "feMerge",
        "feMergeNode",
        "feDropShadow",
        "clipPath",
        "mask",
        "marker",
    }
    allowed_attrs = {
        "id",
        "class",
        "role",
        "aria-labelledby",
        "aria-label",
        "viewBox",
        "width",
        "height",
        "x",
        "y",
        "x1",
        "y1",
        "x2",
        "y2",
        "cx",
        "cy",
        "r",
        "rx",
        "ry",
        "d",
        "points",
        "transform",
        "fill",
        "fill-opacity",
        "stroke",
        "stroke-width",
        "stroke-opacity",
        "stroke-dasharray",
        "stroke-linecap",
        "stroke-linejoin",
        "opacity",
        "filter",
        "text-anchor",
        "dominant-baseline",
        "font-family",
        "font-size",
        "font-weight",
        "dx",
        "dy",
        "offset",
        "stop-color",
        "stop-opacity",
        "gradientUnits",
        "gradientTransform",
        "stdDeviation",
        "result",
        "in",
        "flood-color",
        "flood-opacity",
        "clip-path",
        "mask",
        "preserveAspectRatio",
        "href",
        "data-house",
        "data-aspect",
        "data-position",
        "data-planet",
        "data-points",
        "data-marker",
        "data-line",
        "data-line-points",
        "data-kind",
        "marker-start",
        "marker-mid",
        "marker-end",
        "markerWidth",
        "markerHeight",
        "refX",
        "refY",
        "orient",
        "markerUnits",
    }
    paint_attrs = {"fill", "stroke", "stop-color", "flood-color"}
    local_ref = re.compile(r"#[a-zA-Z_][\w.-]*\Z")
    local_url = re.compile(r"url\(#[a-zA-Z_][\w.-]*\)\Z")
    safe_paint = re.compile(
        r"(?:#[0-9a-fA-F]{3,8}|none|currentColor|transparent|[a-zA-Z]+|var\(--(?:chart|matrix)-[a-z-]+,\s*#[0-9a-fA-F]{6}\))\Z"
    )

    def clean(element: ET.Element) -> None:
        element.tag = element.tag.rsplit("}", 1)[-1]
        for child in list(element):
            if child.tag.rsplit("}", 1)[-1] not in allowed_tags:
                element.remove(child)
            else:
                clean(child)
        attributes = dict(element.attrib)
        element.attrib.clear()
        for raw_name, attribute in attributes.items():
            name = raw_name.rsplit("}", 1)[-1]
            if name not in allowed_attrs:
                continue
            attribute = attribute.strip()
            if name == "href":
                attribute = redirects.get(attribute, attribute)
                if not local_ref.fullmatch(attribute):
                    continue
            if name in {
                "filter",
                "clip-path",
                "mask",
                "marker-start",
                "marker-mid",
                "marker-end",
            } and not local_url.fullmatch(attribute):
                continue
            if name in paint_attrs and not (safe_paint.fullmatch(attribute) or local_url.fullmatch(attribute)):
                continue
            element.set(name, attribute)

    if root.tag.rsplit("}", 1)[-1] != "svg":
        return ""
    clean(root)
    root.set("xmlns", "http://www.w3.org/2000/svg")
    if root.find(".//a[@href]") is not None:
        root.set("role", "group")
    return apply_chart_palette(ET.tostring(root, encoding="unicode"))


def _is_safe_external_url(value: str) -> bool:
    normalized = value.strip().lower()
    return normalized.startswith("https://")


def report_title(report: NatalReport) -> str:
    has_natal = bool(report.chart.planets)
    has_matrix = report.chart.destiny_matrix is not None
    if has_natal and has_matrix:
        return "Натальная карта и матрица судьбы"
    if has_matrix:
        return "Матрица судьбы"
    return "Натальная карта"


def _hosted_wheel(report: NatalReport, redirects: dict[str, str]) -> str:
    if not report.svg.strip():
        return ""
    svg = _sanitize_hosted_svg(report.svg, redirects)
    if 'data-points="' in svg or 'data-aspect="' not in svg or 'aria-labelledby="chart-title chart-desc"' not in svg:
        return svg
    keys = {planet.key for planet in report.chart.planets}
    aspects = report.chart.aspects
    if not aspects or any(a.point_a not in keys or a.point_b not in keys for a in aspects):
        return svg
    return _sanitize_hosted_svg(render_chart_svg(report.chart), redirects)


def _visual_layers(report: NatalReport, sections: list[ReportSection], reading_html: str) -> str:
    layers: list[str] = []
    ids = {section.id for section in sections}
    chart = report.chart
    if chart.planets or chart.destiny_matrix is None:
        redirects = {
            f"#section-{planet.key}": f"#planet-{planet.key}"
            for planet in chart.planets
            if not _planet_target_section(planet.key, ids)
        }
        svg = _hosted_wheel(report, redirects)
        aside = _quick_positions_html(report, sections)
        if svg or aside:
            layers.append(_visual_stage_html("chart", "Натальная карта", svg, aside))
    if chart.destiny_matrix is not None:
        fallback = "#section-destiny-periods" if "section-destiny-periods" in ids else "#positions"
        redirects = {f"#period-{age}": fallback for age in range(0, 80, 10) if f'id="period-{age}"' not in reading_html}
        svg = _sanitize_hosted_svg(render_destiny_matrix_svg(chart.destiny_matrix), redirects)
        aside = (
            '<p class="matrix-note">Возраст по краю круга ведёт к разбору десятилетия.</p>'
            if "section-destiny-periods" in ids
            else ""
        )
        layers.append(_visual_stage_html("matrix", "Матрица судьбы", svg, aside))
    switch = (
        '<div class="diagram-switch" role="group" aria-label="Выберите схему" hidden>'
        '<button type="button" aria-pressed="true" aria-controls="chart-stage">Натальная карта</button>'
        '<button type="button" aria-pressed="false" aria-controls="matrix-stage">Матрица судьбы</button></div>'
        if len(layers) > 1
        else ""
    )
    return switch + "".join(layers)


def _aspect_legend(svg: str) -> str:
    groups = (
        ("harmonious", {"trine": "Трин", "sextile": "Секстиль"}),
        ("tense", {"square": "Квадрат", "opposition": "Оппозиция"}),
        ("conjunction", {"conjunction": "Соединение"}),
    )
    items = []
    for color, names in groups:
        labels = [label for key, label in names.items() if f'data-aspect="{key}"' in svg]
        if labels:
            items.append(f'<span class="{color}">{", ".join(labels).capitalize()}</span>')
    return f'<div class="aspect-key">{"".join(items)}</div>' if items else ""


def _visual_stage_html(kind: str, title: str, svg: str, aside: str) -> str:
    diagram_id = f"{kind}-diagram"
    hint = "Выберите планету" if kind == "chart" else "Выберите число"
    legend = _aspect_legend(svg) if kind == "chart" else ""
    mode_switch = (
        '<div class="chart-modes" role="group" aria-label="Что показать на карте" hidden>'
        '<button type="button" data-chart-mode="aspect">Связи</button>'
        '<button type="button" data-chart-mode="planet">Планеты</button></div>'
        if legend
        else ""
    )
    aspect_tools = (
        '<div class="aspect-tools" hidden><span class="aspect-count"></span>'
        '<button type="button" class="all-aspects" aria-controls="chart-diagram" aria-pressed="false">Все линии</button></div>'
        if legend
        else ""
    )
    visual = (
        f'<div class="{kind}-stage"><div class="visual-tools">'
        f'<span class="diagram-label">{html.escape(title)}</span>'
        f'<span class="diagram-hint" hidden>{hint}</span>{mode_switch}'
        f'<button type="button" class="visual-zoom-toggle" aria-controls="{diagram_id}" '
        'aria-pressed="false" hidden>Увеличить</button></div>'
        f'<div id="{diagram_id}" class="visual-scroll" tabindex="0" '
        f'role="region" aria-label="{html.escape(title)}: схема с прокруткой">'
        f"{svg}</div>{aspect_tools}{legend}</div>"
        if svg
        else ""
    )
    return (
        f'<section id="{kind}-stage" class="diagram-stage" aria-label="{html.escape(title)}">{visual}'
        '<div class="diagram-aside">'
        '<div class="point-reader" hidden>'
        '<div class="point-controls">'
        '<button type="button" class="point-prev" aria-label="Предыдущая точка"></button>'
        f'<select aria-label="{hint}" class="point-picker"></select>'
        '<button type="button" class="point-next" aria-label="Следующая точка"></button></div>'
        '<div class="point-content" aria-live="polite" aria-atomic="true">'
        '<h2 class="point-value"></h2><p class="point-topic"></p><p class="point-reading"></p>'
        '<p class="point-question reflection"></p><div class="related-aspects" hidden></div>'
        '<details class="point-math" hidden><summary>Детали расчёта</summary>'
        '<p class="point-calculation"></p></details>'
        '<a class="point-link">Читать разбор</a></div></div>'
        f"{aside}</div></section>"
    )


def _destiny_target_section(position_key: str, section_ids: set[str]) -> str | None:
    target_by_position = {
        "center": "section-destiny-matrix",
        "portrait": "section-destiny-self-search"
        if "section-destiny-self-search" in section_ids
        else "section-destiny-matrix",
        "higher_self": "section-destiny-spiritual",
        "soul_task": "section-destiny-socialization",
        "comfort": "section-destiny-comfort",
        "female_talent": "section-destiny-relationships",
        "money_channel": "section-destiny-money",
        "male_talent": "section-destiny-lineage",
        "karmic_tail": "section-destiny-energy",
    }
    if position_key.startswith("axis_"):
        position_key = {"top": "higher_self", "right": "soul_task", "bottom": "comfort", "left": "portrait"}.get(
            position_key.split("_")[1], position_key
        )
    target = target_by_position.get(position_key)
    return target if target in section_ids else None
