const assert = require('node:assert/strict');
const fs = require('node:fs');
const { chromium } = require('playwright');
const payload = JSON.parse(fs.readFileSync(0, 'utf8'));
(async () => {
  const browser = await chromium.launch({ headless: true });
  try {
    const page = await browser.newPage();
    await page.route('**/*', route => route.fulfill(route.request().url().endsWith('/live')
      ? { body: payload.html, contentType: 'text/html' }
      : { json: { live_settings: {}, voices: [], connection_modes: [], thinking_presets: [] } }));
    await page.goto('http://live.test/live');
    const samples = await page.evaluate(() => {
      playbackCtx = new OfflineAudioContext(1, 1, 24000);
      playbackCtx.resume = () => Promise.resolve();
      const pcm = Int16Array.from({ length: 65536 }, (_, i) => i - 32768);
      const NativeFloat32 = Float32Array;
      let temporaryFloatBytes = 0, checked = 0;
      globalThis.Float32Array = new Proxy(NativeFloat32, {
        construct(target, args) {
          const view = Reflect.construct(target, args);
          if (typeof args[0] === 'number') temporaryFloatBytes += view.byteLength;
          return view;
        }
      });
      try {
        for (let position = 0; position < pcm.length; position += 2400) {
          const packet = pcm.subarray(position, position + 2400);
          const bytes = new Uint8Array(packet.buffer, packet.byteOffset, packet.byteLength);
          enqueueAudio(btoa(String.fromCharCode(...bytes)));
          const buf = scheduledSources.at(-1).buffer;
          const out = buf.getChannelData(0);
          if (buf.sampleRate !== 24000 || buf.numberOfChannels !== 1 || out.length !== packet.length ||
              packet.some((x, i) => out[i] !== x / 32768)) throw Error('PCM samples or playback format changed');
          checked += out.length;
        }
        const before = scheduledSources.length;
        let oddName = '';
        try { enqueueAudio(btoa('abc')); } catch (err) { oddName = err.name; }
        return { checked, temporaryFloatBytes, oddName, oddWasScheduled: before !== scheduledSources.length };
      } finally {
        globalThis.Float32Array = NativeFloat32;
        flushPlayback();
      }
    });
    assert.deepEqual(samples, { checked: 65536, temporaryFloatBytes: 0, oddName: 'RangeError', oddWasScheduled: false });
    const report = await page.evaluate(async () => {
      playbackCtx = new OfflineAudioContext(1, 24000, 24000);
      const pcm = btoa(String.fromCharCode(...new Uint8Array(new Int16Array(2400).fill(8192).buffer)));
      for (let i = 0; i < 4; i++) enqueueAudio(pcm);
      const start = nextPlaybackTime - .4;
      const rendered = await playbackCtx.startRendering();
      const samples = rendered.getChannelData(0);
      const boundary = Math.round((start + .2) * 24000);
      let error = 0;
      for (let i = boundary - 12; i <= boundary + 12; i++) {
        error = Math.max(error, Math.abs(samples[i] - .25));
      }
      return { error, queuedDuration: nextPlaybackTime - start };
    });
    assert.ok(report.error < .00001, `continuous PCM must stay continuous across packets: ${JSON.stringify(report)}`);
    assert.ok(Math.abs(report.queuedDuration - .4) < 1 / 24000);
    const stalled = await page.evaluate(async () => {
      playbackCtx = new OfflineAudioContext(1, 24000, 24000);
      scheduledSources = []; nextPlaybackTime = 0; playbackTurnEnded = true;
      const pcm = btoa(String.fromCharCode(...new Uint8Array(new Int16Array(2400).fill(8192).buffer)));
      enqueueAudio(pcm);
      const paused = playbackCtx.suspend(.25);
      const rendering = playbackCtx.startRendering();
      await paused;
      const resume = playbackCtx.resume.bind(playbackCtx);
      playbackCtx.resume = () => Promise.resolve();
      enqueueAudio(pcm);
      finishPlaybackTurn();
      await resume();
      const samples = (await rendering).getChannelData(0);
      let jump = 0, jumpIndex = 0;
      for (let i = 1; i < samples.length; i++) {
        const delta = Math.abs(samples[i] - samples[i - 1]);
        if (delta > jump) { jump = delta; jumpIndex = i; }
      }
      return { jump, jumpTime: jumpIndex / 24000, before: samples[jumpIndex - 1], after: samples[jumpIndex] };
    });
    assert.ok(stalled.jump < .004, `network underruns must fade rather than click: ${JSON.stringify(stalled)}`);
    const stopped = await page.evaluate(async () => {
      playbackCtx = new OfflineAudioContext(1, 24000, 24000);
      scheduledSources = []; nextPlaybackTime = 0; playbackTurnEnded = true;
      const pcm = btoa(String.fromCharCode(...new Uint8Array(new Int16Array(2400).fill(8192).buffer)));
      enqueueAudio(pcm);
      const paused = playbackCtx.suspend(.218);
      const rendering = playbackCtx.startRendering();
      await paused;
      flushPlayback();
      await playbackCtx.resume();
      const samples = (await rendering).getChannelData(0);
      let jump = 0;
      for (let i = 1; i < samples.length; i++) jump = Math.max(jump, Math.abs(samples[i] - samples[i - 1]));
      return { jump };
    });
    assert.ok(stopped.jump < .004, `stopping during a fade must preserve instantaneous gain: ${JSON.stringify(stopped)}`);
  } finally { await browser.close(); }
})().catch(error => { console.error(error); process.exitCode = 1; });
