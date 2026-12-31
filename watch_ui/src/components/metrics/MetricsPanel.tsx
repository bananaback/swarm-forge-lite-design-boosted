import { useEffect, useState } from "react";
import type { WorkerInfo } from "../../types";
import "./metrics.css";

export interface MetricsPanelProps {
  workers: WorkerInfo[];
}

type Sample = [number | null, number | null, number | null];

export function smoothPath(values: readonly (number | null)[]): string {
  let hi = 0;
  for (const v of values) hi = Math.max(hi, v ?? 0);
  const top = hi || 1;
  const n = values.length - 1 || 1;
  let d = "";
  let px = 0;
  let py = 0;
  for (let i = 0; i < values.length; i += 1) {
    const v = values[i];
    if (v == null) continue;
    const x = Math.round((i / n) * 100);
    const y = Math.round(24 - (v / top) * 22);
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

export function MetricsPanel({ workers }: MetricsPanelProps) {
  const [hist, setHist] = useState<Record<string, Sample[]>>({});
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
  const rows = ["", "ms", "%"];

  return (
    <div className="mo">
      <div className="mh">
        <b>Metrics</b>
      </div>
      <div className="mg">
        {list.map((w) => {
          const s = hist[w.name] ?? [];
          const last = s[s.length - 1];
          return (
            <div className="mc" key={w.name} data-state={w.state}>
              <div>
                <b>{w.name}</b>
                <span>{w.role || w.model}</span>
              </div>
              {rows.map((unit, k) => {
                const v = last ? last[k as 0 | 1 | 2] : null;
                const pts = s.length ? s.map((x) => x[k as 0 | 1 | 2]) : [v, v];
                return (
                  <div className="mr" key={k}>
                    <span>{v === null ? "—" : `${Math.round(v)}${unit}`}</span>
                    <svg viewBox="0 0 100 26">
                      <path d={smoothPath(pts)} />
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
