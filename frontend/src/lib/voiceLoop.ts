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

/** RMS (0..1) of the analyser's current time-domain window. */
export function readRms(analyser: AnalyserNode): number {
  const buf = new Uint8Array(analyser.fftSize);
  analyser.getByteTimeDomainData(buf);
  let sum = 0;
  for (let i = 0; i < buf.length; i++) {
    const v = (buf[i] - 128) / 128;
    sum += v * v;
  }
  return Math.sqrt(sum / buf.length);
}

export const VAD = {
  /** Absolute floors for the adaptive thresholds. */
  SPEECH_ON_MIN: 0.018,
  SPEECH_OFF_MIN: 0.011,
  /** Thresholds = max(floor_min, noiseFloor * mult). */
  ON_MULT: 3.2,
  OFF_MULT: 2.0,
  /** Voiced time required before a recording counts as speech (rejects clicks / coughs). */
  MIN_SPEECH_MS: 180,
  /** Pause that ends an utterance. */
  SILENCE_MS: 800,
  /** If nobody speaks for this long, recycle the recorder so pre-speech silence never piles up. */
  IDLE_RECYCLE_MS: 8000,
  /** Hard cap for one utterance. */
  MAX_UTTERANCE_MS: 20000,
  /** Smallest blob worth sending to STT (a short "haan" is ~2-4 KB of opus). */
  MIN_BLOB_BYTES: 900,
} as const;

export type VadAction = "none" | "stop" | "recycle";

/** Adaptive-noise-floor voice activity tracker. Call reset() when a new recorder starts. */
export class VadTracker {
  floor = 0.008;
  hasSpoken = false;
  peak = 0;
  speechMs = 0;
  startedAt = 0;
  private silenceStart: number | null = null;
  private lastTs = 0;

  get onThreshold(): number {
    return Math.max(VAD.SPEECH_ON_MIN, this.floor * VAD.ON_MULT);
  }

  get offThreshold(): number {
    return Math.max(VAD.SPEECH_OFF_MIN, this.floor * VAD.OFF_MULT);
  }

  reset(now: number): void {
    this.hasSpoken = false;
    this.peak = 0;
    this.speechMs = 0;
    this.silenceStart = null;
    this.startedAt = now;
    this.lastTs = now;
  }

  update(rms: number, now: number, ptt = false): VadAction {
    const dt = Math.min(100, Math.max(0, now - this.lastTs));
    this.lastTs = now;
    if (rms > this.peak) this.peak = rms;

    // Push-to-talk: the key decides, never the silence timer.
    if (ptt) {
      this.hasSpoken = true;
      this.silenceStart = null;
      return "none";
    }

    const on = this.onThreshold;
    const off = this.offThreshold;

    if (rms > on) {
      this.speechMs += dt;
      this.silenceStart = null;
      if (this.speechMs >= VAD.MIN_SPEECH_MS) this.hasSpoken = true;
    } else {
      if (!this.hasSpoken) {
        // Track the room's noise floor while nobody is talking.
        this.floor = Math.min(0.03, Math.max(0.002, this.floor + (rms - this.floor) * 0.05));
        this.speechMs = Math.max(0, this.speechMs - dt);
      } else if (rms > off) {
        this.silenceStart = null;
      } else if (this.silenceStart === null) {
        this.silenceStart = now;
      } else if (now - this.silenceStart >= VAD.SILENCE_MS) {
        return "stop";
      }
    }

    if (this.hasSpoken && now - this.startedAt > VAD.MAX_UTTERANCE_MS) return "stop";
    if (!this.hasSpoken && now - this.startedAt > VAD.IDLE_RECYCLE_MS) return "recycle";
    return "none";
  }
}
