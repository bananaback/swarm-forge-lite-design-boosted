import type { ReactNode } from "react";
import type { OperatorInfo } from "../types";

const AGENT_PALETTE = [
  "#22d3ee", "#fbbf24", "#a78bfa", "#fb923c", "#60a5fa", "#f472b6", "#818cf8", "#facc15", "#c084fc", "#f87171",
];

/** Deterministic author color matching the legacy taskboard palette. */
export function agentColor(name: string | null | undefined, operator?: OperatorInfo | null): string {
  if (!name) return "#a1a1aa";
  if (operator && name === operator.name) return operator.color || "#34d399";
  if (name === "coordinator") return "#e4e4e7";
  if (name === "sentinel") return "#f59e0b";
  if (name === "system") return "#71717a";
  let h = 2166136261;
  for (let i = 0; i < name.length; i += 1) {
    h ^= name.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return AGENT_PALETTE[(h >>> 0) % AGENT_PALETTE.length] ?? "#a1a1aa";
}

const INLINE_RE = /(`[^`\n]+`|\*\*[^*\n]+\*\*|@#?[A-Za-z0-9_-]+|https?:\/\/[^\s)]+)/g;

function renderInline(text: string, colorFor: (name: string) => string, keyPrefix: string): ReactNode[] {
  const nodes: ReactNode[] = [];
  let last = 0;
  let index = 0;
  INLINE_RE.lastIndex = 0;
  let match: RegExpExecArray | null = INLINE_RE.exec(text);
  while (match !== null) {
    const start = match.index;
    if (start > last) nodes.push(text.slice(last, start));
    const token = match[0];
    const key = `${keyPrefix}-i${index}`;
    index += 1;
    if (token.startsWith("`") && token.endsWith("`")) {
      nodes.push(<code key={key}>{token.slice(1, -1)}</code>);
    } else if (token.startsWith("**") && token.endsWith("**")) {
      nodes.push(<strong key={key}>{token.slice(2, -2)}</strong>);
    } else if (token.startsWith("@")) {
      const name = token.startsWith("@#") ? token.slice(2) : token.slice(1);
      const color = token.startsWith("@#") ? "#a1a1aa" : colorFor(name.toLowerCase());
      nodes.push(
        <span key={key} className="mention" style={{ color }}>
          {token}
        </span>,
      );
    } else {
      nodes.push(
        <a key={key} href={token} target="_blank" rel="noopener noreferrer">
          {token}
        </a>,
      );
    }
    last = start + token.length;
    match = INLINE_RE.exec(text);
  }
  if (last < text.length) nodes.push(text.slice(last));
  return nodes;
}

/**
 * Board post markdown renderer: paragraphs, fenced code blocks, inline code,
 * bold, colored @mentions and links. Returns React elements (never raw HTML).
 */
export function renderBoardMarkdown(
  raw: string,
  colorFor: (name: string) => string = (name) => agentColor(name),
): ReactNode {
  const lines = String(raw ?? "").replace(/\r\n/g, "\n").split("\n");
  const blocks: ReactNode[] = [];
  let i = 0;
  let b = 0;
  while (i < lines.length) {
    const line = lines[i] ?? "";
    if (line.trim().startsWith("```")) {
      i += 1;
      const code: string[] = [];
      while (i < lines.length && !(lines[i] ?? "").trim().startsWith("```")) {
        code.push(lines[i] ?? "");
        i += 1;
      }
      if (i < lines.length) i += 1;
      blocks.push(
        <pre key={`b${b++}`} className="board-code">
          <code>{code.join("\n")}</code>
        </pre>,
      );
      continue;
    }
    if (line.trim() === "") {
      i += 1;
      continue;
    }
    const key = `b${b++}`;
    blocks.push(<p key={key}>{renderInline(line, colorFor, key)}</p>);
    i += 1;
  }
  return <>{blocks}</>;
}

export interface BoardMarkdownProps {
  text: string;
  colorFor?: (name: string) => string;
}

export function BoardMarkdown({ text, colorFor }: BoardMarkdownProps) {
  return <>{renderBoardMarkdown(text, colorFor)}</>;
}
