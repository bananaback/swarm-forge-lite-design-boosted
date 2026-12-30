import type { ReactNode } from "react";
import type { ChannelInfo, OperatorInfo, WorkerInfo } from "../types";

const AGENT_PALETTE = [
  "#22d3ee", "#fbbf24", "#a78bfa", "#fb923c", "#60a5fa", "#f472b6", "#818cf8", "#facc15", "#c084fc", "#f87171",
];

// Operator display-name family: historical posts authored as "Vo Trong Tin"
// and new posts authored as "Tin" both resolve to the same operator identity.
const OPERATOR_NAME_FAMILY: Record<string, readonly string[]> = {
  tin: ["Tin", "Vo Trong Tin"],
  "vo trong tin": ["Tin", "Vo Trong Tin"],
};

/** Operator names/aliases used for highlighting, colors and known mentions. */
export function operatorNameAliases(operator?: OperatorInfo | null): string[] {
  const name = String(operator?.name || "").trim();
  if (!name) return [];
  const family = OPERATOR_NAME_FAMILY[name.toLowerCase()];
  if (!family) return [name];
  const out: string[] = [];
  for (const candidate of [name, ...family]) {
    if (candidate && !out.some((x) => x.toLowerCase() === candidate.toLowerCase())) out.push(candidate);
  }
  return out;
}

/** Deterministic author color matching the legacy taskboard palette. */
export function agentColor(name: string | null | undefined, operator?: OperatorInfo | null): string {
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
  for (let i = 0; i < name.length; i += 1) {
    h ^= name.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return AGENT_PALETTE[(h >>> 0) % AGENT_PALETTE.length] ?? "#a1a1aa";
}

const INLINE_RE = /(`[^`\n]+`|\*\*[^*\n]+\*\*|@#?[A-Za-z0-9_-]+|https?:\/\/[^\s)]+)/g;
const WORD_BOUNDARY_BEFORE = /[A-Za-z0-9_.\-]/;

/**
 * Names that render as mention pills in the chatbox: live/historical workers,
 * worker groups (prefix of `name-N` with >=2 members), the operator, special
 * roles (`all`, `coordinator`, `system`) and channels (`@#channel`).
 */
export function buildKnownMentionNames(
  workers: WorkerInfo[] | null | undefined,
  operator?: OperatorInfo | null,
  channels?: ChannelInfo[] | null,
): ReadonlySet<string> {
  const names = new Set<string>(["all", "coordinator", "system"]);
  for (const alias of operatorNameAliases(operator)) names.add(alias);
  const groups: Record<string, number> = {};
  for (const w of workers || []) {
    const name = w?.name;
    if (!name) continue;
    names.add(name);
    const m = /^(.+)-(\d+)$/.exec(name);
    if (m && m[1]) groups[m[1]] = (groups[m[1]] || 0) + 1;
  }
  for (const [g, count] of Object.entries(groups)) {
    if (count >= 2) names.add(g);
  }
  for (const c of channels || []) {
    if (c?.name) names.add(c.name);
  }
  return names;
}

function isBoundary(text: string, start: number): boolean {
  if (start <= 0) return true;
  return !WORD_BOUNDARY_BEFORE.test(text[start - 1] ?? "");
}

function renderInline(
  text: string,
  colorFor: (name: string) => string,
  keyPrefix: string,
  knownNames?: ReadonlySet<string>,
): ReactNode[] {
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
    } else if (
      token.startsWith("@") &&
      isBoundary(text, start) &&
      (!knownNames || knownNames.has(token.startsWith("@#") ? token.slice(2) : token.slice(1)))
    ) {
      const name = token.startsWith("@#") ? token.slice(2) : token.slice(1);
      const color = token.startsWith("@#") ? "#a1a1aa" : colorFor(name);
      nodes.push(
        <span key={key} className="mention" style={{ color }}>
          {token}
        </span>,
      );
    } else if (token.startsWith("@")) {
      // Email-like token (a@b.com) or unknown/pasted @name: keep as plain text.
      nodes.push(token);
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
  knownNames?: ReadonlySet<string>,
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
    blocks.push(<p key={key}>{renderInline(line, colorFor, key, knownNames)}</p>);
    i += 1;
  }
  return <>{blocks}</>;
}

export interface BoardMarkdownProps {
  text: string;
  colorFor?: (name: string) => string;
  knownNames?: ReadonlySet<string>;
}

export function BoardMarkdown({ text, colorFor, knownNames }: BoardMarkdownProps) {
  return <>{renderBoardMarkdown(text, colorFor, knownNames)}</>;
}
