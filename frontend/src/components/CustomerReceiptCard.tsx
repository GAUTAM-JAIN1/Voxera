"use client";

import React, { useEffect, useState } from "react";
import { Check, ExternalLink, Send, TriangleAlert, X } from "lucide-react";
import {
  OpsApiError,
  getPublicOrderReceipt,
  type MoneyValue,
  type OpsOrderStatus,
  type PublicOrderReceipt,
} from "@/lib/opsApi";

const POLL_MS = 5000;
const LIVE = new Set<string>(["pending_owner", "accepted"]);
const NEGATIVE = new Set<string>(["rejected", "cancelled"]);
const STEPS = ["Received", "Confirmed by Kitchen/Owner", "Ready"];
const LABEL: Record<string, string> = {
  pending_owner: "Awaiting confirmation",
  accepted: "Confirmed",
  ready: "Ready",
  completed: "Completed",
  rejected: "Rejected",
  cancelled: "Cancelled",
};
const CARD = { "--r": "24px" } as React.CSSProperties;
const RECESSED: React.CSSProperties = {
  background: "var(--glass-recessed-bg)",
  border: "1px solid var(--glass-recessed-border)",
};
const IDLE_DOT: React.CSSProperties = {
  background: "var(--glass-recessed-bg)",
  color: "var(--text-faint)",
  border: "1px solid var(--glass-recessed-border-bottom)",
};

/** Completed stepper steps for a status. Zero while the first fetch is pending. */
function doneSteps(status?: OpsOrderStatus): number {
  if (status === "ready" || status === "completed") return 3;
  if (status === "accepted") return 2;
  return status === "pending_owner" ? 1 : 0;
}

/** en-IN rupee format. Accepts the number or decimal string the API may send. */
export function formatINR(value?: MoneyValue | null): string {
  if (value == null || value === "") return "—";
  const n = Number(value);
  if (!Number.isFinite(n)) return "—";
  return new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR", maximumFractionDigits: 2 }).format(n);
}

export interface CustomerReceiptCardProps {
  publicCode: string;
  initialOrder?: Partial<PublicOrderReceipt>;
  onDismiss?: () => void;
}

export function CustomerReceiptCard({ publicCode, initialOrder, onDismiss }: CustomerReceiptCardProps) {
  const [order, setOrder] = useState<Partial<PublicOrderReceipt>>(initialOrder ?? {});
  const [error, setError] = useState<string | null>(null);
  const status = order.status;
  const isLive = status === undefined || LIVE.has(status);

  // Poll every 5s while the order is still open. Stops on a terminal status or unmount.
  useEffect(() => {
    if (!isLive) return;
    let cancelled = false;
    let stop = false;
    let timer: ReturnType<typeof setTimeout> | null = null;

    const tick = async () => {
      try {
        const fresh = await getPublicOrderReceipt(publicCode);
        if (!cancelled) {
          setOrder(fresh);
          setError(null);
        }
      } catch (err) {
        stop = err instanceof OpsApiError && err.status === 404;
        if (!cancelled) setError(stop ? "We couldn't find this order." : "Live updates paused. Retrying…");
      } finally {
        if (!cancelled && !stop) timer = setTimeout(tick, POLL_MS);
      }
    };

    void tick();
    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
  }, [publicCode, isLive]);

  const code = publicCode.startsWith("#") ? publicCode : `#${publicCode}`;
  const items = Array.isArray(order.items_json)
    ? order.items_json
    : Array.isArray((order as any).items)
    ? (order as any).items
    : [];
  const done = doneSteps(status);
  const negative = status !== undefined && NEGATIVE.has(status);

  return (
    <section aria-label={`Receipt ${code}`} className="glass-panel-elevated w-full max-w-sm text-left" style={CARD}>
      <div className="flex flex-col gap-4 p-5">
        <header className="flex items-start justify-between gap-3">
          <div className="min-w-0">
            <p className="telemetry">Order receipt</p>
            <h4 className="font-mono text-lg font-semibold" style={{ color: "var(--text-primary)" }}>
              {code}
            </h4>
          </div>
          <div className="flex items-center gap-2">
            <span
              className="glass-pill px-2.5 py-1 text-[11px] font-semibold"
              style={{ color: negative ? "var(--accent-crimson)" : "var(--text-primary)" }}
            >
              {status ? LABEL[status] ?? status.replace(/_/g, " ") : "Loading…"}
            </span>
            {onDismiss && (
              <button type="button" onClick={onDismiss} aria-label="Dismiss receipt" className="btn-glass h-7 w-7">
                <X className="h-3.5 w-3.5" />
              </button>
            )}
          </div>
        </header>

        {negative ? (
          <div
            role="status"
            className="flex items-start gap-2 rounded-xl px-3 py-2.5 text-xs"
            style={{ background: "rgba(239, 68, 68, 0.1)", color: "var(--accent-crimson)" }}
          >
            <TriangleAlert className="mt-px h-4 w-4 shrink-0" />
            <span>
              {status === "cancelled"
                ? "This order was cancelled. Please contact the store."
                : "The store couldn't accept this order."}
            </span>
          </div>
        ) : (
          <div aria-label="Order progress" className="relative flex justify-between">
            <div
              aria-hidden
              className="absolute left-[16.66%] right-[16.66%] top-[11px] h-px"
              style={{ background: "var(--glass-recessed-border-bottom)" }}
            />
            <div
              aria-hidden
              className="absolute left-[16.66%] top-[11px] h-px transition-all duration-500"
              style={{ width: `${(Math.max(done - 1, 0) / 2) * 66.66}%`, background: "var(--text-primary)" }}
            />
            {STEPS.map((label, i) => {
              const complete = i < done;
              return (
                <div key={label} className="relative z-10 flex w-1/3 flex-col items-center gap-1.5 text-center">
                  <span
                    className="flex h-[22px] w-[22px] items-center justify-center rounded-full text-[10px] font-bold"
                    style={complete ? { background: "var(--white-crisp)", color: "var(--text-inverse)" } : IDLE_DOT}
                  >
                    {complete ? <Check className="h-3 w-3" /> : i + 1}
                  </span>
                  <span
                    className="text-[10px] leading-tight"
                    style={{ color: complete ? "var(--text-primary)" : "var(--text-faint)" }}
                  >
                    {label}
                  </span>
                </div>
              );
            })}
          </div>
        )}

        <div className="flex flex-col gap-3 rounded-2xl p-3.5" style={RECESSED}>
          {order.customer_name && (
            <p className="text-xs" style={{ color: "var(--text-muted)" }}>
              For {order.customer_name}
            </p>
          )}
          <ul className="flex flex-col gap-2.5">
            {items.map((it: any, i: number) => {
              const name = it.name || it.item_name || "Item";
              const variant = it.variant || it.variant_label || null;
              const qty = it.qty ?? it.quantity ?? 1;
              const unitPrice = it.unit_price ?? it.price ?? it.unitPrice ?? 0;
              return (
                <li key={`${name}-${i}`} className="flex items-start justify-between gap-3">
                  <div className="min-w-0">
                    <p className="truncate text-sm font-medium" style={{ color: "var(--text-primary)" }}>
                      {name}
                    </p>
                    {variant && (
                      <p className="text-[11px]" style={{ color: "var(--text-muted)" }}>
                        {variant}
                      </p>
                    )}
                  </div>
                  <p className="shrink-0 font-mono text-xs" style={{ color: "var(--text-secondary)" }}>
                    {qty} × {formatINR(unitPrice)}
                  </p>
                </li>
              );
            })}
            {items.length === 0 && (
              <li className="text-xs" style={{ color: "var(--text-muted)" }}>
                {status ? "No items on this order." : "Loading items…"}
              </li>
            )}
          </ul>
          <div
            className="flex items-center justify-between border-t pt-3"
            style={{ borderColor: "var(--glass-recessed-border-bottom)" }}
          >
            <span className="telemetry">Total</span>
            <span className="text-lg font-bold" style={{ color: "var(--text-primary)" }}>
              {formatINR(order.verified_total ?? (order as any).total)}
            </span>
          </div>
        </div>

        {order.telegram_tracking_linked ? (
          <span
            className="glass-pill flex items-center justify-center gap-2 px-4 py-2.5 text-sm font-semibold"
            style={{ color: "var(--accent-emerald)" }}
          >
            <Check className="h-4 w-4" /> Telegram Updates Linked
          </span>
        ) : order.telegram_tracking_url ? (
          <a
            href={order.telegram_tracking_url}
            target="_blank"
            rel="noopener noreferrer"
            className="btn-white w-full px-4 py-2.5 text-sm"
          >
            <Send className="h-4 w-4" /> Get Live Updates on Telegram
            <ExternalLink className="h-3.5 w-3.5 opacity-70" />
          </a>
        ) : (
          <p className="text-center text-xs" style={{ color: "var(--text-muted)" }}>
            Telegram tracking isn&apos;t available for this order yet.
          </p>
        )}

        <p role="status" className="telemetry text-center">
          {error ?? (isLive ? "Live · refreshes every 5s" : "Final status")}
        </p>
      </div>
    </section>
  );
}
