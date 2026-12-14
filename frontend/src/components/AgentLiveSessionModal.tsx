"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";
import { Mic, MicOff, Phone, PhoneOff, Rocket, Send, Sparkles, X } from "lucide-react";
import { AcousticSphere3D, type SphereState } from "@/components/AcousticSphere3D";
import { CustomerReceiptCard } from "./CustomerReceiptCard";
import { ProceedToLaunchModal } from "./ProceedToLaunchModal";
import { RadialAudioTicks } from "@/components/RadialAudioTicks";
import { RefineChatDrawer } from "@/components/RefineChatDrawer";
import { useVoxeraStore } from "@/store/useVoxeraStore";
import { sendVoiceTurn, transcribeAudio, synthesizeSpeech } from "@/lib/api";
import { DeepgramStreamClient } from "@/lib/deepgramClient";
import {
  VAD, VadTracker, BargeInDetector, createAnalyserWithSink, pickRecorderMime, readRms,
  speakWithBrowserIndianVoice, turnWarn, errMsg, isTimeoutError, vlog, vwarn,
} from "@/lib/voiceLoop";

const BARGE_IN_ENABLED = true;
const LOCKED_VOICE = "hi-IN-SwaraNeural";
type SpeakResult = "done" | "aborted";

/** Sentence chunks for parallel TTS. Protects decimals (₹440.50), abbreviations (Rs. 50), ellipses. */
export function splitIntoSpeakableChunks(text: string): string[] {
  const clean = (text || "").replace(/\s+/g, " ").trim();
  if (!clean) return [];
  const P = "\u0001";
  const protectedText = clean
    .replace(/(\d)\.(\d)/g, `$1${P}$2`)
    .replace(/\b(Rs|rs|Mr|Mrs|Ms|Dr|No|St|vs|approx)\.(?=\s)/g, `$1${P}`)
    .replace(/\.{2,}/g, (m) => P.repeat(m.length));
  const raw = (protectedText.match(/[^.?!।\n]+(?:[.?!।]+|$)/g) || [protectedText])
    .map((s) => s.trim())
    .filter(Boolean);
  const words = (s: string) => s.split(/\s+/).filter(Boolean).length;
  const merged: string[] = [];
  let carry = "";
  for (const part of raw) {
    const cur = carry ? `${carry} ${part}` : part;
    if (words(cur) < 3) { carry = cur; continue; } // tiny fragment -> glue to next
    merged.push(cur);
    carry = "";
  }
  if (carry) {
    if (merged.length) merged[merged.length - 1] += ` ${carry}`;
    else merged.push(carry);
  }
  return merged.map((s) => s.split(P).join("."));
}

const DISPLAY: React.CSSProperties = { fontFamily: "var(--font-display, var(--font-sans))" };
const MONO: React.CSSProperties = {
  fontFamily: "var(--font-mono), 'JetBrains Mono', ui-monospace, monospace",
};

const clamp = (v: number, lo: number, hi: number) => (v < lo ? lo : v > hi ? hi : v);
const sleep = (ms: number) => new Promise<void>((resolve) => window.setTimeout(resolve, ms));

interface AmpBus {
  subs: Set<(n: number) => void>;
}

const SphereStage = React.memo(function SphereStage({
  state,
  size,
  bus,
}: {
  state: SphereState;
  size: number;
  bus: AmpBus;
}) {
  const [amp, setAmp] = useState(0);
  useEffect(() => {
    let last = 0;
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

export const AgentLiveSessionModal: React.FC = () => {
  const mode = useVoxeraStore((s) => s.mode);
  const theme = useVoxeraStore((s) => s.theme);
  const activeLiveAgent = useVoxeraStore((s) => s.activeLiveAgent);
  const setActiveLiveAgent = useVoxeraStore((s) => s.setActiveLiveAgent);

  const [refineOpen, setRefineOpen] = useState(false);
  const [activeVersion, setActiveVersion] = useState<number | null>(null);
  const [launchOpen, setLaunchOpen] = useState(false);
  const [activeReceiptOrder, setActiveReceiptOrder] = useState<any | null>(null);

  useEffect(() => {
    setActiveReceiptOrder(null);
  }, [activeLiveAgent?.id]);

  const [sphereState, setSphereState] = useState<SphereState>("idle");
  const [inCall, setInCall] = useState(false);
  const [muted, setMuted] = useState(false);
  const [ptt, setPtt] = useState(false);
  const [typed, setTyped] = useState("");
  const [captions, setCaptions] = useState<Array<{ id: number; who: "agent" | "user"; text: string; latency?: number }>>([]);
  const [interim, setInterim] = useState("");

  const [liveSttMs, setLiveSttMs] = useState(132);
  const [liveLlmMs, setLiveLlmMs] = useState(165);
  const [liveTtsMs, setLiveTtsMs] = useState(190);

  const busRef = useRef<AmpBus>({ subs: new Set() });
  const audioCtxRef = useRef<AudioContext | null>(null);
  const streamRef = useRef<MediaStream | null>(null);
  const analyserRef = useRef<AnalyserNode | null>(null);
  const micAnalyserRef = useRef<AnalyserNode | null>(null);
  const sourceRef = useRef<MediaStreamAudioSourceNode | null>(null);
  const mediaRecorderRef = useRef<MediaRecorder | null>(null);
  const recordedChunksRef = useRef<Blob[]>([]);
  const currentAudioSourceRef = useRef<AudioBufferSourceNode | null>(null);

  const micOpenRef = useRef(true);
  const pttRef = useRef(false);
  const runIdRef = useRef(0);
  const idRef = useRef(0);
  const agentSpeakingRef = useRef(false);
  const isProcessingTurnRef = useRef(false);
  const hasSpokenRef = useRef(false);
  const silenceStartRef = useRef<number | null>(null);
  const vadRef = useRef<VadTracker>(new VadTracker());
  const bargeRef = useRef<BargeInDetector>(new BargeInDetector());
  const callReadyRef = useRef(false);

  const dgRef = useRef<DeepgramStreamClient | null>(null);
  const abortSpeechRef = useRef<(() => void) | null>(null);
  const ttfaT0Ref = useRef<number | null>(null);
  const handleUtteranceRef = useRef<(t: string) => void>(() => {});

  useEffect(() => {
    vlog("state ->", sphereState);
  }, [sphereState]);

  const inCallRef = useRef(false);
  const modalRef = useRef<HTMLDivElement | null>(null);
  const sessionIdRef = useRef<string>("");

  // Add caption helper
  const addCaption = useCallback((who: "agent" | "user", text: string, latency?: number) => {
    idRef.current += 1;
    const id = idRef.current;
    setCaptions((prev) => [...prev.slice(-16), { id, who, text, latency }]);
  }, []);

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

  // Speak with ElevenLabs REST TTS streamed into Web Audio Analyser (Chunked parallel + gapless scheduling + abortable)
  const speakWithElevenLabs = useCallback(
    async (text: string, voiceId: string = LOCKED_VOICE): Promise<SpeakResult> => {
      const ctx = ensureAudioCtx();
      if (!ctx) { vwarn("tts: no AudioContext available"); return "done"; }
      const chunks = splitIntoSpeakableChunks(text);
      if (!chunks.length) return "done";

      abortSpeechRef.current?.(); // never two speeches at once
      const ac = new AbortController();
      const scheduled: AudioBufferSourceNode[] = [];
      let aborted = false;
      let resolveDone: (() => void) | null = null;
      const abort = () => {
        if (aborted) return;
        aborted = true;
        ac.abort();
        scheduled.forEach((s) => { try { s.onended = null; s.stop(); } catch {} try { s.disconnect(); } catch {} });
        scheduled.length = 0;
        currentAudioSourceRef.current = null;
        resolveDone?.();
      };
      abortSpeechRef.current = abort;

      try {
        if (ctx.state !== "running") await ctx.resume();
        const analyser = analyserRef.current ?? createAnalyserWithSink(ctx);
        analyserRef.current = analyser;

        const t0 = performance.now();
        const bufs: Array<Promise<AudioBuffer> | undefined> = [];
        const start = (i: number) => {
          if (i >= chunks.length || bufs[i]) return;
          const p = (async () => {
            const pcfg = activeLiveAgent?.personaConfig;
            const isCustom = pcfg?.mode === "custom";
            const effVoice = (isCustom && pcfg?.voice_id) ? pcfg.voice_id : voiceId;
            const effRate = (isCustom && pcfg?.speaking_rate) ? pcfg.speaking_rate : undefined;
            const { audioBlob, latencyMs } = await synthesizeSpeech(
              chunks[i],
              effVoice,
              effRate,
              15000,
              ac.signal,
              activeLiveAgent?.id
            );
            if (i === 0) setLiveTtsMs(latencyMs || Math.round(performance.now() - t0));
            return ctx.decodeAudioData(await audioBlob.arrayBuffer());
          })();
          p.catch(() => {}); // avoid unhandled-rejection noise for aborted prefetches
          bufs[i] = p;
        };

        let nextStart = 0;
        let first = true;
        let last: AudioBufferSourceNode | null = null;

        for (let i = 0; i < chunks.length; i++) {
          start(i); start(i + 1); // concurrency 2
          let buffer: AudioBuffer;
          try {
            buffer = await bufs[i]!;
          } catch (e) {
            if (aborted) return "aborted";
            if (i === 0) throw e;
            vwarn("tts chunk failed, finishing with what is already queued", e);
            break;
          }
          if (aborted) return "aborted";

          const src = ctx.createBufferSource();
          src.buffer = buffer;
          src.connect(analyser);
          src.connect(ctx.destination);
          const when = Math.max(ctx.currentTime + (first ? 0.02 : 0), nextStart); // gapless
          if (first) {
            // detach ONLY the VAD analyser; the mic stays on micAnalyser so barge-in keeps working
            try { sourceRef.current?.disconnect(analyser); } catch {}
            agentSpeakingRef.current = true;
            bargeRef.current.begin(performance.now());
            setSphereState("speaking");
            if (ttfaT0Ref.current !== null) {
              vlog("ttfa", {
                ms: Math.round(performance.now() - ttfaT0Ref.current),
                chunks: chunks.length,
                firstChunkWords: chunks[0].split(/\s+/).length,
              });
              ttfaT0Ref.current = null;
            }
            first = false;
          }
          src.start(when);
          nextStart = when + buffer.duration;
          scheduled.push(src);
          currentAudioSourceRef.current = src;
          last = src;
        }

        if (!last) return "done";
        const tail = last;
        let guard = 0;
        await new Promise<void>((resolve) => {
          resolveDone = resolve;
          tail.onended = () => resolve();
          guard = window.setTimeout(resolve, Math.max(0, (nextStart - ctx.currentTime) * 1000) + 2500);
        });
        window.clearTimeout(guard);
        return aborted ? "aborted" : "done";
      } catch (err) {
        if (aborted) return "aborted";
        console.warn("[VoxeraVoice] TTS failed, falling back to browser Indian voice:", err);
        agentSpeakingRef.current = true;
        setSphereState("speaking");
        const ok = await speakWithBrowserIndianVoice(text);
        if (!ok) await sleep(Math.max(1200, text.split(/\s+/).length * 280));
        return "done";
      } finally {
        agentSpeakingRef.current = false;
        scheduled.forEach((s) => { try { s.disconnect(); } catch {} });
        if (abortSpeechRef.current === abort) abortSpeechRef.current = null;
        if (streamRef.current && sourceRef.current && analyserRef.current) {
          try { sourceRef.current.connect(analyserRef.current); } catch {}
        }
      }
    },
    [ensureAudioCtx]
  );

  // Clean stop all audio & call
  const stopAll = useCallback(() => {
    runIdRef.current += 1;
    abortSpeechRef.current?.();
    dgRef.current?.stop();
    dgRef.current = null;
    inCallRef.current = false;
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

    streamRef.current?.getTracks().forEach((t) => t.stop());
    streamRef.current = null;
    try {
      sourceRef.current?.disconnect();
    } catch {}
    try {
      micAnalyserRef.current?.disconnect();
    } catch {}
    sourceRef.current = null;
    analyserRef.current = null;
    micAnalyserRef.current = null;
    callReadyRef.current = false;
    try { window.speechSynthesis?.cancel(); } catch {}

    setInCall(false);
    setSphereState("idle");
    setInterim("");
    agentSpeakingRef.current = false;
    setPtt(false);
  }, []);

  // Close modal and cleanup
  const handleClose = useCallback(() => {
    stopAll();
    const ctx = audioCtxRef.current;
    audioCtxRef.current = null;
    if (ctx) void ctx.close().catch(() => {});
    setActiveLiveAgent(null);
  }, [setActiveLiveAgent, stopAll]);

  // Escape key handler
  useEffect(() => {
    if (!activeLiveAgent) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") handleClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [activeLiveAgent, handleClose]);

  // Recording cycle with RMS VAD Silence Detection
  const startRecordingCycle = useCallback(() => {
    if (!inCallRef.current) return;
    if (isProcessingTurnRef.current || agentSpeakingRef.current) {
      vlog("cycle skipped (busy)", { processing: isProcessingTurnRef.current, speaking: agentSpeakingRef.current });
      return;
    }
    const stream = streamRef.current;
    if (!stream) {
      vwarn("cycle skipped: no mic stream (permission denied?)");
      return;
    }
    const track = stream.getAudioTracks()[0];
    if (!track || track.readyState !== "live") {
      vwarn("cycle skipped: mic track ended");
      setInterim("Mic disconnected — use the text box below.");
      return;
    }

    /** One full conversational turn: STT -> LLM -> TTS. ALWAYS releases the echo lock and re-arms the mic. */
    const runTurn = async (audioBlob: Blob, rec: { speechMs: number; recordMs: number }) => {
      const runId = runIdRef.current;
      const turnT0 = performance.now();
      const t: Record<string, number> = {};
      isProcessingTurnRef.current = true;
      setSphereState("thinking");
      setInterim("Transcribing speech…");

      const fail = (stage: string, reason: string, detail: Record<string, unknown>, ui: string) => {
        turnWarn(stage, reason, {
          ...detail,
          recordMs: Math.round(rec.recordMs),
          speechMs: Math.round(rec.speechMs),
          blobBytes: audioBlob.size,
          vadFloor: +vadRef.current.floor.toFixed(4),
        });
        setInterim(ui);
        window.setTimeout(() => setInterim(""), 3500);
      };

      try {
        // 1. STT
        const sttT0 = performance.now();
        let sttRes: Awaited<ReturnType<typeof transcribeAudio>>;
        try {
          sttRes = await transcribeAudio(audioBlob, 9000);
        } catch (e) {
          if (runIdRef.current === runId) {
            const to = isTimeoutError(e);
            fail("stt", to ? "timeout_9s" : "request_failed", { error: errMsg(e) },
              to ? "Speech service is slow — please repeat." : "Speech service error — please repeat.");
          }
          return;
        }
        if (runIdRef.current !== runId) return;
        t.sttRoundTrip = Math.round(performance.now() - sttT0);
        setLiveSttMs(Math.round(sttRes.stt_latency_ms || t.sttRoundTrip));
        const userText = (sttRes.transcript || "").trim();
        setInterim("");
        if (userText.length < 2) {
          fail("stt", "empty_transcript", {
            confidence: sttRes.confidence,
            serverSttMs: sttRes.stt_latency_ms,
            note: "server filtered as silence/hallucination (grep 'Filtered Whisper silence') or audio was noise-only",
          }, "Didn't catch that — listening...");
          return;
        }
        addCaption("user", userText);

        // 2. LLM
        const llmT0 = performance.now();
        let turnRes: Awaited<ReturnType<typeof sendVoiceTurn>>;
        try {
          turnRes = await sendVoiceTurn(
            { agent_id: activeLiveAgent?.id || "", session_id: sessionIdRef.current, user_message: userText },
            12000
          );
        } catch (e) {
          if (runIdRef.current === runId) {
            const to = isTimeoutError(e);
            fail("llm", to ? "timeout_12s" : "request_failed", { error: errMsg(e), userText },
              to ? "Agent is taking too long — please repeat." : "Agent error — please repeat.");
          }
          return;
        }
        if (runIdRef.current !== runId) return;
        t.llmRoundTrip = Math.round(performance.now() - llmT0);
        if (turnRes.committed_order?.public_code) setActiveReceiptOrder(turnRes.committed_order);
        const llmMs = Math.round(turnRes.latency_ms || t.llmRoundTrip);
        setLiveLlmMs(llmMs);
        const reply = (turnRes.reply || turnRes.agent_reply || "").trim();
        if (!reply) {
          fail("llm", "empty_reply", { provider: turnRes.provider, model: turnRes.model }, "Agent returned nothing — please repeat.");
          return;
        }
        addCaption("agent", reply, llmMs);

        // 3. TTS + playback
        const ttsT0 = performance.now();
        ttfaT0Ref.current = turnT0;
        await speakWithElevenLabs(reply);
        t.speakInclPlayback = Math.round(performance.now() - ttsT0);
        vlog("turn timing", { ...t, totalMs: Math.round(performance.now() - turnT0) });
      } catch (err) {
        fail("turn", "unexpected", { error: errMsg(err) }, "Something went wrong — listening...");
      } finally {
        if (runIdRef.current === runId) {
          isProcessingTurnRef.current = false;
          if (inCallRef.current) {
            setSphereState(micOpenRef.current ? "listening" : "idle");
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
        if (!inCallRef.current) return;
        if (isProcessingTurnRef.current || agentSpeakingRef.current) {
          // If stopped while not processing a turn and not speaking, restart cycle
          if (!isProcessingTurnRef.current && !agentSpeakingRef.current) {
            startRecordingCycle();
          }
          return;
        }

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
        const recordMs = performance.now() - vad.startedAt;
        void runTurn(blob, { speechMs: vad.speechMs, recordMs });
      };

      mr.start(250);
      mediaRecorderRef.current = mr;
      setSphereState("listening");
      vlog("recorder started", { mime: mr.mimeType, on: +vadRef.current.onThreshold.toFixed(4) });
    } catch (err) {
      console.error("[VoxeraVoice] failed to start MediaRecorder:", err);
      setInterim("Recorder failed to start — use the text box.");
    }
  }, [activeLiveAgent?.id, addCaption, speakWithElevenLabs]);

  const rearmListening = useCallback(
    (delayMs = 150) => {
      if (!inCallRef.current) return;
      setSphereState(micOpenRef.current ? "listening" : "idle");
      const dg = dgRef.current;
      if (!dg) { startRecordingCycle(); return; } // MediaRecorder fallback path
      window.setTimeout(() => {
        if (inCallRef.current && dgRef.current === dg && micOpenRef.current &&
            !isProcessingTurnRef.current && !agentSpeakingRef.current) {
          dg.resumeStreaming();
        }
      }, delayMs);
    },
    [startRecordingCycle]
  );

  const handleUtterance = useCallback(
    async (userText: string) => {
      if (!inCallRef.current || isProcessingTurnRef.current || agentSpeakingRef.current) return;
      const runId = runIdRef.current;
      const t0 = performance.now(); // ~ speech_final arrival (endpointing 350ms after real speech end)
      isProcessingTurnRef.current = true;
      dgRef.current?.pauseStreaming();
      setInterim("");
      setSphereState("thinking");
      addCaption("user", userText);
      let aborted = false;
      try {
        const llmT0 = performance.now();
        const turnRes = await Promise.race([
          sendVoiceTurn({ agent_id: activeLiveAgent?.id || "", session_id: sessionIdRef.current, user_message: userText }),
          new Promise<never>((_, rej) => setTimeout(() => rej(new Error("LLM response timeout (15s)")), 15000)),
        ]);
        if (runIdRef.current !== runId) return;
        if (turnRes.committed_order?.public_code) setActiveReceiptOrder(turnRes.committed_order);
        const llmMs = Math.round(turnRes.latency_ms || (performance.now() - llmT0));
        setLiveLlmMs(llmMs);
        const reply = (turnRes.reply || turnRes.agent_reply || "").trim();
        if (!reply) throw new Error("Agent returned an empty reply");
        addCaption("agent", reply, llmMs);
        ttfaT0Ref.current = t0;
        aborted = (await speakWithElevenLabs(reply)) === "aborted";
      } catch (err) {
        console.error("[VoxeraVoice] dg turn failed:", err);
        setInterim("Didn't catch that — listening...");
        window.setTimeout(() => setInterim(""), 3000);
      } finally {
        if (runIdRef.current === runId) {
          isProcessingTurnRef.current = false;
          rearmListening(aborted ? 0 : 150); // barge-in => resume mic immediately
        }
      }
    },
    [activeLiveAgent?.id, addCaption, rearmListening, speakWithElevenLabs]
  );
  handleUtteranceRef.current = handleUtterance;

  const connectDeepgram = useCallback(
    async (ctx: AudioContext, stream: MediaStream): Promise<DeepgramStreamClient | null> => {
      const client: DeepgramStreamClient = new DeepgramStreamClient({
        stream,
        ctx,
        agentId: activeLiveAgent?.id,
        startPaused: true,
        onInterim: (t) => setInterim(t),
        onUtterance: (t) => void handleUtteranceRef.current(t),
        onClose: () => {
          if (dgRef.current !== client) return;
          dgRef.current = null;
          vwarn("deepgram WS dropped mid-call -> MediaRecorder fallback");
          if (inCallRef.current && !isProcessingTurnRef.current && !agentSpeakingRef.current) startRecordingCycle();
        },
      });
      try {
        await client.connect();
        return client;
      } catch (e) {
        vwarn("deepgram unavailable, falling back to /api/voice/stt:", e);
        client.stop();
        return null;
      }
    },
    [startRecordingCycle]
  );

  // Mic amplitude loop (~30fps) -> bus + RMS VAD + Barge-In
  useEffect(() => {
    if (!activeLiveAgent) return;
    const bus = busRef.current;
    let raf = 0;
    let last = 0;
    let smooth = 0;

    const loop = (now: number) => {
      raf = requestAnimationFrame(loop);
      if (now - last < 33) return;
      last = now;

      let target = 0;

      if (agentSpeakingRef.current) {
        const t = now / 1000;
        target = 0.25 + Math.abs(Math.sin(t * 7)) * 0.45;
        const micAn = micAnalyserRef.current;
        // No `!isProcessingTurnRef` here: it is true for the whole TTS playback, which is why barge-in never fired.
        if (BARGE_IN_ENABLED && inCallRef.current && micOpenRef.current && micAn) {
          if (bargeRef.current.update(readRms(micAn), now)) {
            vlog("barge-in");
            abortSpeechRef.current?.(); // aborts pending TTS fetches + stops every scheduled chunk
          }
        }
      } else if (analyserRef.current && micOpenRef.current) {
        const rms = readRms(analyserRef.current);
        target = clamp(rms * 5.5, 0, 1);
        const rec = mediaRecorderRef.current;
        if (inCallRef.current && (!rec || rec.state !== "recording")) vadRef.current.observe(rms);
      }

      // VAD runs independently of the visual amplitude branch above.
      {
        const rec = mediaRecorderRef.current;
        const an = analyserRef.current;
        if (
          inCallRef.current &&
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

      smooth += (target - smooth) * 0.35;
      bus.subs.forEach((fn) => fn(smooth));
    };

    raf = requestAnimationFrame(loop);
    return () => cancelAnimationFrame(raf);
  }, [activeLiveAgent]);

  // Spacebar Push-To-Talk
  useEffect(() => {
    if (!inCall) return;
    const onDown = (e: KeyboardEvent) => {
      const target = e.target as HTMLElement | null;
      if (target && (target.tagName === "INPUT" || target.tagName === "TEXTAREA")) return;
      if (e.code === "Space" && !e.repeat) {
        e.preventDefault();
        pttRef.current = true;
        setPtt(true);
        micOpenRef.current = true;
        hasSpokenRef.current = true;
      }
    };
    const onUp = (e: KeyboardEvent) => {
      if (e.code === "Space") {
        e.preventDefault();
        pttRef.current = false;
        setPtt(false);
        micOpenRef.current = !muted;
        if (mediaRecorderRef.current && mediaRecorderRef.current.state === "recording") {
          try {
            mediaRecorderRef.current.stop();
          } catch {}
        }
      }
    };
    window.addEventListener("keydown", onDown);
    window.addEventListener("keyup", onUp);
    return () => {
      window.removeEventListener("keydown", onDown);
      window.removeEventListener("keyup", onUp);
    };
  }, [inCall, muted]);

  // Start Voice Call
  const startCall = async () => {
    const runId = ++runIdRef.current;
    sessionIdRef.current = typeof crypto !== "undefined" && crypto.randomUUID ? crypto.randomUUID() : `sess-${Date.now()}`;
    inCallRef.current = true;
    setInCall(true);
    setCaptions([]);
    micOpenRef.current = true;

    const ctx = ensureAudioCtx();
    if (ctx && ctx.state === "suspended") {
      try {
        await ctx.resume();
      } catch {}
    }

    try {
      if (ctx && navigator.mediaDevices?.getUserMedia) {
        const stream = await navigator.mediaDevices.getUserMedia({
          audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
        });
        if (runIdRef.current !== runId) {
          stream.getTracks().forEach((t) => t.stop());
          return;
        }
        streamRef.current = stream;
        const source = ctx.createMediaStreamSource(stream);
        const analyser = createAnalyserWithSink(ctx);
        source.connect(analyser);

        const micAnalyser = createAnalyserWithSink(ctx);
        source.connect(micAnalyser);
        micAnalyserRef.current = micAnalyser;

        sourceRef.current = source;
        analyserRef.current = analyser;
      }
    } catch (err) {
      console.error("[VoxeraVoice] getUserMedia failed:", err);
      setInterim("Mic unavailable — allow microphone access, or use the text box.");
    }

    if (analyserRef.current) {
      const an = analyserRef.current;
      const samples: number[] = [];
      const until = performance.now() + 350;
      while (performance.now() < until) {
        samples.push(readRms(an));
        await sleep(30);
      }
      if (runIdRef.current !== runId) return;
      vadRef.current.seed(samples);
      vlog("noise calibrated", {
        floor: +vadRef.current.floor.toFixed(4),
        on: +vadRef.current.onThreshold.toFixed(4),
        off: +vadRef.current.offThreshold.toFixed(4),
      });
    }
    callReadyRef.current = false;

    // Deepgram handshake runs in parallel with the greeting (client starts paused: no echo of the greeting).
    const dgReady: Promise<DeepgramStreamClient | null> =
      ctx && streamRef.current ? connectDeepgram(ctx, streamRef.current) : Promise.resolve(null);

    // Initial greeting from the agent
    const personaName = "Aanya";
    const businessName = activeLiveAgent?.domain || activeLiveAgent?.name || "our service";
    const greeting = `Namaste! Main ${personaName} bol rahi hu, ${businessName} se. Kahiye, aaj aapki kya seva kar sakti hu?`;
    addCaption("agent", greeting, 218);
    await speakWithElevenLabs(greeting);

    const dg = await dgReady;
    if (runIdRef.current !== runId) { dg?.stop(); return; }

    callReadyRef.current = true;
    if (dg && dg.isOpen) {
      dgRef.current = dg;
      setSphereState("listening");
      dg.resumeStreaming();
      vlog("stt: deepgram streaming active");
    } else {
      dg?.stop();
      vlog("stt: MediaRecorder + /api/voice/stt fallback active");
      startRecordingCycle();
    }
  };

  // Recorder watchdog: ensures recorder never stays idle/dead after turn 1
  useEffect(() => {
    if (!inCall) return;
    const id = window.setInterval(() => {
      if (dgRef.current) return; // Never fire while Deepgram is active
      if (!inCallRef.current || !callReadyRef.current) return;
      if (isProcessingTurnRef.current || agentSpeakingRef.current) return;
      const rec = mediaRecorderRef.current;
      if (!rec || rec.state === "inactive") {
        vwarn("watchdog: recorder idle, re-arming");
        startRecordingCycle();
      }
    }, 1500);
    return () => window.clearInterval(id);
  }, [inCall, startRecordingCycle]);

  // Send user message through real backend voice turn with fallback
  const sendUserMessage = useCallback(
    async (text: string) => {
      if (!text.trim() || !activeLiveAgent || isProcessingTurnRef.current) return;
      const clean = text.trim();

      if (mediaRecorderRef.current && mediaRecorderRef.current.state !== "inactive") {
        try {
          mediaRecorderRef.current.stop();
        } catch {}
      }

      isProcessingTurnRef.current = true;
      dgRef.current?.pauseStreaming();
      addCaption("user", clean);
      setSphereState("thinking");

      const startTime = Date.now();
      try {
        const res = await sendVoiceTurn(
          {
            agent_id: activeLiveAgent.id,
            session_id: sessionIdRef.current,
            user_message: clean,
          },
          15000
        );
        if (res.committed_order?.public_code) {
          setActiveReceiptOrder(res.committed_order);
        }
        const latency = res.latency_ms || Math.round(Date.now() - startTime);
        setLiveLlmMs(latency);
        const reply = res.agent_reply || res.reply;
        addCaption("agent", reply, latency);

        if (!muted) {
          await speakWithElevenLabs(reply);
        }
      } catch (err) {
        console.error("Modal typed message error:", err);
        setInterim("Didn't catch that — listening...");
        window.setTimeout(() => setInterim(""), 3000);
      } finally {
        isProcessingTurnRef.current = false;
        if (inCallRef.current) {
          rearmListening(150);
        }
      }
    },
    [activeLiveAgent, addCaption, muted, rearmListening, speakWithElevenLabs]
  );

  // Send Typed message
  const handleSendTyped = () => {
    const text = typed.trim();
    if (!text || !inCall) return;
    setTyped("");
    void sendUserMessage(text);
  };

  if (!activeLiveAgent) return null;

  const latestCaption = captions[captions.length - 1];

  return (
    <div
      role="dialog"
      aria-modal="true"
      className={`fixed inset-0 z-50 flex items-center justify-center p-4 transition-opacity ${
        theme === "light" ? "bg-slate-950/45 backdrop-blur-xl" : "bg-black/85 backdrop-blur-2xl"
      }`}
      onClick={(e) => {
        if (refineOpen || launchOpen) return;
        if (modalRef.current && !modalRef.current.contains(e.target as Node)) {
          handleClose();
        }
      }}
    >
      <div
        ref={modalRef}
        className="glass-panel-elevated relative flex w-full max-w-2xl flex-col items-center justify-center p-6 sm:p-9 rounded-[32px] border border-white/10"
        style={{
          boxShadow:
            theme === "light"
              ? "inset 0 1.5px 1px 0 rgba(255, 255, 255, 0.95), inset 0 0 0 1px rgba(15, 23, 42, 0.05), 0 32px 80px -16px rgba(15, 23, 42, 0.2)"
              : "inset 0 1.5px 1px 0 rgba(255, 255, 255, 0.22), inset 0 0 0 1px rgba(255, 255, 255, 0.05), 0 32px 80px -16px rgba(0, 0, 0, 0.95)",
        }}
      >
        {/* Top Action Bar: Refine Agent & Proceed to Launch */}
        <div className="absolute top-5 left-5 flex items-center gap-2 z-30">
          {activeLiveAgent?.id && (
            <button
              type="button"
              onClick={() => setRefineOpen(true)}
              aria-label="Refine Agent"
              className={`flex items-center gap-1.5 px-3 py-1.5 rounded-full text-xs font-medium transition-all ${
                theme === "light"
                  ? "bg-slate-900/5 hover:bg-slate-900/10 text-slate-700 border border-slate-300/60 shadow-sm"
                  : "bg-white/5 hover:bg-white/10 text-zinc-300 border border-white/10 hover:border-white/20 shadow-sm"
              }`}
            >
              <Sparkles className="h-3.5 w-3.5 text-cyan-400" />
              <span>Refine Agent</span>
              {activeVersion !== null && (
                <span className="text-[10px] font-mono px-1.5 py-0.5 rounded-full bg-cyan-500/15 text-cyan-400 border border-cyan-500/30">
                  v{activeVersion}
                </span>
              )}
            </button>
          )}

          {activeLiveAgent?.id && (
            <button
              type="button"
              onClick={() => setLaunchOpen(true)}
              aria-label="Proceed to Launch"
              className={`flex items-center gap-1.5 px-3 py-1.5 rounded-full text-xs font-medium transition-all ${
                theme === "light"
                  ? "bg-slate-900/5 hover:bg-slate-900/10 text-slate-700 border border-slate-300/60 shadow-sm"
                  : "bg-white/5 hover:bg-white/10 text-zinc-300 border border-white/10 hover:border-white/20 shadow-sm"
              }`}
            >
              <Rocket className="h-3.5 w-3.5 text-emerald-400" />
              <span>Proceed to Launch</span>
            </button>
          )}
        </div>

        {/* Close Button */}
        <button
          type="button"
          onClick={handleClose}
          aria-label="Close live session"
          className="absolute top-5 right-5 flex h-8 w-8 items-center justify-center rounded-full text-zinc-400 hover:bg-white/10 hover:text-white transition-colors z-30"
        >
          <X className="h-4 w-4" />
        </button>

        {/* Customer Live Receipt Card */}
        {activeReceiptOrder?.public_code && (
          <div className="absolute top-16 right-5 z-40 max-w-sm w-[calc(100%-2.5rem)] sm:w-80 shadow-2xl animate-in fade-in slide-in-from-top-2 duration-300">
            <CustomerReceiptCard
              publicCode={activeReceiptOrder.public_code}
              initialOrder={activeReceiptOrder}
              onDismiss={() => setActiveReceiptOrder(null)}
            />
          </div>
        )}

        {/* Modal Header */}
        <div className="text-center mb-3">
          <span className="telemetry text-zinc-400">VOICE RUNTIME // LIVE TELEPHONY CONSOLE</span>
          <h3 className="font-display text-xl font-bold text-white tracking-tight sm:text-2xl mt-0.5" style={DISPLAY}>
            {activeLiveAgent.name}
          </h3>
          <p className="text-xs text-zinc-400 truncate max-w-sm mx-auto mt-0.5">
            {activeLiveAgent.domain}
          </p>
        </div>

        {/* Centered Luxury Circular Smoked-Glass Acoustic Dial Container */}
        <div className="relative mx-auto my-3 flex items-center justify-center">
          {/* Backlight Optical Feed */}
          <div
            aria-hidden="true"
            className="pointer-events-none absolute left-1/2 top-1/2 -z-10 -translate-x-1/2 -translate-y-1/2 rounded-full transition-opacity duration-500"
            style={{
              width: "115%",
              height: "115%",
              maxWidth: 380,
              maxHeight: 380,
              background:
                theme === "light"
                  ? "radial-gradient(circle at 50% 50%, rgba(255, 255, 255, 0.9) 0%, rgba(200, 210, 225, 0.3) 45%, transparent 70%)"
                  : "radial-gradient(circle at 50% 50%, rgba(255, 255, 255, 0.10) 0%, rgba(200, 204, 212, 0.04) 45%, transparent 70%)",
              filter: "blur(22px)",
              opacity: inCall ? 0.95 : 0.6,
            }}
          />

          {/* Outer Smoked-Glass Bezel Ring */}
          <div
            className="relative mx-auto flex h-[290px] w-[290px] sm:h-[330px] sm:w-[330px] items-center justify-center rounded-full"
            style={{
              background:
                theme === "light"
                  ? "radial-gradient(circle at 50% 15%, rgba(255, 255, 255, 0.95) 0%, rgba(230, 235, 242, 0.85) 48%, rgba(215, 222, 232, 0.90) 100%)"
                  : "radial-gradient(circle at 50% 15%, rgba(255, 255, 255, 0.085) 0%, rgba(22, 24, 30, 0.44) 48%, rgba(8, 9, 12, 0.72) 100%)",
              WebkitBackdropFilter: "blur(24px) brightness(1.12)",
              backdropFilter: "blur(24px) brightness(1.12)",
              border: theme === "light" ? "1px solid rgba(15, 23, 42, 0.12)" : "1px solid rgba(255, 255, 255, 0.10)",
              borderTopColor: theme === "light" ? "rgba(255, 255, 255, 0.95)" : "rgba(255, 255, 255, 0.28)",
              boxShadow:
                theme === "light"
                  ? "inset 0 1.5px 1px rgba(255, 255, 255, 0.95), inset 0 -2px 6px rgba(15, 23, 42, 0.06), 0 32px 80px -16px rgba(15, 23, 42, 0.15)"
                  : "inset 0 1.5px 1px rgba(255, 255, 255, 0.22), inset 0 -2px 6px rgba(0, 0, 0, 0.65), 0 32px 80px -16px rgba(0, 0, 0, 0.85)",
            }}
          >
            {/* Secondary hairline ring */}
            <div className={`pointer-events-none absolute inset-[8px] rounded-full border ${theme === "light" ? "border-black/[0.05]" : "border-white/[0.06]"}`} />

            {/* 360° Radial Audio Equalizer Canvas */}
            <RadialAudioTicks bus={busRef.current} state={sphereState} />

            {/* Inner Recessed Obsidian Lens Well (STRICT PRESERVATION LOCK: Deep obsidian #07080C in both themes) */}
            <div
              className="acoustic-inner-lens pointer-events-none absolute inset-[48px] sm:inset-[54px] flex items-center justify-center overflow-hidden rounded-full"
              data-lens="dark"
              style={{
                background: "radial-gradient(circle at 50% 50%, #151821 0%, #07080C 85%)",
                border: "1px solid rgba(255, 255, 255, 0.08)",
                boxShadow: "inset 0 4px 20px rgba(0, 0, 0, 0.7)",
              }}
            >
              <SphereStage state={sphereState} size={195} bus={busRef.current} />
            </div>

            {/* Top Inner Arc: Agent Name */}
            <span
              className={`pointer-events-none absolute left-1/2 top-[18px] z-20 -translate-x-1/2 select-none text-[14px] font-medium tracking-[0.03em] sm:text-[15px] ${
                theme === "light"
                  ? "text-slate-800 drop-shadow-sm"
                  : "text-zinc-100 drop-shadow-[0_1px_8px_rgba(0,0,0,0.8)]"
              }`}
              style={DISPLAY}
            >
              {activeLiveAgent.name}
            </span>

            {/* Bottom-Docked Action Pills inside circular bezel */}
            <div className="absolute bottom-[30px] sm:bottom-[34px] left-1/2 z-30 flex -translate-x-1/2 items-center gap-2.5">
              {/* Start / End Call */}
              <button
                type="button"
                data-magnetic
                onClick={inCall ? stopAll : startCall}
                className={`flex cursor-pointer select-none items-center gap-2 rounded-full px-4 py-2 text-xs font-semibold transition-all duration-200 ${
                  inCall
                    ? "bg-red-500 text-white shadow-[0_0_20px_rgba(239,68,68,0.5)] hover:bg-red-600"
                    : "btn-white shadow-[0_0_24px_rgba(255,255,255,0.4)]"
                }`}
              >
                {inCall ? <PhoneOff className="h-3 w-3" /> : <Phone className="h-3 w-3 fill-current" />}
                <span>{inCall ? "End Call" : "Start Call"}</span>
              </button>

              {/* Mute Pill */}
              {inCall && (
                <button
                  type="button"
                  data-magnetic
                  onClick={() => {
                    const next = !muted;
                    setMuted(next);
                    micOpenRef.current = !next;
                    const dg = dgRef.current;
                    if (dg) {
                      if (next) dg.pauseStreaming();
                      else if (!isProcessingTurnRef.current && !agentSpeakingRef.current) dg.resumeStreaming();
                    }
                  }}
                  className={`flex cursor-pointer select-none items-center gap-1.5 rounded-full border px-3 py-2 text-xs font-medium backdrop-blur-md transition-all ${
                    muted
                      ? theme === "light"
                        ? "bg-slate-900 text-white border-slate-900"
                        : "bg-white text-black border-white"
                      : theme === "light"
                      ? "border-slate-300 bg-white/70 text-slate-800 hover:bg-white/90"
                      : "border-white/15 bg-white/[0.08] text-zinc-200 hover:bg-white/[0.15]"
                  }`}
                >
                  {muted ? <MicOff className="h-3 w-3" /> : <Mic className="h-3 w-3" />}
                  <span>{muted ? "Unmute" : "Mute"}</span>
                </button>
              )}
            </div>
          </div>
        </div>

        {/* Floating Smoked-Glass Live Caption Card below Dial */}
        <div className="w-full mt-3">
          <div className="glass-nav flex flex-col gap-2 p-4 sm:p-5 rounded-2xl">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-2">
                <span
                  className={`h-2 w-2 rounded-full ${
                    inCall ? "bg-emerald-400 animate-pulse" : "bg-zinc-500"
                  }`}
                />
                <span className="telemetry text-zinc-300">
                  {inCall
                    ? agentSpeakingRef.current
                      ? `${activeLiveAgent.name} (Speaking)`
                      : "Listening · Speak naturally or hold Spacebar"
                    : "Call Disconnected"}
                </span>
              </div>

              {latestCaption?.latency && (
                <span className="text-[10px] text-zinc-400 font-mono" style={MONO}>
                  · {latestCaption.latency}ms
                </span>
              )}
            </div>

            <p className="text-xs sm:text-[13px] text-zinc-100 leading-relaxed min-h-[40px]">
              {interim ? (
                <span className="italic text-zinc-400">{interim}</span>
              ) : latestCaption ? (
                latestCaption.text
              ) : (
                "Click “Start Call” or hold Spacebar to begin speaking with your verified voice agent."
              )}
            </p>
          </div>
        </div>

        {/* Sleek Single-Line Recessed Etched-Glass Text Fallback Bar Anchored at Bottom */}
        {inCall && (
          <div className="w-full mt-3">
            <div className="glass-input-etched flex h-11 w-full items-center justify-between rounded-full pl-5 pr-1.5 focus-within:ring-1 focus-within:ring-white/30">
              <input
                type="text"
                value={typed}
                onChange={(e) => setTyped(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") handleSendTyped();
                }}
                placeholder={`Type a message to ${activeLiveAgent.name}...`}
                className="h-full min-w-0 flex-1 bg-transparent text-xs text-white outline-none placeholder:text-zinc-500"
              />
              <button
                type="button"
                onClick={handleSendTyped}
                className="btn-white flex h-8 w-8 items-center justify-center rounded-full"
                aria-label="Send message"
              >
                <Send className="h-3.5 w-3.5" />
              </button>
            </div>
          </div>
        )}

        {/* Developer Mode Engineering Telemetry HUD */}
        {mode === "developer" && (
          <div
            className="glass-pill mt-4 flex w-full flex-wrap items-center justify-between gap-x-3 gap-y-1 px-4 py-2 text-[10px] tracking-[0.14em] text-zinc-400"
            style={MONO}
          >
            <div className="flex flex-wrap items-center gap-2">
              <span>STT: {liveSttMs}MS</span>
              <span aria-hidden="true" className="text-zinc-600">·</span>
              <span>LLM (GROQ 20B): {liveLlmMs}MS</span>
              <span aria-hidden="true" className="text-zinc-600">·</span>
              <span>TTS: {liveTtsMs}MS</span>
              <span aria-hidden="true" className="text-zinc-600">·</span>
              <span>REDIS CTX: {Math.min(8, captions.length)}/8 TURNS</span>
            </div>
            <div className="flex items-center gap-2">
              <span className="text-zinc-500">SUMMARY:</span>
              <span className={captions.length > 4 ? "text-emerald-400 font-semibold" : "text-zinc-400"}>
                {captions.length > 4 ? "ACTIVE" : "IDLE"}
              </span>
            </div>
          </div>
        )}
      </div>

      {/* Refine Agent Drawer */}
      {activeLiveAgent?.id && (
        <RefineChatDrawer
          isOpen={refineOpen}
          onClose={() => setRefineOpen(false)}
          agentId={activeLiveAgent.id}
          agentName={activeLiveAgent.name}
          onRefined={(newVersion) => setActiveVersion(newVersion)}
        />
      )}

      {/* Proceed to Launch Modal */}
      {activeLiveAgent?.id && (
        <ProceedToLaunchModal
          isOpen={launchOpen}
          onClose={() => setLaunchOpen(false)}
          agentId={activeLiveAgent.id}
          agentName={activeLiveAgent.name}
          businessType={activeLiveAgent.domain || "general"}
        />
      )}
    </div>
  );
};

export default AgentLiveSessionModal;
