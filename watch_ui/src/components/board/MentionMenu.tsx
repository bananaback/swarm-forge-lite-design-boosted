import { memo } from "react";
import type { ChannelInfo, WorkerInfo } from "../../types";

export interface MentionItem {
  value: string;
  kind: "worker" | "group" | "channel" | "all" | "command";
  hint: string;
}

export interface MentionContext {
  start: number;
  end: number;
  query: string;
  mode: "mention" | "command";
}

export function mentionCandidates(workers: WorkerInfo[], channels: ChannelInfo[] = []): MentionItem[] {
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
  for (const c of channels || []) {
    if (c?.name) out.push({ value: `#${c.name}`, kind: "channel", hint: c.topic || "channel" });
  }
  out.push({ value: "all", kind: "all", hint: "wake every worker" });
  return out;
}

export function commandCandidates(): MentionItem[] {
  return [{ value: "room-update", kind: "command", hint: "start a room-improvement task (pings @orion)" }];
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

export function filteredMentions(
  query: string,
  workers: WorkerInfo[],
  channels: ChannelInfo[] = [],
): MentionItem[] {
  const scored = mentionCandidates(workers, channels)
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
  const m = /(^|[\s(])@(#?[A-Za-z0-9_-]*)$/.exec(before);
  if (!m) return null;
  const query = m[2] ?? "";
  return { start: before.length - query.length - 1, end: caret, query, mode: "mention" };
}

/**
 * Scan @tokens the same way the backend's parse_mentions does (email-safe:
 * a word char immediately before @ means it is not a mention).
 */
function scanMentionTokens(text: string): Array<{ raw: string; index: number; prefix: string }> {
  const out: Array<{ raw: string; index: number; prefix: string }> = [];
  const re = /(^|[^A-Za-z0-9._+-])@(#?[A-Za-z0-9][A-Za-z0-9_-]*)/g;
  let match: RegExpExecArray | null = re.exec(text);
  while (match !== null) {
    out.push({ prefix: match[1] ?? "", raw: match[2] ?? "", index: match.index });
    match = re.exec(text);
  }
  return out;
}

/** Keep only confirmed tags that still appear as an @token in the text. */
export function filterConfirmedTags(text: string, tags: readonly string[]): string[] {
  if (!text || tags.length === 0) return [];
  const present = new Set(scanMentionTokens(text).map((t) => t.raw.toLowerCase()));
  return tags.filter((tag) => present.has(tag.toLowerCase()));
}

export interface MentionTextSegment {
  text: string;
  mention: boolean;
}

/**
 * Split composer text into plain / confirmed-mention segments for the inline
 * highlight overlay behind the textarea. Only Tab/click-confirmed tags are
 * highlighted; layout-affecting styles (padding/border) are not applied to the
 * overlay spans so text positions stay identical to the textarea.
 */
export function highlightMentionSegments(
  text: string,
  confirmed: readonly string[],
): MentionTextSegment[] {
  const source = String(text ?? "");
  if (!source) return [];
  const allowed = new Set((confirmed || []).map((tag) => tag.toLowerCase()));
  if (allowed.size === 0) return [{ text: source, mention: false }];
  const tokens = scanMentionTokens(source);
  const segments: MentionTextSegment[] = [];
  let cursor = 0;
  for (const token of tokens) {
    if (!allowed.has(token.raw.toLowerCase())) continue;
    const start = token.index + token.prefix.length;
    const end = start + 1 + token.raw.length;
    if (start > cursor) segments.push({ text: source.slice(cursor, start), mention: false });
    segments.push({ text: source.slice(start, end), mention: true });
    cursor = end;
  }
  if (cursor < source.length) segments.push({ text: source.slice(cursor), mention: false });
  return segments.length > 0 ? segments : [{ text: source, mention: false }];
}

/**
 * Only tags explicitly confirmed via Tab/click stay active mentions. Any
 * other @token (pasted text, manually typed, accidental @all/@name) gets a
 * zero-width space after '@' so the backend parser and board renderer treat
 * it as plain text instead of waking anyone or styling it as a tag.
 */
export function neutralizeUnconfirmedMentions(text: string, confirmed: readonly string[]): string {
  const allowed = new Set((confirmed || []).map((tag) => tag.toLowerCase()));
  if (!text.includes("@")) return text;
  // Never rewrite @tokens inside URLs, inline code, or fenced code blocks:
  // inserting a zero-width space there would break links/code literals.
  const protectedRanges: Array<[number, number]> = [];
  const protectRe = /```[\s\S]*?```|`[^`\n]+`|https?:\/\/[^\s)]+/g;
  let protectedMatch: RegExpExecArray | null = protectRe.exec(text);
  while (protectedMatch !== null) {
    protectedRanges.push([protectedMatch.index, protectedMatch.index + protectedMatch[0].length]);
    protectedMatch = protectRe.exec(text);
  }
  const isProtected = (pos: number): boolean =>
    protectedRanges.some(([start, end]) => pos >= start && pos < end);
  let out = "";
  let last = 0;
  const re = /(^|[^A-Za-z0-9._+-])@(#?[A-Za-z0-9][A-Za-z0-9_-]*)/g;
  let match: RegExpExecArray | null = re.exec(text);
  while (match !== null) {
    const raw = match[2] ?? "";
    const at = match.index + (match[1]?.length ?? 0);
    if (!allowed.has(raw.toLowerCase()) && !isProtected(at)) {
      out += text.slice(last, at) + "@\u200b";
      last = at + 1;
    }
    match = re.exec(text);
  }
  return last === 0 ? text : out + text.slice(last);
}

/**
 * True when an input event is a paste/drop/replacement or a multi-character
 * jump (never auto-open the mention menu for these).
 */
export function isBulkInput(prevValue: string, nextValue: string, inputType?: string): boolean {
  if (
    inputType === "insertFromPaste" ||
    inputType === "insertFromDrop" ||
    inputType === "insertReplacementText"
  ) {
    return true;
  }
  if (
    inputType === "deleteContentBackward" ||
    inputType === "deleteContentForward" ||
    inputType === "deleteByCut" ||
    inputType === "deleteWordBackward" ||
    inputType === "deleteWordForward"
  ) {
    return false;
  }
  return nextValue.length - prevValue.length > 1;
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
