import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from app.natal.models import ChartData, InputQuality, NatalReport, PlanetPosition, ReportSection, TimePrecision


@pytest.fixture(autouse=True)
def enable_natal_reports(monkeypatch):
    monkeypatch.setattr("app.web_miniapp.settings.NATAL_REPORTS_ENABLED", True)


def _run_browser_regression(payload: dict, scenario: str) -> None:
    browser_root = Path(__file__).resolve().parent / "browser"
    required = os.getenv("GEMAIBOT_REQUIRE_BROWSER_TESTS") == "1"
    node = shutil.which("node")
    if node is None:
        if required:
            pytest.fail("Required browser regression cannot run: Node.js is missing")
        pytest.skip("Node.js is needed for the optional browser regression")
    probe = subprocess.run(
        [node, "-e", "require.resolve('playwright')"],
        cwd=browser_root,
        capture_output=True,
        encoding="utf-8",
        timeout=10,
    )
    if probe.returncode:
        if required:
            pytest.fail("Required browser regression cannot run: install tests/browser dependencies with npm ci")
        pytest.skip("Playwright is needed for the optional browser regression")
    static_root = Path(__file__).resolve().parents[1] / "app/static"
    payload["assets"] = {
        f"/static/{path.relative_to(static_root).as_posix()}": path.read_text(encoding="utf-8")
        for path in [
            static_root / "js/natal-theme.js",
            static_root / "js/natal-form.js",
            static_root / "css/natal-form.css",
            static_root / "js/natal-report.js",
            static_root / "css/natal-theme.css",
            static_root / "css/natal-report.css",
            static_root / "js/admin-api.js",
            static_root / "css/admin-theme.css",
            static_root / "css/daily-admin.css",
            *sorted((static_root / "js").glob("daily-*.js")),
        ]
        if path.exists()
    } | payload.get("assets", {})
    harness = r"""
const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const payload = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
(async () => {
  const browser = await chromium.launch({ headless: true });
  try {
    const page = await browser.newPage({
      viewport: { width: 320, height: 844 }, reducedMotion: 'reduce',
      javaScriptEnabled: payload.javascript !== false
    });
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    let submitted;
    await page.route('**/*', route => {
      const url = new URL(route.request().url());
      if (url.hostname === 'telegram.org') return route.fulfill({ body: '', contentType: 'application/javascript' });
      if (url.hostname !== 'natal.test') return route.abort();
      if (url.pathname.startsWith('/static/')) {
        const body = payload.assets[url.pathname];
        return route.fulfill({
          body: body || '', status: body === undefined ? 404 : 200,
          contentType: url.pathname.endsWith('.css') ? 'text/css' : 'application/javascript'
        });
      }
      if (url.pathname === '/webapp/api/natal/submit') {
        submitted = route.request().postDataJSON();
        return route.fulfill({ body: '{"ok":true}', contentType: 'application/json' });
      }
      return route.fulfill({ body: payload.html, contentType: 'text/html', headers: payload.headers });
    });
"""
    harness += scenario
    harness += r"""
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run(
        [node, "-e", harness],
        cwd=browser_root,
        input=json.dumps(payload),
        capture_output=True,
        encoding="utf-8",
        timeout=25,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.browser
def test_chart_follows_one_pair_at_a_time_even_when_their_longitudes_coincide():
    from app.natal.models import Aspect
    from app.natal.report_builder import build_hosted_report_html
    from app.natal.svg_renderer import render_chart_svg

    chart = ChartData(
        input_quality=InputQuality(
            time_precision=TimePrecision.UNKNOWN, houses_available=False, angles_available=False
        ),
        planets=[
            PlanetPosition(key=key, label=label, longitude=degree, sign=sign, degree_in_sign=degree % 30)
            for key, label, degree, sign in (
                ("sun", "Солнце", 359.95, "Рыбы"),
                ("moon", "Луна", 359.95, "Рыбы"),
                ("venus", "Венера", 0.1, "Овен"),
                ("uranus", "Уран", 90, "Рак"),
                ("mars", "Марс", 300.05, "Водолей"),
                ("saturn", "Сатурн", 60, "Близнецы"),
                ("mercury", "Меркурий", 120, "Лев"),
                ("jupiter", "Юпитер", 235, "Скорпион"),
            )
        ],
        aspects=[
            Aspect(point_a=a, point_b=b, aspect=kind, orb=orb)
            for a, b, kind, orb in (
                ("sun", "moon", "conjunction", 0),
                ("sun", "uranus", "square", 0.05),
                ("venus", "uranus", "square", 0.1),
                ("mercury", "mars", "opposition", 0.05),
                ("venus", "saturn", "sextile", 0.1),
                ("moon", "mercury", "trine", 0.05),
            )
        ],
    )
    report = NatalReport(
        report_id="parallel-aspects",
        user_id=1,
        chart=chart,
        svg=render_chart_svg(chart),
        sections=[
            ReportSection(
                id="section-aspects", title="Аспекты", body_markdown="**Венера и Уран — квадрат.** Связи планет."
            )
        ],
    )
    _run_browser_regression(
        {"html": build_hosted_report_html(report)},
        r"""
    await page.goto('http://natal.test/report');
    const stage = page.locator('#chart-stage');
    const picker = stage.locator('.point-picker');
    const active = stage.locator('[data-aspect].is-active');
    const lineCount = () => stage.locator('[data-aspect]').evaluateAll(nodes => nodes.filter(node => getComputedStyle(node).display !== 'none').length);
    const labels = stage.locator('.chart-caption .caption-name');
    assert.equal(await picker.locator('option').count(), 6);
    assert.equal(await active.getAttribute('data-points'), 'sun uranus');
    const stories = new Set();
    for(let i = 0; i < 6; i++){
      assert.equal(await lineCount(), 1);
      const points = (await active.getAttribute('data-points')).split(' ').sort();
      assert.deepEqual(await stage.locator('[data-planet][aria-current]').evaluateAll(nodes => nodes.map(n => n.dataset.planet).sort()), points);
      assert.deepEqual(await stage.locator('[data-marker]:visible').evaluateAll(nodes => nodes.map(n => n.dataset.marker).sort()), points);
      const names = (await picker.locator('option:checked').textContent()).split(' и ');
      assert.deepEqual(await labels.allTextContents(), names);
      const math=stage.locator('.point-math');
      assert.equal(await math.evaluate(el=>el.open),false);
      assert.doesNotMatch(await stage.locator('.point-content').innerText(), /°|орб/i);
      await math.locator('summary').click();
      assert.match(await stage.locator('.point-content').innerText(), /°/);
      const text = await stage.locator('.point-reading').textContent();
      assert.ok(text.length > 50);
      stories.add(text);
      const story = '#story-' + await picker.inputValue();
      assert.equal(await stage.locator('.point-link').getAttribute('href'), story);
      await stage.locator('.point-link').click();
      assert.equal(await page.locator('#section-aspects').evaluate(el => el.open), true);
      const destination = page.locator(story);
      assert.ok(await destination.isVisible());
      assert.ok((await destination.innerText()).includes(names.join(' и ')));
      assert.doesNotMatch(await destination.innerText(), /°|орб/i);
      assert.ok(await destination.evaluate(el => el.contains(document.activeElement)));
      await destination.locator('.show-on-chart').click();
      assert.equal(await picker.inputValue(), story.slice('#story-'.length));
      assert.equal(await lineCount(), 1);
      assert.ok(await page.evaluate(() => document.body.scrollWidth <= innerWidth));
      await stage.locator('.point-next').click();
    }
    assert.equal(stories.size, 6);
    const collisions = await stage.evaluate(root => {
      const select = root.querySelector('.point-picker');
      const bad = [];
      const saved = select.value;
      const line = root.querySelector('[data-aspect="opposition"]');
      const original = ['x1','x2','y1','y2'].map(name => [name, line.getAttribute(name)]);
      const card = document.querySelector('#positions-aspects [data-kind="opposition"]');
      select.value = card.id;
      for (let angle=0; angle<360; angle+=5) {
        const a = angle*Math.PI/180, b = (angle+188)*Math.PI/180;
        const [x1,y1,x2,y2] = [400+144*Math.cos(a),400+144*Math.sin(a),400+144*Math.cos(b),400+144*Math.sin(b)];
        Object.entries({x1,y1,x2,y2}).forEach(([key,value]) => line.setAttribute(key, value));
        select.dispatchEvent(new Event('change'));
        for (const label of root.querySelectorAll('.chart-caption tspan')) {
          const {x,y,width,height} = label.getBBox();
          const corners = [[x,y],[x+width,y],[x,y+height],[x+width,y+height]];
          const distances = corners.map(([u,v]) => ((x2-x1)*(v-y1)-(y2-y1)*(u-x1))/Math.hypot(x2-x1,y2-y1));
          if ((Math.min(...distances) < 3 && Math.max(...distances) > -3) ||
              corners.some(([u,v]) => Math.hypot(u-400,v-400)>143)) bad.push(angle);
        }
      }
      original.forEach(([name,value]) => line.setAttribute(name, value));
      select.value = saved;
      select.dispatchEvent(new Event('change'));
      return bad;
    });
    assert.deepEqual(collisions, []);
    await stage.locator('.all-aspects').click();
    assert.equal(await lineCount(), 6);
    assert.equal(await active.count(), 1);
    await stage.locator('[data-planet="moon"]').click();
    assert.equal(await picker.inputValue(), 'planet-moon');
    assert.equal(await lineCount(), 0);
    assert.equal(await stage.locator('[data-planet][aria-current]').count(), 1);
    assert.equal(await stage.locator('.related-aspects button').count(), 2);
    await stage.locator('.related-aspects button').filter({hasText:'Солнце'}).click();
    assert.equal(await lineCount(), 1);
    assert.equal(await active.getAttribute('data-aspect'), 'conjunction');
    assert.ok(await stage.locator('.joined-position').isVisible());
    assert.equal(await stage.locator('.point-connection').isVisible(),false);
    await stage.locator('.point-math summary').click();
    assert.ok((await stage.locator('.point-connection').innerText()).includes('0°'));
    await stage.locator('[data-chart-mode="planet"]').click();
    await picker.selectOption('planet-jupiter');
    assert.equal(await stage.locator('.related-aspects button').count(), 0);
    await stage.locator('[data-chart-mode="aspect"]').click();
    assert.equal(await lineCount(), 1);
    await page.setViewportSize({width:1200,height:850});
    await stage.locator('.visual-zoom-toggle').click();
    await stage.locator('.point-prev').click();
    assert.equal(await lineCount(), 1);
    await stage.locator('.point-link').click();
    assert.equal(await page.locator('#section-aspects').evaluate(el => el.open), true);
    const onChart = page.locator('#section-aspects .show-on-chart');
    assert.equal(await onChart.count(), 6);
    assert.equal(await page.locator('#section-aspects .pair-story').count(), 5);
    await page.getByRole('link',{name:'Показать на карте · Венера и Уран',exact:true}).first().click();
    assert.equal(await active.getAttribute('data-points'), 'venus uranus');
    assert.equal(await lineCount(), 1);
    assert.equal(await stage.locator('.is-zoomed').count(), 0);
    await page.locator('.report-nav [href="#positions"]').click();
    await page.locator('#positions-aspects > summary').click();
    await page.locator('#positions-aspects [data-kind="trine"] .show-on-chart').click();
    assert.equal(await active.getAttribute('data-points'), 'moon mercury');
    assert.equal(await page.evaluate(() => document.activeElement.id), 'chart-stage');
    """,
    )


@pytest.mark.asyncio
async def test_natal_report_route_returns_html(monkeypatch):
    from app.web import quart_app

    report = NatalReport(
        report_id="test-report-id-123456",
        user_id=123,
        chart=ChartData(
            input_quality=InputQuality(
                time_precision=TimePrecision.UNKNOWN,
                houses_available=False,
                angles_available=False,
            ),
            planets=[
                PlanetPosition(
                    key="sun",
                    label="Солнце",
                    longitude=325,
                    sign="Водолей",
                    degree_in_sign=25,
                )
            ],
            aspects=[],
        ),
        svg="<svg></svg>",
        sections=[ReportSection(id="section-sun", title="Солнце", body_markdown="Натальная карта")],
    )

    async def fake_get_report(report_id: str):
        assert report_id == "test-report-id-123456"
        return report

    monkeypatch.setattr("app.web_natal.get_report", fake_get_report)
    quart_app.config["TESTING"] = True
    client = quart_app.test_client()

    response = await client.get("/reports/natal/test-report-id-123456")

    assert response.status_code == 200
    body = await response.get_data(as_text=True)
    assert "<svg" in body
    assert "Натальная карта" in body
    assert response.headers["Content-Type"] == "text/html; charset=utf-8"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert response.headers["X-Frame-Options"] == "DENY"
    script_tag = re.search(r'<script\b[^>]*src="/static/js/natal-report.js"[^>]*>', body)
    assert script_tag is not None
    nonce = re.search(r'\bnonce="([^"]+)"', script_tag.group())
    assert nonce is not None
    assert f"script-src 'nonce-{nonce.group(1)}'" in response.headers["Content-Security-Policy"]
    assert (
        "'unsafe-inline'" not in response.headers["Content-Security-Policy"].split("script-src ", 1)[1].split(";", 1)[0]
    )
    assert "object-src 'none'" in response.headers["Content-Security-Policy"]
    assert "frame-ancestors 'none'" in response.headers["Content-Security-Policy"]
    for script in re.findall(r"<script\b[^>]*>", body):
        assert f'nonce="{nonce.group(1)}"' in script


@pytest.mark.asyncio
async def test_natal_report_route_returns_404_when_report_missing(monkeypatch):
    from app.web import quart_app

    async def fake_get_report(report_id: str):
        assert report_id == "missing-report-id"
        return None

    monkeypatch.setattr("app.web_natal.get_report", fake_get_report)
    quart_app.config["TESTING"] = True
    client = quart_app.test_client()

    response = await client.get("/reports/natal/missing-report-id")

    assert response.status_code == 404
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert "script-src 'none'" in response.headers["Content-Security-Policy"]


@pytest.mark.asyncio
async def test_natal_report_route_rejects_invalid_report_id_before_storage(monkeypatch):
    from app.web import quart_app

    async def fake_get_report(report_id: str):
        raise AssertionError("invalid report id must not reach storage")

    monkeypatch.setattr("app.web_natal.get_report", fake_get_report)
    quart_app.config["TESTING"] = True
    client = quart_app.test_client()

    response = await client.get("/reports/natal/invalid.report.id")

    assert response.status_code == 404


@pytest.mark.asyncio
@pytest.mark.browser
async def test_report_links_reveal_closed_sections_and_aliases_in_browser(monkeypatch):
    from app.natal.destiny_matrix import build_destiny_matrix_sections, calculate_destiny_matrix
    from app.natal.svg_renderer import render_chart_svg
    from app.web import quart_app

    matrix = calculate_destiny_matrix("1997-11-09")
    chart = ChartData(
        input_quality=InputQuality(
            time_precision=TimePrecision.UNKNOWN, houses_available=False, angles_available=False
        ),
        planets=[PlanetPosition(key="mercury", label="Меркурий", longitude=103, sign="Рак", degree_in_sign=13)],
        aspects=[],
        destiny_matrix=matrix,
    )
    report = NatalReport(
        report_id="browser-report-123456",
        user_id=123,
        chart=chart,
        svg=render_chart_svg(chart),
        sections=[
            ReportSection(id="section-summary", title="Общая картина", body_markdown="Искусственный отчет."),
            ReportSection(id="section-thinking", title="Мышление", body_markdown="Текст закрытой секции."),
            *build_destiny_matrix_sections(matrix),
        ],
    )

    async def fake_get_report(_report_id: str):
        return report

    monkeypatch.setattr("app.web_natal.get_report", fake_get_report)
    response = await quart_app.test_client().get("/reports/natal/browser-report-123456")
    assert response.status_code == 200
    _run_browser_regression(
        {
            "html": await response.get_data(as_text=True),
            "headers": {"Content-Security-Policy": response.headers["Content-Security-Policy"]},
        },
        r"""
    await page.goto('http://natal.test/report');
    assert.equal(await page.locator('#matrix-stage').isVisible(), false);
    await page.getByRole('button', {name: 'Матрица судьбы', exact: true}).click();
    assert.equal(await page.locator('#chart-stage').isVisible(), false);
    assert.ok((await page.locator('#matrix-stage .point-value').innerText()).includes('Справедливость'));
    await page.locator('#matrix-stage [data-position="portrait"]').click();
    assert.ok((await page.locator('#matrix-stage .point-value').innerText()).includes('Отшельник'));
    assert.equal(await page.locator('#matrix-stage .point-link').getAttribute('href'), '#section-destiny-self-search');
    await page.locator('#matrix-stage .point-prev').click();
    await page.locator('#matrix-stage .point-picker').selectOption('matrix-axis_left_mid');
    assert.equal(await page.locator('[data-position="axis_left_mid"]').getAttribute('aria-current'), 'true');
    assert.equal(await page.locator('#matrix-stage .point-calculation').isVisible(),false);
    await page.locator('#matrix-stage .point-math summary').click();
    assert.ok((await page.locator('#matrix-stage .point-calculation').innerText()).includes(' + '));
    for (const [ray, topic] of [['left', 'self-search'],['right', 'socialization'],['bottom', 'comfort'],['top','spiritual']]) {
      await page.locator('#matrix-stage .point-picker').selectOption('matrix-axis_' + ray + '_mid');
      assert.equal(await page.locator('#matrix-stage .point-link').getAttribute('href'), '#section-destiny-' + topic);
    }
    for (const key of ['male_line','female_line','love_line','karmic_tail','money_line']) {
      await page.locator('[data-matrix-line="' + key + '"]').click();
      const card = page.locator('#matrix-stage .point-content');
      assert.doesNotMatch(await card.innerText(), /→/);
      const heading = await card.locator('h2').innerText();
      assert.ok(heading.length > 10 && !/\d/.test(heading));
      assert.equal(await card.locator('.point-math').evaluate(el=>el.open), false);
      await card.locator('.point-math summary').click();
      assert.match(await card.locator('.point-calculation').innerText(), /→.*→/);
    }
    assert.equal(await page.locator('#matrix-stage [data-position][aria-current="true"]').count(), 3);
    assert.ok((await page.locator('#matrix-stage .point-reading').innerText()).length > 25);
    assert.equal(await page.locator('#matrix-stage .point-link').getAttribute('href'), '#section-destiny-money');
    await page.locator('#matrix-stage a[href="#period-30"]').focus();
    await page.keyboard.press('Enter');
    assert.equal(await page.locator('#period-30').evaluate(element => element.open), true);
    assert.equal(await page.evaluate(() => document.activeElement.parentElement.id), 'period-30');
    await page.locator('#section-destiny-periods > summary').click();
    await page.getByRole('button', {name: 'Натальная карта', exact: true}).click();
    await page.locator('.chart-stage svg a').click();
    assert.equal(await page.locator('#chart-stage .point-link').getAttribute('href'), '#section-thinking');
    await page.locator('#chart-stage .point-link').click();
    assert.equal(await page.evaluate(() => document.activeElement.parentElement.id), 'section-thinking');
    await page.locator('#section-thinking > summary').click();
    assert.equal(await page.locator('#section-destiny-periods').evaluate(element => element.open), false);
    await page.locator('.reading-path a[href="#section-destiny-periods"]').focus();
    await page.keyboard.press('Enter');
    assert.equal(await page.locator('#section-destiny-periods').evaluate(element => element.open), true);
    assert.equal(await page.evaluate(() => document.activeElement.parentElement.id), 'section-destiny-periods');
    await page.locator('#positions > summary').click();
    assert.equal(await page.locator('#positions .position-group[open]').count(), 0);
    await page.locator('#positions-planets > summary').click();
    await page.locator('.position-card[href="#section-thinking"]').click();
    assert.equal(await page.locator('#section-thinking').evaluate(element => element.open), true);
    await page.goto('http://natal.test/report#matrix-axis_left_mid');
    await page.locator('#matrix-axis_left_mid').waitFor();
    assert.ok(await page.locator('#positions-rays').evaluate(element => element.open));
    assert.equal(await page.locator('#positions-rays .position-card').count(),12);
    await page.goto('http://natal.test/report#section-mercury');
    assert.equal(await page.locator('#section-thinking').evaluate(element => element.open), true);
    assert.equal(await page.evaluate(() => document.activeElement.parentElement.id), 'section-thinking');
    await page.evaluate(() => {
      const outer = document.createElement('details');
      outer.id = 'outer';
      outer.innerHTML = '<summary>Outer</summary><details id="nested"><summary>Nested</summary><p id="nested-target">Text</p></details>';
      document.querySelector('main').append(outer);
      window.location.hash = '#nested-target';
    });
    await page.waitForFunction(() => document.getElementById('outer').open && document.getElementById('nested').open);
    assert.equal(await page.evaluate(() => document.activeElement.id), 'nested-target');
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
    await page.locator('.visual-zoom-toggle').first().click();
    assert.ok(await page.locator('.visual-scroll.is-zoomed svg').evaluate(element => element.getBoundingClientRect().width) >= 800);
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
""",
    )


@pytest.mark.asyncio
@pytest.mark.browser
async def test_matrix_form_skips_natal_fields_and_omits_them_from_submission_in_browser():
    from app.web import quart_app

    response = await quart_app.test_client().get("/webapp/natal-form")
    assert response.status_code == 200
    _run_browser_regression(
        {
            "html": await response.get_data(as_text=True),
            "headers": {"Content-Security-Policy": response.headers["Content-Security-Policy"]},
        },
        r"""
    await page.goto('http://natal.test/form');
    assert.equal(await page.locator('.form-slide').first().getAttribute('id'), 'report-slide');
    await page.locator('.option-card[data-value="destiny_matrix"]').click();
    assert.equal(await page.locator('.form-slide:not([hidden])').count(), 3);
    for (let index = 0; index < 12; index++) {
      await page.keyboard.press('Tab');
      assert.equal(await page.evaluate(() => document.activeElement.closest('.form-slide')?.getAttribute('aria-hidden') === 'true'), false);
    }
    await page.locator('#next-button').click();
    assert.equal(await page.locator('.form-slide[aria-hidden="false"]').getAttribute('id'), 'date-slide');
    await page.locator('#birth-day').selectOption('09');
    await page.locator('#birth-month').selectOption('11');
    await page.locator('#birth-year').selectOption('1997');
    assert.equal(await page.locator('#progress-text').textContent(), 'Шаг 2 из 3');
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
    await page.locator('#next-button').click();
    assert.equal(await page.locator('.form-slide[aria-hidden="false"]').getAttribute('id'), 'review-slide');
    assert.equal((await page.locator('#summary').innerText()).includes('Осталось заполнить'), false);
    assert.equal(await page.locator('#submit-button').isEnabled(), true);
    await page.locator('#submit-button').click();
    await page.waitForFunction(() => document.getElementById('submit-button').textContent === 'Закрыть');
    assert.deepEqual(Object.keys(submitted).sort(), ['birth_date', 'focus', 'report_type']);
    assert.equal(submitted.report_type, 'destiny_matrix');
    await page.goto('http://natal.test/form');
    await page.locator('.option-card[data-value="combined"]').click();
    await page.locator('#next-button').click();
    await page.locator('#birth-day').selectOption('09');
    await page.locator('#birth-month').selectOption('11');
    await page.locator('#birth-year').selectOption('1997');
    await page.locator('#next-button').click();
    await page.locator('[data-group="time_precision"] [data-value="exact"]').click();
    await page.locator('#birth-time').fill('10:30');
    await page.locator('#next-button').click();
    await page.locator('#city-chips .chip:not([data-value="manual"])').first().click();
    await page.locator('#next-button').click();
    for (let index = 0; index < 4; index++) await page.locator('#back-button').click();
    await page.locator('.option-card[data-value="destiny_matrix"]').click();
    await page.locator('#next-button').click();
    await page.locator('#next-button').click();
    await page.locator('#submit-button').click();
    await page.waitForFunction(() => document.getElementById('submit-button').textContent === 'Закрыть');
    assert.deepEqual(Object.keys(submitted).sort(), ['birth_date', 'focus', 'report_type']);
    assert.equal(submitted.report_type, 'destiny_matrix');
""",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["future_date", "time_range", "minimum_year"])
@pytest.mark.browser
async def test_form_enforces_supported_birth_values_before_next_step_in_browser(case):
    from app.web import quart_app

    response = await quart_app.test_client().get("/webapp/natal-form")
    assert response.status_code == 200
    _run_browser_regression(
        {
            "html": await response.get_data(as_text=True),
            "headers": {"Content-Security-Policy": response.headers["Content-Security-Policy"]},
            "case": case,
        },
        r"""
    await page.clock.setFixedTime(new Date('2026-10-02T12:00:00Z'));
    await page.goto('http://natal.test/form');
    await page.locator(`.option-card[data-value="${payload.case === 'time_range' ? 'combined' : 'destiny_matrix'}"]`).click();
    await page.locator('#next-button').click();
    if (payload.case === 'minimum_year') {
      const years = await page.locator('#birth-year option').evaluateAll(elements => elements.map(element => element.value));
      assert.ok(years.includes('1900'), 'the first supported year must be selectable');
      await page.locator('#birth-day').selectOption('01');
      await page.locator('#birth-month').selectOption('01');
      await page.locator('#birth-year').selectOption('1900');
      assert.equal(await page.locator('#next-button').isEnabled(), true);
    } else if (payload.case === 'future_date') {
      await page.locator('#birth-day').selectOption('31');
      await page.locator('#birth-month').selectOption('12');
      await page.locator('#birth-year').selectOption('2026');
      assert.equal(await page.locator('#next-button').isEnabled(), false);
      assert.equal(await page.locator('#birth-date-error').innerText(), 'Дата рождения не может быть в будущем.');
      assert.equal(await page.locator('#birth-year').getAttribute('aria-invalid'), 'true');
      await page.locator('#birth-year').selectOption('1997');
      assert.equal(await page.locator('#next-button').isEnabled(), true);
      assert.equal(await page.locator('#birth-date-error').isVisible(), false);
    } else {
      await page.locator('#birth-day').selectOption('09');
      await page.locator('#birth-month').selectOption('11');
      await page.locator('#birth-year').selectOption('1997');
      await page.locator('#next-button').click();
      await page.locator('[data-group="time_precision"] [data-value="range"]').click();
      await page.locator('#birth-time-start').fill('11:00');
      await page.locator('#birth-time-end').fill('10:00');
      assert.equal(await page.locator('#next-button').isEnabled(), false);
      assert.equal(await page.locator('#birth-time-error').innerText(), 'Диапазон времени должен заканчиваться позже начала.');
      await page.locator('#birth-time-end').fill('11:00');
      assert.equal(await page.locator('#next-button').isEnabled(), false);
      await page.locator('#birth-time-end').fill('12:00');
      assert.equal(await page.locator('#next-button').isEnabled(), true);
      assert.equal(await page.locator('#birth-time-error').isVisible(), false);
    }
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
""",
    )


@pytest.mark.asyncio
@pytest.mark.browser
@pytest.mark.parametrize(
    ("host_theme", "system_theme", "initial_theme"),
    [("dark", "light", "dark"), ("light", "dark", "light"), (None, "dark", "dark")],
)
async def test_form_theme_follows_host_or_system_without_resetting_input_in_browser(
    host_theme, system_theme, initial_theme
):
    from app.web import quart_app

    response = await quart_app.test_client().get("/webapp/natal-form")
    _run_browser_regression(
        {
            "html": await response.get_data(as_text=True),
            "headers": {"Content-Security-Policy": response.headers["Content-Security-Policy"]},
            "host_theme": host_theme,
            "system_theme": system_theme,
            "initial_theme": initial_theme,
        },
        r"""
    await page.emulateMedia({ colorScheme: payload.system_theme });
    await page.addInitScript(({ hostTheme }) => {
      const handlers = {};
      window.Telegram = { WebApp: {
        initData: hostTheme ? 'synthetic-test-session' : '',
        colorScheme: hostTheme || 'light', themeParams: {},
        onEvent(name, callback) { handlers[name] = callback; },
        ready() {}, expand() {}, close() {}
      } };
      window.changeHostTheme = theme => {
        window.Telegram.WebApp.colorScheme = theme;
        handlers.themeChanged?.();
      };
    }, { hostTheme: payload.host_theme });
    await page.goto('http://natal.test/form');
    assert.equal(await page.locator('html').getAttribute('data-natal-theme'), payload.initial_theme);
    await page.locator('.option-card[data-value="combined"]').click();
    await page.locator('#next-button').click();
    await page.locator('#birth-day').selectOption('09');
    await page.locator('#birth-month').selectOption('11');
    await page.locator('#birth-year').selectOption('1997');
    await page.locator('#next-button').click();
    await page.locator('[data-group="time_precision"] [data-value="exact"]').click();
    await page.locator('#birth-time').fill('10:30');
    const nextTheme = payload.initial_theme === 'dark' ? 'light' : 'dark';
    if (payload.host_theme) {
      await page.emulateMedia({ colorScheme: payload.system_theme === 'dark' ? 'light' : 'dark' });
      assert.equal(await page.locator('html').getAttribute('data-natal-theme'), payload.initial_theme);
      await page.evaluate(theme => window.changeHostTheme(theme), nextTheme);
    } else {
      await page.emulateMedia({ colorScheme: nextTheme });
    }
    await page.waitForFunction(theme => document.documentElement.dataset.natalTheme === theme, nextTheme);
    assert.equal(await page.locator('#birth-time').inputValue(), '10:30');
    assert.equal(await page.locator('.form-slide[aria-hidden="false"]').getAttribute('id'), 'time-slide');
    assert.equal(await page.locator('[data-group="time_precision"] [data-value="exact"]').getAttribute('aria-pressed'), 'true');
    const columns = await page.locator('.precision-grid').evaluate(element => getComputedStyle(element).gridTemplateColumns.split(' ').length);
    assert.equal(columns, nextTheme === 'dark' ? 2 : 1);
    for (const width of [320, 390, 900]) {
      await page.setViewportSize({ width, height: 844 });
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
      const iconOffsets = await page.locator('.cancel svg, .brand-mark svg, .rail-marker svg, .precision-icon svg').evaluateAll(icons => icons.filter(icon => icon.getClientRects().length).map(svg => {
        const cell = svg.parentElement.getBoundingClientRect();
        const bounds = svg.getBBox();
        const icon = new DOMPoint(bounds.x + bounds.width / 2, bounds.y + bounds.height / 2).matrixTransform(svg.getScreenCTM());
        return { dx: icon.x - cell.x - cell.width / 2, dy: icon.y - cell.y - cell.height / 2 };
      }));
      assert.ok(iconOffsets.every(({ dx, dy }) => Math.abs(dx) < 0.5 && Math.abs(dy) < 0.5), JSON.stringify(iconOffsets));
      const clockOffset = await page.locator('.time-input-shell').evaluate(shell => {
        const icon = shell.querySelector('svg').getBoundingClientRect();
        const input = shell.querySelector('input').getBoundingClientRect();
        return icon.y + icon.height / 2 - input.y - input.height / 2;
      });
      assert.ok(Math.abs(clockOffset) < 0.5, String(clockOffset));
    }
""",
    )


@pytest.mark.asyncio
@pytest.mark.browser
@pytest.mark.parametrize(
    "status,body,hint",
    [
        (503, {"ok": False, "detail": "Проверочный отказ"}, "Проверочный отказ"),
        (
            409,
            {"error": "account_unavailable"},
            "Анкета не отправлена. Проверьте аккаунт и нажмите «Создать разбор» ещё раз.",
        ),
    ],
)
async def test_form_blocks_duplicate_pending_submission_and_recovers_after_error_in_browser(status, body, hint):
    from app.web import quart_app

    response = await quart_app.test_client().get("/webapp/natal-form")
    _run_browser_regression(
        {"html": await response.get_data(as_text=True), "status": status, "denial": body, "hint": hint},
        r"""
    let requests = 0;
    let releaseResponse;
    const pendingResponse = new Promise(resolve => { releaseResponse = resolve; });
    await page.route('**/webapp/api/natal/submit', async route => {
      requests += 1;
      if (requests === 1) {
        await pendingResponse;
        await route.fulfill({ status: payload.status, body: JSON.stringify(payload.denial), contentType: 'application/json' });
      } else {
        await route.fulfill({ body: '{"ok":true}', contentType: 'application/json' });
      }
    });
    await page.goto('http://natal.test/form');
    await page.locator('.option-card[data-value="destiny_matrix"]').click();
    await page.locator('#next-button').click();
    await page.locator('#birth-day').selectOption('09');
    await page.locator('#birth-month').selectOption('11');
    await page.locator('#birth-year').selectOption('1997');
    await page.locator('#next-button').click();
    assert.ok((await page.locator('#summary').innerText()).includes('9 ноября 1997'));
    await page.locator('#submit-button').click();
    await page.waitForFunction(() => document.getElementById('submit-button').textContent === 'Отправляю...');
    await page.locator('#birth-year').dispatchEvent('change');
    assert.equal(await page.locator('#submit-button').isDisabled(), true);
    await page.locator('#natal-form').dispatchEvent('submit');
    releaseResponse();
    await page.waitForFunction(() => !document.getElementById('error-box').hidden);
    assert.equal(requests, 1);
    assert.equal(await page.locator('#error-box').innerText(), payload.hint);
    assert.equal(await page.locator('#submit-button').innerText(), 'Создать разбор');
    assert.ok((await page.locator('#summary').innerText()).includes('9 ноября 1997'));
    assert.equal(await page.locator('#submit-button').isEnabled(), true);
    await page.locator('#submit-button').click();
    await page.waitForFunction(() => document.getElementById('submit-button').textContent === 'Закрыть');
    assert.equal(requests, 2);
""",
    )


@pytest.mark.asyncio
@pytest.mark.browser
async def test_form_matches_places_by_region_and_edits_single_steps_in_browser():
    from app.web import quart_app

    response = await quart_app.test_client().get("/webapp/natal-form")
    _run_browser_regression(
        {"html": await response.get_data(as_text=True)},
        r"""
    const queries = [];
    await page.route('**/webapp/api/natal/places', async route => {
      const request = route.request();
      const body = request.postDataJSON();
      queries.push(body);
      assert.equal(request.method(), 'POST');
      assert.equal(new URL(request.url()).search, '');
      const items = !body.country_code
        ? [{ id: 'US', label: 'США' }]
        : [{ id: '123', label: 'Reading, Massachusetts' }, { id: '456', label: 'Reading, Pennsylvania' }];
      await route.fulfill({ json: {items} });
    });
    await page.goto('http://natal.test/form');
    for (const width of [320, 390, 900]) {
      await page.setViewportSize({ width, height: 640 });
      const lastCard = await page.locator('.option-card').last().boundingBox();
      assert.ok(lastCard.y + lastCard.height <= (await page.locator('#action-bar').boundingBox()).y);
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
    }
    await page.locator('.option-card[data-value="combined"]').click();
    await page.locator('#next-button').click();
    await page.locator('#birth-day').selectOption('29');
    await page.locator('#birth-month').selectOption('02');
    await page.locator('#birth-year').selectOption('1997');
    assert.equal(await page.locator('#next-button').isDisabled(), true);
    assert.ok(await page.locator('#birth-date-error').isVisible());
    await page.locator('#birth-day').selectOption('28');
    await page.locator('#next-button').click();
    await page.locator('[data-group="time_precision"] [data-value="range"]').click();
    await page.locator('#birth-time-start').fill('11:00');
    await page.locator('#birth-time-end').fill('13:00');
    await page.locator('#next-button').click();
    await page.locator('#country-chips [data-value="manual"]').click();
    await page.locator('#manual-country').fill('United');
    await page.locator('#country-results button').first().click();
    await page.locator('#manual-city').fill('Reading');
    await page.locator('#city-results button').last().waitFor();
    assert.equal(await page.locator('#next-button').isDisabled(), true);
    await page.locator('#manual-city').press('Enter');
    assert.equal(submitted, undefined);
    await page.locator('#city-results button').last().click();
    assert.deepEqual(queries.at(-1), { query: 'Reading', country_code: 'US' });
    await page.locator('#next-button').click();
    assert.match(await page.locator('#summary').innerText(), /Reading, Pennsylvania/);
    assert.match(await page.locator('#summary').innerText(), /11:00.*13:00/);
    await page.locator('#focus-chips [data-value="relationships"]').click();
    await page.locator('[data-edit-step="date"]').click();
    await page.locator('#birth-day').selectOption('27');
    await page.locator('#next-button').click();
    assert.equal(await page.locator('#review-slide').isVisible(), true);
    assert.match(await page.locator('#summary').innerText(), /27 февраля/);
    await page.locator('#submit-button').click();
    await page.waitForFunction(() => document.getElementById('submit-button').textContent === 'Закрыть');
    assert.deepEqual(submitted, {
      birth_date: '1997-02-27', report_type: 'combined', focus: 'relationships',
      time_precision: 'range', birth_time_range_start: '11:00', birth_time_range_end: '13:00',
      country_code: 'US', city_geoname_id: '456'
    });
    assert.equal(await page.locator('#step-rail').isVisible(), false);
    assert.equal(await page.locator('#form-layout').isVisible(), false);
""",
    )


@pytest.mark.asyncio
@pytest.mark.browser
async def test_form_clears_manual_city_when_country_changes_and_focuses_next_in_browser():
    from app.web import quart_app

    response = await quart_app.test_client().get("/webapp/natal-form")
    _run_browser_regression(
        {"html": await response.get_data(as_text=True)},
        r"""
    await page.goto('http://natal.test/form');
    await page.locator('.option-card[data-value="combined"]').click();
    await page.locator('#next-button').click();
    await page.locator('#birth-day').selectOption('09');
    await page.locator('#birth-month').selectOption('11');
    await page.locator('#birth-year').selectOption('1997');
    await page.locator('#next-button').click();
    await page.locator('[data-group="time_precision"] [data-value="unknown"]').click();
    assert.equal(await page.locator('#single-time-block').isVisible(), false);
    assert.equal(await page.locator('#range-time-block').isVisible(), false);
    await page.locator('#next-button').click();
    await page.locator('#city-chips .chip[data-value="manual"]').click();
    await page.route('**/webapp/api/natal/places', route => route.fulfill({ json: {items: [{id:'77', label:'Тестовый город'}]} }));
    await page.locator('#manual-city').fill('Тестовый город');
    assert.equal(await page.locator('#next-button').isEnabled(), false);
    await page.locator('#city-results button').click();
    assert.equal(await page.locator('#next-button').isEnabled(), true);
    await page.locator('#country-chips .chip:not([data-value="manual"])').nth(1).click();
    assert.equal(await page.locator('#manual-city').inputValue(), '');
    assert.equal(await page.locator('#next-button').isEnabled(), false);
    await page.locator('#city-chips .chip:not([data-value="manual"])').first().click();
    await page.waitForFunction(() => document.activeElement.id === 'next-button');
    await page.locator('#next-button').click();
    await page.locator('#submit-button').click();
    await page.waitForFunction(() => document.getElementById('submit-button').textContent === 'Закрыть');
    assert.equal(submitted.time_precision, 'unknown');
    assert.equal('birth_time' in submitted, false);
    assert.equal('city' in submitted, false);
""",
    )


@pytest.mark.asyncio
@pytest.mark.browser
@pytest.mark.parametrize("precision", [TimePrecision.EXACT, TimePrecision.UNKNOWN])
@pytest.mark.parametrize("javascript", [True, False])
async def test_report_theme_keeps_real_diagrams_and_precision_limits_in_browser(monkeypatch, precision, javascript):
    from app.natal.destiny_matrix import build_destiny_matrix_sections, calculate_destiny_matrix
    from app.natal.svg_renderer import render_chart_svg
    from app.web import quart_app

    matrix = calculate_destiny_matrix("1997-11-09")
    known_time = precision != TimePrecision.UNKNOWN
    chart = ChartData(
        input_quality=InputQuality(time_precision=precision, houses_available=known_time, angles_available=known_time),
        planets=[
            PlanetPosition(key="sun", label="Солнце", longitude=45, sign="Телец", degree_in_sign=15),
            PlanetPosition(key="moon", label="Луна", longitude=195, sign="Весы", degree_in_sign=15),
        ],
        aspects=[],
        angles={"ascendant": 170},
        destiny_matrix=matrix,
    )
    report = NatalReport(
        report_id="theme-browser-report-123456",
        user_id=123,
        chart=chart,
        svg=render_chart_svg(chart),
        sections=[
            ReportSection(id="section-identity", title="Личность", body_markdown="Синтетический пример."),
            ReportSection(id="section-emotions", title="Эмоции", body_markdown="Синтетический пример."),
            *build_destiny_matrix_sections(matrix),
        ],
    )

    async def fake_get_report(_report_id: str):
        return report

    monkeypatch.setattr("app.web_natal.get_report", fake_get_report)
    response = await quart_app.test_client().get("/reports/natal/theme-browser-report-123456")
    _run_browser_regression(
        {
            "html": await response.get_data(as_text=True),
            "headers": {"Content-Security-Policy": response.headers["Content-Security-Policy"]},
            "javascript": javascript,
            "known_time": known_time,
        },
        r"""
    await page.emulateMedia({ colorScheme: 'dark' });
    await page.goto('http://natal.test/report');
    assert.equal(await page.locator('.chart-stage svg').count(), 1);
    assert.equal(await page.locator('.matrix-stage svg').count(), 1);
    assert.equal(await page.locator('[data-point="ascendant"]').count(), payload.known_time ? 1 : 0);
    assert.equal(await page.locator('.quick-position').count(), payload.known_time ? 3 : 2);
    assert.equal(await page.locator('.calculation-note').count(), payload.known_time ? 0 : 1);
    if (!payload.known_time) {
      const note = await page.locator('.calculation-note').boundingBox();
      assert.ok(note.y + note.height < 600);
      assert.ok((await page.locator('.calculation-note').innerText()).includes('полдень'));
    }
    if (payload.javascript) {
      const tick = page.locator('.is-active .degree-tick');
      assert.equal(await tick.count(), 1);
      assert.equal(await tick.evaluate(line => getComputedStyle(line).opacity), '1');
      await page.locator('#chart-stage .point-next').click();
      assert.equal(await page.locator('[data-marker="moon"].is-active .degree-tick').count(), 1);
    }
    const assertContrast = async () => {
      const ratios = await page.locator('.chart-stage').evaluate(stage => {
        const styles = getComputedStyle(stage);
        const luminance = name => {
          const hex = styles.getPropertyValue('--' + name).trim();
          const [r, g, b] = hex.match(/[a-f\d]{2}/gi).map(v => parseInt(v, 16) / 255)
            .map(c => c <= .04045 ? c / 12.92 : ((c + .055) / 1.055) ** 2.4);
          return .2126 * r + .7152 * g + .0722 * b;
        };
        const pairs = ['natal-ink', 'body-ink', 'natal-muted', 'natal-link', 'amber']
          .flatMap(a => ['natal-bg', 'natal-surface', 'natal-surface-2'].map(b => [a, b]));
        pairs.push(['reflection-ink', 'reflection-bg'], ['natal-link', 'reflection-bg'],
          ['natal-accent-ink', 'natal-accent'], ['chart-glyph', 'chart-glow-edge'],
          ['chart-planet', 'chart-surface'], ['matrix-ink', 'matrix-center'], ['matrix-ink', 'matrix-node']);
        return pairs.map(([a, b]) => {
          const [light, dark] = [luminance(a), luminance(b)].sort((x, y) => y - x);
          return [a, b, (light + .05) / (dark + .05)];
        });
      });
      for (const [a, b, ratio] of ratios) assert.ok(ratio >= 4.5, a + ' on ' + b + ' = ' + ratio);
    };
    await assertContrast();
    const chartStop = page.locator('.chart-stage stop').first();
    const matrixStop = page.locator('.matrix-stage stop').first();
    assert.equal(await chartStop.evaluate(element => getComputedStyle(element).stopColor), 'rgb(35, 37, 58)');
    assert.equal(await matrixStop.evaluate(element => getComputedStyle(element).stopColor), 'rgb(35, 37, 58)');
    await page.locator('#positions > summary').click();
    assert.equal(await page.locator('#positions').evaluate(element => element.open), true);
    if (payload.javascript) {
      await page.locator('.report-nav a[href="#full-reading"]').click();
      await page.waitForFunction(() => document.querySelector('.report-nav a[href="#full-reading"]').getAttribute('aria-current') === 'location');
      assert.equal(await page.locator('.report-nav a[href="#full-reading"]').getAttribute('aria-current'), 'location');
      assert.deepEqual(await page.locator('.report-nav a').allTextContents(), ['Главное','Схемы','Разбор','Расчёты']);
      await page.locator('.report-nav a[href="#chapters"]').click();
      assert.equal(await page.locator('.report-nav [aria-current]').textContent(), 'Разбор');
      assert.ok(await page.locator('#chapters').evaluate(el => el.getBoundingClientRect().top >= document.querySelector('.report-nav').getBoundingClientRect().bottom));
      await page.locator('.report-nav a[href="#full-reading"]').click();
      const digest = page.locator('.digest-items a');
      assert.equal(await digest.count(), 5);
      assert.doesNotMatch(await page.locator('.reading-digest').innerText(), /°|орб|orb/i);
      for (const link of await digest.all()) {
        const target = page.locator(await link.getAttribute('href'));
        await link.click();
        assert.ok(await target.evaluate(el => el.open));
        await page.locator('.report-nav a[href="#full-reading"]').click();
      }
      await page.emulateMedia({ colorScheme: 'light' });
      await page.waitForFunction(() => document.documentElement.dataset.natalTheme === 'light');
      assert.equal(await page.locator('#positions').evaluate(element => element.open), true);
      assert.equal(await chartStop.evaluate(element => getComputedStyle(element).stopColor), 'rgb(255, 252, 247)');
      assert.equal(await matrixStop.evaluate(element => getComputedStyle(element).stopColor), 'rgb(255, 252, 247)');
    } else {
      assert.equal(await page.locator('.visual-zoom-toggle').first().isVisible(), false);
      await page.emulateMedia({ colorScheme: 'light' });
    }
    await assertContrast();
    await page.emulateMedia({ forcedColors: 'active' });
    const disclosure = page.locator('#positions .disclosure-icon');
    assert.equal(await disclosure.isVisible(), true);
    assert.equal(await disclosure.locator('.disclosure-vertical').evaluate(element => getComputedStyle(element).display), 'none');
    assert.notEqual(await disclosure.locator('path').first().evaluate(element => getComputedStyle(element).stroke), 'none');
    await page.locator('#positions > summary').click();
    assert.notEqual(await disclosure.locator('.disclosure-vertical').evaluate(element => getComputedStyle(element).display), 'none');
    await page.emulateMedia({ forcedColors: 'none' });
    for (const width of [320, 390, 1100]) {
      await page.setViewportSize({ width, height: 844 });
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
      const glyphOffsets = await page.locator('.chart-stage svg a').evaluateAll(links => links.map(link => {
        const circle = link.querySelector('circle');
        const text = link.querySelector('text');
        const bounds = text.getBBox();
        const matrix = text.getScreenCTM();
        const glyph = new DOMPoint(bounds.x + bounds.width / 2, bounds.y + bounds.height / 2).matrixTransform(matrix);
        const center = new DOMPoint(circle.cx.baseVal.value, circle.cy.baseVal.value).matrixTransform(matrix);
        return { dx: glyph.x - center.x, dy: glyph.y - center.y };
      }));
      assert.ok(glyphOffsets.every(({ dx, dy }) => Math.abs(dx) < 1 && Math.abs(dy) < 0.5), JSON.stringify(glyphOffsets));
      const iconOffsets = await page.locator('.brand-mark, .point-symbol, .entry-symbol, .point-arrow, .entry-arrow, .disclosure-icon').evaluateAll(cells => cells.filter(cell => cell.getClientRects().length).map(cell => {
        const svg = cell.querySelector('svg');
        const box = cell.getBoundingClientRect();
        const bounds = svg.getBBox();
        const icon = new DOMPoint(bounds.x + bounds.width / 2, bounds.y + bounds.height / 2).matrixTransform(svg.getScreenCTM());
        return { dx: icon.x - box.x - box.width / 2, dy: icon.y - box.y - box.height / 2 };
      }));
      assert.ok(iconOffsets.every(({ dx, dy }) => Math.abs(dx) < 0.5 && Math.abs(dy) < 0.5), JSON.stringify(iconOffsets));
    }
""",
    )
