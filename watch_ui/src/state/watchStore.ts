/**
 * Global taskboard state + SSE reducer + derived selectors.
 *
 * Design (operator #1359 / watch UI v2 perf wave):
 * - One tiny reactive store (`store.ts`) with slice selectors so components
 *   re-render only when their selected slice changes.
 * - SSE events (`snapshot`, `posts`, `meta`, `worker_init`, `worker_events`)
 *   mutate an internal draft and schedule ONE coalesced flush per frame
 *   (rAF in the browser, ~32 ms fallback / injectable scheduler in tests).
 *   A burst of 50 posts events produces one store commit and one render pass.
 * - Post append is O(1): the backing `posts` array is appended in place and a
 *   new lightweight `PostList` wrapper (items + version + channel counts) is
 *   published per flush. Untouched slices keep their exact reference, so
 *   memoized components / `useStore` selectors do not re-render.
 * - Worker event streams are ring-capped per worker (`MAX_WORKER_EVENTS`) so
 *   long-running workers cannot grow memory or DOM without bound.
 *
 * Wiring:
 *   const handlers = watchStore.handlers; // matches StreamHandlers in types.ts
 *   subscribeStream({ swarm, worker, handlers }); // vera's api/client
 * UI actions (immediate flush): selectWorker/focusWorker/setRightTab/
 * setActiveChannel/setRightPaneOpen/setWorkersShowKilled.
 * React hooks live in `./useStore.ts` (`useStore`, `useWatchStore`).
 */

import type {
  ActivityInfo,
  BootInfo,
  ChannelInfo,
  OperatorInfo,
  Post,
  ResourceInfo,
  StreamHandlers,
  StreamMeta,
  SwarmData,
  SwarmsResponse,
  TimerInfo,
  WorkerEvent,
  WorkerInfo,
} from "../types";
import {
  createStore,
  type Listener,
  type ReadableStore,
  type Store,
  type Unsubscribe,
} from "./store";

export const MAX_WORKER_EVENTS = 300;
export const DEFAULT_BATCH_MS = 32;

export type ConnectionStatus =
  | "idle"
  | "connecting"
  | "connected"
  | "reconnecting"
  | "disconnected"
  | "error";

export type RightTab = "stream" | "files";

/**
 * Published post slice. `items` is a stable mutable array (appended in place);
 * `version` increments once per flush that added/changed posts, so React
 * selectors can key on `version` while memoized PostCards key on `post.seq`.
 */
export interface PostList {
  readonly items: Post[];
  readonly version: number;
  readonly counts: Readonly<Record<string, number>>;
}

/** Published per-worker event stream (ring-capped, newest last). */
export interface WorkerStream {
  readonly worker: string;
  readonly events: readonly WorkerEvent[];
  readonly version: number;
  readonly total: number;
}

export interface WatchUiState {
  readonly activeChannel: string;
  readonly rightTab: RightTab;
  readonly rightPaneOpen: boolean;
  readonly workersShowKilled: boolean;
}

export interface WatchState {
  /** Target generation; bumped by resetSwarm()/beginSwarmEpoch() to drop stale events. */
  readonly epoch: number;
  /** True after reset/epoch begin until the next snapshot is accepted. */
  readonly awaitingSnapshot: boolean;
  readonly connection: ConnectionStatus;
  readonly connectionReason: string | null;
  readonly boot: BootInfo | null;
  readonly swarms: SwarmsResponse | null;
  readonly swarmId: string;
  readonly title: string;
  readonly cwd: string | null;
  readonly updatedAt: string | null;
  readonly operator: OperatorInfo | null;
  readonly headSeq: number;
  readonly channels: ChannelInfo[];
  readonly resources: ResourceInfo[];
  readonly activity: ActivityInfo[];
  readonly timers: TimerInfo[];
  readonly workers: WorkerInfo[];
  readonly posts: PostList;
  readonly selectedWorker: string;
  readonly workerStreams: Readonly<Record<string, WorkerStream>>;
  readonly ui: WatchUiState;
}

export interface WatchStoreOptions {
  /** Per-worker event ring capacity (default 300). */
  maxWorkerEvents?: number;
  /** Fallback coalescing delay in ms when rAF is unavailable (default 32). */
  batchMs?: number;
  /** Inject a scheduler for deterministic tests; receives the flush callback. */
  scheduler?: (flush: () => void) => void;
  /** Set false to use setTimeout even when requestAnimationFrame exists. */
  useRaf?: boolean;
}

export interface WatchStore extends ReadableStore<WatchState> {
  /** Handlers bound to the current epoch (no epoch gate; awaitingSnapshot still applies). */
  readonly handlers: StreamHandlers;
  /** Handlers bound to an explicit epoch (strict) or auto-rebinding when omitted. */
  handlersFor: (epoch?: number) => StreamHandlers;
  /** Strict handlers bound to the current epoch at call time. */
  bindHandlers: (epoch?: number) => StreamHandlers;
  /**
   * Handlers for the split-stream worker-only SSE (`snapshot:false`): applies
   * only `worker_init`/`worker_events` bound to `epoch` (default: current);
   * ignores board frames and connection status so the board stream owns those.
   */
  workerHandlersFor: (epoch?: number) => StreamHandlers;
  getEpoch: () => number;
  /** Advance the target epoch and ignore non-snapshot events until the next snapshot. */
  beginSwarmEpoch: () => void;
  applyEvent: (type: string, payload: unknown, epoch?: number) => void;
  applySnapshot: (swarm: SwarmData, epoch?: number) => void;
  applyPosts: (payload: { headSeq?: number; posts: Post[] }, epoch?: number) => void;
  applyMeta: (meta: StreamMeta, epoch?: number) => void;
  applyWorkerInit: (payload: { worker: string; events: WorkerEvent[] }, epoch?: number) => void;
  applyWorkerEvents: (payload: { worker: string; events: WorkerEvent[] }, epoch?: number) => void;
  setStatus: (connected: boolean, reason?: string) => void;
  setConnection: (status: ConnectionStatus, reason?: string | null) => void;
  setBoot: (boot: BootInfo) => void;
  setSwarms: (swarms: SwarmsResponse) => void;
  selectWorker: (worker: string) => void;
  /** Select a worker and bring the Stream tab into view (WorkersPane click). */
  focusWorker: (worker: string) => void;
  setActiveChannel: (channel: string) => void;
  setRightTab: (tab: RightTab) => void;
  setRightPaneOpen: (open: boolean) => void;
  setWorkersShowKilled: (show: boolean) => void;
  resetSwarm: () => void;
  flushNow: () => void;
  dispose: () => void;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** Structural JSON equality used to keep unchanged meta slice references. */
function jsonEqual(a: unknown, b: unknown): boolean {
  if (a === b) return true;
  try {
    return JSON.stringify(a) === JSON.stringify(b);
  } catch {
    return false;
  }
}

function emptyUi(): WatchUiState {
  return {
    activeChannel: "*",
    rightTab: "stream",
    rightPaneOpen: true,
    workersShowKilled: false,
  };
}

function emptyState(): WatchState {
  return {
    epoch: 0,
    // A fresh store waits for its first snapshot before accepting incremental
    // events (stray posts/meta/worker frames are dropped until then);
    // resetSwarm()/beginSwarmEpoch() re-arm the gate for target switches.
    awaitingSnapshot: true,
    connection: "idle",
    connectionReason: null,
    boot: null,
    swarms: null,
    swarmId: "",
    title: "",
    cwd: null,
    updatedAt: null,
    operator: null,
    headSeq: 0,
    channels: [],
    resources: [],
    activity: [],
    timers: [],
    workers: [],
    posts: { items: [], version: 0, counts: {} },
    selectedWorker: "",
    workerStreams: {},
    ui: emptyUi(),
  };
}

interface WorkerDraft {
  /** Working array (copy-on-write); never published directly once shared. */
  events: WorkerEvent[];
  /** Last published array reference, so appends clone before mutating. */
  publishedEvents: readonly WorkerEvent[] | null;
  total: number;
  version: number;
  dirty: boolean;
}

interface Draft {
  epoch: number;
  awaitingSnapshot: boolean;
  /**
   * Epoch in which an explicit-epoch worker stream delivered events before the
   * board snapshot (split-stream design: worker-only SSE has snapshot=0). Such
   * drafts belong to the new target and survive that snapshot's swarm change.
   */
  preSnapshotWorkerEpoch: number | null;
  connection: ConnectionStatus;
  connectionReason: string | null;
  boot: BootInfo | null;
  swarms: SwarmsResponse | null;
  swarmId: string;
  title: string;
  cwd: string | null;
  updatedAt: string | null;
  operator: OperatorInfo | null;
  headSeq: number;
  channels: ChannelInfo[];
  resources: ResourceInfo[];
  activity: ActivityInfo[];
  timers: TimerInfo[];
  workers: WorkerInfo[];
  posts: Post[];
  /** Last published post array; appends copy-on-write when shared. */
  publishedItems: Post[] | null;
  postSeqs: Set<number>;
  counts: Record<string, number>;
  postVersion: number;
  postsDirty: boolean;
  selectedWorker: string;
  workerDrafts: Map<string, WorkerDraft>;
  workerStreamsDirty: boolean;
  workerStreamsRebuild: boolean;
  ui: WatchUiState;
}

function pickDefaultWorker(draft: Draft): string {
  if (draft.workers.length === 0) {
    return draft.boot?.defaultWorker ?? "";
  }
  const exists = (name: string): boolean =>
    name.length > 0 && draft.workers.some((w) => w.name === name);
  if (exists(draft.selectedWorker)) return draft.selectedWorker;
  const bootDefault = draft.boot?.defaultWorker ?? "";
  if (exists(bootDefault)) return bootDefault;
  const live = draft.workers.find((w) => w.state !== "killed");
  return (live ?? draft.workers[0])?.name ?? "";
}

function normalizePosts(raw: unknown): Post[] {
  if (!Array.isArray(raw)) return [];
  const out: Post[] = [];
  for (const item of raw) {
    if (!isRecord(item)) continue;
    const seq = item["seq"];
    if (typeof seq !== "number" || !Number.isFinite(seq)) continue;
    out.push(item as unknown as Post);
  }
  return out;
}

function normalizeEvents(raw: unknown): WorkerEvent[] {
  if (!Array.isArray(raw)) return [];
  const out: WorkerEvent[] = [];
  for (const item of raw) {
    if (isRecord(item)) out.push(item as WorkerEvent);
  }
  return out;
}

const DELTA_TYPES = new Set(["assistant_delta", "reasoning_delta"]);
const MAX_STREAM_TEXT = 200_000;

/** Remove live delta drafts matching a turn/step (all when omitted). */
function dropStreamDrafts(events: WorkerEvent[], turn?: number, step?: number): void {
  for (let i = events.length - 1; i >= 0; i -= 1) {
    const ev = events[i];
    if (!ev || !DELTA_TYPES.has(String(ev.type || ""))) continue;
    if (turn !== undefined && ev.turn !== turn) continue;
    if (step !== undefined && ev.step !== step) continue;
    events.splice(i, 1);
  }
}

/**
 * Append one event, coalescing live streaming chunks into one draft card per
 * (type, turn, step). Committed thinking/text blocks supersede the draft so
 * content is never duplicated and the event ring spends only one slot on it.
 */
function appendCoalesced(events: WorkerEvent[], event: WorkerEvent): void {
  const type = String(event.type || "");
  if (DELTA_TYPES.has(type)) {
    let idx = -1;
    for (let i = events.length - 1; i >= 0; i -= 1) {
      const prev = events[i];
      if (prev && prev.type === type && prev.turn === event.turn && prev.step === event.step) {
        idx = i;
        break;
      }
    }
    const prev = idx >= 0 ? events[idx] : undefined;
    let text = (typeof prev?.text === "string" ? prev.text : "") + (typeof event.text === "string" ? event.text : "");
    if (text.length > MAX_STREAM_TEXT) text = "…" + text.slice(-MAX_STREAM_TEXT);
    const next: WorkerEvent = { ...event, text };
    if (idx >= 0) events[idx] = next;
    else events.push(next);
    return;
  }
  if (type === "thinking" || type === "text" || type === "tool_call" || type === "tool_result") {
    dropStreamDrafts(events, event.turn, event.step);
    events.push(event);
    return;
  }
  if (type === "status") {
    if (event.phase === "turn_end") dropStreamDrafts(events);
    else if (event.phase === "step_end") dropStreamDrafts(events, event.turn, event.step);
    events.push(event);
    return;
  }
  if (type === "final" || type === "error") dropStreamDrafts(events);
  events.push(event);
}

function coalesceEvents(raw: readonly WorkerEvent[]): WorkerEvent[] {
  const out: WorkerEvent[] = [];
  for (const event of raw) appendCoalesced(out, event);
  return out;
}

/**
 * Create an isolated watch store (tests / multiple boards).
 */
export function createWatchStore(options: WatchStoreOptions = {}): WatchStore {
  const maxEvents = Math.max(1, Math.trunc(options.maxWorkerEvents ?? MAX_WORKER_EVENTS));
  const batchMs = Math.max(0, options.batchMs ?? DEFAULT_BATCH_MS);
  const base = createStore<WatchState>(emptyState());
  const initial = base.getState();

  const draft: Draft = {
    epoch: initial.epoch,
    awaitingSnapshot: initial.awaitingSnapshot,
    preSnapshotWorkerEpoch: null,
    connection: initial.connection,
    connectionReason: initial.connectionReason,
    boot: initial.boot,
    swarms: initial.swarms,
    swarmId: initial.swarmId,
    title: initial.title,
    cwd: initial.cwd,
    updatedAt: initial.updatedAt,
    operator: initial.operator,
    headSeq: initial.headSeq,
    channels: initial.channels,
    resources: initial.resources,
    activity: initial.activity,
    timers: initial.timers,
    workers: initial.workers,
    posts: initial.posts.items,
    publishedItems: initial.posts.items,
    postSeqs: new Set<number>(),
    counts: {},
    postVersion: initial.posts.version,
    postsDirty: false,
    selectedWorker: initial.selectedWorker,
    workerDrafts: new Map<string, WorkerDraft>(),
    workerStreamsDirty: false,
    workerStreamsRebuild: false,
    ui: initial.ui,
  };

  let anyDirty = false;
  let flushScheduled = false;
  let scheduleToken = 0;
  let cancelScheduled: (() => void) | null = null;

  const markDirty = (): void => {
    anyDirty = true;
  };

  const acceptEpoch = (epoch?: number): boolean =>
    epoch === undefined || epoch === draft.epoch;

  /** Copy-on-write: keep published post snapshots immutable while appends stay O(1). */
  const ensureWritablePosts = (): Post[] => {
    if (draft.posts === draft.publishedItems) {
      draft.posts = draft.posts.slice();
    }
    return draft.posts;
  };

  /** Copy-on-write for one worker's published event array. */
  const ensureWritableEvents = (entry: WorkerDraft): WorkerEvent[] => {
    if (entry.events === entry.publishedEvents) {
      entry.events = entry.events.slice();
    }
    return entry.events;
  };

  const flushNow = (): void => {
    scheduleToken += 1;
    flushScheduled = false;
    cancelScheduled = null;
    if (!anyDirty) return;
    anyDirty = false;

    const prev = base.getState();

    let posts = prev.posts;
    if (draft.postsDirty) {
      let items = draft.posts;
      if (items === draft.publishedItems) items = items.slice();
      draft.posts = items;
      draft.publishedItems = items;
      draft.postVersion += 1;
      posts = {
        items,
        version: draft.postVersion,
        counts: { ...draft.counts },
      };
      draft.postsDirty = false;
    }

    let workerStreams = prev.workerStreams;
    if (draft.workerStreamsDirty) {
      if (draft.workerStreamsRebuild) {
        const nextMap: Record<string, WorkerStream> = {};
        for (const [worker, entry] of draft.workerDrafts) {
          let events = entry.events;
          if (events.length > maxEvents) events = events.slice(-maxEvents);
          if (events === entry.publishedEvents) events = events.slice();
          entry.events = events;
          entry.publishedEvents = events;
          if (events.length === 0 && entry.total === 0) continue;
          if (entry.dirty) {
            entry.version += 1;
            entry.dirty = false;
          }
          nextMap[worker] = {
            worker,
            events,
            version: entry.version,
            total: entry.total,
          };
        }
        workerStreams = nextMap;
        draft.workerStreamsRebuild = false;
      } else {
        let changed: Record<string, WorkerStream> | null = null;
        for (const [worker, entry] of draft.workerDrafts) {
          if (!entry.dirty) continue;
          let events = entry.events;
          if (events.length > maxEvents) events = events.slice(-maxEvents);
          if (events === entry.publishedEvents) events = events.slice();
          entry.events = events;
          entry.publishedEvents = events;
          entry.version += 1;
          entry.dirty = false;
          if (changed === null) changed = {};
          changed[worker] = {
            worker,
            events,
            version: entry.version,
            total: entry.total,
          };
        }
        if (changed !== null) workerStreams = { ...prev.workerStreams, ...changed };
      }
      draft.workerStreamsDirty = false;
    }

    const next: WatchState = {
      epoch: draft.epoch,
      awaitingSnapshot: draft.awaitingSnapshot,
      connection: draft.connection,
      connectionReason: draft.connectionReason,
      boot: draft.boot,
      swarms: draft.swarms,
      swarmId: draft.swarmId,
      title: draft.title,
      cwd: draft.cwd,
      updatedAt: draft.updatedAt,
      operator: draft.operator,
      headSeq: draft.headSeq,
      channels: draft.channels,
      resources: draft.resources,
      activity: draft.activity,
      timers: draft.timers,
      workers: draft.workers,
      posts,
      selectedWorker: draft.selectedWorker,
      workerStreams,
      ui: draft.ui,
    };
    base.setState(next);
  };

  const scheduleFlush = (): void => {
    if (flushScheduled) return;
    flushScheduled = true;
    scheduleToken += 1;
    const token = scheduleToken;

    if (options.scheduler) {
      options.scheduler(() => {
        if (!flushScheduled || token !== scheduleToken) return;
        flushNow();
      });
      return;
    }
    const raf =
      typeof requestAnimationFrame === "function" ? requestAnimationFrame : null;
    if (options.useRaf !== false && raf !== null) {
      const id = raf(() => {
        cancelScheduled = null;
        if (!flushScheduled || token !== scheduleToken) return;
        flushNow();
      });
      cancelScheduled = () => {
        if (typeof cancelAnimationFrame === "function") cancelAnimationFrame(id);
      };
      return;
    }
    const timer = setTimeout(() => {
      cancelScheduled = null;
      if (!flushScheduled || token !== scheduleToken) return;
      flushNow();
    }, batchMs);
    cancelScheduled = () => clearTimeout(timer);
  };

  // ---- SSE reducer actions ------------------------------------------------

  const applySnapshot = (swarm: SwarmData, epoch?: number): void => {
    if (!acceptEpoch(epoch)) return;
    if (!isRecord(swarm)) return;
    draft.awaitingSnapshot = false;
    const nextId = typeof swarm.id === "string" ? swarm.id : draft.swarmId;
    const swarmChanged = nextId !== draft.swarmId;
    const keepPreSnapshotDrafts =
      draft.preSnapshotWorkerEpoch !== null &&
      draft.preSnapshotWorkerEpoch === draft.epoch;
    draft.preSnapshotWorkerEpoch = null;
    if (swarmChanged) {
      if (!keepPreSnapshotDrafts) draft.workerDrafts.clear();
      draft.workerStreamsDirty = true;
      draft.workerStreamsRebuild = true;
      draft.selectedWorker = "";
    }
    draft.swarmId = nextId;
    draft.title = typeof swarm.title === "string" && swarm.title ? swarm.title : nextId;
    draft.cwd = typeof swarm.cwd === "string" ? swarm.cwd : null;
    draft.updatedAt = typeof swarm.updatedAt === "string" ? swarm.updatedAt : null;
    draft.operator =
      (isRecord(swarm.operator) ? (swarm.operator as OperatorInfo) : null) ??
      draft.operator ??
      draft.boot?.operator ??
      null;

    const incoming = normalizePosts(swarm.posts);
    let incomingMax = 0;
    for (const post of incoming) {
      if (post.seq > incomingMax) incomingMax = post.seq;
    }
    const declaredHead =
      typeof swarm.headSeq === "number" && Number.isFinite(swarm.headSeq)
        ? swarm.headSeq
        : 0;
    const incomingHead = Math.max(declaredHead, incomingMax);

    const reconnectMerge = !swarmChanged && draft.posts.length > 0;
    if (reconnectMerge) {
      // Merge by seq: snapshot is authoritative for <= incomingHead; keep any
      // newer buffered posts (e.g. a posts frame that arrived before this
      // snapshot) so ordering inversion never loses posts.
      const bySeq = new Map<number, Post>();
      for (const post of incoming) bySeq.set(post.seq, post);
      for (const post of draft.posts) {
        if (post.seq > incomingHead && !bySeq.has(post.seq)) bySeq.set(post.seq, post);
      }
      const merged = [...bySeq.values()].sort((a, b) => a.seq - b.seq);
      draft.posts = merged;
      draft.postSeqs = new Set<number>(merged.map((p) => p.seq));
      draft.counts = {};
      for (const post of merged) {
        const channel = typeof post.channel === "string" ? post.channel : "";
        draft.counts[channel] = (draft.counts[channel] ?? 0) + 1;
      }
      draft.headSeq = Math.max(draft.headSeq, incomingHead);
    } else {
      draft.posts = incoming;
      draft.postSeqs = new Set<number>();
      draft.counts = {};
      for (const post of incoming) {
        draft.postSeqs.add(post.seq);
        const channel = typeof post.channel === "string" ? post.channel : "";
        draft.counts[channel] = (draft.counts[channel] ?? 0) + 1;
      }
      draft.headSeq = incomingHead;
    }
    draft.postsDirty = true;
    draft.channels = Array.isArray(swarm.channels) ? swarm.channels : [];
    if (
      draft.ui.activeChannel !== "*" &&
      draft.ui.activeChannel !== "" &&
      !draft.channels.some((channel) => channel && channel.name === draft.ui.activeChannel)
    ) {
      // Swarm switch: don't strand the board on a channel the new swarm lacks.
      draft.ui = { ...draft.ui, activeChannel: "*" };
    }
    draft.resources = Array.isArray(swarm.resources) ? swarm.resources : [];
    draft.activity = Array.isArray(swarm.activity) ? swarm.activity : [];
    draft.timers = Array.isArray(swarm.timers) ? swarm.timers : [];
    draft.workers = Array.isArray(swarm.workers) ? swarm.workers : [];
    draft.selectedWorker = pickDefaultWorker(draft);
    markDirty();
    scheduleFlush();
  };

  const applyPosts = (
    payload: { headSeq?: number; posts: Post[] },
    epoch?: number,
  ): void => {
    if (!acceptEpoch(epoch) || draft.awaitingSnapshot) return;
    if (!isRecord(payload)) return;
    const incoming = normalizePosts(payload.posts);
    let added = 0;
    let maxSeq = draft.headSeq;
    for (const post of incoming) {
      if (draft.postSeqs.has(post.seq)) continue;
      const working = ensureWritablePosts();
      working.push(post);
      draft.postSeqs.add(post.seq);
      const channel = typeof post.channel === "string" ? post.channel : "";
      draft.counts[channel] = (draft.counts[channel] ?? 0) + 1;
      if (post.seq > maxSeq) maxSeq = post.seq;
      added += 1;
    }
    const payloadHead =
      typeof payload.headSeq === "number" && Number.isFinite(payload.headSeq)
        ? payload.headSeq
        : 0;
    if (payloadHead > maxSeq) maxSeq = payloadHead;
    const headChanged = maxSeq !== draft.headSeq;
    if (headChanged) draft.headSeq = maxSeq;
    if (added > 0) draft.postsDirty = true;
    if (added > 0 || headChanged) {
      markDirty();
      scheduleFlush();
    }
  };

  const applyMeta = (meta: StreamMeta, epoch?: number): void => {
    if (!acceptEpoch(epoch) || draft.awaitingSnapshot) return;
    if (!isRecord(meta)) return;
    let changed = false;
    if (typeof meta.title === "string" && meta.title && meta.title !== draft.title) {
      draft.title = meta.title;
      changed = true;
    }
    if (
      typeof meta.headSeq === "number" &&
      Number.isFinite(meta.headSeq) &&
      meta.headSeq > draft.headSeq
    ) {
      draft.headSeq = meta.headSeq;
      changed = true;
    }
    // Per-field structural reuse: meta frames repeat unchanged slices (e.g. an
    // activity-only tick carries identical workers/channels/resources/timers).
    // Keeping the old references prevents cascading App -> Taskboard re-renders.
    if (Array.isArray(meta.workers) && !jsonEqual(meta.workers, draft.workers)) {
      draft.workers = meta.workers;
      changed = true;
    }
    if (Array.isArray(meta.channels) && !jsonEqual(meta.channels, draft.channels)) {
      draft.channels = meta.channels;
      changed = true;
    }
    if (Array.isArray(meta.resources) && !jsonEqual(meta.resources, draft.resources)) {
      draft.resources = meta.resources;
      changed = true;
    }
    if (Array.isArray(meta.activity) && !jsonEqual(meta.activity, draft.activity)) {
      draft.activity = meta.activity;
      changed = true;
    }
    if (Array.isArray(meta.timers) && !jsonEqual(meta.timers, draft.timers)) {
      draft.timers = meta.timers;
      changed = true;
    }
    const nextSelected = pickDefaultWorker(draft);
    if (nextSelected !== draft.selectedWorker) {
      draft.selectedWorker = nextSelected;
      changed = true;
    }
    if (!changed) return;
    markDirty();
    scheduleFlush();
  };

  const allowWorkerEvent = (epoch?: number): boolean => {
    if (!acceptEpoch(epoch)) return false;
    // Unbound handlers stay gated until the first snapshot; an explicit-epoch
    // handler belongs to the current target, so a worker-only stream
    // (snapshot=0) may deliver worker_init/worker_events before the board
    // snapshot arrives.
    if (draft.awaitingSnapshot && epoch === undefined) return false;
    if (draft.awaitingSnapshot) draft.preSnapshotWorkerEpoch = draft.epoch;
    return true;
  };

  const applyWorkerInit = (
    payload: { worker: string; events: WorkerEvent[] },
    epoch?: number,
  ): void => {
    if (!allowWorkerEvent(epoch)) return;
    if (!isRecord(payload)) return;
    const worker = typeof payload.worker === "string" ? payload.worker : "";
    if (!worker) return;
    const all = normalizeEvents(payload.events);
    const existing = draft.workerDrafts.get(worker);
    const merged = coalesceEvents(all);
    const capped = merged.length > maxEvents ? merged.slice(-maxEvents) : merged;
    if (existing) {
      // worker_init is authoritative for the stream tail and total; an
      // identical reconnect is a no-op (no version bump, no flush).
      if (jsonEqual(capped, existing.events) && existing.total === all.length) return;
      existing.events = capped;
      existing.total = all.length;
      existing.dirty = true;
      draft.workerStreamsDirty = true;
      markDirty();
      scheduleFlush();
      return;
    }
    draft.workerDrafts.set(worker, {
      events: capped,
      publishedEvents: null,
      total: all.length,
      version: 0,
      dirty: true,
    });
    draft.workerStreamsDirty = true;
    markDirty();
    scheduleFlush();
  };

  const applyWorkerEvents = (
    payload: { worker: string; events: WorkerEvent[] },
    epoch?: number,
  ): void => {
    if (!allowWorkerEvent(epoch)) return;
    if (!isRecord(payload)) return;
    const worker = typeof payload.worker === "string" ? payload.worker : "";
    if (!worker) return;
    const incoming = normalizeEvents(payload.events);
    if (incoming.length === 0) return;
    let entry = draft.workerDrafts.get(worker);
    if (!entry) {
      entry = {
        events: [],
        publishedEvents: null,
        total: 0,
        version: 0,
        dirty: false,
      };
      draft.workerDrafts.set(worker, entry);
    }
    const working = ensureWritableEvents(entry);
    for (const event of incoming) appendCoalesced(working, event);
    entry.events = working;
    entry.total += incoming.length;
    // Keep memory bounded even before the next flush trims to maxEvents.
    if (entry.events.length > maxEvents + 128) {
      entry.events = entry.events.slice(-maxEvents);
    }
    entry.dirty = true;
    draft.workerStreamsDirty = true;
    markDirty();
    scheduleFlush();
  };

  const setConnection = (
    status: ConnectionStatus,
    reason: string | null = null,
  ): void => {
    draft.connection = status;
    draft.connectionReason = reason;
    markDirty();
    flushNow();
  };

  const setStatus = (connected: boolean, reason?: string): void => {
    setConnection(connected ? "connected" : "disconnected", connected ? null : reason ?? null);
  };

  const setBoot = (boot: BootInfo): void => {
    draft.boot = boot;
    if (draft.workers.length === 0 && !draft.selectedWorker) {
      draft.selectedWorker =
        typeof boot.defaultWorker === "string" ? boot.defaultWorker : "";
    } else {
      draft.selectedWorker = pickDefaultWorker(draft);
    }
    if (!draft.operator && isRecord(boot.operator)) draft.operator = boot.operator;
    markDirty();
    flushNow();
  };

  const setSwarms = (swarms: SwarmsResponse): void => {
    draft.swarms = swarms;
    markDirty();
    flushNow();
  };

  const selectWorker = (worker: string): void => {
    const next = typeof worker === "string" ? worker : "";
    if (draft.selectedWorker === next) return;
    draft.selectedWorker = next;
    markDirty();
    flushNow();
  };

  const focusWorker = (worker: string): void => {
    const next = typeof worker === "string" ? worker : "";
    const changed =
      draft.selectedWorker !== next ||
      draft.ui.rightTab !== "stream" ||
      !draft.ui.rightPaneOpen;
    if (!changed) return;
    draft.selectedWorker = next;
    draft.ui = { ...draft.ui, rightTab: "stream", rightPaneOpen: true };
    markDirty();
    flushNow();
  };

  const setActiveChannel = (channel: string): void => {
    const next = typeof channel === "string" && channel ? channel : "*";
    if (draft.ui.activeChannel === next) return;
    draft.ui = { ...draft.ui, activeChannel: next };
    markDirty();
    flushNow();
  };

  const setRightTab = (tab: RightTab): void => {
    const next: RightTab = tab === "files" ? "files" : "stream";
    if (draft.ui.rightTab === next) return;
    draft.ui = { ...draft.ui, rightTab: next };
    markDirty();
    flushNow();
  };

  const setRightPaneOpen = (open: boolean): void => {
    if (draft.ui.rightPaneOpen === open) return;
    draft.ui = { ...draft.ui, rightPaneOpen: open };
    markDirty();
    flushNow();
  };

  const setWorkersShowKilled = (show: boolean): void => {
    if (draft.ui.workersShowKilled === show) return;
    draft.ui = { ...draft.ui, workersShowKilled: show };
    markDirty();
    flushNow();
  };

  const beginSwarmEpoch = (): void => {
    draft.epoch += 1;
    draft.awaitingSnapshot = true;
    draft.preSnapshotWorkerEpoch = null;
    markDirty();
    flushNow();
  };

  const resetSwarm = (): void => {
    draft.epoch += 1;
    draft.awaitingSnapshot = true;
    draft.preSnapshotWorkerEpoch = null;
    draft.swarmId = "";
    draft.title = "";
    draft.cwd = null;
    draft.updatedAt = null;
    draft.headSeq = 0;
    draft.channels = [];
    draft.resources = [];
    draft.activity = [];
    draft.timers = [];
    draft.workers = [];
    draft.posts = [];
    draft.postSeqs = new Set<number>();
    draft.counts = {};
    draft.postsDirty = true;
    draft.selectedWorker = "";
    if (draft.ui.activeChannel !== "*") {
      draft.ui = { ...draft.ui, activeChannel: "*" };
    }
    draft.workerDrafts.clear();
    draft.workerStreamsDirty = true;
    draft.workerStreamsRebuild = true;
    markDirty();
    flushNow();
  };

  const applyEvent = (type: string, payload: unknown, epoch?: number): void => {
    if (!acceptEpoch(epoch)) return;
    switch (type) {
      case "snapshot":
        applySnapshot(payload as SwarmData, epoch);
        break;
      case "posts":
        applyPosts(payload as { headSeq?: number; posts: Post[] }, epoch);
        break;
      case "meta":
        applyMeta(payload as StreamMeta, epoch);
        break;
      case "worker_init":
        applyWorkerInit(payload as { worker: string; events: WorkerEvent[] }, epoch);
        break;
      case "worker_events":
        applyWorkerEvents(payload as { worker: string; events: WorkerEvent[] }, epoch);
        break;
      case "open":
        setStatus(true);
        break;
      case "error":
        setStatus(false, typeof payload === "string" ? payload : undefined);
        break;
      default:
        break;
    }
  };

  /**
   * Connection-scoped handlers used by the default `handlers` /
   * `watchStreamHandlers` export. Each connection open (`onStatus(true)`)
   * rebinds the captured epoch to the store's current epoch; after
   * resetSwarm()/beginSwarmEpoch() the previous binding goes stale, so any
   * straggler event from the old target is dropped until a new connection
   * opens. This keeps App's existing `handlers: watchStreamHandlers` wiring
   * epoch-safe without recreating the handlers object.
   */
  let autoBoundEpoch = draft.epoch;
  const autoHandlers: StreamHandlers = {
    onSnapshot: (swarm) => {
      if (autoBoundEpoch !== draft.epoch) return;
      applySnapshot(swarm, autoBoundEpoch);
    },
    onPosts: (payload) => {
      if (autoBoundEpoch !== draft.epoch) return;
      applyPosts(payload, autoBoundEpoch);
    },
    onMeta: (meta) => {
      if (autoBoundEpoch !== draft.epoch) return;
      applyMeta(meta, autoBoundEpoch);
    },
    onWorkerInit: (payload) => {
      if (autoBoundEpoch !== draft.epoch) return;
      applyWorkerInit(payload, autoBoundEpoch);
    },
    onWorkerEvents: (payload) => {
      if (autoBoundEpoch !== draft.epoch) return;
      applyWorkerEvents(payload, autoBoundEpoch);
    },
    onStatus: (connected, reason) => {
      if (connected) {
        autoBoundEpoch = draft.epoch;
      } else if (autoBoundEpoch !== draft.epoch) {
        return;
      }
      setStatus(connected, reason);
    },
  };

  const handlersFor = (epoch?: number): StreamHandlers => {
    if (epoch === undefined) return autoHandlers;
    const strict = (): boolean => epoch === draft.epoch;
    return {
      onSnapshot: (swarm) => {
        if (!strict()) return;
        applySnapshot(swarm, epoch);
      },
      onPosts: (payload) => {
        if (!strict()) return;
        applyPosts(payload, epoch);
      },
      onMeta: (meta) => {
        if (!strict()) return;
        applyMeta(meta, epoch);
      },
      onWorkerInit: (payload) => {
        if (!strict()) return;
        applyWorkerInit(payload, epoch);
      },
      onWorkerEvents: (payload) => {
        if (!strict()) return;
        applyWorkerEvents(payload, epoch);
      },
      onStatus: (connected, reason) => {
        if (!strict()) return;
        setStatus(connected, reason);
      },
    };
  };

  const bindHandlers = (epoch?: number): StreamHandlers =>
    handlersFor(epoch ?? draft.epoch);

  const workerHandlersFor = (epoch?: number): StreamHandlers => {
    const bound = epoch ?? draft.epoch;
    const strict = (): boolean => bound === draft.epoch;
    const onWorkerInit: StreamHandlers["onWorkerInit"] = (payload) => {
      if (!strict()) return;
      applyWorkerInit(payload, bound);
    };
    const onWorkerEvents: StreamHandlers["onWorkerEvents"] = (payload) => {
      if (!strict()) return;
      applyWorkerEvents(payload, bound);
    };
    return {
      // Board frames/status belong to the board stream; ignore them here so
      // the worker-only stream cannot duplicate or mask board state.
      onSnapshot: () => {},
      onPosts: () => {},
      onMeta: () => {},
      onWorkerInit,
      onWorkerEvents,
      onStatus: () => {},
    };
  };

  const handlers: StreamHandlers = autoHandlers;

  const dispose = (): void => {
    scheduleToken += 1;
    flushScheduled = false;
    if (cancelScheduled) cancelScheduled();
    cancelScheduled = null;
  };

  return {
    getState: base.getState,
    subscribe: (listener: Listener): Unsubscribe => base.subscribe(listener),
    handlers,
    handlersFor,
    bindHandlers,
    workerHandlersFor,
    getEpoch: (): number => draft.epoch,
    beginSwarmEpoch,
    applyEvent,
    applySnapshot,
    applyPosts,
    applyMeta,
    applyWorkerInit,
    applyWorkerEvents,
    setStatus,
    setConnection,
    setBoot,
    setSwarms,
    selectWorker,
    focusWorker,
    setActiveChannel,
    setRightTab,
    setRightPaneOpen,
    setWorkersShowKilled,
    resetSwarm,
    flushNow,
    dispose,
  };
}

// ---------------------------------------------------------------------------
// Selectors (stable slice references; memoized derived arrays)
// ---------------------------------------------------------------------------

export const selectPosts = (state: WatchState): PostList => state.posts;
export const selectPostItems = (state: WatchState): Post[] => state.posts.items;
export const selectHeadSeq = (state: WatchState): number => state.headSeq;
export const selectChannelCounts = (state: WatchState): Readonly<Record<string, number>> =>
  state.posts.counts;
export const selectChannels = (state: WatchState): ChannelInfo[] => state.channels;
export const selectWorkers = (state: WatchState): WorkerInfo[] => state.workers;
export const selectResources = (state: WatchState): ResourceInfo[] => state.resources;
export const selectActivity = (state: WatchState): ActivityInfo[] => state.activity;
export const selectTimers = (state: WatchState): TimerInfo[] => state.timers;
export const selectTitle = (state: WatchState): string => state.title;
export const selectSwarmId = (state: WatchState): string => state.swarmId;
export const selectCwd = (state: WatchState): string | null => state.cwd;
export const selectUpdatedAt = (state: WatchState): string | null => state.updatedAt;
export const selectOperator = (state: WatchState): OperatorInfo | null =>
  state.operator ?? state.boot?.operator ?? null;
export const selectBoot = (state: WatchState): BootInfo | null => state.boot;
export const selectSwarms = (state: WatchState): SwarmsResponse | null => state.swarms;
export const selectEpoch = (state: WatchState): number => state.epoch;
export const selectAwaitingSnapshot = (state: WatchState): boolean =>
  state.awaitingSnapshot;
export const selectConnection = (state: WatchState): ConnectionStatus => state.connection;
export const selectConnectionReason = (state: WatchState): string | null =>
  state.connectionReason;
export const selectSelectedWorker = (state: WatchState): string => state.selectedWorker;
export const selectUi = (state: WatchState): WatchUiState => state.ui;
export const selectActiveChannel = (state: WatchState): string => state.ui.activeChannel;
export const selectRightTab = (state: WatchState): RightTab => state.ui.rightTab;
export const selectRightPaneOpen = (state: WatchState): boolean => state.ui.rightPaneOpen;
export const selectWorkersShowKilled = (state: WatchState): boolean =>
  state.ui.workersShowKilled;
export const selectWorkerStreams = (
  state: WatchState,
): Readonly<Record<string, WorkerStream>> => state.workerStreams;

/** One worker's published stream, or undefined when nothing has arrived yet. */
export function selectWorkerStream(
  state: WatchState,
  worker: string,
): WorkerStream | undefined {
  return state.workerStreams[worker];
}

const EMPTY_EVENTS: readonly WorkerEvent[] = [];

/** Events of one worker, always a stable reference. */
export function selectWorkerEvents(
  state: WatchState,
  worker: string,
): readonly WorkerEvent[] {
  return state.workerStreams[worker]?.events ?? EMPTY_EVENTS;
}

/** Events for the currently selected worker (stable reference). */
export function selectStreamEvents(state: WatchState): readonly WorkerEvent[] {
  return state.workerStreams[state.selectedWorker]?.events ?? EMPTY_EVENTS;
}

// Live / killed workers: memoized per workers-array identity via WeakMap, so
// multiple store instances never thrash each other's caches.
const workerSplitCache = new WeakMap<
  WorkerInfo[],
  { live: WorkerInfo[]; killed: WorkerInfo[] }
>();

function workerSplit(workers: WorkerInfo[]): { live: WorkerInfo[]; killed: WorkerInfo[] } {
  let entry = workerSplitCache.get(workers);
  if (!entry) {
    entry = {
      live: workers.filter((w) => w.state !== "killed"),
      killed: workers.filter((w) => w.state === "killed"),
    };
    workerSplitCache.set(workers, entry);
  }
  return entry;
}

export function selectLiveWorkers(state: WatchState): WorkerInfo[] {
  return workerSplit(state.workers).live;
}

export function selectKilledWorkers(state: WatchState): WorkerInfo[] {
  return workerSplit(state.workers).killed;
}

// Selected worker info: per workers-array WeakMap + per-name Map.
const selectedInfoCache = new WeakMap<WorkerInfo[], Map<string, WorkerInfo | null>>();

export function selectSelectedWorkerInfo(state: WatchState): WorkerInfo | null {
  let byName = selectedInfoCache.get(state.workers);
  if (!byName) {
    byName = new Map<string, WorkerInfo | null>();
    selectedInfoCache.set(state.workers, byName);
  }
  const name = state.selectedWorker;
  if (byName.has(name)) return byName.get(name) ?? null;
  const found = state.workers.find((w) => w.name === name) ?? null;
  byName.set(name, found);
  return found;
}

// Visible posts for the active channel: WeakMap keyed by PostList wrapper so
// distinct store instances / old snapshots keep independent memo slots.
const visiblePostsCache = new WeakMap<PostList, Map<string, Post[]>>();

export function selectVisiblePosts(state: WatchState): Post[] {
  const channel = state.ui.activeChannel;
  const posts = state.posts;
  if (channel === "*" || channel === "") return posts.items;
  let byChannel = visiblePostsCache.get(posts);
  if (!byChannel) {
    byChannel = new Map<string, Post[]>();
    visiblePostsCache.set(posts, byChannel);
  }
  let filtered = byChannel.get(channel);
  if (!filtered) {
    filtered = posts.items.filter((post) => post.channel === channel);
    byChannel.set(channel, filtered);
  }
  return filtered;
}

// ---------------------------------------------------------------------------
// Default singleton + bound action helpers
// ---------------------------------------------------------------------------

export const watchStore: WatchStore = createWatchStore();

export const watchActions = {
  applyEvent: (type: string, payload: unknown, epoch?: number): void =>
    watchStore.applyEvent(type, payload, epoch),
  beginSwarmEpoch: (): void => watchStore.beginSwarmEpoch(),
  handlersFor: (epoch?: number): StreamHandlers => watchStore.handlersFor(epoch),
  bindHandlers: (epoch?: number): StreamHandlers => watchStore.bindHandlers(epoch),
  workerHandlersFor: (epoch?: number): StreamHandlers =>
    watchStore.workerHandlersFor(epoch),
  setStatus: (connected: boolean, reason?: string): void =>
    watchStore.setStatus(connected, reason),
  setConnection: (status: ConnectionStatus, reason?: string | null): void =>
    watchStore.setConnection(status, reason),
  setBoot: (boot: BootInfo): void => watchStore.setBoot(boot),
  setSwarms: (swarms: SwarmsResponse): void => watchStore.setSwarms(swarms),
  selectWorker: (worker: string): void => watchStore.selectWorker(worker),
  focusWorker: (worker: string): void => watchStore.focusWorker(worker),
  setActiveChannel: (channel: string): void => watchStore.setActiveChannel(channel),
  setRightTab: (tab: RightTab): void => watchStore.setRightTab(tab),
  setRightPaneOpen: (open: boolean): void => watchStore.setRightPaneOpen(open),
  setWorkersShowKilled: (show: boolean): void => watchStore.setWorkersShowKilled(show),
  resetSwarm: (): void => watchStore.resetSwarm(),
  flushNow: (): void => watchStore.flushNow(),
};

/** `StreamHandlers` bound to the global store (pass to vera's stream client). */
export const watchStreamHandlers: StreamHandlers = watchStore.handlers;
