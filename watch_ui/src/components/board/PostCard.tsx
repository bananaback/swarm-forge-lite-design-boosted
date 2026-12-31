import { memo, useRef, useState } from "react";
import { agentColor, operatorNameAliases, renderBoardMarkdown } from "../../lib/boardMarkdown";
import { fmtTime } from "../../lib/format";
import type { OperatorInfo, Post, PostAttachment, PromptResponse } from "../../types";

export interface PostCardProps {
  post: Post;
  operator?: OperatorInfo | null;
  role?: string;
  color?: string;
  knownMentions?: ReadonlySet<string>;
  onFetchPrompt?: (worker: string, password: string) => Promise<PromptResponse>;
}

function attachmentUrl(attachment: PostAttachment): string {
  const url = String(attachment.url || "");
  if (url.startsWith("/api/attachments/")) return url;
  return `/api/attachments/${encodeURIComponent(String(attachment.id || ""))}`;
}

function PostThumb({ att }: { att: PostAttachment }) {
  const [broken, setBroken] = useState(false);
  const url = attachmentUrl(att);
  const label = String(att.filename || "attached image");
  return (
    <a
      className={`post-att${broken ? " broken" : ""}`}
      href={url}
      target="_blank"
      rel="noopener noreferrer"
      title={label}
    >
      {broken ? (
        <span className="post-att-fail">unavailable</span>
      ) : (
        <img src={url} alt={label} loading="lazy" decoding="async" onError={() => setBroken(true)} />
      )}
    </a>
  );
}

interface WelcomeFields {
  kind?: string;
  welcome?: { worker?: string; [key: string]: unknown };
}

type PromptStatus = "idle" | "locked" | "loading" | "ready" | "unavailable";

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

/** Ignore mentions quoted inside fenced/inline code or URLs. */
function stripCodeAndUrls(text: string): string {
  return text
    .replace(/```[\s\S]*?```/g, "\n")
    .replace(/`[^`\n]+`/g, " ")
    .replace(/https?:\/\/[^\s)]+/g, " ");
}

const LINE_PREFIX = /^(?:\s*(?:[>#*+\-]+|\d+[.)])\s*)*\s*/;
const LEADING_MENTION = /^@#?[A-Za-z0-9][A-Za-z0-9_-]*/;
const LEADING_SEPARATOR = /^[\s,;&/:]+/;
const LEADING_STATUS = /^(?:\[(?:done|blocked|error|verified|standby|room-update)\]\s*)+/i;

/**
 * Classify a post for operator highlights (#1843):
 *  - "own": the post author is the operator (`from === operator.name`)
 *  - "addressed": a line (after optional whitespace / markdown quote, bullet
 *    or heading markers) OPENS with a run of @mentions that includes
 *    `@<operator.name>` (case-insensitive, spaces allowed) or the `@operator`
 *    fallback — e.g. `@Vo Trong Tin — …` or `@orion @Vo Trong Tin — …`.
 *    Inline mentions later in prose (examples, review text) do not count,
 *    and boundary guards keep `@Vo Trong Tin2` / `a@Vo Trong Tin` /
 *    `@operator.example` from matching.
 */
export function operatorPostHighlight(
  from: string,
  text: string,
  operator?: OperatorInfo | null,
): "own" | "addressed" | null {
  if (!operator) return null;
  const aliases = operatorNameAliases(operator);
  if (aliases.some((alias) => alias === from)) return "own";
  const body = stripCodeAndUrls(String(text || ""));
  if (!body.includes("@")) return null;
  const candidates = new Set<string>(aliases);
  candidates.add("operator");
  const patterns = Array.from(candidates, (candidate) =>
    new RegExp(`^@${escapeRegExp(candidate)}(?![A-Za-z0-9_-]|\\.[A-Za-z0-9])`, "iu"),
  );
  for (const line of body.split("\n")) {
    let lead = line.replace(LINE_PREFIX, "");
    // Only the leading run of @mentions counts (e.g. "@orion @Vo Trong Tin —").
    while (lead.startsWith("@")) {
      for (const re of patterns) {
        if (re.test(lead)) return "addressed";
      }
      const token = LEADING_MENTION.exec(lead);
      if (!token) break;
      lead = lead.slice(token[0].length).replace(LEADING_SEPARATOR, "").replace(LEADING_STATUS, "").replace(LEADING_SEPARATOR, "");
    }
  }
  return null;
}

function PostCardImpl({ post, operator, role, color, knownMentions, onFetchPrompt }: PostCardProps) {
  const extra = post as Post & WelcomeFields;
  const isWelcome = extra.kind === "welcome";
  const worker = extra.welcome?.worker;
  const authorColor = isWelcome ? "#34d399" : color || agentColor(post.from, operator);
  const text = String(post.text || "");
  const highlight = operatorPostHighlight(post.from, text, operator);
  const isOperatorPost = highlight === "own";
  const isAddressedToOperator = highlight === "addressed";
  const borderColor = isOperatorPost ? "#38bdf8" : isAddressedToOperator ? "#4ade80" : authorColor;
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
      className={`post${isWelcome ? " welcome" : ""}${isOperatorPost ? " operator-own" : ""}${isAddressedToOperator ? " addressed-to-operator" : ""}`}
      id={`post-${post.seq}`}
      style={{ borderLeftColor: borderColor }}
    >
      <div className="post-head">
        <span className="seq">#{post.seq}</span>
        <span className="author" style={{ color: authorColor }}>
          {post.from}
        </span>
        {role ? <span className="author-role mono">{role}</span> : null}
        {isOperatorPost ? <span className="op-badge you-badge">you</span> : null}
        {isAddressedToOperator ? <span className="op-badge to-you-badge">to you</span> : null}
        <span className="ch-tag">#{post.channel}</span>
        {isRoomUpdate ? <span className="roomupd-badge">room update</span> : null}
        {isDone ? <span className="done-badge">done</span> : null}
        {isErr ? <span className="err-badge">blocked/err</span> : null}
        <span className="post-time mono">{fmtTime(post.timestamp)}</span>
      </div>
      <div className="post-body">
        {renderBoardMarkdown(text, (name) => agentColor(name, operator), knownMentions)}
      </div>
      {Array.isArray(post.attachments) && post.attachments.length > 0 ? (
        <div className="post-atts">
          {post.attachments
            .filter(
              (att): att is PostAttachment =>
                !!att && typeof att.id === "string" && att.id.trim() !== "",
            )
            .slice(0, 4)
            .map((att) => (
              <PostThumb key={att.id} att={att} />
            ))}
        </div>
      ) : null}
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
    prev.knownMentions === next.knownMentions &&
    prev.onFetchPrompt === next.onFetchPrompt
  );
});
