import {
  memo,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type RefObject,
} from "react";
import { agentColor, buildKnownMentionNames, operatorNameAliases } from "../../lib/boardMarkdown";
import type {
  ChannelInfo,
  OperatorInfo,
  Post,
  PostAttachment,
  PostResponse,
  PromptResponse,
  WorkerInfo,
} from "../../types";
import "./board.css";
import { Composer } from "./Composer";
import { PostCard } from "./PostCard";

const INITIAL_WINDOW = 200;
const WINDOW_STEP = 200;

export interface TaskboardProps {
  swarmTitle: string;
  posts: Post[];
  postsVersion: number;
  operator?: OperatorInfo | null;
  workers: WorkerInfo[];
  channels: ChannelInfo[];
  activeChannel: string;
  defaultChannel: string;
  rightOpen: boolean;
  rightTab: "stream" | "files";
  onOpenTab: (tab: "stream" | "files") => void;
  onSendPost: (channel: string, text: string, attachments?: PostAttachment[]) => Promise<PostResponse>;
  onFetchPrompt: (worker: string, password: string) => Promise<PromptResponse>;
}

interface BoardListProps {
  posts: Post[];
  version: number;
  operator?: OperatorInfo | null;
  roles: Map<string, string>;
  knownMentions: ReadonlySet<string>;
  onFetchPrompt: (worker: string, password: string) => Promise<PromptResponse>;
  listRef?: RefObject<HTMLDivElement | null>;
}

const BoardList = memo(function BoardList({
  posts,
  version,
  operator,
  roles,
  knownMentions,
  onFetchPrompt,
  listRef,
}: BoardListProps) {
  return (
    <div className="board-list" data-version={version} ref={listRef}>
      {posts.length === 0 ? (
        <div className="board-empty">No posts in this channel yet.</div>
      ) : (
        posts.map((post) => (
          <PostCard
            key={post.seq}
            post={post}
            operator={operator}
            role={roles.get(post.from) || ""}
            color={agentColor(post.from, operator)}
            knownMentions={knownMentions}
            onFetchPrompt={onFetchPrompt}
          />
        ))
      )}
    </div>
  );
});

export const Taskboard = memo(function Taskboard({
  swarmTitle,
  posts,
  postsVersion,
  operator,
  workers,
  channels,
  activeChannel,
  defaultChannel,
  rightOpen,
  rightTab,
  onOpenTab,
  onSendPost,
  onFetchPrompt,
}: TaskboardProps) {
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const listRef = useRef<HTMLDivElement | null>(null);
  const nearBottomRef = useRef(true);
  const programmaticRef = useRef(false);
  const scrollRafRef = useRef<number | null>(null);
  const [showJump, setShowJump] = useState(false);
  const lastCountRef = useRef(0);
  const [windowLimit, setWindowLimit] = useState(INITIAL_WINDOW);
  const anchorRef = useRef<{
    lastHeight: number;
    top: number;
    firstSeq: number | null;
    startedAt: number;
  } | null>(null);
  const anchorTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const visiblePosts = useMemo(() => {
    if (activeChannel === "*") return posts;
    return posts.filter((p) => p.channel === activeChannel);
  }, [posts, activeChannel, postsVersion]);

  const knownMentions = useMemo(
    () => buildKnownMentionNames(workers, operator, channels),
    [workers, operator, channels],
  );

  const hiddenCount = Math.max(0, visiblePosts.length - windowLimit);
  const shownPosts = useMemo(
    () => (hiddenCount > 0 ? visiblePosts.slice(hiddenCount) : visiblePosts),
    [visiblePosts, hiddenCount],
  );

  const roles = useMemo(() => {
    const map = new Map<string, string>();
    if (operator) {
      const operatorRole = operator.role || "Operator";
      for (const alias of operatorNameAliases(operator)) map.set(alias, operatorRole);
    }
    map.set("coordinator", "Coordinator");
    map.set("system", "System");
    for (const w of workers || []) map.set(w.name, w.role || "");
    return map;
  }, [workers, operator]);

  const workingCount = useMemo(
    () => (workers || []).filter((w) => w.state === "working").length,
    [workers],
  );

  const scrollToBottom = useCallback((): void => {
    const el = scrollRef.current;
    if (!el) return;
    nearBottomRef.current = true;
    setShowJump(false);
    programmaticRef.current = true;
    el.scrollTop = el.scrollHeight;
    if (scrollRafRef.current !== null) cancelAnimationFrame(scrollRafRef.current);
    // content-visibility rows resolve over a few frames; retry until the
    // measured scrollHeight settles, then release the onScroll guard.
    let frames = 0;
    const step = (): void => {
      const node = scrollRef.current;
      if (node) node.scrollTop = node.scrollHeight;
      frames += 1;
      if (frames < 5) {
        scrollRafRef.current = requestAnimationFrame(step);
      } else {
        scrollRafRef.current = null;
        programmaticRef.current = false;
      }
    };
    scrollRafRef.current = requestAnimationFrame(step);
  }, []);

  const onScroll = useCallback((): void => {
    if (programmaticRef.current) return;
    const el = scrollRef.current;
    if (!el) return;
    const near = el.scrollHeight - el.scrollTop - el.clientHeight <= 44;
    nearBottomRef.current = near;
    setShowJump((prev) => (prev === !near ? prev : !near));
  }, []);

  const clearAnchor = useCallback((): void => {
    if (anchorTimerRef.current) {
      clearTimeout(anchorTimerRef.current);
      anchorTimerRef.current = null;
    }
    anchorRef.current = null;
    programmaticRef.current = false;
  }, []);

  const loadOlder = useCallback((): void => {
    const el = scrollRef.current;
    if (!el) return;
    if (anchorTimerRef.current) {
      clearTimeout(anchorTimerRef.current);
      anchorTimerRef.current = null;
    }
    anchorRef.current = {
      lastHeight: el.scrollHeight,
      top: el.scrollTop,
      firstSeq: shownPosts[0]?.seq ?? null,
      startedAt: Date.now(),
    };
    programmaticRef.current = true;
    setWindowLimit((limit) => Math.min(visiblePosts.length, limit + WINDOW_STEP));
    // Fallback release; each ResizeObserver height change resets a short quiet
    // timer so the anchor survives content-visibility rows settling.
    anchorTimerRef.current = setTimeout(clearAnchor, 600);
  }, [visiblePosts.length, shownPosts, clearAnchor]);

  // Keep pinned-to-bottom when CV rows above resolve after mount/append, and
  // keep the visual anchor while prepended "Load older" rows settle.
  useEffect(() => {
    const el = scrollRef.current;
    const list = listRef.current;
    if (!el || !list || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(() => {
      const anchor = anchorRef.current;
      if (anchor) {
        const h = el.scrollHeight;
        if (h !== anchor.lastHeight) {
          el.scrollTop += h - anchor.lastHeight;
          anchor.lastHeight = h;
          if (Date.now() - anchor.startedAt < 2000) {
            if (anchorTimerRef.current) clearTimeout(anchorTimerRef.current);
            anchorTimerRef.current = setTimeout(clearAnchor, 160);
          }
        }
        return;
      }
      if (nearBottomRef.current) el.scrollTop = el.scrollHeight;
    });
    ro.observe(list);
    return () => ro.disconnect();
  }, [clearAnchor]);

  useEffect(() => {
    return () => {
      if (scrollRafRef.current !== null) cancelAnimationFrame(scrollRafRef.current);
      clearAnchor();
    };
  }, [clearAnchor]);

  // Reset the tail window whenever the viewed channel changes.
  useEffect(() => {
    clearAnchor();
    setWindowLimit(INITIAL_WINDOW);
    lastCountRef.current = 0;
    nearBottomRef.current = true;
    scrollToBottom();
  }, [activeChannel, scrollToBottom, clearAnchor]);

  // Prepending older posts must keep the visual position stable.
  useLayoutEffect(() => {
    const anchor = anchorRef.current;
    if (!anchor) return;
    const firstSeq = shownPosts[0]?.seq ?? null;
    if (firstSeq === anchor.firstSeq) return;
    const el = scrollRef.current;
    if (!el) return;
    const h = el.scrollHeight;
    el.scrollTop = anchor.top + (h - anchor.lastHeight);
    anchor.lastHeight = h;
    anchor.firstSeq = firstSeq;
  }, [shownPosts]);

  // Initial snapshot: prev === 0 must scroll to the latest post (aria P0-1).
  useEffect(() => {
    const prev = lastCountRef.current;
    lastCountRef.current = visiblePosts.length;
    if (visiblePosts.length === 0) return;
    if (prev === 0) {
      scrollToBottom();
      return;
    }
    if (visiblePosts.length <= prev) return;
    if (nearBottomRef.current) scrollToBottom();
    else setShowJump(true);
  }, [visiblePosts.length, scrollToBottom]);

  const filesActive = rightOpen && rightTab === "files";

  return (
    <main className="board-pane">
      <div className="board-head">
        <div className="board-title-wrap">
          <span className="board-label">Taskboard</span>
          <span className="board-title" title={swarmTitle}>
            {swarmTitle || "Connecting…"}
          </span>
        </div>
        <span className="board-stats">
          {workingCount} live · {posts.length} posts
        </span>
        <div className="board-actions">
          <button
            className={`board-tool-btn${filesActive ? " active" : ""}`}
            type="button"
            title="Browse and watch files in the docked right pane"
            onClick={() => onOpenTab("files")}
          >
            📁 Files
          </button>
          <button
            className={`board-tool-btn${rightOpen && rightTab === "stream" ? " active" : ""}`}
            type="button"
            title="Open live stream panel"
            onClick={() => onOpenTab("stream")}
          >
            ⚡ Stream
          </button>
        </div>
      </div>
      <div
        className="board-scroll"
        ref={scrollRef}
        onScroll={onScroll}
        onWheel={clearAnchor}
        onTouchStart={clearAnchor}
        onPointerDown={clearAnchor}
      >
        {hiddenCount > 0 ? (
          <div className="board-older-wrap">
            <button className="board-older-btn" type="button" onClick={loadOlder}>
              ↑ Load {Math.min(WINDOW_STEP, hiddenCount)} older ({hiddenCount} hidden)
            </button>
          </div>
        ) : null}
        <BoardList
          posts={shownPosts}
          version={postsVersion}
          operator={operator}
          roles={roles}
          knownMentions={knownMentions}
          onFetchPrompt={onFetchPrompt}
          listRef={listRef}
        />
      </div>
      <button
        className={`jump-btn${showJump ? " show" : ""}`}
        type="button"
        onClick={scrollToBottom}
      >
        ↓ Latest
      </button>
      <Composer
        channels={channels}
        workers={workers}
        operator={operator}
        defaultChannel={defaultChannel}
        activeChannel={activeChannel}
        onSend={onSendPost}
      />
    </main>
  );
});
