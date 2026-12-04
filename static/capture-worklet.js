// Mic capture: resample to 16 kHz mono PCM16, optionally mix synthetic shop/street
// noise (for the "noisy counter" demo), post ~32 ms chunks plus the clean-mic RMS.
class PcmCapture extends AudioWorkletProcessor {
  constructor(options) {
    super();
    this.target = 16000;
    this.ratio = sampleRate / this.target;
    this.chunk = (options.processorOptions && options.processorOptions.chunk) || 512;
    this.buf = new Int16Array(this.chunk);
    this.n = 0;
    this.pos = 0;
    this.sumSq = 0;
    this.cnt = 0;
    this.noise = 0;
    this.brown = 0;
    this.lp = 0;
    this.t = 0;
    this.burst = 0;
    this.horn = 0;
    this.port.onmessage = (e) => { if ('noise' in e.data) this.noise = e.data.noise; };
    // Anti-aliasing low-pass (windowed sinc, cutoff 7 kHz) before downsampling, e.g. 48 kHz phone mics.
    // Without it, everything above 8 kHz folds back into the speech band and hurts recognition.
    this.taps = null;
    if (this.ratio > 1.01) {
      const N = 63, M = (N - 1) / 2, fc = 7000 / sampleRate;
      this.taps = new Float32Array(N);
      let sum = 0;
      for (let n = 0; n < N; n++) {
        const x = n - M;
        const sinc = x === 0 ? 2 * fc : Math.sin(2 * Math.PI * fc * x) / (Math.PI * x);
        const w = 0.54 - 0.46 * Math.cos((2 * Math.PI * n) / (N - 1));
        this.taps[n] = sinc * w;
        sum += this.taps[n];
      }
      for (let n = 0; n < N; n++) this.taps[n] /= sum;
      this.hist = new Float32Array(N);
      this.hpos = 0;
    }
  }

  lowpass(input) {
    if (!this.taps) return input;
    const N = this.taps.length, out = new Float32Array(input.length);
    for (let i = 0; i < input.length; i++) {
      this.hist[this.hpos] = input[i];
      let acc = 0, k = this.hpos;
      for (let n = 0; n < N; n++) {
        acc += this.taps[n] * this.hist[k];
        k = k === 0 ? N - 1 : k - 1;
      }
      out[i] = acc;
      this.hpos = (this.hpos + 1) % N;
    }
    return out;
  }

  noiseSample() {
    const w = Math.random() * 2 - 1;
    this.t++;
    this.brown = (this.brown + 0.02 * w) / 1.02;               // traffic rumble
    this.lp += 0.15 * (w - this.lp);                            // band-limited "crowd"
    const sec = this.t / this.target;
    const babble = this.lp * (0.55 + 0.45 * Math.sin(2 * Math.PI * 3.7 * sec) * Math.sin(2 * Math.PI * 0.9 * sec));
    if (this.burst <= 0 && Math.random() < 0.00006) this.burst = 1500 + Math.random() * 2500; // utensil clatter
    let clatter = 0;
    if (this.burst > 0) { this.burst--; clatter = w * 0.6 * Math.abs(Math.sin(this.t * 0.013)); }
    if (this.horn <= 0 && Math.random() < 0.00002) this.horn = 6000;                          // scooter horn
    let horn = 0;
    if (this.horn > 0) { this.horn--; horn = 0.25 * Math.sign(Math.sin(2 * Math.PI * 420 * sec)); }
    return this.brown * 3.0 + babble * 1.2 + clatter + horn;
  }

  process(inputs) {
    const raw = inputs[0] && inputs[0][0];
    if (!raw) return true;
    const ch = this.lowpass(raw);
    for (; this.pos < ch.length; this.pos += this.ratio) {
      const i = Math.floor(this.pos);
      const f = this.pos - i;
      const a = ch[i];
      const b = i + 1 < ch.length ? ch[i + 1] : a;
      let s = a + (b - a) * f;
      this.sumSq += s * s;
      this.cnt++;
      if (this.noise > 0) s += this.noise * this.noiseSample();
      s = Math.max(-1, Math.min(1, s));
      this.buf[this.n++] = s < 0 ? s * 0x8000 : s * 0x7fff;
      if (this.n === this.chunk) {
        const out = this.buf.slice(0);
        this.port.postMessage({ pcm: out.buffer, rms: Math.sqrt(this.sumSq / Math.max(1, this.cnt)) }, [out.buffer]);
        this.n = 0; this.sumSq = 0; this.cnt = 0;
      }
    }
    this.pos -= ch.length;
    return true;
  }
}
registerProcessor('pcm-capture', PcmCapture);
