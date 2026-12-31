import { useEffect, useRef, useState } from "react";
import type { WorkerInfo } from "../../types";
import { fmtTok } from "../../lib/format";
import "./metrics.css";

export interface MetricsPanelProps {
  workers: WorkerInfo[];
}

type Sample = [number, number | null, number | null, number | null];

interface UsageSummary {
  turn?: number;
  totalTokens?: number;
  outputTokens?: number;
  cacheReadTokens?: number;
  turnInputTokens?: number;
  contextTokens?: number;
}

const DEFAULT_CONTEXT_WINDOW = 1_000_000;

function fmtBig(n?: number | null): string {
  if (n === null || n === undefined || !Number.isFinite(n)) return "—";
  if (n >= 1e9) return `${(n / 1e9).toFixed(1)}B`;
  if (n >= 1e6) return `${(n / 1e6).toFixed(1)}M`;
  if (n >= 1e3) return `${(n / 1e3).toFixed(1)}k`;
  return String(n);
}

function count(value: unknown): number {
  const n = Number(value);
  return Number.isFinite(n) && n > 0 ? n : 0;
}

/** Local fallback while /api/metrics summary is loading (or for SSR/tests). */
export function localUsageSummary(w: WorkerInfo): UsageSummary {
  const dsh = (w.dshStats || {}) as Record<string, unknown>;
  const raw = (dsh.turnUsage && typeof dsh.turnUsage === "object" ? dsh.turnUsage : w.usage) as
    | Record<string, unknown>
    | undefined;
  const u = raw || {};
  const input = count(u.inputTokens);
  const cacheRead = count(u.cacheReadTokens);
  const cacheWrite = count(u.cacheWriteTokens);
  const output = count(u.outputTokens);
  const turnInput = input + cacheRead + cacheWrite;
  let context = turnInput;
  const steps = Array.isArray(dsh.stepMetrics) ? dsh.stepMetrics : [];
  const last = steps.length ? (steps[steps.length - 1] as Record<string, unknown>) : undefined;
  const lastUsage = last && typeof last.usage === "object" ? (last.usage as Record<string, unknown>) : undefined;
  if (lastUsage) context = count(lastUsage.inputTokens) + count(lastUsage.cacheReadTokens) + count(lastUsage.cacheWriteTokens);
  return {
    turn: count(dsh.turn) || w.turnCount || 0,
    totalTokens: Math.max(count(u.totalTokens), turnInput + output),
    outputTokens: output,
    cacheReadTokens: cacheRead,
    turnInputTokens: turnInput,
    contextTokens: context,
  };
}

function scale(values: readonly (number | null)[], max = 0): [number, number] {
  let lo = Infinity;
  let hi = -Infinity;
  for (const v of values) {
    if (v === null) continue;
    if (v < lo) lo = v;
    if (v > hi) hi = v;
  }
  if (lo === Infinity) return [0, max || 1];
  if (lo === hi) {
    const d = Math.abs(lo) * 0.1 || 1;
    lo -= d;
    hi += d;
  } else {
    const d = (hi - lo) * 0.12;
    lo -= d;
    hi += d;
  }
  lo = Math.max(0, lo);
  if (max) {
    hi = Math.min(max, hi);
    if (hi <= lo) lo = Math.max(0, hi - 10);
  }
  return [lo, hi];
}

export function smoothPath(
  values: readonly (number | null)[],
  lo?: number,
  hi?: number,
): string {
  if (lo === undefined || hi === undefined) [lo, hi] = scale(values);
  const span = hi - lo || 1;
  const n = values.length - 1 || 1;
  let d = "";
  let px = 0;
  let py = 0;
  for (let i = 0; i < values.length; i += 1) {
    const v = values[i];
    if (v == null) continue;
    const x = Math.round(36 + (i / n) * 260);
    const y = Math.round(46 - ((v - lo) / span) * 42);
    if (!d) d = `M${x},${y}`;
    else {
      const mx = Math.round((px + x) / 2);
      d += ` C${mx},${py} ${mx},${y} ${x},${y}`;
    }
    px = x;
    py = y;
  }
  return d;
}

function fmt(k: 0 | 1 | 2, v: number | null): string {
  if (v === null) return "—";
  if (k === 1) {
    const s = v / 1000;
    return `${s.toFixed(s >= 10 ? 1 : 2)}s`;
  }
  return k === 2 ? (v >= 100 ? "100%" : `${v.toFixed(1)}%`) : `${Math.round(v)}`;
}

function tier(k: 0 | 1 | 2, v: number | null): string {
  if (v === null) return "";
  if (k === 0) return v >= 500 ? "max" : v >= 300 ? "god" : v >= 200 ? "good" : v >= 100 ? "base" : v >= 50 ? "low" : "bad";
  if (k === 1) return v <= 500 ? "max" : v <= 1000 ? "god" : v <= 2500 ? "good" : v <= 5000 ? "base" : v <= 15000 ? "low" : "bad";
  return v >= 99.9 ? "max" : v >= 99.5 ? "god" : v >= 99 ? "good" : v >= 98 ? "base" : v >= 97 ? "low" : "bad";
}

function age(ts: number): string {
  const s = Math.max(0, Math.round((Date.now() - ts) / 1000));
  return s < 60 ? `-${s}s` : s < 3600 ? `-${Math.round(s / 60)}m` : `-${Math.round(s / 3600)}h`;
}

export function orderWorkers(workers: WorkerInfo[], prev: string[]): string[] {
  const byName = new Map(workers.map((w) => [w.name, w]));
  const active = new Set(workers.filter((w) => w.state === "working").map((w) => w.name));
  const known = prev.filter((n) => byName.has(n));
  if (!known.length) {
    const rec = (w: WorkerInfo): number =>
      (Date.parse(w.currentRunStartedAt || "") || 0) + (Number(w.lastSeenSeq) || 0) * 1000;
    return [...workers]
      .sort((a, b) => {
        const aa = active.has(a.name) ? 0 : 1;
        const bb = active.has(b.name) ? 0 : 1;
        return aa - bb || rec(b) - rec(a) || a.name.localeCompare(b.name);
      })
      .map((w) => w.name);
  }
  const knownSet = new Set(known);
  const fresh = workers.filter((w) => !knownSet.has(w.name));
  const freshActive = fresh.filter((w) => active.has(w.name)).map((w) => w.name);
  const freshInactive = fresh
    .filter((w) => !active.has(w.name))
    .map((w) => w.name)
    .sort();
  return [
    ...known.filter((n) => active.has(n)),
    ...freshActive,
    ...known.filter((n) => !active.has(n)),
    ...freshInactive,
  ];
}

export function MetricsPanel({ workers }: MetricsPanelProps) {
  const [hist, setHist] = useState<Record<string, Sample[]>>({});
  const [stats, setStats] = useState<Record<string, UsageSummary>>({});
  const [windows, setWindows] = useState<Record<string, number>>({});
  const order = useRef<string[]>([]);
  useEffect(() => {
    let alive = 1;
    const load = (): void => {
      fetch("/api/metrics")
        .then((r) => r.json())
        .then((d) => {
          if (alive && d && d.workers) {
            setHist(d.workers as Record<string, Sample[]>);
            if (d.summary && typeof d.summary === "object") setStats(d.summary as Record<string, UsageSummary>);
          }
        })
        .catch(() => {});
    };
    load();
    const id = setInterval(load, 2000);
    return () => {
      alive = 0;
      clearInterval(id);
    };
  }, []);
  useEffect(() => {
    let alive = 1;
    fetch("/api/models")
      .then((r) => r.json())
      .then((d) => {
        if (!alive || !d || !Array.isArray(d.models)) return;
        const map: Record<string, number> = {};
        for (const m of d.models) {
          if (m && typeof m.id === "string" && typeof m.contextWindow === "number" && m.contextWindow > 0) {
            map[m.id] = m.contextWindow;
          }
        }
        setWindows(map);
      })
      .catch(() => {});
    return () => {
      alive = 0;
    };
  }, []);

  const list = workers.filter((w) => w.state !== "killed");
  const byName = new Map(list.map((w) => [w.name, w]));
  const names = orderWorkers(list, order.current);
  order.current = names;
  const sorted = names.map((n) => byName.get(n)).filter((w): w is WorkerInfo => !!w);
  const rows = ["", "ms", "%"];
  const tok = (n?: number | null): string => fmtBig(n);
  const cards = sorted.map((w) => {
    const sum = stats[w.name] ?? localUsageSummary(w);
    const modelKey = w.model.replace(/:.*$/, "");
    const win = windows[modelKey] ?? DEFAULT_CONTEXT_WINDOW;
    const ctx = sum.contextTokens ?? 0;
    const pct = win > 0 ? Math.min(100, (ctx / win) * 100) : 0;
    const cc = pct >= 90 ? "#fb7185" : pct >= 75 ? "#fb923c" : pct >= 50 ? "#fbbf24" : "#22d3ee";
    return { w, sum, win, ctx, pct, cc };
  });
  const working = cards.filter((c) => c.w.state === "working").length;
  const roomTotal = cards.reduce((a, c) => a + (c.sum.totalTokens ?? 0), 0);
  const roomOut = cards.reduce((a, c) => a + (c.sum.outputTokens ?? 0), 0);
  const roomCached = cards.reduce((a, c) => a + (c.sum.cacheReadTokens ?? 0), 0);

  return (
    <div className="mo">
      <div className="mh">
        <b>Metrics</b>
        <span
          style={{
            display: "inline-flex",
            alignItems: "center",
            gap: 5,
            marginLeft: 4,
            padding: "1px 7px",
            borderRadius: 999,
            fontSize: 11,
            fontWeight: 700,
            color: "#4ade80",
            background: "#4ade801a",
          }}
        >
          <i style={{ width: 5, height: 5, borderRadius: "50%", background: "#4ade80" }} />
          {working} working
        </span>
        <span style={{ fontSize: 10, color: "var(--text-3)" }}>{cards.length - working} idle</span>
        <span
          style={{
            marginLeft: "auto",
            fontSize: 10,
            color: "var(--text-3)",
            whiteSpace: "nowrap",
            overflow: "hidden",
            textOverflow: "ellipsis",
          }}
        >
          Σ {tok(roomTotal)} total · {tok(roomOut)} out · {tok(roomCached)} cached
        </span>
      </div>
      <div className="mg">
        {cards.map(({ w, sum, win, ctx, pct, cc }) => {
          const samples = hist[w.name] ?? [];
          const last = samples[samples.length - 1];
          return (
            <div className="mc" key={w.name} data-state={w.state}>
              <div>
                <b>{w.name}</b>
                <span>{w.role}</span>
              </div>
              <div className="mm">{w.model}</div>
              <div
                className="cb"
                title={`context window ${win.toLocaleString()} tokens · latest step prompt ${ctx.toLocaleString()} tokens`}
              >
                <span style={{ color: "var(--text-2)" }}>CTX</span>
                <span className="ct">
                  <i style={{ width: `${pct}%`, background: cc }} />
                </span>
                <span>
                  {fmtTok(ctx)} / {fmtTok(win)} · {pct >= 10 ? Math.round(pct) : pct.toFixed(1)}%
                </span>
              </div>
              <div className="cu">
                <div title="session total tokens consumed (prompt incl. cached + output)">
                  <span>total</span>
                  <b>{tok(sum.totalTokens)}</b>
                </div>
                <div title="session output tokens contributed">
                  <span>output</span>
                  <b>{tok(sum.outputTokens)}</b>
                </div>
                <div title="session cached input tokens (cache read)">
                  <span>cached</span>
                  <b>{tok(sum.cacheReadTokens)}</b>
                </div>
                <div title="current/latest turn input amount (uncached + cached + cache write)">
                  <span>turn in</span>
                  <b>{tok(sum.turnInputTokens)}</b>
                </div>
              </div>
              {rows.map((unit, k) => {
                const kk = k as 0 | 1 | 2;
                const v = last ? last[kk + 1] ?? null : null;
                const pts = samples.length ? samples.map((x) => x[kk + 1] ?? null) : [null, null];
                const [lo, hi] = scale(pts, kk === 2 ? 100 : 0);
                const t = tier(kk, v);
                return (
                  <div className="mr" key={k} data-k={k} data-tier={t}>
                    <span>
                      {fmt(kk, v)}
                      {t ? <i>{t}</i> : null}
                    </span>
                    <svg viewBox="0 0 300 66" preserveAspectRatio="none">
                      <line x1="34" y1="4" x2="34" y2="48" />
                      <line x1="34" y1="4" x2="297" y2="4" />
                      <line x1="34" y1="26" x2="297" y2="26" />
                      <line x1="34" y1="48" x2="297" y2="48" />
                      <text x="30" y="8" textAnchor="end">{fmt(kk, hi)}</text>
                      <text x="30" y="30" textAnchor="end">{fmt(kk, (lo + hi) / 2)}</text>
                      <text x="30" y="52" textAnchor="end">{fmt(kk, lo)}</text>
                      <text x="34" y="64">{samples.length ? age(samples[0]![0]) : ""}</text>
                      <text x="165" y="64" textAnchor="middle">
                        {samples.length ? age(samples[Math.floor((samples.length - 1) / 2)]![0]) : ""}
                      </text>
                      <text x="297" y="64" textAnchor="end">{samples.length ? age(samples[samples.length - 1]![0]) : ""}</text>
                      <path d={smoothPath(pts, lo, hi)} />
                    </svg>
                  </div>
                );
              })}
            </div>
          );
        })}
      </div>
    </div>
  );
}
