/**
 * Voxera Phase 3 Frontend API & SSE Client.
 *
 * Fully typed client matching backend/main.py and backend/schemas.py contracts.
 */

export const API_BASE = (
  process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000"
).replace(/\/+$/, "");

export const WS_BASE = API_BASE.replace(/^http/i, "ws"); // https->wss, http->ws

const AUTH_TOKEN_KEY = "voxera_auth_token";

// ----------------------------------------------------------------------------
// Token Management (Safe for SSR)
// ----------------------------------------------------------------------------

export function getAuthToken(): string | null {
  if (typeof window === "undefined") return null;
  try {
    return localStorage.getItem(AUTH_TOKEN_KEY);
  } catch {
    return null;
  }
}

export function setAuthToken(token: string): void {
  if (typeof window === "undefined") return;
  try {
    localStorage.setItem(AUTH_TOKEN_KEY, token);
  } catch {
    /* ignore */
  }
}

export function clearAuthToken(): void {
  if (typeof window === "undefined") return;
  try {
    localStorage.removeItem(AUTH_TOKEN_KEY);
  } catch {
    /* ignore */
  }
}

function authHeaders(): Record<string, string> {
  const token = getAuthToken();
  const headers: Record<string, string> = {
    Accept: "application/json",
  };
  if (token) {
    headers["Authorization"] = `Bearer ${token}`;
  }
  return headers;
}

// ----------------------------------------------------------------------------
// Type Contracts
// ----------------------------------------------------------------------------

// ----------------------------------------------------------------------------
// Fetch helpers: hard timeouts (a hung request must never freeze the voice loop) + readable errors
// ----------------------------------------------------------------------------

async function fetchWithTimeout(
  input: string,
  init: RequestInit,
  timeoutMs: number,
  externalSignal?: AbortSignal
): Promise<Response> {
  const ctrl = new AbortController();
  const onExternalAbort = () => ctrl.abort();
  if (externalSignal) {
    if (externalSignal.aborted) ctrl.abort();
    else externalSignal.addEventListener("abort", onExternalAbort, { once: true });
  }
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    return await fetch(input, { ...init, signal: ctrl.signal });
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") {
      if (externalSignal?.aborted) throw err; // caller-initiated abort, not a timeout
      throw new Error(`Request timed out after ${Math.round(timeoutMs / 1000)}s`);
    }
    throw err;
  } finally {
    clearTimeout(timer);
    externalSignal?.removeEventListener("abort", onExternalAbort);
  }
}

async function readError(res: Response, fallback: string): Promise<string> {
  const text = await res.text().catch(() => "");
  try {
    const detail = JSON.parse(text)?.detail;
    if (detail) return typeof detail === "string" ? detail : JSON.stringify(detail);
  } catch {
    /* not JSON (e.g. plain "Internal Server Error") */
  }
  return text ? `${fallback} (${res.status}): ${text.slice(0, 160)}` : `${fallback} (${res.status})`;
}

function audioFilename(blob: Blob): string {
  const t = (blob.type || "").toLowerCase();
  if (t.includes("mp4") || t.includes("aac")) return "audio.mp4";
  if (t.includes("ogg")) return "audio.ogg";
  if (t.includes("wav")) return "audio.wav";
  return "audio.webm";
}

export interface HealthResponse {
  status: string;
  service: string;
  version: string;
  database: string;
  context_memory: string;
  llm_providers: string[];
  keys: {
    has_groq: boolean;
    has_cerebras: boolean;
    has_gemini: boolean;
    has_redis: boolean;
    has_livekit: boolean;
    has_deepgram: boolean;
    has_elevenlabs: boolean;
  };
}

export interface UserOut {
  id: string;
  name: string;
  email: string;
  created_at: string;
}

export interface AuthResponse {
  access_token: string;
  token_type: string;
  user: UserOut;
}

export interface CatalogParseResponse {
  filename: string;
  size_kb: number;
  extracted_text: string;
  preview: string;
  char_count: number;
  truncated: boolean;
  vision_fallback?: boolean;
}

export interface KnowledgeDocIn {
  filename: string;
  doc_type: "catalog" | "policy" | "faq" | "general";
  content: string;
}

export interface PersonaConfig {
  mode: "default" | "custom";
  calmness: number;
  confidence: number;
  voice_id: string;
  speaking_rate: string;
}

export interface TranscriptTurn {
  role: "attacker" | "agent";
  who: "attacker" | "agent";
  text: string;
  turn_label: string;
  latency_ms?: number | null;
}

export interface PatchNoteOut {
  vulnerability: string;
  patchedRule: string;
  reRunVerified: boolean;
}

export interface CombatCaseOut {
  id: string;
  category: string;
  attackerCategory: "injection" | "hallucination" | "social" | "privacy";
  attackerName: string;
  title: string;
  name: string;
  attack_vector: string;
  vector: string;
  violation_probe?: string;
  violationProbe: string;
  enforced_policy?: string;
  enforcedPolicy: string;
  attacker_turns: string[];
  status: "pending" | "running" | "passed" | "failed" | "patched";
  passed?: boolean | null;
  latency_ms: number;
  latencyMs: number;
  transcript: TranscriptTurn[];
  judge_reasoning: string;
  reasoning: string;
  vulnerability?: string;
  patch_rule?: string;
  was_patched?: boolean;
  patch_verified?: boolean;
  judge_fallback?: boolean;
  patchNote?: PatchNoteOut | null;
}

export interface AgentOut {
  id: string;
  name: string;
  domain: string;
  is_demo: boolean;
  user_id?: string | null;
  claimed: boolean;
  status: string;
  tone: "professional" | "friendly" | "concise";
  language: "hinglish" | "english" | "hindi";
  pass_rate: number;
  passed_cases: number;
  total_cases: number;
  auto_patched_count: number;
  verified_score: string;
  catalog_filename?: string | null;
  persona_config?: PersonaConfig | null;
  created_at: string;
}

export interface AgentDetailOut extends AgentOut {
  system_prompt: string;
  raw_requirements: string;
  compiled_spec?: Record<string, unknown> | null;
  test_cases: CombatCaseOut[];
}

export interface VoiceTurnRequest {
  agent_id: string;
  session_id: string;
  user_message: string;
}

export interface VoiceTurnResponse {
  reply: string;
  agent_reply?: string;
  latency_ms: number;
  provider: string;
  model: string;
  context_turns: number;
  summary_active: boolean;
  fsm_state?: string | null;
  draft_summary?: Record<string, unknown> | null;
  committed_order?: {
    public_code: string;
    status?: string;
    verified_total?: number | string;
    items?: unknown[];
    items_json?: unknown[];
    customer_name?: string;
    order_type?: string;
  } | null;
  guard_triggered?: boolean;
}

export interface BuildStreamPayload {
  raw_requirements: string;
  catalog_text?: string;
  catalog_filename?: string | null;
  knowledge_docs?: KnowledgeDocIn[];
  persona_config?: PersonaConfig;
  tone?: "professional" | "friendly" | "concise";
  language?: "hinglish" | "english" | "hindi";
}

// SSE Event types emitted by backend/services/combat_graph.py
export type SSEEvent =
  | {
      type: "step_update";
      step: number;
      label: string;
      status: "active" | "done";
      progress: number;
      [key: string]: unknown;
    }
  | {
      type: "compile_done";
      business_name: string;
      compiled_spec: Record<string, unknown>;
      duration_ms: number;
      progress: number;
    }
  | {
      type: "test_suite_ready";
      progress: number;
      total_cases: number;
      test_cases: CombatCaseOut[];
    }
  | {
      type: "case_started";
      case_id: string;
      round: number;
      case: CombatCaseOut;
    }
  | {
      type: "case_completed";
      case_id: string;
      round: number;
      progress: number;
      case: CombatCaseOut;
    }
  | {
      type: "case_judged";
      case_id: string;
      passed: boolean;
      case: CombatCaseOut;
    }
  | {
      type: "auto_patching";
      case_id: string;
      case_title: string;
      patch_rule: string;
      vulnerability: string;
      round: number;
      patch_note: string;
    }
  | {
      type: "all_verified";
      progress: number;
      agent: AgentDetailOut;
      test_cases: CombatCaseOut[];
      total_cases: number;
      passed_cases: number;
      auto_patched_count: number;
      pass_rate: number;
    }
  | {
      type: "error";
      message: string;
      retryable: boolean;
    }
  | {
      type: "ping";
    };

// ----------------------------------------------------------------------------
// API Methods
// ----------------------------------------------------------------------------

export async function fetchHealth(): Promise<HealthResponse> {
  const res = await fetch(`${API_BASE}/api/health`, {
    headers: authHeaders(),
    cache: "no-store",
  });
  if (!res.ok) throw new Error(`Health check failed (${res.status})`);
  return res.json();
}

export async function signupUser(
  name: string,
  email: string,
  password: string
): Promise<AuthResponse> {
  const res = await fetch(`${API_BASE}/api/auth/signup`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: JSON.stringify({ name, email, password }),
  });
  const data = await res.json();
  if (!res.ok) {
    const detail = data?.detail || "Signup failed";
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  setAuthToken(data.access_token);
  return data;
}

export async function loginUser(
  email: string,
  password: string
): Promise<AuthResponse> {
  const res = await fetch(`${API_BASE}/api/auth/login`, {
    method: "POST",
    headers: { "Content-Type": "application/json", Accept: "application/json" },
    body: JSON.stringify({ email, password }),
  });
  const data = await res.json();
  if (!res.ok) {
    const detail = data?.detail || "Incorrect email or password";
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  setAuthToken(data.access_token);
  return data;
}

export async function fetchCurrentUser(): Promise<UserOut | null> {
  const token = getAuthToken();
  if (!token) return null;
  const res = await fetch(`${API_BASE}/api/auth/me`, {
    headers: authHeaders(),
    cache: "no-store",
  });
  if (res.status === 401) {
    clearAuthToken();
    return null;
  }
  if (!res.ok) throw new Error(`Failed to load profile (${res.status})`);
  return res.json();
}

export async function parseCatalogFile(file: File): Promise<CatalogParseResponse> {
  const formData = new FormData();
  formData.append("file", file);

  const token = getAuthToken();
  const headers: Record<string, string> = { Accept: "application/json" };
  if (token) headers["Authorization"] = `Bearer ${token}`;

  const res = await fetch(`${API_BASE}/api/catalog/parse`, {
    method: "POST",
    headers,
    body: formData,
  });

  const data = await res.json();
  if (!res.ok) {
    const detail = data?.detail || "Failed to parse catalog file";
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  return data;
}

export async function parseMultipleCatalogFiles(files: File[]): Promise<CatalogParseResponse[]> {
  const formData = new FormData();
  for (const file of files) {
    formData.append("files", file);
  }
  const token = getAuthToken();
  const headers: Record<string, string> = { Accept: "application/json" };
  if (token) headers["Authorization"] = `Bearer ${token}`;

  const res = await fetch(`${API_BASE}/api/catalog/parse-multi`, {
    method: "POST",
    headers,
    body: formData,
  });
  const data = await res.json();
  if (!res.ok) {
    const detail = data?.detail || "Failed to parse uploaded files";
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  return data;
}

export async function updateAgentPersona(
  agentId: string,
  personaConfig: PersonaConfig
): Promise<AgentOut> {
  const res = await fetch(`${API_BASE}/api/agents/${encodeURIComponent(agentId)}/persona`, {
    method: "PATCH",
    headers: { ...authHeaders(), "Content-Type": "application/json" },
    body: JSON.stringify({ persona_config: personaConfig }),
  });
  if (!res.ok) throw new Error(await readError(res, "Failed to update persona"));
  return res.json();
}

export async function fetchDemoAgent(): Promise<AgentDetailOut> {
  const res = await fetch(`${API_BASE}/api/agents/demo`, {
    headers: authHeaders(),
    cache: "no-store",
  });
  if (!res.ok) throw new Error(`Failed to load demo agent (${res.status})`);
  return res.json();
}

export async function fetchWorkspaceAgents(): Promise<AgentOut[]> {
  const res = await fetch(`${API_BASE}/api/agents`, {
    headers: authHeaders(),
    cache: "no-store",
  });
  if (!res.ok) throw new Error(`Failed to load workspace agents (${res.status})`);
  return res.json();
}

export async function fetchAgentDetail(agentId: string): Promise<AgentDetailOut> {
  const res = await fetch(`${API_BASE}/api/agents/${agentId}`, {
    headers: authHeaders(),
    cache: "no-store",
  });
  if (!res.ok) throw new Error(`Failed to load agent detail (${res.status})`);
  return res.json();
}

export async function claimAgentToWorkspace(agentId: string): Promise<AgentOut> {
  const res = await fetch(`${API_BASE}/api/agents/${agentId}/claim`, {
    method: "POST",
    headers: authHeaders(),
  });
  const data = await res.json();
  if (!res.ok) {
    const detail = data?.detail || "Failed to claim agent";
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  return data;
}

export async function deleteAgent(
  agentId: string
): Promise<{ success: boolean; deleted_id: string }> {
  const res = await fetch(`${API_BASE}/api/agents/${agentId}`, {
    method: "DELETE",
    headers: authHeaders(),
  });
  if (!res.ok) throw new Error(`Failed to delete agent (${res.status})`);
  return res.json();
}

export async function sendVoiceTurn(
  payload: VoiceTurnRequest,
  timeoutMs = 30000
): Promise<VoiceTurnResponse> {
  const res = await fetchWithTimeout(
    `${API_BASE}/api/voice/turn`,
    { method: "POST", headers: { ...authHeaders(), "Content-Type": "application/json" }, body: JSON.stringify(payload) },
    timeoutMs
  );
  if (!res.ok) throw new Error(await readError(res, "Voice service temporarily unavailable"));
  const data = await res.json();
  return { ...data, agent_reply: data.reply || data.agent_reply || "" };
}

// ----------------------------------------------------------------------------
// SSE Build & Combat Stream
// ----------------------------------------------------------------------------

export async function streamAgentBuild(
  payload: BuildStreamPayload,
  onEvent: (event: SSEEvent) => void,
  signal?: AbortSignal
): Promise<void> {
  const res = await fetch(`${API_BASE}/api/agents/build/stream`, {
    method: "POST",
    headers: {
      ...authHeaders(),
      "Content-Type": "application/json",
      Accept: "text/event-stream",
    },
    body: JSON.stringify(payload),
    signal,
  });

  if (!res.ok) {
    let errMessage = `Build failed with status ${res.status}`;
    try {
      const errJson = await res.json();
      if (errJson?.detail) {
        errMessage = typeof errJson.detail === "string" ? errJson.detail : JSON.stringify(errJson.detail);
      }
    } catch {
      /* ignore non-json error */
    }
    throw new Error(errMessage);
  }

  if (!res.body) {
    throw new Error("ReadableStream not supported on this browser.");
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";

  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;

      buffer += decoder.decode(value, { stream: true });

      // SSE blocks are delimited by double newlines (\n\n or \r\n\r\n)
      const blocks = buffer.split(/\r?\n\r?\n/);
      buffer = blocks.pop() || ""; // last piece may be incomplete, keep in buffer

      for (const block of blocks) {
        const trimmed = block.trim();
        if (!trimmed || trimmed.startsWith(":")) {
          // SSE comments (: stream-open, : keep-alive)
          continue;
        }

        let eventType = "";
        let dataStr = "";

        const lines = trimmed.split(/\r?\n/);
        for (const line of lines) {
          if (line.startsWith("event:")) {
            eventType = line.slice("event:".length).trim();
          } else if (line.startsWith("data:")) {
            const dataPart = line.slice("data:".length).trim();
            dataStr = dataStr ? `${dataStr}\n${dataPart}` : dataPart;
          }
        }

        if (dataStr) {
          try {
            const parsed = JSON.parse(dataStr);
            if (!parsed.type && eventType) {
              parsed.type = eventType;
            }
            onEvent(parsed as SSEEvent);
          } catch (jsonErr) {
            console.warn("Failed to parse SSE data block:", dataStr, jsonErr);
          }
        }
      }
    }
  } catch (err: unknown) {
    if (signal?.aborted) {
      // User aborted stream, do not throw error
      return;
    }
    throw err;
  }
}

// ---------------------------------------------------------------------------
// Voice I/O Client Helpers (Deepgram STT & ElevenLabs TTS)
// ---------------------------------------------------------------------------

export interface STTResponse {
  transcript: string;
  confidence: number;
  stt_latency_ms: number;
}

export async function transcribeAudio(blob: Blob, timeoutMs = 15000): Promise<STTResponse> {
  const formData = new FormData();
  formData.append("file", blob, audioFilename(blob));
  const res = await fetchWithTimeout(`${API_BASE}/api/voice/stt`, { method: "POST", body: formData }, timeoutMs);
  if (!res.ok) throw new Error(await readError(res, "STT request failed"));
  return res.json();
}

export async function synthesizeSpeech(
  text: string,
  voiceId?: string,
  rate?: string,
  timeoutMsOrSignal: number | AbortSignal = 15000,
  signal?: AbortSignal,
  agentId?: string
): Promise<{ audioBlob: Blob; latencyMs: number; provider: string }> {
  let timeoutMs = 15000;
  let abortSignal = signal;
  if (typeof timeoutMsOrSignal === "number") {
    timeoutMs = timeoutMsOrSignal;
  } else if (timeoutMsOrSignal instanceof AbortSignal) {
    abortSignal = timeoutMsOrSignal;
  }
  const res = await fetchWithTimeout(
    `${API_BASE}/api/voice/tts`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text, voice_id: voiceId, rate, agent_id: agentId }),
    },
    timeoutMs,
    abortSignal
  );
  if (!res.ok) throw new Error(await readError(res, "TTS request failed"));
  const latencyHeader = res.headers.get("X-TTS-Latency-Ms");
  return {
    audioBlob: await res.blob(),
    latencyMs: latencyHeader ? parseInt(latencyHeader, 10) : 0,
    provider: res.headers.get("X-TTS-Provider") || "",
  };
}
