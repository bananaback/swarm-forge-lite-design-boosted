/**
 * SSR render checks for the main watch_ui components (tess).
 *
 * Vitest runs in a Node environment (no jsdom dependency), so these tests
 * render components with react-dom/server against the real store/props to
 * catch hook-order crashes, missing props and windowing regressions.
 */
import { beforeEach, describe, expect, it } from "vitest";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { StreamPanel } from "../../src/components/stream/StreamPanel";
import { Composer } from "../../src/components/board/Composer";
import { Taskboard } from "../../src/components/board/Taskboard";
import { watchStore } from "../../src/state/watchStore";
import type { ChannelInfo, Post, WorkerEvent, WorkerInfo } from "../../src/types";
import { makeChannel, makePost, makeSwarm, makeWorker } from "./helpers";

const noopSend = async () => ({ ok: true });
const noopPrompt = async () => ({ prompt: "" });

function seedStore(workers: WorkerInfo[], posts: Post[]): void {
  watchStore.resetSwarm();
  watchStore.setBoot({
    defaultWorker: workers[0]?.name ?? "vera",
    operator: { name: "operator", role: "owner" },
    version: "2.0",
  });
  watchStore.applySnapshot(makeSwarm(posts.length, { id: "sw-render", posts, workers }));
  watchStore.flushNow();
}

describe("component SSR render (hooks + props sanity)", () => {
  beforeEach(() => {
    watchStore.resetSwarm();
  });

  it("StreamPanel renders selected worker header/metrics and live worker events", () => {
    const workers = [
      makeWorker("vera", {
        state: "working",
        role: "Verify",
        usage: { inputTokens: 1000, cacheReadTokens: 500, totalTokens: 1500 },
        ttftMs: 420,
        tokPerSec: 12.5,
      }),
      makeWorker("orion", { state: "waiting", role: "Lead" }),
    ];
    seedStore(workers, [makePost(1)]);
    const before = renderToStaticMarkup(createElement(StreamPanel));
    expect(before).toContain("vera");
    expect(before).toContain("mock-model");
    expect(before).toContain("33% cache");
    expect(before).toContain("1.5k tok");

    const handlers = watchStore.handlersFor(watchStore.getEpoch());
    const event: WorkerEvent = {
      type: "text",
      ts: new Date(1_700_000_100_000).toISOString(),
      turn: 1,
      step: 1,
      text: "SSR-STREAM-EVENT-77",
    };
    handlers.onWorkerEvents({ worker: "vera", events: [event] });
    watchStore.flushNow();
    const after = renderToStaticMarkup(createElement(StreamPanel));
    expect(after).toContain("SSR-STREAM-EVENT-77");
  });

  it("Composer renders compact chat box with embedded emoji and send only", () => {
    const channels: ChannelInfo[] = [makeChannel("main"), makeChannel("wave15")];
    const workers = [makeWorker("vera"), makeWorker("orion")];
    const html = renderToStaticMarkup(
      createElement(Composer, {
        channels,
        workers,
        operator: { name: "operator", role: "owner" },
        defaultChannel: "main",
        activeChannel: "wave15",
        onSend: noopSend,
      }),
    );
    expect(html).toContain("textarea");
    expect(html).not.toContain("<select");
    expect(html).not.toContain("compose-channel");
    expect(html).not.toContain("Attach images");
    expect(html).toContain('aria-label="Insert emoji"');
    const shell = html.indexOf('class="compose-input-shell"');
    const emoji = html.indexOf('aria-label="Insert emoji"');
    const actions = html.indexOf('class="compose-actions"');
    expect(shell).toBeGreaterThanOrEqual(0);
    expect(emoji).toBeGreaterThan(shell);
    expect(emoji).toBeLessThan(actions);
    expect(html).toMatch(/send/i);
  });

  it("Taskboard renders posts, channel selector, composer and header for a small board", () => {
    const posts = Array.from({ length: 5 }, (_, i) =>
      makePost(i + 1, { channel: i % 2 === 0 ? "main" : "wave15" }),
    );
    const channels: ChannelInfo[] = [makeChannel("main"), makeChannel("wave15")];
    const workers = [makeWorker("vera", { state: "working", role: "Verify" })];
    const html = renderToStaticMarkup(
      createElement(Taskboard, {
        swarmTitle: "Render Swarm",
        posts,
        postsVersion: 1,
        operator: { name: "operator", role: "owner" },
        workers,
        channels,
        activeChannel: "*",
        defaultChannel: "main",
        rightOpen: true,
        rightTab: "stream",
        onOpenTab: () => {},
        onSendPost: noopSend,
        onFetchPrompt: noopPrompt,
      }),
    );
    expect(html).toContain("Render Swarm");
    for (let i = 1; i <= 5; i += 1) {
      expect(html).toContain(`post #${i}`);
    }
    expect(html).toContain("textarea");
  });

  it("Taskboard windows large boards to the latest 200 posts with a Load older control", () => {
    const posts = Array.from({ length: 500 }, (_, i) => makePost(i + 1));
    const html = renderToStaticMarkup(
      createElement(Taskboard, {
        swarmTitle: "Big Board",
        posts,
        postsVersion: 1,
        operator: { name: "operator", role: "owner" },
        workers: [],
        channels: [makeChannel("wave15")],
        activeChannel: "*",
        defaultChannel: "wave15",
        rightOpen: false,
        rightTab: "stream",
        onOpenTab: () => {},
        onSendPost: noopSend,
        onFetchPrompt: noopPrompt,
      }),
    );
    // Latest 200 posts (301..500) render; older 300 stay hidden behind Load older.
    const cardCount = (html.match(/class="post"/g) ?? []).length;
    expect(cardCount).toBe(200);
    expect(html).toContain("post #500 message");
    expect(html).toContain("post #301 message");
    expect(html).not.toContain("post #300 message");
    expect(html).not.toContain("post #1 message");
    expect(html).toMatch(/Load \d+ older/i);
    expect(html).toContain("300 hidden");
    expect(html).toContain("Load 200 older");
  });

  it("Taskboard windows per active channel (filter first, then latest 200)", () => {
    const posts = Array.from({ length: 600 }, (_, i) =>
      makePost(i + 1, { channel: i % 2 === 0 ? "main" : "wave15" }),
    );
    const html = renderToStaticMarkup(
      createElement(Taskboard, {
        swarmTitle: "Filtered Big Board",
        posts,
        postsVersion: 1,
        operator: { name: "operator", role: "owner" },
        workers: [],
        channels: [makeChannel("main"), makeChannel("wave15")],
        activeChannel: "wave15",
        defaultChannel: "main",
        rightOpen: false,
        rightTab: "stream",
        onOpenTab: () => {},
        onSendPost: noopSend,
        onFetchPrompt: noopPrompt,
      }),
    );
    // wave15 has 300 posts (even seqs 2..600); latest 200 = 202..600.
    const cardCount = (html.match(/class="post"/g) ?? []).length;
    expect(cardCount).toBe(200);
    expect(html).toContain("post #600 message");
    expect(html).toContain("post #202 message");
    expect(html).not.toContain("post #200 message");
    expect(html).not.toContain("post #2 message");
    expect(html).toMatch(/Load \d+ older/i);
    expect(html).toContain("100 hidden");
    expect(html).toContain("Load 100 older");
  });

  it("Taskboard renders all posts and no Load older control for small boards", () => {
    const posts = Array.from({ length: 12 }, (_, i) => makePost(i + 1));
    const html = renderToStaticMarkup(
      createElement(Taskboard, {
        swarmTitle: "Small Board",
        posts,
        postsVersion: 1,
        operator: { name: "operator", role: "owner" },
        workers: [],
        channels: [makeChannel("wave15")],
        activeChannel: "*",
        defaultChannel: "wave15",
        rightOpen: false,
        rightTab: "stream",
        onOpenTab: () => {},
        onSendPost: noopSend,
        onFetchPrompt: noopPrompt,
      }),
    );
    expect((html.match(/class="post"/g) ?? []).length).toBe(12);
    expect(html).not.toMatch(/Load \d+ older/i);
    expect(html).not.toMatch(/\d+ hidden/);
    expect(html).not.toContain("board-older-btn");
  });

  it("Taskboard filters the visible board by active channel", () => {
    const posts = Array.from({ length: 6 }, (_, i) =>
      makePost(i + 1, { channel: i % 2 === 0 ? "main" : "wave15" }),
    );
    const html = renderToStaticMarkup(
      createElement(Taskboard, {
        swarmTitle: "Filter Swarm",
        posts,
        postsVersion: 1,
        operator: { name: "operator", role: "owner" },
        workers: [],
        channels: [makeChannel("main"), makeChannel("wave15")],
        activeChannel: "wave15",
        defaultChannel: "main",
        rightOpen: false,
        rightTab: "stream",
        onOpenTab: () => {},
        onSendPost: noopSend,
        onFetchPrompt: noopPrompt,
      }),
    );
    expect(html).toContain("post #2");
    expect(html).toContain("post #4");
    expect(html).toContain("post #6");
    expect(html).not.toContain("post #1");
    expect(html).not.toContain("post #3");
  });
});
