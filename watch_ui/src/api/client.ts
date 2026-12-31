/**
 * Typed HTTP + SSE client for the Swarm Taskboard backend (tools/swarm/watch.py).
 *
 * All calls are same-origin relative URLs and rely on the browser's cookie/
 * loopback context; mutations go through POST with JSON (the backend enforces
 * the Host/Origin guard). Secrets (initial prompts) travel only in the
 * X-Swarm-Prompt-Password header.
 */

import type {
  BootInfo,
  FileReadResponse,
  FileStat,
  FilesListResponse,
  ModelsCatalogResponse,
  ModelsConfigRequest,
  ModelsConfigResponse,
  ModelsSwitchResponse,
  PostResponse,
  PostAttachment,
  PromptResponse,
  StreamHandlers,
  StreamMeta,
  SwarmData,
  SwarmsResponse,
  WorkerEvent,
} from "../types";

export class ApiError extends Error {
  readonly status: number;
  readonly payload: unknown;

  constructor(status: number, message: string, payload?: unknown) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.payload = payload;
  }
}

export interface RequestOptions {
  signal?: AbortSignal;
}

function errorMessageFromPayload(payload: unknown, fallback: string): string {
  if (payload && typeof payload === "object") {
    const rec = payload as Record<string, unknown>;
    if (typeof rec.error === "string" && rec.error) return rec.error;
    if (typeof rec.message === "string" && rec.message) return rec.message;
  }
  if (typeof payload === "string" && payload.trim()) return payload.trim();
  return fallback;
}

async function readBody(res: Response): Promise<unknown> {
  let text = "";
  try {
    text = await res.text();
  } catch {
    return null;
  }
  if (!text) return null;
  try {
    return JSON.parse(text) as unknown;
  } catch {
    return text;
  }
}

async function requestJson<T>(
  path: string,
  init: RequestInit = {},
  opts: RequestOptions = {},
): Promise<T> {
  let res: Response;
  try {
    res = await fetch(path, {
      credentials: "same-origin",
      ...init,
      ...(opts.signal ? { signal: opts.signal } : {}),
    });
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") throw err;
    throw new ApiError(0, `network error: ${err instanceof Error ? err.message : String(err)}`);
  }
  const body = await readBody(res);
  if (!res.ok) {
    const message = errorMessageFromPayload(body, res.statusText || `HTTP ${res.status}`);
    throw new ApiError(res.status, message, body);
  }
  return body as T;
}

function jsonPostInit(body: unknown, opts: RequestOptions): RequestInit {
  return {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    ...(opts.signal ? { signal: opts.signal } : {}),
  };
}

export function queryString(params: Record<string, string | number | null | undefined>): string {
  const qs = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === null) continue;
    qs.set(key, String(value));
  }
  const text = qs.toString();
  return text ? `?${text}` : "";
}

/** Generic typed GET helper for path-based callers (e.g. files lane). */
export function apiGet<T>(path: string, opts: RequestOptions = {}): Promise<T> {
  return requestJson<T>(path, {}, opts);
}

/** Generic typed JSON POST helper (Content-Type: application/json). */
export function apiPost<T>(path: string, body: unknown, opts: RequestOptions = {}): Promise<T> {
  return requestJson<T>(path, jsonPostInit(body, opts), opts);
}

// ---- health / boot / swarm -------------------------------------------------

export interface HealthResponse {
  ok: boolean;
  home?: string;
  version?: string;
}

export function fetchHealth(opts: RequestOptions = {}): Promise<HealthResponse> {
  return requestJson<HealthResponse>("/api/health", {}, opts);
}

/**
 * /api/boot supplies the default worker, operator identity and UI version.
 * Older backends without this route fall back to safe UI defaults instead of
 * blocking the first paint.
 */
export async function fetchBoot(opts: RequestOptions = {}): Promise<BootInfo> {
  try {
    return await requestJson<BootInfo>("/api/boot", {}, opts);
  } catch (err) {
    if (err instanceof ApiError && err.status === 404) {
      return {
        defaultWorker: null,
        operator: { name: "operator", role: "operator" },
        version: "unknown",
      };
    }
    throw err;
  }
}

export function fetchSwarms(opts: RequestOptions = {}): Promise<SwarmsResponse> {
  return requestJson<SwarmsResponse>("/api/swarms", {}, opts);
}

export function fetchSwarm(id?: string | null, opts: RequestOptions = {}): Promise<SwarmData> {
  const qs = queryString({ id: id ?? undefined });
  return requestJson<SwarmData>(`/api/swarm${qs}`, {}, opts);
}

// ---- posting / prompts -----------------------------------------------------

export interface SendPostInput {
  swarm?: string | null;
  channel?: string;
  text: string;
  attachments?: Array<{ id: string; filename?: string }>;
}

/** POST /api/post. Accepts an object or a bare text string. */
export function sendPost(input: SendPostInput | string, opts: RequestOptions = {}): Promise<PostResponse> {
  const body: Record<string, unknown> =
    typeof input === "string" ? { text: input } : { text: input.text };
  if (typeof input !== "string") {
    if (input.swarm) body.swarm = input.swarm;
    if (input.channel) body.channel = input.channel;
    if (input.attachments && input.attachments.length > 0) body.attachments = input.attachments;
  }
  return requestJson<PostResponse>("/api/post", jsonPostInit(body, opts), opts);
}

/** Alias kept for callers that name the operation after the message. */
export const postMessage = sendPost;

// ---- image attachments -----------------------------------------------------

export const ATTACHMENT_MEDIA_TYPES = ["image/png", "image/jpeg", "image/webp", "image/gif"] as const;
export const ATTACHMENT_MAX_COUNT = 4;
export const ATTACHMENT_MAX_BYTES = 10 * 1024 * 1024;
export const ATTACHMENT_MAX_TOTAL_BYTES = 20 * 1024 * 1024;

export interface AttachmentCandidate {
  type: string;
  size: number;
}

/**
 * Pre-check one intake batch as a whole against the server caps. Returns a
 * user-facing error string or null when the batch may enter the rail.
 */
export function validateAttachmentBatch(
  files: readonly AttachmentCandidate[],
  existingCount = 0,
  existingBytes = 0,
): string | null {
  if (files.length === 0) return null;
  const allowed = ATTACHMENT_MEDIA_TYPES as readonly string[];
  if (files.some((file) => !allowed.includes(file.type))) {
    return "Only PNG, JPEG, WebP, or GIF images are allowed.";
  }
  if (existingCount + files.length > ATTACHMENT_MAX_COUNT) {
    return `Too many images (max ${ATTACHMENT_MAX_COUNT} per post).`;
  }
  if (files.some((file) => file.size > ATTACHMENT_MAX_BYTES)) {
    return "Image too large (max 10 MB).";
  }
  if (existingBytes + files.reduce((sum, file) => sum + file.size, 0) > ATTACHMENT_MAX_TOTAL_BYTES) {
    return "Images too large (max 20 MB total).";
  }
  return null;
}

/** Upload one image's raw bytes; returns the canonical stored attachment ref. */
export async function uploadAttachment(file: File, signal?: AbortSignal): Promise<PostAttachment> {
  let res: Response;
  try {
    res = await fetch("/api/attachments", {
      method: "POST",
      credentials: "same-origin",
      headers: {
        "Content-Type": file.type,
        "X-Attachment-Name": encodeURIComponent(file.name || "image"),
      },
      body: file,
      ...(signal ? { signal } : {}),
    });
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") throw err;
    throw new ApiError(0, `network error: ${err instanceof Error ? err.message : String(err)}`);
  }
  const body = await readBody(res);
  if (!res.ok) {
    const rec = body && typeof body === "object" ? (body as Record<string, unknown>) : null;
    const code = typeof rec?.code === "string" ? rec.code : "";
    const message =
      code === "attachment_too_large"
        ? "Image too large (max 10 MB)."
        : code === "unsupported_media_type" || code === "invalid_image" || code === "media_type_mismatch"
          ? "Only PNG, JPEG, WebP, or GIF images are allowed."
          : errorMessageFromPayload(body, res.statusText || `HTTP ${res.status}`);
    throw new ApiError(res.status, message, body);
  }
  const attachment =
    body && typeof body === "object" ? (body as { attachment?: PostAttachment }).attachment : undefined;
  if (!attachment || typeof attachment.id !== "string") {
    throw new ApiError(0, "invalid upload response", body);
  }
  return attachment;
}

export interface PromptParams {
  swarm: string;
  worker: string;
  password: string;
  signal?: AbortSignal;
}

/**
 * GET /api/prompt with the operator password in X-Swarm-Prompt-Password.
 * The password never enters the URL or logs; a wrong/missing password yields
 * ApiError(status=403).
 */
export function fetchPrompt(params: PromptParams): Promise<PromptResponse>;
export function fetchPrompt(
  swarm: string,
  worker: string,
  password: string,
  signal?: AbortSignal,
): Promise<PromptResponse>;
export function fetchPrompt(
  first: PromptParams | string,
  worker?: string,
  password?: string,
  signal?: AbortSignal,
): Promise<PromptResponse> {
  const params: PromptParams =
    typeof first === "string"
      ? { swarm: first, worker: worker ?? "", password: password ?? "", signal }
      : first;
  const qs = queryString({ swarm: params.swarm, worker: params.worker });
  const headers: Record<string, string> = {};
  if (params.password) headers["X-Swarm-Prompt-Password"] = params.password;
  return requestJson<PromptResponse>(
    `/api/prompt${qs}`,
    { headers },
    { signal: params.signal },
  );
}

// ---- files -----------------------------------------------------------------

export function fetchFiles(path?: string | null, opts: RequestOptions = {}): Promise<FilesListResponse> {
  const qs = queryString({ path: path ?? "" });
  return requestJson<FilesListResponse>(`/api/files${qs}`, {}, opts);
}

export function fetchFile(path: string, opts: RequestOptions = {}): Promise<FileReadResponse> {
  const qs = queryString({ path });
  return requestJson<FileReadResponse>(`/api/file${qs}`, {}, opts);
}

/**
 * Lightweight stat for auto-reload. A 404 (deleted/unavailable file) resolves
 * to `{exists: false, ...}` so the viewer can show a removed-file banner
 * without treating it as a transport error; 400/403 still throw ApiError.
 */
export async function fetchFileStat(path: string, opts: RequestOptions = {}): Promise<FileStat> {
  const qs = queryString({ path });
  let res: Response;
  try {
    res = await fetch(`/api/file/stat${qs}`, {
      credentials: "same-origin",
      ...(opts.signal ? { signal: opts.signal } : {}),
    });
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") throw err;
    throw new ApiError(0, `network error: ${err instanceof Error ? err.message : String(err)}`);
  }
  const body = await readBody(res);
  const record = body && typeof body === "object" && !Array.isArray(body)
    ? (body as Record<string, unknown>)
    : null;

  if (res.ok) {
    if (record && typeof record.exists === "boolean") {
      return {
        path: typeof record.path === "string" ? record.path : path,
        name: typeof record.name === "string" ? record.name : path.split(/[\\/]/).pop() ?? path,
        size: typeof record.size === "number" ? record.size : 0,
        mtime: typeof record.mtime === "string" ? record.mtime : "",
        mtimeMs: typeof record.mtimeMs === "number" ? record.mtimeMs : 0,
        exists: record.exists,
        ...(typeof record.error === "string" ? { error: record.error } : {}),
      };
    }
    // Very old backend/plain JSON body: treat as existing file metadata.
    return {
      path,
      name: path.split(/[\\/]/).pop() ?? path,
      size: record && typeof record.size === "number" ? record.size : 0,
      mtime: record && typeof record.mtime === "string" ? record.mtime : "",
      mtimeMs: record && typeof record.mtimeMs === "number" ? record.mtimeMs : 0,
      exists: true,
    };
  }

  if (res.status === 404) {
    const name = typeof record?.name === "string"
      ? record.name
      : path.split(/[\\/]/).pop() ?? path;
    return {
      path: typeof record?.path === "string" ? record.path : path,
      name,
      size: 0,
      mtime: "",
      mtimeMs: 0,
      exists: false,
      ...(record && typeof record.error === "string" ? { error: record.error } : {}),
    };
  }

  const message = errorMessageFromPayload(body, res.statusText || `HTTP ${res.status}`);
  throw new ApiError(res.status, message, body);
}

// ---- logs / diagnostics ----------------------------------------------------

export interface WorkerLogResponse {
  swarm: string;
  worker: string;
  events: WorkerEvent[];
}

export function fetchWorkerLog(
  swarm: string,
  worker: string,
  limit = 180,
  opts: RequestOptions = {},
): Promise<WorkerLogResponse> {
  const qs = queryString({ swarm, worker, limit });
  return requestJson<WorkerLogResponse>(`/api/worker-log${qs}`, {}, opts);
}

export interface RunnerLogResponse {
  swarm: string;
  worker: string;
  path: string;
  text: string;
}

export function fetchRunnerLog(
  swarm: string,
  worker: string,
  limit = 120,
  opts: RequestOptions = {},
): Promise<RunnerLogResponse> {
  const qs = queryString({ swarm, worker, limit });
  return requestJson<RunnerLogResponse>(`/api/runner-log${qs}`, {}, opts);
}

export type DiagnoseResponse = Record<string, unknown>;

export function fetchDiagnose(swarm?: string | null, opts: RequestOptions = {}): Promise<DiagnoseResponse> {
  const qs = queryString({ swarm: swarm ?? undefined });
  return requestJson<DiagnoseResponse>(`/api/diagnose${qs}`, {}, opts);
}

// ---- providers & models (watch board overlay) ------------------------------

export function fetchModelsCatalog(opts: RequestOptions = {}): Promise<ModelsCatalogResponse> {
  return requestJson<ModelsCatalogResponse>("/api/models", {}, opts);
}

export function saveModelsConfig(
  body: ModelsConfigRequest,
  opts: RequestOptions = {},
): Promise<ModelsConfigResponse> {
  return requestJson<ModelsConfigResponse>("/api/models/config", jsonPostInit(body, opts), opts);
}

export function switchWorkerModel(
  selector: string,
  model: string,
  opts: RequestOptions = {},
): Promise<ModelsSwitchResponse> {
  return requestJson<ModelsSwitchResponse>(
    "/api/models/switch",
    jsonPostInit({ selector, model }, opts),
    opts,
  );
}

// ---- SSE stream ------------------------------------------------------------

export interface StreamOptions {
  swarm?: string | null;
  worker?: string | null;
  limit?: number;
  /**
   * Request the initial snapshot frame (default true). Pass false for a
   * worker-only stream when the backend honors ?snapshot=0 (skips the full
   * board snapshot re-download while streaming worker log events).
   */
  snapshot?: boolean;
  handlers: StreamHandlers;
  signal?: AbortSignal;
  /** Injectable factory for tests / non-browser environments. */
  eventSourceFactory?: (url: string) => EventSource;
  /** Backoff cap for manual reconnect after a CLOSED EventSource (default 10s). */
  maxReconnectDelayMs?: number;
}

export function streamUrl(opts: {
  swarm?: string | null;
  worker?: string | null;
  limit?: number;
  snapshot?: boolean;
  /**
   * Request only worker_init/worker_events frames (no snapshot, no board
   * posts/meta, no board polling). Defaults to true for explicit
   * `snapshot: false` streams that name a worker; set false to keep board
   * deltas on a snapshot=0 stream (legacy single-stream reconnect).
   */
  eventsOnly?: boolean;
}): string {
  const eventsOnly = opts.eventsOnly ?? (opts.snapshot === false && Boolean(opts.worker));
  const qs = queryString({
    swarm: opts.swarm ?? undefined,
    worker: opts.worker ?? undefined,
    limit: opts.limit,
    ...(opts.snapshot === false ? { snapshot: 0 } : {}),
    ...(eventsOnly ? { events_only: 1 } : {}),
  });
  return `/api/stream${qs}`;
}

function parseEvent<T>(ev: Event): T | null {
  const data = (ev as MessageEvent).data;
  if (typeof data !== "string" || !data) return null;
  try {
    return JSON.parse(data) as T;
  } catch {
    return null;
  }
}

/**
 * EventSource wrapper with explicit lifecycle control.
 * - native EventSource auto-reconnect handles transient reconnects;
 * - if the EventSource reaches CLOSED, a bounded exponential retry re-opens it;
 * - `close()` permanently stops the stream (abort); `reconnect()` restarts it;
 * - `setTarget({swarm, worker})` re-opens against a new swarm/selected worker.
 */
export class WatchStream {
  private opts: StreamOptions;
  private es: EventSource | null = null;
  private closed = false;
  private retryTimer: ReturnType<typeof setTimeout> | null = null;
  private attempts = 0;
  private connected = false;
  /**
   * Per-connection epoch gate: posts/meta/worker events are only accepted
   * after the current EventSource's `snapshot` frame. This drops stragglers
   * from a prior connection/target while a switch/reconnect is in flight;
   * the fresh snapshot carries the full board, so no data is lost.
   */
  private hasSnapshot = false;
  /** True only when the stream was explicitly created snapshot-less (worker stream). */
  private readonly snapshotless: boolean;
  private abortListener: (() => void) | null = null;

  constructor(opts: StreamOptions) {
    this.opts = { ...opts };
    this.snapshotless = opts.snapshot === false;
    if (this.opts.signal) {
      if (this.opts.signal.aborted) {
        this.closed = true;
      } else {
        this.abortListener = () => this.close();
        this.opts.signal.addEventListener("abort", this.abortListener, { once: true });
      }
    }
    if (!this.closed) this.connectInternal();
  }

  get isConnected(): boolean {
    return this.connected;
  }

  get isClosed(): boolean {
    return this.closed;
  }

  private factory(): (url: string) => EventSource {
    if (this.opts.eventSourceFactory) return this.opts.eventSourceFactory;
    if (typeof EventSource === "undefined") {
      throw new Error("EventSource is not available in this environment");
    }
    return (url: string) => new EventSource(url);
  }

  private clearRetry(): void {
    if (this.retryTimer !== null) {
      clearTimeout(this.retryTimer);
      this.retryTimer = null;
    }
  }

  private detach(): void {
    if (!this.es) return;
    try {
      this.es.close();
    } catch {
      // ignore close errors
    }
    this.es = null;
    this.connected = false;
    this.hasSnapshot = false;
  }

  private connectInternal(): void {
    this.clearRetry();
    this.detach();
    if (this.closed) return;
    let es: EventSource;
    try {
      es = this.factory()(
        streamUrl({
          ...this.opts,
          // Only explicit snapshot-less streams (worker streams) opt into
          // events_only; a legacy full stream temporarily downgraded to
          // snapshot=0 for a worker change still needs posts/meta deltas.
          eventsOnly: this.snapshotless && Boolean(this.opts.worker),
        }),
      );
    } catch (err) {
      this.opts.handlers.onStatus?.(false, err instanceof Error ? err.message : String(err));
      this.closed = true;
      return;
    }
    this.es = es;
    // A worker-only stream (snapshot: false) intentionally has no snapshot
    // frame; its events (worker_init/worker_events) are accepted immediately.
    if (this.opts.snapshot === false) this.hasSnapshot = true;

    es.addEventListener("open", () => {
      if (this.es !== es) return;
      this.attempts = 0;
      this.connected = true;
      this.opts.handlers.onStatus?.(true);
    });

    es.addEventListener("snapshot", (ev) => {
      if (this.es !== es) return;
      const data = parseEvent<SwarmData>(ev);
      if (!data || typeof data !== "object") return;
      this.hasSnapshot = true;
      this.opts.handlers.onSnapshot(data);
    });

    es.addEventListener("posts", (ev) => {
      if (this.es !== es || !this.hasSnapshot) return;
      const data = parseEvent<{ headSeq: number; posts: NonNullable<SwarmData["posts"]> }>(ev);
      if (data && Array.isArray(data.posts)) this.opts.handlers.onPosts(data);
    });

    es.addEventListener("meta", (ev) => {
      if (this.es !== es || !this.hasSnapshot) return;
      const data = parseEvent<StreamMeta>(ev);
      if (data && typeof data === "object") this.opts.handlers.onMeta(data);
    });

    es.addEventListener("worker_init", (ev) => {
      if (this.es !== es || !this.hasSnapshot) return;
      const data = parseEvent<{ worker: string; events: WorkerEvent[] }>(ev);
      const target = this.opts.worker;
      if (data && Array.isArray(data.events) && target && data.worker === target) {
        this.opts.handlers.onWorkerInit({ worker: data.worker, events: data.events });
      }
    });

    es.addEventListener("worker_events", (ev) => {
      if (this.es !== es || !this.hasSnapshot) return;
      const data = parseEvent<{ worker: string; events: WorkerEvent[] }>(ev);
      const target = this.opts.worker;
      if (data && Array.isArray(data.events) && target && data.worker === target) {
        this.opts.handlers.onWorkerEvents({ worker: data.worker, events: data.events });
      }
    });

    es.addEventListener("error", () => {
      if (this.es !== es) return;
      this.connected = false;
      this.hasSnapshot = false;
      this.opts.handlers.onStatus?.(false, "disconnected");
      // CONNECTING (0): native EventSource is already retrying. CLOSED (2):
      // schedule our own bounded reconnect so a bad handshake recovers too.
      if (!this.closed && es.readyState === 2) this.scheduleReconnect();
    });
  }

  private scheduleReconnect(): void {
    if (this.closed || this.retryTimer !== null) return;
    const cap = this.opts.maxReconnectDelayMs ?? 10_000;
    const delay = Math.min(cap, 1000 * 2 ** Math.min(this.attempts, 4));
    this.attempts += 1;
    this.retryTimer = setTimeout(() => {
      this.retryTimer = null;
      if (!this.closed) this.connectInternal();
    }, delay);
  }

  /** Restart the EventSource immediately (abort any current connection). */
  reconnect(): void {
    this.closed = false;
    this.attempts = 0;
    this.connectInternal();
  }

  /**
   * Switch swarm/selected worker, re-opening the stream if target changed.
   *
   * Snapshot policy:
   * - explicit `snapshot` always wins;
   * - a stream created with `snapshot: false` (worker-only stream) stays
   *   snapshot-less across both worker and swarm changes, so it never
   *   duplicates the board stream's full snapshot;
   * - otherwise a swarm change requests the full snapshot (even if an
   *   earlier worker-only change temporarily downgraded this connection to
   *   `snapshot=0`);
   * - a worker-only change on a full-snapshot stream reconnects with
   *   `snapshot=0` so the server sends only worker_init/worker_events/meta/
   *   posts deltas, not the full ~1.4 MB board snapshot;
   * - limit-only change keeps the existing snapshot preference.
   */
  setTarget(target: {
    swarm?: string | null;
    worker?: string | null;
    limit?: number;
    snapshot?: boolean;
  }): void {
    const swarmChanged = target.swarm !== undefined && target.swarm !== this.opts.swarm;
    const workerChanged = target.worker !== undefined && target.worker !== this.opts.worker;
    const limitChanged = target.limit !== undefined && target.limit !== this.opts.limit;
    let nextSnapshot = this.opts.snapshot;
    if (target.snapshot !== undefined) nextSnapshot = target.snapshot;
    else if (this.snapshotless) nextSnapshot = false;
    else if (swarmChanged) nextSnapshot = true;
    else if (workerChanged) nextSnapshot = false;
    const snapshotChanged = nextSnapshot !== this.opts.snapshot;
    this.opts = {
      ...this.opts,
      ...(target.swarm !== undefined ? { swarm: target.swarm } : {}),
      ...(target.worker !== undefined ? { worker: target.worker } : {}),
      ...(target.limit !== undefined ? { limit: target.limit } : {}),
      snapshot: nextSnapshot,
    };
    if (swarmChanged || workerChanged || limitChanged || snapshotChanged || !this.es) {
      this.reconnect();
    }
  }

  /** Permanently close the stream and release the AbortSignal listener. */
  close(): void {
    this.closed = true;
    this.clearRetry();
    if (this.abortListener && this.opts.signal) {
      this.opts.signal.removeEventListener("abort", this.abortListener);
      this.abortListener = null;
    }
    this.detach();
  }
}

export interface StreamHandle {
  (): void;
  close(): void;
  reconnect(): void;
  setTarget(target: {
    swarm?: string | null;
    worker?: string | null;
    limit?: number;
    snapshot?: boolean;
  }): void;
  readonly stream: WatchStream;
}

/**
 * Create and start a stream, returning a callable disposer with `.close()`,
 * `.reconnect()`, `.setTarget()` and `.stream` attached. Works directly as a
 * React effect cleanup (`return subscribeStream(...)`).
 */
export function subscribeStream(opts: StreamOptions): StreamHandle {
  const stream = new WatchStream(opts);
  const handle = (() => stream.close()) as StreamHandle;
  handle.close = () => stream.close();
  handle.reconnect = () => stream.reconnect();
  handle.setTarget = (target) => stream.setTarget(target);
  Object.defineProperty(handle, "stream", { value: stream, enumerable: false });
  return handle;
}
