import { memo, useEffect, useMemo, useState } from "react";
import type { OperatorInfo, TimerInfo, WorkerInfo } from "../../types";
import { operatorNameAliases } from "../../lib/boardMarkdown";
import "./resources.css";
import {
  selectOperator,
  selectSelectedWorker,
  selectTimers,
  selectWorkers,
  selectWorkersShowKilled,
  watchStore,
} from "../../state/watchStore";
import { useWatchStore } from "../../state/useStore";

const AGENT_PALETTE = [
  "#22d3ee",
  "#fbbf24",
  "#a78bfa",
  "#fb923c",
  "#60a5fa",
  "#f472b6",
  "#818cf8",
  "#facc15",
  "#c084fc",
  "#f87171",
];

function agentColor(name: string | null | undefined, operator?: OperatorInfo | null): string {
  if (!name) return "#a1a1aa";
  if (
    operator &&
    operatorNameAliases(operator).some((alias) => alias.toLowerCase() === name.toLowerCase())
  ) {
    return operator.color || "#34d399";
  }
  if (name === "coordinator") return "#e4e4e7";
  if (name === "sentinel") return "#f59e0b";
  if (name === "system") return "#71717a";
  let h = 2166136261;
  for (let i = 0; i < name.length; i++) {
    h ^= name.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return AGENT_PALETTE[(h >>> 0) % AGENT_PALETTE.length] ?? "#a1a1aa";
}

function stateDotColor(state: string): string {
  switch (state) {
    case "working":
      return "#22c55e";
    case "error":
      return "#fb7185";
    case "stopped":
      return "#a1a1aa";
    case "killed":
      return "#3f3f46";
    default:
      return "#52525b";
  }
}

function fmtElapsed(iso: string | null | undefined, now: number): string {
  if (!iso) return "";
  const t = new Date(iso).getTime();
  if (Number.isNaN(t)) return "";
  const sec = Math.max(0, Math.floor((now - t) / 1000));
  return sec < 60 ? `${sec}s` : `${Math.floor(sec / 60)}m ${String(sec % 60).padStart(2, "0")}s`;
}

function fmtCountdown(iso: string | null | undefined, now: number): string {
  if (!iso) return "timer";
  const t = new Date(iso).getTime();
  if (Number.isNaN(t)) return "timer";
  const sec = Math.max(0, Math.ceil((t - now) / 1000));
  return sec < 60 ? `in ${sec}s` : `in ${Math.floor(sec / 60)}m ${String(sec % 60).padStart(2, "0")}s`;
}

function fmtTtft(ms: number | null | undefined): string {
  if (ms === null || ms === undefined) return "";
  return ms >= 1000 ? `${(ms / 1000).toFixed(1)}s` : `${ms}ms`;
}

function fmtCacheHit(usage: WorkerInfo["usage"]): string {
  if (!usage) return "";
  const input = usage.inputTokens || 0;
  const read = usage.cacheReadTokens || 0;
  const denom = input + read;
  return denom > 0 ? `${Math.round((read / denom) * 100)}%` : "";
}

function useNow(intervalMs: number | null): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (intervalMs === null) return;
    setNow(Date.now());
    const id = window.setInterval(() => setNow(Date.now()), intervalMs);
    return () => window.clearInterval(id);
  }, [intervalMs]);
  return now;
}

interface WorkerCardProps {
  worker: WorkerInfo;
  nextTimer?: TimerInfo;
  selected: boolean;
  operator?: OperatorInfo | null;
  onSelect?: (name: string) => void;
}

const WorkerCard = memo(function WorkerCard({
  worker: w,
  nextTimer,
  selected,
  operator,
  onSelect,
}: WorkerCardProps) {
  const color = agentColor(w.name, operator);
  const dot = stateDotColor(w.state);
  const hit = fmtCacheHit(w.usage);
  const isWorking = w.state === "working" && Boolean(w.currentRunStartedAt);
  // Clock lives inside the card and only ticks while a running elapsed or a
  // timer countdown needs it; idle cards never re-render on a 1 s cadence.
  const now = useNow(isWorking || Boolean(nextTimer) ? 1000 : null);
  const metrics: Array<{ key: string; text: string; title?: string }> = [];
  if (isWorking && w.tokPerSec !== null && w.tokPerSec !== undefined) {
    metrics.push({
      key: "tok",
      text: `${w.tokPerSec} t/s`,
      title: "DSH session-stats decode throughput: decodeTokens / decodeMs",
    });
  }
  if (isWorking && w.ttftMs !== null && w.ttftMs !== undefined) {
    metrics.push({
      key: "ttft",
      text: `TTFT ${fmtTtft(w.ttftMs)}`,
      title: "DSH session-stats TTFT: step start to first token delta chunk",
    });
  }
  if (hit) {
    metrics.push({
      key: "cache",
      text: `${hit} hit`,
      title: "cacheReadTokens / (inputTokens + cacheReadTokens)",
    });
  }
  metrics.push({
    key: "turns",
    text: `t${w.turnCount ?? 0}/s${w.stepCount ?? 0}`,
  });
  const wbTag = [w.wbId, w.role].filter(Boolean).join(" · ");
  const standbyNote = w.standby && w.standby.note ? w.standby.note : "";
  return (
    <button
      type="button"
      className={`worker-card${selected ? " selected" : ""}`}
      style={{ borderLeftColor: color }}
      aria-pressed={selected}
      title={`Select ${w.name}`}
      onClick={() => onSelect?.(w.name)}
    >
      <div className="worker-top">
        <div className="worker-name" style={{ color }}>
          <span className="agent-dot" style={{ background: dot, opacity: w.state === "working" ? 1 : 0.55 }} />
          {w.name}
        </div>
        {nextTimer ? (
          <span
            className="timer-chip mono"
            title={nextTimer.message || "scheduled wake"}
          >
            ⏱ {fmtCountdown(nextTimer.dueAt, now)}
          </span>
        ) : null}
        <span
          className={`state-chip ${w.state} mono`}
          title={isWorking && w.currentRunStartedAt ? `running since ${w.currentRunStartedAt}` : w.state}
        >
          {isWorking ? fmtElapsed(w.currentRunStartedAt, now) || w.state : w.state}
        </span>
      </div>
      {wbTag ? <div className="wb-pill mono">{wbTag}</div> : null}
      <div className="worker-model mono">{w.model}</div>
      {standbyNote ? (
        <div className="standby-note" title="Out-of-band standby status (not posted to the board; wakes nobody)">
          💤 standby: {standbyNote}
        </div>
      ) : null}
      <div className="worker-metrics mono">
        {metrics.map((m) => (
          <span key={m.key} title={m.title}>
            {m.text}
          </span>
        ))}
      </div>
    </button>
  );
});

export interface WorkersPaneProps {
  workers?: WorkerInfo[];
  timers?: TimerInfo[];
  selectedWorker?: string | null;
  operator?: OperatorInfo | null;
  onSelectWorker?: (name: string) => void;
  showKilled?: boolean;
  onToggleKilled?: () => void;
}

/**
 * Live worker list with killed toggle, state dots, role/model/standby/metrics,
 * and the next timer countdown per worker. Selecting a worker delegates to the
 * parent (which can also switch the right pane to the Stream tab).
 */
export function WorkersPane({
  workers: workersProp,
  timers: timersProp,
  selectedWorker: selectedProp,
  operator: operatorProp,
  onSelectWorker: onSelectWorkerProp,
  showKilled: showKilledProp,
  onToggleKilled,
}: WorkersPaneProps) {
  const storeWorkers = useWatchStore(selectWorkers);
  const storeTimers = useWatchStore(selectTimers);
  const storeSelected = useWatchStore(selectSelectedWorker);
  const storeOperator = useWatchStore(selectOperator);
  const storeShowKilled = useWatchStore(selectWorkersShowKilled);
  const workers = workersProp ?? storeWorkers;
  const timers = timersProp ?? storeTimers;
  const selectedWorker =
    selectedProp !== undefined ? selectedProp : storeSelected || null;
  const operator = operatorProp !== undefined ? operatorProp : storeOperator;
  const showKilled = showKilledProp !== undefined ? showKilledProp : storeShowKilled;
  const onSelectWorker =
    onSelectWorkerProp ?? ((name: string) => watchStore.focusWorker(name));
  const toggleKilled = onToggleKilled ?? (() => watchStore.setWorkersShowKilled(!showKilled));
  const list = workers || [];
  const killed = list.filter((w) => w.state === "killed");
  const liveCount = list.filter((w) => w.state === "working").length;
  const shown = showKilled ? list : list.filter((w) => w.state !== "killed");
  const timersByWorker = useMemo(() => {
    const map = new Map<string, TimerInfo[]>();
    for (const t of timers || []) {
      if (!t.worker) continue;
      const arr = map.get(t.worker);
      if (arr) arr.push(t);
      else map.set(t.worker, [t]);
    }
    for (const arr of map.values()) {
      arr.sort((a, b) => String(a.dueAt ?? "").localeCompare(String(b.dueAt ?? "")));
    }
    return map;
  }, [timers]);
  return (
    <div className="workers-pane">
      <div className="pane-head workers-head">
        <span className="brand">Workers</span>
        <span className="workers-head-right">
          <span className="muted-num mono">{liveCount} live</span>
          {killed.length > 0 ? (
            <button
              type="button"
              className="link-btn"
              title="Show or hide killed workers"
              onClick={toggleKilled}
            >
              {showKilled ? "Hide killed" : `Killed (${killed.length})`}
            </button>
          ) : null}
        </span>
      </div>
      <div className="workers-list">
        {shown.length === 0 ? (
          <div className="empty">No workers</div>
        ) : (
          shown.map((w) => (
            <WorkerCard
              key={w.name}
              worker={w}
              nextTimer={timersByWorker.get(w.name)?.[0]}
              selected={selectedWorker === w.name}
              operator={operator}
              onSelect={onSelectWorker}
            />
          ))
        )}
      </div>
    </div>
  );
}

export default WorkersPane;
