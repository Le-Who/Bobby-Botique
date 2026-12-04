"""Offline browser coverage of inline cover previews, revisions and reset."""

import base64
import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from jinja2 import Environment, FileSystemLoader

from app.runtime_settings.inline_covers import builtin_photo

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.browser
def test_inline_cover_upload_preview_conflict_and_reset():
    node = shutil.which("node")
    playwright = ROOT / "tests/browser/node_modules/playwright"
    if not node or not playwright.is_dir():
        if os.environ.get("GEMAIBOT_REQUIRE_BROWSER_TESTS") == "1":
            pytest.fail("Inline cover browser regression needs Node.js and Playwright")
        pytest.skip("Node.js and Playwright unavailable")
    templates = Environment(loader=FileSystemLoader(ROOT / "app/templates"), autoescape=True)
    payload = {
        "page": templates.get_template("controls.html").render(
            csrf_token="csrf-fixture",
            g=SimpleNamespace(csp_nonce="test-nonce"),
            url_for=lambda _endpoint, **values: f"/static/{values.get('filename', 'logout')}",
        ),
        "scripts": {
            f"/static/js/{name}": (ROOT / "app/static/js" / name).read_text(encoding="utf-8")
            for name in ("controls.js", "controls-navigation.js", "controls-inline-covers.js", "admin-api.js")
        },
        "css": {
            f"/static/css/{name}": (ROOT / "app/static/css" / name).read_text(encoding="utf-8")
            for name in ("admin-theme.css", "controls.css", "controls-images.css")
        },
        "cover": base64.b64encode(builtin_photo("img_smart")).decode(),
        "playwright": playwright.as_posix(),
    }
    script = r"""
const assert = require('node:assert/strict');
const data = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const { chromium } = require(data.playwright);
(async () => {
  const browser = await chromium.launch({headless:true});
  try {
    const page = await browser.newPage({viewport:{width:390,height:844}});
    page.setDefaultTimeout(4000);
    const writes = [];
    let revision = 0, cover = null, heavy = {};
    const state = () => ({revision, inline_covers:{img_smart:cover}});
    const budget = (key, title, env, value, overrides={}) => ({baseline:{[key]:value}, effective:{[key]:value,...overrides}, overrides,
      fields:{[key]:{label:title,env,minimum:1,maximum:128}}});
    const images = {draw_default:'zimage',draw_models:['zimage','flux'],img_turbo:'zimage',img_smart:'gptimage',
      img_art:'qwen-image',img_meme:'wan-image',img_edit:'klein',timeout_seconds:60,requests_per_hour:null};
    const bytes = Buffer.from(data.cover, 'base64');
    await page.route('**/*', route => {
      const request = route.request(), path = new URL(request.url()).pathname;
      if (path === '/controls') return route.fulfill({contentType:'text/html', body:data.page});
      if (data.scripts[path]) return route.fulfill({contentType:'text/javascript', body:data.scripts[path]});
      if (data.css[path]) return route.fulfill({contentType:'text/css', body:data.css[path]});
      if (path === '/api/admin/controls/pollinations-image-models') return route.fulfill({json:{models:[{id:'zimage', aliases:[]}]}});
      if (path === '/api/admin/controls' && request.method() === 'POST') {
        const change = request.postDataJSON();
        assert.deepEqual(change,{section:'budget',id:'heavy-callbacks',value:{max_concurrent:7},expected_revision:revision});
        assert.equal(request.headers()['x-csrf-token'],'csrf-fixture');
        heavy = change.value;
        return route.fulfill({json:{revision:++revision}});
      }
      if (path === '/api/admin/controls') return route.fulfill({json:{...state(),
        processes:[{id:'image.pollinations',editable:true,models:['zimage','flux']}], prompts:[], catalogs:[],
        pollinations_images:{baseline:images,effective:images,overrides:{},legacy_models:['zimage','flux'],
          legacy_inherit_user_model:false,quota_scope:'process'},
        budgets:{'gemini-image':budget('daily_per_key','Запросов на ключ за сутки UTC','IMAGE_GEN_RPD_PER_KEY',25),
          'heavy-callbacks':budget('max_concurrent','Одновременных тяжёлых callback на экземпляр','MAX_CONCURRENT_HEAVY_CALLBACKS',4,heavy)},
        limits:[], audio:[], history:[], commands:{available:false,commands:[]}}});
      if (!path.startsWith('/api/admin/controls/inline-covers/')) return route.fulfill({status:404});
      const method = request.method();
      if (method === 'GET') return route.fulfill({contentType:'image/jpeg', body:bytes});
      assert.equal(path.split('/').at(-1), 'img_smart');
      assert.equal(request.headers()['x-csrf-token'], 'csrf-fixture');
      const expected = Number(request.headers()['x-controls-revision']);
      writes.push([method, expected]);
      if (expected !== revision) return route.fulfill({status:409, json:{error:'changed'}});
      if (method === 'PUT') assert.deepEqual(request.postDataBuffer(), bytes);
      cover = method === 'PUT' ? 'stored-custom-stamp' : null;
      revision++;
      return route.fulfill({json:state()});
    });
    await page.goto('http://gemaibot.test/controls#images');
    await page.getByRole('heading',{name:'Общая цепочка Pollinations'}).waitFor();
    await page.getByLabel('Запросов на ключ за сутки UTC').waitFor();
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth),390);
    const card = page.locator('[data-cover-preset=img_smart]');
    const save = card.getByRole('button',{name:'Сохранить',exact:true});
    await card.getByRole('img',{name:'Текущая обложка Детальная сцена'}).waitFor();
    await card.getByLabel('Файл обложки Детальная сцена').setInputFiles({name:'cover.jpg', mimeType:'image/jpeg', buffer:bytes});
    await card.getByRole('img',{name:'Выбранный файл для Детальная сцена'}).waitFor();
    revision++;
    await save.click();
    await card.getByText('Настройки изменились.',{exact:false}).waitFor();
    await card.getByRole('button',{name:'Использовать новую ревизию'}).click();
    await save.click();
    await card.getByText('Пользовательская обложка',{exact:true}).waitFor();
    assert.equal(await card.locator('[data-cover-draft]').isVisible(), false);
    await card.getByRole('button',{name:'Стандартная обложка'}).click();
    await card.locator('[data-cover-source]').getByText('Стандартная обложка',{exact:true}).waitFor();
    assert.deepEqual(writes, [['PUT',0],['PUT',1],['DELETE',2]]);
    assert.equal(await page.locator('[data-cover-preset]').count(), 6);
    assert.equal(await page.locator('[data-cover-preset]').first().getAttribute('data-cover-preset'), 'img_auto');
    await page.locator('#section-select').selectOption('queues');
    const heavyCard = page.locator('#budget-heavy-callbacks');
    await heavyCard.getByLabel('Одновременных тяжёлых callback на экземпляр').fill('7');
    await heavyCard.getByRole('button',{name:'Сохранить ограничения'}).click();
    await heavyCard.getByText('Действует 7 · панель',{exact:false}).waitFor();
    assert.deepEqual(heavy,{max_concurrent:7});
  } finally {await browser.close();}
})().catch(error => {console.error(error); process.exitCode=1;});
"""
    result = subprocess.run([node, "-e", script], input=json.dumps(payload), encoding="utf-8", capture_output=True)
    assert result.returncode == 0, result.stderr
