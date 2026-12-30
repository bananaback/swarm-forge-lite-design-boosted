import { describe, expect, it } from "vitest";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { App } from "../../src/App";
import { watchStore } from "../../src/state/watchStore";
import type { WorkerEvent } from "../../src/types";
import { makePost, makeSwarm, makeWorker } from "./helpers";

function seedSwarm(): void {
  watchStore.resetSwarm();
  watchStore.setBoot({
    defaultWorker: "vera",
    operator: { name: "operator", role: "owner" },
    version: "2.0",
  });
  watchStore.applySnapshot(
    makeSwarm(2, { id: "sw-live", workers: [makeWorker("vera", { state: "working" })] }),
  );
  watchStore.flushNow();
}

describe("App <-> StreamPanel live worker event wiring", () => {
  it("renders live worker_events delivered through epoch-bound handlers in the zero-prop StreamPanel", () => {
    seedSwarm();
    const before = renderToStaticMarkup(createElement(App));
    expect(before).toContain("post #2");
    expect(before).not.toContain("LIVE-EVENT-42");

    const epoch = watchStore.getEpoch();
    const handlers = watchStore.handlersFor(epoch);
    const event: WorkerEvent = {
      type: "text",
      ts: new Date(1_700_000_100_000).toISOString(),
      text: "LIVE-EVENT-42",
    };
    handlers.onWorkerEvents({ worker: "vera", events: [event] });
    watchStore.flushNow();

    // App renders <StreamPanel /> with no event props; the panel subscribes to
    // the store's WorkerStream wrapper so the new event appears immediately.
    const after = renderToStaticMarkup(createElement(App));
    expect(after).toContain("LIVE-EVENT-42");
  });

  it("rejects stale events from the previous epoch after resetSwarm and accepts the new epoch snapshot", () => {
    watchStore.resetSwarm();
    const epochA = watchStore.getEpoch();
    const handlersA = watchStore.handlersFor(epochA);
    const swarmA = makeSwarm(2, { id: "sw-a", workers: [makeWorker("vera")] });
    handlersA.onSnapshot(swarmA);
    watchStore.flushNow();
    expect(watchStore.getState().swarmId).toBe("sw-a");
    expect(watchStore.getState().posts.items).toHaveLength(2);

    // Swarm switch: resetSwarm bumps the epoch; old-epoch handlers must be dropped.
    watchStore.resetSwarm();
    const epochB = watchStore.getEpoch();
    expect(epochB).toBeGreaterThan(epochA);

    handlersA.onSnapshot(swarmA);
    handlersA.onPosts({ headSeq: 99, posts: [makePost(99)] });
    handlersA.onWorkerEvents({
      worker: "vera",
      events: [{ type: "text", text: "STALE-OLD-EPOCH" }],
    });
    // Direct epoch-bound applyPosts (the path handleSendPost uses) must also
    // drop a late response from the previous swarm.
    watchStore.applyPosts({ headSeq: 99, posts: [makePost(99)] }, epochA);
    watchStore.flushNow();

    const stale = watchStore.getState();
    expect(stale.swarmId).toBe("");
    expect(stale.posts.items).toHaveLength(0);
    expect(stale.workerStreams.vera).toBeUndefined();

    const handlersB = watchStore.handlersFor(epochB);
    const swarmB = makeSwarm(1, { id: "sw-b", workers: [makeWorker("vera")] });
    handlersB.onSnapshot(swarmB);
    handlersB.onWorkerEvents({
      worker: "vera",
      events: [{ type: "text", text: "FRESH-NEW-EPOCH" }],
    });
    watchStore.flushNow();

    const fresh = watchStore.getState();
    expect(fresh.swarmId).toBe("sw-b");
    expect(fresh.posts.items).toHaveLength(1);
    expect(fresh.workerStreams.vera?.events.map((e) => e.text)).toContain("FRESH-NEW-EPOCH");
  });

  it("windows the initial board to the latest 200 posts with a Load older control", () => {
    watchStore.resetSwarm();
    watchStore.setBoot({
      defaultWorker: "vera",
      operator: { name: "operator", role: "owner" },
      version: "2.0",
    });
    watchStore.applySnapshot(
      makeSwarm(450, { id: "sw-window", workers: [makeWorker("vera", { state: "working" })] }),
    );
    watchStore.flushNow();

    const html = renderToStaticMarkup(createElement(App));
    expect((html.match(/<article/g) ?? []).length).toBe(200);
    expect(html).toContain("post #450");
    expect(html).not.toContain("post #1 ");
    expect(html).toContain("Load 200 older (250 hidden)");
  });
});
