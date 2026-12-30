import { createElement } from "react";
import { renderToString } from "react-dom/server";
import { describe, expect, it } from "vitest";
import {
  MAX_WORKER_EVENTS,
  createWatchStore,
  selectAwaitingSnapshot,
  selectEpoch,
  selectActiveChannel,
  selectActivity,
  selectBoot,
  selectChannelCounts,
  selectChannels,
  selectConnection,
  selectHeadSeq,
  selectKilledWorkers,
  selectLiveWorkers,
  selectOperator,
  selectPostItems,
  selectPosts,
  selectResources,
  selectRightTab,
  selectSelectedWorker,
  selectSelectedWorkerInfo,
  selectStreamEvents,
  selectTimers,
  selectTitle,
  selectVisiblePosts,
  selectWorkerEvents,
  selectWorkerStream,
  selectWorkers,
  selectWorkersShowKilled,
  watchStore,
  type WatchState,
  type WatchStore,
} from "../../src/state/watchStore";
import { createStore } from "../../src/state/store";
import { resolveSelectorSnapshot, useStore, useWatchStore } from "../../src/state/useStore";
import type { Post, StreamMeta, WorkerEvent, WorkerInfo } from "../../src/types";
import { makeMeta, makePost, makeSwarm, makeWorker } from "./helpers";

/** Deterministic manual scheduler: SSE handlers enqueue at most one flush. */
function manualStore() {
  const queue: Array<() => void> = [];
  const store = createWatchStore({
    scheduler: (flush) => {
      queue.push(flush);
    },
  });
  const pending = () => queue.length;
  const flush = () => {
    const callbacks = queue.splice(0);
    for (const cb of callbacks) cb();
  };
  return { store, pending, flush };
}

function workerEvent(i: number, worker = "knox"): WorkerEvent {
  return { type: "text", text: `event ${i}`, ts: new Date(i).toISOString() };
}

describe("watchStore snapshot + selectors", () => {
  it("starts with a coherent empty state", () => {
    const store = createWatchStore();
    const s = store.getState();
    expect(s.connection).toBe("idle");
    expect(s.posts.items).toEqual([]);
    expect(s.posts.version).toBe(0);
    expect(s.headSeq).toBe(0);
    expect(s.selectedWorker).toBe("");
    expect(s.ui).toEqual({
      activeChannel: "*",
      rightTab: "stream",
      rightPaneOpen: true,
      workersShowKilled: false,
    });
    expect(selectVisiblePosts(s)).toBe(s.posts.items);
    expect(selectStreamEvents(s)).toEqual([]);
  });

  it("applies a 1360-post snapshot and exposes slices", () => {
    const { store, pending, flush } = manualStore();
    const swarm = makeSwarm(1360);
    store.setBoot({ defaultWorker: "vera", operator: { name: "op", role: "owner" }, version: "2.0" });
    store.applySnapshot(swarm);
    // Batching: snapshot is staged until the scheduled flush.
    expect(pending()).toBe(1);
    expect(store.getState().posts.items).toHaveLength(0);
    flush();

    const s = store.getState();
    expect(s.swarmId).toBe("sw-test");
    expect(s.title).toBe("Test Swarm");
    expect(s.cwd).toBe("/tmp/test-swarm");
    expect(s.headSeq).toBe(1360);
    expect(s.posts.items).toHaveLength(1360);
    expect(s.posts.version).toBe(1);
    expect(s.posts.counts).toEqual({ wave15: 1360 });
    expect(s.workers).toHaveLength(2);
    expect(s.channels).toHaveLength(2);
    expect(s.resources).toHaveLength(2);
    expect(s.selectedWorker).toBe("vera");
    expect(selectOperator(s)?.name).toBe("operator"); // snapshot operator wins over boot fallback
    expect(selectPosts(s)).toBe(s.posts);
    expect(selectPostItems(s)).toBe(s.posts.items);
    expect(selectHeadSeq(s)).toBe(1360);
    expect(selectChannelCounts(s)).toEqual({ wave15: 1360 });
    expect(selectChannels(s)).toBe(s.channels);
    expect(selectWorkers(s)).toBe(s.workers);
    expect(selectResources(s)).toBe(s.resources);
    expect(selectActivity(s)).toBe(s.activity);
    expect(selectTimers(s)).toBe(s.timers);
    expect(selectTitle(s)).toBe("Test Swarm");
    expect(selectActiveChannel(s)).toBe("*");
    expect(selectRightTab(s)).toBe("stream");
    expect(selectWorkersShowKilled(s)).toBe(false);
    expect(selectBoot(s)?.version).toBe("2.0");
    expect(selectSelectedWorker(s)).toBe("vera");
    expect(selectSelectedWorkerInfo(s)?.name).toBe("vera");
  });

  it("auto-picks a worker when boot has no default and updates with meta", () => {
    const { store, flush } = manualStore();
    const swarm = makeSwarm(3, {
      workers: [
        makeWorker("dead", { state: "killed" }),
        makeWorker("live1", { state: "working" }),
        makeWorker("live2", { state: "waiting" }),
      ],
    });
    store.applySnapshot(swarm);
    flush();
    expect(store.getState().selectedWorker).toBe("live1");
    expect(selectLiveWorkers(store.getState()).map((w) => w.name)).toEqual(["live1", "live2"]);
    expect(selectKilledWorkers(store.getState()).map((w) => w.name)).toEqual(["dead"]);

    // Live/killed selectors are memoized by workers reference.
    const s1 = store.getState();
    expect(selectLiveWorkers(s1)).toBe(selectLiveWorkers(s1));

    const meta: StreamMeta = {
      ...makeMeta(swarm),
      title: "Renamed Swarm",
      headSeq: 10,
      workers: [makeWorker("dead", { state: "killed" }), makeWorker("live2", { state: "working" })],
      resources: [{ id: "gpu", kind: "gpu", holder: "nova", task: "profile" }],
      activity: [{ worker: "nova", kind: "CPU", task: "bench" }],
      timers: [{ id: "t1", worker: "nova", dueAt: "2026-01-01T00:00:00Z" }],
    };
    store.applyMeta(meta);
    flush();
    const s2 = store.getState();
    expect(s2.title).toBe("Renamed Swarm");
    expect(s2.headSeq).toBe(10);
    expect(selectWorkers(s2)).toBe(meta.workers);
    expect(selectResources(s2)).toBe(meta.resources);
    expect(selectActivity(s2)).toBe(meta.activity);
    expect(selectTimers(s2)).toBe(meta.timers);
    expect(s2.posts).toBe(s1.posts); // meta did not touch posts slice
    expect(selectVisiblePosts(s2)).toBe(selectVisiblePosts(s1));
    expect(selectSelectedWorker(s2)).toBe("live2"); // vanished selection falls back to boot/live/first
  });
});

describe("watchStore O(1) post append + batching/coalescing", () => {
  it("appends posts in place without cloning the array and coalesces a burst into one commit", () => {
    const { store, pending, flush } = manualStore();
    store.applySnapshot(makeSwarm(10));
    flush();
    const before = store.getState();
    const itemsBefore = before.posts.items;
    const workersBefore = before.workers;
    const channelsBefore = before.channels;
    const resourcesBefore = before.resources;
    const postsBefore = before.posts;
    const postVersionBefore = postsBefore.version;

    let notifications = 0;
    const unsubscribe = store.subscribe(() => {
      notifications += 1;
    });

    // Burst of 100 single-post SSE events before the scheduled flush.
    for (let i = 0; i < 100; i += 1) {
      store.applyPosts({ headSeq: 11 + i, posts: [makePost(11 + i)] });
    }
    expect(notifications).toBe(0);
    expect(pending()).toBe(1); // coalesced to one scheduled flush
    flush();
    expect(notifications).toBe(1);
    expect(pending()).toBe(0);

    const after = store.getState();
    // Copy-on-write snapshot: published arrays are immutable, so the old array
    // is untouched and the new array reference changes (memo/useMemo deps fire).
    expect(after.posts.items).not.toBe(itemsBefore);
    expect(itemsBefore).toHaveLength(10);
    expect(after.posts.items).toHaveLength(110);
    expect(after.posts).not.toBe(postsBefore);
    expect(after.posts.version).toBe(postVersionBefore + 1);
    expect(after.posts.counts["wave15"]).toBe(110);
    expect(after.headSeq).toBe(110);
    // Untouched slices keep exact references so selectors skip re-renders.
    expect(after.workers).toBe(workersBefore);
    expect(after.channels).toBe(channelsBefore);
    expect(after.resources).toBe(resourcesBefore);

    // Duplicate seqs are ignored (snapshot/posts race).
    store.applyPosts({ headSeq: 110, posts: [makePost(50), makePost(110), makePost(111)] });
    flush();
    expect(store.getState().posts.items).toHaveLength(111);
    expect(store.getState().posts.version).toBe(postVersionBefore + 2);
    unsubscribe();
  });

  it("handles a burst of 500 posts in one batch and stays fast", () => {
    const { store, flush } = manualStore();
    store.applySnapshot(makeSwarm(1360));
    flush();
    const itemsRef = store.getState().posts.items;

    const t0 = performance.now();
    for (let i = 0; i < 500; i += 1) {
      store.applyPosts({ headSeq: 1361 + i, posts: [makePost(1361 + i)] });
    }
    flush();
    const elapsed = performance.now() - t0;
    const s = store.getState();
    expect(s.posts.items).not.toBe(itemsRef);
    expect(itemsRef).toHaveLength(1360); // published snapshot untouched
    expect(s.posts.items).toHaveLength(1860);
    expect(s.headSeq).toBe(1860);
    expect(elapsed).toBeLessThan(50); // generous budget for CI noise
  });

  it("applies 1360-post snapshot quickly and keeps selector filtering memoized", () => {
    const swarm = makeSwarm(1360);
    const { store, flush } = manualStore();
    const t0 = performance.now();
    store.applySnapshot(swarm);
    flush();
    const elapsed = performance.now() - t0;
    expect(elapsed).toBeLessThan(100);

    const s = store.getState();
    const all = selectVisiblePosts(s);
    expect(all).toBe(s.posts.items);
    expect(selectVisiblePosts(s)).toBe(all);

    store.setActiveChannel("main");
    const main = store.getState();
    const visible = selectVisiblePosts(main);
    expect(visible).toHaveLength(0);
    expect(selectVisiblePosts(main)).toBe(visible);

    // Posts in the active channel append and update the filtered view.
    store.applyPosts({ headSeq: 1361, posts: [makePost(1361, { channel: "main" })] });
    flush();
    const after = store.getState();
    const visibleAfter = selectVisiblePosts(after);
    expect(visibleAfter).not.toBe(visible);
    expect(visibleAfter).toHaveLength(1);
    expect(visibleAfter[0]?.seq).toBe(1361);
    expect(selectVisiblePosts(after)).toBe(visibleAfter);

    // Posts in another channel do not invalidate the filtered view? They create
    // a new PostList wrapper so the filter recomputes only on flush; result is
    // still memoized for repeated reads of the same state.
    store.applyPosts({ headSeq: 1362, posts: [makePost(1362, { channel: "wave15" })] });
    flush();
    const after2 = store.getState();
    expect(selectVisiblePosts(after2)).toHaveLength(1);
    expect(selectVisiblePosts(after2)).toBe(selectVisiblePosts(after2));
  });

  it("commits asynchronously via the default timeout scheduler", async () => {
    const store = createWatchStore({ batchMs: 5, useRaf: false });
    store.applySnapshot(makeSwarm(2));
    expect(store.getState().posts.items).toHaveLength(0);
    await new Promise((resolve) => setTimeout(resolve, 25));
    expect(store.getState().posts.items).toHaveLength(2);
    store.dispose();
  });
});

describe("watchStore worker event rings", () => {
  it("caps worker_init and worker_events at MAX_WORKER_EVENTS while tracking total", () => {
    const { store, flush } = manualStore();
    store.applySnapshot(makeSwarm(2));
    flush();
    const many: WorkerEvent[] = [];
    for (let i = 0; i < 400; i += 1) many.push(workerEvent(i));

    store.applyWorkerInit({ worker: "knox", events: many });
    flush();
    let stream = selectWorkerStream(store.getState(), "knox");
    expect(stream?.events).toHaveLength(MAX_WORKER_EVENTS);
    expect(stream?.total).toBe(400);
    expect(stream?.events[0]?.text).toBe("event 100");
    expect(stream?.events[MAX_WORKER_EVENTS - 1]?.text).toBe("event 399");

    // Append events: ring trims oldest, total accumulates.
    const burst: WorkerEvent[] = [];
    for (let i = 400; i < 460; i += 1) burst.push(workerEvent(i));
    store.applyWorkerEvents({ worker: "knox", events: burst });
    flush();
    stream = selectWorkerStream(store.getState(), "knox");
    expect(stream?.events).toHaveLength(MAX_WORKER_EVENTS);
    expect(stream?.total).toBe(460);
    expect(stream?.events[0]?.text).toBe("event 160");
    expect(stream?.events[MAX_WORKER_EVENTS - 1]?.text).toBe("event 459");

    // Another worker stays isolated; empty updates are ignored.
    store.applyWorkerEvents({ worker: "vera", events: [workerEvent(0, "vera")] });
    flush();
    const state = store.getState();
    expect(selectWorkerEvents(state, "knox")).toHaveLength(MAX_WORKER_EVENTS);
    expect(selectWorkerEvents(state, "vera")).toHaveLength(1);
    expect(selectWorkerEvents(state, "nobody")).toEqual([]);
    const versionBefore = selectWorkerStream(state, "knox")?.version ?? 0;
    store.applyWorkerEvents({ worker: "knox", events: [] });
    flush();
    expect(selectWorkerStream(store.getState(), "knox")?.version).toBe(versionBefore);

    // Selected worker events selector is a stable reference.
    store.selectWorker("knox");
    const s2 = store.getState();
    const ev = selectStreamEvents(s2);
    expect(ev).toHaveLength(MAX_WORKER_EVENTS);
    expect(selectStreamEvents(s2)).toBe(ev);
  });

  it("isolates bursts per worker and coalesces them into one flush", () => {
    const { store, pending, flush } = manualStore();
    store.applySnapshot(makeSwarm(2));
    flush();
    let notifications = 0;
    store.subscribe(() => {
      notifications += 1;
    });
    for (let i = 0; i < 40; i += 1) {
      store.applyWorkerEvents({ worker: "knox", events: [workerEvent(i, "knox")] });
      store.applyWorkerEvents({ worker: "vera", events: [workerEvent(i, "vera")] });
    }
    expect(pending()).toBe(1);
    flush();
    expect(notifications).toBe(1);
    const s = store.getState();
    expect(selectWorkerEvents(s, "knox")).toHaveLength(40);
    expect(selectWorkerEvents(s, "vera")).toHaveLength(40);
    const knoxStream = selectWorkerStream(s, "knox");
    // Unrelated worker stream ref is stable for the next unrelated flush.
    store.applyWorkerEvents({ worker: "vera", events: [workerEvent(99, "vera")] });
    flush();
    expect(selectWorkerStream(store.getState(), "knox")).toBe(knoxStream);
  });
});

describe("watchStore UI actions, applyEvent, swarm reset", () => {
  it("handles worker selection, focusWorker, right pane tabs and channel filter", () => {
    const { store } = manualStore();
    store.setBoot({ defaultWorker: "orion", operator: { name: "op", role: "owner" }, version: "1" });
    expect(store.getState().selectedWorker).toBe("orion");
    expect(store.getState().operator?.name).toBe("op");

    store.setRightTab("files");
    expect(store.getState().ui.rightTab).toBe("files");
    store.setRightPaneOpen(false);
    expect(store.getState().ui.rightPaneOpen).toBe(false);

    // Clicking a worker in WorkersPane selects it and brings Stream tab back.
    store.focusWorker("vera");
    const s = store.getState();
    expect(s.selectedWorker).toBe("vera");
    expect(s.ui.rightTab).toBe("stream");
    expect(s.ui.rightPaneOpen).toBe(true);

    store.selectWorker("orion");
    expect(store.getState().selectedWorker).toBe("orion");
    store.setActiveChannel("main");
    expect(store.getState().ui.activeChannel).toBe("main");
    store.setActiveChannel("");
    expect(store.getState().ui.activeChannel).toBe("*");
    store.setWorkersShowKilled(true);
    expect(selectWorkersShowKilled(store.getState())).toBe(true);
  });

  it("routes generic applyEvent for every SSE event type and status", () => {
    const { store, flush } = manualStore();
    const swarm = makeSwarm(2);
    store.applyEvent("snapshot", swarm);
    flush();
    expect(store.getState().posts.items).toHaveLength(2);

    store.applyEvent("posts", { headSeq: 3, posts: [makePost(3)] });
    flush();
    expect(store.getState().headSeq).toBe(3);

    store.applyEvent("meta", makeMeta(swarm));
    flush();
    expect(store.getState().title).toBe("Test Swarm");

    store.applyEvent("worker_init", { worker: "orion", events: [workerEvent(0, "orion")] });
    store.applyEvent("worker_events", { worker: "orion", events: [workerEvent(1, "orion")] });
    flush();
    expect(selectWorkerEvents(store.getState(), "orion")).toHaveLength(2);

    store.applyEvent("open", null);
    expect(selectConnection(store.getState())).toBe("connected");
    store.applyEvent("error", "socket dropped");
    expect(selectConnection(store.getState())).toBe("disconnected");
    expect(store.getState().connectionReason).toBe("socket dropped");
    store.setConnection("reconnecting", "retry 1");
    expect(store.getState().connection).toBe("reconnecting");

    store.applyEvent("unknown-event", {});
    store.applyEvent("posts", { posts: "not-an-array" });
    flush();
    expect(store.getState().posts.items).toHaveLength(3);
  });

  it("clears data and worker streams on resetSwarm and on swarm switch", () => {
    const { store, flush } = manualStore();
    store.applySnapshot(makeSwarm(5));
    store.applyWorkerInit({ worker: "orion", events: [workerEvent(0, "orion")] });
    flush();
    expect(selectWorkerStream(store.getState(), "orion")).toBeDefined();

    // Same-swarm snapshot (reconnect) keeps worker streams.
    store.applySnapshot(makeSwarm(6));
    flush();
    expect(store.getState().posts.items).toHaveLength(6);
    expect(selectWorkerStream(store.getState(), "orion")).toBeDefined();

    // Swarm switch clears worker streams and reselects the default worker.
    const other = makeSwarm(4, {
      id: "sw-other",
      title: "Other Swarm",
      workers: [makeWorker("nova", { state: "working" })],
    });
    store.applySnapshot(other);
    flush();
    const s = store.getState();
    expect(s.swarmId).toBe("sw-other");
    expect(s.title).toBe("Other Swarm");
    expect(s.posts.items).toHaveLength(4);
    expect(s.workerStreams).toEqual({});
    expect(s.selectedWorker).toBe("nova");

    store.resetSwarm();
    const empty = store.getState();
    expect(empty.swarmId).toBe("");
    expect(empty.posts.items).toEqual([]);
    expect(empty.workers).toEqual([]);
    expect(empty.selectedWorker).toBe("");
    expect(empty.workerStreams).toEqual({});
    expect(empty.ui.activeChannel).toBe("*");
  });
});

describe("store + React hooks", () => {
  it("createStore skips no-op updates and select memoizes per state", () => {
    const store = createStore({ a: 1, b: 2 });
    let notifications = 0;
    store.subscribe(() => {
      notifications += 1;
    });
    store.setState((prev) => prev);
    expect(notifications).toBe(0);
    store.setState({ a: 2, b: 2 });
    expect(notifications).toBe(1);
    const selector = (s: { a: number; b: number }) => s.a;
    expect(store.select(selector)).toBe(2);
    expect(store.select(selector)).toBe(2);
  });

  it("useStore/useWatchStore render selected slices via useSyncExternalStore", () => {
    const custom = createStore({ count: 7, other: 0 });
    function Counter() {
      const count = useStore(custom, (s) => s.count);
      return createElement("span", null, String(count));
    }
    expect(renderToString(createElement(Counter))).toBe("<span>7</span>");

    const { store, flush } = manualStore();
    store.applySnapshot(makeSwarm(2, { title: "SSR Swarm" }));
    flush();
    // Global singleton starts empty; use the isolated store for SSR via useStore.
    function Title() {
      const title = useStore(store, (s: WatchState) => s.title);
      return createElement("h1", null, title);
    }
    expect(renderToString(createElement(Title))).toBe("<h1>SSR Swarm</h1>");
    function GlobalTitle() {
      const title = useWatchStore((s) => s.title);
      return createElement("h1", null, title || "empty");
    }
    expect(renderToString(createElement(GlobalTitle))).toBe("<h1>empty</h1>");
    expect(watchStore.getState().title).toBe("");
  });
});

describe("review fixes (#1388/#1390)", () => {
  it("publishes immutable snapshot arrays per flush so memo/useMemo deps fire", () => {
    const { store, flush } = manualStore();
    store.applySnapshot(makeSwarm(3));
    store.applyWorkerInit({ worker: "knox", events: [workerEvent(0, "knox")] });
    flush();

    const s1 = store.getState();
    const items1 = s1.posts.items;
    const events1 = selectWorkerEvents(s1, "knox");
    const stream1 = selectWorkerStream(s1, "knox");
    expect(stream1?.version).toBe(1);

    store.applyPosts({ headSeq: 4, posts: [makePost(4)] });
    store.applyWorkerEvents({ worker: "knox", events: [workerEvent(1, "knox")] });
    flush();

    const s2 = store.getState();
    expect(s2.posts.items).not.toBe(items1);
    expect(s2.posts.version).toBe(s1.posts.version + 1);
    expect(items1).toHaveLength(3); // old snapshot not mutated
    expect(s2.posts.items).toHaveLength(4);
    const events2 = selectWorkerEvents(s2, "knox");
    expect(events2).not.toBe(events1);
    expect(events1).toHaveLength(1); // old worker snapshot not mutated
    expect(events2).toHaveLength(2);
    expect(selectWorkerStream(s2, "knox")?.version).toBe(2);

    // A second flush with no post/worker changes keeps the same published refs.
    store.setActiveChannel("main");
    const s3 = store.getState();
    expect(s3.posts.items).toBe(s2.posts.items);
    expect(selectWorkerEvents(s3, "knox")).toBe(events2);
  });

  it("resolveSelectorSnapshot recomputes when the selector identity changes on the same state", () => {
    const state = { a: 1, b: 2 };
    const selA = (s: { a: number; b: number }) => s.a;
    const selB = (s: { a: number; b: number }) => s.b;
    const r1 = resolveSelectorSnapshot(null, state, selA);
    expect(r1.value).toBe(1);
    // Same state + same selector -> cache hit.
    const r2 = resolveSelectorSnapshot(r1.cache, state, selA);
    expect(r2.value).toBe(1);
    expect(r2.cache).toBe(r1.cache);
    // Same state + different selector -> recompute (no stale cached value).
    const r3 = resolveSelectorSnapshot(r1.cache, state, selB);
    expect(r3.value).toBe(2);
    // Equal value reuses previous reference for referential stability.
    const objSel = (s: { a: number; b: number }) => ({ sum: s.a + s.b });
    const o1 = resolveSelectorSnapshot(null, state, objSel);
    const o2 = resolveSelectorSnapshot(o1.cache, state, objSel);
    expect(o2.value).toBe(o1.value);
    const other = resolveSelectorSnapshot(
      o1.cache,
      { a: 1, b: 2 },
      objSel,
      (x, y) => x.sum === y.sum,
    );
    expect(other.value).toBe(o1.value);
  });

  it("validates selectedWorker against workers on snapshot/meta and falls back", () => {
    const { store, flush } = manualStore();
    store.setBoot({ defaultWorker: "booty", operator: { name: "op", role: "owner" }, version: "2.0" });
    // Before workers load, boot default is selected.
    expect(store.getState().selectedWorker).toBe("booty");

    const swarm = makeSwarm(1, {
      workers: [
        makeWorker("a", { state: "waiting" }),
        makeWorker("b", { state: "working" }),
        makeWorker("c", { state: "killed" }),
      ],
    });
    store.applySnapshot(swarm);
    flush();
    // boot default not in workers -> first live worker.
    expect(store.getState().selectedWorker).toBe("a");

    store.selectWorker("b");
    expect(store.getState().selectedWorker).toBe("b");
    // Meta removes b -> fallback to first live (a).
    store.applyMeta({ ...makeMeta(swarm), workers: [makeWorker("a", { state: "waiting" }), makeWorker("c", { state: "killed" })] });
    flush();
    expect(store.getState().selectedWorker).toBe("a");

    // A valid current selection is preserved when another worker joins...
    store.applyMeta({ ...makeMeta(swarm), workers: [makeWorker("booty", { state: "waiting" }), makeWorker("a")] });
    flush();
    expect(store.getState().selectedWorker).toBe("a");
    // ...but once it vanishes, the boot default is preferred over first-live.
    store.applyMeta({ ...makeMeta(swarm), workers: [makeWorker("booty", { state: "waiting" })] });
    flush();
    expect(store.getState().selectedWorker).toBe("booty");

    // Selected worker killed/removed on same-swarm snapshot -> fallback.
    store.selectWorker("booty");
    store.applySnapshot({ ...swarm, workers: [makeWorker("z", { state: "working" })] });
    flush();
    expect(store.getState().selectedWorker).toBe("z");
  });

  it("drops stale-epoch and pre-snapshot events via epoch gate + handlersFor", () => {
    const { store, flush } = manualStore();
    // Fresh store accepts events; resetSwarm()/beginSwarmEpoch() arm the gate.
    store.applySnapshot(makeSwarm(2));
    flush();
    expect(store.getState().posts.items).toHaveLength(2);
    store.resetSwarm();
    expect(store.getState().posts.items).toHaveLength(0);
    store.applyPosts({ headSeq: 5, posts: [makePost(1)] });
    store.applyWorkerEvents({ worker: "knox", events: [workerEvent(0, "knox")] });
    flush();
    expect(store.getState().posts.items).toHaveLength(0);
    expect(selectWorkerEvents(store.getState(), "knox")).toHaveLength(0);

    const epoch1 = store.getEpoch();
    const oldHandlers = store.handlersFor(epoch1);
    oldHandlers.onSnapshot!(makeSwarm(5));
    flush();
    expect(store.getState().posts.items).toHaveLength(5);
    expect(selectAwaitingSnapshot(store.getState())).toBe(false);

    // Swarm switch: bump epoch + clear data; old handlers are now stale.
    store.resetSwarm();
    expect(store.getEpoch()).toBe(epoch1 + 1);
    expect(selectAwaitingSnapshot(store.getState())).toBe(true);
    expect(store.getState().posts.items).toHaveLength(0);

    oldHandlers.onSnapshot!(makeSwarm(5));
    oldHandlers.onPosts!({ headSeq: 6, posts: [makePost(6)] });
    oldHandlers.onMeta!(makeMeta(makeSwarm(5)));
    oldHandlers.onWorkerInit!({ worker: "knox", events: [workerEvent(0, "knox")] });
    oldHandlers.onWorkerEvents!({ worker: "knox", events: [workerEvent(1, "knox")] });
    flush();
    expect(store.getState().posts.items).toHaveLength(0);
    expect(selectWorkerEvents(store.getState(), "knox")).toHaveLength(0);

    // New epoch handlers: non-snapshot events before snapshot are still dropped.
    const epoch2 = store.getEpoch();
    const newHandlers = store.handlersFor(epoch2);
    newHandlers.onPosts!({ headSeq: 3, posts: [makePost(3)] });
    flush();
    expect(store.getState().posts.items).toHaveLength(0);
    newHandlers.onSnapshot!(makeSwarm(5));
    flush();
    expect(store.getState().posts.items).toHaveLength(5);
    newHandlers.onPosts!({ headSeq: 6, posts: [makePost(6)] });
    flush();
    expect(store.getState().posts.items).toHaveLength(6);

    // beginSwarmEpoch also gates without clearing existing data.
    store.beginSwarmEpoch();
    const epoch3 = store.getEpoch();
    expect(epoch3).toBe(epoch2 + 1);
    newHandlers.onPosts!({ headSeq: 7, posts: [makePost(7)] });
    flush();
    expect(store.getState().posts.items).toHaveLength(6); // old handlers dropped
    const h3 = store.handlersFor(epoch3);
    h3.onPosts!({ headSeq: 7, posts: [makePost(7)] });
    flush();
    expect(store.getState().posts.items).toHaveLength(6); // awaiting snapshot
    h3.onSnapshot!(makeSwarm(6));
    flush();
    expect(store.getState().posts.items).toHaveLength(6);
    expect(selectAwaitingSnapshot(store.getState())).toBe(false);
  });

  it("merges reconnect snapshots by seq, keeping newer buffered posts", () => {
    const { store, flush } = manualStore();
    store.applySnapshot(makeSwarm(10));
    flush();
    expect(store.getState().headSeq).toBe(10);

    // Newer posts arrive and are flushed.
    store.applyPosts({ headSeq: 12, posts: [makePost(11), makePost(12)] });
    flush();
    expect(store.getState().posts.items).toHaveLength(12);

    // Reconnect snapshot captured at headSeq 11 (older than buffered 12):
    // post 12 must survive; snapshot authoritative for <= 11.
    const older = makeSwarm(11, {
      posts: Array.from({ length: 11 }, (_, i) => makePost(i + 1, { text: `reconnect #${i + 1}` })),
    });
    store.applySnapshot(older);
    flush();
    let s = store.getState();
    expect(s.posts.items).toHaveLength(12);
    expect(s.posts.items.map((p) => p.seq)).toEqual([1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12]);
    expect(s.posts.items[0]?.text).toBe("reconnect #1");
    expect(s.headSeq).toBe(12);
    expect(s.posts.counts["wave15"]).toBe(12);

    // Even staler snapshot (headSeq 5) must not drop buffered 6..12.
    store.applySnapshot(makeSwarm(5));
    flush();
    s = store.getState();
    expect(s.posts.items).toHaveLength(12);
    expect(s.headSeq).toBe(12);

    // Swarm switch replaces posts (no cross-swarm merge).
    store.applySnapshot(makeSwarm(3, { id: "sw-new", title: "New" }));
    flush();
    s = store.getState();
    expect(s.posts.items).toHaveLength(3);
    expect(s.headSeq).toBe(3);
    expect(s.swarmId).toBe("sw-new");
  });
});
describe("auto-rebinding handlers (App watchStreamHandlers wiring)", () => {
  it("drops stale events after resetSwarm until a new connection opens, then rebinds", () => {
    const { store, flush } = manualStore();
    const h = store.handlers;
    // Initial connection opens -> binds to epoch 0; snapshot accepted.
    h.onStatus?.(true);
    h.onSnapshot!(makeSwarm(2));
    flush();
    expect(store.getState().posts.items).toHaveLength(2);
    expect(selectConnection(store.getState())).toBe("connected");

    // Swarm switch: reset arms gate + bumps epoch; old connection events drop.
    store.resetSwarm();
    h.onPosts!({ headSeq: 3, posts: [makePost(3)] });
    h.onSnapshot!(makeSwarm(2));
    flush();
    expect(store.getState().posts.items).toHaveLength(0);
    expect(store.getState().awaitingSnapshot).toBe(true);

    // New connection opens -> handlers rebind to current epoch -> snapshot + events accepted.
    h.onStatus?.(true);
    h.onSnapshot!(makeSwarm(2));
    h.onPosts!({ headSeq: 3, posts: [makePost(3)] });
    flush();
    expect(store.getState().posts.items).toHaveLength(3);
    expect(store.getState().awaitingSnapshot).toBe(false);

    // Strict bindHandlers(epoch) stays bound even across connection opens.
    const epoch = store.getEpoch();
    const strict = store.bindHandlers();
    expect(strict).toBeDefined();
    store.resetSwarm();
    strict.onStatus?.(true);
    strict.onSnapshot!(makeSwarm(2));
    flush();
    expect(store.getState().posts.items).toHaveLength(0);
    const fresh = store.bindHandlers(store.getEpoch());
    fresh.onSnapshot!(makeSwarm(2));
    flush();
    expect(store.getState().posts.items).toHaveLength(2);
    expect(store.getEpoch()).toBe(epoch + 1);
  });
});
describe("split-stream worker-only SSE (snapshot=0) ordering", () => {
  it("accepts worker_init/worker_events from a current-epoch worker stream before the board snapshot and keeps them across it", () => {
    const { store, flush } = manualStore();
    expect(store.getState().awaitingSnapshot).toBe(true);
    const epoch = store.getEpoch();
    const board = store.handlersFor(epoch);
    const worker = store.handlersFor(epoch);

    // Worker-only stream (snapshot=0) opens first and delivers init + events.
    worker.onStatus?.(true);
    worker.onWorkerInit!({ worker: "knox", events: [workerEvent(0, "knox")] });
    worker.onWorkerEvents!({ worker: "knox", events: [workerEvent(1, "knox")] });
    // Unbound handlers are still gated pre-snapshot; explicit-epoch worker stream is not.
    store.applyWorkerInit({ worker: "vera", events: [workerEvent(0, "vera")] });
    flush();
    expect(selectWorkerEvents(store.getState(), "knox").map((e) => e.text)).toEqual([
      "event 0",
      "event 1",
    ]);
    expect(selectWorkerEvents(store.getState(), "vera")).toHaveLength(0);
    expect(store.getState().posts.items).toHaveLength(0);
    expect(store.getState().awaitingSnapshot).toBe(true);

    // Board stream snapshot arrives: opens gate and keeps the pre-snapshot worker drafts.
    board.onSnapshot!(makeSwarm(2));
    board.onPosts!({ headSeq: 3, posts: [makePost(3)] });
    flush();
    const s = store.getState();
    expect(s.awaitingSnapshot).toBe(false);
    expect(s.posts.items.map((p) => p.seq)).toEqual([1, 2, 3]);
    expect(selectWorkerEvents(s, "knox")).toHaveLength(2);
    expect(selectWorkerStream(s, "knox")?.total).toBe(2);

    // Later live worker events append normally.
    worker.onWorkerEvents!({ worker: "knox", events: [workerEvent(2, "knox")] });
    flush();
    expect(selectWorkerEvents(store.getState(), "knox")).toHaveLength(3);
  });

  it("drops old-epoch worker stream events after resetSwarm and clears drafts on direct swarm switch", () => {
    const { store, flush } = manualStore();
    const epoch0 = store.getEpoch();
    const oldWorker = store.handlersFor(epoch0);
    oldWorker.onSnapshot!(makeSwarm(2));
    oldWorker.onWorkerInit!({ worker: "knox", events: [workerEvent(0, "knox")] });
    flush();
    expect(selectWorkerEvents(store.getState(), "knox")).toHaveLength(1);

    // Direct swarm switch without reset (same epoch) clears old worker drafts.
    oldWorker.onSnapshot!(makeSwarm(1, { id: "sw-other", workers: [makeWorker("nova")] }));
    flush();
    expect(store.getState().swarmId).toBe("sw-other");
    expect(store.getState().workerStreams).toEqual({});

    // resetSwarm: old-epoch worker events are dropped; new-epoch pre-snapshot events survive.
    store.resetSwarm();
    const epoch1 = store.getEpoch();
    expect(epoch1).toBe(epoch0 + 1);
    oldWorker.onWorkerInit!({ worker: "knox", events: [workerEvent(9, "knox")] });
    oldWorker.onWorkerEvents!({ worker: "knox", events: [workerEvent(10, "knox")] });
    flush();
    expect(selectWorkerEvents(store.getState(), "knox")).toHaveLength(0);

    const newWorker = store.handlersFor(epoch1);
    newWorker.onWorkerInit!({ worker: "knox", events: [workerEvent(20, "knox")] });
    flush();
    expect(selectWorkerEvents(store.getState(), "knox")).toHaveLength(1);
    const newBoard = store.handlersFor(epoch1);
    newBoard.onSnapshot!(makeSwarm(2, { id: "sw-fresh" }));
    flush();
    expect(store.getState().posts.items).toHaveLength(2);
    expect(selectWorkerEvents(store.getState(), "knox").map((e) => e.text)).toEqual(["event 20"]);
  });
});
describe("workerHandlersFor (split-stream worker-only stream)", () => {
  it("applies only worker events for its epoch and ignores board frames/status", () => {
    const { store, flush } = manualStore();
    const epoch0 = store.getEpoch();
    const board = store.handlersFor(epoch0);
    const worker = store.workerHandlersFor(epoch0);

    // Board snapshot opens the gate.
    board.onSnapshot!(makeSwarm(2));
    flush();
    const postsBefore = store.getState().posts;
    const titleBefore = store.getState().title;

    // Worker-only stream: worker events accepted; board frames/status ignored.
    worker.onPosts!({ headSeq: 99, posts: [makePost(99)] });
    worker.onMeta!({ ...makeMeta(makeSwarm(2)), title: "ignored" });
    worker.onSnapshot!(makeSwarm(5, { title: "ignored snapshot" }));
    worker.onStatus?.(false, "worker stream hiccup");
    worker.onWorkerInit!({ worker: "knox", events: [workerEvent(0, "knox")] });
    worker.onWorkerEvents!({ worker: "knox", events: [workerEvent(1, "knox")] });
    flush();
    const s = store.getState();
    expect(selectWorkerEvents(s, "knox")).toHaveLength(2);
    expect(s.posts).toBe(postsBefore);
    expect(s.posts.items).toHaveLength(2);
    expect(s.title).toBe(titleBefore);
    expect(s.connection).toBe("idle");

    // Old epoch worker handlers are dropped after reset.
    store.resetSwarm();
    worker.onWorkerInit!({ worker: "knox", events: [workerEvent(5, "knox")] });
    worker.onWorkerEvents!({ worker: "knox", events: [workerEvent(6, "knox")] });
    flush();
    expect(selectWorkerEvents(store.getState(), "knox")).toHaveLength(0);

    // New epoch worker stream: pre-snapshot events accepted and kept across board snapshot.
    const epoch1 = store.getEpoch();
    const w1 = store.workerHandlersFor(epoch1);
    w1.onWorkerInit!({ worker: "knox", events: [workerEvent(7, "knox")] });
    flush();
    expect(selectWorkerEvents(store.getState(), "knox")).toHaveLength(1);
    const b1 = store.handlersFor(epoch1);
    b1.onSnapshot!(makeSwarm(3, { id: "sw-other" }));
    flush();
    expect(store.getState().posts.items).toHaveLength(3);
    expect(selectWorkerEvents(store.getState(), "knox").map((e) => e.text)).toEqual(["event 7"]);
  });
});
describe("vdom audit fixes (#1588)", () => {
  it("resetSwarm resets activeChannel to * but keeps other UI prefs", () => {
    const { store, flush } = manualStore();
    store.applySnapshot(makeSwarm(3));
    flush();
    store.setActiveChannel("wave15");
    store.setRightTab("files");
    store.setWorkersShowKilled(true);
    expect(store.getState().ui.activeChannel).toBe("wave15");
    store.resetSwarm();
    const ui = store.getState().ui;
    expect(ui.activeChannel).toBe("*");
    expect(ui.rightTab).toBe("files");
    expect(ui.workersShowKilled).toBe(true);
    expect(ui.rightPaneOpen).toBe(true);
  });

  it("validates activeChannel against new channels on snapshot (swarm switch)", () => {
    const { store, flush } = manualStore();
    const swarmA = makeSwarm(3, { channels: [{ name: "main" }, { name: "wave15" }] });
    store.applySnapshot(swarmA);
    flush();
    store.setActiveChannel("wave15");
    expect(selectVisiblePosts(store.getState())).toHaveLength(3);

    // Swarm B lacks wave15 -> activeChannel resets to * so board isn't empty.
    const swarmB = makeSwarm(4, {
      id: "sw-b",
      title: "B",
      channels: [{ name: "main" }],
      posts: [makePost(1, { channel: "main" }), makePost(2, { channel: "main" })],
    });
    store.applySnapshot(swarmB);
    flush();
    expect(store.getState().ui.activeChannel).toBe("*");
    expect(selectVisiblePosts(store.getState())).toHaveLength(2);

    // Swarm C has wave15 again: selecting wave15 then switching to a swarm that
    // also has wave15 keeps the channel selection.
    store.setActiveChannel("wave15");
    store.applySnapshot(makeSwarm(2, { id: "sw-c", title: "C", channels: [{ name: "main" }, { name: "wave15" }] }));
    flush();
    expect(store.getState().ui.activeChannel).toBe("wave15");

    // Missing channel in new snapshot resets to *.
    store.applySnapshot(makeSwarm(1, { id: "sw-d", title: "D", channels: [{ name: "other" }] }));
    flush();
    expect(store.getState().ui.activeChannel).toBe("*");
  });

  it("keeps selector caches independent across store instances", () => {
    const a = manualStore();
    const b = manualStore();
    a.store.applySnapshot(makeSwarm(4, { channels: [{ name: "main" }, { name: "wave15" }] }));
    a.flush();
    b.store.applySnapshot(makeSwarm(2, {
      id: "sw-b",
      channels: [{ name: "main" }],
      posts: [makePost(1, { channel: "main" }), makePost(2, { channel: "main" })],
      workers: [makeWorker("solo", { state: "working" })],
    }));
    b.flush();
    a.store.setActiveChannel("wave15");
    b.store.setActiveChannel("main");

    const sa = a.store.getState();
    const sb = b.store.getState();
    const va1 = selectVisiblePosts(sa);
    const vb1 = selectVisiblePosts(sb);
    expect(va1).toHaveLength(4);
    expect(vb1).toHaveLength(2);
    // Alternating stores does not evict/mutate each other's memoized results.
    expect(selectVisiblePosts(sa)).toBe(va1);
    expect(selectVisiblePosts(sb)).toBe(vb1);
    expect(selectVisiblePosts(sa)).toBe(va1);
    expect(selectLiveWorkers(sa)).toBe(selectLiveWorkers(sa));
    expect(selectLiveWorkers(sb).map((w) => w.name)).toEqual(["solo"]);
    expect(selectSelectedWorkerInfo(sa)).toBe(selectSelectedWorkerInfo(sa));
    expect(selectSelectedWorkerInfo(sb)?.name).toBe("solo");
  });

  it("applyWorkerInit on reconnect: identical init is a no-op; changed init replaces tail/total", () => {
    const { store, flush, pending } = manualStore();
    store.applySnapshot(makeSwarm(2));
    flush();
    store.applyWorkerInit({ worker: "knox", events: [workerEvent(0, "knox"), workerEvent(1, "knox")] });
    flush();
    const v1 = selectWorkerStream(store.getState(), "knox")?.version ?? 0;
    const e1 = selectWorkerEvents(store.getState(), "knox");
    expect(v1).toBe(1);
    expect(selectWorkerStream(store.getState(), "knox")?.total).toBe(2);

    // Reconnect delivers a byte-identical worker_init (new objects): no flush,
    // no version bump, no new events array.
    store.applyWorkerInit({
      worker: "knox",
      events: [workerEvent(0, "knox"), workerEvent(1, "knox")],
    });
    expect(pending()).toBe(0);
    flush();
    const s2 = store.getState();
    expect(selectWorkerStream(s2, "knox")?.version).toBe(v1);
    expect(selectWorkerStream(s2, "knox")?.total).toBe(2);
    expect(selectWorkerEvents(s2, "knox")).toBe(e1);

    // Grow the stream, then reconnect with the authoritative backend tail:
    // events and total update with one version bump.
    for (let i = 2; i < 6; i += 1) {
      store.applyWorkerEvents({ worker: "knox", events: [workerEvent(i, "knox")] });
    }
    flush();
    const s2b = store.getState();
    expect(selectWorkerStream(s2b, "knox")?.total).toBe(6);
    const v2 = selectWorkerStream(s2b, "knox")?.version ?? 0;
    store.applyWorkerInit({ worker: "knox", events: [workerEvent(4, "knox"), workerEvent(5, "knox")] });
    flush();
    const s3 = store.getState();
    expect(selectWorkerStream(s3, "knox")?.version).toBe(v2 + 1);
    expect(selectWorkerStream(s3, "knox")?.total).toBe(2);
    expect(selectWorkerEvents(s3, "knox").map((e) => e.text)).toEqual(["event 4", "event 5"]);
  });
});
