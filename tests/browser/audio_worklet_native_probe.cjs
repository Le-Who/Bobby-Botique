const assert = require('node:assert/strict');
const { createHash } = require('node:crypto');
const fs = require('node:fs');
const http = require('node:http');
const { chromium } = require('playwright');

function signal(i) {
  if (i % 599 === 0) return -1.25;
  if (i % 431 === 0) return 1.25;
  return Math.fround((Math.imul(i ^ (i >>> 7), 2654435761) >>> 0) / 2147483648 - 1);
}

async function run() {
  const module = fs.readFileSync('app/static/js/audio-processor.js');
  const server = http.createServer((req, res) => {
    if (req.url === '/mic.js') { res.writeHead(200, { 'Content-Type': 'text/javascript' }); res.end(module); }
    else if (req.url === '/') { res.writeHead(200, { 'Content-Type': 'text/html' }); res.end('<!doctype html><title>Offline PCM</title>'); }
    else { res.writeHead(404); res.end(); }
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  let browser;
  try {
    browser = await chromium.launch({ headless: true });
    const page = await browser.newPage();
    await page.goto('http://127.0.0.1:' + server.address().port + '/');
    for (const [rate, quanta, delayed = false] of [[48000, 11], [48000, 386], [44100, 366], [22050, 251], [48000, 750, true]]) {
      const frames = quanta * 128, sizes = [];
      let outputs = 0, sent = 0;
      for (let end = 127; end < frames; end += 128) {
        while (outputs * rate / 16000 <= end) outputs++;
        if (outputs - sent >= 1600) { sizes.push(outputs - sent); sent = outputs; }
      }
      const oracle = new Int16Array(sent);
      for (let k = 0; k < sent; k++) {
        const pos = k * rate / 16000, i = Math.floor(pos), f = pos - i;
        const x = Math.max(-1, Math.min(1, Math.fround(signal(i) * (1 - f) + signal(i + (f > 0)) * f)));
        oracle[k] = x * (x < 0 ? 32768 : 32767);
      }
      const result = await page.evaluate(async ({ rate, frames, count, delayed }) => {
        const ctx = new OfflineAudioContext(2, frames, rate);
        await ctx.audioWorklet.addModule('/mic.js');
        const buffer = ctx.createBuffer(2, frames, rate), first = buffer.getChannelData(0);
        for (let i = 0; i < frames; i++) first[i] = i % 599 === 0 ? -1.25 : i % 431 === 0 ? 1.25 : (Math.imul(i ^ (i >>> 7), 2654435761) >>> 0) / 2147483648 - 1;
        buffer.getChannelData(1).fill(.91);
        const source = ctx.createBufferSource(); source.buffer = buffer;
        const worklet = new AudioWorkletNode(ctx, 'mic-processor', { channelCount: 2, channelCountMode: 'explicit', channelInterpretation: 'discrete' });
        const packets = [];
        let done, fail, timer;
        const received = new Promise((resolve, reject) => { done = resolve; fail = reject; });
        worklet.onprocessorerror = () => fail(new Error('processorerror'));
        const receive = event => {
          if (!(event.data instanceof ArrayBuffer)) return fail(new Error('not ArrayBuffer'));
          packets.push(new Uint8Array(event.data)); if (packets.length === count) done();
        };
        if (!delayed) worklet.port.onmessage = receive;
        source.connect(worklet).connect(ctx.destination); source.start();
        try {
          timer = setTimeout(() => fail(new Error('missing wire packets: ' + packets.length + '/' + count)), 3500);
          const rendered = ctx.startRendering();
          if (delayed) { await rendered; worklet.port.onmessage = receive; }
          await Promise.all([rendered, count ? received : Promise.resolve()]);
          await new Promise(resolve => setTimeout(resolve, 20));
        } finally { clearTimeout(timer); worklet.port.close(); }
        const all = new Uint8Array(packets.reduce((n, packet) => n + packet.byteLength, 0));
        let offset = 0;
        for (const packet of packets) { all.set(packet, offset); offset += packet.byteLength; }
        const digest = new Uint8Array(await crypto.subtle.digest('SHA-256', all));
        return { sizes: packets.map(packet => packet.byteLength / 2), hash: [...digest].map(x => x.toString(16).padStart(2, '0')).join('') };
      }, { rate, frames, count: sizes.length, delayed });
      assert.deepEqual(result.sizes, sizes);
      assert.equal(result.hash, createHash('sha256').update(Buffer.from(oracle.buffer)).digest('hex'));
    }
    process.stdout.write(JSON.stringify({ contexts: 5 }));
  } finally { if (browser) await browser.close(); await new Promise(resolve => server.close(resolve)); }
}
run().catch(error => { console.error(error); process.exitCode = 1; });
