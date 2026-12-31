import { memo, useLayoutEffect, useRef } from "react";
import type { WorkerEvent } from "../../types";
import { Markdown } from "../../lib/markdown";
import { fmtTime } from "../../lib/format";

/** Legacy stream filter: status/session/usage lines are bookkeeping, not stream cards. */
export function shouldShowEvent(event: WorkerEvent | null | undefined): boolean {
  return Boolean(event && event.type !== "status" && event.type !== "session" && event.type !== "usage");
}

/** Extract the display text for a tool_result event (legacy precedence). */
export function extractResultText(event: WorkerEvent): string {
  const r =
    event.result ??
    event.output ??
    event.content ??
    event.stdout ??
    event.stderr ??
    "";
  if (typeof r === "string") return r;
  try {
    return JSON.stringify(r, null, 2);
  } catch {
    return String(r);
  }
}

function eventKind(event: WorkerEvent): string {
  const type = event.type || "event";
  switch (type) {
    case "thinking":
      return "thinking";
    case "reasoning_delta":
      return "thinking · live";
    case "assistant_delta":
      return "streaming";
    case "tool_call":
      return `tool → ${event.tool || ""}`;
    case "tool_result":
      return `tool ← ${event.status || "done"}`;
    case "text":
    case "final":
      return type;
    case "error":
      return "error";
    default:
      return type;
  }
}

function eventText(event: WorkerEvent): string {
  const type = event.type || "event";
  if (type === "thinking") return event.text || "";
  if (type === "tool_call") {
    const input = event.input || {};
    const direct = input.command || input.description || input.file_path;
    if (typeof direct === "string") return direct;
    try {
      return JSON.stringify(input, null, 2);
    } catch {
      return String(input);
    }
  }
  if (type === "tool_result") return extractResultText(event);
  if (type === "text" || type === "final") return event.text || "";
  if (type === "error") {
    return event.error || event.message || event.text || safeJson(event);
  }
  return event.text || event.message || safeJson(event);
}

function safeJson(event: WorkerEvent): string {
  try {
    return JSON.stringify(event, null, 2);
  } catch {
    return String(event);
  }
}

export interface EventCardProps {
  event: WorkerEvent;
  workerColor: string;
}

/**
 * One worker stream event card (thinking / tool_call / tool_result / text /
 * final / error / fallback). Memoized so live appends only render new cards.
 */
export const EventCard = memo(
  function EventCard({ event: e, workerColor }: EventCardProps) {
    const type = e.type || "event";
    const kind = eventKind(e);
    const txt = eventText(e);
    const isMarkdown =
      type === "text" ||
      type === "final" ||
      type === "thinking" ||
      type === "assistant_delta" ||
      type === "reasoning_delta";
    const preRef = useRef<HTMLPreElement | null>(null);
    const mdRef = useRef<HTMLDivElement | null>(null);
    const pinRef = useRef(true);
    useLayoutEffect(() => {
      if (!pinRef.current) return;
      const el = mdRef.current ?? preRef.current;
      if (el) el.scrollTop = el.scrollHeight;
    }, [txt]);
    const onPreScroll = () => {
      const el = mdRef.current ?? preRef.current;
      if (!el) return;
      pinRef.current = el.scrollHeight - el.scrollTop - el.clientHeight <= 24;
    };
    const borderColor =
      type === "final" || type === "tool_result"
        ? "var(--done-green, #22c55e)"
        : type === "error"
          ? "var(--err-red, #fb7185)"
          : workerColor;
    const stamp = e.turn ? `t${e.turn}s${e.step ?? 0}` : fmtTime(e.ts);
    return (
      <div className={`ev ${type}`} style={{ borderLeftColor: borderColor }}>
        <div className="ev-head">
          <span className="ev-kind">{kind}</span>
          <span className="mono">{stamp}</span>
        </div>
        {txt ? (
          isMarkdown ? (
            <div
              ref={mdRef}
              className="ev-md md"
              onScroll={onPreScroll}
            >
              <Markdown text={txt} />
            </div>
          ) : (
            <pre ref={preRef} onScroll={onPreScroll}>
              {txt}
            </pre>
          )
        ) : null}
      </div>
    );
  },
  (prev, next) => prev.event === next.event && prev.workerColor === next.workerColor,
);

export default EventCard;
