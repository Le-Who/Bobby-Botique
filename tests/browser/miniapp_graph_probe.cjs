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
  if (scenario === 'graph_projection') {
    await first.fulfill({json:graph});
    const selected = svg.locator('.graph-node[data-id="150"] circle');
    await selected.waitFor();
    assert.equal(await selected.getAttribute('r'), '15');
    assert.equal(await svg.locator('line').count(), 302);
    const before = await svg.locator('.graph-node').evaluateAll(els => els.map(el => el.getAttribute('transform')));
    await svg.evaluate(el => {
      window.graphWrites = [];
      const observer = new MutationObserver(records => window.graphWrites.push(...records.map(r => r.attributeName)));
      observer.observe(el, {subtree:true, attributes:true, attributeFilter:['transform','x1','y1','x2','y2']});
    });
    const r = await selected.boundingBox();
    const x = r.x + r.width/2, y = r.y + r.height/2;
    await page.mouse.move(x,y);
    await page.mouse.down();
    await page.mouse.move(x+8,y+6);
    await page.mouse.up();
    assert.deepEqual(await svg.locator('.graph-node').evaluateAll(els => els.slice(0,-1).map(el => el.getAttribute('transform'))), before.slice(0,-1));
    assert.notEqual(await svg.locator('.graph-node').last().getAttribute('transform'), before.at(-1));
    const coherent = await svg.evaluate(el => {
      const points = new Map([...el.querySelectorAll('.graph-node')].map(n => [n.dataset.id,n.transform.baseVal.getItem(0).matrix]));
      return [...el.querySelectorAll('line')].every(edge => [[edge.dataset.src,1],[edge.dataset.tgt,2]].every(([id,k]) =>
        Math.abs(+edge.getAttribute('x'+k)-points.get(id).e)<.001 && Math.abs(+edge.getAttribute('y'+k)-points.get(id).f)<.001));
    });
    assert.equal(coherent, true);
    assert.equal(await page.evaluate(() => window.graphWrites.length), 15);
    await back.press('Enter');
    await returned();
    assert.equal(count, 1);
  } else if (scenario === 'graph_drag' || scenario === 'graph_keyboard') {
    await first.fulfill({json:graph});
    await svg.locator('.graph-link').waitFor({state:'attached'});
    const one = svg.locator('.graph-node').first(), two = svg.locator('.graph-node').last();
    if (scenario === 'graph_keyboard') {
      assert.deepEqual(await svg.locator('.graph-node').evaluateAll(els => els.map(el => el.tabIndex)), [0, -1]);
      await one.focus();
      await one.press('ArrowRight');
      assert.equal(await isFocused(two), true);
      await two.press('Space');
      assert.equal(await page.locator('#graph-tooltip').textContent(), 'Two (location)');
      assert.equal(await two.getAttribute('role'), 'button');
      await two.press('Home');
      assert.equal(await isFocused(one), true);
      await one.press('Enter');
      assert.equal(await page.locator('#graph-tooltip').textContent(), 'One (person)');
    } else {
      await zoom.click();
      await page.waitForFunction(() => Math.abs(document.getElementById('graph-g').getScreenCTM().a - 1.3) < .001);
      const circle = one.locator('circle'), before = await circle.boundingBox();
      const x = before.x + before.width / 2, y = before.y + before.height / 2;
      await page.mouse.move(x,y);
      await page.mouse.down();
      await page.mouse.move(x + 40, y + 12);
      const after = await circle.boundingBox();
      assert.ok(Math.abs(after.x-before.x-40)<1 && Math.abs(after.y-before.y-12)<1, JSON.stringify({before,after}));
      const moved = await one.getAttribute('transform');
      const other = {pointerId:7, pointerType:'touch', buttons:1, clientX:x+70, clientY:y+40};
      await one.dispatchEvent('pointermove', other);
      assert.equal(await one.getAttribute('transform'), moved);
      await one.dispatchEvent('pointercancel', {pointerId:1});
      await one.dispatchEvent('pointermove', {...other, pointerId:1, buttons:0});
      assert.equal(await one.getAttribute('transform'), moved);
      await page.mouse.up();
      await page.mouse.move(after.x+after.width/2, after.y+after.height/2);
      await page.mouse.down();
      await one.evaluate(el => el.releasePointerCapture(1));
      await page.mouse.move(after.x + after.width/2 + 2, after.y + after.height/2);
      await one.dispatchEvent('pointermove', {...other, pointerId:1, buttons:1});
      assert.equal(await one.getAttribute('transform'), moved);
      await page.mouse.up();
    }
    await back.press('Enter');
    await returned();
    assert.equal(count, 1);
  } else if (scenario === 'graph_navigation') {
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
