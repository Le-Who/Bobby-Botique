const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
(async () => {
  const base = input.base || 'http://live.test';
  if (input.base) assert.equal(new URL(base).hostname, '127.0.0.1');
  const browser = await chromium.launch();
  try {
    const ctx = await browser.newContext();
    const token = input.signed || 'offline-fixture';
    const seed = { live_voice_name: 'Kore', live_thinking_level: 'low', live_connection_mode: 'standard' };
    const routeState = { ...seed }, errors = [], patches = [];
    let block = false, holdNext = false, entered, release;
    const gate = new Promise(resolve => { entered = resolve; });
    const untilRelease = new Promise(resolve => { release = resolve; });
    await ctx.addInitScript(initData => {
      window.Telegram = { WebApp: { initData, ready() {}, expand() {} } };
    }, token);
    await ctx.route('**/*', async route => {
      const request = route.request();
      const url = new URL(request.url());
      if (url.origin !== base) return route.fulfill({ body: '' });
      if (url.pathname === '/webapp/api/live-settings') {
        assert.equal(request.headers().authorization, 'tma ' + token);
        if (request.method() === 'PATCH') {
          const change = request.postDataJSON();
          patches.push(change);
          if (holdNext) { holdNext = false; entered(); await untilRelease; }
          if (block && !input.base) return route.fulfill({ status: 409, json: { error: 'state_changed' } });
          if (!input.base) Object.assign(routeState, change);
        }
        if (!input.base) return route.fulfill({ json: { live_settings: routeState,
          voices: ['Kore','Aoede','Puck'].map(id => ({ id, name: id })),
          connection_modes: [{ id:'standard', label:'Standard' }],
          thinking_presets: ['low','high'].map(id => ({id, label:id})) } });
      }
      if (input.base) return route.continue();
      if (url.pathname === '/webapp/live') return route.fulfill({ body: input.html, contentType: 'text/html' });
      return route.fulfill({ body: '' });
    });
    const tab = async () => {
      const p = await ctx.newPage();
      p.setDefaultTimeout(4500);
      p.on('pageerror', e => errors.push(e.message));
      await p.goto(base + '/webapp/live');
      await p.waitForFunction(() => document.querySelector('#settings-summary').textContent.includes('Kore'));
      await p.locator('#settings-btn').click();
      return p;
    };
    const choose = (p,kind,value) => p.locator('[data-live-' + kind + '="' + value + '"]').click();
    const save = p => p.locator('#live-settings-save').click();
    const closed = p => p.waitForFunction(() => !document.querySelector('#live-settings-sheet').classList.contains('show'));
    const open = p => p.locator('#settings-btn').click();
    const observed = p => p.evaluate(async () => {
      const r = await fetch('/webapp/api/live-settings', { headers: { Authorization: 'tma ' + Telegram.WebApp.initData } });
      return (await r.json()).live_settings;
    });
    const a = await tab(), b = await tab();
    if (input.scenario === 'two_tabs') {
      await choose(a,'voice','Aoede'); await choose(b,'thinking','high');
      await save(b); await closed(b);
      assert.equal((await observed(b)).live_thinking_level, 'high');
      await save(a); await closed(a);
      assert.deepEqual(await observed(a), { ...seed, live_voice_name:'Aoede', live_thinking_level:'high' });
      assert.deepEqual(patches, [{live_thinking_level:'high'},{live_voice_name:'Aoede'}]);
      await open(a); await open(b);
      await choose(a,'voice','Kore'); await choose(b,'voice','Puck');
      await save(a); await closed(a); await save(b); await closed(b);
      assert.deepEqual(await observed(b),{ ...seed,live_voice_name:'Puck',live_thinking_level:'high' });
    } else if (input.scenario === 'local') {
      await b.locator('#live-turn-mode').selectOption('manual'); await save(b); await closed(b);
      await choose(a,'voice','Aoede'); await save(a); await closed(a);
      assert.deepEqual(await observed(a),{ ...seed,live_voice_name:'Aoede' });
      assert.equal(await a.evaluate(() => localStorage.getItem('liveTurnMode')),'manual');
      assert.deepEqual(patches,[{live_voice_name:'Aoede'}]);
      await open(a); await save(a); await closed(a); assert.equal(patches.length,1);
    } else {
      const setBlock = async value => {
        block = value;
        if (input.base) assert.equal((await ctx.request.post(base+'/__fixture/block',{ data:{blocked:value} })).status(),200);
      };
      await choose(a,'voice','Aoede'); await setBlock(true); await save(a);
      await a.locator('#error-bar.show').waitFor();
      assert.equal((await observed(a)).live_voice_name,'Kore');
      assert.equal(await a.locator('#live-settings-sheet.show [data-live-voice="Aoede"].active').count(),1);
      await setBlock(false); holdNext = true;
      await save(a); await gate;
      assert.equal(await a.locator('#live-settings-save').isDisabled(),true);
      await choose(a,'thinking','high'); release();
      await a.waitForFunction(() => !document.querySelector('#live-settings-save').disabled);
      assert.equal((await observed(a)).live_thinking_level,'low');
      assert.equal(await a.locator('#live-settings-sheet.show [data-live-thinking="high"].active').count(),1);
      await save(a); await closed(a);
      assert.deepEqual(await observed(a),{ ...seed,live_voice_name:'Aoede',live_thinking_level:'high' });
      assert.deepEqual(patches,[{live_voice_name:'Aoede'},{live_voice_name:'Aoede'},{live_thinking_level:'high'}]);
    }
    assert.deepEqual(errors,[]);
    console.log('PASS', input.scenario, 'server mutations:',JSON.stringify(patches));
  } finally { await browser.close(); }
})().catch(err => {console.error(err); process.exitCode=1;});
