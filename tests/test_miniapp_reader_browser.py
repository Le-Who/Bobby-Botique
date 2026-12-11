"""Memory deletion and Reader controls in the actual rendered browser pages."""

import json
import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from jinja2 import Environment, FileSystemLoader

from app.utils.reader_utils import extract_toc, markdown_to_reader_html

pytestmark = pytest.mark.browser


def _run_page(page_name: str, scenario: str, *, probe="miniapp_reader_probe.cjs", **fixtures) -> None:
    root = Path(__file__).resolve().parents[1]
    node = shutil.which("node")
    if node is None:
        if os.getenv("GEMAIBOT_REQUIRE_BROWSER_TESTS") == "1":
            pytest.fail("Required UI regression needs Node.js")
        pytest.skip("UI regression needs Node.js")
    template = Environment(loader=FileSystemLoader(root / "app/templates"), autoescape=True).get_template(
        page_name + ".html"
    )
    body_html = (
        '<h1 id="overview">Overview</h1><p>Readable answer.</p>'
        + "<p>Independent browser fixture.</p>" * 50
        + '<h2 id="details">Details</h2><p>Second section.</p>'
    )
    toc = [
        {"level": "h1", "anchor": "overview", "text": "Overview"},
        {"level": "h2", "anchor": "details", "text": "Details"},
    ]
    if scenario in {"bionic_text", "bionic_selection", "bionic_fallback"}:
        body_html = (
            '<p id="words">Привет Bobby ёжик мир. 𐐀𐐁𐐂𐐃 👩‍🚀 &lt; 3 &amp; 4</p>'
            '<p><code>строка</code><a href="#test">пример</a><strong>привет</strong>'
            "<b>важно</b></p><pre>First</pre>"
        )
    if scenario == "highlight_assets":
        markdown = fixtures["markdown"]
        toc = extract_toc(markdown)
        body_html = markdown_to_reader_html(markdown, toc)
    if scenario == "code_actions":
        fences = "\n".join(f"```{lang}\n{snippet}```" for lang, snippet in fixtures["snippets"])
        body_html = markdown_to_reader_html(fences, [])
    if scenario == "untrusted_content":
        markdown = (
            "# </script><script>window.readerInjected=true</script>\n\n## Details\n\n"
            "[Unsafe](javascript:readerInjected=true) [Safe](https://example.test/read?a=1&b=2)"
        )
        toc = extract_toc(markdown)
        body_html = markdown_to_reader_html(markdown, toc)
    if scenario == "toc_duplicates":
        filler = "\n\n".join(f"Строка маршрута {n}." for n in range(22))
        markdown = "\n\n".join(
            f"## {title}\n\n{marker}\n\n{filler}"
            for title, marker in [
                ("Карта", "Введение."),
                ("Порт", "Северная стоянка."),
                ("Порт", "Южная стоянка."),
                ("Порт-1", "Запасная стоянка."),
            ]
        )
        toc = extract_toc(markdown)
        body_html = markdown_to_reader_html(markdown, toc)
    if scenario.startswith("reader_shell_"):
        title = "Content" if scenario == "reader_shell_before" else "TOC-FAB"
        filler = "\n\n".join(f"Запись в журнале, строка {i}." for i in range(22))
        markdown = "\n\n".join(
            f"## {name}\n\n{marker}\n\n{filler}"
            for name, marker in [("Карта", "Начало."), (title, "Основная стоянка."), (title, "Другая стоянка.")]
        )
        toc = extract_toc(markdown)
        body_html = markdown_to_reader_html(markdown, toc)
    html = template.render(
        body_html=body_html,
        toc=toc,
        source_label="Synthetic test",
        uid="synthetic-reader",
        telegraph_fallback_url="",
    )
    result = subprocess.run(
        [node, probe],
        input=json.dumps({"pageName": page_name, "scenario": scenario, "html": html, **fixtures}),
        cwd=root / "tests/browser",
        capture_output=True,
        encoding="utf-8",
        timeout=25,
    )
    if result.returncode and "Cannot find module 'playwright'" in result.stderr:
        if os.getenv("GEMAIBOT_REQUIRE_BROWSER_TESTS") != "1":
            pytest.skip("UI regression needs locked Playwright dependencies")
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    "scenario", ["graph_navigation", "graph_dismiss", "graph_drag", "graph_keyboard", "graph_projection"]
)
@pytest.mark.asyncio
async def test_graph_opens_from_memory_and_returns_without_stale_work(scenario, monkeypatch):
    from app import database
    from app.web import quart_app
    from app.web_miniapp import _api_graph_data_leased
    from tests.test_miniapp_authorization import _GraphConnection, _GraphPool

    nodes = [
        {"id": 1, "entity_name": "One", "entity_type": "person"},
        {"id": 2, "entity_name": "Two", "entity_type": "location"},
    ]
    edges = [{"source_node": 1, "target_node": 2, "predicate": "visits", "weight": 0.7, "is_core": False}]
    if scenario == "graph_projection":
        nodes = [{"id": i, "entity_name": f"Node {i}", "entity_type": "person"} for i in range(1, 151)]
        endpoints = [(i, (i - 1 + step) % 150 + 1) for i in range(1, 151) for step in (1, 2)]
        endpoints.extend([(150, 150), (150, 1), (999, 1)])
        edges = [{**edges[0], "source_node": src, "target_node": tgt} for src, tgt in endpoints]
    monkeypatch.setattr(database.db_manager, "pool", _GraphPool(_GraphConnection()))
    monkeypatch.setattr(database, "set_user_context", AsyncMock())
    monkeypatch.setattr(database, "db_query", AsyncMock(side_effect=[[{"ltm_enabled": True}], nodes, edges]))
    async with quart_app.test_request_context("/webapp/api/graph?limit=150"):
        response = await _api_graph_data_leased(42, 9)
        snapshot = await response.get_json()
    _run_page("miniapp", scenario, graph=snapshot)


@pytest.mark.parametrize(
    "scenario", ["filter_paging", "filter_sparse_pages", "filter_retry_nav", "filter_invalid_rows"]
)
def test_memory_filter_follows_current_input_after_each_page_load(scenario):
    _run_page("miniapp", scenario)


@pytest.mark.parametrize(
    "scenario",
    [
        "undo",
        "timer_delete",
        "unload_flush",
        "delete_failure",
        "reload_delete",
        "navigate_delete",
        "reload_failure",
        "reload_undo",
    ],
)
def test_memory_delete_window_has_exact_request_and_visible_result(scenario):
    _run_page("miniapp", scenario)


@pytest.mark.parametrize(
    "scenario",
    [
        "tts_toggle",
        "tts_hidden",
        "tts_error",
        "tts_reload",
        "tts_navigate",
        "tts_close",
        "toc",
        "toc_duplicates",
        "reader_shell_before",
        "reader_shell_after",
        "clipboard_error",
        "bionic_text",
        "bionic_selection",
        "bionic_fallback",
        "untrusted_content",
    ],
)
def test_reader_controls_have_observable_browser_results(scenario):
    _run_page("reader", scenario)


@pytest.mark.parametrize("fenced", [False, True], ids=["inline-only", "fenced-listing"])
def test_reader_highlight_assets_do_not_gate_plain_articles(fenced):
    markdown = "# Обзор\n\nСтрока с `примером`.\n\n## Подробности\n\nПолный ответ."
    if fenced:
        markdown += '\n\n```python\nprint("ёж & <лёд>")\n```'
        markdown += "\n\n```javascript\nconst n = 3;\n```\n\n```unknownlang\nn < 3\n```"
    _run_page("reader", "highlight_assets", probe="reader_highlight_probe.cjs", markdown=markdown, fenced=fenced)


def test_reader_code_actions_keep_literal_program_text():
    snippets = [
        ("python", "return n % 2  # 90%\n"),
        ("go", 'query := "/a%2Fb?q=%D1%91&n=%2525"\r\n// чай 🧪 &amp; <x>\rконец\n'),
        ("text", ""),
    ]
    _run_page("reader", "code_actions", probe="reader_code_actions_probe.cjs", snippets=snippets)


def test_memory_window_keeps_all_matches_reachable_with_bounded_rows():
    _run_page("miniapp", "memory_window", probe="miniapp_memory_window_probe.cjs")


@pytest.mark.parametrize("scenario", ["delete_cursor_sequential", "delete_cursor_parallel", "delete_cursor_navigation"])
def test_local_memory_writes_keep_remaining_rows_pageable(scenario):
    _run_page("miniapp", scenario)


def test_only_completed_primary_swipe_can_delete_a_memory():
    _run_page("miniapp", "memory_swipe_ownership")
