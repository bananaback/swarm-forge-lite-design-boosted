// Pure nested file-tree model for the docked Files panel.
//
// Owns path helpers, lazy per-directory children (Map), expand/collapse state,
// filter-over-loaded-tree flattening with ancestor retention, and reveal
// helpers. No DOM/React/fetch here so it is trivially unit-testable.

import type { FileEntry, FileRoot } from "../types";

/** Loaded state of one directory node. */
export interface DirNode {
  entries: FileEntry[];
  loaded: boolean;
  loading: boolean;
  error: string;
}

/** Complete pure state of the file tree panel. */
export interface FileTreeState {
  roots: FileRoot[];
  dirs: Map<string, DirNode>;
  expanded: Set<string>;
  activePath: string;
  parent: string | null;
  selected: string | null;
  filter: string;
  treeError: string;
}

/** One visible row of the flattened tree, ready to render. */
export interface TreeRow {
  entry: FileEntry;
  depth: number;
  expanded: boolean;
  matched: boolean;
  active: boolean;
}

export interface BreadcrumbSegment {
  name: string;
  path: string;
}

/** Normalize a path: forward slashes, collapse duplicate/trailing slashes. */
export function normPath(p: string): string {
  let s = String(p ?? "").trim().replace(/\\/g, "/");
  if (!s) return "/";
  s = s.replace(/\/+/g, "/");
  if (s.length > 1 && s.endsWith("/")) s = s.replace(/\/+$/, "");
  return s || "/";
}

/** Join a directory path and a child name. */
export function joinPath(base: string, name: string): string {
  const b = normPath(base);
  return b === "/" ? `/${name}` : `${b}/${name}`;
}

/** Basename of a path (root "/" returns "/"). */
export function baseName(p: string): string {
  const n = normPath(p);
  if (n === "/") return "/";
  const idx = n.lastIndexOf("/");
  return idx < 0 ? n : n.slice(idx + 1);
}

/** True when `child` equals `parent` or lies beneath it (boundary-safe). */
export function isPathInside(child: string, parent: string): boolean {
  const c = normPath(child);
  const p = normPath(parent);
  if (c === p) return true;
  return p === "/" ? c.startsWith("/") : c.startsWith(`${p}/`);
}

/** Root containing `path`, preferring the longest matching root. */
export function rootOfPath(path: string, roots: readonly FileRoot[]): FileRoot | null {
  const p = normPath(path);
  let best: FileRoot | null = null;
  let bestLen = -1;
  for (const r of roots) {
    const rp = normPath(r.path);
    if (!rp) continue;
    if (isPathInside(p, rp) && rp.length > bestLen) {
      best = r;
      bestLen = rp.length;
    }
  }
  return best;
}

/** Parent directory within the containing root, or null at the root/top. */
export function parentPath(path: string, roots: readonly FileRoot[]): string | null {
  const p = normPath(path);
  const root = rootOfPath(p, roots);
  if (!root) return null;
  const rp = normPath(root.path);
  if (p === rp) return null;
  const idx = p.lastIndexOf("/");
  if (idx <= 0) return null;
  const par = p.slice(0, idx) || "/";
  return isPathInside(par, rp) ? par : null;
}

/** Breadcrumb segments from the containing root down to `path`. */
export function breadcrumbSegments(path: string, roots: readonly FileRoot[]): BreadcrumbSegment[] {
  const p = normPath(path);
  const root = rootOfPath(p, roots);
  if (!root) return p && p !== "/" ? [{ name: p, path: p }] : [];
  const rp = normPath(root.path);
  const out: BreadcrumbSegment[] = [{ name: root.name || rp, path: rp }];
  if (p === rp) return out;
  const rel = p.slice(rp === "/" ? 1 : rp.length + 1);
  let cur = rp;
  for (const seg of rel.split("/").filter(Boolean)) {
    cur = joinPath(cur, seg);
    out.push({ name: seg, path: cur });
  }
  return out;
}

/** Initial empty tree state. */
export function createFileTreeState(init: Partial<FileTreeState> = {}): FileTreeState {
  return {
    roots: init.roots ? [...init.roots] : [],
    dirs: init.dirs ? new Map(init.dirs) : new Map(),
    expanded: init.expanded ? new Set(init.expanded) : new Set(),
    activePath: init.activePath ?? "",
    parent: init.parent ?? null,
    selected: init.selected ?? null,
    filter: init.filter ?? "",
    treeError: init.treeError ?? "",
  };
}

/** Replace the allowed roots list. */
export function setRoots(state: FileTreeState, roots: readonly FileRoot[]): FileTreeState {
  return { ...state, roots: [...roots] };
}

/** Mark a directory as loading (preserving previously loaded entries). */
export function setDirLoading(state: FileTreeState, path: string, loading: boolean): FileTreeState {
  const p = normPath(path);
  const prev = state.dirs.get(p) ?? { entries: [], loaded: false, loading: false, error: "" };
  const dirs = new Map(state.dirs);
  dirs.set(p, { ...prev, loading });
  return { ...state, dirs };
}

/** Store a directory's freshly listed entries. */
export function setDirEntries(
  state: FileTreeState,
  path: string,
  entries: readonly FileEntry[],
  options: { activeParent?: string | null; clearError?: boolean } = {},
): FileTreeState {
  const p = normPath(path);
  const dirs = new Map(state.dirs);
  dirs.set(p, {
    entries: [...entries],
    loaded: true,
    loading: false,
    error: "",
  });
  const next: FileTreeState = {
    ...state,
    dirs,
    parent: state.activePath === p && options.activeParent !== undefined ? options.activeParent : state.parent,
    treeError: options.clearError ? "" : state.treeError,
  };
  return next;
}

/** Record a directory listing error. */
export function setDirError(state: FileTreeState, path: string, error: string): FileTreeState {
  const p = normPath(path);
  const prev = state.dirs.get(p) ?? { entries: [], loaded: false, loading: false, error: "" };
  const dirs = new Map(state.dirs);
  dirs.set(p, { ...prev, loading: false, error });
  return { ...state, dirs };
}

/** Expand one directory path. */
export function expandPath(state: FileTreeState, path: string): FileTreeState {
  const p = normPath(path);
  if (state.expanded.has(p)) return state;
  const expanded = new Set(state.expanded);
  expanded.add(p);
  return { ...state, expanded };
}

/** Collapse one directory path. */
export function collapsePath(state: FileTreeState, path: string): FileTreeState {
  const p = normPath(path);
  if (!state.expanded.has(p)) return state;
  const expanded = new Set(state.expanded);
  expanded.delete(p);
  return { ...state, expanded };
}

/** Toggle a directory path; returns the next state and whether it is now expanded. */
export function toggleExpanded(
  state: FileTreeState,
  path: string,
): { state: FileTreeState; expanded: boolean } {
  const p = normPath(path);
  if (state.expanded.has(p)) {
    return { state: collapsePath(state, p), expanded: false };
  }
  return { state: expandPath(state, p), expanded: true };
}

/** Set the active directory / selected file / filter / tree error. */
export function setActivePath(state: FileTreeState, path: string, parent?: string | null): FileTreeState {
  const p = path ? normPath(path) : "";
  const par = parent !== undefined ? parent : p ? parentPath(p, state.roots) : null;
  return { ...state, activePath: p, parent: par };
}

export function setSelectedPath(state: FileTreeState, path: string | null): FileTreeState {
  return { ...state, selected: path ? normPath(path) : null };
}

export function setFilter(state: FileTreeState, filter: string): FileTreeState {
  return { ...state, filter };
}

export function setTreeError(state: FileTreeState, treeError: string): FileTreeState {
  return { ...state, treeError };
}

/**
 * Directory paths that must be expanded (and therefore loaded) to reveal
 * `path`: the containing root plus every ancestor directory below it. The
 * target itself is included only when `includeTarget` is true (directory
 * navigation); file reveal excludes the file itself.
 */
export function ancestorDirs(path: string, roots: readonly FileRoot[], includeTarget = false): string[] {
  const p = normPath(path);
  const root = rootOfPath(p, roots);
  if (!root) return [];
  const rp = normPath(root.path);
  if (p === rp) return [rp];
  const rel = p.slice(rp === "/" ? 1 : rp.length + 1);
  const segs = rel.split("/").filter(Boolean);
  const dirs: string[] = [rp];
  const upto = includeTarget ? segs.length : Math.max(0, segs.length - 1);
  let cur = rp;
  for (let i = 0; i < upto; i += 1) {
    cur = joinPath(cur, segs[i] as string);
    dirs.push(cur);
  }
  return dirs;
}

/** Expand every ancestor directory needed to reveal `path`. */
export function revealAncestors(state: FileTreeState, path: string, includeTarget = false): FileTreeState {
  const dirs = ancestorDirs(path, state.roots, includeTarget);
  if (dirs.length === 0) return state;
  let changed = false;
  const expanded = new Set(state.expanded);
  for (const d of dirs) {
    if (!expanded.has(d)) {
      expanded.add(d);
      changed = true;
    }
  }
  return changed ? { ...state, expanded } : state;
}

/** Whether a loaded entry matches the filter by name or has matching loaded descendants. */
export function nodeMatches(state: FileTreeState, entry: FileEntry, filter: string): boolean {
  const lf = filter.trim().toLowerCase();
  if (!lf) return true;
  const name = (entry.name || baseName(entry.path)).toLowerCase();
  if (name.includes(lf)) return true;
  if (entry.type === "dir") {
    const node = state.dirs.get(normPath(entry.path));
    if (node?.loaded) return node.entries.some((child) => nodeMatches(state, child, lf));
  }
  return false;
}

/**
 * Flatten the loaded tree into visible rows for rendering.
 *
 * Without a filter, expanded directories emit their loaded children. With a
 * filter, only entries matching by name or having matching loaded descendants
 * are kept, and matching directories auto-expand (their ancestors are retained
 * because the directory itself matched via `nodeMatches`).
 */
export function flattenVisibleTree(state: FileTreeState, filterOverride?: string): TreeRow[] {
  const lf = (filterOverride ?? state.filter ?? "").trim().toLowerCase();
  const rows: TreeRow[] = [];
  const walk = (entry: FileEntry, depth: number): boolean => {
    const path = normPath(entry.path);
    const isDir = entry.type === "dir";
    const name = entry.name || baseName(path);
    const nameMatch = !lf || name.toLowerCase().includes(lf);
    const node = isDir ? state.dirs.get(path) : undefined;
    let childMatches = false;
    if (lf && isDir && node?.loaded) {
      childMatches = node.entries.some((child) => nodeMatches(state, child, lf));
    }
    if (lf && !nameMatch && !childMatches) return false;
    const expanded = isDir && (state.expanded.has(path) || (!!lf && childMatches));
    const active = isDir ? state.activePath === path : state.selected === path;
    rows.push({
      entry: { ...entry, path, name, type: isDir ? "dir" : "file" },
      depth,
      expanded,
      matched: !!lf && nameMatch,
      active,
    });
    if (isDir && expanded && node?.loaded) {
      for (const child of node.entries) walk(child, depth + 1);
    }
    return true;
  };
  for (const r of state.roots) {
    const rp = normPath(r.path);
    walk({ name: r.name || baseName(rp), path: rp, type: "dir" }, 0);
  }
  return rows;
}

/** Convenience: flatten with the state's current filter. */
export function filterLoadedTree(state: FileTreeState): TreeRow[] {
  return flattenVisibleTree(state, state.filter);
}

/** Normalized path of the active root (for root shortcut highlight), or null. */
export function activeRootPath(state: FileTreeState): string | null {
  const root = rootOfPath(state.activePath, state.roots);
  return root ? normPath(root.path) : null;
}

/** Look up a loaded directory node without creating it. */
export function getDir(state: FileTreeState, path: string): DirNode | undefined {
  return state.dirs.get(normPath(path));
}

/** Replace/merge roots, keeping expanded paths and dirs intact. */
export function syncRootsFromListing(state: FileTreeState, roots: readonly FileRoot[]): FileTreeState {
  if (roots.length === 0) return state;
  const same =
    roots.length === state.roots.length &&
    roots.every((r, i) => normPath(r.path) === normPath(state.roots[i]?.path ?? "") && r.name === state.roots[i]?.name);
  return same ? state : { ...state, roots: [...roots] };
}

/** Result of one silent file-stat check during auto-reload polling. */
export type AutoOpenStatus = "unchanged" | "changed" | "removed" | "error" | "none";

/**
 * Decide whether an auto-reload tick should refresh expanded/active directory
 * listings (`/api/files`).
 *
 * Stat-only policy: with a selected file, unchanged/error ticks issue ZERO
 * directory requests; directories refresh only when the file changed, was
 * removed, or toggled back from removed. With no selected file (pure tree
 * browsing) a throttled sweep runs every `sweepEvery` ticks (default 8 ≈ 16s).
 */
export function planAutoTick(input: {
  status: AutoOpenStatus;
  hasSelection: boolean;
  tick: number;
  sweepEvery?: number;
}): { refreshDirs: boolean } {
  if (input.status === "changed" || input.status === "removed") return { refreshDirs: true };
  if (!input.hasSelection) {
    const every = input.sweepEvery ?? 8;
    return { refreshDirs: every > 0 && input.tick % every === 0 };
  }
  return { refreshDirs: false };
}
