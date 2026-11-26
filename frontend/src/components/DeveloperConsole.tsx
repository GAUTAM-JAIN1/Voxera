"use client";

import { useCallback, useEffect, useState, type CSSProperties } from "react";
import Link from "next/link";
import { Activity, ArrowLeft, Check, ChevronDown, ChevronRight, Copy, GitCompare, Play, RefreshCw, ShieldAlert, Terminal, Webhook } from "lucide-react";
import { API_BASE, getAuthToken } from "@/lib/api";
import { getRefineState, getVersionDiff, type DiffEntry, type RefineState, type VersionDiff } from "@/lib/refineApi";

/* ───────── types + compact fetch helper (mirrors backend/routers/dev_router.py) ───────── */
interface Trace { id: string; session_id: string; turn_index: number; stt_ms: number; llm_ms: number; tool_ms: number; tts_ms: number; total_ms: number; fsm_state: string; tools_called_json: unknown[]; guard_triggered: boolean; created_at: string | null }
interface TracesResp { agent_id: string; summary: { total_traces: number; avg_stt_ms: number; avg_llm_ms: number; avg_tool_ms: number; avg_total_ms: number; guard_triggers_count: number }; traces: Trace[] }
interface Delivery { id: string; order_id: string; channel: string; status: string; attempts: number; http_status: number | null; last_error: string | null; payload_json: Record<string, unknown>; next_retry_at: string | null; created_at: string | null; updated_at: string | null }
interface WebhooksResp { agent_id: string; webhook_url: string | null; webhook_configured: boolean; deliveries: Delivery[] }
interface ReplayResult { outbox_id: string; channel: string; status: string; http_status: number | null; latency_ms: number; signature: string | null; error: string | null }
interface EmbedResp { agent_id: string; agent_name: string; active_version: number; webhook_header: string; widget_html: string; curl_voice_turn: string; verify_hmac_node: string; verify_hmac_python: string }

class DevApiError extends Error {
  constructor(readonly status: number, message: string) { super(message); this.name = "DevApiError"; }
}
const statusOf = (e: unknown): number => (e as { status?: number } | null)?.status ?? 0;
const msgOf = (e: unknown): string => (e instanceof Error ? e.message : "Request failed");

async function devFetch<T>(agentId: string, path: string, method: "GET" | "POST" = "GET"): Promise<T> {
  const headers: Record<string, string> = { Accept: "application/json" };
  const token = getAuthToken();
  if (token) headers["Authorization"] = `Bearer ${token}`;
  let res: Response;
  try {
    res = await fetch(`${API_BASE}/api/agents/${encodeURIComponent(agentId)}/dev${path}`, { method, headers, cache: "no-store" });
  } catch {
    throw new DevApiError(0, "Network error. Check your connection.");
  }
  const body: unknown = await res.json().catch(() => null);
  if (!res.ok) {
    const d = (body as { detail?: unknown } | null)?.detail;
    throw new DevApiError(res.status, typeof d === "string" ? d : `Request failed (${res.status})`);
  }
  return body as T;
}

/* ───────── small UI atoms ───────── */
const R = (n: number) => ({ "--r": `${n}px` }) as CSSProperties;
const mono = "font-[family-name:var(--font-mono),ui-monospace,monospace]";
const tint = (c: string, pct = 14) => ({ background: `color-mix(in srgb, var(${c}) ${pct}%, transparent)`, color: `var(${c})` }) as CSSProperties;
const statusVar = (s: string) => (s === "sent" ? "--accent-emerald" : s === "failed" ? "--accent-crimson" : "--accent-amber");
const SEG = { stt: "--silver-dim", llm: "--accent-emerald", tool: "--accent-amber", tts: "--text-faint" } as const;

function Badge({ c, children }: { c: string; children: React.ReactNode }) {
  return <span className={`${mono} inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[10px]`} style={tint(c)}>{children}</span>;
}

function useCopy() {
  const [done, setDone] = useState<string | null>(null);
  const copy = async (key: string, text: string) => {
    try { await navigator.clipboard.writeText(text); setDone(key); setTimeout(() => setDone((d) => (d === key ? null : d)), 1500); } catch { /* clipboard blocked */ }
  };
  return { done, copy };
}

function Kpi({ label, value, c }: { label: string; value: string | number; c?: string }) {
  return (
    <div className="glass-panel p-4" style={R(16)}>
      <div className="telemetry">{label}</div>
      <div className={`${mono} mt-2 text-2xl text-[var(--text-primary)]`} style={c ? { color: `var(${c})` } : undefined}>{value}</div>
    </div>
  );
}

function Empty({ text }: { text: string }) {
  return <div className="glass-recessed rounded-2xl p-8 text-center text-sm text-[var(--text-muted)]">{text}</div>;
}

/* ───────── Tab 1: latency waterfall ───────── */
function TraceRow({ t, max }: { t: Trace; max: number }) {
  const [open, setOpen] = useState(false);
  const segs = [["STT", "stt", t.stt_ms], ["LLM", "llm", t.llm_ms], ["Tool", "tool", t.tool_ms], ["TTS", "tts", t.tts_ms]] as const;
  return (
    <div className="glass-recessed rounded-2xl p-3">
      <div className="flex flex-wrap items-center gap-2">
        <span className={`${mono} text-xs text-[var(--text-secondary)]`}>#{t.turn_index}</span>
        <span className={`${mono} text-[10px] text-[var(--text-faint)]`}>{t.session_id.slice(0, 10)}</span>
        {t.fsm_state && <Badge c="--silver-rim">{t.fsm_state}</Badge>}
        {t.guard_triggered && <Badge c="--accent-crimson"><ShieldAlert size={10} /> Guard triggered</Badge>}
        <span className={`${mono} ml-auto text-xs text-[var(--text-primary)]`}>{t.total_ms} ms</span>
      </div>
      <div className="mt-2 flex h-3 overflow-hidden rounded-full" style={{ width: `${Math.max(6, (t.total_ms / max) * 100)}%`, background: "var(--glass-pill-bg)" }}>
        {segs.map(([name, k, ms]) => ms > 0 && <div key={k} title={`${name} ${ms} ms`} style={{ width: `${(ms / t.total_ms) * 100}%`, background: `var(${SEG[k]})` }} />)}
      </div>
      <div className={`${mono} mt-1.5 flex flex-wrap gap-x-3 text-[10px] text-[var(--text-muted)]`}>
        {segs.map(([name, k, ms]) => <span key={k}><i className="mr-1 inline-block size-1.5 rounded-full" style={{ background: `var(${SEG[k]})` }} />{name} {ms}</span>)}
      </div>
      <button className="mt-2 flex items-center gap-1 text-[11px] text-[var(--text-secondary)]" onClick={() => setOpen(!open)} aria-expanded={open}>
        {open ? <ChevronDown size={12} /> : <ChevronRight size={12} />} tools_called_json ({t.tools_called_json.length})
      </button>
      {open && <pre className={`${mono} mt-1 max-h-56 overflow-auto rounded-lg p-3 text-[11px] text-[var(--text-secondary)]`} style={{ background: "var(--glass-recessed-bg)" }}>{JSON.stringify(t.tools_called_json, null, 2)}</pre>}
    </div>
  );
}

function TracesTab({ data }: { data: TracesResp }) {
  const s = data.summary;
  const max = Math.max(1, ...data.traces.map((t) => t.total_ms));
  return (
    <div className="space-y-4">
      <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
        <Kpi label="Total turns" value={s.total_traces} />
        <Kpi label="Avg LLM ms" value={s.avg_llm_ms} c={SEG.llm} />
        <Kpi label="Avg tool ms" value={s.avg_tool_ms} c={SEG.tool} />
        <Kpi label="Guard triggers" value={s.guard_triggers_count} c={s.guard_triggers_count ? "--accent-crimson" : undefined} />
      </div>
      {data.traces.length === 0 ? <Empty text="No call traces yet. Run a voice call or a voice turn against this agent to see latency here." /> : <div className="space-y-2">{data.traces.map((t) => <TraceRow key={t.id} t={t} max={max} />)}</div>}
    </div>
  );
}

/* ───────── Tab 2: policy diff ───────── */
const label = (x: DiffEntry) => String(x.rule_text ?? x.name ?? x.id ?? JSON.stringify(x));
function DiffLine({ sym, c, text, sub }: { sym: string; c: string; text: string; sub?: string }) {
  return (
    <div className={`${mono} flex gap-3 rounded-lg px-3 py-2 text-xs`} style={tint(c, 10)}>
      <span className="font-bold">{sym}</span>
      <span className="min-w-0 break-words text-[var(--text-primary)]">{text}{sub && <span className="block text-[var(--text-muted)] line-through">{sub}</span>}</span>
    </div>
  );
}

function DiffTab({ agentId, state }: { agentId: string; state: RefineState | null }) {
  const versions = state?.versions ?? [];
  const [from, setFrom] = useState<number | null>(null);
  const [to, setTo] = useState<number | null>(null);
  const [diff, setDiff] = useState<VersionDiff | null>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const f = from ?? versions[1]?.version ?? versions[0]?.version;
  const t = to ?? versions[0]?.version;
  if (!state || versions.length === 0) return <Empty text="No saved versions yet. Apply a refinement to create version history." />;
  const compare = async () => {
    if (!f || !t) return;
    setBusy(true); setErr(null);
    try { setDiff(await getVersionDiff(agentId, f, t)); } catch (e) { setErr(msgOf(e)); setDiff(null); } finally { setBusy(false); }
  };
  const sel = (v: number | undefined, set: (n: number) => void, name: string) => (
    <label className="flex items-center gap-2 text-xs text-[var(--text-muted)]">{name}
      <select value={v} onChange={(e) => set(Number(e.target.value))} className={`${mono} glass-input-etched rounded-lg px-2 py-1.5 text-xs text-[var(--text-primary)]`}>
        {versions.map((x) => <option key={x.version} value={x.version}>v{x.version}{x.change_summary ? ` – ${x.change_summary.slice(0, 40)}` : ""}</option>)}
      </select>
    </label>
  );
  const empty = diff && !diff.added.length && !diff.removed.length && !diff.modified.length && !diff.catalog.added.length && !diff.catalog.removed.length && !diff.catalog.modified.length;
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-3">
        {sel(f, setFrom, "from_version")}{sel(t, setTo, "to_version")}
        <button className="btn-glass px-4 py-1.5 text-xs" onClick={compare} disabled={busy}><GitCompare size={13} />{busy ? "Comparing" : "Compare"}</button>
      </div>
      {err && <Badge c="--accent-crimson">{err}</Badge>}
      {empty && <Empty text="These two versions are identical." />}
      {diff && !empty && (
        <div className="space-y-2">
          <div className="telemetry">Policies</div>
          {diff.added.map((p) => <DiffLine key={p.id} sym="+" c="--accent-emerald" text={`[${p.layer}/${p.category}] ${p.rule_text}`} />)}
          {diff.removed.map((p) => <DiffLine key={p.id} sym="-" c="--accent-crimson" text={`[${p.layer}/${p.category}] ${p.rule_text}`} />)}
          {diff.modified.map((m) => <DiffLine key={m.id} sym="~" c="--accent-amber" text={m.after.rule_text} sub={m.before.rule_text} />)}
          <div className="telemetry pt-2">Catalog</div>
          {diff.catalog.added.map((x, i) => <DiffLine key={`a${i}`} sym="+" c="--accent-emerald" text={label(x)} />)}
          {diff.catalog.removed.map((x, i) => <DiffLine key={`r${i}`} sym="-" c="--accent-crimson" text={label(x)} />)}
          {diff.catalog.modified.map((m) => <DiffLine key={m.id} sym="~" c="--accent-amber" text={`${label(m.after)} ${JSON.stringify(m.after)}`} sub={JSON.stringify(m.before)} />)}
        </div>
      )}
    </div>
  );
}

/* ───────── Tab 3: webhook inspector + replay ───────── */
function WebhooksTab({ data, onReplayed, agentId }: { data: WebhooksResp; onReplayed: (d: WebhooksResp) => void; agentId: string }) {
  const [open, setOpen] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [results, setResults] = useState<Record<string, ReplayResult | { error: string }>>({});
  const { done, copy } = useCopy();
  const replay = async (id: string) => {
    setBusy(id);
    try {
      const r = await devFetch<ReplayResult>(agentId, `/webhooks/${encodeURIComponent(id)}/replay`, "POST");
      setResults((p) => ({ ...p, [id]: r }));
      onReplayed(await devFetch<WebhooksResp>(agentId, "/webhooks?limit=50"));
    } catch (e) { setResults((p) => ({ ...p, [id]: { error: msgOf(e) } })); } finally { setBusy(null); }
  };
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2 text-xs text-[var(--text-muted)]">
        <Badge c={data.webhook_configured ? "--accent-emerald" : "--accent-amber"}>{data.webhook_configured ? "Webhook configured" : "No webhook URL set"}</Badge>
        {data.webhook_url && <span className={`${mono} break-all`}>{data.webhook_url}</span>}
      </div>
      {data.deliveries.length === 0 && <Empty text="No deliveries yet. Orders and bookings will appear here once notifications are queued." />}
      {data.deliveries.map((d) => {
        const r = results[d.id];
        return (
          <div key={d.id} className="glass-recessed rounded-2xl p-3">
            <div className="flex flex-wrap items-center gap-2">
              <Badge c="--silver-rim">{d.channel}</Badge>
              <Badge c={statusVar(d.status)}>{d.status}</Badge>
              <span className={`${mono} text-[11px] text-[var(--text-secondary)]`}>HTTP {d.http_status ?? "–"} · {d.attempts} attempt{d.attempts === 1 ? "" : "s"}</span>
              <span className={`${mono} text-[10px] text-[var(--text-faint)]`}>{d.created_at?.replace("T", " ").slice(0, 19)}</span>
              <button className="btn-glass ml-auto px-3 py-1 text-xs" onClick={() => replay(d.id)} disabled={busy !== null}><Play size={12} />{busy === d.id ? "Replaying" : "Replay"}</button>
            </div>
            {d.last_error && <div className="mt-2 text-[11px]" style={{ color: "var(--accent-crimson)" }}>{d.last_error}</div>}
            {r && ("error" in r && !("outbox_id" in r) ? <div className="mt-2 text-[11px]" style={{ color: "var(--accent-crimson)" }}>Replay failed: {r.error}</div> : "outbox_id" in r && (
              <div className={`${mono} mt-2 rounded-lg p-2 text-[11px] text-[var(--text-secondary)]`} style={{ background: "var(--glass-recessed-bg)" }}>
                HTTP {r.http_status ?? "–"} · {r.latency_ms} ms · {r.status}{r.error ? ` · ${r.error}` : ""}
                {r.signature && <button className="mt-1 flex items-center gap-1 break-all text-left" onClick={() => copy(d.id, r.signature!)}>X-Voxera-Signature: {r.signature} {done === d.id ? <Check size={11} /> : <Copy size={11} />}</button>}
              </div>
            ))}
            <button className="mt-2 flex items-center gap-1 text-[11px] text-[var(--text-secondary)]" onClick={() => setOpen(open === d.id ? null : d.id)} aria-expanded={open === d.id}>
              {open === d.id ? <ChevronDown size={12} /> : <ChevronRight size={12} />} payload_json
            </button>
            {open === d.id && <pre className={`${mono} mt-1 max-h-56 overflow-auto rounded-lg p-3 text-[11px] text-[var(--text-secondary)]`} style={{ background: "var(--glass-recessed-bg)" }}>{JSON.stringify(d.payload_json, null, 2)}</pre>}
          </div>
        );
      })}
    </div>
  );
}

/* ───────── Tab 4: embed + HMAC SDK ───────── */
function CodeCard({ id, title, code }: { id: string; title: string; code: string }) {
  const { done, copy } = useCopy();
  return (
    <div className="glass-panel" style={R(16)}>
      <div className="flex items-center justify-between px-4 pt-3">
        <span className="telemetry">{title}</span>
        <button className="btn-glass px-3 py-1 text-xs" onClick={() => copy(id, code)}>{done === id ? <Check size={12} /> : <Copy size={12} />}{done === id ? "Copied" : "Copy"}</button>
      </div>
      <pre className={`${mono} max-h-72 overflow-auto p-4 text-[11px] leading-relaxed text-[var(--text-secondary)]`}>{code}</pre>
    </div>
  );
}

function EmbedTab({ data }: { data: EmbedResp }) {
  return (
    <div className="grid gap-4 lg:grid-cols-2">
      <CodeCard id="w" title="Voice widget (HTML)" code={data.widget_html} />
      <CodeCard id="c" title="cURL test call" code={data.curl_voice_turn} />
      <CodeCard id="n" title={`Node.js · verify ${data.webhook_header}`} code={data.verify_hmac_node} />
      <CodeCard id="p" title={`Python · verify ${data.webhook_header}`} code={data.verify_hmac_python} />
    </div>
  );
}

/* ───────── shell ───────── */
const TABS = [
  { id: "traces", name: "Call traces", Icon: Activity },
  { id: "diff", name: "Policy diff", Icon: GitCompare },
  { id: "webhooks", name: "Webhooks", Icon: Webhook },
  { id: "embed", name: "Embed & HMAC", Icon: Terminal },
] as const;
type TabId = (typeof TABS)[number]["id"];

export function DeveloperConsole({ agentId }: { agentId: string }) {
  const [tab, setTab] = useState<TabId>("traces");
  const [loading, setLoading] = useState(true);
  const [fatal, setFatal] = useState<number | null>(null);
  const [errors, setErrors] = useState<string[]>([]);
  const [traces, setTraces] = useState<TracesResp | null>(null);
  const [hooks, setHooks] = useState<WebhooksResp | null>(null);
  const [embed, setEmbed] = useState<EmbedResp | null>(null);
  const [state, setState] = useState<RefineState | null>(null);
  const { done, copy } = useCopy();

  const load = useCallback(async () => {
    const [a, b, c, d] = await Promise.allSettled([
      devFetch<TracesResp>(agentId, "/traces?limit=30"), devFetch<WebhooksResp>(agentId, "/webhooks?limit=50"),
      devFetch<EmbedResp>(agentId, "/embed"), getRefineState(agentId),
    ]);
    const fail = [a, b, c, d].find((x): x is PromiseRejectedResult => x.status === "rejected" && [401, 404].includes(statusOf(x.reason)));
    setFatal(fail ? statusOf(fail.reason) : null);
    if (a.status === "fulfilled") setTraces(a.value);
    if (b.status === "fulfilled") setHooks(b.value);
    if (c.status === "fulfilled") setEmbed(c.value);
    if (d.status === "fulfilled") setState(d.value);
    setErrors([a, b, c, d].flatMap((x) => (x.status === "rejected" && !fail ? [msgOf(x.reason)] : [])));
    setLoading(false);
  }, [agentId]);

  useEffect(() => { void load(); }, [load]);

  const header = (
    <header className="flex flex-wrap items-center gap-3">
      <Link href="/" className="btn-glass px-3 py-1.5 text-xs"><ArrowLeft size={13} />Back to workspace</Link>
      <Link href={`/ops/${agentId}`} className="btn-glass px-3 py-1.5 text-xs"><Activity size={13} />Live ops dashboard</Link>
      <button className={`glass-pill ${mono} flex items-center gap-2 px-3 py-1.5 text-[11px] text-[var(--text-secondary)]`} onClick={() => copy("id", agentId)} title="Copy agent ID">
        {agentId}{done === "id" ? <Check size={12} /> : <Copy size={12} />}
      </button>
      <button className="btn-glass ml-auto px-3 py-1.5 text-xs" onClick={() => { setLoading(true); void load(); }} disabled={loading}><RefreshCw size={13} className={loading ? "animate-spin" : ""} />Refresh</button>
    </header>
  );

  return (
    <main className="mx-auto max-w-6xl space-y-6 px-4 py-8 text-[var(--text-primary)]">
      {header}
      <div>
        <h1 className="text-2xl font-semibold tracking-tight">Developer console{embed ? ` · ${embed.agent_name}` : ""}</h1>
        <p className="mt-1 text-sm text-[var(--text-muted)]">Latency, policy history, webhook deliveries and integration snippets{embed ? ` for v${embed.active_version}` : ""}.</p>
      </div>
      {fatal ? (
        <Empty text={fatal === 401 ? "Your session has expired. Sign in from the workspace, then reopen this page." : "This agent doesn't exist or isn't in your workspace."} />
      ) : (
        <>
          <nav className="flex flex-wrap gap-2" role="tablist">
            {TABS.map(({ id, name, Icon }) => (
              <button key={id} role="tab" aria-selected={tab === id} onClick={() => setTab(id)} className={`${tab === id ? "btn-white" : "btn-glass"} px-4 py-1.5 text-xs`}><Icon size={13} />{name}</button>
            ))}
          </nav>
          {errors.map((e, i) => <Badge key={i} c="--accent-crimson">{e}</Badge>)}
          {loading && !traces ? <Empty text="Loading" /> : (
            <section role="tabpanel">
              {tab === "traces" && (traces ? <TracesTab data={traces} /> : <Empty text="Call traces are unavailable right now." />)}
              {tab === "diff" && <DiffTab agentId={agentId} state={state} />}
              {tab === "webhooks" && (hooks ? <WebhooksTab data={hooks} agentId={agentId} onReplayed={setHooks} /> : <Empty text="Webhook deliveries are unavailable right now." />)}
              {tab === "embed" && (embed ? <EmbedTab data={embed} /> : <Empty text="Embed snippets are unavailable right now." />)}
            </section>
          )}
        </>
      )}
    </main>
  );
}

export default DeveloperConsole;
