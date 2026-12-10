const assert = require('node:assert/strict');

module.exports = async function checkGraph(page, context, scenario, graph) {
  const responses = [Promise.withResolvers(), Promise.withResolvers()];
  let count = 0;
  await context.route('**/webapp/api/graph?*', route => {
    assert.equal(route.request().method(), 'GET');
    assert.equal(route.request().headers().authorization, 'tma synthetic-test-init');
    assert.equal(new URL(route.request().url()).search, '?limit=150');
    assert.ok(count < responses.length, 'unexpected extra graph request');
    responses[count++].resolve(route);
  });
  const trigger = page.getByRole('button', {name:'Открыть граф знаний'});
  const back = page.getByRole('button', {name:'Назад к памяти'});
  const svg = page.locator('#graph-svg');
  const zoom = page.getByRole('button', {name:'Увеличить масштаб графа'});
  const isFocused = locator => locator.evaluate(el => el === document.activeElement);
  const open = async () => {
    await trigger.focus();
    await trigger.press('Enter');
    await back.waitFor();
    assert.equal(await isFocused(back), true);
    assert.equal(await page.evaluate(() => window.backVisible), true);
  };
  const returned = async () => {
    assert.equal(await isFocused(trigger), true);
    assert.equal(await page.locator('#page-memories').isVisible(), true);
    assert.equal(await page.locator('#page-graph').isVisible(), false);
    assert.equal(await page.evaluate(() => window.backVisible), false);
  };
  await open();
  assert.equal(await zoom.isEnabled(), false);
  const first = await responses[0].promise;
  await page.locator('#graph-open-btn').evaluate(el => el.click());
  assert.equal(count, 1);
  if (scenario === 'graph_navigation') {
    await first.fulfill({json:graph});
    await svg.locator('.graph-link').waitFor({state:'attached'});
    assert.deepEqual(await svg.locator('.graph-node text').allTextContents(), ['One', 'Two']);
    assert.deepEqual(await svg.locator('.graph-node circle').evaluateAll(els => els.map(el => el.getAttribute('fill'))), ['#4A90D9', '#C75050']);
    assert.equal(await svg.locator('.graph-link').getAttribute('stroke-opacity'), '0.7');
    await svg.locator('.graph-node circle').first().click();
    assert.equal(await page.locator('#graph-tooltip').textContent(), 'One (person)');
    await zoom.focus();
    await zoom.press('Space');
    assert.ok((await svg.locator('#graph-g').getAttribute('style')).includes('scale(1.3)'));
    await page.evaluate(() => window.telegramBack());
    await returned();
    assert.equal(await svg.locator('.graph-node').count(), 0);
    assert.equal(await page.locator('#graph-tooltip').textContent(), '');
    await open();
    const fresh = await responses[1].promise;
    await fresh.fulfill({json:{nodes:[], edges:[]}});
    await page.getByText('Граф пуст', {exact:true}).waitFor();
    assert.equal(await svg.locator('.graph-node').count(), 0);
    await back.press('Enter');
    await returned();
    assert.equal(count, 2);
  } else {
    await back.press('Enter');
    await returned();
    await open();
    const second = await responses[1].promise;
    await first.fulfill({json:graph}).catch(() => {});
    await page.clock.runFor(50);
    assert.equal(await svg.locator('.graph-node').count(), 0);
    assert.equal(await isFocused(back), true);
    await second.fulfill({json:{nodes:[], edges:[]}});
    const empty = page.getByText('Граф пуст', {exact:true});
    await empty.waitFor();
    const canvas = await page.locator('#graph-canvas').boundingBox();
    const text = await empty.boundingBox();
    assert.ok(text.y >= canvas.y && text.y + text.height <= canvas.y + canvas.height);
    assert.equal(await zoom.isEnabled(), false);
    assert.equal(count, 2);
    await back.press('Enter');
    await returned();
  }
};
