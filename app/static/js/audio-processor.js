const MIC_SAMPLE_RATE = 16000;
const MIC_PACKET_SAMPLES = 1600;
const MIC_BUFFER_SAMPLES = 2048;

class MicProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this._pcm = new Int16Array(MIC_BUFFER_SAMPLES);
    this._used = 0;
    this._inputSamples = 0;
    this._outputSamples = 0;
    this._lastSample = 0;
  }

  process(inputs) {
    const channel = inputs[0]?.[0];
    if (!channel?.length) return true;
    const rate = sampleRate;
    const start = this._inputSamples;
    const end = start + channel.length - 1;
    let used = this._used;
    let pcm = this._pcm;
    const capacity = used + Math.ceil(channel.length * MIC_SAMPLE_RATE / rate) + 1;
    if (capacity > pcm.length) {
      pcm = new Int16Array(capacity);
      pcm.set(this._pcm.subarray(0, used));
      this._pcm = pcm;
    }
    for (;;) {
      const position = this._outputSamples * rate / MIC_SAMPLE_RATE;
      if (position > end) break;
      const lo = Math.floor(position), fraction = position - lo;
      const index = lo - start;
      const left = index < 0 ? this._lastSample : channel[index];
      const right = fraction > 0 ? channel[index + 1] : left;
      const value = Math.fround(left * (1 - fraction) + right * fraction);
      const sample = Math.max(-1, Math.min(1, value));
      pcm[used++] = sample * (sample < 0 ? 32768 : 32767);
      this._outputSamples++;
    }
    this._inputSamples = end + 1;
    this._lastSample = channel[channel.length - 1];
    if (used >= MIC_PACKET_SAMPLES) {
      const packet = pcm.slice(0, used).buffer;
      this.port.postMessage(packet, [packet]);
      if (pcm.length > MIC_BUFFER_SAMPLES) this._pcm = new Int16Array(MIC_BUFFER_SAMPLES);
      used = 0;
    }
    this._used = used;
    return true;
  }
}

registerProcessor('mic-processor', MicProcessor);
