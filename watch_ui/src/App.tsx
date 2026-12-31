import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  fetchBoot,
  fetchPrompt,
  fetchSwarms,
  sendPost,
  subscribeStream,
  type StreamHandle,
} from "./api/client";
import { Taskboard } from "./components/board/Taskboard";
import { FilesPanel } from "./components/files/FilesPanel";
import { AppShell } from "./components/layout/AppShell";
import { ResourcePanes } from "./components/resources/ResourcePanes";
import { WorkersPane } from "./components/resources/WorkersPane";
import { StreamPanel } from "./components/stream/StreamPanel";
import { useWatchStore } from "./state/useStore";
import {
  selectActiveChannel,
  selectChannelCounts,
  selectChannels,
  selectConnection,
  selectConnectionReason,
  selectOperator,
  selectPostItems,
  selectRightPaneOpen,
  selectRightTab,
  selectSelectedWorker,
  selectSwarms,
  selectSwarmId,
  selectTitle,
  selectWorkers,
  watchStore,
} from "./state/watchStore";
import type { PostAttachment, PostResponse, PromptResponse } from "./types";

const ProvidersModelsPanel = lazy(() =>
  import("./components/models/ProvidersModelsPanel").then((m) => ({ default: m.ProvidersModelsPanel })),
);
const MetricsPanel = lazy(() =>
  import("./components/metrics/MetricsPanel").then((m) => ({ default: m.MetricsPanel })),
);


const RIGHT_WIDTH_KEY = "swarm-right-pane-width";
const STREAM_WIDTH_KEY = "swarm-right-stream-width";
const SIDEBAR_KEY = "swarm-sidebar-collapsed";
const DEFAULT_RIGHT_WIDTH = 380;
const FILES_PREFERRED_WIDTH = 560;

function readStoredNumber(key: string, fallback: number): number {
  try {
    const raw = localStorage.getItem(key);
    if (raw === null) return fallback;
    const value = Number(raw);
    return Number.isFinite(value) && value > 0 ? value : fallback;
  } catch {
    return fallback;
  }
}

function readStoredBool(key: string, fallback: boolean): boolean {
  try {
    const raw = localStorage.getItem(key);
    return raw === null ? fallback : raw === "true";
  } catch {
    return fallback;
  }
}

export function clampRightWidth(width: number): number {
  const viewport = typeof window !== "undefined" ? window.innerWidth : 1440;
  const max = Math.max(300, Math.min(760, viewport - 1020));
  return Math.round(Math.max(280, Math.min(max, width)));
}

export function App() {
  const swarmsState = useWatchStore(selectSwarms);
  const swarmId = useWatchStore(selectSwarmId);
  const title = useWatchStore(selectTitle);
  const operator = useWatchStore(selectOperator);
  const channels = useWatchStore(selectChannels);
  const channelCounts = useWatchStore(selectChannelCounts);
  const workers = useWatchStore(selectWorkers);
  const posts = useWatchStore(selectPostItems);
  const postsVersion = useWatchStore((s) => s.posts.version);
  const activeChannel = useWatchStore(selectActiveChannel);
  const selectedWorker = useWatchStore(selectSelectedWorker);
  const connection = useWatchStore(selectConnection);
  const connectionReason = useWatchStore(selectConnectionReason);
  const rightTab = useWatchStore(selectRightTab);
  const rightPaneOpen = useWatchStore(selectRightPaneOpen);

  const [sidebarCollapsed, setSidebarCollapsed] = useState(() => readStoredBool(SIDEBAR_KEY, false));
  const [modelsOpen, setModelsOpen] = useState(false);
  const [metricsOpen, setMetricsOpen] = useState(false);
  const [rightWidth, setRightWidth] = useState(() =>
    clampRightWidth(readStoredNumber(RIGHT_WIDTH_KEY, DEFAULT_RIGHT_WIDTH)),
  );
  const [streamWidth, setStreamWidth] = useState(() =>
    clampRightWidth(readStoredNumber(STREAM_WIDTH_KEY, DEFAULT_RIGHT_WIDTH)),
  );
  const [resizingRight, setResizingRight] = useState(false);
  const boardStreamRef = useRef<StreamHandle | null>(null);
  const workerStreamRef = useRef<StreamHandle | null>(null);
  const streamEpochRef = useRef<number>(watchStore.getEpoch());
  const prevTabRef = useRef(rightTab);

  /**
   * Split-stream wiring (perf follow-up #1464/#1500):
   * - board stream `{swarm, worker: null}`: full snapshot once + posts/meta
   *   deltas; `handlersFor(epoch)` owns board state + the connection badge.
   * - worker stream `{swarm, worker, snapshot: false}`: worker_init /
   *   worker_events only; `workerHandlersFor(epoch)` ignores board frames and
   *   preserves pre-snapshot worker events across the board snapshot.
   * Both handlers are bound to the current swarm epoch; epoch changes reopen
   * both connections with fresh handlers.
   */
  const openStreams = useCallback((swarm: string | null, worker: string | null): void => {
    boardStreamRef.current?.close();
    workerStreamRef.current?.close();
    workerStreamRef.current = null;
    const epoch = watchStore.getEpoch();
    boardStreamRef.current = subscribeStream({
      swarm,
      worker: null,
      handlers: watchStore.handlersFor(epoch),
    });
    // Defer the worker stream until a worker is actually selected (avoids a
    // throwaway worker=null connection before the board snapshot picks one).
    if (worker) {
      workerStreamRef.current = subscribeStream({
        swarm,
        worker,
        snapshot: false,
        handlers: watchStore.workerHandlersFor(epoch),
      });
    }
    streamEpochRef.current = epoch;
  }, []);

  const openWorkerStream = useCallback((swarm: string | null, worker: string, epoch: number): void => {
    workerStreamRef.current?.close();
    workerStreamRef.current = subscribeStream({
      swarm,
      worker,
      snapshot: false,
      handlers: watchStore.workerHandlersFor(epoch),
    });
  }, []);

  useEffect(() => {
    try {
      localStorage.setItem(SIDEBAR_KEY, String(sidebarCollapsed));
    } catch {
      // storage unavailable
    }
  }, [sidebarCollapsed]);

  useEffect(() => {
    try {
      localStorage.setItem(RIGHT_WIDTH_KEY, String(rightWidth));
    } catch {
      // storage unavailable
    }
  }, [rightWidth]);

  useEffect(() => {
    try {
      localStorage.setItem(STREAM_WIDTH_KEY, String(streamWidth));
    } catch {
      // storage unavailable
    }
  }, [streamWidth]);

  // Boot + swarms + SSE connection lifecycle.
  useEffect(() => {
    let cancelled = false;
    const start = async (): Promise<void> => {
      try {
        const bootInfo = await fetchBoot();
        if (!cancelled) watchStore.setBoot(bootInfo);
      } catch {
        // older backend without /api/boot: UI falls back to safe defaults
      }
      try {
        const swarms = await fetchSwarms();
        if (!cancelled) watchStore.setSwarms(swarms);
      } catch {
        // snapshot from SSE can still populate the board
      }
      if (cancelled) return;
      const state = watchStore.getState();
      const activeSwarm =
        state.swarms?.activeSwarmId ?? state.swarms?.swarms[0]?.id ?? null;
      const worker = state.selectedWorker || state.boot?.defaultWorker || null;
      openStreams(activeSwarm, worker);
    };
    void start();
    return () => {
      cancelled = true;
      boardStreamRef.current?.close();
      workerStreamRef.current?.close();
      boardStreamRef.current = null;
      workerStreamRef.current = null;
    };
  }, [openStreams]);

  // Retarget the streams when the selected worker or active swarm changes.
  // Worker-only changes reconnect just the snapshot-less worker stream
  // (`snapshot=0`), never the 1.4 MB board snapshot; the board stream stays up.
  useEffect(() => {
    const state = watchStore.getState();
    const activeSwarm = state.swarms?.activeSwarmId ?? state.swarmId ?? null;
    const worker = selectedWorker || state.boot?.defaultWorker || null;
    if (streamEpochRef.current !== watchStore.getEpoch()) {
      openStreams(activeSwarm, worker);
      return;
    }
    // Board stream stays on its swarm connection; swarm switches go through
    // resetSwarm() + openStreams() (fresh epoch). Only the worker stream is
    // retargeted on selection change (snapshot=0, no board snapshot).
    if (!worker) {
      workerStreamRef.current?.close();
      workerStreamRef.current = null;
      return;
    }
    if (workerStreamRef.current) {
      workerStreamRef.current.setTarget({ swarm: activeSwarm, worker });
    } else {
      openWorkerStream(activeSwarm, worker, streamEpochRef.current);
    }
  }, [selectedWorker, swarmId, openStreams, openWorkerStream]);

  // Auto-widen the docked pane when Files becomes active; restore Stream width after.
  useEffect(() => {
    if (prevTabRef.current === rightTab) return;
    prevTabRef.current = rightTab;
    if (rightTab === "files") {
      setStreamWidth(rightWidth);
      setRightWidth(clampRightWidth(Math.max(rightWidth, FILES_PREFERRED_WIDTH)));
    } else {
      setRightWidth(clampRightWidth(streamWidth));
    }
  }, [rightTab, rightWidth, streamWidth]);

  const handleSelectSwarm = useCallback((id: string) => {
    const swarms = watchStore.getState().swarms;
    if (swarms) watchStore.setSwarms({ ...swarms, activeSwarmId: id });
    watchStore.resetSwarm();
    if (boardStreamRef.current || workerStreamRef.current) {
      openStreams(id, watchStore.getState().boot?.defaultWorker ?? null);
    }
  }, [openStreams]);

  const handleSelectChannel = useCallback((channel: string) => {
    watchStore.setActiveChannel(channel);
  }, []);

  const handleSelectWorker = useCallback((name: string) => {
    watchStore.focusWorker(name);
  }, []);

  const handleTabChange = useCallback((tab: "stream" | "files") => {
    watchStore.setRightTab(tab);
    watchStore.setRightPaneOpen(true);
  }, []);

  const handleOpenTab = useCallback((tab: "stream" | "files") => {
    watchStore.setRightTab(tab);
    watchStore.setRightPaneOpen(true);
  }, []);

  const handleCloseRight = useCallback(() => {
    watchStore.setRightPaneOpen(false);
  }, []);

  const handleToggleSidebar = useCallback(() => {
    setSidebarCollapsed((v) => !v);
  }, []);

  const handleOpenModels = useCallback(() => {
    setModelsOpen(true);
  }, []);

  const handleCloseModels = useCallback(() => {
    setModelsOpen(false);
  }, []);

  const handleOpenMetrics = useCallback(() => {
    setMetricsOpen((v) => !v);
  }, []);

  const handleWidthChange = useCallback((width: number) => {
    setRightWidth(clampRightWidth(width));
  }, []);

  const handleSendPost = useCallback(
    async (channel: string, text: string, attachments?: PostAttachment[]): Promise<PostResponse> => {
    const state = watchStore.getState();
    const epoch = state.epoch;
    const swarm = state.swarms?.activeSwarmId ?? state.swarmId ?? undefined;
    const res = await sendPost({
      swarm,
      channel,
      text,
      ...(attachments?.length
        ? { attachments: attachments.map((a) => ({ id: a.id, filename: a.filename })) }
        : {}),
    });
    // Drop a send response that lands after a swarm switch/reset: its seq
    // belongs to the old swarm and must not be appended into the new board.
    if (res && res.ok && res.post && watchStore.getEpoch() === epoch) {
      const latest = watchStore.getState();
      watchStore.applyPosts(
        {
          headSeq: Math.max(latest.headSeq, res.post.seq),
          posts: [res.post],
        },
        epoch,
      );
    }
    return res;
  },
    [],
  );

  const handleFetchPrompt = useCallback(
    async (worker: string, password: string): Promise<PromptResponse> => {
      const state = watchStore.getState();
      const swarm = state.swarms?.activeSwarmId ?? state.swarmId ?? "";
      return fetchPrompt({ swarm, worker, password });
    },
    [],
  );

  const activeSwarmId = swarmsState?.activeSwarmId ?? (swarmId || null);
  const defaultChannel = useMemo(() => {
    if (activeChannel && activeChannel !== "*" && channels.some((c) => c.name === activeChannel)) {
      return activeChannel;
    }
    const names = channels.map((c) => c.name);
    if (names.includes("main")) return "main";
    return names[0] ?? "main";
  }, [activeChannel, channels]);

  // Zero-prop store path: panes subscribe their own slices. Memoized elements
  // keep their identity across App re-renders so React skips them entirely.
  const resourcesNode = useMemo(
    () => <ResourcePanes onSelectWorker={handleSelectWorker} />,
    [handleSelectWorker],
  );

  const workersNode = useMemo(
    () => <WorkersPane onSelectWorker={handleSelectWorker} />,
    [handleSelectWorker],
  );

  const streamNode = useMemo(
    () => <StreamPanel onSelectWorker={handleSelectWorker} />,
    [handleSelectWorker],
  );

  const filesNode = useMemo(() => <FilesPanel active={rightTab === "files"} />, [rightTab]);

  const boardNode = (
    <Taskboard
      swarmTitle={title}
      posts={posts}
      postsVersion={postsVersion}
      operator={operator}
      workers={workers}
      channels={channels}
      activeChannel={activeChannel}
      defaultChannel={defaultChannel}
      rightOpen={rightPaneOpen}
      rightTab={rightTab}
      onOpenTab={handleOpenTab}
      onSendPost={handleSendPost}
      onFetchPrompt={handleFetchPrompt}
    />
  );

  return (
    <>
      <AppShell
      sidebar={{
        swarms: swarmsState?.swarms ?? [],
        activeSwarmId,
        onSelectSwarm: handleSelectSwarm,
        channels,
        channelCounts,
        activeChannel,
        onSelectChannel: handleSelectChannel,
        collapsed: sidebarCollapsed,
        onToggleCollapsed: handleToggleSidebar,
        connection,
        connectionReason,
        onOpenModels: handleOpenModels,
      }}
      resources={resourcesNode}
      workers={workersNode}
      board={boardNode}
      resizingRight={resizingRight}
      right={{
        tab: rightTab,
        onTabChange: handleTabChange,
        open: rightPaneOpen,
        width: rightWidth,
        onWidthChange: handleWidthChange,
        onClose: handleCloseRight,
        onResizeState: setResizingRight,
        clampWidth: clampRightWidth,
        stream: streamNode,
        files: filesNode,
      }}
      />
      <button className="metrics-fab board-tool-btn" onClick={handleOpenMetrics}>
        📈 Metrics
      </button>
      {modelsOpen ? (
        <Suspense fallback={null}>
          <ProvidersModelsPanel open={modelsOpen} onClose={handleCloseModels} />
        </Suspense>
      ) : null}
      {metricsOpen ? (
        <Suspense fallback={null}>
          <MetricsPanel workers={workers} onClose={handleOpenMetrics} />
        </Suspense>
      ) : null}
    </>
  );
}

export default App;
