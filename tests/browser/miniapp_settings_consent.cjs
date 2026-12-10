const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {chromium} = require('playwright');

async function run({base, signed, initial, modelCase}) {
  const browser = await chromium.launch();
  try {
    const context = await browser.newContext({serviceWorkers:'block'});
    context.setDefaultTimeout(12000);
    await context.route('**/*', route => new URL(route.request().url()).origin === base
      ? route.continue() : route.fulfill({body:''}));
    await context.addInitScript(data => {
      const noop = () => {};
      window.Telegram = {WebApp:{initData:data, ready:noop, expand:noop, onEvent:noop,
        setHeaderColor:noop, setBackgroundColor:noop,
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
