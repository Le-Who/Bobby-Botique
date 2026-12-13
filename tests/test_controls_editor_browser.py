"""Offline workflow for choosing a prompt, comparing changes and returning to a draft."""

import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from jinja2 import Environment, FileSystemLoader

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.browser
def test_prompt_navigation_comparison_and_drafts(tmp_path):
    node = shutil.which("node")
    module = ROOT / "tests/browser/node_modules/playwright"
    if not node or not module.is_dir():
        if os.environ.get("GEMAIBOT_REQUIRE_BROWSER_TESTS") == "1":
            pytest.fail("Required browser dependencies missing")
        pytest.skip("Node.js and locked Playwright unavailable")
    templates = Environment(loader=FileSystemLoader(ROOT / "app/templates"), autoescape=True)
    payload = {
        "html": templates.get_template("controls.html").render(
            csrf_token="synthetic",
            g=SimpleNamespace(csp_nonce="offline"),
            url_for=lambda endpoint, **values: f"/static/{values['filename']}" if endpoint == "static" else "/logout",
        ),
        "assets": {
            f"/static/{path}": (ROOT / "app/static" / path).read_text(encoding="utf-8")
            for path in (
                "js/admin-api.js",
                "js/controls.js",
                "js/controls-navigation.js",
                "css/admin-theme.css",
                "css/controls.css",
                "css/controls-images.css",
            )
        },
        "module": module.as_posix(),
        "screenshots": tmp_path.as_posix(),
    }
    script = r"""
const assert = require('node:assert/strict');
const data = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const { chromium } = require(data.module);
(async () => {
  const browser = await chromium.launch({headless:true});
  try {
    const page = await browser.newPage({viewport:{width:1366,height:900}});
    page.setDefaultTimeout(2500);
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    const text = 'Отвечай на языке пользователя.\nУчитывай контекст.\nПроверь факты.';
    const prompts = ['Диалог', 'Ответ с поиском', 'Подготовка роли', 'Сводка', 'Таро', 'Архив']
      .map((title, i) => ({title, id:['chat','search','roles','summary','tarot','legacy'][i],
        baseline:text, text, editable:i<5, apply:i<5?'next_request':'inactive', source:'default'}));
    prompts[5].current_prompt = 'search';
    prompts[5].text = 'Архивный текст';
    const snapshot = {revision:3, prompts, history:[], catalogs:[], commands:{commands:[]}, limits:[],
      processes:prompts.map(({id,title})=>({id,title,editable:true,models:['gemini-3.8-flash','gemini-3.7-flash'],
      capabilities:['text'],group:'Общение',apply:'next_request',source:'default'}))};
    snapshot.processes.push({id:'tts',title:'Язык озвучивания',group:'Аудио',editable:true,models:['voice-v1']});
    snapshot.base_provider = {provider:'gemini', source:'admin',env_provider:'gemini',providers:{gemini:{search:[]}}};
    snapshot.live_routes = {provider:'openai',process_ids:['chat']};
    await page.route('**/*', route => {
      const path = new URL(route.request().url()).pathname;
      if (path === '/controls') return route.fulfill({contentType:'text/html', body:data.html});
      if (data.assets[path]) return route.fulfill({
        contentType:path.endsWith('.js') ? 'text/javascript' : 'text/css', body:data.assets[path]});
      if (path === '/api/admin/controls') return route.fulfill({json:snapshot});
      return route.fulfill({body:''});
    });
    await page.goto('http://editor.test/controls#processes');
    await page.locator('#process-list article').first().waitFor();
    assert.equal(await page.locator('#prompt-list textarea').count(), 0);
    await page.screenshot({path:data.screenshots+'/routes.png'});
    await page.locator('#process-index').getByRole('button', {name:/Язык озвучивания/}).click();
    const voice = page.locator('#process-list article[data-id="tts"] input.model-input');
    await voice.fill('voice-v2');
    await page.getByRole('button', {name:'Назад', exact:true}).click();
    await page.selectOption('#process-group','draft');
    assert.equal(await voice.inputValue(),'voice-v2');
    await page.locator('.sidebar a[href="#prompts"]').click();
    const field = page.locator('#prompt-list textarea');
    const edited = 'Новая строка\n'+text;
    await field.fill(edited);
    await page.getByText('Сравнить с базовым шаблоном').click();
    await page.locator('.diff-added').waitFor();
    assert.equal(await page.locator('.diff-added').innerText(), '+ Новая строка');
    assert.equal(await page.locator('.diff-removed').count(), 0);
    await page.screenshot({path:data.screenshots+'/prompts.png'});
    await page.locator('#prompt-index').getByRole('button',{name:/Ответ с поиском/}).click();
    assert.equal(await field.inputValue(), text);
    await page.selectOption('#prompt-kind', 'draft');
    assert.equal(await field.inputValue(), edited);
    await page.selectOption('#prompt-kind', 'readonly');
    assert.equal(await field.isEditable(), false);
    await page.getByText('Сравнить с базовым шаблоном').click();
    await page.locator('.diff-added').filter({hasText:'Архивный текст'}).waitFor();
    await page.getByText('Открыть действующую инструкцию').click();
    assert.equal(await field.isEditable(), true);
    assert.equal(await page.locator('#prompt-search').inputValue(), 'search');
    await page.setViewportSize({width:360,height:800});
    await page.locator('#prompt-search').fill('диалог');
    assert.equal(await field.inputValue(), edited);
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth), true);
    await page.screenshot({path:data.screenshots+'/prompts-mobile.png'});
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
})();
"""
    result = subprocess.run(
        [node, "-e", script], input=json.dumps(payload), encoding="utf-8", capture_output=True, timeout=20
    )
    assert result.returncode == 0, result.stdout + result.stderr
