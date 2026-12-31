/**
 * Small display formatters shared by the Swarm Taskboard UI.
 * Pure functions; safe on undefined/null/NaN inputs. No locale-dependent
 * number formatting beyond the 24h clock used by the old dashboard.
 */

export interface UsageLike {
  inputTokens?: number | null;
  outputTokens?: number | null;
  totalTokens?: number | null;
  cacheReadTokens?: number | null;
  cacheWriteTokens?: number | null;
}

/** 24h HH:MM:SS in local time; "" for empty/invalid input. */
export function fmtTime(iso?: string | number | null): string {
  if (iso === null || iso === undefined || iso === "") return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleTimeString([], {
    hour12: false,
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

/** Compact token count: 999, 1.2k, 3.4M. */
export function fmtTok(n?: number | null): string {
  if (!n || !Number.isFinite(n)) return "0";
  if (n >= 1e6) return `${(n / 1e6).toFixed(1)}M`;
  if (n >= 1e3) return `${(n / 1e3).toFixed(1)}k`;
  return String(n);
}

/** Time-to-first-token: 850ms, 1.2s. */
export function fmtTtft(ms?: number | null): string {
  if (ms === null || ms === undefined || !Number.isFinite(ms)) return "";
  if (ms >= 1000) return `${(ms / 1000).toFixed(1)}s`;
  return `${Math.round(ms)}ms`;
}

/** Countdown to an ISO timestamp: "in 45s", "in 2m 05s". */
export function fmtCountdown(iso?: string | null, nowMs: number = Date.now()): string {
  if (!iso) return "timer";
  const ms = new Date(iso).getTime();
  if (Number.isNaN(ms)) return "timer";
  const sec = Math.max(0, Math.ceil((ms - nowMs) / 1000));
  if (sec < 60) return `in ${sec}s`;
  const m = Math.floor(sec / 60);
  const s = String(sec % 60).padStart(2, "0");
  return `in ${m}m ${s}s`;
}

/** Elapsed duration since an ISO timestamp: "45s", "2m 05s". */
export function fmtElapsed(iso?: string | null, nowMs: number = Date.now()): string {
  if (!iso) return "";
  const ms = new Date(iso).getTime();
  if (Number.isNaN(ms)) return "";
  const sec = Math.max(0, Math.floor((nowMs - ms) / 1000));
  if (sec < 60) return `${sec}s`;
  const m = Math.floor(sec / 60);
  const s = String(sec % 60).padStart(2, "0");
  return `${m}m ${s}s`;
}

/**
 * Cache-hit percentage from a worker usage object.
 * dsh parity formula: cacheReadTokens / (inputTokens + cacheReadTokens + cacheWriteTokens).
 * Retried steps intentionally omit cacheReadTokens/cacheWriteTokens; when
 * totalTokens is present derive cached read as total-input-output-cacheWrite,
 * otherwise show "—" (unknown) instead of a misleading 0%. Returns "" when no denominator.
 */
export function fmtCacheHit(u?: UsageLike | null): string {
  if (!u) return "";
  const num = (v: unknown): number | null => {
    if (v === null || v === undefined || v === "") return null;
    const n = Number(v);
    return Number.isFinite(n) ? n : null;
  };
  const input = Math.max(0, num(u.inputTokens) ?? 0);
  const cacheWrite = Math.max(0, num(u.cacheWriteTokens) ?? 0);
  let cacheRead = num(u.cacheReadTokens);
  const total = num(u.totalTokens);
  if (total !== null && total > 0) {
    // Retried steps may zero out omitted cache buckets while totalTokens still
    // includes cached prompt tokens; trust the larger derived cached count.
    const derived = total - input - Math.max(0, num(u.outputTokens) ?? 0) - cacheWrite;
    if (derived >= 0 && (cacheRead === null || derived > cacheRead)) cacheRead = derived;
  }
  if (cacheRead !== null) cacheRead = Math.max(0, cacheRead);
  if (cacheRead === null) return input > 0 || cacheWrite > 0 ? "—" : "";
  const denom = input + cacheRead + cacheWrite;
  if (denom <= 0) return "";
  return `${Math.round((cacheRead / denom) * 100)}%`;
}

/** Human-friendly byte size: "12 B", "1.4 KB", "346.2 KB", "2.1 MB". */
export function bytes(n?: number | null): string {
  if (n === null || n === undefined || !Number.isFinite(n)) return "";
  const v = Number(n);
  if (v < 1024) return `${v} B`;
  if (v < 1024 * 1024) return `${(v / 1024).toFixed(1)} KB`;
  return `${(v / 1024 / 1024).toFixed(1)} MB`;
}

/** Back-compat alias matching the old dashboard helper name. */
export const fmtBytes = bytes;

/** Trim a one-line text preview to max chars with an ellipsis. */
export function truncate(text: string, max: number): string {
  if (max <= 0) return "";
  if (text.length <= max) return text;
  return `${text.slice(0, Math.max(0, max - 1))}…`;
}

/** Collapse whitespace/newlines for compact one-line labels. */
export function oneLine(text: unknown, max = 0): string {
  const s = String(text ?? "").replace(/\s+/g, " ").trim();
  if (max > 0 && s.length > max) return truncate(s, max);
  return s;
}
