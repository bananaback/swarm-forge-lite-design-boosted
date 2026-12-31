import { describe, expect, it } from "vitest";
import {
  bytes,
  fmtBytes,
  fmtCacheHit,
  fmtCountdown,
  fmtElapsed,
  fmtTime,
  fmtTok,
  fmtTtft,
  oneLine,
  truncate,
} from "../../src/lib/format";

describe("format helpers", () => {
  it("fmtTime formats valid timestamps as HH:MM:SS and blanks invalid/empty input", () => {
    const out = fmtTime("2026-01-02T03:04:05Z");
    expect(out).toMatch(/^\d{2}:\d{2}:\d{2}$/);
    expect(fmtTime(null)).toBe("");
    expect(fmtTime(undefined)).toBe("");
    expect(fmtTime("")).toBe("");
    expect(fmtTime("not-a-date")).toBe("");
  });

  it("fmtTok compacts token counts at 1k and 1M boundaries", () => {
    expect(fmtTok(0)).toBe("0");
    expect(fmtTok(null)).toBe("0");
    expect(fmtTok(undefined)).toBe("0");
    expect(fmtTok(999)).toBe("999");
    expect(fmtTok(1000)).toBe("1.0k");
    expect(fmtTok(1234)).toBe("1.2k");
    expect(fmtTok(999_999)).toBe("1000.0k");
    expect(fmtTok(1_000_000)).toBe("1.0M");
    expect(fmtTok(3_450_000)).toBe("3.5M");
  });

  it("fmtTtft formats ms vs seconds and blanks missing/NaN", () => {
    expect(fmtTtft(850)).toBe("850ms");
    expect(fmtTtft(0)).toBe("0ms");
    expect(fmtTtft(1000)).toBe("1.0s");
    expect(fmtTtft(1250)).toBe("1.3s");
    expect(fmtTtft(null)).toBe("");
    expect(fmtTtft(undefined)).toBe("");
    expect(fmtTtft(Number.NaN)).toBe("");
  });

  it("fmtCountdown renders seconds/minutes relative to a fixed now", () => {
    const now = Date.parse("2026-01-01T00:00:00.000Z");
    expect(fmtCountdown("2026-01-01T00:00:45.000Z", now)).toBe("in 45s");
    expect(fmtCountdown("2026-01-01T00:02:05.000Z", now)).toBe("in 2m 05s");
    // Past due clamps to zero.
    expect(fmtCountdown("2025-12-31T23:59:00.000Z", now)).toBe("in 0s");
    expect(fmtCountdown(null, now)).toBe("timer");
    expect(fmtCountdown("bad-date", now)).toBe("timer");
  });

  it("fmtElapsed renders seconds/minutes relative to a fixed now", () => {
    const now = Date.parse("2026-01-01T00:02:05.000Z");
    expect(fmtElapsed("2026-01-01T00:02:05.000Z", now)).toBe("0s");
    expect(fmtElapsed("2026-01-01T00:01:20.000Z", now)).toBe("45s");
    expect(fmtElapsed("2026-01-01T00:00:00.000Z", now)).toBe("2m 05s");
    // Future timestamps clamp to zero.
    expect(fmtElapsed("2026-01-01T00:05:00.000Z", now)).toBe("0s");
    expect(fmtElapsed(null, now)).toBe("");
    expect(fmtElapsed("bad-date", now)).toBe("");
  });

  it("fmtCacheHit uses cacheRead/(input+cacheRead+cacheWrite) and blanks missing denominators", () => {
    expect(fmtCacheHit({ inputTokens: 100, cacheReadTokens: 50 })).toBe("33%");
    expect(fmtCacheHit({ inputTokens: 100, cacheReadTokens: 100 })).toBe("50%");
    expect(fmtCacheHit({ inputTokens: 0, cacheReadTokens: 100 })).toBe("100%");
    expect(fmtCacheHit({ inputTokens: 100, cacheReadTokens: 0 })).toBe("0%");
    expect(fmtCacheHit({ inputTokens: 0, cacheReadTokens: 0 })).toBe("");
    expect(fmtCacheHit({})).toBe("");
    expect(fmtCacheHit(null)).toBe("");
    expect(fmtCacheHit(undefined)).toBe("");
    // Retried steps omit cacheReadTokens: derive from total/input/output when possible,
    // otherwise show unknown ("—") rather than a misleading 0%.
    expect(fmtCacheHit({ inputTokens: 4452, outputTokens: 1383, totalTokens: 397643 })).toBe("99%");
    expect(fmtCacheHit({ inputTokens: 100, cacheReadTokens: null, outputTokens: 20, totalTokens: 220 })).toBe("50%");
    expect(fmtCacheHit({ inputTokens: 100 })).toBe("—");
    expect(fmtCacheHit({ inputTokens: 100, cacheReadTokens: null })).toBe("—");
    expect(fmtCacheHit({ inputTokens: 0, cacheReadTokens: null })).toBe("");
    expect(fmtCacheHit({ inputTokens: 100, totalTokens: 80 })).toBe("—");
    // dsh parity: cacheWriteTokens is part of the prompt denominator; derive read net of write.
    expect(fmtCacheHit({ inputTokens: 100, cacheReadTokens: 100, cacheWriteTokens: 100 })).toBe("33%");
    expect(fmtCacheHit({ inputTokens: 100, cacheReadTokens: 0, cacheWriteTokens: 100 })).toBe("0%");
    expect(fmtCacheHit({ inputTokens: 100, cacheWriteTokens: 100 })).toBe("—");
    expect(fmtCacheHit({ inputTokens: 100, outputTokens: 20, totalTokens: 320, cacheWriteTokens: 100 })).toBe("33%");
    // Retried steps zero dropped cache buckets while totalTokens still includes cached tokens.
    expect(fmtCacheHit({ inputTokens: 4452, outputTokens: 1383, totalTokens: 397643, cacheReadTokens: 0, cacheWriteTokens: 0 })).toBe("99%");
    expect(fmtCacheHit({ inputTokens: 100, outputTokens: 20, totalTokens: 120, cacheReadTokens: 0, cacheWriteTokens: 0 })).toBe("0%");
    expect(fmtCacheHit({ inputTokens: 100, cacheReadTokens: 50, outputTokens: 10, totalTokens: 160 })).toBe("33%");
  });

  it("bytes formats B/KB/MB and blanks invalid input", () => {
    expect(bytes(0)).toBe("0 B");
    expect(bytes(12)).toBe("12 B");
    expect(bytes(1023)).toBe("1023 B");
    expect(bytes(1024)).toBe("1.0 KB");
    expect(bytes(1400)).toBe("1.4 KB");
    expect(bytes(346 * 1024)).toBe("346.0 KB");
    expect(bytes(2.5 * 1024 * 1024)).toBe("2.5 MB");
    expect(bytes(null)).toBe("");
    expect(bytes(undefined)).toBe("");
    expect(bytes(Number.NaN)).toBe("");
    expect(fmtBytes).toBe(bytes);
  });

  it("truncate and oneLine keep labels compact and safe", () => {
    expect(truncate("hello", 0)).toBe("");
    expect(truncate("hello", 5)).toBe("hello");
    expect(truncate("hello world", 8)).toBe("hello w…");
    expect(truncate("", 5)).toBe("");
    expect(oneLine("  a\n\t b   c  ")).toBe("a b c");
    expect(oneLine("a\nb\nc", 3)).toBe("a …");
    expect(oneLine(null)).toBe("");
    expect(oneLine(undefined, 4)).toBe("");
    expect(oneLine(12345)).toBe("12345");
  });
});
