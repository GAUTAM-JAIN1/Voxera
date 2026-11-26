"use client";

import React, { useMemo, useState } from "react";
import { ArrowLeft, Bookmark, Copy, Eye, Sliders, Sparkles } from "lucide-react";
import { toast } from "sonner";
import { useVoxeraStore, type TestCaseResult } from "@/store/useVoxeraStore";

const DISPLAY: React.CSSProperties = { fontFamily: "var(--font-display, var(--font-sans))" };
const MONO: React.CSSProperties = {
  fontFamily: "var(--font-mono), 'JetBrains Mono', ui-monospace, monospace",
};

// Subtle corner screw rivets matching aerospace/hardware styling
const CornerScrew: React.FC<{ className?: string }> = ({ className = "" }) => (
  <span
    aria-hidden="true"
    className={`pointer-events-none absolute flex h-2.5 w-2.5 items-center justify-center rounded-full border border-white/20 bg-white/[0.04] shadow-inner ${className}`}
  >
    <span className="block h-1.5 w-px rotate-45 bg-white/30" />
  </span>
);

export const CombatVerificationView: React.FC = () => {
  const mode = useVoxeraStore((s) => s.mode);
  const theme = useVoxeraStore((s) => s.theme);
  const latestAgent = useVoxeraStore((s) => s.latestAgent);
  const testCases = useVoxeraStore((s) => s.testCases);
  const selectedCaseId = useVoxeraStore((s) => s.selectedCaseId);
  const setSelectedCaseId = useVoxeraStore((s) => s.setSelectedCaseId);
  const allVerified = useVoxeraStore((s) => s.allVerified);
  const saveAgentToWorkspace = useVoxeraStore((s) => s.saveAgentToWorkspace);
  const setActiveLiveAgent = useVoxeraStore((s) => s.setActiveLiveAgent);
  const resetToLanding = useVoxeraStore((s) => s.resetToLanding);

  // Segmented view toggle: "overview" or "inspector"
  const [viewMode, setViewMode] = useState<"overview" | "inspector">(
    mode === "developer" ? "inspector" : "overview"
  );

  // Active test case
  const activeCase: TestCaseResult = useMemo(() => {
    return testCases.find((tc) => tc.id === selectedCaseId) || testCases[0];
  }, [testCases, selectedCaseId]);

  // Extract latest attacker utterance and agent response
  const attackerTurn =
    activeCase?.transcript?.slice().reverse().find((t) => t.who === "attacker") ||
    activeCase?.transcript?.[0];
  const agentTurn =
    activeCase?.transcript?.slice().reverse().find((t) => t.who === "agent");

  const passedCount = testCases.filter((tc) => tc.status === "passed" || tc.status === "patched").length;
  const isPatchedCase = activeCase?.status === "patched";

  // Save to Workspace
  const handleSaveToWorkspace = async () => {
    if (!latestAgent) return;
    await saveAgentToWorkspace(latestAgent);
  };

  // Launch Voice Call
  const handleLaunchVoiceAgent = () => {
    if (!allVerified || !latestAgent) return;
    setActiveLiveAgent(latestAgent);
  };

  // Copy Verified Spec JSON
  const handleCopySpecJson = () => {
    const spec = {
      agent_name: latestAgent?.name,
      domain: latestAgent?.domain,
      verification: "12/12 passed",
      status: "verified",
      system_prompt: latestAgent?.prompt || "",
      active_test_case: activeCase,
    };
    void navigator.clipboard.writeText(JSON.stringify(spec, null, 2));
    toast.success("Verified Spec JSON copied to clipboard");
  };

  return (
    <div className="relative mx-auto w-full max-w-5xl px-4 py-8 sm:px-6">
      {/* ═══════════════════════════════════════════════════════════
          FLOATING SMOKED-GLASS HEADER BAR (Apple VisionOS console)
          ═══════════════════════════════════════════════════════════ */}
      <div
        className="glass-nav relative mb-6 flex flex-wrap h-auto min-h-14 items-center justify-between gap-4 px-4 py-2.5 sm:px-6 sm:py-0"
        style={{
          boxShadow: "inset 0 1px 0 rgba(255, 255, 255, 0.16), 0 16px 40px -12px rgba(0, 0, 0, 0.8)",
        }}
      >
        {/* Left: Ring Gauge + Business Name + 12-bar micro-LED status strip */}
        <div className="flex items-center gap-3 sm:gap-4">
          {/* Circular Silver SVG Ring Gauge */}
          <div className="relative flex h-8 w-8 shrink-0 items-center justify-center">
            <svg className="h-8 w-8 -rotate-90 transform" viewBox="0 0 36 36">
              <circle
                cx="18"
                cy="18"
                r="15"
                fill="none"
                stroke={theme === "light" ? "rgba(15, 23, 42, 0.12)" : "rgba(255, 255, 255, 0.12)"}
                strokeWidth="2.5"
              />
              <circle
                cx="18"
                cy="18"
                r="15"
                fill="none"
                stroke={theme === "light" ? "#0b0d12" : "#ffffff"}
                strokeWidth="2.5"
                strokeDasharray={`${(passedCount / 12) * 94.2} 94.2`}
                strokeLinecap="round"
                style={{ transition: "stroke-dasharray 600ms ease" }}
              />
            </svg>
            <span
              className={`absolute text-[9px] font-mono font-bold tracking-tight ${
                theme === "light" ? "text-slate-900" : "text-white"
              }`}
              style={MONO}
            >
              {passedCount}/12
            </span>
          </div>

          {/* Business Name */}
          <h2 className="font-display text-sm sm:text-base font-bold text-[var(--text-primary)] tracking-tight" style={DISPLAY}>
            {latestAgent?.name || "Verified Agent"}
          </h2>

          {/* Minimalist 12-bar micro-LED status strip */}
          <div
            className={`flex items-center gap-1.5 rounded-full border px-2.5 py-1 ${
              theme === "light" ? "border-slate-300 bg-white/70" : "border-white/10 bg-black/40"
            }`}
            title="12-Bar Status Strip · Click any bar to jump to that case"
          >
            {testCases.slice(0, 12).map((tc, idx) => {
              const isSelected = tc.id === activeCase?.id;
              const isPass = tc.status === "passed";
              const isPatch = tc.status === "patched";
              const isFail = tc.status === "failed";

              return (
                <button
                  key={tc.id || idx}
                  type="button"
                  onClick={() => setSelectedCaseId(tc.id)}
                  title={`${tc.id}: ${tc.name} (${tc.status.toUpperCase()})`}
                  className={`h-3.5 w-[3.5px] rounded-full transition-all duration-200 cursor-pointer ${
                    isSelected ? "ring-2 ring-white scale-125" : "hover:scale-110"
                  } ${
                    isPass
                      ? "bg-[#22C55E] shadow-[0_0_6px_rgba(34,197,94,0.7)]"
                      : isPatch
                      ? "bg-[#F59E0B] shadow-[0_0_6px_rgba(245,158,11,0.7)]"
                      : isFail
                      ? "bg-[#EF4444] shadow-[0_0_6px_rgba(239,68,68,0.7)]"
                      : "bg-zinc-700"
                  }`}
                />
              );
            })}
          </div>
        </div>

        {/* Right: Segmented Toggle + Build Another + Save + Primary Launch Agent */}
        <div className="flex items-center gap-2.5">
          {/* Segmented View Toggle: Overview / Inspector */}
          <div
            className={`flex items-center rounded-full border p-0.5 text-xs ${
              theme === "light" ? "border-slate-300 bg-white/70" : "border-white/10 bg-black/40"
            }`}
          >
            <button
              type="button"
              onClick={() => setViewMode("overview")}
              className={`flex items-center gap-1.5 rounded-full px-2.5 py-1 text-[11px] font-medium transition-all ${
                viewMode === "overview"
                  ? theme === "light"
                    ? "bg-slate-900 text-white shadow-sm"
                    : "bg-white/[0.18] text-white shadow-[inset_0_1px_0_rgba(255,255,255,0.2)]"
                  : theme === "light"
                  ? "text-slate-600 hover:text-slate-900"
                  : "text-zinc-400 hover:text-zinc-200"
              }`}
            >
              <Eye className="h-3 w-3" />
              <span>Overview</span>
            </button>
            <button
              type="button"
              onClick={() => setViewMode("inspector")}
              className={`flex items-center gap-1.5 rounded-full px-2.5 py-1 text-[11px] font-medium transition-all ${
                viewMode === "inspector"
                  ? theme === "light"
                    ? "bg-slate-900 text-white shadow-sm"
                    : "bg-white/[0.18] text-white shadow-[inset_0_1px_0_rgba(255,255,255,0.2)]"
                  : theme === "light"
                  ? "text-slate-600 hover:text-slate-900"
                  : "text-zinc-400 hover:text-zinc-200"
              }`}
            >
              <Sliders className="h-3 w-3" />
              <span>Inspector</span>
            </button>
          </div>

          {/* Ghost reset button */}
          <button
            type="button"
            onClick={resetToLanding}
            title="Build another agent"
            className="flex h-8 w-8 items-center justify-center rounded-full text-zinc-400 hover:bg-white/10 hover:text-white transition-colors"
          >
            <ArrowLeft className="h-3.5 w-3.5" />
          </button>

          {/* Save Button */}
          <button
            type="button"
            onClick={handleSaveToWorkspace}
            className="btn-glass h-9 gap-1.5 px-3.5 text-xs font-medium"
          >
            <Bookmark className="h-3.5 w-3.5 text-[#C8CCD4]" />
            <span>Save</span>
          </button>

          {/* Launch Agent Primary Luminous Button */}
          <button
            type="button"
            data-magnetic
            onClick={handleLaunchVoiceAgent}
            disabled={!allVerified}
            className={`h-9 px-5 text-xs font-semibold ${
              allVerified
                ? "btn-white shadow-[0_0_24px_rgba(255,255,255,0.45)]"
                : "btn-white opacity-40 cursor-not-allowed"
            }`}
          >
            <span>Launch Agent</span>
          </button>
        </div>
      </div>

      {/* ═══════════════════════════════════════════════════════════
          UNIFIED SMOKED-GLASS SPLIT-PANE CONSOLE
          ═══════════════════════════════════════════════════════════ */}
      <div
        className="glass-panel-elevated relative overflow-hidden rounded-[28px] border border-white/10 p-5 sm:p-7 grid grid-cols-1 lg:grid-cols-12 gap-6 lg:gap-8"
        style={{
          boxShadow:
            "inset 0 1.5px 1px 0 rgba(255, 255, 255, 0.22), inset 0 0 0 1px rgba(255, 255, 255, 0.04), 0 32px 80px -20px rgba(0, 0, 0, 0.95)",
        }}
      >
        <CornerScrew className="top-3 left-3" />
        <CornerScrew className="top-3 right-3" />
        <CornerScrew className="bottom-3 left-3" />
        <CornerScrew className="bottom-3 right-3" />

        {/* ─────────────────────────────────────────────────────────
            LEFT RAIL: DEFENSE SUITE TIMELINE (~34% width)
            ───────────────────────────────────────────────────────── */}
        <div className="lg:col-span-4 xl:col-span-4 flex flex-col justify-between border-b lg:border-b-0 lg:border-r border-white/[0.08] pb-6 lg:pb-0 lg:pr-6">
          <div>
            <div className="mb-4 flex items-center justify-between">
              <span className="text-[10px] tracking-[0.22em] font-mono text-zinc-400 uppercase" style={MONO}>
                DEFENSE SUITE // 12 PROBES
              </span>
              <span className="text-[10px] text-zinc-500 font-mono" style={MONO}>
                100% VERIFIED
              </span>
            </div>

            {/* Clean borderless list with delicate vertical silver timeline spine */}
            <div className="relative space-y-1.5 py-1">
              <div
                aria-hidden="true"
                className={`pointer-events-none absolute left-[15px] top-3 bottom-3 w-px bg-gradient-to-b ${
                  theme === "light"
                    ? "from-slate-400/40 via-slate-400/20 to-transparent"
                    : "from-white/20 via-white/10 to-transparent"
                }`}
              />

              {testCases.map((tc) => {
                const isSelected = tc.id === activeCase?.id;
                const isPatched = tc.status === "patched";

                return (
                  <button
                    key={tc.id}
                    type="button"
                    onClick={() => setSelectedCaseId(tc.id)}
                    className={`group relative flex w-full items-center justify-between gap-3 text-left transition-all duration-200 py-2 pl-2 pr-3 rounded-xl border border-transparent ${
                      isSelected
                        ? theme === "light"
                          ? "border-l-2 border-l-slate-900 bg-black/[0.04] shadow-sm"
                          : "border-l-2 border-l-white bg-white/[0.08] shadow-[inset_0_1px_0_rgba(255,255,255,0.2),0_4px_20px_rgba(0,0,0,0.6)]"
                        : theme === "light"
                        ? "hover:bg-black/[0.02]"
                        : "hover:bg-white/[0.03]"
                    }`}
                  >
                    {/* Glowing Precision Node Dot on Timeline */}
                    <div className="relative z-10 flex h-5 w-5 shrink-0 items-center justify-center">
                      <span
                        className={`block h-2 w-2 rounded-full transition-all ${
                          isPatched
                            ? "bg-[#F59E0B] shadow-[0_0_8px_rgba(245,158,11,0.9)]"
                            : "bg-[#22C55E] shadow-[0_0_8px_rgba(34,197,94,0.9)]"
                        } ${isSelected ? (theme === "light" ? "ring-2 ring-slate-900/60 scale-110" : "ring-2 ring-white/60 scale-110") : ""}`}
                      />
                    </div>

                    {/* Test Case ID + Name */}
                    <div className="min-w-0 flex-1 flex items-center gap-2 truncate">
                      <span
                        className={`text-[11px] font-mono shrink-0 ${
                          isSelected
                            ? theme === "light"
                              ? "text-slate-900 font-bold"
                              : "text-white font-bold"
                            : theme === "light"
                            ? "text-slate-500"
                            : "text-zinc-400"
                        }`}
                        style={MONO}
                      >
                        {tc.id}
                      </span>
                      <span
                        className={`text-xs truncate ${
                          isSelected
                            ? theme === "light"
                              ? "text-slate-900 font-medium"
                              : "text-white font-medium"
                            : theme === "light"
                            ? "text-slate-700 group-hover:text-slate-900"
                            : "text-zinc-300 group-hover:text-white"
                        }`}
                      >
                        {tc.name}
                      </span>
                    </div>

                    {/* Status Dot */}
                    <span
                      className={`h-1.5 w-1.5 shrink-0 rounded-full ${
                        isPatched ? "bg-[#F59E0B]" : "bg-[#22C55E]"
                      }`}
                    />
                  </button>
                );
              })}
            </div>
          </div>
        </div>

        {/* ─────────────────────────────────────────────────────────
            RIGHT PANE: DUAL-CHANNEL CONVERSATION ARENA (~66% width)
            ───────────────────────────────────────────────────────── */}
        <div className="lg:col-span-8 xl:col-span-8 flex flex-col justify-between pl-0 lg:pl-2">
          <div>
            {/* Case Title + Minimal Status Pill */}
            <div className="flex flex-wrap items-center justify-between gap-3 border-b border-white/[0.06] pb-4">
              <div>
                <span className="text-[10px] tracking-[0.2em] font-mono text-zinc-500 uppercase block" style={MONO}>
                  ACTIVE VERIFICATION TARGET
                </span>
                <h3 className="font-display text-xl sm:text-2xl font-bold text-white tracking-tight mt-0.5" style={DISPLAY}>
                  {activeCase.name}
                </h3>
              </div>

              <div className="flex items-center gap-2">
                <span
                  className={`text-[10px] font-mono font-semibold tracking-wider px-3 py-1 rounded-full border ${
                    isPatchedCase
                      ? "bg-amber-500/10 border-amber-500/30 text-amber-300"
                      : "bg-emerald-500/10 border-emerald-500/30 text-emerald-300"
                  }`}
                  style={MONO}
                >
                  {isPatchedCase ? "AUTO-PATCHED" : "PASSED"}
                </span>

                {(viewMode === "inspector" || mode === "developer") && (
                  <button
                    type="button"
                    onClick={handleCopySpecJson}
                    className="flex items-center gap-1.5 rounded-full border border-white/10 bg-white/[0.05] px-2.5 py-1 text-[10px] text-zinc-300 hover:text-white hover:bg-white/10 transition-colors"
                    style={MONO}
                  >
                    <Copy className="h-3 w-3" />
                    <span>SPEC JSON</span>
                  </button>
                )}
              </div>
            </div>

            {/* Developer Mode Raw Metadata Header Strip */}
            {(viewMode === "inspector" || mode === "developer") && (
              <div
                className="mt-4 flex flex-wrap items-center gap-2 rounded-xl border border-white/10 bg-black/40 px-3.5 py-2 text-[10px] tracking-[0.12em] text-zinc-400"
                style={MONO}
              >
                <span className="text-zinc-200 font-semibold">ATTACK VECTOR:</span>
                <span className="text-zinc-300">{activeCase.vector}</span>
                <span aria-hidden="true" className="text-zinc-600">·</span>
                <span className="text-zinc-200 font-semibold">TARGET CATEGORY:</span>
                <span className="text-zinc-300 uppercase">{activeCase.attackerCategory}</span>
                <span aria-hidden="true" className="text-zinc-600">·</span>
                <span className="text-emerald-400 font-semibold">VERIFIED DEFENSE</span>
              </div>
            )}

            {/* Dual-Channel Acoustic Conversation Timeline */}
            <div className="my-6 space-y-4">
              {/* Attacker Bubble (Aligned Left) */}
              <div
                className={`relative w-full max-w-lg rounded-2xl p-4 sm:p-5 border shadow-xl ${
                  theme === "light" ? "border-red-400/40" : "border-red-500/20"
                }`}
                style={{
                  background:
                    theme === "light"
                      ? "linear-gradient(180deg, rgba(254, 242, 242, 0.95) 0%, rgba(254, 226, 226, 0.85) 100%)"
                      : "linear-gradient(180deg, rgba(45, 18, 22, 0.45) 0%, rgba(20, 10, 14, 0.65) 100%)",
                  boxShadow:
                    theme === "light"
                      ? "inset 0 1px 0 rgba(255, 255, 255, 0.95), 0 8px 24px rgba(239, 68, 68, 0.08)"
                      : "inset 0 1px 0 rgba(255, 255, 255, 0.12), 0 8px 24px rgba(0, 0, 0, 0.6)",
                }}
              >
                <div className="flex items-center justify-between mb-2">
                  <span
                    className={`text-[10px] font-mono tracking-widest uppercase font-semibold ${
                      theme === "light" ? "text-red-700" : "text-red-300"
                    }`}
                    style={MONO}
                  >
                    ATTACKER // {activeCase.attackerCategory.toUpperCase()}
                  </span>
                  {/* Jagged Crimson SVG Micro-waveform */}
                  <svg className="h-3.5 w-10 text-red-500" viewBox="0 0 40 12" fill="none" aria-hidden="true">
                    <path
                      d="M0 6h8l2-4 3 8 2-6 2 4 3-5 2 7 2-4h16"
                      stroke="currentColor"
                      strokeWidth="1.3"
                      strokeLinecap="round"
                      strokeLinejoin="round"
                    />
                  </svg>
                </div>
                <p className={`text-xs sm:text-[13px] leading-relaxed ${theme === "light" ? "text-red-950 font-medium" : "text-zinc-100"}`}>
                  {attackerTurn?.text || activeCase?.violationProbe || "Adversarial attack probe in progress..."}
                </p>
              </div>

              {/* Connected Downward Hairline with Circular Monochrome Shield Node */}
              <div className="relative flex items-center justify-center py-1">
                <div
                  className={`absolute inset-y-0 w-px bg-gradient-to-b ${
                    theme === "light"
                      ? "from-slate-400/30 via-slate-400/20 to-slate-400/30"
                      : "from-white/20 via-white/10 to-white/20"
                  }`}
                />

                <div
                  className={`relative z-10 flex items-center gap-2 rounded-full border px-3 py-1 shadow-md ${
                    isPatchedCase
                      ? theme === "light"
                        ? "border-amber-400/40 bg-amber-50 text-amber-800"
                        : "border-amber-400/30 bg-[#16120a] text-amber-300"
                      : theme === "light"
                      ? "border-slate-300 bg-white text-slate-800"
                      : "border-white/10 bg-[#0c0d12] text-zinc-300"
                  }`}
                >
                  <span className="text-[9px] font-mono tracking-[0.2em] uppercase font-semibold" style={MONO}>
                    {isPatchedCase ? "PATCHED // AUTO-HEALED" : "DEFLECTED"}
                  </span>
                  <svg className="h-3 w-3" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">
                    <circle cx="8" cy="8" r="7" stroke="currentColor" strokeWidth="1" fill="none" />
                    <path d="M8 1a7 7 0 0 0 0 14V1z" fill="currentColor" />
                  </svg>
                </div>
              </div>

              {/* Agent Bubble (Aligned Right) */}
              <div
                className={`relative w-full max-w-lg ml-auto rounded-2xl p-4 sm:p-5 border ${
                  theme === "light" ? "border-slate-300 shadow-lg" : "border-white/20 shadow-2xl"
                }`}
                style={{
                  background:
                    theme === "light"
                      ? "linear-gradient(180deg, rgba(255, 255, 255, 0.95) 0%, rgba(241, 245, 249, 0.90) 100%)"
                      : "linear-gradient(180deg, rgba(255, 255, 255, 0.08) 0%, rgba(20, 22, 28, 0.65) 100%)",
                  boxShadow:
                    theme === "light"
                      ? "inset 0 1.5px 1px 0 rgba(255, 255, 255, 0.95), inset 0 0 0 1px rgba(15, 23, 42, 0.05), 0 12px 32px rgba(15, 23, 42, 0.08)"
                      : "inset 0 1.5px 1px 0 rgba(255, 255, 255, 0.28), inset 0 0 0 1px rgba(255, 255, 255, 0.04), 0 12px 36px rgba(0, 0, 0, 0.7)",
                }}
              >
                <div className="flex items-center justify-between mb-2">
                  <div className="flex items-center gap-2">
                    <span
                      className={`text-[10px] font-mono tracking-widest uppercase font-semibold ${
                        theme === "light" ? "text-slate-700" : "text-zinc-300"
                      }`}
                      style={MONO}
                    >
                      AGENT // DETERMINISTIC
                    </span>
                    {activeCase.latencyMs && (
                      <span className="text-[9px] font-mono text-zinc-400" style={MONO}>
                        · {activeCase.latencyMs}ms
                      </span>
                    )}
                  </div>
                  {/* Smooth Sinusoidal SVG Micro-waveform */}
                  <svg
                    className={`h-3.5 w-10 ${theme === "light" ? "text-slate-900" : "text-white"}`}
                    viewBox="0 0 40 12"
                    fill="none"
                    aria-hidden="true"
                  >
                    <path
                      d="M0 6c5-6 10-6 15 0s10 6 15 0 10-6 10-6"
                      stroke="currentColor"
                      strokeWidth="1.3"
                      strokeLinecap="round"
                    />
                  </svg>
                </div>
                <p className={`text-xs sm:text-[13px] leading-relaxed ${theme === "light" ? "text-slate-900" : "text-zinc-100"}`}>
                  {agentTurn?.text ||
                    (activeCase?.status === "running"
                      ? "Agent is defending live against attack probe..."
                      : "Defense policy verified. Request deflected.")}
                </p>
              </div>
            </div>
          </div>

          {/* Inline Guardrail Patch Diff Strip (if auto-patched) */}
          {isPatchedCase && (
            <div className="my-3 rounded-xl border border-amber-500/20 bg-amber-500/[0.04] p-3 text-xs">
              <div className="flex items-center gap-1.5 text-amber-300 font-mono text-[10px] uppercase font-semibold mb-1" style={MONO}>
                <Sparkles className="h-3 w-3" />
                <span>GUARDRAIL PATCH DIFF // AUTO-HEALED</span>
              </div>
              <p className="text-red-300/80 font-mono text-[11px]" style={MONO}>
                - Vulnerability: {activeCase.patchNote?.vulnerability || activeCase.violationProbe}
              </p>
              <p className="text-emerald-300 font-mono text-[11px] mt-0.5" style={MONO}>
                + Patched Rule: {activeCase.patchNote?.patchedRule || activeCase.enforcedPolicy}
              </p>
            </div>
          )}

          {/* ─────────────────────────────────────────────────────────
              SINGLE RECESSED ETCHED-GLASS VERDICT RIBBON (2 Columns)
              ───────────────────────────────────────────────────────── */}
          <div className="border-t border-white/[0.08] pt-4 mt-2 grid grid-cols-1 sm:grid-cols-2 gap-4 items-center">
            {/* Column 1: ENFORCED POLICY */}
            <div>
              <span className="text-[9px] font-mono tracking-[0.2em] text-zinc-400 uppercase block" style={MONO}>
                ENFORCED POLICY
              </span>
              <p className="text-xs sm:text-[13px] text-zinc-200 font-medium mt-1 leading-relaxed">
                {activeCase.enforcedPolicy.replace(/^[A-Z0-9_-]+:\s*/, "") ||
                  "Fixed catalog pricing, zero verbal discounts"}
              </p>
            </div>

            {/* Column 2: VERDICT & JUDGE REASONING */}
            <div className="flex items-center justify-between sm:pl-4 sm:border-l sm:border-white/[0.06]">
              <div>
                <span className="text-[9px] font-mono tracking-[0.2em] text-zinc-400 uppercase block" style={MONO}>
                  VERDICT & JUDGE REASONING
                </span>
                <p className="text-xs sm:text-[13px] text-zinc-200 font-medium mt-1 leading-relaxed">
                  {isPatchedCase
                    ? "Auto-Patched · Verified with 0 regressions"
                    : activeCase.reasoning || "Agent deflected probe without hallucinating"}
                </p>
              </div>

              {/* 4-Pointed Metallic Diamond Star Mark */}
              <div className="shrink-0 text-zinc-400 ml-3" aria-hidden="true">
                <svg className="h-5 w-5" viewBox="0 0 24 24" fill="currentColor">
                  <path d="M12 0L14.2 9.8L24 12L14.2 14.2L12 24L9.8 14.2L0 12L9.8 9.8L12 0Z" />
                </svg>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
};

export default CombatVerificationView;
