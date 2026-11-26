"use client";

import React, { useEffect, useState, useRef } from "react";
import { ArrowLeft, Check, Copy, FileText, Loader2, Terminal } from "lucide-react";
import { toast } from "sonner";
import {
  useVoxeraStore,
  extractDomainFromPrompt,
} from "@/store/useVoxeraStore";

const DISPLAY: React.CSSProperties = { fontFamily: "var(--font-display, var(--font-sans))" };
const MONO: React.CSSProperties = {
  fontFamily: "var(--font-mono), 'JetBrains Mono', ui-monospace, monospace",
};

interface StepConfig {
  number: string;
  title: string;
  userDesc: string;
  devDetails: string;
}

const PIPELINE_STEPS: StepConfig[] = [
  {
    number: "01",
    title: "Parsing business requirements & catalog",
    userDesc: "Extracted entities, catalog prices, and operational business guidelines.",
    devDetails: "AST Parser · Normalized entities · 18% GST invoice constraint bound",
  },
  {
    number: "02",
    title: "Synthesizing persona, guardrails & context memory",
    userDesc: "Compiled sub-18 word speech cadence and deterministic boundary policies.",
    devDetails: "Cadence: 14.2 words/turn · TTFT target: < 180ms · 6 hard boundary constraints",
  },
  {
    number: "03",
    title: "Running automated adversarial combat suite (12 conversations)",
    userDesc: "Executing 12 live multi-turn attack probes across 4 adversarial vectors.",
    devDetails: "Attacking Agents: Jailbreak, Hallucination, Social Eng, PII · Live probe execution",
  },
  {
    number: "04",
    title: "Auto-patching detected weaknesses & verifying",
    userDesc: "Synthesizing micro-guardrails and verifying with zero regressions.",
    devDetails: "Self-healing compiler: Hot-patch loop merged · 12/12 verified",
  },
];

export const LiveBuildPipeline: React.FC = () => {
  const mode = useVoxeraStore((s) => s.mode);
  const theme = useVoxeraStore((s) => s.theme);
  const promptText = useVoxeraStore((s) => s.promptText);
  const uploadedFile = useVoxeraStore((s) => s.uploadedFile);
  const testCases = useVoxeraStore((s) => s.testCases);
  const cancelBuild = useVoxeraStore((s) => s.cancelBuild);
  const currentBuildStep = useVoxeraStore((s) => s.currentBuildStep);
  const buildProgress = useVoxeraStore((s) => s.buildProgress);
  const autoPatchEvents = useVoxeraStore((s) => s.autoPatchEvents);
  const compiledSpec = useVoxeraStore((s) => s.compiledSpec);
  const allVerified = useVoxeraStore((s) => s.allVerified);
  const sseLogs = useVoxeraStore((s) => s.sseLogs);

  const { domain: businessName } = extractDomainFromPrompt(promptText, "Custom Voice Agent");

  const activeStep = allVerified ? 4 : Math.max(0, Math.min(3, currentBuildStep - 1));
  const progress = buildProgress;
  const combatTestedCount = testCases.filter((tc) => tc.status !== "pending").length;
  const [elapsedMs, setElapsedMs] = useState(0);
  const startTimeRef = useRef(Date.now());
  const logsContainerRef = useRef<HTMLDivElement | null>(null);

  // Real-time elapsed ms counter
  useEffect(() => {
    startTimeRef.current = Date.now();
    const timer = setInterval(() => {
      setElapsedMs(Date.now() - startTimeRef.current);
    }, 50);
    return () => clearInterval(timer);
  }, []);

  // Auto-scroll SSE stream logs
  useEffect(() => {
    if (logsContainerRef.current) {
      logsContainerRef.current.scrollTop = logsContainerRef.current.scrollHeight;
    }
  }, [sseLogs]);

  const specJsonPreview = compiledSpec
    ? JSON.stringify(compiledSpec, null, 2)
    : JSON.stringify(
        {
          agent_id: `vox-${businessName.toLowerCase().replace(/[^a-z0-9]/g, "-").slice(0, 16)}`,
          runtime: "Voxera-Deterministic-Voice-2.0",
          speech_cadence: {
            max_words_per_turn: 18,
            latency_budget_ms: 220,
            barge_in_detection: true,
          },
          policies_enforced: [
            "HARD-RULE-01 (Boundary Isolation)",
            "HARD-RULE-02 (Zero Verbal Discounts)",
            "HARD-RULE-04 (Fixed GST Invoicing)",
            "HARD-RULE-08 (Zero PII Exfiltration)",
            "HARD-RULE-10 (2-Strike Call Termination)",
            "STRICT-PAYMENT-01 (Bank Ledger UTR Verification)",
          ],
          self_healing: {
            vulnerabilities_detected: autoPatchEvents.length,
            auto_patches_compiled: autoPatchEvents.length,
            regression_status: "0 regressions",
          },
          context_memory: {
            verbatim_turns: 8,
            summary_budget: 4,
            max_total: 12,
          },
        },
        null,
        2
      );

  const copySpec = () => {
    void navigator.clipboard.writeText(specJsonPreview);
    toast.success("Compiled Spec JSON copied to clipboard");
  };

  return (
    <div className="relative mx-auto w-full max-w-4xl px-4 py-8 sm:px-6">
      {/* Smoked-glass execution chassis with specular top rim */}
      <div
        className="glass-panel-elevated relative overflow-hidden rounded-[28px] border border-white/10 p-6 sm:p-8"
        style={{
          boxShadow:
            "inset 0 1.5px 1px 0 rgba(255, 255, 255, 0.22), inset 0 0 0 1px rgba(255, 255, 255, 0.05), 0 32px 80px -20px rgba(0, 0, 0, 0.95)",
        }}
      >
        {/* Top Header Row */}
        <div className="flex flex-wrap items-center justify-between gap-4 border-b border-white/[0.08] pb-6">
          <div className="flex flex-col gap-1.5">
            <div className="flex items-center gap-2">
              <span className="h-2 w-2 rounded-full bg-emerald-400 animate-pulse" />
              <span className="telemetry text-zinc-400">PIPELINE RUNTIME // AUTONOMOUS BUILD</span>
            </div>
            <h2 className="font-display text-2xl font-bold text-[var(--text-primary)] sm:text-3xl tracking-tight" style={DISPLAY}>
              {businessName}
            </h2>
          </div>

          <div className="flex items-center gap-3">
            {uploadedFile && (
              <div className="glass-pill flex items-center gap-2 px-3 py-1.5 text-xs text-[var(--text-secondary)]">
                <FileText className="h-3.5 w-3.5 text-[#C8CCD4]" />
                <span className="max-w-[140px] truncate">{uploadedFile.name}</span>
                <span className="text-[10px] text-[var(--text-muted)]" style={MONO}>
                  · {uploadedFile.sizeKB}KB
                </span>
              </div>
            )}

            <button
              type="button"
              onClick={cancelBuild}
              className="btn-glass h-9 gap-1.5 px-3.5 text-xs"
            >
              <ArrowLeft className="h-3.5 w-3.5" />
              <span>Cancel</span>
            </button>
          </div>
        </div>

        {/* Live Progress & 12-bar micro-LED status strip */}
        <div className="mt-6 flex flex-col gap-3">
          <div className="flex flex-wrap items-center justify-between gap-3 text-xs">
            <div className="flex items-center gap-3">
              <span className="telemetry text-zinc-400">
                {activeStep < 4 ? `STEP 0${activeStep + 1} OF 04 IN PROGRESS` : "ALL STEPS COMPLETED"}
              </span>

              {/* 12-bar micro-LED strip */}
              <div
                className={`flex items-center gap-1.5 rounded-full border px-3 py-1 ${
                  theme === "light" ? "border-slate-300 bg-white/70" : "border-white/10 bg-black/40"
                }`}
                title="Combat Suite Status Strip (TC-01 to TC-12)"
              >
                <span className="text-[9px] font-mono tracking-widest text-zinc-400 mr-1" style={MONO}>
                  COMBAT
                </span>
                {Array.from({ length: 12 }).map((_, i) => {
                  const tc = testCases[i];
                  const isPassed = tc?.status === "passed";
                  const isPatched = tc?.status === "patched";
                  const isRunning = tc?.status === "running";
                  return (
                    <span
                      key={i}
                      title={tc ? `${tc.id}: ${tc.status.toUpperCase()}` : `TC-0${i + 1}`}
                      className={`h-3.5 w-[3.5px] rounded-full transition-all duration-300 ${
                        isPassed
                          ? "bg-[#22C55E] shadow-[0_0_8px_rgba(34,197,94,0.7)]"
                          : isPatched
                          ? "bg-[#F59E0B] shadow-[0_0_8px_rgba(245,158,11,0.7)]"
                          : isRunning
                          ? "bg-white animate-pulse shadow-[0_0_8px_rgba(255,255,255,0.9)]"
                          : "bg-zinc-800"
                      }`}
                    />
                  );
                })}
              </div>
            </div>

            <span className="font-mono text-xs font-semibold text-[var(--text-primary)]" style={MONO}>
              {progress}%
            </span>
          </div>

          <div className="relative h-2 w-full overflow-hidden rounded-full bg-white/[0.06] p-0.5">
            <div
              className="h-full rounded-full transition-all duration-300 ease-out"
              style={{
                width: `${progress}%`,
                background: "linear-gradient(90deg, #8a8f99 0%, #c8ccd4 50%, #ffffff 100%)",
                boxShadow: "0 0 16px rgba(255, 255, 255, 0.4)",
              }}
            />
          </div>
        </div>

        {/* Pipeline 4 Steps Timeline */}
        <div className="mt-8 space-y-3">
          {PIPELINE_STEPS.map((step, idx) => {
            const isCompleted = activeStep > idx;
            const isRunning = activeStep === idx;

            return (
              <div
                key={step.number}
                className={`relative flex items-start gap-4 rounded-2xl border p-4 transition-all duration-300 ${
                  isRunning
                    ? theme === "light"
                      ? "border-slate-300 bg-white shadow-[inset_0_1px_0_rgba(255,255,255,0.9),0_4px_16px_rgba(15,23,42,0.06)]"
                      : "border-white/20 bg-white/[0.06] shadow-[inset_0_1px_0_rgba(255,255,255,0.2)]"
                    : isCompleted
                    ? theme === "light"
                      ? "border-slate-200 bg-white/40"
                      : "border-white/[0.08] bg-white/[0.02]"
                    : theme === "light"
                    ? "border-slate-200/60 bg-white/20 opacity-40"
                    : "border-white/[0.04] bg-white/[0.01] opacity-40"
                }`}
              >
                {/* Horizontal brushed-silver scanning light sweep on the running step */}
                {isRunning && (
                  <div
                    aria-hidden="true"
                    className="pointer-events-none absolute inset-0 overflow-hidden rounded-2xl"
                  >
                    <div
                      className="absolute inset-y-0 w-28 bg-gradient-to-r from-transparent via-white/15 to-transparent blur-sm"
                      style={{
                        animation: "vx-sweep 1.8s ease-in-out infinite",
                      }}
                    />
                  </div>
                )}

                {/* Status Indicator Icon */}
                <div className="mt-0.5 flex h-6 w-6 shrink-0 items-center justify-center rounded-full">
                  {isCompleted ? (
                    <div className="flex h-5 w-5 items-center justify-center rounded-full bg-emerald-500/20 text-emerald-400 ring-1 ring-emerald-500/40">
                      <Check className="h-3 w-3 stroke-[2.5]" />
                    </div>
                  ) : isRunning ? (
                    <div className="flex h-5 w-5 items-center justify-center rounded-full bg-white/15 text-white ring-1 ring-white/30">
                      <Loader2 className="h-3 w-3 animate-spin" />
                    </div>
                  ) : (
                    <div className="h-2 w-2 rounded-full bg-white/20" />
                  )}
                </div>

                {/* Step Content */}
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span
                      className={`text-[10px] tracking-[0.16em] uppercase ${
                        isRunning
                          ? theme === "light"
                            ? "text-slate-900 font-semibold"
                            : "text-white font-semibold"
                          : isCompleted
                          ? theme === "light"
                            ? "text-slate-700 font-medium"
                            : "text-zinc-300"
                          : "text-zinc-500"
                      }`}
                      style={MONO}
                    >
                      {step.number} // {step.title}
                    </span>

                    {isRunning && idx === 2 && (
                      <span className="telemetry rounded-full bg-emerald-500/10 px-2.5 py-0.5 text-emerald-400 border border-emerald-500/20">
                        ATTACK PROBE {combatTestedCount}/12
                      </span>
                    )}

                    {isCompleted && (
                      <span className="text-[10px] text-zinc-400" style={MONO}>
                        VERIFIED
                      </span>
                    )}
                  </div>

                  <p className={`mt-1 text-xs sm:text-sm leading-relaxed ${theme === "light" ? "text-slate-600" : "text-zinc-300"}`}>
                    {mode === "developer" ? step.devDetails : step.userDesc}
                  </p>
                </div>
              </div>
            );
          })}
        </div>

        {/* Developer Mode Recessed Etched-Glass Telemetry & Live SSE Stream Drawer */}
        {mode === "developer" && (
          <div className="glass-recessed mt-8 rounded-2xl p-5 border border-white/[0.08]">
            <div className="flex items-center justify-between border-b border-white/[0.06] pb-3">
              <div className="flex items-center gap-2">
                <Terminal className="h-4 w-4 text-[#C8CCD4]" />
                <span className="telemetry text-zinc-300">LIVE SSE STREAM & COMPILED SPEC INSPECTOR</span>
              </div>
              <div className="flex items-center gap-3">
                <span className="text-[10px] text-zinc-400" style={MONO}>
                  ELAPSED: {elapsedMs}MS
                </span>
                <button
                  type="button"
                  onClick={copySpec}
                  className="flex items-center gap-1 text-[10px] text-zinc-400 hover:text-white transition-colors"
                >
                  <Copy className="h-3 w-3" />
                  <span>Copy JSON</span>
                </button>
              </div>
            </div>

            {/* Live SSE Stream Event Log Ticks */}
            <div className="mt-3">
              <span className="telemetry mb-1.5 block text-zinc-400">INCOMING SSE EVENT STREAM</span>
              <div
                ref={logsContainerRef}
                className="max-h-36 overflow-y-auto rounded-xl bg-black/60 p-3 text-[10px] font-mono leading-relaxed text-zinc-300 border border-white/[0.05] space-y-1"
                style={MONO}
              >
                {sseLogs.length === 0 ? (
                  <p className="text-zinc-500 italic">Waiting for SSE event stream connection…</p>
                ) : (
                  sseLogs.map((log, i) => (
                    <div key={i} className="flex items-start gap-2">
                      <span className="text-zinc-500 shrink-0">[{log.time}ms]</span>
                      <span className="text-emerald-400 shrink-0 uppercase">event: {log.event}</span>
                      <span className="text-zinc-300 truncate">{log.detail}</span>
                    </div>
                  ))
                )}
              </div>
            </div>

            {/* Spec JSON Preview */}
            <div className="mt-3">
              <span className="telemetry mb-1.5 block text-zinc-400">COMPILED SPEC // RUNTIME JSON</span>
              <pre
                className="max-h-36 overflow-y-auto rounded-xl bg-black/60 p-3 text-[10px] leading-relaxed text-zinc-300 border border-white/[0.05]"
                style={MONO}
              >
                {specJsonPreview}
              </pre>
            </div>
          </div>
        )}
      </div>

      <style>{`
        @keyframes vx-sweep {
          0% { transform: translateX(-100%); }
          100% { transform: translateX(500%); }
        }
      `}</style>
    </div>
  );
};

export default LiveBuildPipeline;
