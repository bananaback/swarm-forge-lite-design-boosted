import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";
import { EventCard } from "../../src/components/stream/EventCard";
import {
  createWatchStore,
  selectWorkerEvents,
  selectWorkerStream,
} from "../../src/state/watchStore";
import { makeSwarm, makeWorker } from "./helpers";

function seeded() {
  const store = createWatchStore({ useRaf: false, batchMs: 0 });
  store.applySnapshot(makeSwarm(0, { workers: [makeWorker("nova", { state: "working" })] }));
  store.flushNow();
  return store;
}

describe("live streaming event coalescing", () => {
  it("merges delta chunks into one live card per type/step without ring inflation", () => {
    const store = seeded();
    const events = [];
    for (let i = 0; i < 200; i += 1) {
      events.push({ type: "reasoning_delta", turn: 1, step: 1, text: "r" });
      events.push({ type: "assistant_delta", turn: 1, step: 1, text: "a" });
    }
    store.handlersFor().onWorkerEvents({ worker: "nova", events });
    store.flushNow();
    const list = selectWorkerEvents(store.getState(), "nova");
    expect(list.map((e) => e.type)).toEqual(["reasoning_delta", "assistant_delta"]);
    expect(list[0]?.text).toBe("r".repeat(200));
    expect(list[1]?.text).toBe("a".repeat(200));
    expect(selectWorkerStream(store.getState(), "nova")?.events.length).toBe(2);
  });

  it("committed thinking/text supersede drafts and never duplicate content", () => {
    const store = seeded();
    const h = store.handlersFor();
    h.onWorkerEvents({
      worker: "nova",
      events: [
        { type: "reasoning_delta", turn: 1, step: 1, text: "plan" },
        { type: "assistant_delta", turn: 1, step: 1, text: "hel" },
      ],
    });
    store.flushNow();
    h.onWorkerEvents({
      worker: "nova",
      events: [
        { type: "thinking", turn: 1, step: 1, text: "plan" },
        { type: "text", turn: 1, step: 1, text: "hello" },
      ],
    });
    store.flushNow();
    const list = selectWorkerEvents(store.getState(), "nova");
    expect(list.map((e) => e.type)).toEqual(["thinking", "text"]);
    expect(list.map((e) => e.text)).toEqual(["plan", "hello"]);
  });

  it("drops orphaned drafts on step_end/final/error and coalesces init tails", () => {
    const store = seeded();
    const h = store.handlersFor();
    h.onWorkerEvents({
      worker: "nova",
      events: [
        { type: "reasoning_delta", turn: 2, step: 1, text: "partial" },
        { type: "status", phase: "step_end", turn: 2, step: 1 },
      ],
    });
    h.onWorkerEvents({
      worker: "nova",
      events: [{ type: "assistant_delta", turn: 2, step: 2, text: "orphan" }, { type: "error", error: "boom" }],
    });
    store.flushNow();
    expect(selectWorkerEvents(store.getState(), "nova").some((e) => String(e.type).endsWith("_delta"))).toBe(false);

    h.onWorkerInit({
      worker: "nova",
      events: [
        { type: "reasoning_delta", turn: 3, step: 1, text: "old" },
        { type: "thinking", turn: 3, step: 1, text: "old" },
        { type: "assistant_delta", turn: 3, step: 1, text: "new" },
      ],
    });
    store.flushNow();
    const list = selectWorkerEvents(store.getState(), "nova");
    expect(list.filter((e) => String(e.type).endsWith("_delta")).map((e) => e.text)).toEqual(["new"]);
  });

  it("EventCard renders a live streaming card kind and text", () => {
    const html = renderToStaticMarkup(
      createElement(EventCard, {
        event: { type: "assistant_delta", turn: 1, step: 1, text: "hello live" },
        workerColor: "#fff",
      }),
    );
    expect(html).toContain("streaming");
    expect(html).toContain("hello live");
    expect(html).toContain("assistant_delta");
  });

  it("keeps the last two stream cards layout-visible for commit auto-follow", () => {
    const css = readFileSync(
      new URL("../../src/components/stream/stream.css", import.meta.url),
      "utf8",
    );
    expect(css).toMatch(
      /\.stream-list\s*>\s*\.ev:nth-last-child\(-n\s*\+\s*2\)\s*\{[^}]*content-visibility:\s*visible/s,
    );
  });
});
