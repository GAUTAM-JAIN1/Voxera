"use client";

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AlertTriangle, ChevronDown, ChevronRight, Loader2, Lock, RefreshCw, RotateCcw, Send, ShieldAlert, X } from "lucide-react";
import { useVoxeraStore, mapBackendAgentToWorkspace } from "@/store/useVoxeraStore";
import { getAuthToken, claimAgentToWorkspace } from "@/lib/api";
import { toast } from "sonner";
import {
  RefineApiError, applyRefinement, getRefineState, getVersionDiff, proposeRefinement, rollbackAgentVersion,
  type ApplyResult, type DiffEntry, type PolicyItem, type RefineAction, type RefineProposal, type RefineState,
  type Resolution, type ScopedRetestReport, type VersionDiff,
} from "@/lib/refineApi";

export interface RefineChatDrawerProps {
  isOpen: boolean;
  onClose: () => void;
  agentId: string;
  agentName: string;
  onRefined?: (newVersion: number) => void;
}

type Tab = "chat" | "brain" | "versions";
type Tone = "green" | "amber" | "red" | "neutral";

const TONE: Record<Tone, string> = {
  green: "var(--accent-emerald)", amber: "var(--accent-amber)", red: "var(--accent-crimson)", neutral: "var(--text-secondary)",
};
const mix = (c: string, pct: number) => `color-mix(in srgb, ${c} ${pct}%, transparent)`;
const MONO: React.CSSProperties = { fontFamily: "var(--font-mono), 'JetBrains Mono', ui-monospace, monospace" };
const LAYER_LABEL: Record<RefineAction["layer"], [string, Tone]> = {
  data: ["Layer 1 · Data · Instant", "green"],
  policy: ["Layer 2 · Policy", "neutral"],
  safety_blocked: ["Layer 3 · Safety Blocked", "red"],
};
const STARTERS = [
  ["Mark an item out of stock", "Mark  out of stock"],
  ["Change a menu price", "Change the price of  to ₹"],
  ["Add a new policy rule", "Add a rule: "],
];

const inr = (v: unknown) => (Number.isFinite(Number(v)) ? `₹${Number(v)}` : "₹?");
const when = (iso: string | null) => (iso ? new Date(iso).toLocaleString() : "");
const errMsg = (e: unknown) => (e instanceof RefineApiError ? e.detail : e instanceof Error ? e.message : "Something went wrong");

function describe(a: RefineAction, ruleOf: (id?: string | null) => string): string {
  switch (a.op) {
    case "toggle_stock": return `${a.in_stock === false ? "Mark out of stock" : a.in_stock === true ? "Mark back in stock" : "Toggle stock"}: ${a.target}`;
    case "update_price": return `Set price of ${a.target}${a.variant ? ` (${a.variant})` : ""} to ${inr(a.price)}`;
    case "add_item": return `Add item "${a.name ?? a.target}" at ${inr(a.price)}`;
    case "toggle_slot": return `${a.active === false ? "Disable" : a.active === true ? "Enable" : "Toggle"} slot ${a.target}`;
    case "add_policy": return `Add ${a.policy_category ?? "general"} rule: ${a.rule_text}`;
    case "edit_policy": return `Edit "${ruleOf(a.target)}" → ${a.rule_text}`;
    case "remove_policy": return `Remove rule: ${ruleOf(a.target)}`;
    default: return a.reason || "Blocked by the safety guard";
  }
}

function Badge({ tone = "neutral", children }: { tone?: Tone; children: React.ReactNode }) {
  const c = TONE[tone];
  return (
    <span className="inline-flex shrink-0 items-center gap-1 rounded-full px-2 py-0.5 text-[10px] font-semibold tracking-wide"
      style={{ color: c, background: mix(c, 12), border: `1px solid ${mix(c, 35)}` }}>{children}</span>
  );
}

function Box({ children, tone, role }: { children: React.ReactNode; tone?: Tone; role?: string }) {
  return (
    <div role={role} className="space-y-2 rounded-2xl p-3 text-xs"
      style={{
        color: "var(--text-primary)", background: tone ? mix(TONE[tone], 10) : "var(--glass-recessed-bg)",
        border: `1px solid ${tone ? mix(TONE[tone], 35) : "var(--glass-recessed-border)"}`,
      }}>{children}</div>
  );
}

const Muted = ({ children }: { children: React.ReactNode }) => <p className="text-[11px]" style={{ color: "var(--text-muted)" }}>{children}</p>;
const Label = ({ children }: { children: React.ReactNode }) => <span className="telemetry">{children}</span>;

function ConflictRow({ c, value, onChange }: { c: RefineProposal["conflicts"][number]; value?: Resolution; onChange: (r: Resolution) => void }) {
  return (
    <div className="space-y-2 rounded-xl p-2.5" style={{ border: `1px solid ${mix(TONE.amber, 40)}` }}>
      <div className="flex items-center gap-1.5 text-[11px] font-semibold" style={{ color: TONE.amber }}>
        <AlertTriangle className="h-3 w-3" /> Conflicts with an existing rule
      </div>
      <div className="rounded-lg p-2" style={{ background: mix(TONE.red, 12), border: `1px solid ${mix(TONE.red, 30)}` }}>
        <Label>Existing rule</Label><p className="mt-1">{c.existing_rule}</p>
      </div>
      <div className="rounded-lg p-2" style={{ background: mix(TONE.green, 12), border: `1px solid ${mix(TONE.green, 30)}` }}>
        <Label>Proposed rule</Label><p className="mt-1">{c.proposed_rule}</p>
      </div>
      {c.reason && <Muted>{c.reason}</Muted>}
      <div role="radiogroup" aria-label="Resolve conflict" className="glass-input-etched grid grid-cols-2 gap-1 rounded-full p-1">
        {(["replace", "keep_existing"] as const).map((opt) => (
          <button key={opt} type="button" role="radio" aria-checked={value === opt} onClick={() => onChange(opt)}
            className="rounded-full px-3 py-1.5 text-[11px] font-semibold transition-colors"
            style={value === opt ? { background: "var(--btn-white-bg)", color: "var(--btn-white-text)" } : { color: "var(--text-secondary)" }}>
            {opt === "replace" ? "Replace Existing" : "Keep Existing"}
          </button>
        ))}
      </div>
    </div>
  );
}

function RetestReport({ r }: { r: ScopedRetestReport }) {
  const [open, setOpen] = useState(false);
  return (
    <Box>
      <div className="flex items-center justify-between gap-2">
        <Label>Impact-scoped re-test</Label>
        {r.retested ? <Badge tone={r.failed > 0 ? "red" : "green"}>{r.passed} passed · {r.failed} failed</Badge> : <Badge>Skipped</Badge>}
      </div>
      <p className="text-sm font-semibold">{r.tests_run} / {r.total_suite_size} tests · {r.credits_saved_pct}% credits saved</p>
      {r.skipped_reason && <Muted>{r.skipped_reason}</Muted>}
      {r.results.length > 0 && (
        <>
          <button type="button" onClick={() => setOpen((o) => !o)} className="flex items-center gap-1 text-[11px] font-semibold" style={{ color: "var(--text-secondary)" }}>
            {open ? <ChevronDown className="h-3 w-3" /> : <ChevronRight className="h-3 w-3" />} Case details
          </button>
          {open && r.results.map((x) => (
            <div key={x.id} className="space-y-1 rounded-lg p-2" style={{ border: "1px solid var(--glass-recessed-border)" }}>
              <div className="flex items-center gap-2"><Badge tone={x.passed ? "green" : "red"}>{x.passed ? "PASS" : "FAIL"}</Badge><span className="font-semibold">{x.id} · {x.title}</span></div>
              {x.judge_reasoning && <Muted>{x.judge_reasoning}</Muted>}
              {!x.passed && x.vulnerability && <p style={{ color: TONE.red }}>{x.vulnerability}</p>}
            </div>
          ))}
        </>
      )}
    </Box>
  );
}

function DiffLine({ sign, tone, text }: { sign: string; tone: Tone; text: string }) {
  return <div className="flex gap-2 text-xs"><span style={{ ...MONO, color: TONE[tone] }}>{sign}</span><span style={{ color: "var(--text-primary)" }}>{text}</span></div>;
}

function DiffView({ d }: { d: VersionDiff }) {
  const name = (e: DiffEntry) => String(e.name ?? e.id);
  const changes = (b: DiffEntry, a: DiffEntry) =>
    ["price", "in_stock", "name"].filter((k) => b[k] !== a[k]).map((k) => `${k}: ${String(b[k])} → ${String(a[k])}`).join(", ");
  const rows = [
    ...d.added.map((p) => <DiffLine key={`a${p.id}`} sign="+" tone="green" text={`[${p.category}] ${p.rule_text}`} />),
    ...d.removed.map((p) => <DiffLine key={`r${p.id}`} sign="-" tone="red" text={`[${p.category}] ${p.rule_text}`} />),
    ...d.modified.map((m) => <DiffLine key={`m${m.id}`} sign="~" tone="amber" text={`${m.before.rule_text} → ${m.after.rule_text}`} />),
    ...d.catalog.added.map((e, i) => <DiffLine key={`ca${i}`} sign="+" tone="green" text={`Item ${name(e)} (${inr(e.price)})`} />),
    ...d.catalog.removed.map((e, i) => <DiffLine key={`cr${i}`} sign="-" tone="red" text={`Item ${name(e)}`} />),
    ...d.catalog.modified.map((m) => <DiffLine key={`cm${m.id}`} sign="~" tone="amber" text={`Item ${name(m.after)}: ${changes(m.before, m.after)}`} />),
  ];
  return <Box>{rows.length ? <div className="space-y-1.5">{rows}</div> : <Muted>No differences between these versions.</Muted>}</Box>;
}

function DrawerBody({ onClose, agentId, agentName, onRefined }: Omit<RefineChatDrawerProps, "isOpen">) {
  const theme = useVoxeraStore((s) => s.theme);
  const authed = !!getAuthToken();
  const inputRef = useRef<HTMLInputElement | null>(null);
  const [tab, setTab] = useState<Tab>("chat");
  const [state, setState] = useState<RefineState | null>(null);
  const [stateError, setStateError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  const [input, setInput] = useState("");
  const [asked, setAsked] = useState<string | null>(null);
  const [proposal, setProposal] = useState<RefineProposal | null>(null);
  const [resolutions, setResolutions] = useState<Record<string, Resolution>>({});
  const [runRetest, setRunRetest] = useState(false);
  const [busy, setBusy] = useState<"propose" | "apply" | null>(null);
  const [result, setResult] = useState<ApplyResult | null>(null);
  const [chatError, setChatError] = useState<string | null>(null);

  const [fromV, setFromV] = useState<number | null>(null);
  const [toV, setToV] = useState<number | null>(null);
  const [diff, setDiff] = useState<VersionDiff | null>(null);
  const [confirmV, setConfirmV] = useState<number | null>(null);
  const [verBusy, setVerBusy] = useState(false);
  const [verMsg, setVerMsg] = useState<{ tone: Tone; text: string } | null>(null);
  const [claiming, setClaiming] = useState(false);

  const load = useCallback(async () => {
    setLoading(true);
    setStateError(null);
    try {
      setState(await getRefineState(agentId));
    } catch (e) {
      setStateError(e instanceof RefineApiError && e.status === 404 ? "This agent isn't in your workspace. Claim it first to refine it." : errMsg(e));
    } finally {
      setLoading(false);
    }
  }, [agentId]);

  const handleClaim = async () => {
    setClaiming(true);
    try {
      const claimedAgent = await claimAgentToWorkspace(agentId);
      const mapped = mapBackendAgentToWorkspace(claimedAgent);
      useVoxeraStore.getState().addOrUpdateWorkspaceAgent(mapped);
      await load();
      toast.success("Agent claimed to your workspace!");
    } catch (e) {
      toast.error(errMsg(e));
    } finally {
      setClaiming(false);
    }
  };

  useEffect(() => { if (authed) void load(); }, [authed, load]);
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") onClose(); };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const ruleOf = useMemo(() => {
    const all: PolicyItem[] = state ? [...state.policies.data, ...state.policies.policy, ...state.policies.safety] : [];
    return (id?: string | null) => all.find((p) => p.id === id)?.rule_text ?? String(id ?? "rule");
  }, [state]);

  const send = async (text: string) => {
    const message = text.trim();
    if (!message || busy) return;
    setInput(""); setAsked(message); setProposal(null); setResult(null); setChatError(null); setBusy("propose");
    try {
      const p = await proposeRefinement(agentId, message);
      setProposal(p);
      setResolutions(Object.fromEntries(p.conflicts.map((c) => [c.existing_policy_id, c.suggested_resolution])));
      setRunRetest(p.requires_retest);
    } catch (e) {
      setChatError(errMsg(e));
    } finally {
      setBusy(null);
    }
  };

  const apply = async () => {
    if (!proposal || busy) return;
    setBusy("apply"); setChatError(null);
    try {
      const res = await applyRefinement(agentId, {
        proposal, conflict_resolutions: proposal.conflicts.length ? resolutions : undefined, run_scoped_retest: runRetest,
      });
      setResult(res); setProposal(null);
      await load();
      if (res.applied.length > 0) onRefined?.(res.version);
    } catch (e) {
      setChatError(errMsg(e)); // proposal stays on screen so the owner can fix and retry
    } finally {
      setBusy(null);
    }
  };

  const versions = state?.versions ?? [];
  const a = fromV ?? versions[1]?.version;
  const b = toV ?? versions[0]?.version;

  const compare = async () => {
    if (a === undefined || b === undefined) return;
    setVerBusy(true); setVerMsg(null);
    try { setDiff(await getVersionDiff(agentId, a, b)); } catch (e) { setDiff(null); setVerMsg({ tone: "red", text: errMsg(e) }); } finally { setVerBusy(false); }
  };

  const rollback = async (v: number) => {
    setVerBusy(true); setVerMsg(null);
    try {
      const res = await rollbackAgentVersion(agentId, v);
      setConfirmV(null); setDiff(null);
      setVerMsg({ tone: "green", text: `Rolled back to v${v}. Now live as v${res.version}.` });
      await load();
      onRefined?.(res.version);
    } catch (e) {
      setVerMsg({ tone: "red", text: errMsg(e) });
    } finally {
      setVerBusy(false);
    }
  };

  const actionable = !!proposal && proposal.actions.some((x) => x.layer !== "safety_blocked");
  const unresolved = !!proposal && proposal.conflicts.some((c) => !resolutions[c.existing_policy_id]);
  const selectStyle: React.CSSProperties = { color: "var(--text-primary)", colorScheme: theme === "light" ? "light" : "dark" };

  const brain = state && (
    <div className="space-y-4">
      {([["Safety Kernel", state.policies.safety, true], ["Policy Rules", state.policies.policy, false], ["Data Rules", state.policies.data, false]] as const).map(([title, rules, lock]) => (
        <section key={title} className="space-y-1.5">
          <div className="flex items-center gap-1.5"><Label>{title}</Label>{lock && <Badge tone="amber"><Lock className="h-2.5 w-2.5" /> Locked</Badge>}</div>
          {rules.length === 0 ? <Muted>No active rules.</Muted> : rules.map((p) => (
            <Box key={p.id}><div className="flex items-start gap-2"><Badge>{p.category}</Badge><span>{p.rule_text}</span></div></Box>
          ))}
        </section>
      ))}
      <section className="space-y-1.5">
        <Label>Catalog</Label>
        {state.catalog_items.length === 0 ? <Muted>No catalog items yet.</Muted> : state.catalog_items.map((i) => (
          <Box key={i.id}>
            <div className="flex items-center justify-between gap-2"><span className="font-semibold">{i.name}</span><Badge tone={i.in_stock ? "green" : "red"}>{i.in_stock ? "In Stock" : "Out of Stock"}</Badge></div>
            <div style={{ color: "var(--text-secondary)" }}>{inr(i.price)}{i.category ? ` · ${i.category}` : ""}{i.variants.length > 0 && ` · ${i.variants.map((v) => `${v.label} ${inr(v.price)}`).join(" / ")}`}</div>
          </Box>
        ))}
      </section>
      {state.service_slots.length > 0 && (
        <section className="space-y-1.5">
          <Label>Service slots</Label>
          {state.service_slots.map((s) => (
            <Box key={s.id}><div className="flex items-center justify-between gap-2"><span>{s.slot_label} · {s.booked_count}/{s.capacity} booked</span><Badge tone={s.is_active ? "green" : "neutral"}>{s.is_active ? "Active" : "Off"}</Badge></div></Box>
          ))}
        </section>
      )}
    </div>
  );

  return (
    <div className="fixed inset-0 z-[60] flex justify-end" role="dialog" aria-modal="true" aria-label={`Refine ${agentName}`}
      onClick={(e) => { e.stopPropagation(); if (e.target === e.currentTarget) onClose(); }}
      style={{ background: theme === "light" ? "rgba(2, 6, 23, 0.4)" : "rgba(0, 0, 0, 0.65)", backdropFilter: "blur(6px)", WebkitBackdropFilter: "blur(6px)" }}>
      <style>{`@keyframes vx-drawer-in{from{transform:translate3d(100%,0,0)}to{transform:translate3d(0,0,0)}}.vx-drawer{animation:vx-drawer-in 320ms var(--ease-out) both}@media (prefers-reduced-motion:reduce){.vx-drawer{animation:none}}`}</style>
      <aside className="vx-drawer h-full w-full max-w-[460px]">
        <div className="glass-panel-elevated flex h-full flex-col" style={{ "--r": "28px 0 0 28px" } as React.CSSProperties}>
          <header className="flex items-start justify-between gap-3 p-5 pb-3">
            <div className="min-w-0">
              <span className="telemetry">REFINE // CHAT-TO-TUNE</span>
              <h3 className="mt-0.5 truncate text-lg font-bold tracking-tight" style={{ color: "var(--text-primary)", fontFamily: "var(--font-display, var(--font-sans))" }}>{agentName}</h3>
              <div className="mt-1.5 flex items-center gap-1.5">
                <Badge tone="green">{state ? `v${state.active_version}` : "v…"}</Badge>
                {state && <Badge>{state.business_type}</Badge>}
              </div>
            </div>
            <button type="button" onClick={onClose} aria-label="Close refine drawer" className="btn-glass h-8 w-8 shrink-0"><X className="h-4 w-4" /></button>
          </header>

          <nav role="tablist" className="glass-input-etched mx-5 grid grid-cols-3 gap-1 rounded-full p-1">
            {([["chat", "Refine Chat"], ["brain", "Live Brain"], ["versions", "Versions"]] as const).map(([id, label]) => (
              <button key={id} type="button" role="tab" aria-selected={tab === id} onClick={() => setTab(id)}
                className="rounded-full px-2 py-1.5 text-[11px] font-semibold transition-colors"
                style={tab === id ? { background: "var(--btn-white-bg)", color: "var(--btn-white-text)" } : { color: "var(--text-secondary)" }}>{label}</button>
            ))}
          </nav>

          <div className="min-h-0 flex-1 space-y-3 overflow-y-auto p-5" data-lenis-prevent>
            {!authed && <Box tone="amber" role="alert"><p className="font-semibold">Sign in to refine this agent.</p><Muted>Refinements are saved to your workspace, so an account is required.</Muted></Box>}
            {authed && stateError && (
              stateError.includes("isn't in your workspace") || stateError.includes("Claim it first") ? (
                <Box tone="amber" role="alert">
                  <div className="flex flex-col gap-2.5">
                    <div>
                      <p className="font-semibold" style={{ color: TONE.amber }}>Workspace Ownership Required</p>
                      <Muted>{stateError}</Muted>
                    </div>
                    <button
                      type="button"
                      onClick={handleClaim}
                      disabled={claiming}
                      className="flex w-fit items-center gap-1.5 rounded-full px-3.5 py-1.5 text-xs font-semibold text-white shadow-sm transition-all disabled:opacity-50"
                      style={{ background: "var(--accent-emerald)" }}
                    >
                      {claiming ? <Loader2 className="h-3 w-3 animate-spin" /> : null}
                      {claiming ? "Claiming agent..." : "Claim to My Workspace"}
                    </button>
                  </div>
                </Box>
              ) : (
                <Box tone="red" role="alert">{stateError}</Box>
              )
            )}

            {authed && tab === "chat" && (
              <>
                <Muted>Tell the agent what to change in plain Hinglish or English. Nothing is applied until you approve it.</Muted>
                <div className="flex flex-wrap gap-1.5">
                  {STARTERS.map(([label, fill]) => (
                    <button key={label} type="button" className="glass-pill px-3 py-1.5 text-[11px] font-medium" style={{ color: "var(--text-secondary)" }}
                      onClick={() => { setInput(fill); inputRef.current?.focus(); }}>{label}</button>
                  ))}
                </div>
                {asked && <div className="ml-auto w-fit max-w-[85%] rounded-2xl rounded-br-sm px-3 py-2 text-xs" style={{ background: "var(--btn-white-bg)", color: "var(--btn-white-text)" }}>{asked}</div>}
                {busy === "propose" && <Muted><Loader2 className="mr-1 inline h-3 w-3 animate-spin" />Analysing your request…</Muted>}
                {chatError && <Box tone="red" role="alert">{chatError}</Box>}

                {proposal && (
                  <Box>
                    {proposal.refusals.length > 0 && (
                      <div role="alert" className="flex gap-2 rounded-xl p-2.5" style={{ background: mix(TONE.red, 14), border: `1px solid ${mix(TONE.red, 45)}`, color: "var(--text-primary)" }}>
                        <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0" style={{ color: TONE.red }} />
                        <div className="space-y-1"><p className="font-semibold">Blocked by the safety kernel</p>{proposal.refusals.map((r, i) => <p key={i}>{r}</p>)}</div>
                      </div>
                    )}
                    {proposal.actions.length === 0 && <Muted>I couldn&apos;t find a change to make. Try rephrasing.</Muted>}
                    {proposal.actions.map((x, i) => {
                      const [label, tone] = LAYER_LABEL[x.layer];
                      return <div key={i} className="space-y-1"><Badge tone={tone}>{label}</Badge><p>{describe(x, ruleOf)}</p></div>;
                    })}
                    {proposal.conflicts.map((c) => (
                      <ConflictRow key={c.existing_policy_id} c={c} value={resolutions[c.existing_policy_id]}
                        onChange={(r) => setResolutions((prev) => ({ ...prev, [c.existing_policy_id]: r }))} />
                    ))}
                    <label className="flex items-center justify-between gap-2 pt-1">
                      <span className="flex items-center gap-2">
                        <input type="checkbox" checked={runRetest && proposal.requires_retest} disabled={!proposal.requires_retest} onChange={(e) => setRunRetest(e.target.checked)} />
                        Run impact-scoped re-test
                      </span>
                      {proposal.requires_retest ? <Badge tone="amber">{proposal.affected_test_categories.join(" · ")}</Badge> : <Badge tone="green">0 LLM credits needed</Badge>}
                    </label>
                    <div className="flex gap-2 pt-1">
                      <button type="button" className="btn-white flex-1 px-4 py-2 text-xs" disabled={!actionable || unresolved || busy !== null} onClick={() => void apply()}>
                        {busy === "apply" ? <><Loader2 className="h-3 w-3 animate-spin" /> Applying…</> : "Apply changes"}
                      </button>
                      <button type="button" className="btn-glass px-4 py-2 text-xs" disabled={busy !== null} onClick={() => { setProposal(null); setChatError(null); }}>Discard</button>
                    </div>
                    {unresolved && <Muted>Choose Replace or Keep for every conflict to continue.</Muted>}
                  </Box>
                )}

                {result && (
                  <>
                    <Box tone={result.applied.length ? "green" : "amber"}>
                      <p className="font-semibold">{result.applied.length ? `Applied. Agent is now v${result.version}.` : `No changes were applied. Still on v${result.version}.`}</p>
                      {result.applied.map((t, i) => <DiffLine key={`a${i}`} sign="+" tone="green" text={t} />)}
                      {result.skipped.map((t, i) => <DiffLine key={`s${i}`} sign="·" tone="amber" text={t} />)}
                    </Box>
                    {result.retest_error && <Box tone="amber" role="alert">{result.retest_error}</Box>}
                    {result.retest_report && <RetestReport r={result.retest_report} />}
                  </>
                )}
              </>
            )}

            {authed && tab === "brain" && (
              <>
                <button type="button" className="btn-glass px-3 py-1.5 text-[11px]" disabled={loading} onClick={() => void load()}>
                  <RefreshCw className={`h-3 w-3 ${loading ? "animate-spin" : ""}`} /> Refresh
                </button>
                {brain ?? (loading ? <Muted>Loading…</Muted> : null)}
              </>
            )}

            {authed && tab === "versions" && (
              <>
                {verMsg && <Box tone={verMsg.tone} role="status">{verMsg.text}</Box>}
                {versions.length === 0 ? <Muted>No versions yet. The first applied change creates v1 (baseline) and v2.</Muted> : (
                  <>
                    <div className="space-y-2">
                      {versions.map((v) => (
                        <Box key={v.version}>
                          <div className="flex items-center justify-between gap-2">
                            <span className="font-semibold" style={MONO}>v{v.version}</span>
                            {v.version === state?.active_version ? <Badge tone="green">Current</Badge> : confirmV === v.version ? (
                              <span className="flex items-center gap-1.5">
                                <button type="button" className="btn-white px-3 py-1 text-[11px]" disabled={verBusy} onClick={() => void rollback(v.version)}>Confirm</button>
                                <button type="button" className="btn-glass px-3 py-1 text-[11px]" onClick={() => setConfirmV(null)}>Cancel</button>
                              </span>
                            ) : v.version < (state?.active_version ?? 0) ? (
                              <button type="button" className="btn-glass px-3 py-1 text-[11px]" disabled={verBusy} onClick={() => setConfirmV(v.version)}><RotateCcw className="h-3 w-3" /> Roll back</button>
                            ) : null}
                          </div>
                          <p>{v.change_summary || "No summary"}</p>
                          <Muted>{when(v.created_at)}</Muted>
                          {confirmV === v.version && <Muted>Restores v{v.version}&apos;s rules as a new version. History is kept.</Muted>}
                        </Box>
                      ))}
                    </div>
                    <div className="flex flex-wrap items-center gap-2">
                      <Label>Compare</Label>
                      {([[a, setFromV], [b, setToV]] as const).map(([val, set], idx) => (
                        <select key={idx} aria-label={idx === 0 ? "From version" : "To version"} value={val ?? ""} onChange={(e) => set(Number(e.target.value))} className="glass-input-etched h-8 rounded-full px-3 text-xs" style={selectStyle}>
                          {versions.map((v) => <option key={v.version} value={v.version}>v{v.version}</option>)}
                        </select>
                      ))}
                      <button type="button" className="btn-glass px-3 py-1.5 text-[11px]" disabled={verBusy || a === undefined || b === undefined || a === b} onClick={() => void compare()}>
                        {verBusy ? <Loader2 className="h-3 w-3 animate-spin" /> : "Show diff"}
                      </button>
                    </div>
                    {diff && <DiffView d={diff} />}
                  </>
                )}
              </>
            )}
          </div>

          {authed && tab === "chat" && (
            <footer className="p-5 pt-0">
              <div className="glass-input-etched flex h-11 items-center rounded-full pl-5 pr-1.5 focus-within:ring-1 focus-within:ring-white/30">
                <input ref={inputRef} value={input} onChange={(e) => setInput(e.target.value)} maxLength={2000} disabled={busy !== null}
                  onKeyDown={(e) => { if (e.key === "Enter") void send(input); }}
                  placeholder="e.g. Galouti Kebab out of stock kar do" className="h-full min-w-0 flex-1 bg-transparent text-xs outline-none"
                  style={{ color: "var(--text-primary)" }} />
                <button type="button" className="btn-white h-8 w-8" aria-label="Send" disabled={!input.trim() || busy !== null} onClick={() => void send(input)}>
                  {busy === "propose" ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Send className="h-3.5 w-3.5" />}
                </button>
              </div>
            </footer>
          )}
        </div>
      </aside>
    </div>
  );
}

/** Mounts the body only while open, so every open starts fresh and re-fetches /state (and a new agentId resets it). */
export function RefineChatDrawer({ isOpen, ...rest }: RefineChatDrawerProps) {
  if (!isOpen) return null;
  return <DrawerBody key={rest.agentId} {...rest} />;
}

export default RefineChatDrawer;
