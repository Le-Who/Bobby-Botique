const assert = require('node:assert/strict');
const fs = require('node:fs');
const { chromium } = require('playwright');
const fixture = JSON.parse(fs.readFileSync(0, 'utf8'));

(async () => {
  const browser = await chromium.launch({ headless:true });
  try {
    const context = await browser.newContext({ permissions:['clipboard-read', 'clipboard-write'], acceptDownloads:true });
    const page = await context.newPage(), errors = [];
    page.setDefaultTimeout(4000);
    page.on('pageerror', error => errors.push(error.message));
    await page.route('**/*', route => route.request().url() === 'http://localhost/reader'
      ? route.fulfill({contentType:'text/html', body:fixture.html})
      : route.fulfill({contentType:'text/plain', body:''}));
    await page.goto('http://localhost/reader');
    for (const [index, [lang, snippet]] of fixture.snippets.entries()) {
      const expected = snippet.replace(/\r\n?/g, '\n'); // HTML tokenization normalizes source line breaks.
      const block = page.locator('#md-body .code-block').nth(index);
      const click = action => block.locator('[onclick="' + action + '(this)"]').press('Enter');
      assert.equal(await block.locator('code').textContent(), expected);
      await click('expandCode');
      assert.equal(await page.locator('#code-modal').evaluate(el => el.classList.contains('open')), true);
      assert.equal(await page.locator('#code-modal-lang').textContent(), lang);
      assert.equal(await page.locator('#code-modal-code').textContent(), expected);
      await page.locator('#code-modal-close').press('Enter');
      await page.evaluate(() => navigator.clipboard.writeText('[not copied]'));
      await click('copyCode');
      await page.waitForFunction(async wanted => (await navigator.clipboard.readText()) === wanted, expected);
      const [download] = await Promise.all([page.waitForEvent('download'), click('downloadCode')]);
      assert.equal(download.suggestedFilename(), ['snippet.py', 'snippet.go', 'snippet.txt'][index]);
      assert.deepEqual(fs.readFileSync(await download.path()), Buffer.from(expected, 'utf8'));
    }
    assert.deepEqual(errors, []);
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
