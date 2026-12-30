import { memo, useRef, useState } from "react";
import { agentColor, renderBoardMarkdown } from "../../lib/boardMarkdown";
import { fmtTime } from "../../lib/format";
import type { OperatorInfo, Post, PromptResponse } from "../../types";

export interface PostCardProps {
  post: Post;
  operator?: OperatorInfo | null;
  role?: string;
  color?: string;
  onFetchPrompt?: (worker: string, password: string) => Promise<PromptResponse>;
}

interface WelcomeFields {
  kind?: string;
  welcome?: { worker?: string; [key: string]: unknown };
}

type PromptStatus = "idle" | "locked" | "loading" | "ready" | "unavailable";

function PostCardImpl({ post, operator, role, color, onFetchPrompt }: PostCardProps) {
  const extra = post as Post & WelcomeFields;
  const isWelcome = extra.kind === "welcome";
  const worker = extra.welcome?.worker;
  const authorColor = isWelcome ? "#34d399" : color || agentColor(post.from, operator);
  const isOperatorPost = Boolean(operator && post.from === operator.name);
  const text = String(post.text || "");
  const head = text.slice(0, 140);
  const isRoomUpdate = /^@[A-Za-z0-9_-]+ \[room-update\]/i.test(text.trim());
  const isDone = !(post.from === "coordinator" || isOperatorPost) && (head.includes("[done]") || head.includes("[VERIFIED]"));
  const isErr = !(post.from === "coordinator" || isOperatorPost) && (head.includes("[error]") || head.includes("[blocked]"));

  const [promptOpen, setPromptOpen] = useState(false);
  const [promptText, setPromptText] = useState("");
  const [promptStatus, setPromptStatus] = useState<PromptStatus>("idle");
  const [password, setPassword] = useState("");
  const [authError, setAuthError] = useState("");
  const [busy, setBusy] = useState(false);
  const keyRef = useRef<HTMLInputElement | null>(null);

  const togglePrompt = (): void => {
    if (!worker) return;
    if (promptStatus === "ready") {
      setPromptOpen((v) => !v);
      return;
    }
    if (promptOpen && promptStatus !== "unavailable") {
      setPromptOpen(false);
      return;
    }
    setPromptOpen(true);
    setAuthError("");
    setPromptStatus("locked");
    setTimeout(() => keyRef.current?.focus(), 0);
  };

  const unlock = async (): Promise<void> => {
    if (!worker || busy) return;
    const key = password;
    if (!key) {
      keyRef.current?.focus();
      return;
    }
    if (!onFetchPrompt) {
      setPromptStatus("unavailable");
      return;
    }
    setBusy(true);
    setPromptStatus("loading");
    setAuthError("");
    try {
      const res = await onFetchPrompt(worker, key);
      if (res && typeof res.prompt === "string" && res.prompt) {
        setPromptText(res.prompt);
        setPromptStatus("ready");
        setPromptOpen(true);
        setPassword("");
      } else {
        setPromptStatus("locked");
        setAuthError(res?.error || "prompt unavailable");
      }
    } catch (e) {
      setPromptStatus("locked");
      const msg = e instanceof Error ? e.message : String(e);
      setAuthError(/password|403|forbidden/i.test(msg) ? "wrong password" : msg || "prompt unavailable");
    } finally {
      setBusy(false);
    }
  };

  const promptButtonLabel = (() => {
    if (promptStatus === "unavailable") return "▸ initial prompt unavailable";
    if (promptStatus === "ready" && promptOpen) return "▾ initial prompt (only you can see this)";
    if (promptOpen) return "▾ initial prompt (only you can see this)";
    return "▸ initial prompt (only you can see this)";
  })();

  return (
    <article
      className={`post${isWelcome ? " welcome" : ""}`}
      id={`post-${post.seq}`}
      style={{ borderLeftColor: authorColor }}
    >
      <div className="post-head">
        <span className="seq">#{post.seq}</span>
        <span className="author" style={{ color: authorColor }}>
          {post.from}
        </span>
        {role ? <span className="author-role mono">{role}</span> : null}
        <span className="ch-tag">#{post.channel}</span>
        {isRoomUpdate ? <span className="roomupd-badge">room update</span> : null}
        {isDone ? <span className="done-badge">done</span> : null}
        {isErr ? <span className="err-badge">blocked/err</span> : null}
        <span className="post-time mono">{fmtTime(post.timestamp)}</span>
      </div>
      <div className="post-body">
        {renderBoardMarkdown(text, (name) => agentColor(name, operator))}
      </div>
      {isWelcome && worker ? (
        <>
          <button className="prompt-toggle mono" type="button" onClick={togglePrompt} disabled={busy}>
            {promptButtonLabel}
          </button>
          {promptOpen && promptStatus === "ready" && promptText ? (
            <pre className="prompt-body">{promptText}</pre>
          ) : null}
          {promptOpen && promptStatus !== "ready" ? (
            <div className="prompt-unlock-row">
              <input
                ref={keyRef}
                className="prompt-key mono"
                type="password"
                placeholder="operator password"
                autoComplete="off"
                spellCheck={false}
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") {
                    e.preventDefault();
                    void unlock();
                  }
                  if (e.key === "Escape") {
                    e.preventDefault();
                    setPromptOpen(false);
                    setAuthError("");
                  }
                }}
              />
              <button
                className="prompt-unlock mono"
                type="button"
                disabled={busy || promptStatus === "loading"}
                onClick={() => void unlock()}
              >
                {busy ? "unlocking…" : "Unlock"}
              </button>
              <span className="prompt-error mono">{authError}</span>
            </div>
          ) : null}
        </>
      ) : null}
    </article>
  );
}

export const PostCard = memo(PostCardImpl, (prev, next) => {
  return (
    prev.post === next.post &&
    prev.operator?.name === next.operator?.name &&
    prev.operator?.color === next.operator?.color &&
    prev.role === next.role &&
    prev.color === next.color &&
    prev.onFetchPrompt === next.onFetchPrompt
  );
});
