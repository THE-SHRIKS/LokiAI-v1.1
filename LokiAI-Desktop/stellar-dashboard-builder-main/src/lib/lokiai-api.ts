// LokiAI backend client — every call hits the real FastAPI backend.
// No mock data anywhere: if the backend is unreachable the UI must say so.

// Each deployment supplies its public API origin through VITE_LOKIAI_API_URL.
// The production URL remains the compatibility fallback for local and
// production builds; vite.config.ts requires deployed preview/staging builds
// to provide their own origin so a fresh browser cannot silently use production.
const PRODUCTION_BACKEND = "https://lokiai-uznh.onrender.com";

function normalizeBackendUrl(url: string): string {
  return url.trim().replace(/\/+$/, "");
}

const DEFAULT_BACKEND =
  normalizeBackendUrl(
    (import.meta.env.VITE_LOKIAI_API_URL as string | undefined) ?? "",
  ) || PRODUCTION_BACKEND;

export function backendUrl(): string {
  // An explicit, nonempty browser override still wins for development and
  // diagnostics. Otherwise every API call uses this deployment's build config.
  const override = normalizeBackendUrl(
    localStorage.getItem("lokiai_backend_url") ?? "",
  );
  return override || DEFAULT_BACKEND;
}

export function setBackendUrl(url: string) {
  localStorage.setItem("lokiai_backend_url", normalizeBackendUrl(url));
}

// Access token lives in a plain JS variable, not localStorage/sessionStorage —
// an XSS payload that runs in this page can still read it (nothing in-page
// can prevent that), but it can't be exfiltrated by a later script reading
// storage, and it doesn't survive a full page reload. The refresh token is
// an httpOnly cookie the backend sets on /auth/login, /auth/verify-otp and
// /auth/refresh — this file never sees its value, only the browser does.
let _accessToken: string | null = null;

export function getToken(): string | null {
  return _accessToken;
}

export function setToken(token: string) {
  _accessToken = token;
}

export function clearToken() {
  _accessToken = null;
}

export class ApiError extends Error {
  status: number;
  // Structured detail payload when the backend sent one (e.g. POST
  // /deployments 409 now includes { active_deployment_id, active_stage,
  // active_progress } alongside the human-readable message) so callers that
  // need more than the message string — like offering a "cancel that
  // deployment" action — don't have to re-parse it.
  detail?: unknown;
  constructor(status: number, message: string, detail?: unknown) {
    super(message);
    this.status = status;
    this.detail = detail;
  }
}

// A page reload wipes the in-memory access token. This exchanges the
// httpOnly refresh cookie (sent automatically via credentials:'include')
// for a fresh access token, so the user doesn't get bounced to /login on
// every refresh just because the in-memory copy is gone. Never throws.
export async function refreshAccessToken(): Promise<boolean> {
  try {
    const res = await fetch(`${backendUrl()}/auth/refresh`, {
      method: "POST",
      credentials: "include",
    });
    if (!res.ok) {
      clearToken();
      return false;
    }
    const body = (await res.json()) as { access_token: string };
    setToken(body.access_token);
    return true;
  } catch {
    return false;
  }
}

// Runs the boot-time refresh attempt exactly once no matter how many
// components ask for it concurrently (the root layout awaits this before
// rendering any route, so per-page auth guards see a settled token state).
let _authReadyPromise: Promise<void> | null = null;

export function ensureAuthReady(): Promise<void> {
  if (!_authReadyPromise) {
    _authReadyPromise = getToken() ? Promise.resolve() : refreshAccessToken().then(() => undefined);
  }
  return _authReadyPromise;
}

export async function logout(): Promise<void> {
  try {
    await fetch(`${backendUrl()}/auth/logout`, {
      method: "POST",
      credentials: "include",
      headers: getToken() ? { Authorization: `Bearer ${getToken()}` } : {},
    });
  } catch {
    // Best-effort server-side revocation — clear the local copy regardless.
  }
  clearToken();
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

// Render's free tier spins the backend down after idle and takes up to ~50s+
// to cold-start on the next request — during that window a connection can be
// refused outright (not just slow), which fetch() surfaces as a bare network
// error. That is indistinguishable at this layer from the backend actually
// being down, so a single such failure must not be reported as unreachable.
// Only a true network-level failure (fetch() throwing) retries here — a real
// HTTP response, even an error status, never hits this path.
const COLD_START_RETRY_DELAYS_MS = [2_000, 4_000, 8_000, 16_000, 20_000];

async function doFetch(path: string, headers: Record<string, string>, init: RequestInit): Promise<Response> {
  for (let attempt = 0; ; attempt++) {
    try {
      return await fetch(`${backendUrl()}${path}`, { cache: "no-store", ...init, headers, credentials: "include" });
    } catch {
      if (attempt >= COLD_START_RETRY_DELAYS_MS.length) {
        throw new ApiError(0, `Backend unreachable at ${backendUrl()}`);
      }
      await sleep(COLD_START_RETRY_DELAYS_MS[attempt]);
    }
  }
}

/**
 * Best-effort signed page-session attestation for the authenticated dashboard.
 * This deliberately bypasses request(): a 401 here must not refresh the token,
 * log the user out, or redirect an otherwise healthy page. The backend derives
 * every claim from the bearer credential; the browser supplies no claims.
 */
export async function attestDashboardPageSession(): Promise<void> {
  try {
    const token = getToken();
    if (!token) return;
    await doFetch(
      "/sylvie/page-session/dashboard",
      { Authorization: `Bearer ${token}` },
      { method: "POST" },
    );
  } catch {
    // Missing configuration, upstream failures and network errors are all
    // optional-integration outcomes: never surface them to the dashboard.
  }
}

async function request<T>(
  path: string,
  init: RequestInit = {},
  auth = true,
): Promise<T> {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    ...(init.headers as Record<string, string> | undefined),
  };
  if (auth) {
    const token = getToken();
    if (!token) throw new ApiError(401, "Not signed in");
    headers.Authorization = `Bearer ${token}`;
  }

  let res = await doFetch(path, headers, init);

  // Access token expired mid-session: try one silent refresh, then retry
  // the original call once. If the refresh token is also dead, surface the
  // 401 as usual and hard-redirect to login — no router context is
  // available this deep in the API layer, so this is the reliable path.
  if (auth && res.status === 401) {
    const refreshed = await refreshAccessToken();
    if (refreshed) {
      headers.Authorization = `Bearer ${getToken()}`;
      res = await doFetch(path, headers, init);
    } else {
      clearToken();
      if (typeof window !== "undefined") window.location.href = `${import.meta.env.BASE_URL}login`;
      throw new ApiError(401, "Session expired");
    }
  }

  const text = await res.text();
  let body: unknown = null;
  try {
    body = text ? JSON.parse(text) : null;
  } catch {
    body = text;
  }
  if (!res.ok) {
    // The backend uses two shapes: FastAPI's HTTPException emits {detail},
    // while the rate-limit and global handlers emit {error}. Reading only
    // `detail` meant those surfaced as a bare "HTTP 429" / "HTTP 500" with the
    // actual explanation thrown away — so a rate-limited sign-in told the user
    // nothing at all. Both shapes are read now, plus a readable fallback for
    // the statuses users actually hit.
    const obj = body && typeof body === "object" ? (body as Record<string, unknown>) : null;
    // `detail` can also be a structured object (e.g. the deployment
    // compatibility-gate 422 and the blocked-deployment 409 both attach
    // machine-readable fields alongside a `message` string) — read `.message`
    // out of it rather than treating a non-string detail as "nothing useful
    // to show", which previously threw away the specific reason and fell
    // back to a bare "Request failed (HTTP 409)."
    const detailObj =
      obj && obj.detail && typeof obj.detail === "object"
        ? (obj.detail as Record<string, unknown>)
        : null;
    const fromBody =
      obj && typeof obj.detail === "string"
        ? obj.detail
        : detailObj && typeof detailObj.message === "string"
          ? detailObj.message
          : obj && typeof obj.error === "string"
            ? obj.error
            : null;

    const retryAfter = res.headers.get("retry-after");
    const fallback =
      res.status === 429
        ? `Too many attempts. Please wait ${retryAfter ?? "60"} seconds and try again.`
        : res.status === 502 || res.status === 503
          ? "The server is temporarily unavailable. Please try again shortly."
          : `Request failed (HTTP ${res.status}).`;

    throw new ApiError(res.status, fromBody ?? fallback, detailObj ?? obj?.detail);
  }
  return body as T;
}

// ── Auth ─────────────────────────────────────────────────────────────────────

export async function register(email: string, password: string, name: string) {
  return request<{ user_id: string; email_verification_required: boolean }>(
    "/auth/register",
    { method: "POST", body: JSON.stringify({ email, password, name }) },
    false,
  );
}

export async function verifyOtp(email: string, otp: string) {
  const res = await request<{ access_token: string; token_type: string }>(
    "/auth/verify-otp",
    { method: "POST", body: JSON.stringify({ email, otp }) },
    false,
  );
  setToken(res.access_token);
  return res;
}

export async function resendOtp(email: string) {
  return request<{ sent: boolean }>(
    "/auth/resend-otp",
    { method: "POST", body: JSON.stringify({ email }) },
    false,
  );
}

export async function login(email: string, password: string) {
  const res = await request<{ access_token: string; token_type: string }>(
    "/auth/login",
    { method: "POST", body: JSON.stringify({ email, password }) },
    false,
  );
  setToken(res.access_token);
  return res;
}

export async function forgotPassword(email: string) {
  return request<{ message: string }>(
    "/auth/forgot-password",
    { method: "POST", body: JSON.stringify({ email }) },
    false,
  );
}

export async function resetPassword(token: string, newPassword: string) {
  return request<{ message: string }>(
    "/auth/reset-password",
    { method: "POST", body: JSON.stringify({ token, new_password: newPassword }) },
    false,
  );
}

export async function submitFeedback(category: string, message: string) {
  return request<{ ok: true; id: string; email_status: string; correlation_id: string }>(
    "/feedback",
    { method: "POST", body: JSON.stringify({ category, message }) },
  );
}

export interface Me {
  id: string;
  email: string;
  name: string;
  email_verified: boolean;
  created_at: string | null;
  // Configured-status only. The backend never returns the key itself — it is
  // decrypted server-side inside the NIM call and nowhere else.
  has_nim_key: boolean;
}

export async function getMe() {
  return request<Me>("/auth/me");
}

export async function saveNimKey(apiKey: string) {
  return request<{ saved: boolean }>("/auth/nim-key", {
    method: "PUT",
    body: JSON.stringify({ api_key: apiKey }),
  });
}

export async function deleteNimKey() {
  return request<{ deleted: boolean }>("/auth/nim-key", { method: "DELETE" });
}

// ── Devices & pairing ────────────────────────────────────────────────────────

export interface Device {
  id: string;
  name?: string;
  phone_model: string;
  cpu_arch: string;
  ram_mb: number;
  storage_free_gb: number;
  android_version: string;
  status: string;
  last_seen: string | null;
}

export async function getDevices() {
  return request<Device[]>("/devices");
}

export interface DeviceDetail extends Device {
  current_deployment: {
    deployment_id: string;
    status: string;
    progress: number;
  } | null;
}

export async function getDeviceDetail(deviceId: string) {
  return request<DeviceDetail>(`/devices/${deviceId}`);
}

export async function deleteDevice(deviceId: string) {
  return request<{ deleted: boolean }>(`/devices/${deviceId}`, { method: "DELETE" });
}

export async function generatePairingToken() {
  return request<{ token: string; qr_data: string; expires_at: string }>(
    "/pairing/generate",
    { method: "POST", body: JSON.stringify({}) },
  );
}

// ── AI assistant ─────────────────────────────────────────────────────────────

export interface ModelRecommendation {
  id: string;
  name: string;
  size_mb: number;
  task: string;
  filename?: string;
  format?: string;
  // Present when this recommendation came from the user's own catalog
  // (an upload or a previously-deployed model) rather than a fresh
  // HuggingFace search result — deploy via this direct URL instead of id.
  download_url?: string;

  // Sourced explanation, guaranteed non-empty by the backend. Optional here
  // only so a response from an older backend still type-checks during a
  // rolling deploy.
  model_id?: string;
  display_name?: string;
  capability?: string;
  description?: string;
  why_recommended?: string;
  estimated_device_fit?: "comfortable" | "good" | "tight" | "over budget" | "unknown";
  /** Which metadata source the description came from, e.g. huggingface_model_card. */
  source?: string;
  source_url?: string;
  /** The planned capability this model was selected to satisfy. */
  requested_capability?: string;
  /** Technical evidence, shown behind the card's Details disclosure. */
  runtime?: string;
  publisher?: string;
}

/** Recommendations grouped by the capability the user asked for, so a request
 *  for "a vision model and a chat model" is answered as two labelled sets
 *  rather than one undifferentiated list. */
export interface GroupedRecommendation {
  capability: string;
  requested_quantity: number;
  models: ModelRecommendation[];
}

/** A capability in the plan that could not be fulfilled. The other tasks in
 *  the same request still complete. */
export interface TaskFailure {
  capability: string;
  error_code: string;
  message: string;
}

/** Stable, machine-readable outcome codes from the assistant. `null` on a
 *  normal reply. The backend guarantees `response` is always human-readable
 *  text safe to show as-is — provider/SDK detail is logged server-side and
 *  never sent here. */
export type AssistantErrorCode =
  | "NIM_KEY_MISSING"
  | "NIM_KEY_INVALID"
  | "NIM_RATE_LIMITED"
  | "NIM_TIMEOUT"
  | "NIM_EMPTY_RESPONSE"
  | "NIM_SCHEMA_INVALID"
  | "NIM_PROVIDER_UNAVAILABLE"
  | "HF_UNAVAILABLE"
  | "MODEL_NOT_FOUND"
  | "MODEL_INCOMPATIBLE"
  | "NO_DEVICE_SELECTED";

export interface AssistantReply {
  response: string;
  action: string | null;
  search_results: ModelRecommendation[];
  error_code?: AssistantErrorCode | null;
  grouped_results?: GroupedRecommendation[];
  task_failures?: TaskFailure[];
  /** Durable run identity. Poll GET /assistant/runs/{run_id} when
   *  run_status is "queued" — the turn is persisted and will finish. */
  run_id?: string;
  conversation_id?: string;
  run_status?: "queued" | "routing" | "generating" | "completed" | "failed" | "cancelled";
  correlation_id?: string;
}

export interface ConversationTurn {
  role: "user" | "assistant";
  content: string;
}

export interface ChatOptions {
  conversationId?: string;
  idempotencyKey?: string;
}

/** Request body for a chat turn. Optional fields are sent only when set. */
function chatPayload(
  deviceId: string,
  message: string,
  history?: ConversationTurn[],
  options: ChatOptions = {},
) {
  const { conversationId, idempotencyKey } = options;
  return {
    device_id: deviceId,
    message,
    ...(history?.length ? { conversation_history: history } : {}),
    ...(conversationId ? { conversation_id: conversationId } : {}),
    ...(idempotencyKey ? { idempotency_key: idempotencyKey } : {}),
  };
}

export async function assistantChat(
  deviceId: string,
  message: string,
  conversationHistory?: ConversationTurn[],
  options?: ChatOptions,
) {
  return request<AssistantReply>("/assistant/chat", {
    method: "POST",
    body: JSON.stringify(chatPayload(deviceId, message, conversationHistory, options)),
  });
}

export async function getRun(runId: string) {
  return request<AssistantReply & { run_status: string }>(
    `/assistant/runs/${runId}`,
  );
}

/**
 * Polls a queued run to a terminal state.
 *
 * The backend serialises runs per conversation, so a message sent while an
 * earlier one is still generating comes back as "queued" with a run id rather
 * than blocking a socket. This is the durable-polling half of that contract:
 * the message is never lost, and the UI always reaches a terminal state.
 */
export async function waitForRun(
  runId: string,
  { timeoutMs = 120_000, intervalMs = 1_500 } = {},
): Promise<AssistantReply> {
  const deadline = Date.now() + timeoutMs;
  for (;;) {
    const run = await getRun(runId);
    if (run.run_status !== "queued" && run.run_status !== "routing" &&
        run.run_status !== "generating") {
      return run;
    }
    if (Date.now() >= deadline) {
      return {
        ...run,
        response:
          "That message is taking unusually long. It is saved — reopen this " +
          "conversation shortly to see the answer.",
      };
    }
    await new Promise((resolve) => setTimeout(resolve, intervalMs));
  }
}

// ── Deployments ──────────────────────────────────────────────────────────────

export interface DeploymentStatus {
  deployment_id: string;
  status: "queued" | "downloading" | "downloaded" | "validating" | "complete" | "failed" | string;
  progress_percent: number;
  error_message: string | null;
}

export async function createDeployment(
  deviceId: string,
  model: { hfModelId?: string; modelUrl?: string; filename?: string },
  inferenceMode: "camera" | "chat" | "voice",
) {
  return request<{ deployment_id: string; status: string }>("/deployments", {
    method: "POST",
    body: JSON.stringify({
      device_id: deviceId,
      ...(model.hfModelId ? { hf_model_id: model.hfModelId } : {}),
      ...(model.modelUrl ? { model_url: model.modelUrl } : {}),
      ...(model.filename ? { model_filename: model.filename } : {}),
      config: { inference_mode: inferenceMode, confidence_threshold: 0.75 },
    }),
  });
}

export async function getDeployment(deploymentId: string) {
  return request<DeploymentStatus>(`/deployments/${deploymentId}`);
}

export interface CancelDeploymentResult {
  deployment_id: string;
  status: "cancelled";
  cancellation_source?: string;
  cancellation_request_id?: string;
  progress_at_cancellation?: number;
  idempotent_replay?: boolean;
}

/**
 * Cancels a deployment, carrying a correlation id so the cancellation can be
 * traced end to end: this click -> HTTP request -> deployments row ->
 * WebSocket command -> phone acknowledgement. The backend records
 * `cancellation_source = 'user_dashboard'` when this header is present, and
 * `'user_api'` when it is not — previously nothing distinguished the two, and
 * a cancelled row recorded no actor at all.
 */
export async function cancelDeployment(deploymentId: string) {
  const requestId =
    typeof crypto !== "undefined" && "randomUUID" in crypto
      ? `dash-${crypto.randomUUID()}`
      : `dash-${Date.now()}-${Math.random().toString(36).slice(2)}`;
  return request<CancelDeploymentResult>(
    `/deployments/${deploymentId}/cancel`,
    { method: "POST", headers: { "X-LokiAI-Request-Id": requestId } },
  );
}

/** Build identity of this dashboard bundle, injected at build time. */
export const DASHBOARD_BUILD = {
  commit: (import.meta.env?.VITE_BUILD_COMMIT as string) ?? "unknown",
  buildTimestamp: (import.meta.env?.VITE_BUILD_TIMESTAMP as string) ?? "unknown",
  frontendProtocolVersion: "lokiai_frontend_protocol_1",
} as const;

/**
 * Every component's version in one call, so a release audit is one request
 * rather than four manual comparisons. The incident review could not prove
 * which commit the live dashboard bundle came from because nothing in the
 * bundle carried a stamp; DASHBOARD_BUILD above closes that gap.
 */
export async function getVersionDiagnostics() {
  return request<{
    backend: Record<string, unknown>;
    dashboard: Record<string, unknown>;
    apk: Record<string, unknown>;
    consistent: boolean;
    mismatches: string[];
    unverifiable: string[];
  }>("/diagnostics/versions");
}

export interface DeploymentRecord {
  id: string;
  device_id: string | null;
  status: string;
  progress: number;
  error_message: string | null;
  deployed_at: string | null;
  completed_at: string | null;
  phone_model: string | null;
  model_name: string | null;
  model_format: string | null;
  task_type: string | null;
  // Cancellation attribution. Absent on rows written before the
  // 20260806_deployment_cancellation_audit migration.
  cancellation_source?:
    | "user_dashboard" | "user_api" | "device" | "superseded"
    | "backend_recovery" | "administrator" | "unknown_legacy" | null;
  cancelled_at?: string | null;
  cancellation_reason?: string | null;
  cancellation_request_id?: string | null;
  progress_at_cancellation?: number | null;
  superseded_by_deployment_id?: string | null;
}

export async function listDeployments() {
  return request<DeploymentRecord[]>("/deployments");
}

// Task type → inference mode, mirroring the backend's task classification.
export function inferenceModeForTask(task: string): "camera" | "chat" | "voice" {
  if (task.includes("text-generation")) return "chat";
  if (task.includes("speech") || task.includes("audio")) return "voice";
  return "camera";
}

// ── Model catalog (HuggingFace deploys + user uploads) ────────────────────────

export const UPLOAD_TASK_OPTIONS = [
  "object-detection",
  "image-classification",
  "text-generation",
  "automatic-speech-recognition",
  "audio-classification",
] as const;

export interface ModelRecord {
  id: string;
  name: string;
  hf_model_id: string | null;
  source: string;
  format: string;
  size_mb: number | null;
  task_type: string | null;
  download_url: string | null;
  sha256: string | null;
  created_at: string;
}

export async function getModels() {
  return request<ModelRecord[]>("/models");
}

export async function uploadModel(
  file: File,
  task: (typeof UPLOAD_TASK_OPTIONS)[number],
  onProgress?: (percent: number) => void,
): Promise<ModelRecord> {
  const token = getToken();
  if (!token) throw new ApiError(401, "Not signed in");

  const form = new FormData();
  form.append("file", file);
  form.append("task", task);

  return new Promise<ModelRecord>((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", `${backendUrl()}/models/upload`);
    xhr.setRequestHeader("Authorization", `Bearer ${token}`);
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable && onProgress) onProgress(Math.round((e.loaded / e.total) * 100));
    };
    xhr.onerror = () => reject(new ApiError(0, `Backend unreachable at ${backendUrl()}`));
    xhr.onload = () => {
      let body: unknown = null;
      try {
        body = xhr.responseText ? JSON.parse(xhr.responseText) : null;
      } catch {
        body = xhr.responseText;
      }
      if (xhr.status >= 200 && xhr.status < 300) {
        resolve(body as ModelRecord);
      } else {
        const detail =
          body && typeof body === "object" && "detail" in body
            ? String((body as { detail: unknown }).detail)
            : `HTTP ${xhr.status}`;
        reject(new ApiError(xhr.status, detail));
      }
    };
    xhr.send(form);
  });
}
