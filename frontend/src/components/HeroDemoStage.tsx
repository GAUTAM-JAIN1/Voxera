"use client";

import React, { memo, useCallback, useEffect, useRef, useState } from "react";
import { Mic, MicOff, Play, Send, Square } from "lucide-react";
import { AcousticSphere3D, type SphereState } from "@/components/AcousticSphere3D";
import { useVoxeraStore } from "@/store/useVoxeraStore";
import { RadialAudioTicks } from "@/components/RadialAudioTicks";
import { sendVoiceTurn, transcribeAudio, synthesizeSpeech } from "@/lib/api";
import {
  VAD,
  VadTracker,
  createAnalyserWithSink,
  pickRecorderMime,
  readRms,
  vlog,
  vwarn,
} from "@/lib/voiceLoop";

/* ═════════════════════════════════════════════════════════════
   Helpers
   ═════════════════════════════════════════════════════════════ */
const DISPLAY: React.CSSProperties = { fontFamily: "var(--font-display, var(--font-sans))" };
const MONO: React.CSSProperties = {
  fontFamily: "var(--font-mono), 'JetBrains Mono', ui-monospace, monospace",
};

const clamp = (v: number, lo: number, hi: number) => (v < lo ? lo : v > hi ? hi : v);
const sleep = (ms: number) => new Promise<void>((resolve) => window.setTimeout(resolve, ms));

/* ═════════════════════════════════════════════════════════════
   Demo script (Indian SMB · Hinglish)
   ═════════════════════════════════════════════════════════════ */
interface SampleTurn {
  who: "agent" | "user";
  text: string;
  latency?: number;
}

const SAMPLE_TURNS: SampleTurn[] = [
  {
    who: "agent",
    text: "Namaste, Verma Bike Service Center! Main Aanya bol rahi hu. Bataiye, kya service karwani hai?",
    latency: 214,
  },
  {
    who: "user",
    text: "Haan, meri Splendor ki full service karwani hai, kal tak ho jayegi kya?",
  },
  {
    who: "agent",
    text: "Ji bilkul. Full service Rs 1,200 hai, aur kal shaam 5 baje tak ready ho jayegi. Booking kar dun?",
    latency: 238,
  },
  {
    who: "user",
    text: "Thoda discount mil jayega? Main regular hu.",
  },
  {
    who: "agent",
    text: "Sir, hamare rates fixed hain, discount nahi de sakti. Lekin free pickup aur drop is booking mein included hai.",
    latency: 226,
  },
  {
    who: "user",
    text: "Theek hai. Mera naam Rohan hai, isi number par confirm kar dijiye.",
  },
  {
    who: "agent",
    text: "Dhanyavaad Rohan ji! Splendor ki full service, kal shaam 5 baje. Confirmation SMS aapko mil jayega.",
    latency: 231,
  },
];

const DEMO_VOICE_AGENT = "hi-IN-SwaraNeural";    // Warm, natural bilingual Indian female (Aanya)
const DEMO_VOICE_USER = "hi-IN-MadhurNeural";    // Natural bilingual Indian male (Customer Rohan)
const DEMO_RATE_AGENT = "+12%";                  // Crisp natural phone conversation tempo
const DEMO_RATE_USER = "+10%";                   // Natural phone conversation tempo

const TALK_GREETING = {
  text: "Namaste, Verma Bike Service Center! Main Aanya. Boliye, kya madad karu?",
};

/* ═════════════════════════════════════════════════════════════
   Amplitude bus: one producer (rAF loop), many consumers
   (orb + waveform strip) with zero parent re-renders.
   ═════════════════════════════════════════════════════════════ */
interface AmpBus {
  subs: Set<(n: number) => void>;
}

const SphereStage = memo(function SphereStage({ state, size, bus }: { state: SphereState; size: number; bus: AmpBus }) {
  const [amp, setAmp] = useState(0);
  useEffect(() => {
    let last = -1;
    const fn = (n: number) => {
      if (Math.abs(n - last) > 0.004 || (n === 0 && last !== 0)) {
        last = n;
        setAmp(n);
      }
    };
    bus.subs.add(fn);
    return () => {
      bus.subs.delete(fn);
    };
  }, [bus]);
  return <AcousticSphere3D state={state} amplitude={amp} size={size} interactiveTilt />;
});

/* ═════════════════════════════════════════════════════════════
   Types
   ═════════════════════════════════════════════════════════════ */
type ActiveMode = "none" | "sample" | "talk";
type MicStatus = "off" | "live" | "denied";
type DriverKind = "idle" | "synth" | "mic";

interface Caption {
  id: number;
  who: "agent" | "user";
  text: string;
  latency?: number;
}

/* ═════════════════════════════════════════════════════════════
   Component
   ═════════════════════════════════════════════════════════════ */
export const HeroDemoStage: React.FC = () => {
  const dev = useVoxeraStore((s) => s.mode === "developer");
  const demoAgent = useVoxeraStore((s) => s.demoAgent);
  const theme = useVoxeraStore((s) => s.theme);
  const isLight = theme === "light";

  const [activeMode, setActiveMode] = useState<ActiveMode>("none");
  const [sphereState, setSphereState] = useState<SphereState>("idle");
  const [captions, setCaptions] = useState<Caption[]>([]);
  const [interim, setInterim] = useState("");
  const [muted, setMuted] = useState(false);
  const [ptt, setPtt] = useState(false);
  const [micStatus, setMicStatus] = useState<MicStatus>("off");
  const [typed, setTyped] = useState("");
  const [sphereSize, setSphereSize] = useState(245);
  const [showTranscriptLog, setShowTranscriptLog] = useState(false);
  const [telemetryCtxTurns, setTelemetryCtxTurns] = useState<number | null>(null);
  const [liveProvider, setLiveProvider] = useState("groq");
  const [liveTtft, setLiveTtft] = useState(140);
  const [liveSttMs, setLiveSttMs] = useState(128);
  const [liveTtsMs, setLiveTtsMs] = useState(185);

  const sessionIdRef = useRef<string>("");

  useEffect(() => {
    sessionIdRef.current = typeof crypto !== "undefined" && crypto.randomUUID ? crypto.randomUUID() : `sess-${Date.now()}`;
  }, []);

  useEffect(() => {
    const update = () => {
      const w = window.innerWidth;
      if (w < 640) {
        setSphereSize(175);
      } else if (w < 1024) {
        setSphereSize(225);
      } else if (w < 1280) {
        setSphereSize(210);
      } else {
        setSphereSize(240);
      }
    };
    update();
    window.addEventListener("resize", update, { passive: true });
    return () => window.removeEventListener("resize", update);
  }, []);

  const runIdRef = useRef(0);
  const idRef = useRef(0);
  const activeModeRef = useRef<ActiveMode>("none");
  const micStatusRef = useRef<MicStatus>("off");
  const micOpenRef = useRef(true);
  const pttRef = useRef(false);
  const agentSpeakingRef = useRef(false);
  const isProcessingTurnRef = useRef(false);
  const hasSpokenRef = useRef(false);
  const silenceStartRef = useRef<number | null>(null);
  const vadRef = useRef<VadTracker>(new VadTracker());

  useEffect(() => {
    vlog("state ->", sphereState);
  }, [sphereState]);

  const pulseRef = useRef(0);
  const driverRef = useRef<{ kind: DriverKind; scale: number }>({ kind: "idle", scale: 0 });
  const busRef = useRef<AmpBus>({ subs: new Set() });

  const audioCtxRef = useRef<AudioContext | null>(null);
  const streamRef = useRef<MediaStream | null>(null);
  const sourceRef = useRef<MediaStreamAudioSourceNode | null>(null);
  const analyserRef = useRef<AnalyserNode | null>(null);
  const mediaRecorderRef = useRef<MediaRecorder | null>(null);
  const recordedChunksRef = useRef<Blob[]>([]);
  const currentAudioSourceRef = useRef<AudioBufferSourceNode | null>(null);
  const currentAudioElRef = useRef<HTMLAudioElement | null>(null);
  const sampleAudioCacheRef = useRef<Map<string, AudioBuffer>>(new Map());
  const prefetchPromisesRef = useRef<Map<string, Promise<AudioBuffer | null>>>(new Map());
  const scrollRef = useRef<HTMLDivElement | null>(null);

  const addCaption = useCallback((c: Omit<Caption, "id">) => {
    idRef.current += 1;
    const id = idRef.current;
    setCaptions((prev) => [...prev.slice(-30), { ...c, id }]);
  }, []);

  const idleListenDriver = useCallback(
    (): { kind: DriverKind; scale: number } =>
      micStatusRef.current === "live" ? { kind: "mic", scale: 1 } : { kind: "idle", scale: 0 },
    []
  );

  /* ── Audio context + cue ── */
  const ensureAudioCtx = useCallback((): AudioContext | null => {
    if (audioCtxRef.current) return audioCtxRef.current;
    const w = window as unknown as { AudioContext?: typeof AudioContext; webkitAudioContext?: typeof AudioContext };
    const Ctor = w.AudioContext ?? w.webkitAudioContext;
    if (!Ctor) return null;
    try {
      audioCtxRef.current = new Ctor();
    } catch {
      return null;
    }
    return audioCtxRef.current;
  }, []);

  const playCue = useCallback(
    (kind: "start" | "end") => {
      const ctx = ensureAudioCtx();
      if (!ctx) return;
      void ctx.resume().catch(() => {});
      const now = ctx.currentTime;
      const notes = kind === "start" ? [659.25, 987.77] : [987.77, 659.25];
      notes.forEach((freq, i) => {
        const t0 = now + i * 0.11;
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = "sine";
        osc.frequency.value = freq;
        gain.gain.setValueAtTime(0.0001, t0);
        gain.gain.exponentialRampToValueAtTime(0.06, t0 + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.0001, t0 + 0.32);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(t0);
        osc.stop(t0 + 0.35);
      });
    },
    [ensureAudioCtx]
  );

  /* ── Prefetch and cache audio buffers for snappy zero-latency playback ── */
  const getOrFetchAudioBuffer = useCallback(
    async (text: string, voiceId?: string, rate?: string): Promise<AudioBuffer | null> => {
      const ctx = ensureAudioCtx();
      if (!ctx) return null;
      const key = `${voiceId || "default"}:${rate || "+0%"}:${text}`;
      if (sampleAudioCacheRef.current.has(key)) {
        return sampleAudioCacheRef.current.get(key)!;
      }
      if (prefetchPromisesRef.current.has(key)) {
        return prefetchPromisesRef.current.get(key)!;
      }

      const p = (async () => {
        try {
          const t0 = performance.now();
          const { audioBlob, latencyMs } = await synthesizeSpeech(text, voiceId, rate);
          setLiveTtsMs(latencyMs || Math.round(performance.now() - t0));
          const arrayBuf = await audioBlob.arrayBuffer();
          const audioBuffer = await ctx.decodeAudioData(arrayBuf);
          if (sampleAudioCacheRef.current.size > 50) sampleAudioCacheRef.current.clear();
          sampleAudioCacheRef.current.set(key, audioBuffer);
          vlog("demo tts buffer cached", { key: key.slice(0, 30), ms: Math.round(performance.now() - t0) });
          return audioBuffer;
        } catch (err) {
          vwarn("getOrFetchAudioBuffer error:", err);
          return null;
        } finally {
          prefetchPromisesRef.current.delete(key);
        }
      })();

      prefetchPromisesRef.current.set(key, p as Promise<AudioBuffer | null>);
      return p;
    },
    [ensureAudioCtx]
  );

  const prefetchSampleAudio = useCallback(() => {
    SAMPLE_TURNS.forEach((turn, idx) => {
      const voice = turn.who === "agent" ? DEMO_VOICE_AGENT : DEMO_VOICE_USER;
      const rate = turn.who === "agent" ? DEMO_RATE_AGENT : DEMO_RATE_USER;
      void getOrFetchAudioBuffer(turn.text, voice, rate).catch((err) => {
        vwarn(`prefetch turn ${idx} failed:`, err);
      });
    });
  }, [getOrFetchAudioBuffer]);

  /* ── Speak any turn (agent or customer) with real audio streamed into Web Audio Analyser ── */
  const speakTurn = useCallback(
    async (text: string, who: "agent" | "user", voiceId?: string, rate?: string): Promise<void> => {
      const ctx = ensureAudioCtx();
      if (!ctx) {
        vwarn("tts: no AudioContext available");
        return;
      }
      try {
        if (ctx.state !== "running") {
          await ctx.resume();
          vlog("audioCtx resumed ->", ctx.state);
        }

        const effVoice = voiceId || (who === "agent" ? DEMO_VOICE_AGENT : DEMO_VOICE_USER);
        const effRate = rate || (who === "agent" ? DEMO_RATE_AGENT : DEMO_RATE_USER);
        const key = `${effVoice}:${effRate}:${text}`;

        let audioBuffer = sampleAudioCacheRef.current.get(key);
        if (!audioBuffer) {
          const fetched = await getOrFetchAudioBuffer(text, effVoice, effRate);
          if (fetched) audioBuffer = fetched;
        }
        if (!audioBuffer) throw new Error("Audio buffer unavailable");

        const buffer = audioBuffer;
        const analyser = analyserRef.current ?? createAnalyserWithSink(ctx);
        analyserRef.current = analyser;

        await new Promise<void>((resolve) => {
          const sourceNode = ctx.createBufferSource();
          let settled = false;
          let guard = 0;

          const finish = (why: string) => {
            if (settled) return;
            settled = true;
            window.clearTimeout(guard);
            agentSpeakingRef.current = false;
            if (currentAudioSourceRef.current === sourceNode) currentAudioSourceRef.current = null;
            try {
              sourceNode.disconnect();
            } catch {}
            if (streamRef.current && sourceRef.current) {
              try {
                sourceRef.current.connect(analyser);
              } catch {}
            }
            vlog("turn playback end:", { who, why });
            resolve();
          };

          try {
            sourceNode.buffer = buffer;
            currentAudioSourceRef.current = sourceNode;
            try {
              sourceRef.current?.disconnect();
            } catch {}
            sourceNode.connect(analyser);
            sourceNode.connect(ctx.destination);
            agentSpeakingRef.current = true;
            setSphereState(who === "agent" ? "speaking" : "listening");
            driverRef.current = { kind: "mic", scale: 1 };
            sourceNode.onended = () => finish("ended");
            guard = window.setTimeout(() => finish("safety-timeout"), buffer.duration * 1000 + 2000);
            sourceNode.start(0);
          } catch (e) {
            console.error("[VoxeraVoice] playback setup failed", e);
            finish("setup-error");
          }
        });
      } catch (err) {
        console.warn("[VoxeraVoice] TTS failed, using timed fallback:", err);
        const words = text.split(/\s+/).length;
        agentSpeakingRef.current = true;
        setSphereState(who === "agent" ? "speaking" : "listening");
        driverRef.current = { kind: "synth", scale: 1 };
        await sleep(Math.max(1000, words * 240));
        agentSpeakingRef.current = false;
      }
    },
    [ensureAudioCtx, getOrFetchAudioBuffer]
  );

  /* ── Speak with Aanya (for live calls / greetings) ── */
  const speakWithElevenLabs = useCallback(
    (text: string, voiceId?: string): Promise<void> => {
      return speakTurn(text, "agent", voiceId, DEMO_RATE_AGENT);
    },
    [speakTurn]
  );

  /* ── Teardown ── */
  const stopAll = useCallback(() => {
    runIdRef.current += 1;
    isProcessingTurnRef.current = false;
    hasSpokenRef.current = false;
    silenceStartRef.current = null;

    if (mediaRecorderRef.current && mediaRecorderRef.current.state !== "inactive") {
      try {
        mediaRecorderRef.current.stop();
      } catch {}
    }
    mediaRecorderRef.current = null;
    recordedChunksRef.current = [];

    if (currentAudioSourceRef.current) {
      try {
        currentAudioSourceRef.current.stop();
        currentAudioSourceRef.current.disconnect();
      } catch {}
      currentAudioSourceRef.current = null;
    }
    if (currentAudioElRef.current) {
      try {
        currentAudioElRef.current.pause();
      } catch {}
      currentAudioElRef.current = null;
    }

    streamRef.current?.getTracks().forEach((t) => t.stop());
    streamRef.current = null;
    try {
      sourceRef.current?.disconnect();
    } catch {}
    sourceRef.current = null;
    analyserRef.current = null;

    driverRef.current = { kind: "idle", scale: 0 };
    agentSpeakingRef.current = false;
    pttRef.current = false;
    micStatusRef.current = "off";
    activeModeRef.current = "none";
    setActiveMode("none");
    setSphereState("idle");
    setMicStatus("off");
    setInterim("");
    setPtt(false);
    setMuted(false);
  }, []);

  /* ── Sample conversation (Dual-Voice: Both Aanya and Customer Speak with 0ms prefetch) ── */
  const playSample = useCallback(async () => {
    stopAll();
    const runId = ++runIdRef.current;
    activeModeRef.current = "sample";
    setActiveMode("sample");
    setCaptions([]);
    setInterim("");
    playCue("start");
    // Ensure all turns are prefetching in parallel
    prefetchSampleAudio();
    await sleep(220);

    for (const turn of SAMPLE_TURNS) {
      if (runIdRef.current !== runId) return;
      addCaption({ who: turn.who, text: turn.text, latency: turn.latency });

      // Both Customer and Agent speak with distinct voices through Web Audio analyser!
      await speakTurn(turn.text, turn.who);

      if (runIdRef.current !== runId) return;
      driverRef.current = { kind: "idle", scale: 0 };
      setSphereState("idle");
      // Snappy natural conversational pause between turns
      await sleep(240);
    }

    if (runIdRef.current !== runId) return;
    playCue("end");
    activeModeRef.current = "none";
    setActiveMode("none");
    setSphereState("idle");
  }, [addCaption, playCue, prefetchSampleAudio, speakTurn, stopAll]);

  // Idle pre-warm: prefetch demo conversation turns so initial play is instantaneous
  useEffect(() => {
    const timer = window.setTimeout(() => {
      prefetchSampleAudio();
    }, 1200);
    return () => window.clearTimeout(timer);
  }, [prefetchSampleAudio]);

  /* ── Talk mode: Continuous recording cycle with RMS VAD Silence Detection ── */
  const startRecordingCycle = useCallback(() => {
    if (activeModeRef.current !== "talk") return;
    if (isProcessingTurnRef.current || agentSpeakingRef.current) {
      vlog("cycle skipped (busy)", { processing: isProcessingTurnRef.current, speaking: agentSpeakingRef.current });
      return;
    }
    const stream = streamRef.current;
    if (!stream || micStatusRef.current !== "live") {
      vwarn("cycle skipped: no live mic stream");
      return;
    }
    const track = stream.getAudioTracks()[0];
    if (!track || track.readyState !== "live") {
      vwarn("cycle skipped: mic track ended");
      micStatusRef.current = "denied";
      setMicStatus("denied");
      setInterim("Mic disconnected — type your message below.");
      return;
    }

    /** One full conversational turn: STT -> LLM -> TTS. ALWAYS releases the echo lock and re-arms the mic. */
    const runTurn = async (audioBlob: Blob) => {
      const runId = runIdRef.current;
      const turnT0 = performance.now();
      isProcessingTurnRef.current = true;
      setSphereState("thinking");
      driverRef.current = { kind: "idle", scale: 0 };
      setInterim("Transcribing speech…");
      try {
        // 1. STT
        const sttT0 = performance.now();
        const sttRes = await transcribeAudio(audioBlob);
        if (runIdRef.current !== runId) return;
        const sttMs = Math.round(sttRes.stt_latency_ms || performance.now() - sttT0);
        setLiveSttMs(sttMs);
        const userText = (sttRes.transcript || "").trim();
        vlog("STT", { transcript: userText, confidence: sttRes.confidence, ms: sttMs });
        setInterim("");
        if (userText.length < 2) {
          vlog("empty transcript -> back to listening");
          return;
        }
        addCaption({ who: "user", text: userText });

        // 2. LLM
        const llmT0 = performance.now();
        const agentId = demoAgent?.id || "58fef3d9-aed5-4eeb-a36f-654a5da5b6f2";
        const turnRes = await sendVoiceTurn({
          agent_id: agentId,
          session_id: sessionIdRef.current,
          user_message: userText,
        });
        if (runIdRef.current !== runId) return;
        const llmMs = Math.round(turnRes.latency_ms || performance.now() - llmT0);
        setLiveTtft(llmMs);
        if (turnRes.provider) setLiveProvider(turnRes.provider);
        if (turnRes.context_turns !== undefined) setTelemetryCtxTurns(turnRes.context_turns);
        const reply = (turnRes.reply || turnRes.agent_reply || "").trim();
        vlog("LLM", { reply, provider: turnRes.provider, model: turnRes.model, ms: llmMs });
        if (!reply) throw new Error("Agent returned an empty reply");
        addCaption({ who: "agent", text: reply, latency: llmMs });

        // 3. TTS + playback (single synth; latency is recorded inside speakWithElevenLabs)
        await speakWithElevenLabs(reply);
        vlog("turn complete", { totalMs: Math.round(performance.now() - turnT0) });
      } catch (err) {
        console.error("[VoxeraVoice] turn failed:", err);
        const msg = err instanceof Error ? err.message : "Voice turn failed";
        setInterim(`⚠ ${msg.slice(0, 120)}`);
        window.setTimeout(() => setInterim(""), 5000);
      } finally {
        if (runIdRef.current === runId) {
          isProcessingTurnRef.current = false;
          if (activeModeRef.current === "talk") {
            setSphereState(micOpenRef.current ? "listening" : "idle");
            driverRef.current = idleListenDriver();
            startRecordingCycle();
          }
        }
      }
    };

    try {
      // Replace any previous recorder WITHOUT letting its onstop spawn a second cycle.
      const prev = mediaRecorderRef.current;
      if (prev && prev.state !== "inactive") {
        prev.onstop = null;
        try {
          prev.stop();
        } catch {}
      }

      const mime = pickRecorderMime();
      const mr = mime ? new MediaRecorder(stream, { mimeType: mime }) : new MediaRecorder(stream);
      const chunks: Blob[] = [];
      vadRef.current.reset(performance.now());
      hasSpokenRef.current = false;
      silenceStartRef.current = null;

      mr.ondataavailable = (e) => {
        if (e.data && e.data.size > 0) chunks.push(e.data);
      };
      mr.onerror = (e) => console.error("[VoxeraVoice] MediaRecorder error", e);
      mr.onstop = () => {
        if (mediaRecorderRef.current === mr) mediaRecorderRef.current = null;
        if (activeModeRef.current !== "talk") return;
        if (isProcessingTurnRef.current || agentSpeakingRef.current) return;

        const vad = vadRef.current;
        const bytes = chunks.reduce((n, b) => n + b.size, 0);
        if (!hasSpokenRef.current || bytes < VAD.MIN_BLOB_BYTES) {
          vlog("cycle end: no usable speech", {
            spoke: hasSpokenRef.current,
            bytes,
            peakRms: +vad.peak.toFixed(3),
            noiseFloor: +vad.floor.toFixed(4),
          });
          startRecordingCycle();
          return;
        }
        const blob = new Blob(chunks, { type: mr.mimeType || mime || "audio/webm" });
        vlog("utterance captured", {
          bytes: blob.size,
          type: blob.type,
          peakRms: +vad.peak.toFixed(3),
          speechMs: Math.round(vad.speechMs),
        });
        void runTurn(blob);
      };

      mr.start(250);
      mediaRecorderRef.current = mr;
      setSphereState("listening");
      driverRef.current = idleListenDriver();
      vlog("recorder started", { mime: mr.mimeType, on: +vadRef.current.onThreshold.toFixed(4) });
    } catch (err) {
      console.error("[VoxeraVoice] failed to start MediaRecorder:", err);
      setInterim("Recorder failed to start — use the text box.");
    }
  }, [addCaption, demoAgent, idleListenDriver, speakWithElevenLabs]);

  /* ── Talk to Demo Agent (live mic) ── */
  const startTalk = useCallback(async () => {
    stopAll();
    const runId = ++runIdRef.current;
    sessionIdRef.current = typeof crypto !== "undefined" && crypto.randomUUID ? crypto.randomUUID() : `sess-${Date.now()}`;
    activeModeRef.current = "talk";
    setActiveMode("talk");
    setCaptions([]);
    setInterim("");
    micOpenRef.current = true;
    setSphereState("connecting");

    const ctx = ensureAudioCtx();
    if (ctx) {
      try {
        await ctx.resume();
      } catch {}
    }
    if (runIdRef.current !== runId) return;

    let live = false;
    try {
      if (ctx && navigator.mediaDevices?.getUserMedia) {
        const stream = await navigator.mediaDevices.getUserMedia({
          audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
        });
        if (runIdRef.current !== runId) {
          stream.getTracks().forEach((t) => t.stop());
          return;
        }
        const source = ctx.createMediaStreamSource(stream);
        const analyser = createAnalyserWithSink(ctx);
        source.connect(analyser);

        streamRef.current = stream;
        sourceRef.current = source;
        analyserRef.current = analyser;
        live = true;
      }
    } catch {
      live = false;
    }

    micStatusRef.current = live ? "live" : "denied";
    setMicStatus(live ? "live" : "denied");
    vlog("talk started", { mic: live ? "live" : "denied", audioCtx: ctx?.state });
    if (!live) setInterim("Mic unavailable — allow microphone access, or type below.");
    playCue("start");

    // Speak initial greeting via ElevenLabs TTS
    addCaption({ who: "agent", text: TALK_GREETING.text, latency: 212 });
    await speakWithElevenLabs(TALK_GREETING.text);

    if (runIdRef.current !== runId) return;

    // Begin recording loop
    startRecordingCycle();
  }, [addCaption, ensureAudioCtx, playCue, speakWithElevenLabs, startRecordingCycle, stopAll]);

  const sendTyped = useCallback(async () => {
    const text = typed.trim();
    if (!text || activeModeRef.current !== "talk" || isProcessingTurnRef.current) return;
    setTyped("");

    // Stop current listening recording
    if (mediaRecorderRef.current && mediaRecorderRef.current.state !== "inactive") {
      try {
        mediaRecorderRef.current.stop();
      } catch {}
    }

    isProcessingTurnRef.current = true;
    addCaption({ who: "user", text });
    setSphereState("thinking");
    driverRef.current = { kind: "idle", scale: 0 };

    try {
      const t0_llm = performance.now();
      const agentId = demoAgent?.id || "58fef3d9-aed5-4eeb-a36f-654a5da5b6f2";
      const turnRes = await sendVoiceTurn({
        agent_id: agentId,
        session_id: sessionIdRef.current,
        user_message: text,
      });
      const llmLatency = Math.round(turnRes.latency_ms || performance.now() - t0_llm);
      setLiveTtft(llmLatency);
      if (turnRes.provider) setLiveProvider(turnRes.provider);
      if (turnRes.context_turns !== undefined) setTelemetryCtxTurns(turnRes.context_turns);

      const reply = turnRes.reply || turnRes.agent_reply || "";
      addCaption({ who: "agent", text: reply, latency: llmLatency });

      if (!muted) {
        await speakWithElevenLabs(reply);
      }
    } catch (err) {
      console.error("Typed message error:", err);
    } finally {
      isProcessingTurnRef.current = false;
      if (activeModeRef.current === "talk") {
        setSphereState(micOpenRef.current ? "listening" : "idle");
        driverRef.current = idleListenDriver();
        startRecordingCycle();
      }
    }
  }, [addCaption, demoAgent, idleListenDriver, muted, speakWithElevenLabs, startRecordingCycle, typed]);

  /* ── Mic gate: Mute + Spacebar push-to-talk ── */
  useEffect(() => {
    const open = !muted || ptt;
    micOpenRef.current = open;
    streamRef.current?.getAudioTracks().forEach((t) => {
      t.enabled = open;
    });
    if (activeModeRef.current !== "talk" || agentSpeakingRef.current) return;
    if (micStatus === "denied") {
      driverRef.current = ptt ? { kind: "synth", scale: 0.5 } : { kind: "idle", scale: 0 };
    }
    setSphereState(open && (micStatus === "live" || ptt) ? "listening" : "idle");
  }, [muted, ptt, micStatus]);

  useEffect(() => {
    const isTyping = (t: EventTarget | null) => {
      if (!(t instanceof HTMLElement)) return false;
      const tag = t.tagName;
      return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || t.isContentEditable;
    };
    const down = (e: KeyboardEvent) => {
      if (e.code !== "Space" || e.repeat || activeModeRef.current !== "talk" || isTyping(e.target)) return;
      e.preventDefault();
      pttRef.current = true;
      setPtt(true);
      hasSpokenRef.current = true;
    };
    const up = (e: KeyboardEvent) => {
      if (e.code !== "Space" || !pttRef.current) return;
      e.preventDefault();
      pttRef.current = false;
      setPtt(false);
      // Releasing push-to-talk triggers immediate turn completion
      if (mediaRecorderRef.current && mediaRecorderRef.current.state === "recording") {
        try {
          mediaRecorderRef.current.stop();
        } catch {}
      }
    };
    const blur = () => {
      if (!pttRef.current) return;
      pttRef.current = false;
      setPtt(false);
    };
    window.addEventListener("keydown", down);
    window.addEventListener("keyup", up);
    window.addEventListener("blur", blur);
    return () => {
      window.removeEventListener("keydown", down);
      window.removeEventListener("keyup", up);
      window.removeEventListener("blur", blur);
    };
  }, []);

  /* ── Amplitude producer (~30fps) → bus + RMS VAD speech detection ── */
  useEffect(() => {
    const bus = busRef.current;
    let raf = 0;
    let last = 0;
    let smooth = 0;
    const t0 = performance.now();

    const loop = (now: number) => {
      raf = requestAnimationFrame(loop);
      if (now - last < 33) return;
      last = now;
      const t = (now - t0) / 1000;
      const d = driverRef.current;
      let target = 0;

      if (d.kind === "synth") {
        const syllables = Math.abs(Math.sin(t * 7.4)) * 0.5 + Math.abs(Math.sin(t * 3.1 + 1.3)) * 0.3 + pulseRef.current;
        target = clamp(0.18 + syllables * 0.62, 0, 1) * d.scale;
      } else if (d.kind === "mic" && analyserRef.current && (micOpenRef.current || agentSpeakingRef.current)) {
        const analyser = analyserRef.current;
        const buf = new Uint8Array(analyser.fftSize);
        analyser.getByteTimeDomainData(buf);
        let sum = 0;
        for (let i = 0; i < buf.length; i++) {
          const v = (buf[i] - 128) / 128;
          sum += v * v;
        }
        const rms = Math.sqrt(sum / buf.length);
        target = clamp(rms * 5.5, 0, 1);

      }

      // VAD runs independently of the visual driver, so driver state can never starve it.
      {
        const rec = mediaRecorderRef.current;
        const an = analyserRef.current;
        if (
          activeModeRef.current === "talk" &&
          !agentSpeakingRef.current &&
          !isProcessingTurnRef.current &&
          micOpenRef.current &&
          an &&
          rec &&
          rec.state === "recording"
        ) {
          const vad = vadRef.current;
          const action = vad.update(readRms(an), now, pttRef.current);
          if (vad.hasSpoken) hasSpokenRef.current = true;
          if (action !== "none") {
            vlog(`vad -> ${action}`, { peakRms: +vad.peak.toFixed(3), speechMs: Math.round(vad.speechMs) });
            try {
              rec.stop();
            } catch {}
          }
        }
      }

      pulseRef.current *= 0.86;
      smooth += (target - smooth) * 0.35;
      if (smooth < 0.003 && target === 0) smooth = 0;
      bus.subs.forEach((fn) => fn(smooth));
    };

    raf = requestAnimationFrame(loop);
    return () => cancelAnimationFrame(raf);
  }, []);

  /* ── Caption auto-scroll (container only) ── */
  useEffect(() => {
    const el = scrollRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [captions, interim]);

  /* ── Unmount cleanup ── */
  useEffect(() => {
    return () => {
      stopAll();
      const ctx = audioCtxRef.current;
      audioCtxRef.current = null;
      if (ctx) void ctx.close().catch(() => {});
    };
  }, [stopAll]);

  /* ═══════════════════════ Render ═══════════════════════ */
  const talking = activeMode === "talk";
  const sampling = activeMode === "sample";
  const ctxTurns = telemetryCtxTurns ?? Math.min(12, Math.max(4, captions.length));
  const latestCaption = captions[captions.length - 1];
  const latestSpeaker = latestCaption?.who ?? (agentSpeakingRef.current ? "agent" : "user");
  const latestText = latestCaption?.text;
  const latestLatency = latestCaption?.latency;

  return (
    <div className="relative flex flex-col items-center justify-center w-full">
      <style>{`
        @keyframes vx-rise { from { opacity: 0; transform: translateY(8px) scale(0.985); } to { opacity: 1; transform: translateY(0) scale(1); } }
        .vx-rise { animation: vx-rise 360ms cubic-bezier(0.34, 1.3, 0.64, 1) both; }
        @media (prefers-reduced-motion: reduce) { .vx-rise { animation: none; } }
      `}</style>

      {/* ═══ Circular Smoked-Glass Acoustic Dial Medallion ═══ */}
      <div className="vx-enter relative" style={{ "--d": "350ms" } as React.CSSProperties}>
        {/* Backlight Optical Feed (Centered radial silver aura directly behind the circular dial) */}
        <div
          aria-hidden="true"
          className="pointer-events-none absolute left-1/2 top-1/2 -z-10 -translate-x-1/2 -translate-y-1/2 rounded-full transition-opacity duration-500"
          style={{
            width: "115%",
            height: "115%",
            maxWidth: 480,
            maxHeight: 480,
            background: "radial-gradient(circle at 50% 50%, rgba(255, 255, 255, 0.09) 0%, rgba(200, 204, 212, 0.035) 45%, transparent 70%)",
            filter: "blur(24px)",
            opacity: talking || sampling ? 0.95 : 0.6,
          }}
        />

        {/* Outer Smoked-Glass Bezel Ring */}
        <div
          className="relative mx-auto flex h-[310px] w-[310px] items-center justify-center rounded-full sm:h-[380px] sm:w-[380px] md:h-[420px] md:w-[420px] lg:h-[380px] lg:w-[380px] xl:h-[430px] xl:w-[430px]"
          style={{
            background: isLight
              ? "radial-gradient(circle at 50% 15%, rgba(255, 255, 255, 0.95) 0%, rgba(230, 235, 242, 0.85) 48%, rgba(215, 222, 232, 0.90) 100%)"
              : "radial-gradient(circle at 50% 15%, rgba(255, 255, 255, 0.085) 0%, rgba(22, 24, 30, 0.44) 48%, rgba(8, 9, 12, 0.72) 100%)",
            WebkitBackdropFilter: "blur(24px) brightness(1.12)",
            backdropFilter: "blur(24px) brightness(1.12)",
            border: isLight ? "1px solid rgba(15, 23, 42, 0.12)" : "1px solid rgba(255, 255, 255, 0.10)",
            borderTopColor: isLight ? "rgba(255, 255, 255, 0.95)" : "rgba(255, 255, 255, 0.28)",
            boxShadow: isLight
              ? "inset 0 1.5px 1px rgba(255, 255, 255, 0.90), inset 0 -2px 6px rgba(15, 23, 42, 0.08), 0 24px 60px -12px rgba(15, 23, 42, 0.15)"
              : "inset 0 1.5px 1px rgba(255, 255, 255, 0.22), inset 0 -2px 6px rgba(0, 0, 0, 0.65), 0 32px 80px -16px rgba(0, 0, 0, 0.85)",
            transition: "all 200ms ease",
          }}
        >
          {/* Secondary hairline inner bezel ring */}
          <div className={`pointer-events-none absolute inset-[10px] rounded-full border ${isLight ? "border-slate-400/25" : "border-white/[0.06]"}`} />

          {/* 360° Radial Audio Equalizer Bezel */}
          <RadialAudioTicks bus={busRef.current} state={sphereState} />

          {/* Layer 2 — Inner Recessed Obsidian Lens Well (CRITICAL LOCK: REMAINS DEEP OBSIDIAN BLACK IN BOTH THEMES) */}
          <div
            className="acoustic-inner-lens pointer-events-none absolute inset-[52px] flex items-center justify-center overflow-hidden rounded-full sm:inset-[66px] md:inset-[74px] lg:inset-[66px] xl:inset-[74px]"
            data-lens="dark"
            style={{
              background: "radial-gradient(circle at 50% 50%, #151821 0%, #07080C 85%)",
              border: "1px solid rgba(255, 255, 255, 0.12)",
              boxShadow: "inset 0 4px 24px rgba(0, 0, 0, 0.90), 0 0 0 1px rgba(0, 0, 0, 0.4)",
            }}
          >
            <SphereStage state={sphereState} size={sphereSize} bus={busRef.current} />
          </div>

          {/* Top Inner Arc: Aanya */}
          <span
            className={`pointer-events-none absolute left-1/2 top-[20px] z-20 -translate-x-1/2 select-none text-[15px] font-medium tracking-[0.03em] ${
              isLight ? "text-slate-800 drop-shadow-[0_1px_2px_rgba(255,255,255,0.8)]" : "text-zinc-100 drop-shadow-[0_1px_8px_rgba(0,0,0,0.8)]"
            } sm:top-[24px] sm:text-[17px]`}
            style={DISPLAY}
          >
            Aanya
          </span>

          {/* Bottom-Docked Action Pills */}
          <div className="absolute bottom-[36px] left-1/2 z-30 flex -translate-x-1/2 items-center gap-2.5 sm:bottom-[42px] sm:gap-3">
            {/* Button 1: Listen */}
            <button
              type="button"
              data-magnetic
              onClick={sampling ? stopAll : () => void playSample()}
              className={`flex cursor-pointer select-none items-center gap-2 rounded-full px-5 py-2.5 text-[13px] font-medium transition-all duration-200 ${
                sampling
                  ? isLight
                    ? "scale-[1.02] bg-[#0B0D12] text-white border border-white/10 shadow-[0_0_20px_rgba(15,23,42,0.4),inset_0_1px_0_rgba(255,255,255,0.25)]"
                    : "scale-[1.02] bg-white text-black shadow-[0_0_24px_rgba(255,255,255,0.5),inset_0_1px_0_#ffffff]"
                  : isLight
                  ? "bg-[#0B0D12] text-white border border-white/10 shadow-[0_4px_14px_rgba(15,23,42,0.30),inset_0_1px_0_rgba(255,255,255,0.20)] hover:scale-[1.03] hover:bg-[#1E222B]"
                  : "bg-[#FAFAFA] text-[#060608] shadow-[0_0_24px_rgba(255,255,255,0.28),inset_0_1px_0_#ffffff] hover:scale-[1.03] hover:bg-white"
              }`}
            >
              {sampling ? (
                <Square className="h-3.5 w-3.5" style={{ color: isLight ? "#ffffff" : "#060608" }} />
              ) : (
                <Play
                  className="h-3.5 w-3.5"
                  style={{
                    fill: isLight ? "#ffffff" : "#060608",
                    color: isLight ? "#ffffff" : "#060608",
                  }}
                />
              )}
              <span style={{ color: isLight ? "#ffffff" : "#060608" }}>
                {sampling ? "Stop" : "Listen"}
              </span>
            </button>

            {/* Button 2: Talk */}
            <button
              type="button"
              data-magnetic
              onClick={talking ? stopAll : () => void startTalk()}
              className={`flex cursor-pointer select-none items-center gap-2 rounded-full border px-5 py-2.5 text-[13px] font-medium backdrop-blur-md transition-all duration-200 ${
                talking
                  ? isLight
                    ? "scale-[1.02] border-emerald-600/30 bg-emerald-50 text-emerald-900 shadow-[0_0_20px_rgba(21,128,61,0.2)]"
                    : "scale-[1.02] border-white/30 bg-white/[0.16] text-white shadow-[inset_0_1px_0_rgba(255,255,255,0.25),0_0_20px_rgba(34,197,94,0.3)]"
                  : isLight
                  ? "border-slate-300 bg-white/90 text-slate-800 shadow-[0_2px_8px_rgba(15,23,42,0.06)] hover:scale-[1.03] hover:bg-white hover:border-slate-400"
                  : "border-white/15 bg-white/[0.06] text-zinc-100 shadow-[inset_0_1px_0_rgba(255,255,255,0.16)] hover:scale-[1.03] hover:border-white/25 hover:bg-white/[0.12]"
              }`}
            >
              {talking ? (
                <>
                  <span className="h-2 w-2 rounded-full bg-emerald-400 animate-pulse" />
                  <span>End</span>
                </>
              ) : (
                <>
                  <Mic className="h-3.5 w-3.5" />
                  <span>Talk</span>
                </>
              )}
            </button>
          </div>
        </div>
      </div>

      {/* ═══ Live Caption Strip (ONLY visible when active) ═══ */}
      {(sampling || talking) && (
        <div className="vx-fade-up mx-auto mt-7 w-full max-w-xl px-4">
          <div className="glass-nav flex flex-col gap-2.5 p-4 sm:p-5">
            <div className="flex items-center justify-between gap-3">
              <div className="flex items-center gap-2">
                <span
                  className={`h-2 w-2 rounded-full ${
                    latestSpeaker === "agent" ? "bg-[#FAFAFA] animate-pulse" : "bg-emerald-400 animate-pulse"
                  }`}
                />
                <span className="text-[10px] font-semibold uppercase tracking-[0.18em] text-zinc-300" style={MONO}>
                  {latestSpeaker === "agent" ? "Aanya · Verma Bike Service" : "Caller / You"}
                </span>
                {latestLatency && (
                  <span className="text-[9px] tracking-[0.14em] text-zinc-500" style={MONO}>
                    · {latestLatency}ms
                  </span>
                )}
              </div>

              {talking && (
                <div className="flex items-center gap-2">
                  <span className="hidden text-[9px] tracking-[0.14em] text-zinc-500 sm:inline" style={MONO}>
                    {muted ? (ptt ? "PTT ● TRANSMITTING" : "MUTED · [SPACE] TO TALK") : "MIC LIVE · [SPACE] PTT"}
                  </span>
                  <button
                    type="button"
                    onClick={() => setMuted((m) => !m)}
                    aria-label={muted ? "Unmute microphone" : "Mute microphone"}
                    className={`flex h-7 w-7 cursor-pointer items-center justify-center rounded-full transition-all ${
                      muted ? "bg-white text-black" : "bg-white/10 text-zinc-300 hover:bg-white/20"
                    }`}
                  >
                    {muted ? <MicOff className="h-3.5 w-3.5" /> : <Mic className="h-3.5 w-3.5" />}
                  </button>
                </div>
              )}
            </div>

            <p className="font-sans text-[13px] leading-relaxed text-zinc-100 sm:text-[14px]">
              {interim ? (
                <span className="italic text-zinc-400">{interim}</span>
              ) : (
                latestText || "Connecting to audio stream…"
              )}
            </p>

            {/* Typed input if talking */}
            {talking && (
              <div className="mt-1 flex items-center gap-2">
                <input
                  type="text"
                  value={typed}
                  onChange={(e) => setTyped(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") void sendTyped();
                  }}
                  placeholder="Or type to Aanya, e.g. “service ka rate kya hai?”"
                  aria-label="Type message to Aanya"
                  className="glass-input-etched h-8 min-w-0 flex-1 rounded-full px-3.5 text-[12px] text-zinc-100 outline-none placeholder:text-zinc-500 focus:ring-1 focus:ring-white/30"
                />
                <button
                  type="button"
                  onClick={() => void sendTyped()}
                  aria-label="Send typed message"
                  className="btn-white flex h-8 w-8 items-center justify-center rounded-full"
                >
                  <Send className="h-3 w-3" />
                </button>
              </div>
            )}
          </div>
        </div>
      )}

      {/* ═══ Developer Mode Telemetry (Revealed only when mode === "developer") ═══ */}
      {dev && (
        <div className="vx-fade-up mx-auto mt-6 flex max-w-2xl flex-col items-center gap-2 px-4">
          <div
            className="glass-pill flex flex-wrap items-center justify-between gap-x-4 gap-y-1.5 px-4 py-2 text-[10px] tracking-[0.14em] text-zinc-400"
            style={MONO}
          >
            <div className="flex flex-wrap items-center gap-2.5">
              <span>STT: {liveSttMs}MS</span>
              <span aria-hidden="true" className="text-zinc-600">·</span>
              <span>LLM ({liveProvider.toUpperCase()}): {liveTtft}MS</span>
              <span aria-hidden="true" className="text-zinc-600">·</span>
              <span>TTS: {liveTtsMs}MS</span>
              <span aria-hidden="true" className="text-zinc-600">·</span>
              <span>REDIS CTX: {Math.min(8, ctxTurns)}/8 TURNS</span>
              <span aria-hidden="true" className="text-zinc-600">·</span>
              <span className="text-[#FAFAFA] font-medium">BARGE-IN ARMED</span>
            </div>
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={() => setShowTranscriptLog((v) => !v)}
                className="cursor-pointer text-zinc-300 underline underline-offset-2 transition-colors hover:text-white"
              >
                {showTranscriptLog ? "Hide Drawer" : "Inspector Drawer"}
              </button>
            </div>
          </div>

          {/* Expandable turn-by-turn history drawer */}
          {showTranscriptLog && (
            <div
              className="glass-panel mt-2 max-h-56 w-full space-y-2 overflow-y-auto p-4 text-left text-xs"
              style={{ "--r": "16px" } as React.CSSProperties}
            >
              <div className="flex items-center justify-between border-b border-white/10 pb-2 mb-2">
                <span className="telemetry text-zinc-400">SESSION TELEMETRY LOG // {sessionIdRef.current.slice(0, 18)}</span>
                <span className="text-[10px] text-zinc-500" style={MONO}>
                  DEEPGRAM + GROQ 20B + ELEVENLABS
                </span>
              </div>
              {captions.length === 0 ? (
                <p className="py-2 text-center text-xs italic text-zinc-500">
                  No turns logged yet. Click Talk or Listen to generate live conversation frames.
                </p>
              ) : (
                captions.map((c) => (
                  <div key={c.id} className="text-xs flex items-start gap-2">
                    <span className="shrink-0 text-[10px] uppercase tracking-wider text-zinc-500" style={MONO}>
                      [{c.who === "agent" ? "Aanya" : "User"}{c.latency ? ` · ${c.latency}ms` : ""}]
                    </span>
                    <span className="text-zinc-200">{c.text}</span>
                  </div>
                ))
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
};

export default HeroDemoStage;
