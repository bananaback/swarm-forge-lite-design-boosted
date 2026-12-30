/**
 * Fast, dependency-free Markdown -> HTML renderer for the Swarm Taskboard
 * file viewer (documents, specs, Master List tables).
 *
 * Supports: headings h1-h6, paragraphs, fenced code blocks, inline code,
 * bold/italic, links (http/https only), horizontal rules, blockquotes,
 * unordered/ordered lists, and pipe tables with alignment, pipe-in-code
 * awareness, escaped pipes, and `<thead>` markup for sticky-header CSS.
 *
 * Safety: every text/cell fragment is HTML-escaped before inline markup is
 * applied; link URLs are restricted to `http:`/`https:` schemes and emitted
 * with `rel="noopener noreferrer"`.
 *
 * Performance: single pass over lines with precompiled regexes and lazy
 * inline-markup branches; results can be cached by
 * `${path}:${mtimeMs}:${size}` (bounded LRU) so unchanged auto-reload polls
 * return in O(1) (<1 ms).
 */

export interface DocCacheKeyParts {
  path: string;
  mtimeMs: number;
  size: number;
}

export type DocCacheKey = string | DocCacheKeyParts;

export interface DocMarkdownCacheStats {
  entries: number;
  chars: number;
  hits: number;
  misses: number;
}

/** Bounded cache: enough for the active file + a few recently viewed ones. */
const MAX_CACHE_ENTRIES = 16;
const MAX_CACHE_CHARS = 8_000_000;

const htmlCache = new Map<string, string>();
let cachedChars = 0;
let cacheHits = 0;
let cacheMisses = 0;

const FENCE_RE = /^\s*```/;
const HEADING_RE = /^(#{1,6})\s+(.*)$/;
const HR_RE = /^\s*([-*_])(\s*\1){2,}\s*$/;
const QUOTE_RE = /^\s*>\s?/;
const UL_RE = /^\s*[-*+]\s+/;
const OL_RE = /^\s*\d+[.)]\s+/;
const TABLE_SEP_RE = /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$/;

const ESC_RE = /[&<>"']/g;
const ESC_MAP: Record<string, string> = {
  "&": "&amp;",
  "<": "&lt;",
  ">": "&gt;",
  '"': "&quot;",
  "'": "&#39;",
};

const CODE_SPAN_RE = /`([^`]+)`/g;
const BOLD_RE = /\*\*([^*]+)\*\*/g;
const ITALIC_RE = /(^|[^*])\*([^*\n]+)\*/g;
const LINK_RE = /\[([^\]]+)\]\((https?:[^)\s]+)\)/g;
const CODE_TOKEN_RE = /\u0000C(\d+)\u0000/g;

/** Escape HTML metacharacters in plain text. */
export function escapeHtml(input: string): string {
  if (input.length === 0) return input;
  return input.replace(ESC_RE, (ch: string) => ESC_MAP[ch] ?? ch);
}

function renderInline(raw: string): string {
  let text = escapeHtml(raw);
  if (text.includes("\\|")) text = text.replace(/\\\|/g, "|");

  // Protect inline code spans before bold/italic/link replacements.
  let codes: string[] | null = null;
  if (text.includes("`")) {
    codes = [];
    text = text.replace(CODE_SPAN_RE, (_match: string, code: string) => {
      const index = codes!.push(`<code>${code}</code>`) - 1;
      return `\u0000C${index}\u0000`;
    });
  }
  if (text.includes("**")) text = text.replace(BOLD_RE, "<strong>$1</strong>");
  if (text.includes("*")) text = text.replace(ITALIC_RE, "$1<em>$2</em>");
  if (text.includes("](")) {
    text = text.replace(
      LINK_RE,
      '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>',
    );
  }
  if (codes !== null && codes.length > 0) {
    const resolved = codes;
    text = text.replace(CODE_TOKEN_RE, (_match: string, idx: string) => resolved[Number(idx)] ?? "");
  }
  return text;
}

/** Split one pipe-table row, honoring backtick code spans and escaped pipes. */
export function splitTableRow(line: string): string[] {
  const s = line.trim().replace(/^\|/, "").replace(/\|$/, "");
  const cells: string[] = [];
  let cur = "";
  let inCode = false;
  let escaped = false;
  for (let i = 0; i < s.length; i++) {
    const ch = s[i]!;
    if (escaped) {
      cur += ch;
      escaped = false;
      continue;
    }
    if (ch === "\\") {
      cur += ch;
      escaped = true;
      continue;
    }
    if (ch === "`") {
      inCode = !inCode;
      cur += ch;
      continue;
    }
    if (ch === "|" && !inCode) {
      cells.push(cur.trim());
      cur = "";
      continue;
    }
    cur += ch;
  }
  cells.push(cur.trim());
  return cells;
}

function alignmentOf(cell: string): string {
  const s = cell.trim();
  const left = s.startsWith(":");
  const right = s.endsWith(":");
  return left && right ? "center" : right ? "right" : left ? "left" : "";
}

function renderCell(tag: string, content: string, align: string): string {
  const style = align === "" ? "" : ` style="text-align:${align}"`;
  return `<${tag}${style}>${renderInline(content)}</${tag}>`;
}

function isTableStart(lines: string[], i: number): boolean {
  const line = lines[i];
  if (line === undefined || !line.includes("|")) return false;
  const next = lines[i + 1];
  return next !== undefined && TABLE_SEP_RE.test(next);
}

/** Render markdown to HTML without consulting or updating the cache. */
export function renderDocMarkdownUncached(content: string): string {
  const source = String(content ?? "");
  if (source.length === 0) return "";
  const normalized = source.includes("\r") ? source.replace(/\r\n?/g, "\n") : source;
  const lines = normalized.split("\n");
  const out: string[] = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i]!;

    if (FENCE_RE.test(line)) {
      const buf: string[] = [];
      i++;
      while (i < lines.length && !FENCE_RE.test(lines[i]!)) buf.push(lines[i++]!);
      i++; // consume closing fence (or EOF)
      out.push(`<pre><code>${escapeHtml(buf.join("\n"))}</code></pre>`);
      continue;
    }

    if (isTableStart(lines, i)) {
      const head = splitTableRow(line);
      const sep = splitTableRow(lines[i + 1]!);
      const aligns = sep.map((cell) => alignmentOf(cell));
      i += 2;
      const rows: string[][] = [];
      while (i < lines.length) {
        const rowLine = lines[i]!;
        if (rowLine.trim() === "" || !rowLine.includes("|")) break;
        rows.push(splitTableRow(rowLine));
        i++;
      }
      let html = "<table><thead><tr>";
      for (let idx = 0; idx < head.length; idx++) {
        html += renderCell("th", head[idx]!, aligns[idx] ?? "");
      }
      html += "</tr></thead><tbody>";
      for (const row of rows) {
        html += "<tr>";
        for (let idx = 0; idx < head.length; idx++) {
          html += renderCell("td", row[idx] ?? "", aligns[idx] ?? "");
        }
        html += "</tr>";
      }
      html += "</tbody></table>";
      out.push(html);
      continue;
    }

    const hm = HEADING_RE.exec(line);
    if (hm !== null) {
      const level = hm[1]!.length;
      out.push(`<h${level}>${renderInline(hm[2] ?? "")}</h${level}>`);
      i++;
      continue;
    }

    if (HR_RE.test(line)) {
      out.push("<hr />");
      i++;
      continue;
    }

    if (QUOTE_RE.test(line)) {
      const buf: string[] = [];
      while (i < lines.length && QUOTE_RE.test(lines[i]!)) {
        buf.push(lines[i++]!.replace(QUOTE_RE, ""));
      }
      out.push(`<blockquote>${renderInline(buf.join(" "))}</blockquote>`);
      continue;
    }

    if (UL_RE.test(line)) {
      const items: string[] = [];
      while (i < lines.length && UL_RE.test(lines[i]!)) {
        items.push(lines[i++]!.replace(UL_RE, ""));
      }
      out.push(`<ul>${items.map((item) => `<li>${renderInline(item)}</li>`).join("")}</ul>`);
      continue;
    }

    if (OL_RE.test(line)) {
      const items: string[] = [];
      while (i < lines.length && OL_RE.test(lines[i]!)) {
        items.push(lines[i++]!.replace(OL_RE, ""));
      }
      out.push(`<ol>${items.map((item) => `<li>${renderInline(item)}</li>`).join("")}</ol>`);
      continue;
    }

    if (line.trim() === "") {
      i++;
      continue;
    }

    // Paragraph: join consecutive plain lines until a block boundary.
    const buf: string[] = [];
    while (i < lines.length) {
      const current = lines[i]!;
      if (
        current.trim() === "" ||
        HEADING_RE.test(current) ||
        FENCE_RE.test(current) ||
        HR_RE.test(current) ||
        QUOTE_RE.test(current) ||
        UL_RE.test(current) ||
        OL_RE.test(current) ||
        isTableStart(lines, i)
      ) {
        break;
      }
      buf.push(current);
      i++;
    }
    out.push(`<p>${renderInline(buf.join(" "))}</p>`);
  }

  return out.join("\n");
}

/** Normalize a cache key to `${path}:${mtimeMs}:${size}` (or pass a string through). */
export function docCacheKey(key: DocCacheKey): string;
export function docCacheKey(path: string, mtimeMs: number, size: number): string;
export function docCacheKey(keyOrPath: DocCacheKey | string, mtimeMs?: number, size?: number): string {
  if (typeof keyOrPath === "string") {
    if (mtimeMs === undefined || size === undefined) return keyOrPath;
    return `${keyOrPath}:${mtimeMs}:${size}`;
  }
  return `${keyOrPath.path}:${keyOrPath.mtimeMs}:${keyOrPath.size}`;
}

function cacheSet(key: string, html: string): void {
  const previous = htmlCache.get(key);
  if (previous !== undefined) {
    cachedChars -= previous.length;
    htmlCache.delete(key);
  }
  htmlCache.set(key, html);
  cachedChars += html.length;
  // Evict oldest entries (Map preserves insertion order; hits re-insert).
  while (htmlCache.size > MAX_CACHE_ENTRIES || (cachedChars > MAX_CACHE_CHARS && htmlCache.size > 1)) {
    const oldest = htmlCache.keys().next();
    if (oldest.done === true) break;
    const oldKey = oldest.value;
    const oldHtml = htmlCache.get(oldKey);
    if (oldHtml !== undefined) cachedChars -= oldHtml.length;
    htmlCache.delete(oldKey);
  }
}

/**
 * Render markdown to HTML, optionally using the bounded cache keyed by
 * `${path}:${mtimeMs}:${size}`. Pass no key to bypass the cache.
 */
export function renderDocMarkdown(content: string, key?: DocCacheKey | null): string {
  const cacheKey = key === undefined || key === null ? null : docCacheKey(key);
  if (cacheKey !== null) {
    const hit = htmlCache.get(cacheKey);
    if (hit !== undefined) {
      cacheHits++;
      // Move to most-recently-used position.
      htmlCache.delete(cacheKey);
      htmlCache.set(cacheKey, hit);
      return hit;
    }
    cacheMisses++;
  }
  const html = renderDocMarkdownUncached(content);
  if (cacheKey !== null) cacheSet(cacheKey, html);
  return html;
}

/** Alias with explicit cached semantics (accepts string or parts key). */
export function renderDocMarkdownCached(content: string, key: DocCacheKey): string {
  return renderDocMarkdown(content, key);
}

export function clearDocMarkdownCache(): void {
  htmlCache.clear();
  cachedChars = 0;
  cacheHits = 0;
  cacheMisses = 0;
}

export function docMarkdownCacheStats(): DocMarkdownCacheStats {
  return {
    entries: htmlCache.size,
    chars: cachedChars,
    hits: cacheHits,
    misses: cacheMisses,
  };
}
