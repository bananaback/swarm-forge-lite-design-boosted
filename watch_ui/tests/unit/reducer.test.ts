import { describe, expect, it } from "vitest";
import type { Post, WorkerEvent } from "../../src/types";
import {
  MAX_WORKER_EVENTS,
  createWatchStore,
  selectAwaitingSnapshot,
  selectChannelCounts,
  selectConnection,
  selectConnectionReason,
  selectEpoch,
  selectHeadSeq,
  selectKilledWorkers,
  selectLiveWorkers,
  selectOperator,
  selectPostItems,
  selectPosts,
  selectSelectedWorker,
  selectSelectedWorkerInfo,
  selectStreamEvents,
  selectVisiblePosts,
  selectWorkerEvents,
  selectWorkerStream,
  type WatchStore,
  type WatchStoreOptions,
} from "../../src/state/watchStore";
import {
  makeChannel,
  makeMeta,
  makePost,
  makeResource,
  makeSwarm,
  makeWorker,
} from "./helpers";

interface ManualStore {
  store: WatchStore;
  pending: () => number;
  flush: () => void;
  runScheduled: () => void;
}

/** Deterministic store: scheduler callbacks are queued until explicitly run. */
function manualStore(options: WatchStoreOptions = {}): ManualStore {
  const scheduled: Array<() => void> = [];
  const store = createWatchStore({
    ...options,
    scheduler: (flush) => {
      scheduled.push(flush);
    },
  });
  return {
    store,
    pending: () => scheduled.length,
    flush: () => {
      const callbacks = scheduled.splice(0, scheduled.length);
      for (const cb of callbacks) cb();
    },
    runScheduled: () => {
      const cb = scheduled.pop();
      cb?.();
    },
  };
}

/** Apply an initial snapshot and flush (clears awaitingSnapshot). */
function seed(store: WatchStore, flush: () => void, swarm = makeSwarm(0)): void {
  store.applySnapshot(swarm);
  flush();
}

function ev(i: number, worker = "knox"): WorkerEvent {
  return { type: "text", ts: new Date(1_700_000_000_000 + i).toISOString(), text: `e${i}`, worker };
}

describe("reducer: initial state + applyEvent dispatch", () => {
  it("starts with coherent empty state, awaitingSnapshot=true and ui defaults", () => {
    const { store } = manualStore();
    const s = store.getState();
    expect(s.connection).toBe("idle");
    expect(s.connectionReason).toBeNull();
    expect(s.boot).toBeNull();
    expect(s.swarms).toBeNull();
    expect(s.swarmId).toBe("");
    expect(s.posts).toEqual({ items: [], version: 0, counts: {} });
    expect(s.workerStreams).toEqual({});
    expect(s.selectedWorker).toBe("");
    expect(s.operator).toBeNull();
    expect(s.epoch).toBe(0);
    // Pre-snapshot events are dropped until the first snapshot arrives.
    expect(s.awaitingSnapshot).toBe(true);
    expect(selectEpoch(s)).toBe(0);
    expect(selectAwaitingSnapshot(s)).toBe(true);
    expect(s.ui).toEqual({
      activeChannel: "*",
      rightTab: "stream",
      rightPaneOpen: true,
      workersShowKilled: false,
    });
  });

  it("dispatches every SSE event name and status events through applyEvent", () => {
    const { store, flush } = manualStore();
    const swarm = makeSwarm(3);
    store.applyEvent("snapshot", swarm);
    flush();
    expect(store.getState().swarmId).toBe("sw-test");
    expect(store.getState().posts.items).toHaveLength(3);
    expect(selectAwaitingSnapshot(store.getState())).toBe(false);

    store.applyEvent("posts", { headSeq: 4, posts: [makePost(4)] });
    flush();
    expect(store.getState().posts.items).toHaveLength(4);

    store.applyEvent("meta", { ...makeMeta(swarm), title: "Renamed", headSeq: 10 });
    flush();
    expect(store.getState().title).toBe("Renamed");
    expect(store.getState().headSeq).toBe(10);

    store.applyEvent("worker_init", { worker: "knox", events: [ev(1)] });
    store.applyEvent("worker_events", { worker: "knox", events: [ev(2), ev(3)] });
    flush();
    expect(selectWorkerEvents(store.getState(), "knox")).toHaveLength(3);

    store.applyEvent("open", null);
    expect(selectConnection(store.getState())).toBe("connected");
    expect(selectConnectionReason(store.getState())).toBeNull();

    store.applyEvent("error", "network down");
    expect(selectConnection(store.getState())).toBe("disconnected");
    expect(selectConnectionReason(store.getState())).toBe("network down");

    // Unknown event type is ignored without scheduling a flush.
    const before = store.getState();
    store.applyEvent("totally-unknown", { x: 1 });
    expect(store.getState()).toBe(before);
    expect(store.getState().connection).toBe("disconnected");
  });

  it("exposes StreamHandlers bound to the same reducer actions", () => {
    const { store, flush } = manualStore();
    const swarm = makeSwarm(2);
    store.handlers.onSnapshot(swarm);
    store.handlers.onPosts({ headSeq: 3, posts: [makePost(3)] });
    store.handlers.onMeta({ ...makeMeta(swarm), title: "Via handlers" });
    store.handlers.onWorkerInit({ worker: "orion", events: [ev(1, "orion")] });
    store.handlers.onWorkerEvents({ worker: "orion", events: [ev(2, "orion")] });
    flush();
    expect(store.getState().posts.items).toHaveLength(3);
    expect(store.getState().title).toBe("Via handlers");
    expect(selectWorkerEvents(store.getState(), "orion")).toHaveLength(2);
    store.handlers.onStatus?.(true);
    expect(selectConnection(store.getState())).toBe("connected");
    store.handlers.onStatus?.(false, "lost");
    expect(selectConnection(store.getState())).toBe("disconnected");
    expect(selectConnectionReason(store.getState())).toBe("lost");
  });

  it("ignores malformed payloads safely (no throw, no commit)", () => {
    const { store, flush } = manualStore();
    let notifications = 0;
    store.subscribe(() => {
      notifications += 1;
    });
    store.applySnapshot(null as unknown as never);
    store.applySnapshot([] as unknown as never);
    store.applyPosts(null as unknown as never);
    store.applyPosts({ posts: "not-an-array" } as unknown as never);
    store.applyPosts({ posts: [null, "x", { seq: "bad" }, { text: "no seq" }] } as unknown as never);
    store.applyMeta(null as unknown as never);
    store.applyMeta([] as unknown as never);
    store.applyWorkerInit({ worker: "", events: [ev(1)] });
    store.applyWorkerInit(null as unknown as never);
    store.applyWorkerEvents({ worker: "knox", events: [] });
    store.applyWorkerEvents({ worker: "", events: [ev(1)] });
    store.applyWorkerEvents(null as unknown as never);
    store.applyEvent("posts", null);
    flush();
    expect(notifications).toBe(0);
    expect(store.getState().posts.items).toHaveLength(0);
    expect(store.getState().workerStreams).toEqual({});
    expect(store.getState().awaitingSnapshot).toBe(true);
  });
});

describe("reducer: snapshot epoch gate + copy-on-write immutability", () => {
  it("drops pre-snapshot events on a fresh store; snapshot opens the gate; reset/epoch re-arm it", () => {
    const { store, flush, pending } = manualStore();
    let notifications = 0;
    store.subscribe(() => {
      notifications += 1;
    });

    // Fresh store: awaitingSnapshot is true, so non-snapshot events are dropped.
    store.applyPosts({ headSeq: 1, posts: [makePost(1)] });
    store.applyMeta({ ...makeMeta(makeSwarm(0)), title: "pre-snapshot meta" });
    store.applyWorkerInit({ worker: "knox", events: [ev(1)] });
    store.applyWorkerEvents({ worker: "knox", events: [ev(2)] });
    expect(pending()).toBe(0);
    flush();
    expect(notifications).toBe(0);
    expect(store.getState().posts.items).toHaveLength(0);
    expect(store.getState().title).toBe("");
    expect(store.getState().workerStreams).toEqual({});

    // Snapshot opens the gate: events apply normally.
    store.applySnapshot(makeSwarm(2));
    flush();
    expect(selectAwaitingSnapshot(store.getState())).toBe(false);
    expect(notifications).toBe(1);
    expect(store.getState().posts.items).toHaveLength(2);
    store.applyPosts({ headSeq: 3, posts: [makePost(3)] });
    store.applyWorkerInit({ worker: "knox", events: [ev(1)] });
    flush();
    expect(store.getState().posts.items).toHaveLength(3);
    expect(selectWorkerEvents(store.getState(), "knox")).toHaveLength(1);

    // resetSwarm arms the gate again: non-snapshot events are dropped until the next snapshot.
    store.resetSwarm();
    expect(selectAwaitingSnapshot(store.getState())).toBe(true);
    store.applyPosts({ headSeq: 1, posts: [makePost(1)] });
    store.applyMeta({ ...makeMeta(makeSwarm(0)), title: "dropped meta" });
    store.applyWorkerInit({ worker: "knox", events: [ev(1)] });
    store.applyWorkerEvents({ worker: "knox", events: [ev(2)] });
    expect(pending()).toBe(0);
    flush();
    expect(store.getState().posts.items).toHaveLength(0);
    expect(store.getState().title).toBe("");
    expect(store.getState().workerStreams).toEqual({});
    store.applySnapshot(makeSwarm(2));
    flush();
    expect(selectAwaitingSnapshot(store.getState())).toBe(false);
    expect(store.getState().posts.items).toHaveLength(2);
  });

  it("auto-rebinding handlers drop stale events after resetSwarm until onStatus(true) rebinds", () => {
    const { store, flush } = manualStore();
    const h = store.handlers;
    h.onStatus?.(true);
    h.onSnapshot!(makeSwarm(2));
    flush();
    expect(store.getState().posts.items).toHaveLength(2);

    // Swarm switch arms the gate + bumps epoch: old connection events drop.
    store.resetSwarm();
    h.onPosts!({ headSeq: 3, posts: [makePost(3)] });
    h.onSnapshot!(makeSwarm(2));
    flush();
    expect(store.getState().posts.items).toHaveLength(0);
    expect(store.getState().awaitingSnapshot).toBe(true);

    // New connection opens -> handlers rebind to the current epoch.
    h.onStatus?.(true);
    h.onSnapshot!(makeSwarm(2));
    h.onPosts!({ headSeq: 3, posts: [makePost(3)] });
    flush();
    expect(store.getState().posts.items).toHaveLength(3);
    expect(store.getState().awaitingSnapshot).toBe(false);

    // Strict bindHandlers(epoch) stays bound across connection opens.
    const strict = store.bindHandlers();
    store.resetSwarm();
    strict.onStatus?.(true);
    strict.onSnapshot!(makeSwarm(2));
    flush();
    expect(store.getState().posts.items).toHaveLength(0);
    const fresh = store.bindHandlers(store.getEpoch());
    fresh.onSnapshot!(makeSwarm(2));
    flush();
    expect(store.getState().posts.items).toHaveLength(2);
  });

  it("beginSwarmEpoch / resetSwarm bump epoch, gate non-snapshot events, and drop stale epochs", () => {
    const { store, flush } = manualStore();
    seed(store, flush, makeSwarm(2));
    expect(store.getState().epoch).toBe(0);
    expect(store.getState().awaitingSnapshot).toBe(false);

    store.beginSwarmEpoch();
    let s = store.getState();
    expect(s.epoch).toBe(1);
    expect(s.awaitingSnapshot).toBe(true);

    // Non-snapshot events are dropped while awaiting the new snapshot.
    store.applyPosts({ headSeq: 3, posts: [makePost(3)] });
    store.applyWorkerInit({ worker: "knox", events: [ev(1)] });
    store.applyMeta({ ...makeMeta(makeSwarm(2)), title: "stale meta" });
    flush();
    expect(store.getState().posts.items).toHaveLength(2);
    expect(store.getState().workerStreams).toEqual({});
    expect(store.getState().title).toBe("Test Swarm");

    // A snapshot tagged with the old epoch is dropped.
    store.applySnapshot(makeSwarm(3), 0);
    flush();
    expect(store.getState().awaitingSnapshot).toBe(true);
    expect(store.getState().posts.items).toHaveLength(2);

    // A snapshot tagged with the current epoch is accepted and opens the gate.
    store.applySnapshot(makeSwarm(3), 1);
    flush();
    s = store.getState();
    expect(s.epoch).toBe(1);
    expect(s.awaitingSnapshot).toBe(false);
    expect(s.posts.items).toHaveLength(3);

    // handlersFor(oldEpoch) drops events; handlersFor(currentEpoch) applies them.
    const stale = store.handlersFor(0);
    const current = store.handlersFor(1);
    stale.onPosts({ headSeq: 4, posts: [makePost(4)] });
    flush();
    expect(store.getState().posts.items).toHaveLength(3);
    current.onPosts({ headSeq: 4, posts: [makePost(4)] });
    flush();
    expect(store.getState().posts.items).toHaveLength(4);
    // applyEvent with a mismatched epoch is dropped; matching epoch applies.
    store.applyEvent("posts", { headSeq: 5, posts: [makePost(5)] }, 0);
    flush();
    expect(store.getState().posts.items).toHaveLength(4);
    store.applyEvent("posts", { headSeq: 5, posts: [makePost(5)] }, 1);
    flush();
    expect(store.getState().posts.items).toHaveLength(5);

    // resetSwarm bumps epoch, gates events and clears data.
    store.resetSwarm();
    s = store.getState();
    expect(s.epoch).toBe(2);
    expect(s.awaitingSnapshot).toBe(true);
    expect(s.swarmId).toBe("");
    expect(s.posts.items).toHaveLength(0);
    store.applyPosts({ headSeq: 1, posts: [makePost(1)] });
    flush();
    expect(store.getState().posts.items).toHaveLength(0);
    store.applySnapshot(makeSwarm(1), 2);
    flush();
    expect(store.getState().awaitingSnapshot).toBe(false);
    expect(store.getState().posts.items).toHaveLength(1);
  });

  it("publishes copy-on-write post arrays without mutating earlier snapshots", () => {
    const { store, flush } = manualStore();
    seed(store, flush, makeSwarm(3));
    const published1 = store.getState().posts.items;
    expect(published1).toHaveLength(3);

    store.applyPosts({ headSeq: 5, posts: [makePost(4), makePost(5)] });
    flush();
    const state2 = store.getState();
    const published2 = state2.posts.items;
    expect(published2).not.toBe(published1);
    expect(published2.map((p) => p.seq)).toEqual([1, 2, 3, 4, 5]);
    // Earlier published array stays immutable.
    expect(published1.map((p) => p.seq)).toEqual([1, 2, 3]);

    store.applyPosts({ headSeq: 6, posts: [makePost(6)] });
    flush();
    const published3 = store.getState().posts.items;
    expect(published3).not.toBe(published2);
    expect(published3.map((p) => p.seq)).toEqual([1, 2, 3, 4, 5, 6]);
    expect(published2.map((p) => p.seq)).toEqual([1, 2, 3, 4, 5]);
    expect(store.getState().posts.version).toBe(3);
  });

  it("publishes copy-on-write worker event arrays without mutating earlier streams", () => {
    const { store, flush } = manualStore({ maxWorkerEvents: 3 });
    seed(store, flush, makeSwarm(1));
    store.applyWorkerInit({ worker: "knox", events: [ev(1), ev(2), ev(3), ev(4), ev(5)] });
    flush();
    const stream1 = selectWorkerStream(store.getState(), "knox");
    const events1 = stream1?.events ?? [];
    expect(events1.map((e) => e.text)).toEqual(["e3", "e4", "e5"]);

    store.applyWorkerEvents({ worker: "knox", events: [ev(6), ev(7)] });
    flush();
    const stream2 = selectWorkerStream(store.getState(), "knox");
    const events2 = stream2?.events ?? [];
    expect(events2).not.toBe(events1);
    expect(events2.map((e) => e.text)).toEqual(["e5", "e6", "e7"]);
    // Earlier published events array stays immutable.
    expect(events1.map((e) => e.text)).toEqual(["e3", "e4", "e5"]);
    expect(stream2?.total).toBe(7);
    expect(stream2?.version).toBe((stream1?.version ?? 0) + 1);
  });
});

describe("reducer: snapshot + posts semantics", () => {
  it("normalizes snapshot posts (numeric seq only), counts channels, selects worker", () => {
    const { store, flush } = manualStore();
    const raw = {
      ...makeSwarm(0),
      headSeq: 3,
      posts: [
        makePost(1, { channel: "main" }),
        { seq: "bad", from: "x", channel: "main", text: "ignored" },
        null,
        makePost(2, { channel: "wave15" }),
        makePost(3, { channel: "wave15" }),
        { from: "y", channel: "main", text: "no seq" },
      ] as unknown as Post[],
      workers: [
        makeWorker("dead", { state: "killed" }),
        makeWorker("alive", { state: "working" }),
      ],
    };
    store.applySnapshot(raw as never);
    flush();
    const s = store.getState();
    expect(s.posts.items.map((p) => p.seq)).toEqual([1, 2, 3]);
    expect(s.posts.counts).toEqual({ main: 1, wave15: 2 });
    expect(s.headSeq).toBe(3);
    expect(s.selectedWorker).toBe("alive");
    expect(selectPostItems(s)).toBe(s.posts.items);
    expect(selectPosts(s)).toBe(s.posts);
    expect(selectChannelCounts(s)).toEqual({ main: 1, wave15: 2 });
    expect(selectHeadSeq(s)).toBe(3);
  });

  it("dedupes posts across snapshot + posts, keeps headSeq monotonic, and only bumps version on added posts", () => {
    const { store, flush } = manualStore();
    seed(store, flush, makeSwarm(5));
    const afterSnapshot = store.getState();
    const postsRef = afterSnapshot.posts;
    const itemsRef = afterSnapshot.posts.items;
    let notifications = 0;
    store.subscribe(() => {
      notifications += 1;
    });

    // Duplicate seqs within one payload + two new posts.
    store.applyPosts({
      headSeq: 7,
      posts: [makePost(3), makePost(5), makePost(6), makePost(6), makePost(7)],
    });
    flush();
    expect(notifications).toBe(1);
    const afterAdd = store.getState();
    expect(afterAdd.posts.items).not.toBe(itemsRef); // COW publish
    expect(itemsRef.map((p) => p.seq)).toEqual([1, 2, 3, 4, 5]); // prior snapshot untouched
    expect(afterAdd.posts.items.map((p) => p.seq)).toEqual([1, 2, 3, 4, 5, 6, 7]);
    expect(afterAdd.posts).not.toBe(postsRef);
    expect(afterAdd.posts.version).toBe(afterSnapshot.posts.version + 1);
    expect(afterAdd.headSeq).toBe(7);
    expect(afterAdd.posts.counts["wave15"]).toBe(7);

    // Duplicate-only payload with higher headSeq: headSeq advances, posts wrapper/version unchanged.
    store.applyPosts({ headSeq: 20, posts: [makePost(2), makePost(7)] });
    flush();
    expect(notifications).toBe(2);
    const afterHead = store.getState();
    expect(afterHead.headSeq).toBe(20);
    expect(afterHead.posts).toBe(afterAdd.posts); // same wrapper (no postsDirty)
    expect(afterHead.posts.version).toBe(afterAdd.posts.version);

    // A lower payload headSeq never lowers headSeq.
    store.applyPosts({ headSeq: 4, posts: [] });
    flush();
    expect(store.getState().headSeq).toBe(20);
    expect(store.getState().posts).toBe(afterHead.posts);
  });

  it("same-swarm snapshot merges buffered newer posts; new swarm id resets streams and selection", () => {
    const { store, flush } = manualStore();
    const swarm = makeSwarm(2);
    seed(store, flush, swarm);
    store.applyWorkerInit({ worker: "knox", events: [ev(1), ev(2)] });
    store.selectWorker("vera");
    flush();
    expect(selectSelectedWorker(store.getState())).toBe("vera");
    expect(selectWorkerEvents(store.getState(), "knox")).toHaveLength(2);

    // Same id reconnect: snapshot is authoritative for <= head, newer posts kept and sorted.
    store.applySnapshot({ ...swarm, title: "Same swarm refresh", posts: [makePost(1), makePost(2)] });
    flush();
    expect(store.getState().title).toBe("Same swarm refresh");
    expect(selectSelectedWorker(store.getState())).toBe("vera");
    expect(selectWorkerEvents(store.getState(), "knox")).toHaveLength(2);
    expect(store.getState().posts.items.map((p) => p.seq)).toEqual([1, 2]);

    // Stale selected worker not in the new roster falls back to a live/default worker.
    store.applySnapshot({
      ...swarm,
      title: "Roster changed",
      workers: [makeWorker("nova", { state: "working" })],
    });
    flush();
    expect(store.getState().selectedWorker).toBe("nova");

    // New swarm id clears worker streams, selection, and replaces posts.
    store.applyWorkerInit({ worker: "nova", events: [ev(1, "nova")] });
    flush();
    expect(selectWorkerEvents(store.getState(), "nova")).toHaveLength(1);
    store.applySnapshot({ ...makeSwarm(1), id: "sw-other", title: "Other" });
    flush();
    const s = store.getState();
    expect(s.swarmId).toBe("sw-other");
    expect(s.title).toBe("Other");
    expect(s.selectedWorker).toBe("orion");
    expect(s.workerStreams).toEqual({});
    expect(s.posts.items).toHaveLength(1);
  });

  it("replaces posts array on a new-swarm snapshot and recalculates counts", () => {
    const { store, flush } = manualStore();
    seed(store, flush, makeSwarm(4));
    const firstItems = store.getState().posts.items;
    const next = makeSwarm(2, {
      id: "sw-next",
      posts: [makePost(1, { channel: "main" }), makePost(2, { channel: "main" })],
    });
    store.applySnapshot(next);
    flush();
    const s = store.getState();
    expect(s.posts.items).not.toBe(firstItems);
    expect(s.posts.items).toHaveLength(2);
    expect(s.posts.counts).toEqual({ main: 2 });
    expect(s.posts.version).toBe(2);
    expect(firstItems).toHaveLength(4);
  });

  it("reconnect merge keeps posts newer than the snapshot head sorted by seq without duplicates", () => {
    const { store, flush } = manualStore();
    seed(store, flush, makeSwarm(3));
    // Simulate a posts frame arriving before a reconnect snapshot that only carries up to seq 2.
    store.applySnapshot({
      ...makeSwarm(2),
      headSeq: 2,
      posts: [makePost(2), makePost(1)],
    });
    flush();
    const s = store.getState();
    expect(s.posts.items.map((p) => p.seq)).toEqual([1, 2, 3]);
    expect(s.headSeq).toBe(3);
    expect(s.posts.counts["wave15"]).toBe(3);
  });
});

describe("reducer: meta updates", () => {
  it("applies title/arrays, only raises headSeq, and keeps an existing selected worker", () => {
    const { store, flush } = manualStore();
    const swarm = makeSwarm(3);
    seed(store, flush, swarm);
    store.selectWorker("vera");
    flush();

    store.applyMeta({
      workers: [makeWorker("nova", { state: "working" }), makeWorker("vera", { state: "waiting" })],
      channels: [makeChannel("main"), makeChannel("wave15"), makeChannel("other")],
      resources: [makeResource("gpu", { holder: "knox" })],
      activity: [{ worker: "knox", kind: "gpu", task: "bench" }],
      timers: [{ id: "t1", worker: "knox", dueAt: "2026-01-01T00:00:00Z", message: "wake" }],
      title: "Meta Title",
      headSeq: 99,
    });
    flush();
    const s = store.getState();
    expect(s.title).toBe("Meta Title");
    expect(s.headSeq).toBe(99);
    expect(s.workers.map((w) => w.name)).toEqual(["nova", "vera"]);
    expect(s.channels.map((c) => c.name)).toEqual(["main", "wave15", "other"]);
    expect(s.resources[0]?.id).toBe("gpu");
    expect(s.activity[0]?.worker).toBe("knox");
    expect(s.timers[0]?.id).toBe("t1");
    expect(selectSelectedWorker(s)).toBe("vera");

    // Lower headSeq is ignored; empty title is ignored.
    store.applyMeta({ ...makeMeta(swarm), title: "", headSeq: 5 });
    flush();
    expect(store.getState().headSeq).toBe(99);
    expect(store.getState().title).toBe("Meta Title");
  });

  it("applyMeta reuses unchanged slice refs (structural equality) on activity-only updates", () => {
    const { store, flush, pending } = manualStore();
    const swarm = makeSwarm(3);
    seed(store, flush, swarm);
    const base = store.getState();
    const baseWorkers = base.workers;
    const baseChannels = base.channels;
    const baseResources = base.resources;
    const baseTimers = base.timers;
    const baseActivity = base.activity;

    // New array/object identities with byte-identical content must keep old refs;
    // only the changed activity slice gets a new ref.
    const nextActivity = [{ worker: "knox", kind: "gpu", task: "new task" }];
    store.applyMeta({
      workers: baseWorkers.map((w) => ({ ...w })),
      channels: baseChannels.map((c) => ({ ...c })),
      resources: baseResources.map((r) => ({ ...r })),
      activity: nextActivity,
      timers: baseTimers.map((t) => ({ ...t })),
      title: base.title,
      headSeq: base.headSeq,
    });
    flush();
    const s1 = store.getState();
    expect(s1.activity).not.toBe(baseActivity);
    expect(s1.activity).toEqual(nextActivity);
    expect(s1.workers).toBe(baseWorkers);
    expect(s1.channels).toBe(baseChannels);
    expect(s1.resources).toBe(baseResources);
    expect(s1.timers).toBe(baseTimers);
    expect(s1.posts).toBe(base.posts);

    // Changing workers only: workers ref updates, the other four slices keep refs.
    const changedWorkers = [...s1.workers, makeWorker("nova", { state: "working" })];
    store.applyMeta({
      workers: changedWorkers,
      channels: s1.channels.map((c) => ({ ...c })),
      resources: s1.resources.map((r) => ({ ...r })),
      activity: s1.activity.map((a) => ({ ...a })),
      timers: s1.timers.map((t) => ({ ...t })),
      title: s1.title,
      headSeq: s1.headSeq,
    });
    flush();
    const s2 = store.getState();
    expect(s2.workers).not.toBe(s1.workers);
    expect(s2.workers.map((w) => w.name)).toContain("nova");
    expect(s2.channels).toBe(s1.channels);
    expect(s2.resources).toBe(s1.resources);
    expect(s2.activity).toBe(s1.activity);
    expect(s2.timers).toBe(s1.timers);

    // All-identical meta keeps all five slice refs stable and does not commit.
    let allSameNotifications = 0;
    const unsub = store.subscribe(() => {
      allSameNotifications += 1;
    });
    store.applyMeta({
      workers: s2.workers.map((w) => ({ ...w })),
      channels: s2.channels.map((c) => ({ ...c })),
      resources: s2.resources.map((r) => ({ ...r })),
      activity: s2.activity.map((a) => ({ ...a })),
      timers: s2.timers.map((t) => ({ ...t })),
      title: s2.title,
      headSeq: s2.headSeq,
    });
    expect(pending()).toBe(0);
    flush();
    expect(allSameNotifications).toBe(0);
    unsub();
    const s3 = store.getState();
    expect(s3).toBe(s2);
    expect(s3.workers).toBe(s2.workers);
    expect(s3.channels).toBe(s2.channels);
    expect(s3.resources).toBe(s2.resources);
    expect(s3.activity).toBe(s2.activity);
    expect(s3.timers).toBe(s2.timers);
  });

  it("picks a default worker from meta when none is selected yet", () => {
    const { store, flush } = manualStore();
    seed(store, flush, makeSwarm(0, { workers: [] }));
    expect(store.getState().selectedWorker).toBe("");
    store.applyMeta({
      workers: [
        makeWorker("dead", { state: "killed" }),
        makeWorker("live", { state: "waiting" }),
      ],
      channels: [],
      resources: [],
      activity: [],
      timers: [],
      title: "T",
      headSeq: 1,
    });
    flush();
    expect(store.getState().selectedWorker).toBe("live");
    expect(selectLiveWorkers(store.getState()).map((w) => w.name)).toEqual(["live"]);
    expect(selectKilledWorkers(store.getState()).map((w) => w.name)).toEqual(["dead"]);
  });
});

describe("reducer: worker event rings", () => {
  it("caps init and incremental events at maxWorkerEvents while tracking cumulative total", () => {
    const { store, flush } = manualStore({ maxWorkerEvents: 3 });
    seed(store, flush, makeSwarm(1));

    store.applyWorkerInit({ worker: "knox", events: [ev(1), ev(2), ev(3), ev(4), ev(5)] });
    flush();
    let s = store.getState();
    expect(selectWorkerEvents(s, "knox").map((e) => e.text)).toEqual(["e3", "e4", "e5"]);
    expect(selectWorkerStream(s, "knox")?.total).toBe(5);
    const v1 = selectWorkerStream(s, "knox")?.version ?? 0;
    expect(v1).toBe(1);

    store.applyWorkerEvents({ worker: "knox", events: [ev(6), ev(7)] });
    flush();
    s = store.getState();
    expect(selectWorkerEvents(s, "knox").map((e) => e.text)).toEqual(["e5", "e6", "e7"]);
    expect(selectWorkerStream(s, "knox")?.total).toBe(7);
    expect(selectWorkerStream(s, "knox")?.version).toBe(v1 + 1);

    // worker_init replaces prior state and total.
    store.applyWorkerInit({ worker: "knox", events: [ev(10)] });
    flush();
    s = store.getState();
    expect(selectWorkerEvents(s, "knox").map((e) => e.text)).toEqual(["e10"]);
    expect(selectWorkerStream(s, "knox")?.total).toBe(1);
  });

  it("uses MAX_WORKER_EVENTS by default, isolates workers, and returns stable empty arrays", () => {
    const { store, flush } = manualStore();
    seed(store, flush, makeSwarm(1));
    const many = Array.from({ length: MAX_WORKER_EVENTS + 50 }, (_, i) => ev(i));
    store.applyWorkerInit({ worker: "knox", events: many });
    store.applyWorkerEvents({ worker: "vera", events: [ev(1, "vera")] });
    flush();
    const s = store.getState();
    expect(selectWorkerEvents(s, "knox")).toHaveLength(MAX_WORKER_EVENTS);
    expect(selectWorkerStream(s, "knox")?.total).toBe(MAX_WORKER_EVENTS + 50);
    expect(selectWorkerEvents(s, "vera")).toHaveLength(1);
    const empty1 = selectWorkerEvents(s, "nobody");
    const empty2 = selectWorkerEvents(s, "still-nobody");
    expect(empty1).toEqual([]);
    expect(empty1).toBe(empty2);
    expect(selectStreamEvents(s)).toBe(selectWorkerEvents(s, s.selectedWorker));
  });

  it("filters malformed event entries and ignores empty incremental payloads", () => {
    const { store, flush } = manualStore();
    seed(store, flush, makeSwarm(1));
    store.applyWorkerInit({
      worker: "knox",
      events: [ev(1), null, "bad", { type: "text" }, ev(2)] as unknown as WorkerEvent[],
    });
    flush();
    expect(selectWorkerEvents(store.getState(), "knox")).toHaveLength(3);
    expect(selectWorkerStream(store.getState(), "knox")?.total).toBe(3);

    const before = store.getState();
    store.applyWorkerEvents({ worker: "knox", events: [] });
    flush();
    expect(store.getState()).toBe(before);
  });
});

describe("reducer: batching, scheduler, dispose", () => {
  it("coalesces many events into one scheduled flush and one subscriber notification", () => {
    const { store, flush, pending } = manualStore();
    let notifications = 0;
    store.subscribe(() => {
      notifications += 1;
    });
    store.applySnapshot(makeSwarm(5));
    expect(notifications).toBe(0);
    expect(pending()).toBe(1);
    store.applyPosts({ headSeq: 6, posts: [makePost(6)] });
    store.applyPosts({ headSeq: 7, posts: [makePost(7)] });
    store.applyMeta({ ...makeMeta(makeSwarm(5)), title: "T" });
    store.applyWorkerInit({ worker: "knox", events: [ev(1)] });
    store.applyWorkerEvents({ worker: "knox", events: [ev(2)] });
    expect(notifications).toBe(0);
    expect(pending()).toBe(1);
    flush();
    expect(notifications).toBe(1);
    const s = store.getState();
    expect(s.posts.items).toHaveLength(7);
    expect(s.title).toBe("T");
    expect(selectWorkerEvents(s, "knox")).toHaveLength(2);
  });

  it("flushNow commits immediately and invalidates the pending scheduled callback", () => {
    const { store, pending, runScheduled, flush } = manualStore();
    seed(store, flush, makeSwarm(0));
    let notifications = 0;
    store.subscribe(() => {
      notifications += 1;
    });
    store.applyPosts({ headSeq: 1, posts: [makePost(1)] });
    expect(pending()).toBe(1);
    store.flushNow();
    expect(notifications).toBe(1);
    expect(store.getState().posts.items).toHaveLength(1);
    // Stale scheduled callback must not commit/notify again.
    runScheduled();
    expect(notifications).toBe(1);
    // flushNow with nothing dirty is a no-op.
    store.flushNow();
    expect(notifications).toBe(1);
  });

  it("dispose cancels pending scheduled flush", () => {
    const { store, runScheduled, flush } = manualStore();
    seed(store, flush, makeSwarm(0));
    let notifications = 0;
    store.subscribe(() => {
      notifications += 1;
    });
    const before = store.getState();
    const versionBefore = before.posts.version;
    store.applyPosts({ headSeq: 1, posts: [makePost(1)] });
    store.dispose();
    runScheduled();
    expect(notifications).toBe(0);
    // No state commit happened (state object identity unchanged; version not bumped).
    expect(store.getState()).toBe(before);
    expect(store.getState().posts.version).toBe(versionBefore);
  });

  it("unsubscribe stops notifications", () => {
    const { store, flush } = manualStore();
    seed(store, flush, makeSwarm(0));
    let a = 0;
    let b = 0;
    const unsub = store.subscribe(() => {
      a += 1;
    });
    store.subscribe(() => {
      b += 1;
    });
    store.applyPosts({ headSeq: 1, posts: [makePost(1)] });
    flush();
    expect([a, b]).toEqual([1, 1]);
    unsub();
    store.applyPosts({ headSeq: 2, posts: [makePost(2)] });
    flush();
    expect([a, b]).toEqual([1, 2]);
  });
});

describe("reducer: UI actions and selectors", () => {
  it("handles worker focus, right tab/pane, channel, killed toggle and resetSwarm", () => {
    const { store, flush } = manualStore();
    seed(store, flush, makeSwarm(2));
    store.setRightTab("files");
    store.setRightPaneOpen(false);
    store.selectWorker("vera");
    expect(selectSelectedWorker(store.getState())).toBe("vera");
    // Same selection is a no-op.
    const before = store.getState();
    store.selectWorker("vera");
    expect(store.getState()).toBe(before);

    store.focusWorker("orion");
    let s = store.getState();
    expect(s.selectedWorker).toBe("orion");
    expect(s.ui.rightTab).toBe("stream");
    expect(s.ui.rightPaneOpen).toBe(true);
    expect(selectSelectedWorkerInfo(s)?.name).toBe("orion");

    store.setActiveChannel("");
    expect(store.getState().ui.activeChannel).toBe("*");
    store.setActiveChannel("wave15");
    expect(store.getState().ui.activeChannel).toBe("wave15");
    store.setWorkersShowKilled(true);
    expect(store.getState().ui.workersShowKilled).toBe(true);
    store.setRightTab("bogus" as never);
    expect(store.getState().ui.rightTab).toBe("stream");

    store.applyWorkerInit({ worker: "orion", events: [ev(1, "orion")] });
    flush();
    expect(selectWorkerEvents(store.getState(), "orion")).toHaveLength(1);
    store.resetSwarm();
    s = store.getState();
    expect(s.swarmId).toBe("");
    expect(s.title).toBe("");
    expect(s.posts.items).toHaveLength(0);
    expect(s.headSeq).toBe(0);
    expect(s.selectedWorker).toBe("");
    expect(s.workerStreams).toEqual({});
    expect(s.ui.rightTab).toBe("stream");
    expect(s.awaitingSnapshot).toBe(true);
  });

  it("setBoot / setSwarms update boot data and operator fallback", () => {
    const { store } = manualStore();
    store.setBoot({
      defaultWorker: "knox",
      operator: { name: "op", role: "owner" },
      version: "1.0.0",
    });
    expect(store.getState().boot?.defaultWorker).toBe("knox");
    expect(store.getState().selectedWorker).toBe("knox");
    expect(selectOperator(store.getState())).toEqual({ name: "op", role: "owner" });
    store.setSwarms({
      activeSwarmId: "sw-test",
      swarms: [
        { id: "sw-test", title: "T", updatedAt: "now", headSeq: 3, workingCount: 1, totalWorkers: 2 },
      ],
    });
    expect(store.getState().swarms?.activeSwarmId).toBe("sw-test");
    // An explicit swarm operator overrides boot operator.
    store.applySnapshot({ ...makeSwarm(1), operator: { name: "room-op", role: "lead" } });
    store.flushNow();
    expect(selectOperator(store.getState())).toEqual({ name: "room-op", role: "lead" });
  });

  it("memoizes visible posts per channel and live/killed worker lists by array identity", () => {
    const { store, flush } = manualStore();
    const posts = Array.from({ length: 12 }, (_, i) =>
      makePost(i + 1, { channel: i % 2 === 0 ? "main" : "wave15" }),
    );
    const swarm = makeSwarm(12, { posts });
    seed(store, flush, swarm);
    const s = store.getState();
    expect(selectVisiblePosts(s)).toBe(s.posts.items);
    store.setActiveChannel("wave15");
    const main = store.getState();
    const wave15 = selectVisiblePosts(main);
    expect(wave15).toHaveLength(6);
    expect(selectVisiblePosts(main)).toBe(wave15);

    // Same workers array keeps memoized live/killed lists.
    const live = selectLiveWorkers(main);
    const killed = selectKilledWorkers(main);
    expect(selectLiveWorkers(main)).toBe(live);
    expect(selectKilledWorkers(main)).toBe(killed);
    expect(selectSelectedWorkerInfo(main)).toBe(selectSelectedWorkerInfo(main));

    // New workers array invalidates memoization.
    store.applyMeta({ ...makeMeta(swarm), workers: [makeWorker("orion", { state: "killed" })] });
    flush();
    const updated = store.getState();
    expect(selectLiveWorkers(updated)).toHaveLength(0);
    expect(selectKilledWorkers(updated).map((w) => w.name)).toEqual(["orion"]);
    expect(selectSelectedWorkerInfo(updated)?.name).toBe("orion");
    store.selectWorker("missing");
    expect(selectSelectedWorkerInfo(store.getState())).toBeNull();
  });

  it("selectors expose boot operator fallback and stable empty worker events", () => {
    const { store } = manualStore();
    expect(selectOperator(store.getState())).toBeNull();
    store.setBoot({ defaultWorker: null, operator: { name: "boot-op", role: "operator" }, version: "1" });
    expect(selectOperator(store.getState())).toEqual({ name: "boot-op", role: "operator" });
    const s = store.getState();
    expect(selectWorkerStream(s, "missing")).toBeUndefined();
    expect(selectWorkerEvents(s, "missing")).toEqual([]);
    expect(selectStreamEvents(s)).toEqual([]);
    expect(selectSelectedWorkerInfo(s)).toBeNull();
  });
});
