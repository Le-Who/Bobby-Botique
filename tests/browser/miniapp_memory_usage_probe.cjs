const assert = require('node:assert/strict');
const fs = require('node:fs');
const {chromium} = require('playwright');
const {html, scenario} = JSON.parse(fs.readFileSync(0, 'utf8'));

(async () => {
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage();
    page.setDefaultTimeout(2500);
    const errors = [], stats = [], writes = [];
    page.on('pageerror', e => errors.push(e.message));
    await page.addInitScript(() => {
      const noop = () => {};
      window.Telegram = {WebApp: {initData: 'usage-fixture', ready: noop, expand: noop, onEvent: noop,
        setHeaderColor: noop, setBackgroundColor: noop, BackButton: {onClick: noop, hide: noop, show: noop},
        MainButton: {onClick: noop, hide: noop, show: noop, setText: noop},
        HapticFeedback: {impactOccurred: noop, selectionChanged: noop, notificationOccurred: noop}}};
    });
    await page.clock.install();
    await page.route('**/*', route => {
      const req = route.request(), u = new URL(req.url());
      if (u.pathname === '/app') return route.fulfill({contentType: 'text/html', body: html});
      if (u.pathname.includes('/api/')) assert.equal(req.headers().authorization, 'tma usage-fixture');
      if (u.pathname.endsWith('/stats')) { stats.push(route); return; }
      if (req.method() === 'DELETE') { writes.push(route); return; }
      if (u.pathname.endsWith('/memories')) return route.fulfill({json: {memories: [1,2,3,4].map(id => ({
        id, created_at: '2026-10-01T10:00:00Z', content: 'memo ' + id
      }))}});
      if (u.pathname.endsWith('/settings')) return route.fulfill({json: {settings: {model: 'fixture'}, available_models: []}});
      return route.fulfill({contentType: 'application/javascript', body: ''});
    });
    const pending = async (calls, n) => {
      for (let i = 0; i < 100 && !calls[n]; i++) await new Promise(r => setTimeout(r, 12));
      assert.ok(calls[n], 'missing request #' + (n+1));
      return calls[n];
    };
    const respond = async (index, body, status=200) => {
      const r = await pending(stats,index);
      const done = page.waitForEvent('requestfinished', req => req === r.request()).catch(() => {});
      await r.fulfill({status, json: body});
      await done;
      await page.evaluate(() => Promise.resolve());
    };
    const paint = async () => { await page.clock.runFor(34); await page.evaluate(() => document.body.offsetWidth); };
    const usage = async (text, width) => {
      await paint();
      assert.equal(await page.locator('#mem-stats-text').innerText(), text);
      assert.equal(await page.locator('#mem-progress').evaluate(el => parseFloat(el.style.width)), width);
    };
    const send = async (id, wait=true) => {
      const btn = page.locator('#mem-'+id+' button');
      await btn.focus(); await btn.press('Enter'); await page.clock.runFor(250);
      if (wait) await page.clock.runFor(5100);
    };
    const finish = async (index, id, ok=true) => {
      const r = await pending(writes,index);
      assert.equal(new URL(r.request().url()).pathname.split('/').at(-1), String(id));
      await r.fulfill({status:ok?200:503, json:{ok}});
      if (ok) await page.locator('#mem-'+id).waitFor({state:'detached'});
      else await page.getByText('Ошибка удаления').waitFor();
    };
    const go = async name => { await page.locator('#tab-'+name).click(); await paint(); };
    const cycle = async () => { await go('settings'); await go('memories'); };
    await page.goto('http://ui.test/app?tab=memories');
    await page.locator('#mem-1').waitFor();
    if (scenario === 'unknown') {
      await respond(0,{error:'temporarily_unavailable'},503);
      await usage('- / -',0);
      await send(1); await finish(0,1);
      await usage('- / -',0);
      assert.equal(stats.length,1, 'a confirmed stats outage is not retried by each deletion');
      await cycle(); await respond(1,{total_memories:0,limit:40}); await usage('0 / 40',0);
      for (const [idx,body] of [{},{total_memories:-1,limit:500},{total_memories:'4',limit:30},{total_memories:3,limit:0}].entries()) {
        await cycle(); await respond(idx+2,body); await usage('0 / 40',0);
      }
    } else if (scenario === 'known') {
      await respond(0,{total_memories:30,limit:40}); await usage('30 / 40',75);
      await send(1,false); const undo = page.locator('.toast-undo:not([disabled])'); await undo.focus(); await undo.press('Enter');
      await page.clock.runFor(5100); assert.equal(writes.length,0); await usage('30 / 40',75);
      await send(2); await finish(0,2,false); await usage('30 / 40',75);
      await send(3); await finish(1,3); await usage('29 / 40',72.5);
      await send(4); await finish(2,4); await usage('28 / 40',70);
      assert.equal(stats.length,1,'known count does not require a request after each confirmed deletion');
      await cycle(); await respond(1,{error:'temporarily_unavailable'},503); await usage('28 / 40',70);
      await cycle(); await respond(2,{total_memories:50,limit:40}); await usage('50 / 40',100);
    } else if (scenario === 'superseded') {
      const old = await pending(stats,0);
      await go('settings'); await go('memories');
      await respond(1,{total_memories:5,limit:20}); await usage('5 / 20',25);
      await old.fulfill({json:{total_memories:9000,limit:40}}).catch(()=>{});
      await usage('5 / 20',25);
      await page.locator('#search-input').fill('memo'); await page.locator('#search-input').fill('');
      await page.clock.runFor(60000);
      assert.equal(stats.length,2, 'typing, scrolling and a minute of idle do not poll statistics');
    } else {
      // This delayed server view already includes the pending first DELETE. Do not subtract twice.
      await send(1); await pending(writes,0);
      await respond(0,{total_memories:2,limit:10}); await usage('- / -',0);
      await finish(0,1); await respond(1,{total_memories:2,limit:10}); await usage('2 / 10',20);
      await cycle(); await pending(stats,2);
      await send(2,false); await send(3,false); await page.clock.runFor(5100); await pending(writes,1); await pending(writes,2);
      await respond(2,{total_memories:0,limit:10}); await usage('2 / 10',20);
      await go('settings'); await finish(1,2); await finish(2,3,false);
      await usage('1 / 10',10); assert.equal(stats.length,3,'no refresh on a closed tab');
      await go('memories'); await respond(3,{total_memories:1,limit:10}); await usage('1 / 10',10);
    }
    assert.deepEqual(errors,[]);
  } finally { await browser.close(); }
})().catch(e=>{console.error(e);process.exitCode=1;});
