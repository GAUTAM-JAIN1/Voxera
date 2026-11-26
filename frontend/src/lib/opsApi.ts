/**
 * Voxera Task 3D-1: typed client for owner Ops, Telegram link, integrations and
 * the public customer receipt. Reuses api.ts's API_BASE and Bearer-token source.
 * api.ts itself is untouched (its authHeaders() is private, so the header is rebuilt here).
 */
import { API_BASE, getAuthToken } from "@/lib/api";

const TIMEOUT_MS = 15_000;

/** Thrown for every non-2xx response. Status 0 means network failure or timeout. */
export class OpsApiError extends Error {
  readonly status: number;
  readonly detail: unknown;

  constructor(status: number, detail: unknown) {
    super(messageFrom(detail) ?? `Request failed (${status})`);
    this.name = "OpsApiError";
    this.status = status;
    this.detail = detail;
  }
}

function messageFrom(detail: unknown): string | null {
  if (typeof detail === "string" && detail.trim()) return detail;
  if (Array.isArray(detail)) {
    // FastAPI 422 shape: [{ loc, msg, type }, ...]
    const msgs = detail.map((d) => (d?.msg ? String(d.msg) : "")).filter(Boolean);
    if (msgs.length) return msgs.join("; ");
  }
  return null;
}

// ---------------------------------------------------------------------------
// Payload types (mirror the backend contracts)
// ---------------------------------------------------------------------------

/** Known statuses. The `(string & {})` tail keeps the union open for new ones. */
export type OpsOrderStatus =
  | "pending_owner"
  | "accepted"
  | "ready"
  | "rejected"
  | "completed"
  | "cancelled"
  | (string & {});

/** Statuses the owner may set through PATCH .../status. */
export type OpsStatusAction = "accepted" | "ready" | "rejected" | "completed" | "cancelled";

/** Decimal fields may serialise as strings, so formatters accept both. */
export type MoneyValue = number | string;

export interface OpsOrderItem {
  name: string;
  variant?: string | null;
  qty: number;
  unit_price: MoneyValue;
}

export interface OpsAgentSummary {
  id: string;
  name: string;
  business_type: string;
  active_version: number | null;
  telegram_linked: boolean;
  webhook_url: string | null;
  webhook_configured: boolean;
  webhook_secret_masked: string | null;
}

export interface OpsCounts {
  pending_owner: number;
  accepted: number;
  ready: number;
  rejected: number;
  completed: number;
  total: number;
}

export interface OpsOrder {
  id: string;
  public_code: string;
  order_type: string;
  status: OpsOrderStatus;
  items_json: OpsOrderItem[];
  verified_total: MoneyValue;
  customer_name: string;
  customer_phone: string;
  slot_id: string | null;
  resolution_confidence: number | null;
  customer_telegram_linked: boolean;
  customer_tracking_url: string | null;
  created_at: string;
  updated_at: string;
}

export interface OpsCatalogItem {
  id: string;
  name: string;
  in_stock: boolean;
  category?: string | null;
  price?: MoneyValue | null;
  unit_price?: MoneyValue | null;
  variants?: unknown[];
}

/** Shape is not used by 3D-1; only `id` is typed and other fields pass through. */
export interface OpsServiceSlot {
  id: string;
  [field: string]: unknown;
}

export interface OpsOverview {
  agent: OpsAgentSummary;
  counts: OpsCounts;
  orders: OpsOrder[];
  catalog_items: OpsCatalogItem[];
  service_slots: OpsServiceSlot[];
}

export interface OpsStatusUpdateResult {
  order_id: string;
  public_code: string;
  status: OpsOrderStatus;
  previous_status: OpsOrderStatus;
  outbox_enqueued: boolean;
}

export interface OpsStockResult {
  item_id: string;
  name: string;
  in_stock: boolean;
}

export interface OpsIntegrationsRequest {
  webhook_url?: string | null;
  rotate_webhook_secret?: boolean;
}

export interface OpsIntegrationsResult {
  agent_id: string;
  webhook_url: string | null;
  webhook_configured: boolean;
  webhook_secret_masked: string | null;
  /** Plaintext signing secret. Returned only on save or rotate, so show it once. */
  webhook_secret_once: string | null;
}

export interface TelegramLinkStatus {
  linked: boolean;
  chat_id_masked: string | null;
  deep_link_url: string;
  bot_username: string;
  bot_configured: boolean;
}

export interface PublicOrderReceipt {
  public_code: string;
  status: OpsOrderStatus;
  order_type: string;
  items_json: OpsOrderItem[];
  verified_total: MoneyValue;
  customer_name: string;
  telegram_tracking_linked: boolean;
  telegram_tracking_url: string | null;
  created_at: string;
  updated_at: string;
}

// ---------------------------------------------------------------------------
// Transport
// ---------------------------------------------------------------------------

interface CallOptions {
  method?: "GET" | "PATCH" | "PUT" | "DELETE";
  body?: unknown;
  /** false for public endpoints, so no Authorization header is sent. */
  auth?: boolean;
}

async function opsCall<T>(path: string, { method = "GET", body, auth = true }: CallOptions = {}): Promise<T> {
  const headers: Record<string, string> = { Accept: "application/json" };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (auth) {
    const token = getAuthToken();
    if (!token) throw new OpsApiError(401, "Sign in to manage this agent");
    headers.Authorization = `Bearer ${token}`;
  }

  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), TIMEOUT_MS);
  let res: Response;
  try {
    res = await fetch(`${API_BASE}${path}`, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      cache: "no-store",
      signal: ctrl.signal,
    });
  } catch (err) {
    const timedOut = err instanceof DOMException && err.name === "AbortError";
    throw new OpsApiError(
      0,
      timedOut ? `Request timed out after ${TIMEOUT_MS / 1000}s` : "Network error. Check your connection."
    );
  } finally {
    clearTimeout(timer);
  }

  const text = await res.text().catch(() => "");
  let data: unknown = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = null; // non-JSON body, e.g. a proxy's plain-text 502
  }

  if (!res.ok) {
    const detail = (data as { detail?: unknown } | null)?.detail;
    throw new OpsApiError(res.status, detail ?? (text ? text.slice(0, 160) : undefined));
  }
  return data as T;
}

// ---------------------------------------------------------------------------
// Ops endpoints (Bearer)
// ---------------------------------------------------------------------------

const agentBase = (agentId: string) => `/api/agents/${encodeURIComponent(agentId)}`;

export function getOpsOverview(agentId: string): Promise<OpsOverview> {
  return opsCall<OpsOverview>(`${agentBase(agentId)}/ops/overview`);
}

export function updateOrderStatus(
  agentId: string,
  orderId: string,
  status: OpsStatusAction,
  note?: string
): Promise<OpsStatusUpdateResult> {
  return opsCall<OpsStatusUpdateResult>(`${agentBase(agentId)}/ops/orders/${encodeURIComponent(orderId)}/status`, {
    method: "PATCH",
    body: { status, note },
  });
}

export function toggleCatalogStock(agentId: string, itemId: string, inStock: boolean): Promise<OpsStockResult> {
  return opsCall<OpsStockResult>(`${agentBase(agentId)}/ops/catalog/${encodeURIComponent(itemId)}/stock`, {
    method: "PATCH",
    body: { in_stock: inStock },
  });
}

export function updateOpsIntegrations(agentId: string, payload: OpsIntegrationsRequest): Promise<OpsIntegrationsResult> {
  return opsCall<OpsIntegrationsResult>(`${agentBase(agentId)}/ops/integrations`, { method: "PUT", body: payload });
}

// ---------------------------------------------------------------------------
// Owner Telegram link (Bearer)
// ---------------------------------------------------------------------------

export function getTelegramLinkStatus(agentId: string): Promise<TelegramLinkStatus> {
  return opsCall<TelegramLinkStatus>(`${agentBase(agentId)}/telegram/link`);
}

export function unlinkTelegramOwner(agentId: string): Promise<{ linked: boolean }> {
  return opsCall<{ linked: boolean }>(`${agentBase(agentId)}/telegram/link`, { method: "DELETE" });
}

// ---------------------------------------------------------------------------
// Public customer receipt (no auth)
// ---------------------------------------------------------------------------

/** Accepts "VX-4092" or "#VX-4092". The "#" is display-only and is never sent. */
export function getPublicOrderReceipt(publicCode: string): Promise<PublicOrderReceipt> {
  const code = publicCode.trim().replace(/^#/, "");
  return opsCall<PublicOrderReceipt>(`/api/public/orders/${encodeURIComponent(code)}`, { auth: false });
}

/**
 * Full EventSource URL for the owner ops SSE stream (Task 3D-2), or null when signed out.
 * EventSource cannot send headers, so the JWT goes in the query string.
 */
export function buildOpsStreamUrl(agentId: string): string | null {
  const token = getAuthToken();
  if (!token) return null;
  return `${API_BASE}${agentBase(agentId)}/ops/stream?token=${encodeURIComponent(token)}`;
}
