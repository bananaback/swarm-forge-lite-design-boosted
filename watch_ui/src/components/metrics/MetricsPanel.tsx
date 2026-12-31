import { useEffect, useRef, useState } from "react";
import type { WorkerInfo } from "../../types";
import "./metrics.css";

export interface MetricsPanelProps {
  workers: WorkerInfo[];
}

type Sample = [number, number | null, number | null, number | null];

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
  const order = useRef<string[]>([]);
  useEffect(() => {
    let alive = 1;
    const load = (): void => {
      fetch("/api/metrics")
        .then((r) => r.json())
        .then((d) => {
          if (alive && d && d.workers) setHist(d.workers as Record<string, Sample[]>);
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

  const list = workers.filter((w) => w.state !== "killed");
  const byName = new Map(list.map((w) => [w.name, w]));
  const names = orderWorkers(list, order.current);
  order.current = names;
  const sorted = names.map((n) => byName.get(n)).filter((w): w is WorkerInfo => !!w);
  const rows = ["", "ms", "%"];

  return (
    <div className="mo">
      <div className="mh">
        <b>Metrics</b>
      </div>
      <div className="mg">
        {sorted.map((w) => {
          const s = hist[w.name] ?? [];
          const last = s[s.length - 1];
          return (
            <div className="mc" key={w.name} data-state={w.state}>
              <div>
                <b>{w.name}</b>
                <span>{w.role}</span>
              </div>
              <div className="mm">{w.model}</div>
              {rows.map((unit, k) => {
                const kk = k as 0 | 1 | 2;
                const v = last ? last[kk + 1] ?? null : null;
                const pts = s.length ? s.map((x) => x[kk + 1] ?? null) : [null, null];
                const [lo, hi] = scale(pts, kk === 2 ? 100 : 0);
                const t = tier(kk, v);
                return (
                  <div className="mr" key={k} data-tier={t}>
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
                      <text x="34" y="64">{s.length ? age(s[0]![0]) : ""}</text>
                      <text x="165" y="64" textAnchor="middle">
                        {s.length ? age(s[Math.floor((s.length - 1) / 2)]![0]) : ""}
                      </text>
                      <text x="297" y="64" textAnchor="end">{s.length ? age(s[s.length - 1]![0]) : ""}</text>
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
