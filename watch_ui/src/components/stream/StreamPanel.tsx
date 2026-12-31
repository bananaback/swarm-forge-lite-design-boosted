import { memo, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { OperatorInfo, WorkerEvent, WorkerInfo } from "../../types";
import { agentColor } from "../../lib/boardMarkdown";
import { fmtCacheHit, fmtElapsed, fmtTok, fmtTtft } from "../../lib/format";
import {
  selectOperator,
  selectSelectedWorker,
  selectWorkers,
  watchStore,
} from "../../state/watchStore";
import { useWatchStore } from "../../state/useStore";
import { EventCard, shouldShowEvent } from "./EventCard";
import "./stream.css";

export const MAX_STREAM_EVENTS = 300;

const EMPTY_EVENTS: readonly WorkerEvent[] = [];

/**
 * Stable React key per event object. The store appends to a mutable events
 * array and publishes a version/total counter; index keys would remount every
 * card when the ring buffer evicts from the front. A WeakMap id survives
 * appends and evictions, while ts/turn/step/type keep the key debuggable.
 */
const eventIds = new WeakMap<WorkerEvent, number>();
let nextEventId = 1;

function stableEventKey(worker: string, event: WorkerEvent): string {
  // Live streaming drafts replace their object on each delta; keep one stable
  // key so React updates the text in place instead of remounting the card.
  if (event.type === "assistant_delta" || event.type === "reasoning_delta") {
    return `${worker}:stream:${event.type}:${event.turn ?? ""}:${event.step ?? ""}`;
  }
  let id = eventIds.get(event);
  if (id === undefined) {
    id = nextEventId++;
    eventIds.set(event, id);
  }
  return `${worker}:${event.ts ?? ""}:${event.turn ?? ""}:${event.step ?? ""}:${event.type ?? ""}:${id}`;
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

/**
 * Isolated 1 s clock for the selected worker's running elapsed chip. Only
 * this span re-renders on tick, never the event list or its memoized cards.
 */
function StreamStateChip({ worker }: { worker: WorkerInfo | undefined }) {
  const isWorking = Boolean(worker && worker.state === "working" && worker.currentRunStartedAt);
  const now = useNow(isWorking ? 1000 : null);
  const stateClass = worker ? worker.state : "waiting";
  const stateText = worker
    ? isWorking
      ? fmtElapsed(worker.currentRunStartedAt, now) || worker.state
      : worker.state
    : "idle";
  return <span className={`state-chip ${stateClass} mono`}>{stateText}</span>;
}

export interface StreamPanelProps {
  workers?: WorkerInfo[];
  selectedWorker?: string | null;
  /**
   * Optional parent-owned event list. The store path is preferred (zero
   * props): pass `eventsVersion`/`eventsTotal` alongside a mutable in-place
   * array so appends/evictions re-render memoized props.
   */
  events?: readonly WorkerEvent[];
  eventsVersion?: number;
  eventsTotal?: number;
  operator?: OperatorInfo | null;
  onSelectWorker?: (name: string) => void;
}

/**
 * Right-pane Stream tab: selected worker header/metrics, worker selector,
 * bounded event list (last 300, bookkeeping events filtered) with stick-to-
 * bottom autoscroll and a jump-to-latest button when the user scrolls up.
 *
 * The store appends to a mutable events array and publishes `version`/`total`
 * on `WorkerStream`; this component subscribes to the wrapper and includes the
 * version/total in the visible-events memo deps so live events always render
 * even though the array reference is stable.
 */
export const StreamPanel = memo(function StreamPanel({
  workers: workersProp,
  selectedWorker: selectedProp,
  events: eventsProp,
  eventsVersion: eventsVersionProp,
  eventsTotal: eventsTotalProp,
  operator: operatorProp,
  onSelectWorker: onSelectWorkerProp,
}: StreamPanelProps) {
  const storeWorkers = useWatchStore(selectWorkers);
  const storeSelected = useWatchStore(selectSelectedWorker);
  const storeOperator = useWatchStore(selectOperator);

  const workers = workersProp ?? storeWorkers;
  const selectedRaw =
    selectedProp !== undefined ? selectedProp : storeSelected || null;
  const operator = operatorProp !== undefined ? operatorProp : storeOperator;
  const onSelectWorker =
    onSelectWorkerProp ?? ((name: string) => watchStore.focusWorker(name));

  // Validate the selected worker against the current roster: after meta or a
  // snapshot removes/kills a worker, fall back to the first live (else first)
  // worker and sync the store selection.
  const selectedValid =
    selectedRaw !== null && selectedRaw !== "" && workers.some((w) => w.name === selectedRaw);
  const fallbackWorker = workers.find((w) => w.state !== "killed") ?? workers[0];
  const effectiveSelected = selectedValid
    ? selectedRaw
    : workers.length > 0
      ? (fallbackWorker?.name ?? null)
      : selectedRaw;

  // Subscribe only to the selected worker's published stream wrapper (COW
  // keeps untouched workers' wrapper refs stable), not the whole streams map.
  const selectedStream = useWatchStore((s) =>
    effectiveSelected ? s.workerStreams[effectiveSelected] : undefined,
  );
  const stream =
    eventsProp === undefined && effectiveSelected
      ? selectedStream
      : undefined;
  const events = eventsProp ?? stream?.events ?? EMPTY_EVENTS;
  const streamVersion =
    eventsProp !== undefined ? (eventsVersionProp ?? 0) : (stream?.version ?? 0);
  const streamTotal =
    eventsProp !== undefined ? (eventsTotalProp ?? 0) : (stream?.total ?? 0);

  useEffect(() => {
    if (workers.length === 0) return;
    if (effectiveSelected && effectiveSelected !== selectedRaw) {
      onSelectWorker(effectiveSelected);
    }
  }, [workers.length, selectedRaw, effectiveSelected, onSelectWorker]);

  const scrollRef = useRef<HTMLDivElement | null>(null);
  const listRef = useRef<HTMLDivElement | null>(null);
  const paneRef = useRef<HTMLDivElement | null>(null);
  const fxRef = useRef<{ pulse(): void; destroy(): void } | null>(null);
  const [autoScroll, setAutoScroll] = useState(true);
  const autoScrollRef = useRef(autoScroll);
  autoScrollRef.current = autoScroll;

  const worker = useMemo(
    () =>
      effectiveSelected
        ? (workers || []).find((w) => w.name === effectiveSelected)
        : undefined,
    [workers, effectiveSelected],
  );
  const color = agentColor(effectiveSelected, operator);
  const visible = useMemo(
    () => (events || []).filter(shouldShowEvent).slice(-MAX_STREAM_EVENTS),
    // streamVersion/streamTotal/length detect in-place appends + ring evictions
    // even when the underlying events array reference is stable.
    [events, streamVersion, streamTotal, events.length],
  );
  const activeStreaming = useMemo(
    () => visible.some((e) => e.type === "assistant_delta" || e.type === "reasoning_delta"),
    [visible],
  );

  useEffect(() => {
    if (!activeStreaming || !paneRef.current) return;
    let alive = true;
    const pane = paneRef.current;
    import("./streamFx")
      .then((m) => {
        if (!alive) return;
        const fx = m.attachStreamFx(pane);
        fxRef.current = fx;
        fx.pulse();
      })
      .catch(() => {});
    return () => {
      alive = false;
      fxRef.current?.destroy();
      fxRef.current = null;
    };
  }, [activeStreaming]);

  useEffect(() => {
    if (activeStreaming) fxRef.current?.pulse();
  }, [streamVersion, activeStreaming]);

  // A worker change starts at the latest event, matching the legacy UI.
  useEffect(() => {
    setAutoScroll(true);
  }, [effectiveSelected]);

  const scrollToLatest = () => {
    const el = scrollRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  };

  useLayoutEffect(() => {
    if (autoScroll) scrollToLatest();
  }, [visible.length, streamVersion, streamTotal, autoScroll, effectiveSelected]);

  // Streaming cards grow in place (and content-visibility may settle their
  // height after paint), so content growth alone must re-pin to bottom. The
  // observer catches every layout change without polling or extra renders.
  useEffect(() => {
    const list = listRef.current;
    if (!list || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => {
      if (autoScrollRef.current) scrollToLatest();
    });
    observer.observe(list);
    return () => observer.disconnect();
  }, []);

  const onScroll = () => {
    const el = scrollRef.current;
    if (!el) return;
    const nearBottom = el.scrollHeight - el.scrollTop - el.clientHeight <= 44;
    setAutoScroll(nearBottom);
  };

  const jumpToLatest = () => {
    setAutoScroll(true);
    scrollToLatest();
  };

  const isWorking = Boolean(worker && worker.state === "working" && worker.currentRunStartedAt);

  const metrics: Array<{ key: string; text: string; title?: string }> = [];
  if (worker) {
    if (isWorking && worker.tokPerSec !== null && worker.tokPerSec !== undefined) {
      metrics.push({
        key: "tok",
        text: `${worker.tokPerSec} tok/s`,
        title: "decode tok/s (excl. TTFT; incl. reasoning)",
      });
    }
    if (isWorking && worker.ttftMs !== null && worker.ttftMs !== undefined) {
      metrics.push({
        key: "ttft",
        text: `TTFT ${fmtTtft(worker.ttftMs)}`,
        title: "step start → first token",
      });
    }
    const hit = fmtCacheHit(worker.usage);
    if (hit) {
      metrics.push({
        key: "cache",
        text: hit === "—" ? "—" : `${hit} cache`,
        title: "cacheRead/(input+cacheRead)",
      });
    }
    if (worker.usage && worker.usage.totalTokens) {
      metrics.push({ key: "tokens", text: `${fmtTok(worker.usage.totalTokens)} tok` });
    }
    metrics.push({ key: "turns", text: `t${worker.turnCount ?? 0}/s${worker.stepCount ?? 0}` });
    if (worker.lastTool) metrics.push({ key: "tool", text: worker.lastTool });
  }

  const workerOptions = useMemo(() => {
    const names = (workers || []).map((w) => w.name);
    if (effectiveSelected && !names.includes(effectiveSelected)) names.unshift(effectiveSelected);
    return names;
  }, [workers, effectiveSelected]);

  return (
    <div className="stream-pane" ref={paneRef}>
      <div className="stream-head">
        <div className="stream-title-row">
          <div className="stream-title" style={{ color: effectiveSelected ? color : undefined }}>
            {effectiveSelected || "Live Stream"}
          </div>
          <StreamStateChip worker={worker} />
          {workerOptions.length > 0 && onSelectWorker ? (
            <select
              className="stream-worker-select"
              aria-label="Worker"
              value={effectiveSelected ?? ""}
              onChange={(e) => {
                const value = e.target.value;
                if (value) onSelectWorker(value);
              }}
            >
              {effectiveSelected === null ? <option value="">Select worker…</option> : null}
              {workerOptions.map((name) => (
                <option key={name} value={name}>
                  {name}
                </option>
              ))}
            </select>
          ) : null}
        </div>
        <div className="stream-model mono">{worker ? worker.model || "default" : "—"}</div>
        {metrics.length > 0 ? (
          <div className="stream-metrics mono">
            {metrics.map((m) => (
              <span key={m.key} title={m.title}>
                {m.text}
              </span>
            ))}
          </div>
        ) : null}
      </div>
      <div className="stream-scroll" ref={scrollRef} onScroll={onScroll}>
        <div className="stream-list" ref={listRef}>
          {!effectiveSelected ? (
            <div className="empty">Select a worker to stream.</div>
          ) : visible.length === 0 ? (
            <div className="empty">No events yet for {effectiveSelected}.</div>
          ) : (
            visible.map((e) => (
              <EventCard
                key={stableEventKey(effectiveSelected, e)}
                event={e}
                workerColor={color}
              />
            ))
          )}
        </div>
      </div>
      <button
        type="button"
        className={`jump-btn${autoScroll ? "" : " show"}`}
        onClick={jumpToLatest}
        title="Latest"
      >
        ↓ Latest
      </button>
    </div>
  );
});

export default StreamPanel;
