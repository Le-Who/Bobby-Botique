// Observe fetch at dispatch: advancing a page timer does not await the Node route callback.
const assert = require('node:assert/strict');

module.exports = async function pollClock(page, endpoint) {
  const start = Date.UTC(2026, 9, 28, 12);
  await page.clock.install({time: start});
  await page.clock.pauseAt(start + 60000);
  await page.addInitScript(prefix => {
    const nativeFetch = window.fetch.bind(window);
    window.__dailyPollCalls = [];
    window.fetch = (input, init) => {
      const url = new URL(typeof input === 'string' ? input : input.url ?? input, location.href);
      const method = (init?.method || input?.method || 'GET').toUpperCase();
      if (url.pathname === prefix || url.pathname.startsWith(prefix + '/') || method !== 'GET')
        window.__dailyPollCalls.push([method, url.pathname, url.search]);
      return nativeFetch(input, init);
    };
  }, endpoint);
  return async milliseconds => {
    const calls = () => page.evaluate(() => window.__dailyPollCalls);
    const before = await calls();
    await page.clock.runFor(milliseconds);
    assert.deepEqual(await calls(), before, 'A paused job must not dispatch a read or admission');
  };
};
