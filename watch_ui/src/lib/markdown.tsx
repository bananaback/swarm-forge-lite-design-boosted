// Safe GFM-ish React markdown renderer for Taskboard posts + Stream cards (aria).
// React elements only (no dangerouslySetInnerHTML); frozen top-level blocks keep
// stable DOM identity during streaming; raw HTML stays literal text.
import { useEffect, useRef, useState, type CSSProperties, type ReactNode } from "react";
import { splitTableRow } from "./markdownUtils";
import "./markdown.css";

export type MentionFn = (name: string, isChannel: boolean) => string | null;

interface InlineCtx {
  mention?: MentionFn;
}

type Block =
  | { type: "code"; start: number; lang: string; code: string }
  | { type: "heading"; start: number; level: number; text: string }
  | { type: "paragraph"; start: number; lines: string[] }
  | { type: "quote"; start: number; children: Block[] }
  | { type: "list"; start: number; ordered: boolean; startNum: number; items: ListItem[] }
  | { type: "table"; start: number; head: string[]; aligns: (CSSProperties | undefined)[]; rows: string[][] }
  | { type: "hr"; start: number };

interface ListItem {
  task: boolean | null;
  blocks: Block[];
}

const TABLE_SEP_RE = /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)+\|?\s*$/;
const HEADING_RE = /^(#{1,6})\s+(.*)$/;
const HR_RE = /^\s*([-*_])(\s*\1){2,}\s*$/;
const QUOTE_RE = /^\s*>\s?/;
const UL_RE = /^(\s*)([-*+])\s+(.*)$/;
const OL_RE = /^(\s*)(\d+)[.)]\s+(.*)$/;
const FENCE_OPEN_RE = /^\s*(`{3,}|~{3,})(.*)$/;
const ESC_RE = /&(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-f]+);/gi;
const MENTION_RE = /(^|[^A-Za-z0-9_.-])@(#?)([A-Za-z0-9][A-Za-z0-9_-]*)/g;
const EMPH_SRC = /\*\*\*([^*\n]+)\*\*\*|\*\*([^*\n]+)\*\*|~~([^~\n]+)~~|\*([^*\n]+)\*/.source;
const SAFE_COLOR_RE = /^(#[0-9a-fA-F]{3,8}|[A-Za-z]{3,20})$/;

const ENTITY_MAP: Record<string, string> = { amp: "&", lt: "<", gt: ">", quot: '"', apos: "'" };
function decodeEntities(text: string): string {
  return text.replace(ESC_RE, (m) => {
    const body = m.slice(1, -1);
    const lower = body.toLowerCase();
    if (lower in ENTITY_MAP) return ENTITY_MAP[lower]!;
    const code = lower.startsWith("#x") ? parseInt(lower.slice(2), 16) : parseInt(lower.slice(1), 10);
    if (!Number.isFinite(code) || code <= 0 || code > 0x10ffff || (code >= 0xd800 && code <= 0xdfff)) return m;
    try { return String.fromCodePoint(code); } catch { return m; }
  });
}

function safeHref(raw: string): string | null {
  const u = raw.trim();
  if (!u || /[\u0000-\u001f\u007f\s"'<>]/.test(u)) return null;
  return /^(https?:\/\/[^/]|mailto:[^@\s]+@[^@\s]+$)/i.test(u) ? u : null;
}

function fenceOpen(line: string): { marker: string; info: string } | null {
  const m = FENCE_OPEN_RE.exec(line);
  if (!m) return null;
  return { marker: m[1] ?? "```", info: (m[2] ?? "").trim() };
}

function fenceClose(line: string, marker: string): boolean {
  const t = line.trim();
  if (t.length < marker.length) return false;
  for (let i = 0; i < t.length; i += 1) if (t[i] !== marker[0]) return false;
  return true;
}

function scanLink(text: string, i: number): { end: number; label: string; url: string; image: boolean } | null {
  const image = text[i] === "!";
  const open = image ? i + 1 : i;
  if (text[open] !== "[") return null;
  const close = text.indexOf("]", open + 1);
  if (close < 0 || text[close + 1] !== "(") return null;
  let j = close + 2;
  let depth = 1;
  while (j < text.length) {
    const ch = text[j]!;
    if (ch === "(") depth += 1;
    else if (ch === ")") {
      depth -= 1;
      if (depth === 0) break;
    } else if ((ch === " " || ch === "\t") && depth === 1) break;
    else if (ch === "\n" || ch === "\r") return null;
    j += 1;
  }
  if (depth > 1) return null;
  let url = text.slice(close + 2, j);
  if (url.startsWith("<") && url.endsWith(">")) url = url.slice(1, -1);
  if (text[j] !== ")") {
    const sp = j;
    while (text[j] === " " || text[j] === "\t") j += 1;
    if (j === sp) return null;
    if (text[j] === '"' || text[j] === "'" || text[j] === "(") {
      const q = text[j] === "(" ? ")" : text[j]!;
      const e = text.indexOf(q, j + 1);
      if (e < 0) return null;
      j = e + 1;
      while (text[j] === " " || text[j] === "\t") j += 1;
    }
    if (text[j] !== ")") return null;
  }
  return { end: j + 1, label: text.slice(open + 1, close), url, image };
}

function expandInline(
  text: string,
  placeholders: ReactNode[],
  ctx: InlineCtx,
  depth: number,
): ReactNode[] {
  const out: ReactNode[] = [];
  let kn = 0;
  const plain = (chunk: string): void => {
    if (!chunk) return;
    const chunks = chunk.split(/(\u0000P\d+\u0000)/g);
    for (const part of chunks) {
      if (!part) continue;
      if (part.startsWith("\u0000P")) {
        const idx = Number(part.slice(2, -1));
        out.push(placeholders[idx] ?? "");
        continue;
      }
      const txt = decodeEntities(part);
      if (ctx.mention === undefined || !txt.includes("@")) {
        out.push(txt);
        continue;
      }
      let last = 0;
      const re = new RegExp(MENTION_RE.source, "g");
      let m = re.exec(txt);
      while (m !== null) {
        if (m.index > last) out.push(txt.slice(last, m.index));
        const prefix = m[1] ?? "";
        const hash = m[2] ?? "";
        const name = m[3] ?? "";
        const color = ctx.mention(name, hash === "#");
        if (prefix) out.push(prefix);
        if (color === null || color === undefined) out.push(`@${hash}${name}`);
        else {
          const safe = SAFE_COLOR_RE.test(color.trim()) ? color.trim() : "#60a5fa";
          out.push(
            <span key={`m${kn++}`} className="mention" style={{ color: safe }}>
              {`@${hash}${name}`}
            </span>,
          );
        }
        last = m.index + (m[0]?.length ?? 0);
        m = re.exec(txt);
      }
      if (last < txt.length) out.push(txt.slice(last));
    }
  };
  if (depth > 3) {
    plain(text);
    return out;
  }
  let last = 0;
  const re = new RegExp(EMPH_SRC, "g");
  let m = re.exec(text);
  while (m !== null) {
    if (m.index > last) plain(text.slice(last, m.index));
    const inner = m[1] ?? m[2] ?? m[3] ?? m[4] ?? "";
    const children = expandInline(inner, placeholders, ctx, depth + 1);
    const key = `e${kn++}`;
    if (m[1] !== undefined) out.push(<strong key={key}><em>{children}</em></strong>);
    else if (m[2] !== undefined) out.push(<strong key={key}>{children}</strong>);
    else if (m[3] !== undefined) out.push(<del key={key}>{children}</del>);
    else out.push(<em key={key}>{children}</em>);
    last = m.index + m[0].length;
    m = re.exec(text);
  }
  if (last < text.length) plain(text.slice(last));
  return out;
}

function renderInline(raw: string, ctx: InlineCtx, depth = 0): ReactNode[] {
  const input = String(raw ?? "").replace(/\u0000/g, "");
  if (!input) return [];
  const placeholders: ReactNode[] = [];
  const keyRef = { n: 0 };
  const ph = (node: ReactNode): string => `\u0000P${placeholders.push(node) - 1}\u0000`;
  let text = input;
  text = text.replace(/(?<!\\)`([^`\n]+)`/g, (_m, code: string) => {
    const c = code.replace(/\n/g, " ");
    return ph(<code key={`c${keyRef.n++}`}>{c}</code>);
  });
  text = text.replace(/\\([\\`*{}[\]()#+\-.!_>~|])/g, (_m, ch: string) => ph(ch));
  let out = "";
  for (let i = 0; i < text.length; ) {
    const ch = text[i]!;
    if (ch === "[" || (ch === "!" && text[i + 1] === "[")) {
      const link = scanLink(text, i);
      if (link) {
        const href = safeHref(link.url);
        if (link.image) {
          out += ph(decodeEntities(link.label));
        } else if (href) {
          const external = /^https?:\/\//i.test(href);
          const label = expandInline(link.label, placeholders, ctx, depth + 1);
          out += ph(
            <a
              key={`a${keyRef.n++}`}
              href={href}
              {...(external ? { target: "_blank", rel: "noopener noreferrer" } : {})}
            >
              {label}
            </a>,
          );
        } else {
          out += ph(<span key={`l${keyRef.n++}`}>{expandInline(link.label, placeholders, ctx, depth + 1)}</span>);
        }
        i = link.end;
        continue;
      }
    }
    out += ch;
    i += 1;
  }
  text = out.replace(/https?:\/\/[^\s<>()]+/gi, (match) => {
    let url = match;
    let trail = "";
    const p = /[.,;:!?]+$/.exec(url);
    if (p) {
      trail = p[0];
      url = url.slice(0, -trail.length);
    }
    const href = safeHref(url);
    if (!href) return match;
    return ph(<a key={`a${keyRef.n++}`} href={href} target="_blank" rel="noopener noreferrer">{url}</a>) + trail;
  });
  return expandInline(text, placeholders, ctx, depth);
}

function hardBreak(line: string): { text: string; hard: boolean } {
  const hard = /( {2,}|\\)$/.test(line);
  return { text: hard ? line.replace(/( {2,}|\\)$/, "") : line, hard };
}

function renderLines(lines: string[], ctx: InlineCtx): ReactNode[] {
  const out: ReactNode[] = [];
  for (let i = 0; i < lines.length; i += 1) {
    const info = hardBreak(lines[i] ?? "");
    out.push(...renderInline(info.text, ctx, 0));
    if (i < lines.length - 1) out.push(info.hard ? <br key={`br${i}`} /> : " ");
  }
  return out;
}

function listMatch(line: string): { indent: number; ordered: boolean; marker: string; rest: string } | null {
  let m = OL_RE.exec(line);
  if (m) return { indent: (m[1] ?? "").length, ordered: true, marker: m[2] ?? "1", rest: m[3] ?? "" };
  m = UL_RE.exec(line);
  if (m) return { indent: (m[1] ?? "").length, ordered: false, marker: m[2] ?? "-", rest: m[3] ?? "" };
  return null;
}


function alignStyle(cell: string): CSSProperties | undefined {
  const s = cell.trim();
  const l = s.startsWith(":");
  const r = s.endsWith(":");
  const a = l && r ? "center" : r ? "right" : l ? "left" : "";
  return a ? { textAlign: a } : undefined;
}

function isTableStart(lines: string[], i: number): boolean {
  const line = lines[i];
  const next = lines[i + 1];
  return line !== undefined && next !== undefined && line.includes("|") && TABLE_SEP_RE.test(next);
}

function startsBlock(lines: string[], i: number): boolean {
  const line = lines[i] ?? "";
  return (
    line.trim() === "" ||
    fenceOpen(line) !== null ||
    HEADING_RE.test(line) ||
    HR_RE.test(line) ||
    QUOTE_RE.test(line) ||
    listMatch(line) !== null ||
    isTableStart(lines, i)
  );
}

function parseBlocks(source: string, baseOffset = 0, depth = 0): Block[] {
  if (depth > 6 || source.length === 0) return [];
  const lines = source.split("\n");
  const starts: number[] = [];
  let off = baseOffset;
  for (const line of lines) {
    starts.push(off);
    off += line.length + 1;
  }
  const blocks: Block[] = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i]!;
    const start = starts[i]!;
    if (line.trim() === "") {
      i += 1;
      continue;
    }
    const fence = fenceOpen(line);
    if (fence !== null) {
      const buf: string[] = [];
      i += 1;
      while (i < lines.length && !fenceClose(lines[i]!, fence.marker)) buf.push(lines[i++]!);
      if (i < lines.length) i += 1;
      const rawLang = (/^[A-Za-z0-9_-]+/.exec(fence.info)?.[0] ?? "").replace(/[^A-Za-z0-9_-]/g, "");
      blocks.push({ type: "code", start, lang: rawLang, code: buf.join("\n") });
      continue;
    }
    if (isTableStart(lines, i)) {
      const head = splitTableRow(line);
      const sep = splitTableRow(lines[i + 1]!);
      const aligns = sep.map(alignStyle);
      i += 2;
      const rows: string[][] = [];
      while (i < lines.length && lines[i]!.trim() !== "" && lines[i]!.includes("|")) {
        rows.push(splitTableRow(lines[i]!));
        i += 1;
      }
      blocks.push({ type: "table", start, head, aligns, rows });
      continue;
    }
    const hm = HEADING_RE.exec(line);
    if (hm) {
      blocks.push({ type: "heading", start, level: hm[1]!.length, text: hm[2] ?? "" });
      i += 1;
      continue;
    }
    if (HR_RE.test(line)) {
      blocks.push({ type: "hr", start });
      i += 1;
      continue;
    }
    if (QUOTE_RE.test(line)) {
      const inner: string[] = [];
      while (i < lines.length && QUOTE_RE.test(lines[i]!)) inner.push(lines[i++]!.replace(QUOTE_RE, ""));
      blocks.push({ type: "quote", start, children: parseBlocks(inner.join("\n"), 0, depth + 1) });
      continue;
    }
    const lm = listMatch(line);
    if (lm) {
      const base = lm.indent;
      const ordered = lm.ordered;
      const startNum = ordered ? parseInt(lm.marker, 10) || 1 : 1;
      const items: ListItem[] = [];
      while (i < lines.length) {
        const cur = listMatch(lines[i]!);
        if (!cur || cur.indent !== base || cur.ordered !== ordered) break;
        let rest = cur.rest;
        let task: boolean | null = null;
        const tm = /^\[([ xX])\]\s+(.*)$/.exec(rest);
        if (tm) {
          task = tm[1]!.toLowerCase() === "x";
          rest = tm[2] ?? "";
        }
        const content: string[] = [rest];
        i += 1;
        while (i < lines.length) {
          const next = lines[i]!;
          if (next.trim() === "") {
            let j = i;
            while (j < lines.length && lines[j]!.trim() === "") j += 1;
            if (j >= lines.length) { i = j; break; }
            const after = lines[j]!;
            const afterIndent = (after.match(/^\s*/)?.[0] ?? "").length;
            const afterList = listMatch(after);
            if (afterList && afterIndent === base) { i = j; break; }
            if (afterIndent > base) { content.push(""); i += 1; continue; }
            i = j;
            break;
          }
          const nxt = listMatch(next);
          const nindent = (next.match(/^\s*/)?.[0] ?? "").length;
          if (nxt && nindent === base) break;
          if (nindent > base) {
            content.push(next.slice(Math.min(next.length, base + 2)));
            i += 1;
            continue;
          }
          if (startsBlock(lines, i)) break;
          content.push(next.slice(Math.min(next.length, base)));
          i += 1;
        }
        items.push({ task, blocks: parseBlocks(content.join("\n"), 0, depth + 1) });
      }
      blocks.push({ type: "list", start, ordered, startNum, items });
      continue;
    }
    const para: string[] = [];
    while (i < lines.length && !startsBlock(lines, i)) para.push(lines[i++]!);
    if (para.length > 0) blocks.push({ type: "paragraph", start, lines: para });
    else i += 1;
  }
  return blocks;
}

function CodeBlock({ lang, code }: { lang: string; code: string }) {
  const [copied, setCopied] = useState(false);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(() => () => {
    if (timer.current !== null) clearTimeout(timer.current);
  }, []);
  const copy = (): void => {
    if (!code) return;
    const done = (): void => {
      setCopied(true);
      if (timer.current !== null) clearTimeout(timer.current);
      timer.current = setTimeout(() => setCopied(false), 1200);
    };
    const fallback = (): void => {
      try {
        const ta = document.createElement("textarea");
        ta.value = code;
        ta.style.position = "fixed";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.select();
        if (document.execCommand("copy")) done();
        ta.remove();
      } catch {
        // Clipboard unavailable.
      }
    };
    try {
      const clip = typeof navigator !== "undefined" ? navigator.clipboard : undefined;
      if (clip && typeof clip.writeText === "function") {
        const pending = clip.writeText(code);
        if (pending && typeof pending.then === "function") void pending.then(done).catch(fallback);
        else done();
        return;
      }
    } catch {
      // Fall through to execCommand fallback.
    }
    fallback();
  };
  return (
    <div className="md-code">
      {code ? (
        <div className="md-code-head">
          <span className="md-lang">{lang || "text"}</span>
          <button type="button" className="md-copy" onClick={copy}>
            {copied ? "Copied" : "Copy"}
          </button>
        </div>
      ) : null}
      <pre key="pre">
        <code className={lang ? `language-${lang}` : undefined}>{code}</code>
      </pre>
    </div>
  );
}

function renderBlocks(blocks: Block[], ctx: InlineCtx, depth = 0): ReactNode[] {
  return blocks.map((block) => {
    switch (block.type) {
      case "code":
        return <CodeBlock key={block.start} lang={block.lang} code={block.code} />;
      case "heading": {
        const Tag = (`h${block.level}` as "h1" | "h2" | "h3" | "h4" | "h5" | "h6");
        return <Tag key={block.start}>{renderInline(block.text, ctx, 0)}</Tag>;
      }
      case "hr":
        return <hr key={block.start} />;
      case "quote":
        return <blockquote key={block.start}>{renderBlocks(block.children, ctx, depth + 1)}</blockquote>;
      case "list": {
        const Tag = block.ordered ? "ol" : "ul";
        return (
          <Tag key={block.start} {...(block.ordered && block.startNum !== 1 ? { start: block.startNum } : {})}>
            {block.items.map((item, idx) => {
              const children: ReactNode[] = [];
              for (const b of item.blocks) {
                if (b.type === "paragraph") children.push(...renderLines(b.lines, ctx));
                else children.push(renderBlocks([b], ctx, depth + 1)[0]);
              }
              return (
                <li key={idx} className={item.task !== null ? "task" : undefined}>
                  {item.task !== null ? (
                    <input type="checkbox" disabled defaultChecked={item.task} />
                  ) : null}
                  {children}
                </li>
              );
            })}
          </Tag>
        );
      }
      case "table":
        return (
          <div
            key={block.start}
            className="md-table-wrap"
            {...(block.head.length >= 4 ? { tabIndex: 0 } : {})}
          >
            <table>
              <thead>
                <tr>
                  {block.head.map((cell, idx) => (
                    <th key={idx} style={block.aligns[idx]}>
                      {renderInline(cell, ctx, 0)}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {block.rows.map((row, ri) => (
                  <tr key={ri}>
                    {block.head.map((_, ci) => (
                      <td key={ci} style={block.aligns[ci]}>
                        {renderInline(row[ci] ?? "", ctx, 0)}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        );
      case "paragraph":
      default:
        return <p key={block.start}>{renderLines(block.lines, ctx)}</p>;
    }
  });
}

interface ParseCache {
  source: string;
  blocks: Block[];
  rendered: ReactNode[];
}

export interface MarkdownProps {
  text: string;
  mention?: MentionFn;
}

/**
 * Incremental React markdown renderer: completed top-level blocks are frozen
 * (same element identity) and only the last ~2 blocks (including a growing
 * unclosed fence) re-parse per streaming delta.
 */
export function Markdown({ text, mention }: MarkdownProps) {
  const cacheRef = useRef<ParseCache>({ source: "\u0000", blocks: [], rendered: [] });
  const source = String(text ?? "").replace(/\u0000/g, "");
  const cache = cacheRef.current;
  if (cache.source === source) return <>{cache.rendered}</>;
  const ctx: InlineCtx = { mention };
  let blocks: Block[];
  let rendered: ReactNode[];
  if (cache.source !== "\u0000" && cache.blocks.length >= 2 && source.startsWith(cache.source)) {
    const n = cache.blocks.length - 2;
    const cut = cache.blocks[n]?.start ?? 0;
    const tail = parseBlocks(source.slice(cut), cut, 0);
    blocks = [...cache.blocks.slice(0, n), ...tail];
    rendered = [...cache.rendered.slice(0, n), ...tail.map((b) => renderBlocks([b], ctx, 0)[0])];
  } else {
    blocks = parseBlocks(source, 0, 0);
    rendered = blocks.map((b) => renderBlocks([b], ctx, 0)[0]);
  }
  cacheRef.current = { source, blocks, rendered };
  return <>{rendered}</>;
}
