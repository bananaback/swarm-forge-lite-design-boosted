import { useCallback, useEffect, useMemo, useRef, useState } from "react";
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
  selectActivity,
  selectBoot,
  selectChannelCounts,
  selectChannels,
  selectConnection,
  selectConnectionReason,
  selectOperator,
  selectPostItems,
  selectResources,
  selectRightPaneOpen,
  selectRightTab,
  selectSelectedWorker,
  selectSwarms,
  selectSwarmId,
  selectTimers,
  selectTitle,
  selectWorkers,
  watchStore,
} from "./state/watchStore";
import type { PostResponse, PromptResponse } from "./types";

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

function clampRightWidth(width: number): number {
  const viewport = typeof window !== "undefined" ? window.innerWidth : 1440;
  const max = Math.max(300, Math.min(760, viewport - 1020));
  return Math.round(Math.max(280, Math.min(max, width)));
}

export function App() {
  const swarmsState = useWatchStore(selectSwarms);
  const swarmId = useWatchStore(selectSwarmId);
  const boot = useWatchStore(selectBoot);
  const title = useWatchStore(selectTitle);
  const operator = useWatchStore(selectOperator);
  const channels = useWatchStore(selectChannels);
  const channelCounts = useWatchStore(selectChannelCounts);
  const workers = useWatchStore(selectWorkers);
  const resources = useWatchStore(selectResources);
  const activity = useWatchStore(selectActivity);
  const timers = useWatchStore(selectTimers);
  const posts = useWatchStore(selectPostItems);
  const postsVersion = useWatchStore((s) => s.posts.version);
  const activeChannel = useWatchStore(selectActiveChannel);
  const selectedWorker = useWatchStore(selectSelectedWorker);
  const connection = useWatchStore(selectConnection);
  const connectionReason = useWatchStore(selectConnectionReason);
  const rightTab = useWatchStore(selectRightTab);
  const rightPaneOpen = useWatchStore(selectRightPaneOpen);

  const [sidebarCollapsed, setSidebarCollapsed] = useState(() => readStoredBool(SIDEBAR_KEY, false));
  const [rightWidth, setRightWidth] = useState(() =>
    clampRightWidth(readStoredNumber(RIGHT_WIDTH_KEY, DEFAULT_RIGHT_WIDTH)),
  );
  const [streamWidth, setStreamWidth] = useState(() =>
    clampRightWidth(readStoredNumber(STREAM_WIDTH_KEY, DEFAULT_RIGHT_WIDTH)),
  );
  const [resizingRight, setResizingRight] = useState(false);
  const streamRef = useRef<StreamHandle | null>(null);
  const streamEpochRef = useRef<number>(watchStore.getEpoch());
  const prevTabRef = useRef(rightTab);

  /**
   * Open a fresh SSE connection whose handlers are bound to the current swarm
   * epoch. `WatchStream` keeps the handler object for the lifetime of the
   * connection, so epoch changes (swarm switch / reset) must recreate the
   * subscription rather than reusing old epoch-bound handlers.
   */
  const openStream = useCallback((swarm: string | null, worker: string | null): void => {
    streamRef.current?.close();
    const epoch = watchStore.getEpoch();
    const handle = subscribeStream({
      swarm,
      worker,
      handlers: watchStore.handlersFor(epoch),
    });
    streamRef.current = handle;
    streamEpochRef.current = epoch;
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
      openStream(activeSwarm, worker);
    };
    void start();
    return () => {
      cancelled = true;
      streamRef.current?.close();
      streamRef.current = null;
    };
  }, [openStream]);

  // Retarget the SSE stream when the selected worker or active swarm changes.
  useEffect(() => {
    const handle = streamRef.current;
    if (!handle) return;
    const state = watchStore.getState();
    const activeSwarm = state.swarms?.activeSwarmId ?? state.swarmId ?? null;
    const worker = selectedWorker || state.boot?.defaultWorker || null;
    if (streamEpochRef.current !== watchStore.getEpoch()) {
      openStream(activeSwarm, worker);
      return;
    }
    handle.setTarget({ swarm: activeSwarm, worker });
  }, [selectedWorker, swarmId, openStream]);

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
    if (streamRef.current) {
      openStream(id, watchStore.getState().boot?.defaultWorker ?? null);
    }
  }, [openStream]);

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

  const handleWidthChange = useCallback((width: number) => {
    setRightWidth(clampRightWidth(width));
  }, []);

  const handleSendPost = useCallback(async (channel: string, text: string): Promise<PostResponse> => {
    const state = watchStore.getState();
    const swarm = state.swarms?.activeSwarmId ?? state.swarmId ?? undefined;
    const res = await sendPost({ swarm, channel, text });
    if (res && res.ok && res.post) {
      const latest = watchStore.getState();
      watchStore.applyPosts({
        headSeq: Math.max(latest.headSeq, res.post.seq),
        posts: [res.post],
      });
    }
    return res;
  }, []);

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

  const resourcesNode = useMemo(
    () => (
      <ResourcePanes
        resources={resources}
        activity={activity}
        operator={operator}
        onSelectWorker={handleSelectWorker}
      />
    ),
    [resources, activity, operator, handleSelectWorker],
  );

  const workersNode = useMemo(
    () => (
      <WorkersPane
        workers={workers}
        timers={timers}
        selectedWorker={selectedWorker}
        operator={operator}
        onSelectWorker={handleSelectWorker}
      />
    ),
    [workers, timers, selectedWorker, operator, handleSelectWorker],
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
        onToggleCollapsed: () => setSidebarCollapsed((v) => !v),
        connection,
        connectionReason,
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
        stream: streamNode,
        files: filesNode,
      }}
    />
  );
}

export default App;
