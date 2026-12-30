// Presentational nested file tree (ARIA tree) for the docked Files panel.
// Pure rendering of `flattenVisibleTree` rows + lazy-dir placeholders; all
// fetching/state transitions are owned by FilesPanel.

import { memo, useEffect, useRef, type ReactNode } from "react";
import type { DirNode, TreeRow } from "../../lib/fileTree";
import { baseName, normPath } from "../../lib/fileTree";
import { bytes } from "../../lib/format";

export interface FileTreeProps {
  rows: TreeRow[];
  dirs: Map<string, DirNode>;
  filter: string;
  treeError: string;
  hasRoots: boolean;
  /** Selected file or active directory path; drives reveal/scroll-into-view. */
  selectedPath?: string | null;
  onToggleDir: (path: string) => void;
  onOpenFile: (path: string) => void;
}

export const FileTree = memo(function FileTree({
  rows,
  dirs,
  filter,
  treeError,
  hasRoots,
  selectedPath,
  onToggleDir,
  onOpenFile,
}: FileTreeProps) {
  const listRef = useRef<HTMLDivElement | null>(null);
  const lastScrolledRef = useRef<string | null>(null);
  const derivedSelected =
    selectedPath !== undefined
      ? selectedPath
      : rows.find((r) => r.active)?.entry.path ?? null;

  // Keep the selected / active row visible when revealed from breadcrumb,
  // path bar, Master List or a root shortcut. Only runs when the selection
  // changes (or rows arrive for a pending selection); filter keystrokes with
  // an unchanged selection do not touch the DOM.
  useEffect(() => {
    if (!derivedSelected) {
      lastScrolledRef.current = null;
      return;
    }
    if (lastScrolledRef.current === derivedSelected) return;
    const el = listRef.current;
    if (!el) return;
    const rowsEls = el.querySelectorAll<HTMLElement>(".files-row");
    for (const row of rowsEls) {
      if (row.dataset.path === derivedSelected) {
        row.scrollIntoView({ block: "nearest" });
        lastScrolledRef.current = derivedSelected;
        break;
      }
    }
  }, [derivedSelected, rows]);

  const trimmedFilter = (filter || "").trim().toLowerCase();
  const nodes: ReactNode[] = [];

  if (!hasRoots) {
    nodes.push(
      <div key="__empty" className="files-empty">
        {treeError || "Loading…"}
      </div>,
    );
  } else if (rows.length === 0) {
    nodes.push(
      <div key="__empty" className="files-empty">
        {trimmedFilter ? "No matches in loaded tree." : "Empty tree."}
      </div>,
    );
  } else {
    for (const row of rows) {
      const p = normPath(row.entry.path);
      const isDir = row.entry.type === "dir";
      const node = isDir ? dirs.get(p) : undefined;
      const name = row.entry.name || baseName(p);
      const cls =
        "files-row" +
        (isDir ? " dir" : " file") +
        (row.active ? " active" : "") +
        (row.matched ? " matched" : "");
      nodes.push(
        <div
          key={`row:${p}`}
          className={cls}
          role="treeitem"
          aria-level={row.depth + 1}
          aria-expanded={isDir ? row.expanded : undefined}
          aria-selected={row.active}
          data-path={p}
          data-type={isDir ? "dir" : "file"}
          title={p}
          style={{ paddingLeft: `${6 + row.depth * 14}px` }}
          onClick={() => {
            if (isDir) onToggleDir(p);
            else onOpenFile(p);
          }}
          onDoubleClick={(e) => e.preventDefault()}
        >
          <span className="twisty" aria-hidden="true">
            {isDir ? (row.expanded ? "▾" : "▸") : ""}
          </span>
          <span className="ic" aria-hidden="true">
            {isDir ? "📁" : "📄"}
          </span>
          <span className="nm">{name}</span>
          {!isDir && row.entry.size != null && <span className="sz">{bytes(row.entry.size)}</span>}
        </div>,
      );

      if (isDir && row.expanded) {
        const childPad = 8 + (row.depth + 1) * 14;
        if (!node || (node.loading && !node.loaded)) {
          nodes.push(
            <div key={`row:${p}:loading`} className="files-empty" style={{ paddingLeft: `${childPad}px` }}>
              Loading…
            </div>,
          );
        } else if (node.error && !node.loaded) {
          nodes.push(
            <div
              key={`row:${p}:error`}
              className="files-empty files-err"
              style={{ paddingLeft: `${childPad}px` }}
            >
              {node.error}
            </div>,
          );
        } else if (!trimmedFilter && node.loaded && node.entries.length === 0) {
          nodes.push(
            <div key={`row:${p}:empty`} className="files-empty" style={{ paddingLeft: `${childPad}px` }}>
              Empty folder
            </div>,
          );
        }
      }
    }
  }

  return (
    <div
      id="filesList"
      ref={listRef}
      className="files-list"
      role="tree"
      aria-label="File tree"
    >
      {nodes}
    </div>
  );
});
