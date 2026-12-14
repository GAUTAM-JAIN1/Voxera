"use client";

import React, { memo, useCallback, useEffect, useRef, useState } from "react";
import { ArrowRight, ChevronDown, FileText, Loader2, Mic, SlidersHorizontal, Square, Upload, X } from "lucide-react";
import {
  PDF_PREVIEW_PREFIX,
  useVoxeraStore,
  type Language,
  type Tone,
} from "@/store/useVoxeraStore";
import { parseCatalogFile, parseMultipleCatalogFiles, transcribeAudio } from "@/lib/api";
import { useReveal } from "@/components/Reveal";

/* ═════════════════════════════════════════════════════════════
   Helpers
   ═════════════════════════════════════════════════════════════ */
const DISPLAY: React.CSSProperties = { fontFamily: "var(--font-display, var(--font-sans))" };
const MONO: React.CSSProperties = {
  fontFamily: "var(--font-mono), 'JetBrains Mono', ui-monospace, monospace",
};

const TYPEWRITER_PHRASES = [
  "Sharma Sanitary & Bathware — answer Jaquar fittings prices, bulk plumber rates & stock...",
  "College admission desk — handle B.Tech eligibility, hostel fees & counselling dates...",
  "24/7 local bike breakdown dispatch — collect live location, bike model & quote towing rate...",
];

const QUICK_FILLS: Array<{ label: string; prompt: string }> = [
  {
    label: "Sharma Sanitary & Bathware",
    prompt:
      "Sharma Sanitary & Bathware, Jaipur. Wholesale and retail sanitaryware.\nProducts: CPVC Pipes (Rs 120/m), Brass Bib Cock (Rs 450), Kohler Ceramic Basin (Rs 3,200), Jaquar Shower Head (Rs 1,850).\nPolicies: 18% GST invoice on every order. Free delivery above Rs 5,000 within Jaipur. No verbal discounts on branded fixtures. Open 9 AM to 8 PM, Monday to Saturday.",
  },
  {
    label: "YMCA College Admission Desk",
    prompt:
      "YMCA College Admission Desk. B.Tech and M.Tech admissions for the 2026-27 session.\nPrograms: Computer Engineering (Annual Fee Rs 1,80,000), Mechanical Engineering (Annual Fee Rs 1,40,000), Data Science (Annual Fee Rs 2,00,000).\nPolicies: Application fee Rs 1,500 is non-refundable. Hostel fee Rs 65,000/year. Send callers to the online counseling portal for seat booking. No spot cash admissions.",
  },
  {
    label: "Apex Freight Dispatch",
    prompt:
      "Apex Freight Dispatch. Interstate FTL and parcel logistics.\nFleet: 14ft Canter (Rs 42/km), 22ft Container (Rs 68/km), 32ft Multi-Axle (Rs 95/km).\nPolicies: e-Way bill and GST verification before dispatch. 50% advance on loading, 50% on digital proof of delivery. Tolls and driver night-halt charged at actuals.",
  },
];

const TONE_OPTIONS: Array<{ value: Tone; label: string }> = [
  { value: "professional", label: "Professional" },
  { value: "friendly", label: "Friendly" },
  { value: "concise", label: "Concise" },
];

const LANGUAGE_OPTIONS: Array<{ value: Language; label: string }> = [
  { value: "hinglish", label: "Hinglish" },
  { value: "english", label: "English" },
  { value: "hindi", label: "Hindi" },
];

const RECOG_LANG: Record<Language, string> = {
  english: "en-IN",
  hinglish: "en-IN",
  hindi: "hi-IN",
};

const MAX_FILE_BYTES = 5 * 1024 * 1024;
const TEXT_CAP = 24000;

const joinText = (base: string, addition: string) => {
  const add = addition.trim();
  if (!add) return base;
  if (!base) return add;
  return /\s$/.test(base) ? base + add : `${base} ${add}`;
};

/* ═════════════════════════════════════════════════════════════
   Liquid silver ribbon along the bar's bottom edge.
   Eases in/out with the mic; every recognition result adds a pulse.
   ═════════════════════════════════════════════════════════════ */
const LiquidRibbon = memo(function LiquidRibbon({
  active,
  pulseRef,
}: {
  active: boolean;
  pulseRef: React.MutableRefObject<number>;
}) {
  const ref = useRef<HTMLCanvasElement | null>(null);
  const activeRef = useRef(active);

  useEffect(() => {
    activeRef.current = active;
  }, [active]);

  useEffect(() => {
    const cv = ref.current;
    if (!cv) return;
    const ctx = cv.getContext("2d");
    if (!ctx) return;

    const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    let raf = 0;
    let level = 0;
    let t = 0;
    let last = performance.now();

    const frame = (now: number) => {
      raf = requestAnimationFrame(frame);
      const dt = Math.min(0.05, (now - last) / 1000);
      last = now;
      t += dt * (reduce ? 0.3 : 1);

      const target = activeRef.current ? 1 : 0;
      level += (target - level) * (1 - Math.exp(-dt * (target ? 6 : 4)));
      pulseRef.current *= Math.exp(-dt * 5);

      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const w = cv.clientWidth;
      const h = cv.clientHeight;
      if (!w || !h) return;
      if (cv.width !== Math.round(w * dpr) || cv.height !== Math.round(h * dpr)) {
        cv.width = Math.round(w * dpr);
        cv.height = Math.round(h * dpr);
      }
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, w, h);
      if (level < 0.01) return;

      const energy = level * (0.32 + 0.68 * Math.min(1, pulseRef.current) + 0.1 * Math.sin(t * 3));
      const layers = [
        { f1: 0.011, s1: 1.7, f2: 0.023, s2: 2.6, a: 0.34, base: 0.62, alpha: 0.5 },
        { f1: 0.014, s1: -2.1, f2: 0.031, s2: 1.9, a: 0.26, base: 0.68, alpha: 0.32 },
        { f1: 0.009, s1: 1.2, f2: 0.02, s2: -2.8, a: 0.2, base: 0.74, alpha: 0.2 },
      ];

      for (const L of layers) {
        const amp = h * L.a * energy;
        const grad = ctx.createLinearGradient(0, 0, w, 0);
        grad.addColorStop(0, "rgba(200,204,212,0)");
        grad.addColorStop(0.3, `rgba(200,204,212,${L.alpha})`);
        grad.addColorStop(0.7, `rgba(250,250,250,${L.alpha + 0.12})`);
        grad.addColorStop(1, "rgba(200,204,212,0)");

        ctx.beginPath();
        ctx.moveTo(0, h);
        for (let x = 0; x <= w; x += 4) {
          const env = Math.sin((Math.PI * x) / w);
          const y =
            h * L.base +
            (Math.sin(x * L.f1 * 6 + t * L.s1) + 0.6 * Math.sin(x * L.f2 * 6 - t * L.s2)) * amp * env;
          ctx.lineTo(x, y);
        }
        ctx.lineTo(w, h);
        ctx.closePath();
        ctx.fillStyle = grad;
        ctx.globalAlpha = 0.5;
        ctx.fill();

        ctx.globalAlpha = 1;
        ctx.lineWidth = 1.2;
        ctx.strokeStyle = grad;
        ctx.beginPath();
        for (let x = 0; x <= w; x += 4) {
          const env = Math.sin((Math.PI * x) / w);
          const y =
            h * L.base +
            (Math.sin(x * L.f1 * 6 + t * L.s1) + 0.6 * Math.sin(x * L.f2 * 6 - t * L.s2)) * amp * env;
          if (x === 0) ctx.moveTo(x, y);
          else ctx.lineTo(x, y);
        }
        ctx.stroke();
      }
    };

    raf = requestAnimationFrame(frame);
    return () => cancelAnimationFrame(raf);
  }, [pulseRef]);

  return (
    <canvas
      ref={ref}
      aria-hidden="true"
      className="pointer-events-none absolute inset-x-0 bottom-0 z-0 h-14 w-full"
      style={{
        WebkitMaskImage: "linear-gradient(to top, #000 35%, transparent)",
        maskImage: "linear-gradient(to top, #000 35%, transparent)",
      }}
    />
  );
});

/* ═════════════════════════════════════════════════════════════
   Compact pill select
   ═════════════════════════════════════════════════════════════ */
interface PillSelectProps<T extends string> {
  label: string;
  value: T;
  options: Array<{ value: T; label: string }>;
  onChange: (value: T) => void;
}

function PillSelect<T extends string>({ label, value, options, onChange }: PillSelectProps<T>) {
  return (
    <label className="hover-glow glass-pill relative flex h-9 cursor-pointer items-center gap-1.5 pl-3 pr-2.5 transition-colors hover:bg-white/[0.09]">
      <span className="telemetry text-[9px] text-zinc-400">{label}</span>
      <select
        value={value}
        onChange={(e) => onChange(e.target.value as T)}
        aria-label={label}
        className="cursor-pointer appearance-none bg-transparent pr-4 text-xs font-medium text-[var(--text-primary)] outline-none [&>option]:bg-[#141519] [&>option]:text-zinc-100"
      >
        {options.map((o) => (
          <option key={o.value} value={o.value}>
            {o.label}
          </option>
        ))}
      </select>
      <ChevronDown className="pointer-events-none absolute right-2 h-3 w-3 text-zinc-500" />
    </label>
  );
}

/* ═════════════════════════════════════════════════════════════
   Component
   ═════════════════════════════════════════════════════════════ */
export const PromptCommandDeck: React.FC = () => {
  const mode = useVoxeraStore((s) => s.mode);
  const promptText = useVoxeraStore((s) => s.promptText);
  const setPromptText = useVoxeraStore((s) => s.setPromptText);
  const uploadedFiles = useVoxeraStore((s) => s.uploadedFiles);
  const addUploadedFiles = useVoxeraStore((s) => s.addUploadedFiles);
  const removeUploadedFile = useVoxeraStore((s) => s.removeUploadedFile);
  const updateUploadedFileDocType = useVoxeraStore((s) => s.updateUploadedFileDocType);
  const personaConfig = useVoxeraStore((s) => s.personaConfig);
  const setPersonaConfig = useVoxeraStore((s) => s.setPersonaConfig);
  const resetPersonaConfig = useVoxeraStore((s) => s.resetPersonaConfig);
  const tone = useVoxeraStore((s) => s.tone);
  const setTone = useVoxeraStore((s) => s.setTone);
  const language = useVoxeraStore((s) => s.language);
  const setLanguage = useVoxeraStore((s) => s.setLanguage);
  const isBuilding = useVoxeraStore((s) => s.isBuilding);
  const startBuildAndCombat = useVoxeraStore((s) => s.startBuildAndCombat);

  const [typewriterText, setTypewriterText] = useState("");
  const [isFocused, setIsFocused] = useState(false);
  const [supported, setSupported] = useState(true);
  const [listening, setListening] = useState(false);
  const [dictationError, setDictationError] = useState<string | null>(null);
  const [fileError, setFileError] = useState<string | null>(null);
  const [dragOver, setDragOver] = useState(false);
  const [isParsingCatalog, setIsParsingCatalog] = useState(false);
  const [personaOpen, setPersonaOpen] = useState(false);

  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const pulseRef = useRef(0);

  const bridgeReveal = useReveal<HTMLDivElement>({ delay: 0, y: 44 });
  const barReveal = useReveal<HTMLDivElement>({ delay: 120, y: 56, scale: 0.96 });
  const chipsReveal = useReveal<HTMLDivElement>({ delay: 260, y: 24 });

  /* MediaRecorder dictation refs */
  const [isTranscribing, setIsTranscribing] = useState(false);
  const mediaRecorderRef = useRef<MediaRecorder | null>(null);
  const streamRef = useRef<MediaStream | null>(null);
  const chunksRef = useRef<Blob[]>([]);

  useEffect(() => {
    setSupported(typeof navigator !== "undefined" && !!navigator.mediaDevices?.getUserMedia);
  }, []);

  useEffect(() => {
    if (isFocused || promptText.length > 0) {
      setTypewriterText("");
      return;
    }

    let phraseIdx = 0;
    let charIdx = 0;
    let isDeleting = false;
    let timeoutId: number | null = null;

    const tick = () => {
      const currentPhrase = TYPEWRITER_PHRASES[phraseIdx];

      if (!isDeleting) {
        charIdx++;
        setTypewriterText(currentPhrase.slice(0, charIdx));

        if (charIdx >= currentPhrase.length) {
          isDeleting = true;
          timeoutId = window.setTimeout(tick, 2200);
          return;
        }
        timeoutId = window.setTimeout(tick, 45);
      } else {
        charIdx--;
        setTypewriterText(currentPhrase.slice(0, charIdx));

        if (charIdx <= 0) {
          isDeleting = false;
          phraseIdx = (phraseIdx + 1) % TYPEWRITER_PHRASES.length;
          timeoutId = window.setTimeout(tick, 300);
          return;
        }
        timeoutId = window.setTimeout(tick, 22);
      }
    };

    timeoutId = window.setTimeout(tick, 400);

    return () => {
      if (timeoutId !== null) window.clearTimeout(timeoutId);
    };
  }, [isFocused, promptText]);

  useEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(Math.max(el.scrollHeight, 96), 380)}px`;
  }, [promptText]);

  /* ── Dictation engine via Deepgram REST STT ── */
  const startRecording = async () => {
    if (!supported) return;
    setDictationError(null);
    try {
      if (!navigator.mediaDevices?.getUserMedia) {
        setDictationError("MICROPHONE NOT SUPPORTED");
        return;
      }
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      streamRef.current = stream;

      const mime =
        typeof MediaRecorder !== "undefined" && MediaRecorder.isTypeSupported("audio/webm;codecs=opus")
          ? "audio/webm;codecs=opus"
          : "audio/webm";

      const mr = new MediaRecorder(stream, { mimeType: mime });
      chunksRef.current = [];
      mr.ondataavailable = (e) => {
        if (e.data && e.data.size > 0) chunksRef.current.push(e.data);
      };

      mr.onstop = async () => {
        stream.getTracks().forEach((t) => t.stop());
        streamRef.current = null;
        if (chunksRef.current.length === 0) return;

        const audioBlob = new Blob(chunksRef.current, { type: mime });
        chunksRef.current = [];
        if (audioBlob.size < 500) return;

        setIsTranscribing(true);
        try {
          const res = await transcribeAudio(audioBlob);
          const transcript = (res.transcript || "").trim();
          if (transcript) {
            setPromptText(joinText(useVoxeraStore.getState().promptText, transcript));
          }
        } catch (err) {
          console.error("Dictation failed:", err);
          setDictationError("VOICE TRANSCRIBE FAILED · TRY AGAIN");
        } finally {
          setIsTranscribing(false);
        }
      };

      mr.start(250);
      mediaRecorderRef.current = mr;
      setListening(true);
    } catch {
      setDictationError("MICROPHONE ACCESS DENIED");
      setListening(false);
    }
  };

  const stopRecording = () => {
    setListening(false);
    if (mediaRecorderRef.current && mediaRecorderRef.current.state !== "inactive") {
      try {
        mediaRecorderRef.current.stop();
      } catch {}
    }
    mediaRecorderRef.current = null;
  };

  useEffect(() => {
    return () => {
      if (mediaRecorderRef.current && mediaRecorderRef.current.state !== "inactive") {
        try {
          mediaRecorderRef.current.stop();
        } catch {}
      }
      streamRef.current?.getTracks().forEach((t) => t.stop());
    };
  }, []);

  /* ── Text edits ── */
  const handleChange = (e: React.ChangeEvent<HTMLTextAreaElement>) => {
    setPromptText(e.target.value);
  };

  /* ── Multi-file ingestion ── */
  const inferDocType = (filename: string): "catalog" | "policy" | "faq" | "general" => {
    const low = filename.toLowerCase();
    if (low.includes("faq")) return "faq";
    if (low.includes("policy") || low.includes("rule") || low.includes("terms")) return "policy";
    if (low.includes("menu") || low.includes("catalog") || low.includes("price") || low.endsWith(".csv")) return "catalog";
    return "general";
  };

  const ingestFiles = async (fileList: FileList | File[]) => {
    const files = Array.from(fileList);
    if (files.length === 0) return;
    setFileError(null);
    for (const file of files) {
      const ext = file.name.split(".").pop()?.toLowerCase() ?? "";
      if (!["pdf", "txt", "md", "csv"].includes(ext)) {
        setFileError("UNSUPPORTED FILE · USE PDF / TXT / MD / CSV");
        return;
      }
      if (file.size > MAX_FILE_BYTES) {
        setFileError(`FILE TOO LARGE (${file.name}) · MAX 5 MB`);
        return;
      }
    }
    setIsParsingCatalog(true);
    try {
      const parsedList =
        files.length === 1 ? [await parseCatalogFile(files[0])] : await parseMultipleCatalogFiles(files);
      addUploadedFiles(
        parsedList.map((parsed) => ({
          name: parsed.filename,
          sizeKB: parsed.size_kb,
          contentPreview: parsed.preview,
          extractedText: parsed.extracted_text,
          charCount: parsed.char_count,
          docType: inferDocType(parsed.filename),
          visionFallback: parsed.vision_fallback,
        }))
      );
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : "COULD NOT PARSE DOCUMENTS";
      setFileError(msg.toUpperCase());
    } finally {
      setIsParsingCatalog(false);
    }
  };

  const onFileInput = (e: React.ChangeEvent<HTMLInputElement>) => {
    const files = e.target.files;
    if (files && files.length > 0) void ingestFiles(files);
    e.target.value = "";
  };

  const onDrop = (e: React.DragEvent<HTMLDivElement>) => {
    e.preventDefault();
    setDragOver(false);
    const files = e.dataTransfer.files;
    if (files && files.length > 0) void ingestFiles(files);
  };

  /* ── Build ── */
  const canBuild = (promptText.trim().length > 0 || uploadedFiles.length > 0) && !isBuilding;

  const handleBuild = () => {
    if (!canBuild) return;
    if (listening) stopRecording();
    void startBuildAndCombat();
    window.scrollTo({ top: 0, behavior: "smooth" });
  };

  const onKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
      e.preventDefault();
      handleBuild();
    }
  };

  const applyQuickFill = (prompt: string) => {
    if (listening) stopRecording();
    setPromptText(prompt);
    textareaRef.current?.focus();
  };

  /* ═══════════════════════ Render ═══════════════════════ */
  return (
    <div className="relative w-full">
      <style>{`
        @keyframes vx-eq { 0%, 100% { transform: scaleY(0.25); } 50% { transform: scaleY(1); } }
        .vx-eq-bar { transform-origin: bottom; animation: vx-eq 900ms ease-in-out infinite; }
        @media (prefers-reduced-motion: reduce) { .vx-eq-bar { animation: none; transform: scaleY(0.6); } }
      `}</style>

      {/* Editorial header */}
      <div ref={bridgeReveal.ref} style={bridgeReveal.style} className="flex flex-col items-start text-left">
        <h2
          className="font-display text-2xl font-bold tracking-tight text-[var(--text-primary)] sm:text-3xl lg:text-[34px] leading-tight"
          style={{ ...DISPLAY, letterSpacing: "-0.03em" }}
        >
          Want to build your own agent?
        </h2>
      </div>

      {/* Unified command bar.
          Outer node = silver rim sweep (+ radius). Inner node = frosted glass. */}
      <div
        ref={barReveal.ref}
        className="silver-border-sweep mt-6"
        style={{ "--r": "28px", ...barReveal.style } as React.CSSProperties}
        data-active={listening ? "true" : undefined}
        onDragOver={(e) => {
          e.preventDefault();
          setDragOver(true);
        }}
        onDragLeave={() => setDragOver(false)}
        onDrop={onDrop}
      >
        <div className="glass-panel-elevated">
          <LiquidRibbon active={listening} pulseRef={pulseRef} />

          <div className="relative z-10 px-5 pt-5 pb-3 sm:px-7 sm:pt-6">
            {/* Header row: ONLY shown if live dictation is active */}
            {listening && (
              <div className="mb-3 flex min-h-[20px] items-center gap-3" aria-live="polite">
                <div className="flex h-4 items-end gap-[3px]" aria-hidden="true">
                  {[0, 1, 2, 3, 4].map((i) => (
                    <span
                      key={i}
                      className="vx-eq-bar block h-full w-[3px] rounded-full"
                      style={{
                        animationDelay: `${i * 120}ms`,
                        animationDuration: `${780 + i * 90}ms`,
                        background: "linear-gradient(180deg, #FAFAFA, #6a6f79)",
                      }}
                    />
                  ))}
                </div>
                <span className="text-[10px] tracking-[0.16em] text-[#C8CCD4]" style={MONO}>
                  LISTENING · PAUSE ANYTIME · CLICK TO STOP
                </span>
              </div>
            )}

            <textarea
              ref={textareaRef}
              value={promptText}
              onChange={handleChange}
              onKeyDown={onKeyDown}
              onFocus={() => setIsFocused(true)}
              onBlur={() => setIsFocused(false)}
              rows={4}
              placeholder={isFocused ? "Describe the voice agent you want to build..." : typewriterText || "Describe any business rules, catalog prices, or service guidelines..."}
              aria-label="Describe the voice agent you want to build"
              className="block w-full resize-none bg-transparent text-[15px] leading-relaxed text-[var(--text-primary)] outline-none placeholder:text-[var(--text-muted)] sm:text-base"
              style={{ minHeight: 116, maxHeight: 380 }}
            />

            {/* Attached catalog & policy/FAQ document chips */}
            {uploadedFiles.length > 0 && (
              <div className="mt-3 flex flex-wrap gap-2">
                {uploadedFiles.map((f) => (
                  <div key={f.name} className="glass-pill flex max-w-full items-center gap-2 py-1 pl-3 pr-1.5">
                    <FileText className="h-3.5 w-3.5 shrink-0 text-[#C8CCD4]" />
                    <span className="max-w-[160px] truncate text-xs text-zinc-100 sm:max-w-[240px]">{f.name}</span>
                    <select
                      value={f.docType || "general"}
                      onChange={(e) =>
                        updateUploadedFileDocType(
                          f.name,
                          e.target.value as "catalog" | "policy" | "faq" | "general"
                        )
                      }
                      aria-label={`Document type for ${f.name}`}
                      className="cursor-pointer rounded bg-white/[0.06] px-1.5 py-0.5 text-[10px] text-zinc-300 outline-none [&>option]:bg-[#141519]"
                    >
                      <option value="catalog">Catalog</option>
                      <option value="policy">Policy</option>
                      <option value="faq">FAQ</option>
                      <option value="general">Doc</option>
                    </select>
                    <span className="shrink-0 text-[10px] tracking-[0.08em] text-zinc-500" style={MONO}>
                      {f.sizeKB} KB{f.visionFallback ? " · OCR" : ""}
                    </span>
                    <button
                      type="button"
                      onClick={() => removeUploadedFile(f.name)}
                      aria-label={`Remove ${f.name}`}
                      className="flex h-5 w-5 shrink-0 items-center justify-center rounded-full text-zinc-400 outline-none transition-colors hover:bg-white/10 hover:text-white focus-visible:ring-2 focus-visible:ring-white/40"
                    >
                      <X className="h-3 w-3" />
                    </button>
                  </div>
                ))}
              </div>
            )}

            {/* Collapsible Owner Persona Controls */}
            {personaOpen && (
              <div className="mt-3 rounded-xl border border-white/[0.08] bg-white/[0.03] p-3 text-xs">
                <div className="flex flex-wrap items-center justify-between gap-2 pb-2 border-b border-white/[0.06]">
                  <span className="telemetry text-[10px] text-zinc-300">OWNER PERSONA CONTROLS</span>
                  <div className="flex items-center gap-1.5">
                    <button
                      type="button"
                      onClick={resetPersonaConfig}
                      className={`rounded-full px-2.5 py-0.5 text-[10px] transition-colors ${
                        personaConfig.mode === "default"
                          ? "bg-white text-zinc-900 font-semibold"
                          : "bg-white/[0.06] text-zinc-400 hover:text-zinc-200"
                      }`}
                    >
                      Default (Balanced)
                    </button>
                    <button
                      type="button"
                      onClick={() => setPersonaConfig({ mode: "custom" })}
                      className={`rounded-full px-2.5 py-0.5 text-[10px] transition-colors ${
                        personaConfig.mode === "custom"
                          ? "bg-white text-zinc-900 font-semibold"
                          : "bg-white/[0.06] text-zinc-400 hover:text-zinc-200"
                      }`}
                    >
                      Custom
                    </button>
                  </div>
                </div>
                <div className="mt-2.5 grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
                  <label className="flex flex-col gap-1">
                    <span className="text-[10px] text-zinc-400">
                      Calmness ({Math.round(personaConfig.calmness * 100)}%)
                    </span>
                    <input
                      type="range"
                      min={0}
                      max={1}
                      step={0.05}
                      value={personaConfig.calmness}
                      onChange={(e) =>
                        setPersonaConfig({ mode: "custom", calmness: parseFloat(e.target.value) })
                      }
                      className="accent-zinc-200"
                    />
                  </label>
                  <label className="flex flex-col gap-1">
                    <span className="text-[10px] text-zinc-400">
                      Confidence ({Math.round(personaConfig.confidence * 100)}%)
                    </span>
                    <input
                      type="range"
                      min={0}
                      max={1}
                      step={0.05}
                      value={personaConfig.confidence}
                      onChange={(e) =>
                        setPersonaConfig({ mode: "custom", confidence: parseFloat(e.target.value) })
                      }
                      className="accent-zinc-200"
                    />
                  </label>
                  <label className="flex flex-col gap-1">
                    <span className="text-[10px] text-zinc-400">Voice</span>
                    <select
                      value={personaConfig.voice_id}
                      onChange={(e) => setPersonaConfig({ mode: "custom", voice_id: e.target.value })}
                      className="rounded-lg border border-white/[0.08] bg-[#141519] px-2 py-1 text-xs text-zinc-200 outline-none"
                    >
                      <option value="">Default (Swara Hinglish)</option>
                      <option value="hi-IN-SwaraNeural">hi-IN-SwaraNeural (Female)</option>
                      <option value="hi-IN-MadhurNeural">hi-IN-MadhurNeural (Male)</option>
                      <option value="en-IN-NeerjaNeural">en-IN-NeerjaNeural (Female)</option>
                      <option value="en-IN-PrabhatNeural">en-IN-PrabhatNeural (Male)</option>
                    </select>
                  </label>
                  <label className="flex flex-col gap-1">
                    <span className="text-[10px] text-zinc-400">Speaking Rate</span>
                    <select
                      value={personaConfig.speaking_rate}
                      onChange={(e) => setPersonaConfig({ mode: "custom", speaking_rate: e.target.value })}
                      className="rounded-lg border border-white/[0.08] bg-[#141519] px-2 py-1 text-xs text-zinc-200 outline-none"
                    >
                      <option value="">Default (+12%)</option>
                      <option value="-5%">Calm (-5%)</option>
                      <option value="+0%">Measured (+0%)</option>
                      <option value="+18%">Brisk (+18%)</option>
                    </select>
                  </label>
                </div>
              </div>
            )}

            {(fileError || dictationError) && (
              <p className="mt-3 text-[10px] tracking-[0.14em] text-zinc-400" style={MONO} role="status">
                {fileError ?? dictationError}
              </p>
            )}
          </div>

          {/* Single toolbar row */}
          <div
            className={`relative z-10 flex flex-wrap items-center justify-between gap-2.5 border-t px-4 py-3 transition-colors sm:px-5 ${
              dragOver ? "border-[#C8CCD4]/60 bg-white/[0.04]" : "border-white/[0.07]"
            }`}
          >
            {/* Left: Mic pill + Upload pill */}
            <div className="flex shrink-0 items-center gap-2">
              <button
                type="button"
                onClick={listening ? stopRecording : startRecording}
                disabled={!supported || isTranscribing}
                aria-pressed={listening}
                aria-label={listening ? "Stop voice dictation" : "Start voice dictation"}
                title={supported ? undefined : "Voice dictation is not supported in this browser"}
                className={`h-9 gap-1.5 px-3.5 text-xs ${listening ? "btn-white" : "btn-glass font-medium"}`}
              >
                {isTranscribing ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin text-zinc-400" />
                ) : listening ? (
                  <Square className="h-3.5 w-3.5" />
                ) : (
                  <Mic className="h-3.5 w-3.5" />
                )}
                <span>
                  {isTranscribing
                    ? "Transcribing…"
                    : listening
                    ? "Stop"
                    : supported
                    ? "Dictate"
                    : "Mic n/a"}
                </span>
              </button>

              <input
                ref={fileInputRef}
                type="file"
                multiple
                accept=".pdf,.txt,.md,.csv"
                onChange={onFileInput}
                className="hidden"
                aria-label="Upload catalog or policy documents"
              />
              <button
                type="button"
                disabled={isParsingCatalog}
                onClick={() => fileInputRef.current?.click()}
                className="btn-glass h-9 gap-1.5 px-3.5 text-xs font-medium"
              >
                {isParsingCatalog ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin text-zinc-400" />
                ) : (
                  <Upload className="h-3.5 w-3.5" />
                )}
                <span>{isParsingCatalog ? "Parsing…" : uploadedFiles.length > 0 ? `Docs (${uploadedFiles.length})` : "Upload Docs"}</span>
              </button>

              <button
                type="button"
                onClick={() => setPersonaOpen((v) => !v)}
                aria-expanded={personaOpen}
                className={`h-9 gap-1.5 px-3 text-xs font-medium ${personaOpen || personaConfig.mode === "custom" ? "btn-white" : "btn-glass"}`}
              >
                <SlidersHorizontal className="h-3.5 w-3.5" />
                <span>{personaConfig.mode === "custom" ? "Persona: Custom" : "Persona"}</span>
              </button>
            </div>

            {/* Right: Tone, Lang, Build */}
            <div className="flex shrink-0 items-center gap-2">
              <PillSelect label="TONE" value={tone} options={TONE_OPTIONS} onChange={setTone} />
              <PillSelect label="LANG" value={language} options={LANGUAGE_OPTIONS} onChange={setLanguage} />
              <button
                type="button"
                data-magnetic
                onClick={handleBuild}
                disabled={!canBuild}
                className="btn-white h-9 gap-1.5 px-4 text-xs font-semibold"
              >
                <span>{isBuilding ? "Building…" : "Build & Stress-Test"}</span>
                {!isBuilding && <ArrowRight className="h-3.5 w-3.5" />}
              </button>
            </div>
          </div>
        </div>
      </div>

      {/* Quick-fill chips */}
      <div ref={chipsReveal.ref} style={chipsReveal.style} className="mt-5 flex flex-wrap items-center justify-start gap-2 sm:gap-2.5">
        {QUICK_FILLS.map((q) => (
          <button
            key={q.label}
            type="button"
            onClick={() => applyQuickFill(q.prompt)}
            className="btn-glass px-3 py-1.5 text-xs"
          >
            {q.label}
          </button>
        ))}
      </div>

      {/* Developer Mode Compiler Config Strip */}
      {mode === "developer" && (
        <div
          className="vx-fade-up mt-4 flex items-center justify-between rounded-xl border border-[var(--glass-panel-border)] bg-[var(--glass-recessed-bg)] px-3.5 py-2 text-[9px] tracking-[0.14em] text-[var(--text-muted)] backdrop-blur-md"
          style={MONO}
        >
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-zinc-200 font-semibold">ROUTING STACK</span>
            <span aria-hidden="true" className="text-zinc-600">·</span>
            <span>BUILDER: GROQ/GEMINI</span>
            <span aria-hidden="true" className="text-zinc-600">·</span>
            <span>VOICE: DEEPGRAM + ELEVENLABS</span>
            <span aria-hidden="true" className="text-zinc-600">·</span>
            <span>MEMORY: UPSTASH REDIS</span>
            <span aria-hidden="true" className="text-zinc-600">·</span>
            <span>CATALOG: {uploadedFiles.length > 0 ? `${uploadedFiles.reduce((acc, f) => acc + (f.charCount || 0), 0)} CHARS (${uploadedFiles.length} DOCS)` : "NONE"}</span>
          </div>
          <div className="hidden sm:flex items-center gap-2">
            <span className="h-1.5 w-1.5 rounded-full bg-emerald-400 animate-pulse" />
            <span className="text-zinc-300">SSE STREAMING ARMED</span>
          </div>
        </div>
      )}
    </div>
  );
};

export default PromptCommandDeck;
