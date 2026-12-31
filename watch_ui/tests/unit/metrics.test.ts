import { describe, expect, it } from "vitest";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { MetricsPanel, sampleFor, smoothPath } from "../../src/components/metrics/MetricsPanel";
import { makeWorker } from "./helpers";

describe("MetricsPanel", () => {
  it("smoothPath draws smooth cubic curves and handles gaps", () => {
    expect(smoothPath([])).toBe("");
    expect(smoothPath([null, null])).toBe("");
    expect(smoothPath([100])).toMatch(/^M/);
    expect(smoothPath([100, 50, 80])).toMatch(/^M.* C/);
    expect(smoothPath([100, null, 50])).toMatch(/^M.* C/);
  });

  it("sampleFor derives cache hit and carries forward missing values", () => {
    const working = makeWorker("metrics-sample", {
      state: "working",
      tokPerSec: 123.4,
      ttftMs: 456,
      usage: { inputTokens: 100, cacheReadTokens: 300 },
    });
    const s = sampleFor(working);
    expect(s).toEqual([123.4, 456, 75]);
    const idle = makeWorker("metrics-sample", { state: "waiting" });
    expect(sampleFor(idle, s)).toEqual(s);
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
      createElement(MetricsPanel, { workers, onClose: () => {} }),
    );
    expect(html).toContain('class="mo"');
    expect(html).toContain("metrics-live");
    expect(html).not.toContain("metrics-dead");
    expect(html).toContain("321");
    expect(html).toContain("456ms");
    expect(html).toContain("50%");
    expect((html.match(/class="mc"/g) ?? []).length).toBe(1);
    expect((html.match(/class="mr"/g) ?? []).length).toBe(3);
    expect((html.match(/<svg/g) ?? []).length).toBe(3);
    expect(html).toContain(" C");
  });
});
