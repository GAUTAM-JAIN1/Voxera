/**
 * Shared helpers for the Voxera live voice loop (HeroDemoStage + AgentLiveSessionModal).
 *
 * Debug logs: on by default. Turn off with  localStorage.setItem("voxera_voice_debug", "0")
 * (or window.__VOXERA_VOICE_DEBUG__ = false) and reload. All logs are prefixed [VoxeraVoice].
 */

const DEBUG_KEY = "voxera_voice_debug";

export function voiceDebugEnabled(): boolean {
  if (typeof window === "undefined") return false;
  try {
    const w = window as unknown as { __VOXERA_VOICE_DEBUG__?: boolean };
    if (typeof w.__VOXERA_VOICE_DEBUG__ === "boolean") return w.__VOXERA_VOICE_DEBUG__;
    return window.localStorage.getItem(DEBUG_KEY) !== "0";
  } catch {
    return true;
  }
}

export function vlog(...args: unknown[]): void {
  if (voiceDebugEnabled()) console.log("[VoxeraVoice]", ...args);
}

export function vwarn(...args: unknown[]): void {
  if (voiceDebugEnabled()) console.warn("[VoxeraVoice]", ...args);
}

/** First MediaRecorder container/codec this browser really supports (Chrome/Firefox: webm, Safari: mp4). */
export function pickRecorderMime(): string | undefined {
  if (typeof MediaRecorder === "undefined") return undefined;
  const candidates = ["audio/webm;codecs=opus", "audio/webm", "audio/mp4", "audio/ogg;codecs=opus"];
  for (const c of candidates) {
    try {
      if (MediaRecorder.isTypeSupported(c)) return c;
    } catch {
      /* try next */
    }
  }
  return undefined;
}

/**
 * Analyser that is permanently pulled by a muted gain -> destination, so it keeps processing in every
 * browser, while the mic signal is never audible (no feedback).
 */
export function createAnalyserWithSink(ctx: AudioContext): AnalyserNode {
  const analyser = ctx.createAnalyser();
  analyser.fftSize = 1024;
  analyser.smoothingTimeConstant = 0.8;
  const sink = ctx.createGain();
  sink.gain.value = 0;
  analyser.connect(sink);
  sink.connect(ctx.destination);
  return analyser;
}

const makeF32 = (n: number) => new Float32Array(n);
type F32 = ReturnType<typeof makeF32>;
const rmsBufs = new WeakMap<AnalyserNode, F32>();

/** RMS (0..1) from float samples: no per-frame allocation, no 1/128 quantisation. */
export function readRms(analyser: AnalyserNode): number {
  let buf = rmsBufs.get(analyser);
  if (!buf || buf.length !== analyser.fftSize) {
    buf = makeF32(analyser.fftSize);
    rmsBufs.set(analyser, buf);
  }
  analyser.getFloatTimeDomainData(buf);
  let sum = 0;
  for (let i = 0; i < buf.length; i++) sum += buf[i] * buf[i];
  return Math.sqrt(sum / buf.length);
}

/** Structured diagnostics: always console.warn, independent of the debug flag. */
export function turnWarn(stage: string, reason: string, detail: Record<string, unknown> = {}): void {
  console.warn(`[VoxeraVoice] ${stage}:${reason}`, detail);
}
export const errMsg = (e: unknown): string => (e instanceof Error ? e.message : String(e));
export const isTimeoutError = (e: unknown): boolean => /timed out/i.test(errMsg(e));

/** Rolling percentile over the last N samples. A low percentile ignores brief speech bursts. */
export class RollingFloor {
  private buf: number[] = [];
  private cache: number | null = null;
  private readonly size: number;
  private readonly pct: number;
  constructor(size: number, pct: number) {
    this.size = size;
    this.pct = pct;
  }
  push(v: number): void {
    this.buf.push(v);
    if (this.buf.length > this.size) this.buf.shift();
    this.cache = null;
  }
  clear(): void {
    this.buf = [];
    this.cache = null;
  }
  value(fallback: number, minSamples = 8): number {
    if (this.buf.length < minSamples) return fallback;
    if (this.cache === null) {
      const s = [...this.buf].sort((a, b) => a - b);
      this.cache = s[Math.min(s.length - 1, Math.floor(s.length * this.pct))];
    }
    return this.cache;
  }
}

export const VAD = {
  SPEECH_ON_MIN: 0.02,
  SPEECH_OFF_MIN: 0.012,
  /** thresholds = max(abs_min, rollingFloor * mult) */
  ON_MULT: 2.4,
  OFF_MULT: 1.6,
  FLOOR_MAX: 0.08,
  /** ~4s of frames at 30fps; 25th percentile = robust "quiet" level */
  FLOOR_WINDOW_FRAMES: 120,
  FLOOR_PERCENTILE: 0.25,
  /** After a recorder starts: learn only (also hides the TTS echo tail). */
  WARMUP_MS: 250,
  MIN_SPEECH_MS: 200,
  SILENCE_MS: 650,
  /** 2nd exit: level stayed below `on` this long, regardless of `off` (noise can't trap us). */
  RELAXED_SILENCE_MS: 1500,
  IDLE_RECYCLE_MS: 8000,
  MAX_UTTERANCE_MS: 15000,
  MIN_BLOB_BYTES: 900,
} as const;

export type VadAction = "none" | "stop" | "recycle";

/** VAD with a rolling ambient floor that is learned in ALL pre-speech frames and between cycles. */
export class VadTracker {
  hasSpoken = false;
  peak = 0;
  speechMs = 0;
  startedAt = 0;
  private ring = new RollingFloor(VAD.FLOOR_WINDOW_FRAMES, VAD.FLOOR_PERCENTILE);
  private lockedFloor: number | null = null; // frozen at speech start so speech can't raise thresholds
  private smooth = 0;
  private silenceStart: number | null = null;
  private quietStart: number | null = null;
  private lastTs = 0;

  get floor(): number {
    if (this.lockedFloor !== null) return this.lockedFloor;
    return Math.min(VAD.FLOOR_MAX, Math.max(0.003, this.ring.value(0.012)));
  }
  get onThreshold(): number {
    return Math.max(VAD.SPEECH_ON_MIN, this.floor * VAD.ON_MULT);
  }
  get offThreshold(): number {
    return Math.max(VAD.SPEECH_OFF_MIN, this.floor * VAD.OFF_MULT);
  }

  /** Calibrate from a short ambient sample (call once at call start). */
  seed(samples: number[]): void {
    this.ring.clear();
    samples.forEach((s) => this.ring.push(s));
  }
  /** Keep the floor fresh between cycles / during STT+LLM (mic open, agent silent). */
  observe(rms: number): void {
    this.ring.push(rms);
  }

  reset(now: number): void {
    this.hasSpoken = false;
    this.peak = 0;
    this.speechMs = 0;
    this.silenceStart = null;
    this.quietStart = null;
    this.lockedFloor = null;
    this.startedAt = now;
    this.lastTs = now;
    this.smooth = this.floor;
  }

  update(rms: number, now: number, ptt = false): VadAction {
    const dt = Math.min(100, Math.max(0, now - this.lastTs));
    this.lastTs = now;
    this.smooth += (rms - this.smooth) * 0.45;
    const level = this.smooth;
    if (rms > this.peak) this.peak = rms;

    if (ptt) {
      this.hasSpoken = true;
      this.silenceStart = null;
      this.quietStart = null;
      return "none";
    }
    if (now - this.startedAt < VAD.WARMUP_MS) {
      this.ring.push(rms);
      return "none";
    }

    const on = this.onThreshold;

    if (!this.hasSpoken) {
      this.ring.push(rms); // learn EVERY pre-speech frame, even ones above `on` (old code never did)
      if (level > on) {
        this.speechMs += dt;
        if (this.speechMs >= VAD.MIN_SPEECH_MS) {
          this.lockedFloor = this.floor;
          this.hasSpoken = true;
        }
      } else {
        this.speechMs = Math.max(0, this.speechMs - dt);
      }
      if (!this.hasSpoken && now - this.startedAt > VAD.IDLE_RECYCLE_MS) return "recycle";
      return "none";
    }

    const off = this.offThreshold;
    if (level > on) {
      this.silenceStart = null;
      this.quietStart = null;
    } else {
      if (this.quietStart === null) this.quietStart = now;
      if (level <= off) {
        if (this.silenceStart === null) this.silenceStart = now;
      } else {
        this.silenceStart = null;
      }
      if (this.silenceStart !== null && now - this.silenceStart >= VAD.SILENCE_MS) return "stop";
      if (now - this.quietStart >= VAD.RELAXED_SILENCE_MS) return "stop";
    }
    if (now - this.startedAt > VAD.MAX_UTTERANCE_MS) return "stop";
    return "none";
  }
}

/** Barge-in: the user must be clearly louder than whatever the mic hears of the agent + room. */
export class BargeInDetector {
  private echo = new RollingFloor(45, 0.5); // ~1.5s median of mic RMS while the agent talks
  private startedAt = 0;
  private lastTs = 0;
  private loudMs = 0;

  begin(now: number): void {
    this.echo.clear();
    this.startedAt = now;
    this.lastTs = now;
    this.loudMs = 0;
  }
  update(rms: number, now: number): boolean {
    const dt = Math.min(100, Math.max(0, now - this.lastTs));
    this.lastTs = now;
    const base = this.echo.value(0.02);
    this.echo.push(rms);
    if (now - this.startedAt < 600) return false; // grace: learn echo + fan only
    const trigger = Math.max(0.05, base * 3);
    this.loudMs = rms > trigger ? this.loudMs + dt : Math.max(0, this.loudMs - dt * 1.5);
    return this.loudMs >= 260;
  }
}

/** Resolves the list of available speech synthesis voices, waiting for voiceschanged if needed. */
export function getVoicesAsync(): Promise<SpeechSynthesisVoice[]> {
  if (typeof window === "undefined" || !("speechSynthesis" in window)) return Promise.resolve([]);
  const synth = window.speechSynthesis;
  const current = synth.getVoices();
  if (current && current.length > 0) return Promise.resolve(current);

  return new Promise((resolve) => {
    let settled = false;
    const timer = window.setTimeout(() => {
      if (!settled) {
        settled = true;
        resolve(synth.getVoices() || []);
      }
    }, 450);

    const onVoicesChanged = () => {
      if (!settled) {
        settled = true;
        window.clearTimeout(timer);
        synth.removeEventListener("voiceschanged", onVoicesChanged);
        resolve(synth.getVoices() || []);
      }
    };
    synth.addEventListener("voiceschanged", onVoicesChanged);
  });
}

/** Indian-accent browser fallback (only used if cloud TTS fails). Resolves false if unusable. */
export function pickIndianVoice(voicesList?: SpeechSynthesisVoice[]): SpeechSynthesisVoice | null {
  if (typeof window === "undefined" || !("speechSynthesis" in window)) return null;
  const voices = voicesList && voicesList.length > 0 ? voicesList : window.speechSynthesis.getVoices();
  if (!voices || voices.length === 0) return null;

  // 1. Look for hi-IN voices
  const hi = voices.filter((v) => /^hi[-_]IN/i.test(v.lang));
  for (const p of ["Swara", "Neerja", "Heera", "Kalpana", "Lekha", "Google", "Hemant", "Ravi"]) {
    const m = hi.find((v) => v.name.includes(p));
    if (m) return m;
  }
  if (hi[0]) return hi[0];

  // 2. Look for en-IN voices (English - India)
  const enIn = voices.filter((v) => /^en[-_]IN/i.test(v.lang));
  for (const p of ["Neerja", "Prabhat", "Heera", "Ravi", "Google", "India"]) {
    const m = enIn.find((v) => v.name.includes(p));
    if (m) return m;
  }
  if (enIn[0]) return enIn[0];

  // 3. Fallback: on Windows without Hindi language pack, pick any default voice gracefully
  return voices.find((v) => v.default) || voices[0] || null;
}

export async function speakWithBrowserIndianVoice(text: string, rate = 1.05): Promise<boolean> {
  if (typeof window === "undefined" || !("speechSynthesis" in window)) return false;
  const synth = window.speechSynthesis;
  const voices = await getVoicesAsync();
  const voice = pickIndianVoice(voices);

  return new Promise((resolve) => {
    let guard = 0;
    const done = (ok: boolean) => {
      window.clearTimeout(guard);
      resolve(ok);
    };
    const u = new SpeechSynthesisUtterance(text);
    if (voice) {
      u.voice = voice;
      u.lang = voice.lang;
    } else {
      u.lang = "hi-IN";
    }
    u.rate = rate;
    u.onend = () => done(true);
    u.onerror = () => done(false);
    guard = window.setTimeout(() => {
      try { synth.cancel(); } catch {}
      done(false);
    }, 12000);
    try {
      synth.cancel();
      synth.speak(u);
    } catch {
      done(false);
    }
  });
}
