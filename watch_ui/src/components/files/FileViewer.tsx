// File viewer for the docked Files panel: header (name/meta + Rendered/Raw/
// Refresh/Auto/Copy) and scrollable content area (rendered Markdown via
// argus's docMarkdown, or line-numbered raw text). Preserves viewer scroll on
// silent auto-reload and shows a removed/unavailable banner when needed.

import { memo, useLayoutEffect, useMemo, useRef } from "react";
import type { FileReadResponse } from "../../types";
import { escapeHtml, renderDocMarkdown } from "../../lib/docMarkdown";
import { bytes, fmtTime } from "../../lib/format";

export type CopyState = "idle" | "copied" | "failed";

export interface FileViewerProps {
  file: FileReadResponse | null;
  rendered: boolean;
  auto: boolean;
  unavailable: string | null;
  loading: boolean;
  copyState: CopyState;
  /** True when the incoming `file` change came from a silent auto-reload. */
  preserveScroll: boolean;
  updatedSeq: number;
  onToggleRendered: () => void;
  onToggleRaw: () => void;
  onRefresh: () => void;
  onToggleAuto: () => void;
  onCopy: () => void;
}

const MAX_RAW_LINES = 5000;

function buildRawHtml(content: string): string {
  const lines = content.split("\n");
  const capped = lines.slice(0, MAX_RAW_LINES);
  const parts: string[] = ['<pre class="files-pre">'];
  for (let i = 0; i < capped.length; i += 1) {
    parts.push(`<span class="ln">${i + 1}</span>${escapeHtml(capped[i] ?? "")}`);
    if (i < capped.length - 1) parts.push("\n");
  }
  parts.push("</pre>");
  if (lines.length > MAX_RAW_LINES) {
    parts.push(
      `<div class="files-empty">… ${lines.length - MAX_RAW_LINES} more lines (use Copy for full content)</div>`,
    );
  }
  return parts.join("");
}

export const FileViewer = memo(function FileViewer({
  file,
  rendered,
  auto,
  unavailable,
  loading,
  copyState,
  preserveScroll,
  updatedSeq,
  onToggleRendered,
  onToggleRaw,
  onRefresh,
  onToggleAuto,
  onCopy,
}: FileViewerProps) {
  const bodyRef = useRef<HTMLDivElement | null>(null);
  const scrollRef = useRef(0);
  const prevFileRef = useRef<FileReadResponse | null>(null);

  const markdown = !!file?.markdown;
  const showRendered = markdown && rendered;
  const mdHtml = useMemo(() => {
    if (!file || !showRendered) return "";
    return renderDocMarkdown(file.content, {
      path: file.path,
      mtimeMs: file.mtimeMs,
      size: file.size,
    });
  }, [file, showRendered]);

  const rawHtml = useMemo(() => {
    if (!file || showRendered || file.binary) return "";
    return buildRawHtml(file.content);
  }, [file, showRendered]);

  // Restore/keep scroll only when the file content changes: silent reloads keep
  // the previous scroll offset; opening a new file starts at the top. Toggling
  // Rendered/Raw leaves the scroll position untouched.
  useLayoutEffect(() => {
    const el = bodyRef.current;
    if (!el) return;
    if (file !== prevFileRef.current) {
      if (preserveScroll) {
        el.scrollTop = scrollRef.current;
      } else {
        el.scrollTop = 0;
        scrollRef.current = 0;
      }
      prevFileRef.current = file;
    }
  }, [file, preserveScroll]);

  const metaText = file
    ? `${bytes(file.size)} · ${fmtTime(file.mtime)}${updatedSeq > 0 ? " · updated" : ""}${unavailable ? " · removed/unavailable" : ""}`
    : "";

  return (
    <section className="files-viewer" aria-label="File viewer">
      <div className="files-view-head">
        <div className="files-view-title">
          <span id="filesViewName" className="files-view-name" title={file?.path ?? ""}>
            {file ? file.name : "Select a file"}
          </span>
          <span id="filesMeta" className="files-meta mono">
            {metaText}
          </span>
        </div>
        <div className="files-view-actions">
          <button
            id="filesRendered"
            type="button"
            className={"files-tool-btn" + (markdown && rendered && !unavailable ? " active" : "")}
            title="Markdown rendered view"
            disabled={!markdown || !!unavailable}
            onClick={onToggleRendered}
          >
            Rendered
          </button>
          <button
            id="filesRawBtn"
            type="button"
            className={"files-tool-btn" + (file && (!markdown || !rendered) && !unavailable ? " active" : "")}
            title="Raw text view"
            disabled={!file || !!unavailable}
            onClick={onToggleRaw}
          >
            Raw
          </button>
          <button
            id="filesRefresh"
            type="button"
            className="files-tool-btn"
            title="Reload file and tree"
            onClick={onRefresh}
          >
            ↻ Refresh
          </button>
          <button
            id="filesAutoBtn"
            type="button"
            className={"files-tool-btn" + (auto ? " active" : "")}
            title="Auto-reload when file changes (2s)"
            onClick={onToggleAuto}
          >
            Auto: {auto ? "on" : "off"}
          </button>
          <button
            id="filesCopy"
            type="button"
            className="files-tool-btn"
            title="Copy file content"
            disabled={!file || !!unavailable}
            onClick={onCopy}
          >
            {copyState === "copied" ? "Copied ✓" : copyState === "failed" ? "Copy failed" : "Copy"}
          </button>
        </div>
      </div>

      <div
        id="filesBody"
        ref={bodyRef}
        className="files-view-body"
        onScroll={(e) => {
          scrollRef.current = e.currentTarget.scrollTop;
        }}
      >
        {loading && !file ? (
          <div className="files-empty">Loading…</div>
        ) : unavailable ? (
          <div className="files-removed" role="status">
            ⚠ {unavailable}
          </div>
        ) : !file ? (
          <div className="files-empty">Pick a file from the tree or a root shortcut above.</div>
        ) : (
          <>
            {file.binary ? (
              <div className="files-empty">Binary file ({bytes(file.size)}) — preview unavailable.</div>
            ) : showRendered ? (
              <div className="files-md" dangerouslySetInnerHTML={{ __html: mdHtml }} />
            ) : (
              <div className="files-raw" dangerouslySetInnerHTML={{ __html: rawHtml }} />
            )}
            {file.truncated && (
              <div className="files-empty">File larger than 2 MB: only the first 2 MB is shown.</div>
            )}
          </>
        )}
      </div>
    </section>
  );
});
