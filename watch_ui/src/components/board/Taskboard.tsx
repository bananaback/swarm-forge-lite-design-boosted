import { memo, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { agentColor } from "../../lib/boardMarkdown";
import type {
  ChannelInfo,
  OperatorInfo,
  Post,
  PostResponse,
  PromptResponse,
  WorkerInfo,
} from "../../types";
import "./board.css";
import { Composer } from "./Composer";
import { PostCard } from "./PostCard";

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
  onSendPost: (channel: string, text: string) => Promise<PostResponse>;
  onFetchPrompt: (worker: string, password: string) => Promise<PromptResponse>;
}

interface BoardListProps {
  posts: Post[];
  version: number;
  operator?: OperatorInfo | null;
  roles: Map<string, string>;
  onFetchPrompt: (worker: string, password: string) => Promise<PromptResponse>;
}

const BoardList = memo(function BoardList({ posts, version, operator, roles, onFetchPrompt }: BoardListProps) {
  return (
    <div className="board-list" data-version={version}>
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
            onFetchPrompt={onFetchPrompt}
          />
        ))
      )}
    </div>
  );
});

export function Taskboard({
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
  const nearBottomRef = useRef(true);
  const [showJump, setShowJump] = useState(false);
  const lastCountRef = useRef(0);

  const visiblePosts = useMemo(() => {
    if (activeChannel === "*") return posts;
    return posts.filter((p) => p.channel === activeChannel);
  }, [posts, activeChannel, postsVersion]);

  const roles = useMemo(() => {
    const map = new Map<string, string>();
    if (operator) map.set(operator.name, operator.role || "Operator");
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
    el.scrollTop = el.scrollHeight;
    nearBottomRef.current = true;
    setShowJump(false);
  }, []);

  const onScroll = useCallback((): void => {
    const el = scrollRef.current;
    if (!el) return;
    const near = el.scrollHeight - el.scrollTop - el.clientHeight <= 44;
    nearBottomRef.current = near;
    setShowJump((prev) => (prev === !near ? prev : !near));
  }, []);

  useEffect(() => {
    scrollToBottom();
  }, [activeChannel, scrollToBottom]);

  useEffect(() => {
    const prev = lastCountRef.current;
    lastCountRef.current = visiblePosts.length;
    if (prev === 0 || visiblePosts.length <= prev) return;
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
      <div className="board-scroll" ref={scrollRef} onScroll={onScroll}>
        <BoardList
          posts={visiblePosts}
          version={postsVersion}
          operator={operator}
          roles={roles}
          onFetchPrompt={onFetchPrompt}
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
}
