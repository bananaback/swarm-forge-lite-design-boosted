import { memo } from "react";
import type { WorkerInfo } from "../../types";

export interface MentionItem {
  value: string;
  kind: "worker" | "group" | "all" | "command";
  hint: string;
}

export interface MentionContext {
  start: number;
  end: number;
  query: string;
  mode: "mention" | "command";
}

export function mentionCandidates(workers: WorkerInfo[]): MentionItem[] {
  const out: MentionItem[] = [];
  const live = (workers || []).filter((w) => w.state !== "killed");
  for (const w of live) out.push({ value: w.name, kind: "worker", hint: w.role || w.state || "worker" });
  const groups: Record<string, string[]> = {};
  for (const w of live) {
    const m = /^(.+)-(\d+)$/.exec(w.name || "");
    if (m && m[1]) (groups[m[1]] = groups[m[1]] || []).push(w.name);
  }
  for (const [g, members] of Object.entries(groups)) {
    if (members.length >= 2 && !live.some((w) => w.name === g)) {
      out.push({ value: g, kind: "group", hint: `group · ${members.join(", ")}` });
    }
  }
  out.push({ value: "all", kind: "all", hint: "wake every worker" });
  return out;
}

export function commandCandidates(): MentionItem[] {
  return [{ value: "room-update", kind: "command", hint: "start a room-improvement task (pings @atlas)" }];
}

export function fuzzyScore(query: string, text: string): number {
  const q = String(query || "").toLowerCase();
  const t = String(text || "").toLowerCase();
  if (!q) return 0;
  if (t.startsWith(q)) return 1000 - t.length;
  const idx = t.indexOf(q);
  if (idx >= 0) return 600 - idx * 10 - t.length;
  let ti = 0;
  let gaps = 0;
  let first = -1;
  for (let qi = 0; qi < q.length; qi += 1) {
    const next = t.indexOf(q[qi] ?? "", ti);
    if (next < 0) return -1;
    if (first < 0) first = next;
    gaps += next - ti;
    ti = next + 1;
  }
  return 300 - gaps * 5 - first * 2 - t.length;
}

export function filteredMentions(query: string, workers: WorkerInfo[]): MentionItem[] {
  const scored = mentionCandidates(workers)
    .map((c, i) => ({ c, i, score: fuzzyScore(query, c.value) }))
    .filter((x) => x.score >= 0);
  scored.sort((a, b) => b.score - a.score || a.i - b.i || a.c.value.localeCompare(b.c.value));
  return scored.map((x) => x.c);
}

export function filteredCommands(query: string): MentionItem[] {
  const scored = commandCandidates()
    .map((c, i) => ({ c, i, score: fuzzyScore(query, c.value) }))
    .filter((x) => x.score >= 0);
  scored.sort((a, b) => b.score - a.score || a.i - b.i);
  return scored.map((x) => x.c);
}

export function mentionContextAt(text: string, caret: number): MentionContext | null {
  const before = String(text || "").slice(0, caret);
  const cmd = /^\s*\/([A-Za-z-]*)$/.exec(before);
  if (cmd) {
    return { start: before.lastIndexOf("/"), end: caret, query: cmd[1] ?? "", mode: "command" };
  }
  const m = /(^|[\s(])@([A-Za-z0-9_-]*)$/.exec(before);
  if (!m) return null;
  const query = m[2] ?? "";
  return { start: before.length - query.length - 1, end: caret, query, mode: "mention" };
}

export interface MentionMenuProps {
  items: MentionItem[];
  activeIndex: number;
  mode: "mention" | "command";
  onPick: (index: number) => void;
  onHover: (index: number) => void;
}

export const MentionMenu = memo(function MentionMenu({ items, activeIndex, mode, onPick, onHover }: MentionMenuProps) {
  return (
    <div className="mention-menu" role="listbox" aria-label={mode === "command" ? "Commands" : "Mention candidates"}>
      {items.length === 0 ? (
        <div className="mention-empty">{mode === "command" ? "No matching command" : "No matching agent"}</div>
      ) : (
        items.map((item, index) => (
          <div
            key={`${item.kind}-${item.value}`}
            className={`mention-item${index === activeIndex ? " active" : ""}`}
            role="option"
            aria-selected={index === activeIndex}
            onMouseEnter={() => onHover(index)}
            onMouseDown={(e) => {
              e.preventDefault();
              onPick(index);
            }}
          >
            <span className="mention-name mono">
              {mode === "command" ? "/" : "@"}
              {item.value}
            </span>
            <span className="mention-hint">{item.hint || (item.kind === "all" ? "everyone" : "agent")}</span>
          </div>
        ))
      )}
    </div>
  );
});
