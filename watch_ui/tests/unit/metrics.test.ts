import { describe, expect, it } from "vitest";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { MetricsPanel, localUsageSummary, orderWorkers, smoothPath } from "../../src/components/metrics/MetricsPanel";
import { makeWorker } from "./helpers";

describe("MetricsPanel", () => {
  it("smoothPath draws smooth cubic curves and handles gaps", () => {
    expect(smoothPath([])).toBe("");
    expect(smoothPath([null, null])).toBe("");
    expect(smoothPath([100])).toMatch(/^M/);
    expect(smoothPath([100, 50, 80])).toMatch(/^M.* C/);
    expect(smoothPath([100, null, 50])).toMatch(/^M.* C/);
  });

  it("renders a grid card per live worker with three smooth metric charts", () => {
    const workers = [
      makeWorker("metrics-live", {
        state: "working",
        tokPerSec: 321,
        ttftMs: 456,
        usage: { inputTokens: 100, cacheReadTokens: 100 },
      }),
      makeWorker("metrics-dead", { state: "killed" }),
    ];
    const html = renderToStaticMarkup(
      createElement(MetricsPanel, { workers }),
    );
    expect(html).toContain('class="mo"');
    expect(html).toContain("metrics-live");
    expect(html).toContain('data-state="working"');
    expect(html).toContain("worker");
    expect(html).not.toContain("metrics-dead");
    expect((html.match(/class="mc"/g) ?? []).length).toBe(1);
    expect((html.match(/class="mr"/g) ?? []).length).toBe(3);
    expect((html.match(/<svg/g) ?? []).length).toBe(3);
  });

  it("shows working count, room totals, context bar, and turn usage stats", () => {
    const workers = [
      makeWorker("metrics-busy", {
        state: "working",
        usage: { inputTokens: 50_000, cacheReadTokens: 50_000, outputTokens: 250, totalTokens: 100_250 },
      }),
      makeWorker("metrics-idle", { state: "waiting", usage: { inputTokens: 10, cacheReadTokens: 20 } }),
    ];
    const html = renderToStaticMarkup(createElement(MetricsPanel, { workers }));
    expect(html).toContain("1 working");
    expect(html).toContain("1 idle");
    expect(html).toContain("Σ 100.3k total");
    expect(html).toContain('class="cb"');
    expect(html).toContain('class="cu"');
    expect(html).toContain("100.0k / 1.0M · 10%");
    expect(html).toContain("<span>total</span>");
    expect(html).toContain("<span>output</span>");
    expect(html).toContain("<span>cached</span>");
    expect(html).toContain("<span>turn in</span>");
  });

  it("derives usage summary from dshStats stepMetrics and turnUsage", () => {
    const w = makeWorker("summary", {
      dshStats: {
        turn: 7,
        turnUsage: { inputTokens: 100, cacheReadTokens: 300, cacheWriteTokens: 100, outputTokens: 50, totalTokens: 550 },
        stepMetrics: [
          { usage: { inputTokens: 40, cacheReadTokens: 80, cacheWriteTokens: 10 } },
        ],
      },
    });
    expect(localUsageSummary(w)).toEqual({
      turn: 7,
      totalTokens: 550,
      outputTokens: 50,
      cacheReadTokens: 300,
      turnInputTokens: 500,
      contextTokens: 130,
    });
  });
});

describe("metrics ordering", () => {
  it("starts active first by recency and keeps existing slots stable", () => {
    const w = (name: string, state: string, lastSeenSeq = 0) =>
      makeWorker(name, { state, lastSeenSeq, currentRunStartedAt: lastSeenSeq ? new Date(lastSeenSeq * 1000).toISOString() : null });
    const initial = [w("zed", "waiting", 1), w("amy", "waiting", 9), w("bob", "working", 5)];
    expect(orderWorkers(initial, [])).toEqual(["bob", "amy", "zed"]);
    // Metric/recency updates do not reorder existing slots.
    const tick = [w("bob", "working", 99), w("zed", "waiting", 50), w("amy", "waiting", 2)];
    expect(orderWorkers(tick, ["bob", "amy", "zed"])).toEqual(["bob", "amy", "zed"]);
    // Newly active worker joins active block without disturbing existing active order.
    const cActive = [w("bob", "working", 99), w("zed", "working", 50), w("amy", "waiting", 2)];
    expect(orderWorkers(cActive, ["bob", "amy", "zed"])).toEqual(["bob", "zed", "amy"]);
  });
});
