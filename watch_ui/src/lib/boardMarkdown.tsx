import type { ReactNode } from "react";
import type { ChannelInfo, OperatorInfo, WorkerInfo } from "../types";
import { Markdown } from "./markdown";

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

/**
 * Board post GFM-ish markdown renderer backed by the safe React markdown AST
 * renderer (raw HTML literal; links restricted to http/https/mailto; mention
 * pills/colors injected through a safe callback). Returns React elements.
 */
export function renderBoardMarkdown(
  raw: string,
  colorFor: (name: string) => string = (name) => agentColor(name),
  knownNames?: ReadonlySet<string>,
): ReactNode {
  return (
    <div className="md">
      <Markdown
        text={String(raw ?? "")}
        mention={(name, isChannel) => {
          if (knownNames && !knownNames.has(name)) return null;
          return isChannel ? "#a1a1aa" : colorFor(name);
        }}
      />
    </div>
  );
}
