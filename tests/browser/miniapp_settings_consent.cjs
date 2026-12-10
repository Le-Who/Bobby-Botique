const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const {chromium} = require('playwright');

async function run({base, signed, initial}) {
  const browser = await chromium.launch();
  try {
    const context = await browser.newContext({serviceWorkers:'block'});
    context.setDefaultTimeout(12000);
    // Only the Telegram chrome is substituted. The UI, API and auth run unchanged.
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
    const a = await open(), b = await open();
    if (initial) {
      await b.locator('#s-ltm + .toggle-track').click();
      await save(b);
      assert.equal(await a.locator('#s-ltm').isChecked(),true); // intentionally stale
    }
    await a.locator('.setting-row[onclick*="page-prompt"]').click();
    await a.locator('#s-prompt-area').fill('edited prompt');
    await a.evaluate(()=>window.pressBack());
    await save(a);
  } finally { await browser.close(); }
}
run(JSON.parse(readFileSync(0,'utf8'))).catch(err=>{console.error(err);process.exitCode=1;});
