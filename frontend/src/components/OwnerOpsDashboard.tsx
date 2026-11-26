"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import {
  AlertTriangle,
  ArrowLeft,
  Clock,
  Package,
  RefreshCw,
  Rocket,
  ShoppingBag,
  Terminal,
  Volume2,
  VolumeX,
  X,
} from "lucide-react";
import { ProceedToLaunchModal } from "@/components/ProceedToLaunchModal";
import {
  buildOpsStreamUrl,
  getOpsOverview,
  OpsApiError,
  toggleCatalogStock,
  updateOrderStatus,
  type MoneyValue,
  type OpsCatalogItem,
  type OpsCounts,
  type OpsOrder,
  type OpsOverview,
  type OpsStatusAction,
} from "@/lib/opsApi";

/* ───────────────────────── Types & constants ───────────────────────── */

type LiveState = "live" | "reconnecting" | "offline";
type Filter = "all" | "pending_owner" | "accepted" | "ready" | "completed" | "rejected";
type Tone = "primary" | "secondary" | "danger";
type CountKey = "pending_owner" | "accepted" | "ready" | "rejected" | "completed";
type CatalogRow = OpsCatalogItem & {
  category?: string | null;
  price?: MoneyValue | null;
  unit_price?: MoneyValue | null;
};
type Escalation = { orderId: string; code: string };
type Failure = { status: number; message: string };
type Line = { name: string; variant: string | null; qty: number; lineTotal: number };
type SlotLoose = { label?: unknown; starts_at?: unknown; booked_count?: unknown; capacity?: unknown };

const CARD = { "--r": "20px" } as React.CSSProperties;
const RECESSED: React.CSSProperties = {
  background: "var(--glass-recessed-bg)",
  border: "1px solid var(--glass-recessed-border)",
};
const DANGER_BG: React.CSSProperties = {
  background: "rgba(239, 68, 68, 0.1)",
  border: "1px solid rgba(239, 68, 68, 0.35)",
};

const COUNT_KEYS: readonly CountKey[] = ["pending_owner", "accepted", "ready", "rejected", "completed"];

const FILTERS: { key: Filter; label: string }[] = [
  { key: "all", label: "All" },
  { key: "pending_owner", label: "Pending" },
  { key: "accepted", label: "Accepted" },
  { key: "ready", label: "Ready" },
  { key: "completed", label: "Completed" },
  { key: "rejected", label: "Rejected" },
];

const KPIS: { key: Filter; label: string; tone: string }[] = [
  { key: "pending_owner", label: "Pending", tone: "var(--accent-amber)" },
  { key: "accepted", label: "Accepted", tone: "var(--text-primary)" },
  { key: "ready", label: "Ready", tone: "var(--accent-emerald)" },
  { key: "completed", label: "Completed", tone: "var(--text-secondary)" },
  { key: "all", label: "All", tone: "var(--text-primary)" },
];

const ACTIONS: Record<string, { label: string; action: OpsStatusAction; tone: Tone }[]> = {
  pending_owner: [
    { label: "Accept", action: "accepted", tone: "primary" },
    { label: "Reject", action: "rejected", tone: "danger" },
  ],
  accepted: [
    { label: "Mark Ready", action: "ready", tone: "primary" },
    { label: "Complete", action: "completed", tone: "secondary" },
  ],
  ready: [{ label: "Complete", action: "completed", tone: "primary" }],
};

const STATUS_META: Record<string, { label: string; color: string }> = {
  pending_owner: { label: "Pending", color: "var(--accent-amber)" },
  accepted: { label: "Accepted", color: "var(--text-primary)" },
  ready: { label: "Ready", color: "var(--accent-emerald)" },
  completed: { label: "Completed", color: "var(--text-muted)" },
  rejected: { label: "Rejected", color: "var(--accent-crimson)" },
  cancelled: { label: "Cancelled", color: "var(--text-faint)" },
};

const LIVE_META: Record<LiveState, { label: string; color: string }> = {
  live: { label: "Live SSE Connected", color: "var(--accent-emerald)" },
  reconnecting: { label: "Reconnecting...", color: "var(--accent-amber)" },
  offline: { label: "Offline", color: "var(--accent-crimson)" },
};

/* ───────────────────────── Pure helpers ───────────────────────── */

const errText = (err: unknown) => (err instanceof Error ? err.message : "Something went wrong.");
const ts = (iso: string) => Date.parse(iso) || 0;
const isCountKey = (s: string): s is CountKey => (COUNT_KEYS as readonly string[]).includes(s);
const countFor = (f: Filter, c: OpsCounts) => (f === "all" ? c.total : c[f]);
const fmtElapsed = (secs: number) => (secs >= 60 ? `${Math.floor(secs / 60)}m ${secs % 60}s` : `${secs}s`);
const money = (v: MoneyValue | null | undefined) => {
  const n = Number(v);
  return v == null || !Number.isFinite(n) ? "—" : `₹${n.toLocaleString("en-IN", { maximumFractionDigits: 2 })}`;
};

function parseEvent<T>(e: Event): T | null {
  try {
    return JSON.parse((e as MessageEvent<string>).data) as T;
  } catch {
    return null;
  }
}

/** Null means the order is unknown locally, so the caller reloads. Counts move by delta, so repeats are idempotent. */
function withOrderStatus(ov: OpsOverview | null, orderId: string, status: string): OpsOverview | null {
  const order = ov?.orders.find((o) => o.id === orderId);
  if (!ov || !order) return null;
  const counts = { ...ov.counts };
  if (isCountKey(order.status)) counts[order.status] -= 1;
  if (isCountKey(status)) counts[status] += 1;
  return { ...ov, counts, orders: ov.orders.map((o) => (o.id === orderId ? { ...o, status } : o)) };
}

function withStock(ov: OpsOverview | null, itemId: string, inStock: boolean): OpsOverview | null {
  if (!ov || !ov.catalog_items.some((i) => i.id === itemId)) return null;
  return {
    ...ov,
    catalog_items: ov.catalog_items.map((i) => (i.id === itemId ? { ...i, in_stock: inStock } : i)),
  };
}

function newestOrderId(ov: OpsOverview | null): string | null {
  if (!ov || ov.orders.length === 0) return null;
  return ov.orders.reduce((a, b) => (ts(b.created_at) > ts(a.created_at) ? b : a)).id;
}

/** Pending orders first (oldest first, the owner's queue), then the rest newest first. */
function queueOrder(list: OpsOrder[]): OpsOrder[] {
  const rank = (o: OpsOrder) => (o.status === "pending_owner" ? 0 : 1);
  return [...list].sort(
    (a, b) =>
      rank(a) - rank(b) || (rank(a) === 0 ? ts(a.created_at) - ts(b.created_at) : ts(b.created_at) - ts(a.created_at))
  );
}

/** Reads items defensively: the backend may send items_json or items, and name/item_name, qty/quantity, unit_price/price. */
function readItems(order: OpsOrder): Line[] {
  const src = order as unknown as { items_json?: unknown; items?: unknown };
  const raw = src.items_json ?? src.items;
  if (!Array.isArray(raw)) return [];
  return (raw as Record<string, unknown>[]).map((it) => {
    const qty = Number(it.qty ?? it.quantity ?? 1) || 1;
    const price = Number(it.unit_price ?? it.price ?? 0);
    return {
      name: String(it.name ?? it.item_name ?? "Item"),
      variant: it.variant ? String(it.variant) : null,
      qty,
      lineTotal: price * qty,
    };
  });
}

/* ───────────────────────── Web Audio chime (no MP3 assets) ───────────────────────── */

let audioCtx: AudioContext | null = null;

/** Call only from a user gesture (click or pointerdown). Browsers keep AudioContext suspended until then. */
function getAudio(): AudioContext | null {
  const Ctor =
    window.AudioContext ?? (window as Window & { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
  if (!Ctor) return null;
  if (!audioCtx) audioCtx = new Ctor();
  if (audioCtx.state === "suspended") void audioCtx.resume().catch(() => undefined);
  return audioCtx;
}

function beep(ctx: AudioContext, freq: number, at: number, len: number, type: OscillatorType, peak: number) {
  const osc = ctx.createOscillator();
  const gain = ctx.createGain();
  osc.type = type;
  osc.frequency.value = freq;
  gain.gain.setValueAtTime(0.0001, at);
  gain.gain.exponentialRampToValueAtTime(peak, at + 0.015);
  gain.gain.exponentialRampToValueAtTime(0.0001, at + len);
  osc.connect(gain).connect(ctx.destination);
  osc.start(at);
  osc.stop(at + len + 0.02);
}

/** "order" = pleasant 2-tone chime. "urgent" = 3-beep pulse for SLA escalation. */
function playChime(kind: "order" | "urgent") {
  const ctx = getAudio();
  if (!ctx || ctx.state !== "running") return; // still locked: stay silent, never throw
  const t = ctx.currentTime;
  if (kind === "order") {
    beep(ctx, 880, t, 0.22, "sine", 0.2);
    beep(ctx, 1320, t + 0.18, 0.34, "sine", 0.18);
  } else {
    [0, 0.32, 0.64].forEach((off) => beep(ctx, 1046, t + off, 0.2, "square", 0.07));
  }
}

/* ───────────────────────── Small presentational pieces ───────────────────────── */

function Elapsed({ since, pending }: { since: string; pending: boolean }) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const id = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, []);
  const start = ts(since);
  if (!start) return null;
  const secs = Math.max(0, Math.floor((now - start) / 1000));
  const late = pending && secs > 90;
  const warn = pending && secs > 60;
  const color = late ? "var(--accent-crimson)" : warn ? "var(--accent-amber)" : "var(--text-muted)";
  return (
    <span
      className={`inline-flex items-center gap-1 font-mono text-xs tabular-nums ${late ? "animate-pulse" : ""}`}
      style={{ color }}
    >
      <Clock className="h-3.5 w-3.5" />
      {fmtElapsed(secs)}
    </span>
  );
}

function LivePill({ state, onRetry }: { state: LiveState; onRetry: () => void }) {
  const meta = LIVE_META[state];
  const content = (
    <>
      <span
        className={`h-2 w-2 rounded-full ${state === "live" ? "animate-pulse" : ""}`}
        style={{ background: meta.color }}
        aria-hidden="true"
      />
      {meta.label}
      {state === "offline" && <RefreshCw className="h-3 w-3" />}
    </>
  );
  const cls = "glass-pill flex items-center gap-2 px-3 py-1.5 text-[11px] font-semibold";
  return state === "offline" ? (
    <button type="button" onClick={onRetry} title="Click to retry" className={cls} style={{ color: meta.color }}>
      {content}
    </button>
  ) : (
    <span role="status" className={cls} style={{ color: meta.color }}>
      {content}
    </span>
  );
}

function OrderCard({
  order,
  busy,
  error,
  highlighted,
  onAction,
}: {
  order: OpsOrder;
  busy: boolean;
  error?: string;
  highlighted: boolean;
  onAction: (action: OpsStatusAction) => void;
}) {
  const lines = readItems(order);
  const actions = ACTIONS[order.status] ?? [];
  const meta = STATUS_META[order.status] ?? { label: order.status, color: "var(--text-muted)" };
  const customer = [order.customer_name, order.customer_phone].filter(Boolean).join(" · ");
  return (
    <article
      id={`order-${order.id}`}
      className="glass-panel flex flex-col gap-3 p-4 transition-shadow duration-500"
      style={{ ...CARD, outline: highlighted ? "2px solid var(--accent-emerald)" : "none", outlineOffset: 2 }}
    >
      <header className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 items-center gap-2">
          <h3 className="truncate text-base font-bold" style={{ color: "var(--text-primary)" }}>
            #{order.public_code.replace(/^#/, "")}
          </h3>
          <span
            className="glass-pill px-2.5 py-1 text-[10px] font-semibold uppercase tracking-wider"
            style={{ color: meta.color }}
          >
            {meta.label}
          </span>
        </div>
        <Elapsed since={order.created_at} pending={order.status === "pending_owner"} />
      </header>

      <div className="flex flex-wrap items-center justify-between gap-2 text-xs" style={{ color: "var(--text-secondary)" }}>
        {customer && <span className="min-w-0 truncate">{customer}</span>}
        <span
          className="glass-pill px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider"
          style={{ color: order.customer_telegram_linked ? "var(--accent-emerald)" : "var(--text-muted)" }}
        >
          Telegram {order.customer_telegram_linked ? "Linked" : "Not linked"}
        </span>
      </div>

      <ul className="flex flex-col gap-1.5 rounded-xl p-3" style={RECESSED}>
        {lines.map((l, i) => (
          <li key={i} className="flex items-baseline justify-between gap-3 text-xs">
            <span className="min-w-0" style={{ color: "var(--text-primary)" }}>
              {l.qty}× {l.name}
              {l.variant ? ` (${l.variant})` : ""}
            </span>
            <span className="font-mono tabular-nums" style={{ color: "var(--text-secondary)" }}>
              {money(l.lineTotal)}
            </span>
          </li>
        ))}
        {lines.length === 0 && (
          <li className="text-xs" style={{ color: "var(--text-muted)" }}>
            No line items
          </li>
        )}
      </ul>

      <div className="flex items-center justify-between">
        <span className="telemetry">Verified total</span>
        <span className="text-lg font-bold tabular-nums" style={{ color: "var(--text-primary)" }}>
          {money(order.verified_total)}
        </span>
      </div>

      {error && (
        <p role="alert" className="rounded-lg px-2.5 py-2 text-xs" style={{ ...DANGER_BG, color: "var(--accent-crimson)" }}>
          {error}
        </p>
      )}

      {actions.length > 0 && (
        <div className="flex flex-wrap gap-2">
          {actions.map((a, i) => (
            <button
              key={a.action}
              type="button"
              disabled={busy}
              onClick={() => onAction(a.action)}
              className={`${a.tone === "primary" ? "btn-white" : "btn-glass"} h-9 px-4 text-xs`}
              style={a.tone === "danger" ? { color: "var(--accent-crimson)" } : undefined}
            >
              {i === 0 && busy && <RefreshCw className="h-3.5 w-3.5 animate-spin" />}
              {a.label}
            </button>
          ))}
        </div>
      )}
    </article>
  );
}

function StockRow({
  item,
  busy,
  error,
  onToggle,
}: {
  item: CatalogRow;
  busy: boolean;
  error?: string;
  onToggle: () => void;
}) {
  const price = item.price ?? item.unit_price;
  return (
    <li className="flex flex-col gap-1.5 rounded-xl px-3 py-2.5" style={RECESSED}>
      <div className="flex items-center justify-between gap-3">
        <div className="min-w-0">
          <p className="truncate text-sm font-medium" style={{ color: "var(--text-primary)" }}>
            {item.name}
          </p>
          <div className="mt-0.5 flex items-center gap-2 text-[11px]" style={{ color: "var(--text-muted)" }}>
            {item.category && (
              <span className="glass-pill px-2 py-0.5 text-[10px] uppercase tracking-wider">{item.category}</span>
            )}
            {price != null && <span className="font-mono tabular-nums">{money(price)}</span>}
          </div>
        </div>
        <button
          type="button"
          role="switch"
          aria-checked={item.in_stock}
          disabled={busy}
          onClick={onToggle}
          className="btn-glass h-8 shrink-0 px-3 text-xs"
        >
          <span
            className="h-1.5 w-1.5 rounded-full"
            style={{ background: item.in_stock ? "var(--accent-emerald)" : "var(--accent-crimson)" }}
            aria-hidden="true"
          />
          {item.in_stock ? "In Stock" : "Out of Stock"}
        </button>
      </div>
      {error && (
        <p role="alert" className="text-[11px]" style={{ color: "var(--accent-crimson)" }}>
          {error}
        </p>
      )}
    </li>
  );
}

function BootScreen() {
  return (
    <div className="mx-auto flex min-h-[60vh] w-full max-w-md items-center justify-center px-4">
      <div className="glass-panel flex items-center gap-3 p-6 text-sm" style={{ ...CARD, color: "var(--text-muted)" }}>
        <RefreshCw className="h-4 w-4 animate-spin" /> Loading ops overview…
      </div>
    </div>
  );
}

function ErrorScreen({ failure, onRetry }: { failure: Failure; onRetry: () => void }) {
  const signedOut = failure.status === 401;
  const notFound = failure.status === 404;
  const title = signedOut ? "Sign in required" : notFound ? "Agent not found" : "Couldn't load the ops dashboard";
  const body = signedOut
    ? "Your session is missing or has expired. Sign in again to open this agent."
    : notFound
      ? "This agent doesn't exist or isn't linked to your account."
      : failure.message;
  return (
    <div className="mx-auto flex min-h-[70vh] w-full max-w-md items-center justify-center px-4">
      <section className="glass-panel flex w-full flex-col items-center gap-4 p-7 text-center" style={CARD}>
        <AlertTriangle
          className="h-6 w-6"
          style={{ color: signedOut || notFound ? "var(--accent-amber)" : "var(--accent-crimson)" }}
        />
        <h1 className="text-lg font-bold" style={{ color: "var(--text-primary)" }}>
          {title}
        </h1>
        <p className="text-sm" style={{ color: "var(--text-muted)" }}>
          {body}
        </p>
        <div className="flex flex-wrap justify-center gap-2">
          <Link href="/" className="btn-white h-10 px-5 text-sm">
            <ArrowLeft className="h-4 w-4" /> Back to Workspace
          </Link>
          {!signedOut && !notFound && (
            <button type="button" onClick={onRetry} className="btn-glass h-10 px-5 text-sm">
              Retry
            </button>
          )}
        </div>
      </section>
    </div>
  );
}

/* ───────────────────────── Main dashboard ───────────────────────── */

export function OwnerOpsDashboard({ agentId }: { agentId: string }) {
  const [overview, setOverview] = useState<OpsOverview | null>(null);
  const [failure, setFailure] = useState<Failure | null>(null);
  const [loading, setLoading] = useState(true);
  const [live, setLive] = useState<LiveState>("reconnecting");
  const [streamKey, setStreamKey] = useState(0);
  const [soundOn, setSoundOn] = useState(true);
  const [filter, setFilter] = useState<Filter>("all");
  const [highlightId, setHighlightId] = useState<string | null>(null);
  const [escalations, setEscalations] = useState<Escalation[]>([]);
  const [busy, setBusy] = useState<Record<string, boolean>>({});
  const [rowErr, setRowErr] = useState<Record<string, string>>({});
  const [launchOpen, setLaunchOpen] = useState(false);

  // Refs let SSE handlers read the latest overview and sound flag without stale closures.
  const ovRef = useRef<OpsOverview | null>(null);
  const soundRef = useRef(soundOn);
  const droppedRef = useRef(false);

  const commit = useCallback((next: OpsOverview) => {
    ovRef.current = next;
    setOverview(next);
  }, []);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      commit(await getOpsOverview(agentId));
      setFailure(null);
    } catch (err) {
      setFailure({ status: err instanceof OpsApiError ? err.status : 0, message: errText(err) });
    } finally {
      setLoading(false);
    }
  }, [agentId, commit]);

  const flash = useCallback((id: string) => {
    setHighlightId(id);
    window.setTimeout(() => setHighlightId((cur) => (cur === id ? null : cur)), 6000);
  }, []);

  const setBusyFor = (id: string, on: boolean) => setBusy((m) => ({ ...m, [id]: on }));
  const setErrFor = (id: string, msg: string | null) =>
    setRowErr((m) => {
      const next = { ...m };
      if (msg) next[id] = msg;
      else delete next[id];
      return next;
    });

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    soundRef.current = soundOn;
  }, [soundOn]);

  // Browsers block AudioContext until a user gesture, so the first pointer press unlocks it.
  useEffect(() => {
    const unlock = () => {
      getAudio();
    };
    window.addEventListener("pointerdown", unlock, { once: true });
    return () => window.removeEventListener("pointerdown", unlock);
  }, []);

  // One EventSource per agent. Closed on unmount, and rebuilt when streamKey changes (manual retry).
  useEffect(() => {
    const url = buildOpsStreamUrl(agentId);
    if (!url) {
      setLive("offline");
      return;
    }
    setLive("reconnecting");
    const es = new EventSource(url);

    es.onopen = () => {
      if (droppedRef.current) {
        droppedRef.current = false;
        void load(); // resync anything missed while the stream was down
      }
      setLive("live");
    };
    es.onerror = () => {
      droppedRef.current = true;
      setLive(es.readyState === EventSource.CLOSED ? "offline" : "reconnecting");
    };
    es.addEventListener("connected", () => setLive("live"));

    const handleOrderCreated = (e: Event) => {
      const d = parseEvent<{ order_id?: string; id?: string }>(e);
      if (soundRef.current) playChime("order");
      void load().then(() => {
        const id = d?.order_id ?? d?.id ?? newestOrderId(ovRef.current);
        if (id) flash(id);
      });
    };
    es.addEventListener("order.created", handleOrderCreated);
    es.addEventListener("appointment.booked", handleOrderCreated);

    es.addEventListener("order.status_updated", (e: Event) => {
      const d = parseEvent<{ order_id?: string; id?: string; status?: string }>(e);
      const id = d?.order_id ?? d?.id;
      const next = id && d?.status ? withOrderStatus(ovRef.current, id, d.status) : null;
      if (next) commit(next);
      else void load();
    });

    es.addEventListener("order.sla_escalated", (e: Event) => {
      const d = parseEvent<{ order_id?: string; id?: string; public_code?: string }>(e);
      const id = d?.order_id ?? d?.id;
      if (soundRef.current) playChime("urgent");
      if (!id) {
        void load();
        return;
      }
      const raw = d?.public_code ?? ovRef.current?.orders.find((o) => o.id === id)?.public_code ?? id.slice(0, 8);
      const code = raw.replace(/^#/, "");
      setEscalations((prev) => (prev.some((x) => x.orderId === id) ? prev : [...prev, { orderId: id, code }]));
    });

    es.addEventListener("catalog.stock_updated", (e: Event) => {
      const d = parseEvent<{ item_id?: string; id?: string; in_stock?: boolean }>(e);
      const id = d?.item_id ?? d?.id;
      const next = id && typeof d?.in_stock === "boolean" ? withStock(ovRef.current, id, d.in_stock) : null;
      if (next) commit(next);
      else void load();
    });

    return () => es.close();
  }, [agentId, streamKey, load, commit, flash]);

  const toggleSound = () => {
    if (!soundOn) getAudio(); // this click is a gesture, so it unlocks audio
    setSoundOn((v) => !v);
  };

  const runAction = async (order: OpsOrder, action: OpsStatusAction) => {
    setBusyFor(order.id, true);
    setErrFor(order.id, null);
    try {
      const res = await updateOrderStatus(agentId, order.id, action);
      const next = withOrderStatus(ovRef.current, order.id, res.status);
      if (next) commit(next);
      else void load();
    } catch (err) {
      const conflict = err instanceof OpsApiError && err.status === 409;
      setErrFor(order.id, conflict ? "Already handled from Telegram. Synced to the latest state." : errText(err));
      if (conflict) void load();
    } finally {
      setBusyFor(order.id, false);
    }
  };

  const toggleStock = async (item: CatalogRow) => {
    const want = !item.in_stock;
    const optimistic = withStock(ovRef.current, item.id, want);
    if (optimistic) commit(optimistic);
    setBusyFor(item.id, true);
    setErrFor(item.id, null);
    try {
      const res = await toggleCatalogStock(agentId, item.id, want);
      const synced = withStock(ovRef.current, item.id, res.in_stock);
      if (synced) commit(synced);
    } catch (err) {
      const reverted = withStock(ovRef.current, item.id, !want);
      if (reverted) commit(reverted);
      setErrFor(item.id, errText(err));
    } finally {
      setBusyFor(item.id, false);
    }
  };

  const jumpTo = (orderId: string) => {
    setFilter("all");
    flash(orderId);
    window.setTimeout(() => {
      document.getElementById(`order-${orderId}`)?.scrollIntoView({ behavior: "smooth", block: "center" });
    }, 80);
  };

  const dismiss = (orderId: string) => setEscalations((prev) => prev.filter((e) => e.orderId !== orderId));

  if (!overview) {
    return failure ? <ErrorScreen failure={failure} onRetry={() => void load()} /> : <BootScreen />;
  }

  const { agent, counts, service_slots: slots } = overview;
  const catalog = overview.catalog_items as CatalogRow[];
  const visible = queueOrder(overview.orders.filter((o) => filter === "all" || o.status === filter));
  // An escalation stays visible only while its order still waits on the owner.
  const openEscalations = escalations.filter((e) => {
    const o = overview.orders.find((x) => x.id === e.orderId);
    return !o || o.status === "pending_owner";
  });

  return (
    <div className="mx-auto flex w-full max-w-7xl flex-col gap-5 px-4 pb-16 pt-6 sm:px-6">
      <header className="glass-panel flex flex-col gap-4 p-4 sm:p-5" style={CARD}>
        <div className="flex flex-wrap items-center gap-3">
          <Link href="/" aria-label="Back to Workspace" className="btn-glass h-9 w-9 shrink-0">
            <ArrowLeft className="h-4 w-4" />
          </Link>
          <div className="min-w-0 flex-1">
            <p className="telemetry">Owner ops · live command</p>
            <h1 className="truncate text-xl font-bold tracking-tight" style={{ color: "var(--text-primary)" }}>
              {agent.name}
            </h1>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            {agent.active_version != null && (
              <span className="glass-pill px-2.5 py-1 font-mono text-[11px]" style={{ color: "var(--text-secondary)" }}>
                v{agent.active_version}
              </span>
            )}
            <span className="glass-pill px-2.5 py-1 text-[11px]" style={{ color: "var(--text-secondary)" }}>
              {agent.business_type}
            </span>
            <LivePill state={live} onRetry={() => setStreamKey((k) => k + 1)} />
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <button type="button" onClick={toggleSound} aria-pressed={soundOn} className="btn-glass h-9 px-3 text-xs">
            {soundOn ? <Volume2 className="h-3.5 w-3.5" /> : <VolumeX className="h-3.5 w-3.5" />}
            {soundOn ? "Sound On" : "Muted"}
          </button>
          <button type="button" onClick={() => void load()} disabled={loading} className="btn-glass h-9 px-3 text-xs">
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} /> Refresh
          </button>
          <Link href={`/developers/${agentId}`} className="btn-glass h-9 px-3 text-xs">
            <Terminal className="h-3.5 w-3.5" /> Developer Console
          </Link>
          <button type="button" onClick={() => setLaunchOpen(true)} className="btn-white h-9 px-4 text-xs sm:ml-auto">
            <Rocket className="h-3.5 w-3.5" /> Launch & Integrations
          </button>
        </div>
      </header>

      {failure && overview && (
        <div
          role="alert"
          className="flex flex-wrap items-center justify-between gap-3 rounded-xl px-4 py-3 text-xs"
          style={{ ...DANGER_BG, color: "var(--accent-crimson)" }}
        >
          <span>{failure.message}</span>
          <button type="button" onClick={() => void load()} className="btn-glass h-7 px-3 text-[11px]">
            Retry
          </button>
        </div>
      )}

      {openEscalations.map((e) => {
        const o = overview.orders.find((x) => x.id === e.orderId);
        return (
          <div key={e.orderId} role="alert" className="flex flex-wrap items-center gap-3 rounded-2xl px-4 py-3" style={DANGER_BG}>
            <AlertTriangle className="h-4 w-4 shrink-0" style={{ color: "var(--accent-crimson)" }} />
            <p className="min-w-0 flex-1 text-sm font-medium" style={{ color: "var(--accent-crimson)" }}>
              {`Order #${e.code} waiting >90s without owner response`}
            </p>
            <div className="flex items-center gap-2">
              <button type="button" onClick={() => jumpTo(e.orderId)} className="btn-glass h-8 px-3 text-xs">
                Jump
              </button>
              {o && (
                <button
                  type="button"
                  disabled={!!busy[o.id]}
                  onClick={() => void runAction(o, "accepted")}
                  className="btn-white h-8 px-3 text-xs"
                >
                  Accept
                </button>
              )}
              <button type="button" onClick={() => dismiss(e.orderId)} aria-label="Dismiss escalation" className="btn-glass h-8 w-8">
                <X className="h-3.5 w-3.5" />
              </button>
            </div>
          </div>
        );
      })}

      <section aria-label="Order KPIs" className="grid grid-cols-2 gap-3 sm:grid-cols-5">
        {KPIS.map((k) => {
          const active = filter === k.key;
          return (
            <button
              key={k.key}
              type="button"
              aria-pressed={active}
              onClick={() => setFilter(k.key)}
              className="glass-panel flex flex-col gap-1.5 p-4 text-left"
              style={{ ...CARD, outline: active ? `1px solid ${k.tone}` : "none", outlineOffset: 2 }}
            >
              <span className="telemetry">{k.label}</span>
              <span className="text-2xl font-bold tabular-nums" style={{ color: k.tone }}>
                {countFor(k.key, counts)}
              </span>
            </button>
          );
        })}
      </section>

      <div className="grid gap-5 lg:grid-cols-[minmax(0,1fr)_340px]">
        <section aria-label="Live orders queue" className="flex min-w-0 flex-col gap-3">
          <nav aria-label="Order status filters" className="flex flex-wrap gap-2">
            {FILTERS.map((f) => {
              const active = filter === f.key;
              return (
                <button
                  key={f.key}
                  type="button"
                  aria-pressed={active}
                  onClick={() => setFilter(f.key)}
                  className="glass-pill px-3 py-1.5 text-xs font-medium"
                  style={{
                    color: active ? "var(--text-primary)" : "var(--text-muted)",
                    background: active ? "var(--glass-recessed-bg)" : undefined,
                  }}
                >
                  {f.label} <span className="ml-1 font-mono tabular-nums opacity-70">{countFor(f.key, counts)}</span>
                </button>
              );
            })}
          </nav>

          {visible.length === 0 ? (
            <div className="glass-panel flex flex-col items-center gap-2 p-8 text-center" style={CARD}>
              <Package className="h-6 w-6" style={{ color: "var(--text-faint)" }} />
              <p className="text-sm" style={{ color: "var(--text-muted)" }}>
                No orders in this view yet.
              </p>
            </div>
          ) : (
            visible.map((o) => (
              <OrderCard
                key={o.id}
                order={o}
                busy={!!busy[o.id]}
                error={rowErr[o.id]}
                highlighted={highlightId === o.id}
                onAction={(a) => void runAction(o, a)}
              />
            ))
          )}
        </section>

        <aside className="flex min-w-0 flex-col gap-5">
          <section aria-label="Menu and stock" className="glass-panel flex flex-col gap-3 p-4 sm:p-5" style={CARD}>
            <header className="flex items-center justify-between gap-2">
              <h2 className="flex items-center gap-2 text-sm font-semibold" style={{ color: "var(--text-primary)" }}>
                <ShoppingBag className="h-4 w-4" style={{ color: "var(--text-secondary)" }} /> Menu & Stock
              </h2>
              <span className="telemetry">
                {catalog.filter((i) => i.in_stock).length}/{catalog.length} in stock
              </span>
            </header>
            {catalog.length === 0 ? (
              <p className="text-xs" style={{ color: "var(--text-muted)" }}>
                No catalog items yet.
              </p>
            ) : (
              <ul className="flex flex-col gap-2">
                {catalog.map((item) => (
                  <StockRow
                    key={item.id}
                    item={item}
                    busy={!!busy[item.id]}
                    error={rowErr[item.id]}
                    onToggle={() => void toggleStock(item)}
                  />
                ))}
              </ul>
            )}
            <p className="text-[11px]" style={{ color: "var(--text-faint)" }}>
              Updates live voice calls in &lt;1ms (RAM cache)
            </p>
          </section>

          {slots.length > 0 && (
            <section aria-label="Slot capacity" className="glass-panel flex flex-col gap-3 p-4 sm:p-5" style={CARD}>
              <header className="flex items-center justify-between gap-2">
                <h2 className="flex items-center gap-2 text-sm font-semibold" style={{ color: "var(--text-primary)" }}>
                  <Clock className="h-4 w-4" style={{ color: "var(--text-secondary)" }} /> Slot Capacity
                </h2>
                <span className="telemetry">Read-only</span>
              </header>
              <ul className="flex flex-col gap-1.5">
                {slots.slice(0, 8).map((slot, i) => {
                  const s = slot as SlotLoose;
                  return (
                    <li
                      key={slot.id}
                      className="flex items-center justify-between gap-3 rounded-lg px-3 py-2 text-xs"
                      style={RECESSED}
                    >
                      <span className="min-w-0 truncate" style={{ color: "var(--text-secondary)" }}>
                        {String(s.label ?? s.starts_at ?? `Slot ${i + 1}`)}
                      </span>
                      <span className="font-mono tabular-nums" style={{ color: "var(--text-primary)" }}>
                        {String(s.booked_count ?? 0)} / {String(s.capacity ?? "—")}
                      </span>
                    </li>
                  );
                })}
              </ul>
              {slots.length > 8 && (
                <p className="text-[11px]" style={{ color: "var(--text-faint)" }}>
                  +{slots.length - 8} more slots
                </p>
              )}
            </section>
          )}
        </aside>
      </div>

      <ProceedToLaunchModal
        isOpen={launchOpen}
        onClose={() => setLaunchOpen(false)}
        agentId={agentId}
        agentName={agent.name}
        businessType={agent.business_type}
        onOpenOpsDashboard={() => setLaunchOpen(false)}
      />
    </div>
  );
}
