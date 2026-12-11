const assert = require('node:assert/strict');
const { chromium } = require('playwright');
const { html, fenced } = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));

(async () => {
  const browser = await chromium.launch({ headless: true });
  try {
    const context = await browser.newContext({ colorScheme: 'light', permissions: ['clipboard-read', 'clipboard-write'] });
    const page = await context.newPage(), errors = [], requests = [];
    const firstAsset = Promise.withResolvers();
    page.setDefaultTimeout(4000);
    page.on('pageerror', error => errors.push(error.message));
    await context.route('**/*', route => {
      const url = new URL(route.request().url());
      if (url.href === 'https://reader.test/page') return route.fulfill({ contentType: 'text/html', body: html });
      if (url.hostname !== 'cdnjs.cloudflare.com') return route.abort();
      const file = url.pathname.split('/').pop();
      requests.push(file);
      if (!fenced) {
        firstAsset.resolve(file);
        return route.abort();
      }
      if (file === 'highlight.min.js') return route.fulfill({
        contentType: 'application/javascript',
        body: `window.hljs = {highlightElement(el) {
          const lang = [...el.classList].find(c => c.startsWith('language-'));
          if (!['language-python', 'language-javascript'].includes(lang) || el.dataset.highlighted) return;
          el.classList.add('hljs');
          el.dataset.highlighted = 'yes';
          const token = document.createElement('span');
          token.className = 'hljs-keyword';
          token.textContent = el.textContent;
          el.replaceChildren(token);
        }}`,
      });
      return route.fulfill({ contentType: 'text/css', body: file.includes('dark')
        ? '.hljs{color:rgb(4,5,6)}' : '.hljs{color:rgb(1,2,3)}' });
    });
    await page.goto('https://reader.test/page', { waitUntil: 'commit' });
    const toc = page.getByRole('button', { name: 'Оглавление' });
    if (!fenced) await Promise.race([toc.waitFor(), firstAsset.promise.then(file => assert.fail('Unneeded request: ' + file))]);
    await toc.press('Enter');
    assert.equal(await page.getByRole('link', { name: 'Подробности' }).getAttribute('href'), '#%D0%BF%D0%BE%D0%B4%D1%80%D0%BE%D0%B1%D0%BD%D0%BE%D1%81%D1%82%D0%B8');
    await page.getByRole('link', { name: 'Подробности' }).press('Enter');
    await page.locator('#copy-btn').press('Enter');
    await page.waitForFunction(async () => (await navigator.clipboard.readText()) === document.querySelector('#md-body').innerText);
    if (fenced) await page.waitForFunction(() => {
      const el = document.querySelector('.code-block [data-highlighted]');
      return el && getComputedStyle(el).color === 'rgb(1, 2, 3)';
    });
    await page.emulateMedia({ colorScheme: 'dark' });
    await page.waitForFunction(() => document.documentElement.classList.contains('dark'));
    if (fenced) {
      await page.waitForFunction(() => getComputedStyle(document.querySelector('.code-block code')).color === 'rgb(4, 5, 6)');
      const cases = [
        ['print("ёж & <лёд>")\n', true],
        ['const n = 3;\n', true],
        ['n < 3\n', false],
      ];
      for (const index of [0, 1, 0, 0, 2, 1]) {
        const [expected, supported] = cases[index];
        await page.getByTitle('Развернуть').nth(index).press('Enter');
        const code = page.locator('#code-modal.open code');
        assert.equal(await code.textContent(), expected);
        assert.equal(await code.getAttribute('data-highlighted'), supported ? 'yes' : null);
        assert.equal(await code.locator('.hljs-keyword').count(), supported ? 1 : 0);
        await page.locator('#code-modal-close').press('Enter');
      }
    }
    await page.waitForLoadState('load');
    assert.deepEqual([...new Set(requests)].sort(), fenced ? ['github-dark.min.css', 'github.min.css', 'highlight.min.js'] : []);
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
