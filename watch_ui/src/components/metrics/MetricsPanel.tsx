import { fmtCacheHit } from "../../lib/format";
import type { WorkerInfo } from "../../types";
import "./metrics.css";

export interface MetricsPanelProps {
  onClose: () => void;
  workers: WorkerInfo[];
}

type Sample = [number | null, number | null, number | null];
const hist: Record<string, Sample[]> = {};

const num = (v: unknown): number | null =>
  typeof v === "number" && isFinite(v) ? v : null;

export function sampleFor(w: WorkerInfo, prev?: Sample): Sample {
  const hit = parseFloat(fmtCacheHit(w.usage));
  return [
    num(w.tokPerSec) ?? prev?.[0] ?? null,
    num(w.ttftMs) ?? prev?.[1] ?? null,
    isFinite(hit) ? hit : (prev?.[2] ?? null),
  ];
}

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
  const list = workers.filter((w) => w.state !== "killed");
  for (const w of list) {
    const a = hist[w.name] ?? [];
    const cur = sampleFor(w, a[a.length - 1]);
    hist[w.name] = a.length ? [...a, cur].slice(-60) : [cur, cur];
  }
  const rows = ["", "ms", "%"];

  return (
    <div className="mo">
      <div className="mh">
        <b>Metrics</b>
      </div>
      <div className="mg">
        {list.map((w) => {
          const s = hist[w.name]!;
          const cur = s[s.length - 1]!;
          return (
            <div className="mc" key={w.name}>
              <div>
                <b>{w.name}</b>
              </div>
              {rows.map((unit, k) => {
                const v = cur[k as 0 | 1 | 2];
                return (
                  <div className="mr" key={k}>
                    <span>{v === null ? "—" : `${Math.round(v)}${unit}`}</span>
                    <svg viewBox="0 0 100 26">
                      <path d={smoothPath(s.length ? s.map((x) => x[k as 0 | 1 | 2]) : [v])} />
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
