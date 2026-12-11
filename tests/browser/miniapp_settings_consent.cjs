const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {chromium} = require('playwright');

async function run({base, signed, initial, modelCase, partial}) {
  const browser = await chromium.launch();
  try {
    const context = await browser.newContext({serviceWorkers:'block',
      ...(partial === 'voices' ? {viewport:{width:390,height:844},hasTouch:true,isMobile:true}: {})});
    context.setDefaultTimeout(12000);
    await context.route('**/*', route => new URL(route.request().url()).origin === base
      ? route.continue() : route.fulfill({body:''}));
    await context.addInitScript(data => {
      const noop = () => {};
      window.Telegram = {WebApp:{initData:data, ready:noop, expand:noop, onEvent:noop,
        setHeaderColor:noop, setBackgroundColor:noop,
        CloudStorage:{getItem:(_,cb)=>{window.deliverCached=cb;},setItem:noop},
        BackButton:{onClick:f=>{window.pressBack=f;},show:noop,hide:noop},
        MainButton:{onClick:f=>{window.pressSave=f;},setText:noop,show:()=>{window.canSave=true;},
          hide:()=>{window.canSave=false;},showProgress:noop,hideProgress:noop},
        HapticFeedback:{selectionChanged:noop,impactOccurred:noop,notificationOccurred:noop}}};
    }, signed);
    const open = async () => {
      const page = await context.newPage();
      page.on('pageerror',err=>console.error('pageerror:',err.message));
      const reply = await page.goto(base+'/webapp/?tab=settings');
      assert.equal(reply.status(),200);
      await page.waitForFunction(()=>document.getElementById('s-prompt-area').value==='original prompt');
      assert.equal(await page.locator('#s-ltm').isChecked(),initial);
      return page;
    };
    const save = async page => {
      assert.equal(await page.evaluate(()=>window.canSave),true);
      const [reply] = await Promise.all([page.waitForResponse(response =>
        response.url().endsWith('/api/settings') && response.request().method() === 'PATCH'),
      page.evaluate(()=>window.pressSave())]);
      assert.equal(reply.status(),200,await reply.text());
    };
    if (partial) {
      const page = await context.newPage(), gets = [];
      const errors = [];
      page.on('pageerror', error => errors.push(error.message));
      page.on('request', r => {
        if (r.method() === 'GET' && r.url().includes('/api/')) gets.push(new URL(r.url()).pathname.split('/').pop());
      });
      let first = true, sawResponse, allowFailure;
      const held = new Promise(r => {sawResponse=r;}), release = new Promise(r => {allowFailure=r;});
      await page.route('**/api/'+partial, async route => {
        if (!first || route.request().method() !== 'GET') return route.continue();
        first = false;
        const actual = await route.fetch();
        assert.equal(actual.status(),200);
        sawResponse();
        await release;
        await route.fulfill({status:503,json:{error:'temporary_unavailability'}});
      });
      await page.goto(base+'/webapp/?tab=settings'); await held;
      const number = page.locator('#s-temp-num'), model = page.locator('#val-model');
      const cache = () => page.evaluate(() => window.deliverCached(null,JSON.stringify({
        d:{settings:{model:'old-model',system_prompt:'stale prompt',temperature:0.55},available_models:['old-model']},
        r:{roles:[]},v:{voices:[]}
      })));
      if (partial === 'settings') await cache();
      else {
        await number.waitFor({state:'visible'});
        assert.equal(await number.inputValue(),'1.35');
        assert.equal(await page.locator('#s-prompt-area').inputValue(),'original prompt');
      }
      const label = await model.textContent();
      await number.fill('1.15');
      if (partial !== 'settings') await cache();
      assert.equal(await number.inputValue(),'1.15'); assert.equal(await model.textContent(),label);
      assert.ok(await number.evaluate(el=>el===document.activeElement));
      allowFailure();
      if (partial === 'settings') {
        await page.getByText('Ошибка загрузки настроек',{exact:true}).waitFor();
        assert.equal(await page.evaluate(()=>window.canSave),false);
        await number.press('Enter');
        await page.locator('#tab-settings').click();
        await page.waitForFunction(()=>document.querySelector('#s-prompt-area').value==='original prompt');
      } else {
        const name = partial === 'voices' ? 'голосов' : 'ролей';
        const retry = page.getByRole('button',{name:'Повторить загрузку '+name});
        if (partial === 'voices') await retry.tap(); else await retry.press('Enter');
        const ready = partial === 'roles' ? page.getByRole('button',{name:'Моя роль'}) :
          page.locator('#settings-voices-list .setting-row');
        await ready.first().waitFor();
        assert.deepEqual([...gets].sort(),['settings','roles','voices',partial].sort());
      }
      assert.equal(await number.inputValue(),'1.15');
      const [reply] = await Promise.all([page.waitForResponse(r=>r.request().method()==='PATCH'),
        number.press('Enter')]);
      assert.equal(reply.status(),200); assert.deepEqual(reply.request().postDataJSON(),{temperature:1.15});
      assert.deepEqual(errors,[]);
      return;
    }
    if (modelCase) {
      const page = await open();
      const current = await page.evaluate(()=>settingsData.model);
      await page.locator('#setting-model').click();
      const group = page.locator('#pg-0');
      if(await group.count()) await group.locator('.sheet-provider-header').click();
      await page.locator('#sheet-models .sheet-row:not(.active):visible').first().click();
      assert.notEqual(await page.evaluate(()=>settingsData.model), current);
      if(modelCase !== 'model') await page.locator('#s-search + .toggle-track').click();
      assert.equal((await context.request.post(base+'/fixture/admin-lock')).status(),204);
      if(modelCase === 'pending-off') {
        let committed, acknowledge;
        const wrote = new Promise(r=>{committed=r;}), release = new Promise(r=>{acknowledge=r;});
        let first = true;
        await page.route('**/api/settings', async route=>{
          if(route.request().method()!=='PATCH' || !first) return route.continue();
          first = false;
          const response = await route.fetch();
          committed(); await release; await route.fulfill({response});
        });
        const saving = save(page);
        await wrote;
        await page.locator('#s-ltm + .toggle-track').click();
        acknowledge(); await saving;
      } else await save(page);
      await page.waitForFunction(()=>document.querySelector('#setting-model').getAttribute('aria-disabled')==='true');
      assert.equal(await page.evaluate(()=>settingsData.model),current);
      assert.match(await page.locator('#val-model').textContent(),/Администратор/);
      const notice = await page.locator('#settings-save-notice').textContent();
      assert.match(notice,/Модель задаёт администратор/); assert.doesNotMatch(notice,/Настройки сохранены|✓/);
      assert.equal(await page.evaluate(()=>window.canSave), modelCase==='pending-off');
      if(modelCase === 'pending-off') {
        assert.match(notice,/Память выкл.*не сохранён/);
        assert.equal(await page.locator('#s-ltm').isChecked(),false); await save(page);
      }
      return;
    }
    const a = await open(), b = await open();
    if (initial) {
      await b.locator('#s-ltm + .toggle-track').click();
      await save(b);
      assert.equal(await a.locator('#s-ltm').isChecked(),true);
    }
    await a.locator('.setting-row[onclick*="page-prompt"]').click();
    await a.locator('#s-prompt-area').fill('edited prompt');
    await a.evaluate(()=>window.pressBack());
    await save(a);
  } finally { await browser.close(); }
}
run(JSON.parse(readFileSync(0,'utf8'))).catch(err=>{console.error(err);process.exitCode=1;});
