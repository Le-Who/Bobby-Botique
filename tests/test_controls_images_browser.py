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
        "css": {
            f"/static/css/{name}": (ROOT / "app/static/css" / name).read_text(encoding="utf-8")
            for name in ("admin-theme.css", "controls.css", "controls-images.css")
        },
        "playwright_module": (browser_root / "node_modules/playwright").as_posix(),
    }
    script = r"""
const assert = require('node:assert/strict');
const data = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const { chromium } = require(data.playwright_module);

(async () => {
 const browser = await chromium.launch({headless:true});
 try {
  const page = await browser.newPage({viewport:{width:1533,height:725}});
  page.setDefaultTimeout(3000);
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  let revision = 1, catalogAvailable = true;
  let inspectLayout = true;
  const longModel = 'black-forest-labs/flux-2-pro-high-resolution-text-to-image-inference-preview-2026-11';
  let overrides = {img_smart:'saved-old',draw_models:['zimage','retired-draw']};
  let legacy = {models:['flux'],strategy:'sequential',inherit_user_model:true};
  const baseline = {
   draw_default:'zimage', draw_models:['zimage','flux'], img_turbo:'zimage', img_smart:'gptimage',
   img_art:'qwen-image', img_meme:'wan-image', img_edit:'klein', timeout_seconds:60, requests_per_hour:null,
   inline_manual_selection:true,
  };
  const models = ['zimage','flux','qwen-image','wan-image','klein'].map(id => ({id,title:id,aliases:[],paid_only:false}));
  models.push({id:longModel,title:'FLUX.2 Pro High Resolution Preview with Extended Detail',aliases:[],paid_only:true});
  const posts = [];
  await page.route('**/*', async route => {
   const request = route.request();
   const path = new URL(request.url()).pathname;
   if (path === '/controls') return route.fulfill({contentType:'text/html',body:data.html});
   if (data.scripts[path]) return route.fulfill({contentType:'text/javascript',body:data.scripts[path]});
   if (data.css[path]) return route.fulfill({contentType:'text/css',body:data.css[path]});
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
   if (path === '/api/admin/controls') {
    const currentOverrides = inspectLayout ? {...overrides,img_smart:[longModel,longModel,'flux']} : overrides;
    return route.fulfill({json:{
    revision, processes:[{id:'image.pollinations',title:'Общая цепочка Pollinations',editable:true,
     source:legacy?'admin':'baseline',models:[baseline.draw_default],...legacy}],
    prompts:[],catalogs:[],limits:[],history:[],commands:{available:false,commands:[]},
    pollinations_images:{baseline,overrides:currentOverrides,
     effective:{...baseline,...overrides,img_smart:inspectLayout ? longModel : overrides.img_smart ?? baseline.img_smart},
     draw_model_plan:overrides.draw_default ? [overrides.draw_default] : [baseline.draw_default,...(legacy?.models || [])],
     legacy_models:legacy?.models || [],
     legacy_inherit_user_model:legacy?.inherit_user_model || false,quota_scope:'process'},
    }});
   }
   return route.abort();
  });
  await page.goto('http://gemaibot.test/controls#images');
  await page.getByText('Каталог загружен.', {exact:false}).waitFor();
  const card = page.locator('article[data-section="image"]');
  const save = card.getByRole('button',{name:'Сохранить настройки Pollinations'});
  const quota = card.getByLabel('Попыток за календарный час UTC');
  const smart = card.getByLabel('Inline · Детальная сцена',{exact:true});
  const turbo = card.getByLabel('Inline · Быстрый эскиз',{exact:true});
  const draw = card.getByLabel('Модель /draw по умолчанию',{exact:true});
  const primaryFields = [draw,turbo,smart,...['Иллюстрация','Мем с текстом','Правка словами'].map(
   label=>card.getByLabel(`Inline · ${label}`,{exact:true}),
  )];
  const drawDisclosure = card.getByRole('button',{name:/^Маршрут и меню/});
  const drawMenu = card.locator('#pollinations-draw-menu');
  const chain = page.locator('#image-list article[data-id="image.pollinations"]');
  const smartDisclosure = card.getByRole('button',{name:/^Резервы · .* · Inline · Детальная сцена$/});
  const smartReserves = card.locator('#pollinations-img_smart-editor');
  assert.equal(await page.locator('#section-select').inputValue(),'images');
  assert.equal(await smart.inputValue(),longModel);
  assert.equal(await drawDisclosure.getAttribute('aria-expanded'),'false');
  for (const firstControl of [draw,turbo]) {
   const bounds = await firstControl.boundingBox();
   assert.ok(bounds && bounds.y >= 0 && bounds.y + bounds.height <= 725, 'The first control in each group fits the initial desktop viewport');
  }
  assert.equal(await smartDisclosure.getAttribute('aria-expanded'),'false');
  const openMenus = async open=>{
   for (const [button,panel] of [[drawDisclosure,drawMenu],[smartDisclosure,smartReserves]]) {
    if (await button.getAttribute('aria-expanded')!==String(open)) await button.click();
    assert.equal(await panel.isVisible(),open);
   }
  };
  for (const [width,height] of [[1533,725],[1022,483],[390,844],[320,725]]) {
   await page.setViewportSize({width,height});
   for (const open of [false,true]) {
    await openMenus(open);
    const boxes = await Promise.all(primaryFields.map(field=>field.boundingBox()));
    const [first] = boxes;
    const state = `${width} CSS px, editors ${open?'expanded':'collapsed'}`;
    assert.ok(first,state);
    for (const [index,box] of boxes.entries()) {
     assert.ok(box,state);
     assert.ok(Math.abs(box.x-first.x)<=1 && Math.abs(box.width-first.width)<=1
       && Math.abs(box.x+box.width-first.x-first.width)<=1,
       `Primary field ${index+1} does not match /draw at ${state}: ${JSON.stringify({first,box})}`);
     if (index) assert.ok(box.y>=boxes[index-1].y+boxes[index-1].height,state);
    }
   }
   assert.equal(await smartReserves.getByLabel('Модель 1',{exact:true}).inputValue(),longModel);
   const spills = await page.locator('#image-list').evaluate(root=>{
    const fields = [...root.querySelectorAll('select,input:not([type="checkbox"]),button')].filter(
     node=>node.getClientRects().length && !node.closest('details:not([open])'),
    );
    const violations = [];
    const label = node => node.getAttribute('aria-label') || node.value || node.textContent.trim();
    for (const [index,node] of fields.entries()) {
     const rect = node.getBoundingClientRect(), card = node.closest('.control-card')?.getBoundingClientRect();
     if (card && (rect.left < card.left - 1 || rect.right > card.right + 1)) violations.push(`Card spill: ${label(node)}`);
     for (const other of fields.slice(index+1)) {
      const bounds = other.getBoundingClientRect();
      if (Math.min(rect.right,bounds.right)-Math.max(rect.left,bounds.left) > 1 &&
        Math.min(rect.bottom,bounds.bottom)-Math.max(rect.top,bounds.top) > 1) violations.push(`Overlap: ${label(node)} / ${label(other)}`);
     }
    }
    return violations;
   });
   assert.deepEqual(spills,[],`Controls overlap or spill at ${width} CSS px`);
   assert.equal(await page.evaluate(() => document.documentElement.scrollWidth),width);
  }
  const checkFocus = async (key,width)=>{
   await page.waitForFunction(()=>{
    const focused = document.activeElement;
    if (!focused.closest('#pollinations-settings')) return true;
    const rect = focused.getBoundingClientRect();
    const toolbar = document.querySelector('.view-toolbar').getBoundingClientRect();
    const hit = document.elementFromPoint(rect.left+rect.width/2,rect.top+rect.height/2);
    return rect.top>=toolbar.bottom-1 && focused.contains(hit);
   },null,{timeout:800}).catch(async error=>{
    const focused = await page.evaluate(()=>({
     name:document.activeElement.getAttribute('aria-label')||document.activeElement.outerHTML.slice(0,120),
     top:document.activeElement.getBoundingClientRect().top,
     stickyBottom:document.querySelector('.view-toolbar').getBoundingClientRect().bottom,
    }));
    throw new Error(`${key} focus is occluded on ${width}px: ${JSON.stringify(focused)}`,{cause:error});
   });
  };
  const context = page.locator('#view-context');

  for (const [width,height] of [[1533,725],[1022,483],[390,844]]) {
   await page.setViewportSize({width,height});
   await page.evaluate(()=>scrollTo({top:0,behavior:'instant'}));
   for (const [heading,group] of [['Команда /draw','/draw'],['Режимы Telegram inline','Telegram inline']]) {
    const title = card.getByRole('heading',{name:heading,exact:true});
    const distance = await title.evaluate(node=>{
     const toolbar = document.querySelector('.view-toolbar');
     const pinnedBottom = (parseFloat(getComputedStyle(toolbar).top) || 0) + toolbar.getBoundingClientRect().height;
     return node.getBoundingClientRect().top-pinnedBottom;
    });
    await page.mouse.move(width*.75,height*.65);
    await page.mouse.wheel(0,distance);
    await page.waitForFunction(label=>document.getElementById('view-context').textContent.includes(label),group);
    const position = await context.boundingBox();
    assert.ok(position && position.y>=0 && position.y+position.height<height/2, `Sticky location on ${width}px`);
   }
   await smart.focus();
   await page.keyboard.press('Tab');
   assert.equal(await smartDisclosure.evaluate(button=>document.activeElement===button),true);
   for (const [key,steps] of [['Tab',17],['Shift+Tab',20]]) {
    for (let step=0;step<steps;step++) {
     await page.keyboard.press(key);
     await checkFocus(key,width);
    }
   }
  }
  await page.setViewportSize({width:1533,height:725});
  const reserveField=smartReserves.getByLabel('Модель 2',{exact:true});
  const reserveNext=smartReserves.getByLabel('Выбрать модель Pollinations Inline · Детальная сцена 2',{exact:true});
  const meme=card.getByLabel('Inline · Мем с текстом',{exact:true});
  const memeNext=card.getByRole('button',{name:/^Резервы · .* · Inline · Мем с текстом$/});
  const settledScrollY=()=>page.evaluate(()=>new Promise(resolve=>{
   let last=scrollY, still=0;
   function sample() {
    const y=scrollY;
    still=y===last ? still+1 : 0;
    last=y;
    if (still<3) requestAnimationFrame(sample);
    else resolve(y);
   }
   requestAnimationFrame(sample);
  }));
  const beforePageUp=await memeNext.evaluate(node=>{
   node.focus({preventScroll:true});
   scrollBy({top:node.getBoundingClientRect().top-100,behavior:'instant'});
   return scrollY;
  });
  await page.keyboard.press('PageUp');
  await page.waitForFunction(y=>scrollY<y-1,beforePageUp);
  const pageStep=beforePageUp-await settledScrollY();
  const keyboardCases=[
   [reserveField,reserveNext,null],[meme,memeNext,'PageDown'],[meme,memeNext,'PageUp'],
   [meme,memeNext,'PageDown',false],
  ];
  for (const [target,next,scrollKey,waitForMotion=true] of keyboardCases) {
   await next.evaluate(node=>node.focus({preventScroll:true}));
   const initialY=await target.evaluate((field,[scrollKey,pageStep])=>{
    const toolbar=document.querySelector('.view-toolbar');
    const edge=parseFloat(getComputedStyle(toolbar).top)+toolbar.offsetHeight;
    const rect=field.getBoundingClientRect();
    const top=scrollKey==='PageDown' ? innerHeight-105 : scrollKey==='PageUp' ? innerHeight-pageStep-rect.height/4 : edge-30;
    scrollBy({top:rect.top-top,behavior:'instant'});
    return scrollY;
   },[scrollKey,pageStep]);
   if (scrollKey) {
    await page.keyboard.press(scrollKey);
    if (waitForMotion) {
     await page.waitForFunction(([key,y])=>key==='PageDown' ? scrollY>y+1 : scrollY<y-1,[scrollKey,initialY]);
    }
   }
   await page.keyboard.press('Shift+Tab');
   await settledScrollY();
   assert.equal(await target.evaluate(node=>document.activeElement===node),true);
   await checkFocus('Shift+Tab',1533);
  }
  await reserveNext.evaluate(node=>node.focus({preventScroll:true}));
  const visibleY=await reserveField.evaluate(field=>{
   scrollBy({top:field.getBoundingClientRect().top-innerHeight/2,behavior:'instant'});
   return scrollY;
  });
  await settledScrollY();
  await page.keyboard.press('Shift+Tab');
  assert.equal(await reserveField.evaluate(field=>document.activeElement===field),true);
  assert.equal(await settledScrollY(),visibleY);
  const restoredY=await page.locator('#inline-covers').evaluate(section=>{
   section.scrollIntoView({block:'start',behavior:'instant'});
   return scrollY;
  });
  assert.notEqual(restoredY,visibleY);
  assert.equal(await settledScrollY(),restoredY,'A settled Tab must not pull a later scroll back to the old field');
  inspectLayout = false;
  await page.setViewportSize({width:390,height:844});
  await page.getByRole('button',{name:'Обновить данные'}).click();
  await page.waitForFunction(()=>document.querySelector('select[aria-label="Inline · Детальная сцена"]').value==='saved-old');
  assert.equal(await smart.inputValue(),'saved-old');
  await drawMenu.getByText('Действует zimage · базовая модель с общей резервной цепочкой.',{exact:true}).waitFor();
  await smartReserves.getByText('Действует saved-old · отдельное назначение.',{exact:true}).waitFor();
  await drawMenu.getByText('В каталоге отсутствуют ID: retired-draw.',{exact:false}).waitFor();
  assert.equal(await page.locator('#process-list article[data-id="image.pollinations"]').count(),0);
  const drawReserve = drawMenu.getByText('Резервы: flux.',{exact:true});
  await drawReserve.waitFor();
  await draw.selectOption('qwen-image');
  assert.equal(await drawReserve.isVisible(),true);
  await turbo.selectOption('zimage');
  await drawMenu.getByLabel('Выбрать модель Pollinations 1').selectOption('wan-image');
  await card.getByLabel('Общий тайм-аут генерации, с').fill('75');
  await quota.fill('12');
  await save.click();
  await page.getByText('Сохранено · ревизия 2.').waitFor();
  assert.equal(await drawReserve.count(),0);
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
  await drawMenu.getByLabel('Выбрать модель Pollinations 2').selectOption('zimage');
  await quota.fill('');
  await save.click();
  await page.getByText('Сохранено · ревизия 5.').waitFor();
  assert.equal(posts[3].body.value.requests_per_hour,null);
  assert.deepEqual(posts[3].body.value.draw_models,['wan-image','zimage']);
  await card.getByRole('button',{name:'Сбросить настройки Pollinations'}).click();
  await page.getByText('Сохранено · ревизия 6.').waitFor();
  assert.equal(posts[4].body.reset,true);
  assert.equal(await draw.inputValue(),'');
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
  if (await smartDisclosure.getAttribute('aria-expanded')!=='true') await smartDisclosure.click();
  await smartReserves.getByRole('button',{name:'Добавить резерв'}).click();
  assert.equal(await smartReserves.getByLabel('Модель 1',{exact:true}).inputValue(),'qwen-image');
  await smartReserves.getByRole('button',{name:'Добавить резерв'}).click();
  await smartReserves.getByLabel('Выбрать модель Pollinations Inline · Детальная сцена 2').selectOption('flux');
  await save.click();
  await page.getByText('Сохранено · ревизия 9.').waitFor();
  assert.deepEqual(posts[7].body.value.img_smart,['qwen-image','qwen-image','flux']);
  assert.equal(await turbo.inputValue(),'');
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
