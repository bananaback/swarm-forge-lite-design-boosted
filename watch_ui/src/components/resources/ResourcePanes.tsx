import { memo, useEffect, useState } from "react";
import type { ActivityInfo, OperatorInfo, ResourceInfo } from "../../types";
import { operatorNameAliases } from "../../lib/boardMarkdown";
import "./resources.css";
import {
  selectActivity,
  selectOperator,
  selectResources,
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

function fmtElapsed(iso: string | null | undefined, now: number): string {
  if (!iso) return "";
  const t = new Date(iso).getTime();
  if (Number.isNaN(t)) return "";
  const sec = Math.max(0, Math.floor((now - t) / 1000));
  return sec < 60 ? `${sec}s` : `${Math.floor(sec / 60)}m ${String(sec % 60).padStart(2, "0")}s`;
}

function compactCommand(command: unknown): string {
  return String(command ?? "")
    .replace(/\s+/g, " ")
    .trim();
}

/** Re-render a pane on a steady 1s cadence so elapsed/countdown labels stay live. */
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

interface SlotCardProps {
  resource: ResourceInfo;
  kindActs: ActivityInfo[];
  operator?: OperatorInfo | null;
  onSelectWorker?: (name: string) => void;
}

const SlotCard = memo(function SlotCard({
  resource,
  kindActs,
  operator,
  onSelectWorker,
}: SlotCardProps) {
  const r = resource;
  const isGpu = r.id === "gpu" || r.kind === "gpu";
  const held = Boolean(r.holder);
  const holderColor = held ? agentColor(r.holder, operator) : "";
  const queue = Array.isArray(r.queue) ? r.queue : [];
  const gAct = isGpu
    ? kindActs.find((a) => a.worker === r.holder) ?? (r.autoHeld ? (kindActs[0] ?? null) : null)
    : null;
  const shownSince = r.autoHeld && gAct ? gAct.since : r.acquiredAt || (gAct ? gAct.since : null);
  const shownTask = gAct ? gAct.task : r.task;
  const now = useNow(shownSince ? 1000 : null);
  const busy = !held && kindActs.length > 0;
  const cmd = gAct ? compactCommand(gAct.command) : "";
  const pick = (worker: string | undefined) => {
    if (worker && onSelectWorker) onSelectWorker(worker);
  };

  return (
    <div className="res-card">
      <div className="res-top">
        <span className="res-name">
          <span className="res-kind mono">{String(r.kind || "other").toUpperCase()}</span>
          {r.label || String(r.id || "resource").toUpperCase()}
        </span>
        {held ? (
          <span className="res-held mono" title={shownSince ? `held since ${shownSince}` : "held"}>
            {shownSince ? fmtElapsed(shownSince, now) || "held" : "held"}
          </span>
        ) : busy ? (
          <span className="res-held mono">{kindActs.length} RUNNING</span>
        ) : (
          <span className="res-free mono">FREE</span>
        )}
      </div>
      {held ? (
        <>
          <button
            type="button"
            className="res-holder res-pick"
            style={{ color: holderColor }}
            title={`Select @${r.holder}`}
            onClick={() => pick(r.holder ?? undefined)}
          >
            <span className="agent-dot" style={{ background: holderColor }} />
            @{r.holder}
            {r.autoHeld ? <span className="muted-num">auto</span> : null}
          </button>
          {shownTask ? (
            <div className="res-task" title={String(shownTask)}>
              {String(shownTask)}
            </div>
          ) : null}
          {cmd ? (
            <div className="act-cmd mono" title={String(gAct?.command ?? "")}>
              $ {cmd}
            </div>
          ) : null}
        </>
      ) : null}
      {queue.length > 0 ? (
        <div className="res-queue">
          <span>Queue:</span>
          {queue.map((raw, idx) => {
            const item = typeof raw === "string" ? { worker: raw } : raw;
            const worker = item.worker;
            const color = agentColor(worker, operator);
            const pr =
              item.priority && item.priority !== "normal" ? ` (${item.priority})` : "";
            return (
              <button
                key={`${worker ?? "q"}-${idx}`}
                type="button"
                className="res-qchip res-pick mono"
                style={{ color }}
                title={worker ? `Select @${worker}` : undefined}
                onClick={() => pick(worker)}
              >
                @{worker}
                {pr}
              </button>
            );
          })}
        </div>
      ) : null}
    </div>
  );
});

interface ActivityRowProps {
  activity: ActivityInfo;
  operator?: OperatorInfo | null;
  onSelectWorker?: (name: string) => void;
}

const ActivityRow = memo(function ActivityRow({
  activity: a,
  operator,
  onSelectWorker,
}: ActivityRowProps) {
  const now = useNow(a.since ? 1000 : null);
  const color = agentColor(a.worker, operator);
  const kind = a.kind || "cpu";
  const cmd = compactCommand(a.command);
  return (
    <button
      type="button"
      className="act-row res-pick"
      title={a.worker ? `Select @${a.worker}` : undefined}
      onClick={() => {
        if (a.worker && onSelectWorker) onSelectWorker(a.worker);
      }}
    >
      <div className="act-top">
        <span className={`act-kind mono ${kind}`}>{String(kind).toUpperCase()}</span>
        <span className="act-worker" style={{ color }}>
          @{a.worker}
        </span>
        <span className="act-elapsed mono">{a.since ? fmtElapsed(a.since, now) : ""}</span>
      </div>
      <div className="act-task" title={String(a.task || "")}>
        {a.task || "(command)"}
      </div>
      {cmd ? (
        <div className="act-cmd mono" title={String(a.command ?? "")}>
          $ {cmd}
        </div>
      ) : null}
    </button>
  );
});

interface ResourceSectionProps {
  title: string;
  slots: ResourceInfo[];
  activities: ActivityInfo[];
  operator?: OperatorInfo | null;
  onSelectWorker?: (name: string) => void;
}

function ResourceSection({
  title,
  slots,
  activities,
  operator,
  onSelectWorker,
}: ResourceSectionProps) {
  const head = activities.length
    ? `${activities.length} running`
    : slots.some((r) => r.holder)
      ? "held"
      : "free";
  return (
    <section className="res-section" aria-label={`${title} resources`}>
      <div className="res-section-head">
        <span className="brand">{title}</span>
        <span className="muted-num mono">{head}</span>
      </div>
      <div className="res-cards">
        {slots.length === 0 ? (
          <div className="muted-num res-empty">No {title} slot</div>
        ) : (
          slots.map((r, i) => (
            <SlotCard
              key={`${r.id}-${i}`}
              resource={r}
              kindActs={activities}
              operator={operator}
              onSelectWorker={onSelectWorker}
            />
          ))
        )}
      </div>
      {activities.length > 0 ? (
        <div className="res-activity">
          <div className="act-head">Running ({activities.length})</div>
          {activities.map((a, i) => (
            <ActivityRow
              key={`${a.worker ?? "w"}-${a.since ?? i}-${i}`}
              activity={a}
              operator={operator}
              onSelectWorker={onSelectWorker}
            />
          ))}
        </div>
      ) : null}
    </section>
  );
}

export interface ResourcePanesProps {
  resources?: ResourceInfo[];
  activity?: ActivityInfo[];
  operator?: OperatorInfo | null;
  onSelectWorker?: (name: string) => void;
}

/**
 * GPU + CPU resource cards and running-activity lists (ported from the legacy
 * inline dashboard). Pure presentational: the parent selects the slices and
 * decides whether selecting a worker also switches the right pane to Stream.
 */
export function ResourcePanes({
  resources: resourcesProp,
  activity: activityProp,
  operator: operatorProp,
  onSelectWorker: onSelectWorkerProp,
}: ResourcePanesProps) {
  const storeResources = useWatchStore(selectResources);
  const storeActivity = useWatchStore(selectActivity);
  const storeOperator = useWatchStore(selectOperator);
  const resources = resourcesProp ?? storeResources;
  const activity = activityProp ?? storeActivity;
  const operator = operatorProp !== undefined ? operatorProp : storeOperator;
  const onSelectWorker = onSelectWorkerProp ?? ((name: string) => watchStore.focusWorker(name));
  const resList = resources || [];
  const acts = activity || [];
  const gpuActs = acts.filter((a) => (a.kind || "cpu") === "gpu");
  const cpuActs = acts.filter((a) => (a.kind || "cpu") !== "gpu");
  const gpuSlots = resList.filter((r) => r.id === "gpu" || r.kind === "gpu");
  const cpuSlots = resList.filter((r) => !(r.id === "gpu" || r.kind === "gpu"));
  return (
    <div className="resources-pane">
      <ResourceSection
        title="GPU"
        slots={gpuSlots}
        activities={gpuActs}
        operator={operator}
        onSelectWorker={onSelectWorker}
      />
      <ResourceSection
        title="CPU"
        slots={cpuSlots}
        activities={cpuActs}
        operator={operator}
        onSelectWorker={onSelectWorker}
      />
    </div>
  );
}

export default ResourcePanes;
