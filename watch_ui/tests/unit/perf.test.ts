/**
 * Central performance regression gates for watch_ui (tess).
 *
 * Budgets come from watch_ui/CONTRACT.md and the operator perf wave:
 *  - 1,360-post snapshot: store snapshot apply + flush < 100 ms
 *  - post burst (1,000 posts / 200 SSE batches): append + one flush < 100 ms,
 *    in-place array append (no per-post array clone), one notification
 *  - worker event ring (1,000 events, cap 300): < 100 ms, bounded memory
 *  - channel selector: cold filter < 50 ms, cached hit < 1 ms (same ref)
 *  - docMarkdown (346 KB-class / 824-row doc): cold render < 80 ms, cached
 *    hit < 1 ms (also covered by tests/unit/docMarkdown.test.ts)
 */
import { describe, expect, it } from "vitest";
import type { Post, WorkerEvent } from "../../src/types";
import {
  createWatchStore,
  selectVisiblePosts,
  type WatchStore,
} from "../../src/state/watchStore";
import {
  clearDocMarkdownCache,
  docMarkdownCacheStats,
  renderDocMarkdown,
  renderDocMarkdownUncached,
} from "../../src/lib/docMarkdown";
import { buildLargeMarkdown, makePost, makeSwarm } from "./helpers";

function manualStore(maxWorkerEvents?: number): { store: WatchStore; flush: () => void } {
  const scheduled: Array<() => void> = [];
  const store = createWatchStore({
    maxWorkerEvents,
    scheduler: (flush) => {
      scheduled.push(flush);
    },
  });
  return {
    store,
    flush: () => {
      const callbacks = scheduled.splice(0, scheduled.length);
      for (const cb of callbacks) cb();
    },
  };
}

function ev(i: number, worker = "knox"): WorkerEvent {
  return { type: "text", ts: new Date(1_700_000_000_000 + i).toISOString(), text: `e${i}`, worker };
}

describe("perf regression gates: watch store", () => {
  it("applies a 1,360-post snapshot + flush under 100 ms", () => {
    const { store, flush } = manualStore();
    const swarm = makeSwarm(1360);
    const t0 = performance.now();
    store.applySnapshot(swarm);
    flush();
    const elapsed = performance.now() - t0;
    const s = store.getState();
    expect(s.posts.items).toHaveLength(1360);
    expect(s.headSeq).toBe(1360);
    expect(s.posts.counts["wave15"]).toBe(1360);
    expect(elapsed).toBeLessThan(100);
  });

  it("appends a 1,000-post burst (200 batches) with one COW publish + one notification under 100 ms", () => {
    const { store, flush } = manualStore();
    store.applySnapshot(makeSwarm(1360));
    flush();
    const before = store.getState();
    const itemsRef = before.posts.items;
    const versionBefore = before.posts.version;
    let notifications = 0;
    store.subscribe(() => {
      notifications += 1;
    });

    // Keep the timed region pure store work: assert invariants with plain
    // booleans (vitest expect() overhead inside a 200-iteration loop was the
    // source of a load-induced flake) and report once after the flush.
    let cowViolations = 0;
    let stateViolations = 0;
    let versionViolations = 0;
    const t0 = performance.now();
    for (let batch = 0; batch < 200; batch += 1) {
      const base = 1361 + batch * 5;
      const posts: Post[] = [];
      for (let j = 0; j < 5; j += 1) posts.push(makePost(base + j));
      store.applyPosts({ headSeq: base + 4, posts });
      // Published snapshot array stays untouched during the burst; committed state/version
      // do not change until flush (copy-on-write once per burst, not per post).
      const mid = store.getState();
      if (mid.posts.items !== itemsRef || itemsRef.length !== 1360) cowViolations += 1;
      if (mid !== before) stateViolations += 1;
      if (mid.posts.version !== versionBefore) versionViolations += 1;
    }
    flush();
    const elapsed = performance.now() - t0;
    expect(cowViolations).toBe(0);
    expect(stateViolations).toBe(0);
    expect(versionViolations).toBe(0);
    expect(notifications).toBe(1);
    const after = store.getState();
    expect(after.posts.items).not.toBe(itemsRef); // COW publish (one copy for the burst)
    expect(itemsRef).toHaveLength(1360); // earlier published snapshot immutable
    expect(after.posts.items).toHaveLength(2360);
    expect(after.posts.items[1360]?.seq).toBe(1361);
    expect(after.posts.items[2359]?.seq).toBe(2360);
    expect(after.headSeq).toBe(2360);
    expect(after.posts.version).toBe(versionBefore + 1);
    expect(after.posts.counts["wave15"]).toBe(2360);
    expect(elapsed).toBeLessThan(100);
  });

  it("caps a 1,000-event worker ring at 300 events under 100 ms with cumulative total", () => {
    const { store, flush } = manualStore(300);
    store.applySnapshot(makeSwarm(1));
    flush();
    const t0 = performance.now();
    for (let batch = 0; batch < 100; batch += 1) {
      const events: WorkerEvent[] = [];
      for (let j = 0; j < 10; j += 1) events.push(ev(batch * 10 + j));
      if (batch === 0) store.applyWorkerInit({ worker: "knox", events });
      else store.applyWorkerEvents({ worker: "knox", events });
    }
    flush();
    const elapsed = performance.now() - t0;
    const stream = store.getState().workerStreams["knox"];
    expect(stream).toBeDefined();
    expect(stream?.events).toHaveLength(300);
    expect(stream?.events[0]?.text).toBe("e700");
    expect(stream?.events[299]?.text).toBe("e999");
    expect(stream?.total).toBe(1000);
    expect(elapsed).toBeLessThan(100);
  });

  it("keeps channel filtering cold < 50 ms and cached hit < 1 ms (same reference)", () => {
    const { store, flush } = manualStore();
    const posts = Array.from({ length: 1360 }, (_, i) =>
      makePost(i + 1, { channel: i % 2 === 0 ? "main" : "wave15" }),
    );
    store.applySnapshot(makeSwarm(1360, { posts }));
    flush();
    store.setActiveChannel("main");
    const state = store.getState();
    const t0 = performance.now();
    const visible = selectVisiblePosts(state);
    const coldMs = performance.now() - t0;
    expect(visible.length).toBeGreaterThan(400);
    expect(visible.every((p) => p.channel === "main")).toBe(true);
    expect(coldMs).toBeLessThan(50);

    const h0 = performance.now();
    let mismatches = 0;
    for (let i = 0; i < 1000; i += 1) {
      if (selectVisiblePosts(state) !== visible) mismatches += 1;
    }
    const cachedMs = performance.now() - h0;
    expect(mismatches).toBe(0);
    // ~1000 cached hits; budget 25ms tolerates CI/audit CPU load (avg < 0.025 ms)
    expect(cachedMs).toBeLessThan(25);
    expect(selectVisiblePosts(state)).toBe(visible);
  });
});

describe("perf regression gates: docMarkdown", () => {
  it("renders the 824-row benchmark doc cold < 80 ms and cached hit < 1 ms", () => {
    clearDocMarkdownCache();
    const markdown = buildLargeMarkdown(824);
    expect(markdown.length).toBeGreaterThan(100_000);
    expect(markdown.split("\n").length).toBeGreaterThan(900);

    // Median-of-3 / min-of-N sampling tolerates transient audit-wave CPU
    // preemption while still catching a real regression (argus uses the same
    // policy in docMarkdown.test.ts).
    const coldSamples: number[] = [];
    let html = "";
    for (let i = 0; i < 3; i += 1) {
      const t0 = performance.now();
      html = renderDocMarkdownUncached(markdown);
      coldSamples.push(performance.now() - t0);
    }
    const coldMin = Math.min(...coldSamples);
    const coldMedian = coldSamples.sort((a, b) => a - b)[1] ?? coldMin;
    expect(html).toContain("<table>");
    expect(html).toContain("<thead>");
    expect(html).toContain("<strong>bold</strong>");
    expect((html.match(/<tr>/g) ?? []).length).toBeGreaterThanOrEqual(824);
    expect(coldMin).toBeLessThan(80);
    expect(coldMedian).toBeLessThan(120);

    // Cache path: miss then hit keyed by path:mtimeMs:size.
    const key = { path: "/docs/MASTER_LIST.md", mtimeMs: 1_700_000_000_000, size: markdown.length };
    const missSamples: number[] = [];
    let missHtml = "";
    for (let i = 0; i < 3; i += 1) {
      clearDocMarkdownCache();
      const m0 = performance.now();
      missHtml = renderDocMarkdown(markdown, key);
      missSamples.push(performance.now() - m0);
    }
    expect(missHtml).toBe(html);
    expect(Math.min(...missSamples)).toBeLessThan(80);

    const hitSamples: number[] = [];
    let hitHtml = "";
    for (let i = 0; i < 10; i += 1) {
      const h0 = performance.now();
      hitHtml = renderDocMarkdown(markdown, key);
      hitSamples.push(performance.now() - h0);
    }
    expect(hitHtml).toBe(html);
    const hitMin = Math.min(...hitSamples);
    const hitAvg = hitSamples.reduce((a, b) => a + b, 0) / hitSamples.length;
    expect(hitMin).toBeLessThan(1);
    expect(hitAvg).toBeLessThan(2);

    const stats = docMarkdownCacheStats();
    expect(stats.entries).toBe(1);
    expect(stats.hits).toBe(10);
    // clearDocMarkdownCache() resets counters, so only the last miss is counted.
    expect(stats.misses).toBe(1);
    clearDocMarkdownCache();
  });
});
