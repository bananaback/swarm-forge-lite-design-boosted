// Docked Files panel for the RightPane "Files" tab (never a modal/overlay).
//
// Owns the nested lazy tree + viewer state machine:
//  - bootstrap from GET /api/files (roots + default dir listing)
//  - lazy per-directory children, remembered expanded Set, active root,
//    breadcrumb, path bar, Up, filter over loaded tree, reveal ancestors,
//    root shortcuts + Master List shortcut
//  - viewer: Rendered (docMarkdown cache) / Raw (line-numbered), Refresh,
//    Auto (stat-gated 2s polling only while active + visible), Copy fallback
//  - removed/unavailable file banner; silent auto-reload preserves Raw/Rendered
//    and viewer scroll, refreshes expanded dir listings only when changed.

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { fetchFile, fetchFiles, fetchFileStat } from "../../api/client";
import type { FileEntry, FileReadResponse, FileStat } from "../../types";
import {
  activeRootPath,
  ancestorDirs,
  baseName,
  breadcrumbSegments,
  collapsePath,
  createFileTreeState,
  expandPath,
  flattenVisibleTree,
  normPath,
  parentPath,
  planAutoTick,
  rootOfPath,
  setActivePath,
  setDirEntries,
  setDirError,
  setDirLoading,
  setFilter,
  setRoots,
  setSelectedPath,
  setTreeError,
  syncRootsFromListing,
  type FileTreeState,
} from "../../lib/fileTree";
import { FileTree } from "./FileTree";
import { FileViewer, LARGE_DOC_CHARS, type CopyState } from "./FileViewer";
import "./files.css";

export interface FilesPanelProps {
  /** True while the Files tab is the active RightPane tab; polling pauses otherwise. */
  active?: boolean;
}

interface PanelCache {
  tree: FileTreeState;
  file: FileReadResponse | null;
  rendered: boolean;
  rawPref: boolean;
  auto: boolean;
  unavailable: string | null;
  dirSigs: Map<string, string>;
  bootstrapped: boolean;
}

/** In-memory cache so switching RightPane tabs keeps the tree/expanded state. */
let panelCache: PanelCache | null = null;

function errText(e: unknown, fallback: string): string {
  if (e instanceof Error && e.message) return e.message;
  return fallback;
}

export function FilesPanel({ active = true }: FilesPanelProps) {
  const initial = panelCache;
  const [tree, setTree] = useState<FileTreeState>(() => initial?.tree ?? createFileTreeState());
  const [file, setFile] = useState<FileReadResponse | null>(() => initial?.file ?? null);
  const [rendered, setRendered] = useState<boolean>(() => initial?.rendered ?? true);
  const [rawPref, setRawPref] = useState<boolean>(() => initial?.rawPref ?? false);
  const [auto, setAuto] = useState<boolean>(() => initial?.auto ?? false);
  const [unavailable, setUnavailable] = useState<string | null>(() => initial?.unavailable ?? null);
  const [copyState, setCopyState] = useState<CopyState>("idle");
  const [pathInput, setPathInput] = useState<string>(() => initial?.tree.activePath ?? "");
  const [loadingFile, setLoadingFile] = useState(false);
  const [updatedSeq, setUpdatedSeq] = useState(0);

  const treeRef = useRef(tree);
  const fileRef = useRef(file);
  const renderedRef = useRef(rendered);
  const rawPrefRef = useRef(rawPref);
  const autoRef = useRef(auto);
  const activeRef = useRef(active);
  const unavailableRef = useRef(unavailable);
  const bootstrappedRef = useRef(initial?.bootstrapped ?? false);
  const dirSigsRef = useRef<Map<string, string>>(initial?.dirSigs ?? new Map());
  const mountedRef = useRef(true);
  const tickCountRef = useRef(0);
  const tickingRef = useRef(false);
  const toggleDirRef = useRef<(p: string) => Promise<void>>(async () => {});
  const openFileRef = useRef<(p: string, silent?: boolean) => Promise<unknown>>(async () => "none");
  const refreshAllRef = useRef<() => Promise<void>>(async () => {});
  const autoTickRef = useRef<() => Promise<void>>(async () => {});

  // Keep refs in sync with the latest rendered state.
  treeRef.current = tree;
  fileRef.current = file;
  renderedRef.current = rendered;
  rawPrefRef.current = rawPref;
  autoRef.current = auto;
  activeRef.current = active;
  unavailableRef.current = unavailable;

  const applyTree = (updater: (s: FileTreeState) => FileTreeState): void => {
    const next = updater(treeRef.current);
    if (next !== treeRef.current) {
      treeRef.current = next;
      if (mountedRef.current) setTree(next);
    }
  };
  const applyFile = (next: FileReadResponse | null): void => {
    fileRef.current = next;
    if (mountedRef.current) setFile(next);
  };
  const setUnavail = (msg: string | null): void => {
    unavailableRef.current = msg;
    if (mountedRef.current) setUnavailable(msg);
  };

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  // Persist panel state across RightPane tab switches.
  useEffect(() => {
    panelCache = {
      tree,
      file,
      rendered,
      rawPref,
      auto,
      unavailable,
      dirSigs: dirSigsRef.current,
      bootstrapped: bootstrappedRef.current,
    };
  }, [tree, file, rendered, rawPref, auto, unavailable]);

  useEffect(() => {
    setPathInput(tree.activePath);
  }, [tree.activePath]);

  // ---- lazy directory loading -------------------------------------------
  async function loadDir(
    path: string,
    opts: { force?: boolean; silent?: boolean; expand?: boolean; setActive?: boolean } = {},
  ): Promise<{ ok: boolean; changed?: boolean; error?: string }> {
    const p = normPath(path);
    const node = treeRef.current.dirs.get(p);
    if (node?.loading) return { ok: true, changed: false };
    if (node?.loaded && !opts.force) {
      if (opts.expand) applyTree((s) => expandPath(s, p));
      if (opts.setActive) applyTree((s) => setActivePath(s, p));
      return { ok: true, changed: false };
    }
    if (!opts.silent) applyTree((s) => setDirLoading(s, p, true));
    try {
      const data = await fetchFiles(p);
      const entries: FileEntry[] = data.entries ?? [];
      const sig = JSON.stringify(entries);
      const prevSig = dirSigsRef.current.get(p) ?? "";
      const changed = prevSig !== sig;
      dirSigsRef.current.set(p, sig);
      // Unchanged silent poll: avoid any state update / re-render.
      if (!changed && opts.silent && !opts.expand && !opts.setActive && node?.loaded) {
        return { ok: true, changed: false };
      }
      applyTree((s) => {
        let next = s;
        if (data.roots && data.roots.length > 0) next = syncRootsFromListing(next, data.roots);
        const curNode = next.dirs.get(p);
        if (changed || !curNode?.loaded || !opts.silent) {
          next = setDirEntries(next, p, entries, { activeParent: data.parent ?? undefined });
        } else if (curNode?.loading) {
          next = setDirLoading(next, p, false);
        }
        if (opts.expand) next = expandPath(next, p);
        if (opts.setActive) next = setActivePath(next, data.path || p, data.parent ?? undefined);
        return next;
      });
      return { ok: true, changed };
    } catch (e) {
      const msg = errText(e, "Cannot list directory");
      if (!opts.silent) applyTree((s) => setDirError(s, p, msg));
      return { ok: false, error: msg };
    }
  }

  /** Expand + load every ancestor directory needed to reveal `path`. */
  async function revealPath(path: string, isFile: boolean): Promise<void> {
    const roots = treeRef.current.roots;
    const dirs = ancestorDirs(path, roots, !isFile);
    for (const d of dirs) {
      applyTree((s) => expandPath(s, d));
      await loadDir(d, { silent: true, expand: true });
    }
  }

  // ---- bootstrap ---------------------------------------------------------
  async function bootstrap(): Promise<void> {
    applyTree((s) => setTreeError(s, ""));
    try {
      const data = await fetchFiles();
      const roots = data.roots ?? [];
      const p = normPath(data.path || roots[0]?.path || "");
      const entries: FileEntry[] = data.entries ?? [];
      if (p) dirSigsRef.current.set(p, JSON.stringify(entries));
      applyTree((s) => {
        let next = setRoots(s, roots);
        if (p) {
          next = setDirEntries(next, p, entries, { activeParent: data.parent ?? null });
          next = setActivePath(next, p, data.parent ?? undefined);
          next = expandPath(next, p);
          const root = rootOfPath(p, roots);
          if (root) next = expandPath(next, normPath(root.path));
        }
        return next;
      });
      const root = rootOfPath(p, roots);
      if (root && normPath(root.path) !== p) {
        applyTree((s) => expandPath(s, normPath(root.path)));
        await loadDir(normPath(root.path), { silent: true, expand: true });
      }
    } catch (e) {
      bootstrappedRef.current = false;
      applyTree((s) => setTreeError(s, errText(e, "Cannot list files")));
    }
  }

  // ---- file opening / viewer ---------------------------------------------
  type OpenStatus = "unchanged" | "changed" | "removed" | "error" | "none";
  async function openFile(
    path: string,
    silent = false,
    opts: { preserveRendered?: boolean; reveal?: boolean; preserveScroll?: boolean } = {},
  ): Promise<OpenStatus> {
    const p = normPath(path);
    if (silent) {
      const curFile = fileRef.current;
      if (!curFile || curFile.path !== p) return "none";
      let stat: FileStat;
      try {
        stat = await fetchFileStat(p);
      } catch (e) {
        setUnavail(errText(e, "File unavailable"));
        return "error";
      }
      if (stat.exists === false) {
        setUnavail("File removed or unavailable.");
        return "removed";
      }
      const wasUnavailable = !!unavailableRef.current;
      if (wasUnavailable) setUnavail(null);
      if (curFile.mtimeMs === stat.mtimeMs && curFile.size === stat.size) {
        return wasUnavailable ? "changed" : "unchanged";
      }
    } else {
      applyTree((s) => setTreeError(s, ""));
      if (mountedRef.current) setLoadingFile(true);
    }
    let data: FileReadResponse;
    try {
      data = await fetchFile(p);
    } catch (e) {
      const msg = errText(e, silent ? "File removed or unavailable." : "Cannot read file");
      if (silent) {
        setUnavail(msg);
      } else {
        applyTree((s) => setSelectedPath(s, p));
        applyFile(null);
        setUnavail(msg);
      }
      if (mountedRef.current) setLoadingFile(false);
      return silent ? "error" : "changed";
    }
    if (mountedRef.current) setLoadingFile(false);
    if (
      silent &&
      fileRef.current &&
      fileRef.current.path === data.path &&
      fileRef.current.mtimeMs === data.mtimeMs &&
      fileRef.current.size === data.size
    ) {
      const wasUnavailable = !!unavailableRef.current;
      if (wasUnavailable) setUnavail(null);
      return wasUnavailable ? "changed" : "unchanged";
    }
    if (!silent) {
      if (!opts.preserveRendered) {
        // Large Markdown docs (e.g. 346 KB / 824-row Master List) default to
        // the fast Raw view; Rendered stays one click away as an override.
        const nextRendered = data.markdown
          ? !rawPrefRef.current && (data.content?.length ?? 0) <= LARGE_DOC_CHARS
          : false;
        renderedRef.current = nextRendered;
        if (mountedRef.current) setRendered(nextRendered);
      }
      if (mountedRef.current) setUpdatedSeq(0);
      const par = parentPath(p, treeRef.current.roots);
      if (par) {
        applyTree((s) => setActivePath(s, par, parentPath(par, s.roots) ?? null));
        await revealPath(p, true);
      }
    } else if (mountedRef.current) {
      setUpdatedSeq((n) => n + 1);
    }
    setUnavail(null);
    applyTree((s) => setSelectedPath(s, p));
    applyFile(data);
    return "changed";
  }

  // ---- navigation --------------------------------------------------------
  async function navigateDir(path: string, _scroll = true): Promise<boolean> {
    const p = normPath(path);
    applyTree((s) => setTreeError(s, ""));
    const res = await loadDir(p, { setActive: true, expand: true });
    if (!res.ok) {
      applyTree((s) => setTreeError(s, res.error || "Cannot list directory"));
      return false;
    }
    await revealPath(p, false);
    applyTree((s) => setActivePath(s, p, parentPath(p, s.roots) ?? null));
    return true;
  }

  async function navigateFromInput(raw: string): Promise<void> {
    const val = (raw || "").trim();
    applyTree((s) => setTreeError(s, ""));
    if (!val) {
      const r0 = treeRef.current.roots[0];
      if (r0) await navigateDir(r0.path);
      return;
    }
    const p = normPath(val);
    const dirRes = await loadDir(p, { setActive: true, expand: true });
    if (dirRes.ok) {
      await revealPath(p, false);
      applyTree((s) => setActivePath(s, p, parentPath(p, s.roots) ?? null));
      if (mountedRef.current) setPathInput(treeRef.current.activePath);
      return;
    }
    const idx = p.lastIndexOf("/");
    const parent = idx > 0 ? p.slice(0, idx) : "/";
    const parRes = await loadDir(parent, { setActive: true, expand: true });
    if (parRes.ok) {
      await revealPath(parent, false);
      applyTree((s) => setActivePath(s, parent, parentPath(parent, s.roots) ?? null));
      if (mountedRef.current) setPathInput(treeRef.current.activePath);
      await openFile(p, false, { reveal: false });
      return;
    }
    applyTree((s) => setTreeError(s, dirRes.error || "Cannot open path"));
  }

  async function toggleDir(path: string): Promise<void> {
    const p = normPath(path);
    applyTree((s) => setTreeError(s, ""));
    if (treeRef.current.expanded.has(p)) {
      applyTree((s) => collapsePath(s, p));
      applyTree((s) => setActivePath(s, p));
      return;
    }
    applyTree((s) => expandPath(s, p));
    applyTree((s) => setActivePath(s, p));
    const node = treeRef.current.dirs.get(p);
    if (!node || (!node.loaded && !node.loading)) {
      await loadDir(p, { silent: true, expand: true });
    }
  }

  async function openMasterList(): Promise<void> {
    const roots = treeRef.current.roots;
    const root =
      roots.find((r) => r.name === "dsh-lite repo") ??
      roots.find((r) => normPath(r.path).endsWith("/repos/dsh-lite"));
    if (!root) {
      applyTree((s) => setTreeError(s, "dsh-lite repo root is not available"));
      return;
    }
    const target = `${normPath(root.path)}/docs/DSH_FEATURE_MASTER_LIST.md`;
    await revealPath(target, true);
    await openFile(target, false, { reveal: true });
  }

  async function refreshDirs(force: boolean): Promise<void> {
    const s = treeRef.current;
    const paths = new Set<string>();
    if (s.activePath) paths.add(normPath(s.activePath));
    for (const p of s.expanded) paths.add(normPath(p));
    for (const p of paths) {
      const node = treeRef.current.dirs.get(p);
      if (!node || !node.loaded || node.loading) continue;
      await loadDir(p, { silent: true, force });
    }
  }

  async function refreshAll(): Promise<void> {
    if (!bootstrappedRef.current || treeRef.current.roots.length === 0) {
      bootstrappedRef.current = true;
      await bootstrap();
      return;
    }
    await refreshDirs(true);
    const sel = treeRef.current.selected;
    if (sel) await openFile(sel, false, { preserveRendered: true, reveal: false, preserveScroll: true });
  }

  async function autoTick(): Promise<void> {
    if (!activeRef.current || !autoRef.current) return;
    if (typeof document !== "undefined" && document.visibilityState !== "visible") return;
    // In-flight guard: a slow stat/fetch must not let the next 2s interval tick
    // overlap and duplicate requests.
    if (tickingRef.current) return;
    tickingRef.current = true;
    try {
      const sel = treeRef.current.selected;
      // Stat-only polling for the selected file every 2s; content is fetched only
      // when mtimeMs/size changes (or the file returns after being removed).
      const status: OpenStatus = sel ? await openFile(sel, true) : "none";
      tickCountRef.current += 1;
      // Stat-only policy: unchanged ticks with a selected file issue ZERO
      // /api/files requests. Expanded/active dirs refresh only when the selected
      // file changed or was removed (or toggled back); with no selection a
      // throttled tree sweep runs every 8th tick (~16s).
      const plan = planAutoTick({ status, hasSelection: !!sel, tick: tickCountRef.current });
      if (plan.refreshDirs) {
        await refreshDirs(true);
      }
    } finally {
      tickingRef.current = false;
    }
  }
  autoTickRef.current = autoTick;
  refreshAllRef.current = refreshAll;

  // ---- effects -----------------------------------------------------------
  useEffect(() => {
    activeRef.current = active;
    if (!active) return;
    if (!bootstrappedRef.current) {
      bootstrappedRef.current = true;
      void bootstrap();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active]);

  useEffect(() => {
    activeRef.current = active;
    autoRef.current = auto;
    if (!active || !auto) return;
    const id = window.setInterval(() => {
      void autoTickRef.current();
    }, 2000);
    const onVisibility = (): void => {
      if (typeof document !== "undefined" && document.visibilityState === "visible") {
        void autoTickRef.current();
      }
    };
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      window.clearInterval(id);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [active, auto]);

  // ---- handlers ----------------------------------------------------------
  const toggleAuto = useCallback((): void => {
    const next = !autoRef.current;
    autoRef.current = next;
    setAuto(next);
    if (next && activeRef.current) void autoTickRef.current();
  }, []);

  const toggleRendered = useCallback((): void => {
    if (!fileRef.current?.markdown) return;
    rawPrefRef.current = false;
    renderedRef.current = true;
    setRawPref(false);
    setRendered(true);
  }, []);

  const toggleRaw = useCallback((): void => {
    if (!fileRef.current) return;
    rawPrefRef.current = true;
    renderedRef.current = false;
    setRawPref(true);
    setRendered(false);
  }, []);

  const handleCopy = useCallback(async (): Promise<void> => {
    const content = fileRef.current?.content ?? "";
    if (!content) return;
    let ok = false;
    try {
      if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        await navigator.clipboard.writeText(content);
        ok = true;
      }
    } catch {
      ok = false;
    }
    if (!ok) {
      try {
        const ta = document.createElement("textarea");
        ta.value = content;
        ta.setAttribute("readonly", "");
        ta.style.position = "fixed";
        ta.style.top = "0";
        ta.style.left = "0";
        ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.focus();
        ta.select();
        ok = document.execCommand("copy");
        document.body.removeChild(ta);
      } catch {
        ok = false;
      }
    }
    setCopyState(ok ? "copied" : "failed");
    window.setTimeout(() => {
      if (mountedRef.current) setCopyState("idle");
    }, 1200);
  }, []);

  const handleRefresh = useCallback((): void => {
    void refreshAllRef.current();
  }, []);

  const handleCopyClick = useCallback((): void => {
    void handleCopy();
  }, [handleCopy]);

  // Stable handlers so FileTree's memo is effective when FilesPanel re-renders
  // for unrelated reasons (path input typing, viewer updates, auto ticks).
  toggleDirRef.current = toggleDir;
  openFileRef.current = openFile;
  const onToggleDirStable = useCallback((p: string): void => {
    void toggleDirRef.current(p);
  }, []);
  const onOpenFileStable = useCallback((p: string): void => {
    void openFileRef.current(p, false);
  }, []);

  // ---- derived render data ----------------------------------------------
  const rows = useMemo(() => flattenVisibleTree(tree), [tree]);
  const crumbs = useMemo(() => breadcrumbSegments(tree.activePath, tree.roots), [tree.activePath, tree.roots]);
  const activeRoot = activeRootPath(tree);
  const upDisabled = parentPath(tree.activePath, tree.roots) === null && !tree.parent;

  if (!active) return null;

  return (
    <div id="filesPanel" className="files-panel" aria-label="Files">
      <div className="files-top">
        <div className="files-roots" id="filesRoots">
          {tree.roots.map((r) => {
            const rp = normPath(r.path);
            return (
              <button
                key={rp}
                type="button"
                className={"files-root-btn" + (activeRoot === rp ? " active" : "")}
                data-root={rp}
                title={rp}
                onClick={() => void navigateDir(rp)}
              >
                {r.name || baseName(rp)}
              </button>
            );
          })}
          <button
            id="filesMasterBtn"
            type="button"
            className="files-root-btn"
            title="Open docs/DSH_FEATURE_MASTER_LIST.md from dsh-lite repo"
            onClick={() => void openMasterList()}
          >
            📄 Master List
          </button>
        </div>
        <div className="files-path-row">
          <input
            id="filesPath"
            className="files-path mono"
            type="text"
            spellCheck={false}
            autoComplete="off"
            aria-label="Current path"
            value={pathInput}
            onChange={(e) => setPathInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") {
                e.preventDefault();
                void navigateFromInput(pathInput);
              } else if (e.key === "Escape") {
                e.preventDefault();
                setPathInput(treeRef.current.activePath);
              }
            }}
          />
        </div>
        <div id="filesBreadcrumb" className="files-breadcrumb" aria-label="Path breadcrumb">
          {crumbs.map((seg, i) => (
            <span key={seg.path} className="files-crumb-wrap">
              {i > 0 && <span className="files-crumb-sep" aria-hidden="true">/</span>}
              <button
                type="button"
                className="files-crumb"
                title={seg.path}
                onClick={() => void navigateDir(seg.path)}
              >
                {seg.name}
              </button>
            </span>
          ))}
        </div>
      </div>

      <div className="files-body-split">
        <aside className="files-side">
          <div className="files-tree-tools">
            <input
              id="filesFilter"
              className="files-filter"
              type="text"
              placeholder="Filter loaded tree…"
              spellCheck={false}
              autoComplete="off"
              aria-label="Filter loaded tree"
              value={tree.filter}
              onChange={(e) => applyTree((s) => setFilter(s, e.target.value))}
            />
            <button
              id="filesUp"
              type="button"
              className="files-tool-btn"
              title="Parent directory"
              disabled={upDisabled}
              onClick={() => {
                const par = parentPath(treeRef.current.activePath, treeRef.current.roots) ?? treeRef.current.parent;
                if (par) void navigateDir(par);
              }}
            >
              ↑ Up
            </button>
          </div>
          <div id="filesTreeMsg" className={"files-tree-msg" + (tree.treeError ? " show" : "")} role="status">
            {tree.treeError}
          </div>
          <FileTree
            rows={rows}
            dirs={tree.dirs}
            filter={tree.filter}
            treeError={tree.treeError}
            hasRoots={tree.roots.length > 0}
            selectedPath={tree.selected ?? tree.activePath ?? null}
            onToggleDir={onToggleDirStable}
            onOpenFile={onOpenFileStable}
          />
        </aside>
        <FileViewer
          file={file}
          rendered={rendered}
          auto={auto}
          unavailable={unavailable}
          loading={loadingFile}
          copyState={copyState}
          updatedSeq={updatedSeq}
          onToggleRendered={toggleRendered}
          onToggleRaw={toggleRaw}
          onRefresh={handleRefresh}
          onToggleAuto={toggleAuto}
          onCopy={handleCopyClick}
        />
      </div>
    </div>
  );
}

export default FilesPanel;
