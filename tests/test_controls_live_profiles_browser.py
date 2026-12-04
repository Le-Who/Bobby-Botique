"""Browser coverage of the bulk provider switch and retained route drafts."""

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
def test_live_profile_switch_conflict_drafts_and_mobile(tmp_path):
    node = shutil.which("node")
    browser_root = ROOT / "tests/browser"
    if not node or not (browser_root / "node_modules/playwright").is_dir():
        if os.environ.get("GEMAIBOT_REQUIRE_BROWSER_TESTS") == "1":
            pytest.fail("Required profile regression needs Node.js and tests/browser dependencies")
        pytest.skip("Node.js and tests/browser Playwright dependencies are unavailable")
    templates = Environment(loader=FileSystemLoader(ROOT / "app/templates"), autoescape=True)
    payload = {
        "html": templates.get_template("controls.html").render(
            csrf_token="test-profile-csrf",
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
        "screenshot": (tmp_path / "live-profile-mobile.png").as_posix(),
        "desktop_screenshot": (tmp_path / "live-profile-desktop.png").as_posix(),
    }
    script = r"""
const assert = require('node:assert/strict');
let input = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', chunk => { input += chunk; });
process.stdin.on('end', async () => {
 const data = JSON.parse(input);
 const { chromium } = require(data.playwright_module);
 const browser = await chromium.launch({headless:true});
 try {
  const page = await browser.newPage({viewport:{width:1280,height:900}});
  page.setDefaultTimeout(3000);
  const errors = []; page.on('pageerror', error => errors.push(error.message));
  page.on('dialog', dialog => dialog.accept());
  let revision=1, provider='baseline', conflict=false, documentLoads=0;
  let base='gemini', liveModel='gemini-3.8-live', research={};
  let finishRefresh;
  const delayedRefresh=new Promise(resolve=>{finishRefresh=resolve;});
  const writes=[], configWrites=[];
  const snapshot=()=>({revision,degraded:false,prompts:[],catalogs:[],limits:[],history:[],audio:[],
   commands:{available:false,commands:[]},
   processes:[{id:'chat',title:'Диалог',group:'Общение',models:[provider==='openai'?'openai-direct/gpt-6.1-terra':'gemini-test'],editable:true,strategy:'sequential',inherit_user_model:false,user_model_allowed:provider==='baseline'},
    {id:'live',title:'Live Audio',group:'Аудио',models:[liveModel],model_options:['gemini-3.8-live','gemini-3.8-live-extended-thinking'],editable:true,single_model:true,strategy:'sequential'}],
   base_provider:{provider:base,source:'admin',env_provider:'gemini',active_for_chat:provider==='baseline',active_for_search:provider==='baseline',effective_chat:'gemini-test',
    providers:{gemini:{search:['gemini-test']},openrouter:{search:['vendor/test']}},
    readiness:{gemini:{configured:true,source:'env'},pollinations:{configured:true,source:'db'}},
    live_audio:{enabled:true,standard:'configured',vertex:'disabled'}},
   budgets:{research:{baseline:{max_pages:3},overrides:research,effective:{max_pages:3,...research},
    fields:{max_pages:{label:'Страниц для чтения',env:'AGENTIC_MAX_PAGES',minimum:0,maximum:100}}}},
   live_routes:{provider,process_ids:['chat'],readiness:{openai:{configured:true},gemini:{configured:true}},
    can_restore_baseline:provider!=='baseline',openai_defaults:{chat:'openai-direct/gpt-6.1-terra'},note:'Только наличие ключей.'}});
  await page.route('**/*', async route=>{
   const path=new URL(route.request().url()).pathname;
   if(path==='/controls'){documentLoads++;return route.fulfill({contentType:'text/html',body:data.html});}
   if(data.scripts[path])return route.fulfill({contentType:'application/javascript',body:data.scripts[path]});
   if(data.css[path])return route.fulfill({contentType:'text/css',body:data.css[path]});
   if(path==='/api/admin/controls'){
    if(route.request().method()==='POST') {
     assert.equal(route.request().headers()['x-csrf-token'],'test-profile-csrf');
     const payload=route.request().postDataJSON(); configWrites.push(payload);
     assert.equal(payload.expected_revision, revision);
     if(payload.section==='provider') base=payload.value;
     if(payload.section==='process') liveModel=payload.value.models[0];
     if(payload.section==='budget') research=payload.value;
     return route.fulfill({json:{revision:++revision}});
    }
    if(conflict && revision===4) await delayedRefresh;
    return route.fulfill({json:snapshot()});
   }
   if(path==='/api/admin/controls/live-provider'){
    assert.equal(route.request().headers()['x-csrf-token'],'test-profile-csrf');
    const body=route.request().postDataJSON();writes.push(body);
    if(conflict){revision++;return route.fulfill({status:409,json:{error:'changed'}});}
    assert.equal(body.expected_revision,revision); provider=body.provider;revision++;
    return route.fulfill({json:{revision,live_routes:snapshot().live_routes}});
   }
   return route.fulfill({json:{}});
  });
  await page.goto('http://profiles.test/controls');
  const profile=page.locator('#live-route-profile');
  await profile.getByRole('button',{name:'Включить OpenAI напрямую',exact:true}).click();
  await page.waitForFunction(()=>document.querySelector('#live-route-profile').textContent.includes('Выбранный профиль: OpenAI напрямую'));
  assert.equal(provider,'openai'); assert.equal(writes.length,1);
  await page.screenshot({path:data.desktop_screenshot,fullPage:true});
  const chat=page.locator('article[data-section="process"][data-id="chat"]');
  assert.equal(await chat.locator('input[type="checkbox"]').isDisabled(),true);
  await chat.locator('.model-input').fill('openai-direct/gpt-6.1-sol');
  await profile.getByRole('button',{name:'Включить Gemini',exact:true}).click();
  await page.waitForFunction(()=>document.querySelector('#live-route-profile').textContent.includes('Выбранный профиль: Gemini'));
  assert.equal(await chat.locator('.model-input').inputValue(),'openai-direct/gpt-6.1-sol');
  assert.equal(await chat.locator('.stale-draft').count(),1);
  conflict=true;
  await profile.getByRole('button',{name:'Включить OpenAI напрямую',exact:true}).click();
  await page.waitForFunction(()=>document.querySelector('#notice').classList.contains('error'));
  assert.equal(provider,'gemini');assert.equal(writes.length,3);
  assert.equal(writes[2].expected_revision,3);
  assert.equal(await chat.locator('.model-input').inputValue(),'openai-direct/gpt-6.1-sol');
  const baseCard=page.locator('#base-provider');
  const saveBase=baseCard.getByRole('button',{name:'Сохранить базового провайдера'});
  const refreshStarted=page.waitForRequest(request=>request.method()==='GET' &&
    new URL(request.url()).pathname==='/api/admin/controls');
  await page.getByRole('button',{name:'Обновить данные'}).click();
  await refreshStarted;
  assert.equal(await saveBase.isDisabled(),true);
  finishRefresh();
  await page.waitForFunction(()=>document.querySelector('#revision').textContent==='Ревизия 4');
  assert.equal(await chat.locator('.model-input').inputValue(),'openai-direct/gpt-6.1-sol');
  await chat.getByText('Черновик от ревизии 2; сейчас ревизия 4.').waitFor();
  await baseCard.getByText('Диалог · действует назначение процесса').waitFor();
  await baseCard.getByLabel('Провайдер базового маршрута').selectOption('openrouter');
  await saveBase.click();
  await baseCard.getByText('Выбран OpenRouter', {exact:false}).waitFor();
  const live=page.locator('article[data-id="live"]');
  assert.equal(await live.locator('input').count(),1);
  assert.equal(await live.getByRole('button',{name:'Добавить модель'}).count(),0);
  await live.getByLabel('Модель аудиосеанса').fill('gemini-3.8-live-extended-thinking');
  await live.getByRole('button',{name:'Сохранить модель аудиосеанса'}).click();
  await page.getByText('Сохранено · ревизия 6.',{exact:false}).waitFor();
  assert.deepEqual(configWrites[1].value,{models:['gemini-3.8-live-extended-thinking'],strategy:'sequential',inherit_user_model:false});
  const researchCard=page.locator('#budget-research');
  await researchCard.getByLabel('Страниц для чтения').fill('0');
  await researchCard.getByRole('button',{name:'Сохранить ограничения'}).click();
  await researchCard.getByText('Действует 0 · панель.',{exact:false}).waitFor();
  assert.deepEqual(configWrites[2].value,{max_pages:0});
  await page.setViewportSize({width:390,height:844});
  await page.screenshot({path:data.screenshot,fullPage:true});
  assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth),true);
  assert.equal(documentLoads,1);assert.deepEqual(errors,[]);
  process.stdout.write('Provider switch, CSRF/revision, retained draft, conflict, mobile and no reload passed.\n');
 } finally {await browser.close();}
});
"""
    result = subprocess.run(
        [node, "-e", script], input=json.dumps(payload), text=True, encoding="utf-8", capture_output=True, timeout=30
    )
    assert result.returncode == 0, result.stdout + result.stderr
