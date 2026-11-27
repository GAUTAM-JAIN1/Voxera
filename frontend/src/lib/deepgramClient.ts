import { WS_BASE } from "@/lib/api";
import { vlog, vwarn } from "@/lib/voiceLoop";

const TARGET_RATE = 16000;
const CHUNK_SAMPLES = 1600; // 100ms @ 16kHz
const KEEPALIVE_MS = 5000;
const CONNECT_TIMEOUT_MS = 5000;

const WORKLET_SRC = `
class VxPcmTap extends AudioWorkletProcessor {
  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    if (ch && ch.length) { const copy = ch.slice(0); this.port.postMessage(copy, [copy.buffer]); }
    return true;
  }
}
registerProcessor("vx-pcm-tap", VxPcmTap);
`;

/** Streaming linear-interpolation resampler (keeps fractional phase + tail between pushes). */
class LinearResampler {
  private buf = new Float32Array(0);
  private pos = 0;
  constructor(private inRate: number, private outRate: number) {}
  reset() { this.buf = new Float32Array(0); this.pos = 0; }
  push(input: Float32Array): Float32Array {
    const merged = new Float32Array(this.buf.length + input.length);
    merged.set(this.buf);
    merged.set(input, this.buf.length);
    const step = this.inRate / this.outRate;
    const out: number[] = [];
    let pos = this.pos;
    while (pos + 1 < merged.length) {
      const i = Math.floor(pos);
      const f = pos - i;
      out.push(merged[i] * (1 - f) + merged[i + 1] * f);
      pos += step;
    }
    const consumed = Math.floor(pos);
    this.buf = merged.slice(consumed);
    this.pos = pos - consumed;
    return Float32Array.from(out);
  }
}

export interface DeepgramClientOptions {
  stream: MediaStream;
  ctx: AudioContext;
  startPaused?: boolean;
  onInterim?: (text: string) => void;
  onUtterance: (fullText: string) => void;
  onClose?: (info: { code: number; reason: string }) => void;
}

export class DeepgramStreamClient {
  private ws: WebSocket | null = null;
  private source: MediaStreamAudioSourceNode | null = null;
  private node: AudioWorkletNode | null = null;
  private sink: GainNode | null = null;
  private resampler: LinearResampler;
  private acc = new Int16Array(CHUNK_SAMPLES);
  private accLen = 0;
  private paused: boolean;
  private keepAliveTimer = 0;
  private finals: string[] = [];
  private interim = "";
  private stopped = false;
  private ready = false;

  constructor(private opts: DeepgramClientOptions) {
    this.paused = !!opts.startPaused;
    this.resampler = new LinearResampler(opts.ctx.sampleRate, TARGET_RATE);
  }

  get isOpen(): boolean {
    return this.ready && !this.stopped && this.ws?.readyState === WebSocket.OPEN;
  }

  /** Resolves once the backend says Deepgram upstream is connected ("ready"). Rejects on any failure. */
  async connect(): Promise<void> {
    const { ctx, stream } = this.opts;
    if (!ctx.audioWorklet) throw new Error("AudioWorklet unsupported");

    const url = URL.createObjectURL(new Blob([WORKLET_SRC], { type: "application/javascript" }));
    try {
      await ctx.audioWorklet.addModule(url);
    } finally {
      URL.revokeObjectURL(url);
    }

    await new Promise<void>((resolve, reject) => {
      const ws = new WebSocket(`${WS_BASE}/ws/voice/stt`);
      ws.binaryType = "arraybuffer";
      this.ws = ws;
      let settled = false;
      const fail = (e: Error) => { if (!settled) { settled = true; clearTimeout(t); reject(e); } };
      const t = setTimeout(() => fail(new Error("Deepgram WS connect timeout")), CONNECT_TIMEOUT_MS);

      ws.onmessage = (ev) => {
        if (typeof ev.data !== "string") return;
        let msg: { type?: string; text?: string; speech_final?: boolean };
        try { msg = JSON.parse(ev.data); } catch { return; }
        if (msg.type === "ready" && !settled) {
          settled = true; clearTimeout(t); this.ready = true; resolve(); return;
        }
        this.handleMessage(msg);
      };
      ws.onerror = () => fail(new Error("Deepgram WS error"));
      ws.onclose = (ev) => {
        fail(new Error(`Deepgram WS closed (${ev.code} ${ev.reason || ""})`));
        if (this.ready && !this.stopped) {
          this.teardownAudio();
          this.opts.onClose?.({ code: ev.code, reason: ev.reason });
        }
      };
    });

    // Audio graph: mic -> worklet tap -> muted sink (keeps the worklet pulled in every browser)
    this.source = ctx.createMediaStreamSource(stream);
    this.node = new AudioWorkletNode(ctx, "vx-pcm-tap", { numberOfInputs: 1, numberOfOutputs: 1, channelCount: 1 });
    this.sink = ctx.createGain();
    this.sink.gain.value = 0;
    this.node.port.onmessage = (e: MessageEvent<Float32Array>) => this.onFrames(e.data);
    this.source.connect(this.node);
    this.node.connect(this.sink);
    this.sink.connect(ctx.destination);

    if (this.paused) this.startKeepAlive();
    vlog("deepgram: streaming ready", { inRate: ctx.sampleRate, paused: this.paused });
  }

  pauseStreaming(): void {
    if (this.paused || this.stopped) return;
    this.paused = true;
    this.accLen = 0;
    this.resampler.reset();
    this.finals = [];
    this.interim = "";
    this.startKeepAlive();
  }

  resumeStreaming(): void {
    if (!this.paused || this.stopped) return;
    this.paused = false;
    this.stopKeepAlive();
    this.finals = [];
    this.interim = "";
    this.accLen = 0;
    this.resampler.reset();
  }

  stop(): void {
    if (this.stopped) return;
    this.stopped = true;
    this.stopKeepAlive();
    this.teardownAudio();
    const ws = this.ws;
    this.ws = null;
    if (ws) {
      ws.onmessage = ws.onerror = ws.onclose = null;
      try { if (ws.readyState === WebSocket.OPEN) ws.close(1000, "client stop"); } catch {}
    }
  }

  private teardownAudio(): void {
    try { if (this.node) this.node.port.onmessage = null; } catch {}
    for (const n of [this.source, this.node, this.sink]) { try { n?.disconnect(); } catch {} }
    this.source = this.node = this.sink = null;
    this.stopKeepAlive();
  }

  private startKeepAlive(): void {
    if (this.keepAliveTimer) return;
    const send = () => this.sendText({ type: "KeepAlive" });
    send();
    this.keepAliveTimer = window.setInterval(send, KEEPALIVE_MS);
  }

  private stopKeepAlive(): void {
    if (this.keepAliveTimer) { window.clearInterval(this.keepAliveTimer); this.keepAliveTimer = 0; }
  }

  private sendText(obj: unknown): void {
    if (this.ws?.readyState === WebSocket.OPEN) { try { this.ws.send(JSON.stringify(obj)); } catch {} }
  }

  private onFrames(frames: Float32Array): void {
    if (this.paused || this.stopped || this.ws?.readyState !== WebSocket.OPEN) return;
    const pcm = this.resampler.push(frames);
    for (let i = 0; i < pcm.length; i++) {
      const s = Math.max(-1, Math.min(1, pcm[i]));
      this.acc[this.accLen++] = s < 0 ? s * 0x8000 : s * 0x7fff;
      if (this.accLen === CHUNK_SAMPLES) {
        this.ws.send(this.acc.slice(0).buffer);
        this.accLen = 0;
      }
    }
  }

  private emitUtterance(): void {
    const full = this.finals.join(" ").replace(/\s+/g, " ").trim();
    this.finals = [];
    this.interim = "";
    if (full) this.opts.onUtterance(full);
  }

  private handleMessage(msg: { type?: string; text?: string; speech_final?: boolean }): void {
    if (this.paused) return; // late frames from before pause must never leak into a new turn
    switch (msg.type) {
      case "interim":
        this.interim = msg.text || "";
        this.opts.onInterim?.([...this.finals, this.interim].join(" ").trim());
        break;
      case "final":
        if (msg.text) this.finals.push(msg.text);
        this.interim = "";
        this.opts.onInterim?.(this.finals.join(" ").trim());
        if (msg.speech_final && this.finals.length) this.emitUtterance();
        break;
      case "utterance_end":
        if (this.finals.length) this.emitUtterance();
        break;
      default:
        break;
    }
  }
}
