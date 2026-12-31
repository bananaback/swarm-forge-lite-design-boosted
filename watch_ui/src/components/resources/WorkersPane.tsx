import { memo, useEffect, useMemo, useState } from "react";
import type { OperatorInfo, TimerInfo, WorkerInfo } from "../../types";
import { agentColor } from "../../lib/boardMarkdown";
import { fmtCacheHit, fmtCountdown, fmtElapsed, fmtTtft } from "../../lib/format";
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
      title: "decode tok/s (excl. TTFT; incl. reasoning)",
    });
  }
  if (isWorking && w.ttftMs !== null && w.ttftMs !== undefined) {
    metrics.push({
      key: "ttft",
      text: `TTFT ${fmtTtft(w.ttftMs)}`,
      title: "step start → first token",
    });
  }
  if (hit) {
    metrics.push({
      key: "cache",
      text: hit === "—" ? "—" : `${hit} hit`,
      title: "cacheRead/(input+cacheRead)",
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
        <div className="standby-note" title="standby (not posted; wakes nobody)">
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
              title="Killed"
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
