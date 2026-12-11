const assert = require('node:assert/strict');
const fs = require('node:fs');
const { chromium } = require('playwright');
const payload = JSON.parse(fs.readFileSync(0, 'utf8'));
(async () => {
  if (payload.scenario.startsWith('delete_cursor_')) return require('./miniapp_memory_cursor_probe.cjs')(payload);
  if (payload.scenario === 'memory_swipe_ownership') return require('./miniapp_memory_swipe_probe.cjs')(payload);
  const browser = await chromium.launch({ headless: true });
  try {
    const context = await browser.newContext();
    const page = await context.newPage();
    page.setDefaultTimeout(4000);
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    if (payload.scenario === 'bionic_fallback') await context.addInitScript(() => { Intl.Segmenter = undefined; });
    await context.addInitScript(() => {
      const noop = () => {};
      window.Telegram = { WebApp: { initData: 'synthetic-test-init', ready: noop, expand: noop,
        setHeaderColor: noop, setBackgroundColor: noop, onEvent: noop,
        BackButton: { onClick: cb => { window.telegramBack = cb; }, show: () => { window.backVisible = true; }, hide: () => { window.backVisible = false; } },
        MainButton: { onClick: noop, setText: noop, show: noop, hide: noop },
        HapticFeedback: { selectionChanged: noop, impactOccurred: noop, notificationOccurred: noop },
      } };
      window.deletes = [];
      window.speechCalls = [];
      window.cancelCalls = 0;
      const recordSpeech = type => {
        const records = JSON.parse(localStorage.getItem('speech-boundary-records') || '[]');
        records.push({ type, phase: window.teardownPhase || 'active', url: location.href });
        localStorage.setItem('speech-boundary-records', JSON.stringify(records));
      };
      ['beforeunload', 'pagehide', 'visibilitychange'].forEach(type => {
        window.addEventListener(type, () => { window.teardownPhase = type; }, { capture: true });
      });
      Object.defineProperty(window, 'speechSynthesis', { value: {
        speak(value) { speechCalls.push(value); recordSpeech('speak'); },
        cancel() { cancelCalls++; recordSpeech('cancel'); },
      } });
      window.SpeechSynthesisUtterance = class { constructor(text) { this.text = text; } };
      Object.defineProperty(navigator, 'clipboard', { value: {
        writeText(text) { window.clipboardText = text; return Promise.reject(new Error('permission denied')); },
      } });
      const nativeFetch = window.fetch.bind(window);
      window.fetch = (url, options) => {
        if (options?.method === 'DELETE') {
          deletes.push({ url, options });
          const records = JSON.parse(sessionStorage.getItem('delete-dispatch-records') || '[]');
          records.push({ url, options });
          sessionStorage.setItem('delete-dispatch-records', JSON.stringify(records));
        }
        return nativeFetch(url, options);
      };
    });
    const deleteReceipts = [];
    const memoryReads = [];
    const delayedPages = Array.from({length:8}, () => Promise.withResolvers());
    let receiptReady;
    const receivedDelete = new Promise(resolve => { receiptReady = resolve; });
    let storedMemories = [{ id: 731, content: 'Synthetic memory',
      source_type: 'manual', created_at: '2026-10-09T09:00:00Z' }];
    await context.route('**/*', route => {
      const url = new URL(route.request().url());
      if (url.hostname === 'ui.test' && url.pathname === '/page') {
        return route.fulfill({ body: payload.html, contentType: 'text/html' });
      }
      if (url.hostname === 'ui.test' && url.pathname === '/departed') {
        return route.fulfill({ body: '<html><body>Controlled destination</body></html>', contentType: 'text/html' });
      }
      if (url.pathname === '/webapp/api/memories/stats') {
        assert.equal(route.request().headers().authorization, 'tma synthetic-test-init');
        return route.fulfill({ json: { total_memories: storedMemories.length, limit: 500 } });
      }
      if (url.pathname === '/webapp/api/memories') {
        assert.equal(route.request().headers().authorization, 'tma synthetic-test-init');
        if (payload.scenario.startsWith('filter_')) {
          const offset = Number(url.searchParams.get('offset'));
          assert.equal(url.searchParams.get('limit'), '50');
          const retries = payload.scenario === 'filter_retry_nav' ? [0,50,50,50,100]
            : payload.scenario === 'filter_invalid_rows' ? [0,50,50,50,50,50,50] : null;
          const expected = retries ? retries[memoryReads.length] : memoryReads.length * 50;
          assert.equal(offset, expected);
          memoryReads.push(offset);
          delayedPages[memoryReads.length - 1].resolve(route);
          return;
        }
        memoryReads.push(storedMemories.map(memory => memory.id));
        return route.fulfill({ json: { memories: storedMemories } });
      }
      if (url.pathname === '/webapp/api/memories/731') {
        assert.equal(route.request().method(), 'DELETE');
        assert.equal(route.request().headers().authorization, 'tma synthetic-test-init');
        const failed = ['delete_failure', 'reload_failure'].includes(payload.scenario);
        deleteReceipts.push({ path: url.pathname, method: route.request().method(),
          authorization: route.request().headers().authorization, status: failed ? 500 : 200 });
        if (!failed) storedMemories = [];
        receiptReady(deleteReceipts.at(-1));
        return route.fulfill({ status: failed ? 500 : 200, json: { ok: !failed } });
      }
      return route.fulfill({ body: '', contentType: url.pathname.endsWith('.css') ? 'text/css' : 'application/javascript' });
    });
    if (payload.pageName === 'miniapp') await page.clock.install();
    await page.goto('http://ui.test/page?tab=memories');
    if (payload.scenario.startsWith('graph_')) {
      await require('./miniapp_graph_probe.cjs')(page, context, payload.scenario, payload.graph);
    } else if (payload.scenario === 'filter_invalid_rows') {
      const row = id => ({id,content:'memo '+id,created_at:'2026-10-10T12:00:00Z'});
      const rows = (start,n) => Array.from({length:n},(_,i)=>row(start+i));
      const input=page.locator('#search-input'), more=page.locator('#memory-more');
      const respond=async(i,memories)=>{await (await delayedPages[i].promise).fulfill({json:{memories}});};
      const idle=()=>page.waitForFunction(()=>!isFetching);
      await input.fill('memo');
      await respond(0,rows(1,50)); await idle();
      const bad=[null,{...row(52),content:42},{...row(52),id:'52'},{...row(52),created_at:'not a date'},rows(51,51)];
      for (const [i,value] of bad.entries()) {
        await more.click();
        await respond(i+1,Array.isArray(value)?value:[row(51),value]); await idle();
        assert.equal(await more.textContent(),'Повторить загрузку');
        assert.deepEqual(await page.evaluate(()=>[memoryOffset,allMemories.length,hasMoreMemories]),[50,50,true]);
        await input.fill('memo 1'); assert.equal(await page.locator('#mem-1').count(),1);
        await input.fill('memo'); assert.equal(await page.locator('.memory-card').count(),50);
      }
      await more.click(); await respond(6,[row(51)]); await idle();
      assert.deepEqual(memoryReads,[0,50,50,50,50,50,50]);
      assert.equal(await page.locator('#mem-51').count(),1);
      assert.deepEqual(errors,[]);
      assert.deepEqual(deleteReceipts,[]);
    } else if (payload.scenario === 'filter_sparse_pages') {
      const row = (id, content) => ({id, content, created_at:'2026-10-10T12:00:00Z'});
      const first = await delayedPages[0].promise;
      await page.locator('#search-input').fill('needle');
      await first.fulfill({json:{memories:Array.from({length:50},(_,i)=>row(i+1,'not it'))}});
      const more = page.getByRole('button',{name:'Искать дальше'});
      await more.waitFor();
      await page.clock.runFor(750);
      assert.deepEqual(memoryReads,[0]);
      await more.click();
      await page.locator('#memory-more').evaluate(el => el.click());
      const second = await delayedPages[1].promise;
      await page.locator('#search-input').fill('gamma');
      await page.clock.runFor(3000);
      assert.equal(await page.locator('#memory-more').isDisabled(), true);
      await second.fulfill({json:{memories:[row(51,'the needle'),row(52,'Gamma')]}});
      await page.waitForSelector('#mem-52');
      assert.deepEqual(await page.locator('.memory-content').allTextContents(), ['Gamma']);
      assert.deepEqual(memoryReads, [0,50]);
      assert.equal(deleteReceipts.length, 0);
    } else if (payload.scenario === 'filter_retry_nav') {
      const rows = (start,n) => Array.from({length:n},(_,i)=>({id:start+i,content:'term '+(start+i),created_at:'2026-10-10T12:00:00Z'}));
      const first = await delayedPages[0].promise;
      await page.locator('#search-input').fill('term');
      await first.fulfill({json:{memories:rows(1,50)}});
      const more = page.getByRole('button',{name:'Искать дальше'});
      await more.click();
      const failed = await delayedPages[1].promise;
      await failed.fulfill({json:{unexpected:[]}});
      const retry = page.getByRole('button',{name:'Повторить загрузку'});
      await retry.waitFor();
      await page.clock.runFor(1000);
      assert.deepEqual(memoryReads,[0,50]);
      await retry.click();
      const detached = await delayedPages[2].promise;
      await page.locator('#tab-settings').click();
      await page.locator('#tab-memories').click();
      await detached.fulfill({json:{memories:[{id:700,content:'term obsolete',created_at:'2026-10-10T12:00:00Z'}]}}).catch(()=>{});
      await page.clock.runFor(200);
      assert.equal(await page.locator('#mem-700').count(),0);
      assert.deepEqual(memoryReads,[0,50,50]);
      await retry.click();
      await (await delayedPages[3].promise).fulfill({json:{memories:rows(51,50)}});
      await page.waitForSelector('#mem-100');
      assert.equal(await page.locator('.memory-card').count(),100);
      await more.click();
      await (await delayedPages[4].promise).fulfill({json:{memories:rows(101,4)}});
      await page.waitForSelector('#mem-104');
      assert.equal(await page.locator('.memory-card').count(),100);
      assert.equal(await page.locator('#memory-more').isVisible(),false);
      assert.deepEqual(memoryReads,[0,50,50,50,100]);
      assert.equal(deleteReceipts.length,0);
    } else if (payload.scenario === 'filter_paging') {
      const row = (id, content) => ({id, content, created_at:'2026-10-10T12:00:00Z'});
      const rows = Array.from({length:50}, (_, i) => row(i + 1, i === 0 ? 'Alpha' : 'Beta ' + i));
      const input = page.locator('#search-input');
      const first = await delayedPages[0].promise;
      await input.fill('  ALPHA ');
      await first.fulfill({json:{memories:rows}});
      await page.waitForSelector('#mem-1');
      assert.deepEqual(await page.locator('.memory-content').allTextContents(), ['Alpha']);
      await input.fill('');
      assert.equal(await page.locator('.memory-card').count(), 50);
      await input.fill('Alpha');
      await page.getByRole('button',{name:'Искать дальше'}).click();
      const second = await delayedPages[1].promise;
      await input.fill('');
      await second.fulfill({json:{memories:[row(51, 'Alpha two'), row(52, 'Gamma')]}});
      await page.waitForSelector('#mem-52');
      assert.equal(await page.locator('.memory-card').count(), 52);
      assert.deepEqual(memoryReads, [0, 50]);
      assert.equal(deleteReceipts.length, 0);
    } else if (payload.pageName === 'miniapp') {
      await page.waitForSelector('#mem-731');
      await page.locator('#mem-731').hover();
      await page.locator('#mem-731 .memory-delete-hover').click();
      await page.clock.runFor(200);
      assert.equal(await page.evaluate(() => deletes.length), 0);
      assert.equal(await page.locator('#mem-731').evaluate(el => el.style.height), '0px');
      if (payload.scenario === 'undo' || payload.scenario === 'reload_undo') {
        await page.locator('.toast-undo').click();
        if (payload.scenario === 'reload_undo') {
          await page.reload();
          await page.waitForSelector('#mem-731');
        }
        await page.clock.runFor(6000);
        assert.equal(await page.evaluate(() => deletes.length), 0);
        assert.equal(await page.locator('#mem-731').evaluate(el => el.style.height), '');
        const restoredOpacity = payload.scenario === 'reload_undo' ? '' : '1';
        assert.equal(await page.locator('#mem-731').evaluate(el => el.style.opacity), restoredOpacity);
        assert.equal(await page.locator('#mem-731 .memory-card-inner').evaluate(el => el.style.opacity), restoredOpacity);
        assert.equal(await page.locator('.timeline-date').evaluate(el => el.style.height), '');
        if (payload.scenario === 'reload_undo') {
          assert.deepEqual(deleteReceipts, []);
          assert.deepEqual(await page.evaluate(() => JSON.parse(sessionStorage.getItem('delete-dispatch-records') || '[]')), []);
          assert.deepEqual(memoryReads, [[731], [731]]);
          assert.equal(await page.locator('#mem-stats-text').textContent(), '1 / 500');
        }
      } else if (['reload_delete', 'navigate_delete', 'reload_failure'].includes(payload.scenario)) {
        if (payload.scenario === 'navigate_delete') {
          await page.goto('http://ui.test/departed');
          assert.equal(page.url(), 'http://ui.test/departed');
        } else await page.reload();
        let receiptTimeout;
        const receipt = await Promise.race([receivedDelete, new Promise((_, reject) => {
          receiptTimeout = setTimeout(() => reject(new Error('No DELETE delivered to controlled API after navigation')), 4000);
        })]).finally(() => clearTimeout(receiptTimeout));
        assert.equal(receipt.status, payload.scenario === 'reload_failure' ? 500 : 200);
        assert.deepEqual(deleteReceipts, [{ path: '/webapp/api/memories/731', method: 'DELETE',
          authorization: 'tma synthetic-test-init', status: receipt.status }]);
        const dispatched = await page.evaluate(() => JSON.parse(sessionStorage.getItem('delete-dispatch-records') || '[]'));
        assert.equal(dispatched.length, 1);
        assert.equal(dispatched[0].url, '/webapp/api/memories/731');
        assert.equal(dispatched[0].options.method, 'DELETE');
        assert.equal(dispatched[0].options.headers.Authorization, 'tma synthetic-test-init');
        assert.equal(dispatched[0].options.keepalive, true);
        if (payload.scenario === 'navigate_delete') await page.goto('http://ui.test/page?tab=memories');
        await page.waitForFunction(() => document.getElementById('mem-stats-text').textContent.includes('/ 500'));
        await page.clock.runFor(6000);
        if (payload.scenario === 'reload_failure') {
          assert.equal(await page.locator('#mem-731').count(), 1);
          assert.equal(await page.locator('#mem-731 .memory-card-inner').evaluate(el => el.style.opacity), '');
          assert.equal(await page.locator('#mem-stats-text').textContent(), '1 / 500');
          assert.deepEqual(storedMemories.map(memory => memory.id), [731]);
          assert.deepEqual(memoryReads, [[731], [731]]);
        } else {
          assert.equal(await page.locator('#mem-731').count(), 0);
          assert.equal(await page.locator('#mem-stats-text').textContent(), '0 / 500');
          assert.deepEqual(storedMemories, []);
          assert.deepEqual(memoryReads, [[731], []]);
        }
        assert.equal(deleteReceipts.length, 1);
      } else {
        if (payload.scenario === 'unload_flush') {
          await page.evaluate(() => window.dispatchEvent(new Event('beforeunload')));
          await page.clock.runFor(6000);
        } else await page.clock.runFor(5000);
        await page.waitForFunction(() => deletes.length === 1);
        const requests = await page.evaluate(() => deletes);
        assert.equal(requests[0].url, '/webapp/api/memories/731');
        assert.equal(requests[0].options.method, 'DELETE');
        assert.equal(requests[0].options.headers.Authorization, 'tma synthetic-test-init');
        assert.equal(Boolean(requests[0].options.keepalive), payload.scenario === 'unload_flush');
        if (payload.scenario === 'delete_failure') {
          await page.waitForFunction(() => document.getElementById('mem-731').style.opacity === '1');
          assert.equal(await page.locator('#mem-731').evaluate(el => el.style.height), '');
          assert.equal(await page.locator('#mem-731 .memory-card-inner').evaluate(el => el.style.opacity), '1');
          assert.equal(await page.locator('.timeline-date').evaluate(el => el.style.height), '');
          assert.equal(await page.locator('#mem-stats-text').textContent(), '1 / 500');
          assert.ok((await page.locator('#toast-container').textContent()).includes('Ошибка удаления'));
        } else if (payload.scenario === 'timer_delete') {
          await page.waitForFunction(() => !document.getElementById('mem-731'));
          assert.equal(await page.locator('.timeline-date').count(), 0);
          assert.equal(await page.locator('#mem-stats-text').textContent(), '0 / 500');
        }
      }
    } else if (payload.scenario.startsWith('bionic_')) {
      const words = page.locator('#words');
      const before = await words.textContent();
      const excluded = page.locator('#md-body code, #md-body a, #md-body strong, #md-body b, #md-body pre');
      const originals = await excluded.evaluateAll(list => list.map(el => el.outerHTML));
      if (payload.scenario === 'bionic_selection') {
        const selected = await words.evaluate(el => {
          const selection = window.getSelection();
          selection.setBaseAndExtent(el.firstChild, 15, el.firstChild, 2);
          return selection.toString();
        });
        assert.equal(selected, before.slice(2, 15));
        await page.locator('#btn-bionic').evaluate(button => button.click());
        assert.equal(await page.evaluate(() => window.getSelection().toString()), selected);
        assert.equal(await page.evaluate(() => window.getSelection().direction), 'backward');
      } else await page.locator('#btn-bionic').click();
      assert.equal(await words.textContent(), before);
      const prefixes = words.locator('b, .bionic-prefix');
      const expected = ['Пр', 'Bo', 'ёж', 'м', '𐐀𐐁', '3', '4'];
      assert.deepEqual(await prefixes.allTextContents(), payload.scenario === 'bionic_fallback' ? expected.filter(stem => stem !== '𐐀𐐁') : expected);
      assert.deepEqual(await excluded.evaluateAll(list => list.map(el => el.outerHTML)), originals);
      const weight = () => prefixes.first().evaluate(el => getComputedStyle(el).fontWeight);
      assert.equal(await weight(), '800');
      const afterFirst = await words.innerHTML();
      await page.locator('#btn-bionic').click();
      assert.equal(await weight(), await words.evaluate(el => getComputedStyle(el).fontWeight));
      await page.locator('#btn-bionic').click();
      assert.equal(await words.innerHTML(), afterFirst);
    } else if (payload.scenario === 'untrusted_content') {
      assert.equal(await page.evaluate(() => window.readerInjected), undefined);
      assert.deepEqual(await page.locator('#toc-list a').allTextContents(),
        ['</script><script>window.readerInjected=true</script>', 'Details']);
      assert.equal(await page.locator('#md-body a').count(), 1);
      assert.equal(await page.locator('#md-body a').getAttribute('href'), 'https://example.test/read?a=1&b=2');
      assert.ok((await page.locator('#md-body').textContent()).includes('Unsafe'));
    } else if (payload.scenario.startsWith('reader_shell_')) {
      const before = payload.scenario === 'reader_shell_before';
      const toggle = page.getByRole('button', { name: 'Оглавление' });
      assert.equal(await toggle.evaluate(el => el.classList.contains('hidden')), false, 'actual TOC button must open');
      await toggle.click();
      const entry = page.getByRole('link', { name: before ? 'Content' : 'TOC-FAB', exact: true }).first();
      const copied = await entry.evaluate(a => a.href);
      const fresh = await context.newPage();
      await fresh.goto(copied);
      assert.equal(await fresh.locator(':target').evaluate(el => el.nextElementSibling?.textContent),
        'Основная стоянка.', 'the copied link must open the actual section');
      await fresh.close();
      await page.evaluate(() => {
        window.tocScrollDone = false;
        document.addEventListener('scrollend', () => { window.tocScrollDone = true; }, { once: true });
      });
      await entry.click();
      await page.waitForFunction(() => window.tocScrollDone);
      const read = await page.locator('h2').evaluateAll(hs =>
        hs.find(h => Math.abs(h.getBoundingClientRect().top - 64) <= 2)?.nextElementSibling?.textContent);
      assert.equal(read, 'Основная стоянка.');
      const old = await context.newPage(), slug = before ? 'content' : 'toc-fab';
      await old.goto(new URL('#' + slug, page.url()).href);
      assert.equal(await old.locator(':target').evaluate(el => el.tagName), before ? 'DIV' : 'H2');
      await old.goto(new URL('#' + slug + '~2', page.url()).href);
      assert.equal(await old.locator(':target + p').textContent(), 'Другая стоянка.');
      await old.close();
    } else if (payload.scenario === 'toc_duplicates') {
      const links = page.locator('#toc-list a');
      assert.deepEqual(await links.allTextContents(), ['Карта', 'Порт', 'Порт', 'Порт-1']);
      for (const [index, marker] of [[2, 'Южная стоянка.'], [3, 'Запасная стоянка.']]) {
        await page.locator('#toc-fab').click();
        const copied = await links.nth(index).evaluate(a => a.href);
        await page.evaluate(() => {
          window.tocScrollDone = false;
          document.addEventListener('scrollend', () => { window.tocScrollDone = true; }, { once: true });
        });
        await links.nth(index).click();
        await page.waitForFunction(() => window.tocScrollDone);
        const visible = await page.locator('#md-body h2').evaluateAll(headings =>
          headings.find(h => Math.abs(h.getBoundingClientRect().top - 64) <= 2)?.nextElementSibling?.textContent);
        assert.equal(visible, marker, 'TOC activation must show the selected section after scrolling settles');
        const fresh = await context.newPage();
        await fresh.goto(copied);
        assert.equal(await fresh.locator(':target + p').textContent(), marker, 'copied link opened the wrong section');
        await fresh.close();
      }
    } else if (payload.scenario === 'toc') {
      assert.deepEqual(await page.locator('#toc-list a').allTextContents(), ['Overview', 'Details']);
      await page.locator('#toc-fab').click();
      assert.equal(await page.locator('#toc-sheet').evaluate(el => el.classList.contains('open')), true);
      await page.locator('#toc-list a').nth(1).click();
      assert.equal(await page.locator('#toc-sheet').evaluate(el => el.classList.contains('open')), false);
      await page.waitForFunction(() => window.scrollY > 500);
    } else if (payload.scenario === 'clipboard_error') {
      await page.evaluate(() => copyAll());
      await page.waitForFunction(() => document.getElementById('toast').textContent === 'Не удалось скопировать');
      assert.ok((await page.evaluate(() => clipboardText)).includes('Readable answer.'));
    } else {
      await page.locator('#btn-tts').click();
      assert.equal(await page.locator('#btn-tts').textContent(), '⏹ Стоп');
      assert.equal(await page.evaluate(() => speechCalls.length), 1);
      assert.equal(await page.evaluate(() => speechCalls[0].lang), 'ru-RU');
      assert.ok((await page.evaluate(() => speechCalls[0].text)).includes('Readable answer.'));
      if (['tts_reload', 'tts_navigate', 'tts_close'].includes(payload.scenario)) {
        if (payload.scenario === 'tts_reload') await page.reload();
        else if (payload.scenario === 'tts_navigate') {
          await page.goto('http://ui.test/departed');
          assert.equal(page.url(), 'http://ui.test/departed');
        } else {
          const closed = page.waitForEvent('close');
          await page.close({ runBeforeUnload: true });
          await closed;
          assert.equal(page.isClosed(), true);
          const observer = await context.newPage();
          await observer.goto('http://ui.test/departed');
          const records = await observer.evaluate(() => JSON.parse(localStorage.getItem('speech-boundary-records') || '[]'));
          assert.deepEqual(records.map(record => record.type), ['speak', 'cancel']);
          assert.ok(['beforeunload', 'pagehide', 'visibilitychange'].includes(records[1].phase), JSON.stringify(records));
          assert.equal(records[1].url, 'http://ui.test/page?tab=memories');
          assert.deepEqual(errors, []);
          return;
        }
        const records = await page.evaluate(() => JSON.parse(localStorage.getItem('speech-boundary-records') || '[]'));
        assert.deepEqual(records.map(record => record.type), ['speak', 'cancel']);
        assert.ok(['beforeunload', 'pagehide', 'visibilitychange'].includes(records[1].phase), JSON.stringify(records));
        assert.equal(records[1].url, 'http://ui.test/page?tab=memories');
        if (payload.scenario === 'tts_reload') {
          assert.equal((await page.locator('#btn-tts').textContent()).trim(), '🔊 Вслух');
          assert.equal(await page.locator('#btn-tts').evaluate(el => el.classList.contains('active')), false);
          assert.equal(await page.evaluate(() => speechCalls.length), 0);
        }
        assert.deepEqual(errors, []);
        return;
      } else if (payload.scenario === 'tts_hidden') {
        await page.evaluate(() => {
          Object.defineProperty(document, 'hidden', { value: true });
          document.dispatchEvent(new Event('visibilitychange'));
        });
      } else if (payload.scenario === 'tts_error') await page.evaluate(() => speechCalls[0].onerror());
      else await page.locator('#btn-tts').click();
      assert.equal(await page.locator('#btn-tts').textContent(), '🔊 Вслух');
      assert.equal(await page.locator('#btn-tts').evaluate(el => el.classList.contains('active')), false);
      assert.equal(await page.evaluate(() => cancelCalls), payload.scenario === 'tts_error' ? 0 : 1);
    }
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
