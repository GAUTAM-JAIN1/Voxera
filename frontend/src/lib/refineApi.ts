/**
 * Typed client for the Chat-to-Refine backend (backend/routers/refine_router.py).
 * Reuses api.ts's API_BASE + Bearer token convention (api.ts's authHeaders() isn't exported, so the
 * same two-line header build is repeated here instead of modifying api.ts).
 */
import { API_BASE, getAuthToken } from "@/lib/api";

export type Resolution = "replace" | "keep_existing";
export type PolicyLayer = "data" | "policy" | "safety";

export interface PolicyItem { id: string; layer: PolicyLayer; category: string; rule_text: string; priority: number; version: number }
export interface CatalogVariant { label: string; price: number }
export interface CatalogItem { id: string; name: string; category: string; price: number; in_stock: boolean; variants: CatalogVariant[] }
export interface ServiceSlot { id: string; slot_label: string; capacity: number; booked_count: number; is_active: boolean }
export interface VersionEntry { version: number; change_summary: string; created_at: string | null }

export interface RefineState {
  agent_id: string;
  active_version: number;
  business_type: string;
  policies: Record<PolicyLayer, PolicyItem[]>;
  catalog_items: CatalogItem[];
  service_slots: ServiceSlot[];
  versions: VersionEntry[];
}

export interface RefineAction {
  layer: "data" | "policy" | "safety_blocked";
  op: "toggle_stock" | "update_price" | "add_item" | "toggle_slot" | "add_policy" | "edit_policy" | "remove_policy" | "blocked";
  target?: string | null;
  in_stock?: boolean | null;
  active?: boolean | null;
  price?: number | string | null; // backend Decimal serialises as a string
  variant?: string | null;
  name?: string | null;
  item_category?: string;
  rule_text?: string | null;
  policy_category?: string;
  reason?: string;
}
export interface PolicyConflict {
  existing_policy_id: string;
  existing_rule: string;
  proposed_rule: string;
  reason: string;
  suggested_resolution: Resolution;
}
export interface RefineProposal {
  actions: RefineAction[];
  conflicts: PolicyConflict[];
  affected_test_categories: string[];
  requires_retest: boolean;
  refusals: string[];
}
export interface RetestCaseResult { id: string; title: string; category: string; passed: boolean; status: string; judge_reasoning: string; vulnerability: string }
export interface ScopedRetestReport {
  retested: boolean;
  categories_tested: string[];
  tests_run: number;
  total_suite_size: number;
  passed: number;
  failed: number;
  credits_saved_pct: number;
  skipped_reason?: string | null;
  results: RetestCaseResult[];
}
export interface ApplyResult {
  version: number;
  applied: string[];
  skipped: string[];
  change_summary: string;
  retest_report?: ScopedRetestReport | null;
  retest_error?: string | null;
}
export interface ApplyBody { proposal: RefineProposal; conflict_resolutions?: Record<string, Resolution>; run_scoped_retest?: boolean }
export type DiffEntry = Record<string, unknown>;
export interface VersionDiff {
  added: PolicyItem[];
  removed: PolicyItem[];
  modified: { id: string; before: PolicyItem; after: PolicyItem }[];
  catalog: { added: DiffEntry[]; removed: DiffEntry[]; modified: { id: string; before: DiffEntry; after: DiffEntry }[] };
}

export class RefineApiError extends Error {
  readonly status: number; // 0 = network failure / timeout
  readonly detail: string;
  constructor(status: number, detail: string) {
    super(detail);
    this.name = "RefineApiError";
    this.status = status;
    this.detail = detail;
  }
}

const STATUS_TEXT: Record<number, string> = {
  401: "Please sign in to refine this agent.",
  403: "You don't have access to this agent.",
  404: "Agent or version not found.",
  422: "The request was invalid.",
  503: "The AI provider is unavailable. Please retry in a moment.",
};

function detailOf(body: unknown, status: number): string {
  const d = (body as { detail?: unknown } | null)?.detail;
  if (typeof d === "string" && d) return d;
  if (Array.isArray(d)) {
    const msgs = d.map((x) => (x && typeof x === "object" && "msg" in x ? String((x as { msg: unknown }).msg) : String(x)));
    if (msgs.length) return msgs.join("; ");
  }
  return STATUS_TEXT[status] ?? `Request failed (${status})`;
}

async function request<T>(agentId: string, path: string, method: "GET" | "POST", body?: unknown, timeoutMs = 20000): Promise<T> {
  const headers: Record<string, string> = { Accept: "application/json" };
  const token = getAuthToken();
  if (token) headers["Authorization"] = `Bearer ${token}`;
  if (body !== undefined) headers["Content-Type"] = "application/json";

  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  let res: Response;
  try {
    res = await fetch(`${API_BASE}/api/agents/${encodeURIComponent(agentId)}/refine${path}`, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: ctrl.signal,
      cache: "no-store",
    });
  } catch (err) {
    const timedOut = err instanceof DOMException && err.name === "AbortError";
    throw new RefineApiError(0, timedOut ? `Request timed out after ${Math.round(timeoutMs / 1000)}s` : "Network error. Check your connection.");
  } finally {
    clearTimeout(timer);
  }
  const text = await res.text().catch(() => "");
  let json: unknown = null;
  try {
    json = text ? JSON.parse(text) : null;
  } catch {
    /* non-JSON error body */
  }
  if (!res.ok) throw new RefineApiError(res.status, detailOf(json, res.status));
  return json as T;
}

export const getRefineState = (agentId: string) => request<RefineState>(agentId, "/state", "GET", undefined, 15000);
export const proposeRefinement = (agentId: string, message: string) =>
  request<RefineProposal>(agentId, "/propose", "POST", { message }, 30000);
export const applyRefinement = (agentId: string, body: ApplyBody) =>
  request<ApplyResult>(agentId, "/apply", "POST", body, 150000); // may include an LLM-backed scoped re-test
export const rollbackAgentVersion = (agentId: string, targetVersion: number) =>
  request<ApplyResult>(agentId, "/rollback", "POST", { target_version: targetVersion });
export const getVersionDiff = (agentId: string, fromVersion: number, toVersion: number) =>
  request<VersionDiff>(agentId, `/diff?from_version=${fromVersion}&to_version=${toVersion}`, "GET");
export const runScopedRetest = (agentId: string, categories: string[]) =>
  request<ScopedRetestReport>(agentId, "/retest", "POST", { categories }, 150000);
