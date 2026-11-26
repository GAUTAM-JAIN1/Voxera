"use client";

import React, { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import {
  Bot,
  Check,
  Copy,
  ExternalLink,
  KeyRound,
  Link2,
  Link2Off,
  RefreshCw,
  Rocket,
  Terminal,
  Webhook,
  X,
  type LucideIcon,
} from "lucide-react";
import {
  getOpsOverview,
  getTelegramLinkStatus,
  unlinkTelegramOwner,
  updateOpsIntegrations,
  type OpsIntegrationsResult,
  type OpsOverview,
  type TelegramLinkStatus,
} from "@/lib/opsApi";

export interface ProceedToLaunchModalProps {
  isOpen: boolean;
  onClose: () => void;
  agentId: string;
  agentName: string;
  businessType?: string;
  onOpenOpsDashboard?: () => void;
}

type Notice = { tone: "ok" | "err"; text: string } | null;

const CARD = { "--r": "20px" } as React.CSSProperties;
const RECESSED: React.CSSProperties = {
  background: "var(--glass-recessed-bg)",
  border: "1px solid var(--glass-recessed-border)",
};

const errText = (err: unknown) => (err instanceof Error ? err.message : "Something went wrong.");
const isHttpUrl = (v: string) => /^https?:\/\/\S+$/i.test(v);

async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    return false;
  }
}

function ReadinessCard({
  step,
  title,
  icon: Icon,
  done,
  optional,
  children,
}: {
  step: number;
  title: string;
  icon: LucideIcon;
  done?: boolean;
  optional?: boolean;
  children: React.ReactNode;
}) {
  const badge = done ? "Done" : optional ? "Optional" : "To do";
  return (
    <section className="glass-panel flex flex-col gap-3 p-4 sm:p-5" style={CARD} aria-label={title}>
      <header className="flex items-center justify-between gap-3">
        <div className="flex min-w-0 items-center gap-2.5">
          <span
            className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full text-[11px] font-bold"
            style={{ background: "var(--white-crisp)", color: "var(--text-inverse)" }}
          >
            {step}
          </span>
          <Icon className="h-4 w-4 shrink-0" style={{ color: "var(--text-secondary)" }} />
          <h4 className="truncate text-sm font-semibold" style={{ color: "var(--text-primary)" }}>
            {title}
          </h4>
        </div>
        <span
          className="glass-pill shrink-0 px-2.5 py-1 text-[10px] font-semibold uppercase tracking-wider"
          style={{ color: done ? "var(--accent-emerald)" : "var(--text-muted)" }}
        >
          {badge}
        </span>
      </header>
      {children}
    </section>
  );
}

function Note({ children }: { children: React.ReactNode }) {
  return (
    <p className="rounded-lg px-2.5 py-2 text-xs" style={{ ...RECESSED, color: "var(--accent-amber)" }}>
      {children}
    </p>
  );
}

function CopyRow({
  label,
  value,
  copied,
  onCopy,
}: {
  label: string;
  value: string;
  copied: boolean;
  onCopy: () => void;
}) {
  return (
    <div className="flex flex-col gap-1.5">
      <span className="telemetry">{label}</span>
      <div className="flex items-center gap-2">
        <code
          className="min-w-0 flex-1 truncate rounded-lg px-2.5 py-2 font-mono text-xs"
          style={{ ...RECESSED, color: "var(--text-primary)" }}
        >
          {value}
        </code>
        <button type="button" onClick={onCopy} aria-label={`Copy ${label}`} className="btn-glass h-8 w-8 shrink-0">
          {copied ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
        </button>
      </div>
    </div>
  );
}

export function ProceedToLaunchModal({
  isOpen,
  onClose,
  agentId,
  agentName,
  businessType,
  onOpenOpsDashboard,
}: ProceedToLaunchModalProps) {
  const router = useRouter();
  const [telegram, setTelegram] = useState<TelegramLinkStatus | null>(null);
  const [overview, setOverview] = useState<OpsOverview | null>(null);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [notice, setNotice] = useState<Notice>(null);
  const [webhookDraft, setWebhookDraft] = useState("");
  const [draftTouched, setDraftTouched] = useState(false);
  const [secretOnce, setSecretOnce] = useState<string | null>(null);
  const [copiedKey, setCopiedKey] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setLoadError(null);
    try {
      const [tg, ov] = await Promise.all([getTelegramLinkStatus(agentId), getOpsOverview(agentId)]);
      setTelegram(tg);
      setOverview(ov);
    } catch (err) {
      setLoadError(errText(err));
    } finally {
      setLoading(false);
    }
  }, [agentId]);

  // Fetch on open. Clear the one-time secret and notices on close.
  useEffect(() => {
    if (isOpen) {
      void load();
    } else {
      setSecretOnce(null);
      setNotice(null);
      setDraftTouched(false);
    }
  }, [isOpen, load]);

  // Mirror the saved webhook into the input until the owner starts typing.
  useEffect(() => {
    if (overview && !draftTouched) setWebhookDraft(overview.agent.webhook_url ?? "");
  }, [overview, draftTouched]);

  useEffect(() => {
    if (!isOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [isOpen, onClose]);

  const run = async (key: string, fn: () => Promise<void>) => {
    setBusy(key);
    setNotice(null);
    try {
      await fn();
    } catch (err) {
      setNotice({ tone: "err", text: errText(err) });
    } finally {
      setBusy(null);
    }
  };

  const applyIntegrations = (res: OpsIntegrationsResult) => {
    setOverview(
      (prev) =>
        prev && {
          ...prev,
          agent: {
            ...prev.agent,
            webhook_url: res.webhook_url,
            webhook_configured: res.webhook_configured,
            webhook_secret_masked: res.webhook_secret_masked,
          },
        }
    );
    if (res.webhook_secret_once) setSecretOnce(res.webhook_secret_once);
  };

  const onSaveWebhook = () => {
    const url = webhookDraft.trim();
    if (url && !isHttpUrl(url)) {
      setNotice({ tone: "err", text: "Webhook must start with http:// or https://" });
      return;
    }
    void run("save", async () => {
      applyIntegrations(await updateOpsIntegrations(agentId, { webhook_url: url || null }));
      setDraftTouched(false);
      setNotice({ tone: "ok", text: url ? "Webhook saved." : "Webhook cleared." });
    });
  };

  const onRotate = () =>
    void run("rotate", async () => {
      const res = await updateOpsIntegrations(agentId, { rotate_webhook_secret: true });
      applyIntegrations(res);
      setNotice({ tone: "ok", text: res.webhook_secret_once ? "New signing secret generated." : "Secret rotated." });
    });

  const onUnlink = () => {
    if (!window.confirm("Unlink the owner Telegram bot? Order alerts stop until you reconnect.")) return;
    void run("unlink", async () => {
      await unlinkTelegramOwner(agentId);
      await load();
      setNotice({ tone: "ok", text: "Telegram unlinked." });
    });
  };

  const onRefresh = () => void run("refresh", load);

  const onCopy = async (key: string, text: string) => {
    if (!(await copyText(text))) {
      setNotice({ tone: "err", text: "Copy blocked by the browser. Select the text and copy it manually." });
      return;
    }
    setCopiedKey(key);
    window.setTimeout(() => setCopiedKey((k) => (k === key ? null : k)), 1500);
  };

  if (!isOpen) return null;

  const dashboardPath = `/ops/${agentId}`;
  const openDashboard = () => {
    if (onOpenOpsDashboard) onOpenOpsDashboard();
    else router.push(dashboardPath);
  };
  const working = busy !== null;

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby="proceed-to-launch-title"
      className="fixed inset-0 z-50 flex items-center justify-center bg-slate-950/60 p-4 backdrop-blur-xl"
      onClick={(e) => {
        e.stopPropagation();
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="glass-panel-elevated flex max-h-[90vh] w-full max-w-2xl flex-col p-5 sm:p-7">
        <header className="mb-5 flex items-start justify-between gap-4">
          <div className="min-w-0">
            <p className="telemetry">Go live · launch readiness</p>
            <h3
              id="proceed-to-launch-title"
              className="mt-1 truncate text-xl font-bold tracking-tight"
              style={{ color: "var(--text-primary)" }}
            >
              Proceed to Launch: {agentName}
            </h3>
            <p className="mt-0.5 text-xs" style={{ color: "var(--text-muted)" }}>
              {businessType ?? overview?.agent.business_type ?? "Business"} ·{" "}
              {overview ? `${overview.counts.total} orders so far` : "Checking readiness…"}
            </p>
          </div>
          <button type="button" onClick={onClose} aria-label="Close launch panel" className="btn-glass h-8 w-8 shrink-0">
            <X className="h-4 w-4" />
          </button>
        </header>

        <div className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto pr-1">
          {loadError && (
            <div
              role="alert"
              className="flex items-center justify-between gap-3 rounded-xl px-3 py-2.5 text-xs"
              style={{ background: "rgba(239, 68, 68, 0.1)", color: "var(--accent-crimson)" }}
            >
              <span>{loadError}</span>
              <button type="button" onClick={() => void load()} className="btn-glass h-7 px-3 text-[11px]">
                Retry
              </button>
            </div>
          )}
          {notice && (
            <p
              role="status"
              className="rounded-xl px-3 py-2 text-xs"
              style={{
                background: "var(--glass-recessed-bg)",
                color: notice.tone === "ok" ? "var(--accent-emerald)" : "var(--accent-crimson)",
              }}
            >
              {notice.text}
            </p>
          )}

          <ReadinessCard step={1} title="Owner Telegram Ops Bot" icon={Bot} done={telegram?.linked}>
            {!telegram ? (
              <p className="text-xs" style={{ color: "var(--text-muted)" }}>
                {loading ? "Checking bot link…" : "Status unavailable."}
              </p>
            ) : (
              <>
                {telegram.linked ? (
                  <div className="flex flex-wrap items-center gap-2">
                    <span
                      className="glass-pill flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium"
                      style={{ color: "var(--accent-emerald)" }}
                    >
                      <Check className="h-3.5 w-3.5" /> Linked · chat {telegram.chat_id_masked ?? "hidden"}
                    </span>
                    <button type="button" onClick={onUnlink} disabled={working} className="btn-glass h-8 px-3 text-xs">
                      <Link2Off className="h-3.5 w-3.5" /> Unlink
                    </button>
                  </div>
                ) : (
                  telegram.bot_configured && (
                    <a
                      href={telegram.deep_link_url}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="btn-white h-9 self-start px-4 text-xs"
                    >
                      <Link2 className="h-3.5 w-3.5" /> Connect Telegram Bot
                      <ExternalLink className="h-3 w-3 opacity-70" />
                    </a>
                  )
                )}
                {!telegram.bot_configured && <Note>Bot token not configured on server.</Note>}
                <div>
                  <button type="button" onClick={onRefresh} disabled={working} className="btn-glass h-8 px-3 text-xs">
                    <RefreshCw className={`h-3.5 w-3.5 ${busy === "refresh" ? "animate-spin" : ""}`} /> Refresh Status
                  </button>
                </div>
              </>
            )}
          </ReadinessCard>

          <ReadinessCard
            step={2}
            title="Signed Outbound Webhook (POS / n8n / Sheets)"
            icon={Webhook}
            done={overview?.agent.webhook_configured}
            optional
          >
            <input
              type="url"
              aria-label="Webhook URL"
              value={webhookDraft}
              disabled={!overview}
              onChange={(e) => {
                setWebhookDraft(e.target.value);
                setDraftTouched(true);
              }}
              placeholder="https://your-pos.example/hooks/voxera"
              className="glass-input-etched h-10 w-full rounded-xl px-3 text-sm outline-none focus:ring-1 focus:ring-white/30"
              style={{ color: "var(--text-primary)" }}
            />
            <div className="flex flex-wrap gap-2">
              <button
                type="button"
                onClick={onSaveWebhook}
                disabled={working || !overview}
                className="btn-white h-9 px-4 text-xs"
              >
                Save Webhook
              </button>
              <button
                type="button"
                onClick={onRotate}
                disabled={working || !overview}
                className="btn-glass h-9 px-4 text-xs"
              >
                <KeyRound className="h-3.5 w-3.5" /> Rotate Secret
              </button>
            </div>
            {overview?.agent.webhook_secret_masked && (
              <p className="font-mono text-xs" style={{ color: "var(--text-muted)" }}>
                Current secret: {overview.agent.webhook_secret_masked}
              </p>
            )}
            {secretOnce && (
              <div className="flex flex-col gap-2 rounded-xl p-3" style={RECESSED}>
                <p className="text-xs font-semibold" style={{ color: "var(--accent-amber)" }}>
                  Shown once — copy now to verify X-Voxera-Signature (HMAC-SHA256)
                </p>
                <div className="flex items-center gap-2">
                  <code className="min-w-0 flex-1 break-all font-mono text-xs" style={{ color: "var(--text-primary)" }}>
                    {secretOnce}
                  </code>
                  <button
                    type="button"
                    onClick={() => void onCopy("secret", secretOnce)}
                    aria-label="Copy signing secret"
                    className="btn-glass h-8 w-8 shrink-0"
                  >
                    {copiedKey === "secret" ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                  </button>
                </div>
              </div>
            )}
          </ReadinessCard>

          <ReadinessCard step={3} title="Launch Actions" icon={Rocket} done={telegram?.linked}>
            <CopyRow
              label="Agent ID"
              value={agentId}
              copied={copiedKey === "agent"}
              onCopy={() => void onCopy("agent", agentId)}
            />
            <CopyRow
              label="Ops dashboard"
              value={dashboardPath}
              copied={copiedKey === "dashboard"}
              onCopy={() => void onCopy("dashboard", dashboardPath)}
            />
            <button type="button" onClick={openDashboard} className="btn-white h-10 w-full text-sm">
              <Rocket className="h-4 w-4" /> Open Live Ops Dashboard
              <ExternalLink className="h-3.5 w-3.5 opacity-70" />
            </button>
            <Link
              href={`/developers/${agentId}`}
              className="btn-glass h-10 w-full text-sm flex items-center justify-center gap-2"
            >
              <Terminal className="h-4 w-4" /> Open Developer Console
              <ExternalLink className="h-3.5 w-3.5 opacity-70" />
            </Link>
          </ReadinessCard>
        </div>
      </div>
    </div>
  );
}
