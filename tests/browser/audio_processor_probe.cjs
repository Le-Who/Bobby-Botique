const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const request = JSON.parse(fs.readFileSync(0, 'utf8'));
const script = new vm.Script(fs.readFileSync('app/static/js/audio-processor.js', 'utf8'));

function makeProcessor(rate, send) {
  let Processor;
  const context = { sampleRate: rate,
    AudioWorkletProcessor: class { constructor() { this.port = { postMessage: send }; } },
    registerProcessor(name, implementation) { assert.equal(name, 'mic-processor'); Processor = implementation; },
  };
  script.runInNewContext(context);
  return new Processor();
}

function wire(buffer, transfers) {
  assert.equal(Object.prototype.toString.call(buffer), '[object ArrayBuffer]');
  assert.deepEqual(Array.from(transfers), [buffer]);
  const pcm = new Int16Array(structuredClone(buffer, { transfer: [buffer] }));
  assert.equal(buffer.byteLength, 0);
  return pcm;
}

function verify(rate, blocks, kind, withEmpty) {
  const posted = [], actualPackets = [], expectedPackets = [];
  const total = rate;
  const duration = total + Math.ceil(rate / 6) + 1;
  const input = Float32Array.from({ length: duration }, (_, i) => {
    if (i >= total) return 0;
    if (kind === 'ramp') return -.4 + .8 * i / rate;
    switch (i % 43) {
      case 0: return -2;
      case 1: return 2;
      case 2: return -0;
      case 3: return 1 / 65536;
      case 4: return -.5 - 1 / 32768;
      case 5: return (1000.5 + i % 32767) / 32767;
      default: return (Math.imul(i ^ (i >>> 7), 2654435761) >>> 0) / 2147483648 - 1;
    }
  });
  let available = 0, produced = 0, lastPublished = 0, block = 0, emptyChecks = 0;
  const processor = makeProcessor(rate, (buffer, transfers) => {
    const pcm = wire(buffer, transfers);
    actualPackets.push([available, pcm.length]);
    for (const value of pcm) posted.push(value);
  });
  function sendPart(end) {
    while (available < end) {
      if (withEmpty) {
        const before = actualPackets.length;
        for (const empty of [[], [[]], [[new Float32Array(0)]]]) assert.equal(processor.process(empty), true);
        assert.equal(actualPackets.length, before); emptyChecks += 3;
      }
      const start = available;
      available = Math.min(end, start + blocks[block++ % blocks.length]);
      const data = input.subarray(start, available);
      assert.equal(processor.process([[data, new Float32Array(data.length).fill(1)]]), true);
      while (produced * rate / 16000 <= available - 1) produced++;
      if (produced - lastPublished >= 1600) {
        expectedPackets.push([available, produced - lastPublished]);
        lastPublished = produced;
      }
    }
  }
  sendPart(total);
  const naturalSamples = produced;
  const postedBeforePadding = posted.length;
  sendPart(duration);
  assert.deepEqual(actualPackets, expectedPackets);
  assert.ok(posted.length >= naturalSamples);
  let maximumPcmError = 0;
  for (let k = 0; k < posted.length; k++) {
    const position = k * rate / 16000;
    const lo = Math.floor(position), fraction = position - lo;
    const raw = Math.fround(input[lo] * (1 - fraction) + input[lo + (fraction > 0)] * fraction);
    const s = Math.max(-1, Math.min(1, raw));
    assert.equal(posted[k], Math.trunc(s * (s < 0 ? 32768 : 32767)) || 0);
    if (kind === 'ramp' && k < naturalSamples) {
      const expected = -.4 + .8 * k / 16000;
      maximumPcmError = Math.max(maximumPcmError, Math.abs(posted[k] - Math.trunc(expected * (expected < 0 ? 32768 : 32767))));
    }
  }
  return { inputSamples: total, samples: naturalSamples, maximumPcmError,
    postedChunks: actualPackets.length, postedBeforePadding, wireSamples: posted.length,
    emptyChecks, lastRampSample: posted[naturalSamples - 1] };
}

function clippingAndFreshInstance() {
  const clipping = [-2, -1, -.5, 0, .5, 1, 2], sent = [];
  const handle = (buffer, transfers) => sent.push(wire(buffer, transfers));
  const partial = makeProcessor(16000, handle);
  partial.process([[new Float32Array(1599).fill(-.9)]]);
  partial.process([]);
  const fresh = makeProcessor(16000, handle);
  fresh.process([[Float32Array.from({ length: 1600 }, (_, i) => clipping[i % clipping.length])]]);
  assert.equal(sent.length, 1);
  return Array.from(sent[0].subarray(0, clipping.length));
}

process.stdout.write(JSON.stringify({ ...verify(request.rate, request.blocks, request.kind || 'ramp', request.emptyInputs),
  clippedPcm: clippingAndFreshInstance() }));
