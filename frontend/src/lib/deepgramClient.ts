import { WS_BASE } from "@/lib/api";
import { vlog, vwarn } from "@/lib/voiceLoop";

const KEEPALIVE_MS = 5000;
const CONNECT_TIMEOUT_MS = 5000;
const UTTERANCE_FLUSH_MS = 1400;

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

export interface DeepgramClientOptions {
  stream: MediaStream;
  ctx: AudioContext;
  agentId?: string;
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
  private chunkSamples: number;
  private acc: Int16Array;
  private accLen = 0;
  private paused: boolean;
  private keepAliveTimer = 0;
  private flushTimer = 0;
  private finals: string[] = [];
  private interim = "";
  private stopped = false;
  private ready = false;

  constructor(private opts: DeepgramClientOptions) {
    this.paused = !!opts.startPaused;
    const rate = opts.ctx.sampleRate || 48000;
    this.chunkSamples = Math.round(rate * 0.1); // 100ms at native rate
    this.acc = new Int16Array(this.chunkSamples);
  }

  get isOpen(): boolean {
    return this.ready && !this.stopped && this.ws?.readyState === WebSocket.OPEN;
  }

  /** Resolves once the backend says Deepgram upstream is connected ("ready"). Rejects on any failure. */
  async connect(): Promise<void> {
    const { ctx, stream, agentId } = this.opts;
    if (!ctx.audioWorklet) throw new Error("AudioWorklet unsupported");

    const url = URL.createObjectURL(new Blob([WORKLET_SRC], { type: "application/javascript" }));
    try {
      await ctx.audioWorklet.addModule(url);
    } finally {
      URL.revokeObjectURL(url);
    }

    await new Promise<void>((resolve, reject) => {
      const sampleRate = ctx.sampleRate || 48000;
      const params = new URLSearchParams({ sample_rate: String(sampleRate) });
      if (agentId) params.set("agent_id", agentId);
      const ws = new WebSocket(`${WS_BASE}/ws/voice/stt?${params.toString()}`);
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
    vlog("deepgram: streaming ready", { sampleRate: ctx.sampleRate, paused: this.paused });
  }

  pauseStreaming(): void {
    if (this.paused || this.stopped) return;
    this.paused = true;
    this.clearFlushTimer();
    this.accLen = 0;
    this.finals = [];
    this.interim = "";
    this.startKeepAlive();
  }

  resumeStreaming(): void {
    if (!this.paused || this.stopped) return;
    this.paused = false;
    this.clearFlushTimer();
    this.stopKeepAlive();
    this.finals = [];
    this.interim = "";
    this.accLen = 0;
  }

  stop(): void {
    if (this.stopped) return;
    this.stopped = true;
    this.clearFlushTimer();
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
    for (let i = 0; i < frames.length; i++) {
      const s = Math.max(-1, Math.min(1, frames[i]));
      this.acc[this.accLen++] = s < 0 ? s * 0x8000 : s * 0x7fff;
      if (this.accLen === this.chunkSamples) {
        this.ws.send(this.acc.slice(0).buffer);
        this.accLen = 0;
      }
    }
  }

  private clearFlushTimer(): void {
    if (this.flushTimer) {
      window.clearTimeout(this.flushTimer);
      this.flushTimer = 0;
    }
  }

  private scheduleFlushTimer(): void {
    this.clearFlushTimer();
    this.flushTimer = window.setTimeout(() => {
      this.flushTimer = 0;
      if (!this.paused && !this.stopped && this.finals.length) {
        vlog("deepgram: 1400ms client flush timer triggered");
        this.emitUtterance();
      }
    }, UTTERANCE_FLUSH_MS);
  }

  private emitUtterance(): void {
    this.clearFlushTimer();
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
        if (this.finals.length > 0 && this.flushTimer) {
          this.scheduleFlushTimer();
        }
        break;
      case "final":
        if (msg.text) this.finals.push(msg.text);
        this.interim = "";
        this.opts.onInterim?.(this.finals.join(" ").trim());
        if (msg.speech_final && this.finals.length) {
          this.emitUtterance();
        } else if (this.finals.length) {
          this.scheduleFlushTimer();
        }
        break;
      case "utterance_end":
        this.clearFlushTimer();
        if (this.finals.length) this.emitUtterance();
        break;
      default:
        break;
    }
  }
}
