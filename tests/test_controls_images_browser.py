"""Offline browser coverage of Pollinations image controls."""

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
def test_pollinations_images_save_and_keep_drafts_when_catalog_or_revision_changes():
    node = shutil.which("node")
    browser_root = ROOT / "tests/browser"
    if not node or not (browser_root / "node_modules/playwright").is_dir():
        if os.environ.get("GEMAIBOT_REQUIRE_BROWSER_TESTS") == "1":
            pytest.fail("Required Pollinations editor regression needs Node.js and tests/browser dependencies")
        pytest.skip("Node.js and tests/browser Playwright dependencies are unavailable")

    templates = Environment(loader=FileSystemLoader(ROOT / "app/templates"), autoescape=True)
    payload = {
        "html": templates.get_template("controls.html").render(
            csrf_token="offline-csrf",
            g=SimpleNamespace(csp_nonce="offline"),
            url_for=lambda endpoint, **values: f"/static/{values['filename']}" if endpoint == "static" else "/logout",
        ),
        "scripts": {
            f"/static/js/{name}": (ROOT / "app/static/js" / name).read_text(encoding="utf-8")
            for name in ("admin-api.js", "controls.js", "controls-navigation.js")
        },
        "css": (ROOT / "app/static/css/controls.css").read_text(encoding="utf-8"),
        "playwright_module": (browser_root / "node_modules/playwright").as_posix(),
    }
    script = r"""
const assert = require('node:assert/strict');
const data = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const { chromium } = require(data.playwright_module);

(async () => {
 const browser = await chromium.launch({headless:true});
 try {
  const page = await browser.newPage({viewport:{width:390,height:844}});
  page.setDefaultTimeout(3000);
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  let revision = 1, catalogAvailable = true;
  let overrides = {img_smart:'saved-old',draw_models:['zimage','retired-draw']};
  let legacy = {models:['flux'],strategy:'sequential',inherit_user_model:true};
  const baseline = {
   draw_default:'zimage', draw_models:['zimage','flux'], img_turbo:'zimage', img_smart:'gptimage',
   img_art:'qwen-image', img_meme:'wan-image', img_edit:'klein', timeout_seconds:60, requests_per_hour:null,
   inline_manual_selection:true,
  };
  const models = ['zimage','flux','qwen-image','wan-image','klein'].map(id => ({id,title:id,aliases:[],paid_only:false}));
  const posts = [];
  await page.route('**/*', async route => {
   const request = route.request();
   const path = new URL(request.url()).pathname;
   if (path === '/controls') return route.fulfill({contentType:'text/html',body:data.html});
   if (data.scripts[path]) return route.fulfill({contentType:'text/javascript',body:data.scripts[path]});
   if (path === '/static/css/controls.css') return route.fulfill({contentType:'text/css',body:data.css});
   if (path === '/api/admin/controls/pollinations-image-models') {
    return catalogAvailable ? route.fulfill({json:{models}}) : route.fulfill({status:503,json:{models:[]}});
   }
   if (path === '/api/admin/controls' && request.method() === 'POST') {
    const body = request.postDataJSON();
    posts.push({body,csrf:request.headers()['x-csrf-token']});
    if (body.expected_revision !== revision) return route.fulfill({status:409,json:{error:'changed'}});
    if (body.section === 'image') overrides = body.reset ? {} : body.value;
    if (body.section === 'process' && body.id === 'image.pollinations') legacy = body.reset ? null : body.value;
    return route.fulfill({json:{revision:++revision}});
   }
   if (path === '/api/admin/controls') return route.fulfill({json:{
    revision, processes:[{id:'image.pollinations',title:'Общая цепочка Pollinations',editable:true,
     source:legacy?'admin':'baseline',models:[baseline.draw_default],...legacy}],
    prompts:[],catalogs:[],limits:[],history:[],commands:{available:false,commands:[]},
    pollinations_images:{baseline,overrides,effective:{...baseline,...overrides},legacy_models:legacy?.models || [],
     legacy_inherit_user_model:legacy?.inherit_user_model || false,quota_scope:'process'},
   }});
   return route.abort();
  });
  await page.goto('http://gemaibot.test/controls#images');
  await page.getByText('Каталог загружен.', {exact:false}).waitFor();
  const card = page.locator('article[data-section="image"]');
  const save = card.getByRole('button',{name:'Сохранить настройки Pollinations'});
  const quota = card.getByLabel('Попыток за календарный час UTC');
  const smart = card.getByLabel('Inline · Детальная сцена',{exact:true});
  const chain = page.locator('#image-list article[data-id="image.pollinations"]');
  assert.equal(await page.locator('#section-select').inputValue(),'images');
  assert.equal(await smart.inputValue(),'saved-old');
  await card.getByText('Действует zimage · базовая модель с общей резервной цепочкой.',{exact:true}).first().waitFor();
  await card.getByText('Действует saved-old · отдельное назначение.',{exact:true}).waitFor();
  await card.getByText('В каталоге отсутствуют ID: retired-draw.',{exact:false}).waitFor();
  assert.equal(await page.locator('#process-list article[data-id="image.pollinations"]').count(),0);
  await card.getByLabel('Модель /draw по умолчанию').selectOption('qwen-image');
  await card.getByLabel('Inline · Быстрый эскиз').selectOption('zimage');
  await card.getByLabel('Выбрать модель Pollinations 1').selectOption('wan-image');
  await card.getByLabel('Общий тайм-аут генерации, с').fill('75');
  await quota.fill('12');
  await save.click();
  await page.getByText('Сохранено · ревизия 2.').waitFor();
  assert.deepEqual(posts[0],{csrf:'offline-csrf',body:{section:'image',id:'pollinations',expected_revision:1,
   value:{draw_default:'qwen-image',draw_models:['wan-image','retired-draw'],img_turbo:'zimage',img_smart:'saved-old',
    timeout_seconds:75,requests_per_hour:12}}});

  catalogAvailable = false;
  await page.getByRole('button',{name:'Обновить каталог Pollinations'}).click();
  await page.getByText('Каталог Pollinations недоступен.',{exact:false}).waitFor();
  assert.equal(await smart.inputValue(),'saved-old');
  await quota.fill('0');
  revision++;
  await save.click();
  await page.getByText('Конфигурация изменилась после начала редактирования.',{exact:false}).waitFor();
  assert.equal(await quota.inputValue(),'0');
  await page.getByRole('button',{name:'Обновить данные'}).click();
  await card.getByRole('button',{name:'Перенести черновик на текущую ревизию'}).click();
  await save.click();
  await page.getByText('Сохранено · ревизия 4.').waitFor();
  assert.equal(posts[2].body.value.requests_per_hour,0);
  assert.equal(posts[2].body.value.img_smart,'saved-old');
  assert.deepEqual(posts[2].body.value.draw_models,['wan-image','retired-draw']);
  assert.equal(posts[2].body.expected_revision,3);
  catalogAvailable = true;
  await page.getByRole('button',{name:'Обновить каталог Pollinations'}).click();
  await card.getByLabel('Выбрать модель Pollinations 2').selectOption('zimage');
  await quota.fill('');
  await save.click();
  await page.getByText('Сохранено · ревизия 5.').waitFor();
  assert.equal(posts[3].body.value.requests_per_hour,null);
  assert.deepEqual(posts[3].body.value.draw_models,['wan-image','zimage']);
  await card.getByRole('button',{name:'Сбросить настройки Pollinations'}).click();
  await page.getByText('Сохранено · ревизия 6.').waitFor();
  assert.equal(posts[4].body.reset,true);
  assert.equal(await card.getByLabel('Модель /draw по умолчанию').inputValue(),'');
  await chain.getByRole('button',{name:'Сбросить общую цепочку'}).click();
  await page.getByText('Сохранено · ревизия 7.').waitFor();
  assert.deepEqual(posts[5].body,{section:'process',id:'image.pollinations',expected_revision:6,reset:true});
  assert.equal(await chain.getByRole('button',{name:'Сбросить общую цепочку'}).count(),0);
  await chain.getByLabel('Выбрать модель Pollinations 1').selectOption('wan-image');
  await chain.getByRole('button',{name:'Сохранить общую цепочку'}).click();
  await page.getByText('Сохранено · ревизия 8.').waitFor();
  assert.deepEqual(posts[6].body,{section:'process',id:'image.pollinations',expected_revision:7,
   value:{models:['wan-image'],strategy:'sequential',inherit_user_model:false}});
  await smart.selectOption('qwen-image');
  const smartReserves = card.locator('details').filter({hasText:'Резервные попытки · Inline · Детальная сцена'});
  await smartReserves.locator('summary').click();
  await smartReserves.getByRole('button',{name:'Добавить резерв'}).click();
  assert.equal(await smartReserves.getByLabel('Модель 1',{exact:true}).inputValue(),'qwen-image');
  await smartReserves.getByRole('button',{name:'Добавить резерв'}).click();
  await smartReserves.getByLabel('Выбрать модель Pollinations Inline · Детальная сцена 2').selectOption('flux');
  await save.click();
  await page.getByText('Сохранено · ревизия 9.').waitFor();
  assert.deepEqual(posts[7].body.value.img_smart,['qwen-image','qwen-image','flux']);
  assert.equal(await card.getByLabel('Inline · Быстрый эскиз').inputValue(),'');
  assert.equal(await smartReserves.getByLabel('Модель 2',{exact:true}).inputValue(),'flux');
  await smart.selectOption('');
  await save.click();
  await page.getByText('Сохранено · ревизия 10.').waitFor();
  assert.equal(Object.hasOwn(posts[8].body.value,'img_smart'),false);
  const manual = card.getByLabel('Показывать ручные режимы в Telegram inline',{exact:true});
  assert.equal(await manual.isChecked(),true);
  await manual.uncheck();
  await save.click();
  await card.getByText('Сейчас в выдаче остаётся только автовыбор.',{exact:true}).waitFor();
  assert.deepEqual(posts[9].body,{section:'image',id:'pollinations',expected_revision:10,value:{inline_manual_selection:false}});
  assert.equal(await manual.isChecked(),false);
  await manual.check();
  await save.click();
  await card.getByText('Сейчас после автовыбора показываются пять ручных режимов.',{exact:true}).waitFor();
  assert.deepEqual(posts[10].body,{section:'image',id:'pollinations',expected_revision:11,value:{inline_manual_selection:true}});
  assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth),true);
  assert.deepEqual(errors,[]);
 } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode=1; });
"""
    result = subprocess.run(
        [node, "-e", script],
        input=json.dumps(payload, ensure_ascii=False),
        encoding="utf-8",
        capture_output=True,
        timeout=25,
    )
    assert result.returncode == 0, result.stdout + result.stderr
