import { describe, expect, it } from "vitest";
import type { FileEntry, FileRoot } from "../../src/types";
import {
  activeRootPath,
  ancestorDirs,
  baseName,
  breadcrumbSegments,
  collapsePath,
  createFileTreeState,
  expandPath,
  filterLoadedTree,
  flattenVisibleTree,
  getDir,
  isPathInside,
  joinPath,
  nodeMatches,
  normPath,
  parentPath,
  planAutoTick,
  revealAncestors,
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
  toggleExpanded,
  type FileTreeState,
} from "../../src/lib/fileTree";

const ROOTS: FileRoot[] = [
  { name: "Swarm", path: "/work/swarm" },
  { name: "Repo", path: "/work/swarm/sub" },
  { name: "Root", path: "/" },
];

function dir(path: string, name?: string): FileEntry {
  return { name: name ?? baseName(path), path, type: "dir" };
}

function file(path: string, name?: string): FileEntry {
  return { name: name ?? baseName(path), path, type: "file" };
}

/** Build a small tree: /work/swarm -> { docs/, readme.md, src/ }; docs -> { a.md, nested/ }; nested -> { b.md }. */
function makeTree(): FileTreeState {
  let state = createFileTreeState({ roots: ROOTS });
  state = setDirEntries(state, "/work/swarm", [dir("/work/swarm/docs"), file("/work/swarm/readme.md"), dir("/work/swarm/src")]);
  state = setDirEntries(state, "/work/swarm/docs", [file("/work/swarm/docs/a.md"), dir("/work/swarm/docs/nested")]);
  state = setDirEntries(state, "/work/swarm/docs/nested", [file("/work/swarm/docs/nested/b.md")]);
  state = setDirEntries(state, "/work/swarm/src", [file("/work/swarm/src/index.ts")]);
  return state;
}

describe("fileTree path helpers", () => {
  it("normPath normalizes slashes, trailing slashes and empty input", () => {
    expect(normPath("")).toBe("/");
    expect(normPath("   ")).toBe("/");
    expect(normPath("/")).toBe("/");
    expect(normPath("/a/b/")).toBe("/a/b");
    expect(normPath("a//b///c")).toBe("a/b/c");
    expect(normPath("a\\b\\c")).toBe("a/b/c");
    expect(normPath("/a/b//")).toBe("/a/b");
  });

  it("joinPath and baseName handle root and nested paths", () => {
    expect(joinPath("/", "a")).toBe("/a");
    expect(joinPath("/a/", "b")).toBe("/a/b");
    expect(joinPath("a", "b")).toBe("a/b");
    expect(baseName("/")).toBe("/");
    expect(baseName("/a/b/c.md")).toBe("c.md");
    expect(baseName("plain.txt")).toBe("plain.txt");
  });

  it("isPathInside is boundary-safe and root-aware", () => {
    expect(isPathInside("/a/b", "/a")).toBe(true);
    expect(isPathInside("/a/b", "/a/b")).toBe(true);
    expect(isPathInside("/a/bc", "/a/b")).toBe(false);
    expect(isPathInside("/a", "/a/b")).toBe(false);
    expect(isPathInside("/anything", "/")).toBe(true);
    expect(isPathInside("/a/b/", "/a/")).toBe(true);
  });

  it("rootOfPath picks the longest matching root and returns null outside all roots", () => {
    expect(rootOfPath("/work/swarm/readme.md", ROOTS)?.name).toBe("Swarm");
    expect(rootOfPath("/work/swarm/sub/x.ts", ROOTS)?.name).toBe("Repo");
    expect(rootOfPath("/elsewhere/file.txt", ROOTS)?.name).toBe("Root");
    expect(rootOfPath("/elsewhere/file.txt", ROOTS.slice(0, 2))).toBeNull();
    // Empty path normalizes to "/" so a "/" root still matches; without a "/" root it is null.
    expect(rootOfPath("", ROOTS)?.name).toBe("Root");
    expect(rootOfPath("", ROOTS.slice(0, 2))).toBeNull();
  });

  it("parentPath stops at the containing root", () => {
    expect(parentPath("/work/swarm/readme.md", ROOTS)).toBe("/work/swarm");
    expect(parentPath("/work/swarm/docs/a.md", ROOTS)).toBe("/work/swarm/docs");
    expect(parentPath("/work/swarm", ROOTS)).toBeNull();
    expect(parentPath("/work/swarm/sub", ROOTS)).toBeNull();
    expect(parentPath("/outside", ROOTS.slice(0, 2))).toBeNull();
  });

  it("breadcrumbSegments starts at the root name and walks down", () => {
    expect(breadcrumbSegments("/work/swarm", ROOTS)).toEqual([{ name: "Swarm", path: "/work/swarm" }]);
    expect(breadcrumbSegments("/work/swarm/docs/a.md", ROOTS)).toEqual([
      { name: "Swarm", path: "/work/swarm" },
      { name: "docs", path: "/work/swarm/docs" },
      { name: "a.md", path: "/work/swarm/docs/a.md" },
    ]);
    expect(breadcrumbSegments("/no-root/x", ROOTS.slice(0, 2))).toEqual([{ name: "/no-root/x", path: "/no-root/x" }]);
    expect(breadcrumbSegments("", ROOTS.slice(0, 2))).toEqual([]);
  });
});

describe("fileTree state transitions", () => {
  it("createFileTreeState returns isolated empty structures", () => {
    const a = createFileTreeState();
    const b = createFileTreeState();
    expect(a.roots).toEqual([]);
    expect(a.dirs).toBeInstanceOf(Map);
    expect(a.expanded).toBeInstanceOf(Set);
    expect(a.activePath).toBe("");
    expect(a.parent).toBeNull();
    expect(a.selected).toBeNull();
    expect(a.filter).toBe("");
    expect(a.treeError).toBe("");
    expect(a.dirs).not.toBe(b.dirs);
    expect(a.expanded).not.toBe(b.expanded);
  });

  it("setRoots copies roots without mutating input", () => {
    const roots = [{ name: "A", path: "/a" }];
    const state = setRoots(createFileTreeState(), roots);
    roots.push({ name: "B", path: "/b" });
    expect(state.roots).toEqual([{ name: "A", path: "/a" }]);
  });

  it("setDirLoading / setDirEntries / setDirError manage dir nodes immutably", () => {
    let state = createFileTreeState({ roots: ROOTS });
    state = setDirLoading(state, "/work/swarm", true);
    expect(getDir(state, "/work/swarm")?.loading).toBe(true);
    expect(getDir(state, "/work/swarm")?.loaded).toBe(false);

    state = setDirEntries(state, "/work/swarm", [file("/work/swarm/a.md")]);
    const node = getDir(state, "/work/swarm");
    expect(node?.loaded).toBe(true);
    expect(node?.loading).toBe(false);
    expect(node?.error).toBe("");
    expect(node?.entries).toHaveLength(1);

    state = setDirError(state, "/work/swarm/bad", "denied");
    expect(getDir(state, "/work/swarm/bad")?.error).toBe("denied");
    expect(getDir(state, "/work/swarm/bad")?.loading).toBe(false);
    expect(getDir(state, "/work/swarm/bad")?.loaded).toBe(false);
  });

  it("setDirEntries updates parent only when activePath matches", () => {
    let state = createFileTreeState({ roots: ROOTS });
    state = setActivePath(state, "/work/swarm");
    expect(state.parent).toBeNull();
    state = setDirEntries(state, "/work/swarm", [], { activeParent: "/work/swarm", clearError: true });
    expect(state.parent).toBe("/work/swarm");
    state = setActivePath(state, "/work/swarm/docs");
    expect(state.parent).toBe("/work/swarm");
    state = setDirEntries(state, "/work/swarm", [], { activeParent: "/other" });
    expect(state.parent).toBe("/work/swarm");
  });

  it("expand/collapse/toggleExpanded update the expanded Set immutably", () => {
    let state = createFileTreeState({ roots: ROOTS });
    expect(expandPath(state, "/work/swarm").expanded.has("/work/swarm")).toBe(true);
    expect(state.expanded.has("/work/swarm")).toBe(false);
    state = expandPath(state, "/work/swarm");
    expect(expandPath(state, "/work/swarm")).toBe(state);
    expect(collapsePath(state, "/not-expanded")).toBe(state);
    const toggled = toggleExpanded(state, "/work/swarm");
    expect(toggled.expanded).toBe(false);
    expect(toggled.state.expanded.has("/work/swarm")).toBe(false);
    const toggled2 = toggleExpanded(toggled.state, "/work/swarm");
    expect(toggled2.expanded).toBe(true);
    expect(toggled2.state.expanded.has("/work/swarm")).toBe(true);
    expect(collapsePath(toggled2.state, "/work/swarm").expanded.has("/work/swarm")).toBe(false);
  });

  it("setActivePath / setSelectedPath / setFilter / setTreeError normalize and set fields", () => {
    let state = createFileTreeState({ roots: ROOTS });
    state = setActivePath(state, "/work/swarm/docs/");
    expect(state.activePath).toBe("/work/swarm/docs");
    expect(state.parent).toBe("/work/swarm");
    state = setActivePath(state, "", "/explicit");
    expect(state.activePath).toBe("");
    expect(state.parent).toBe("/explicit");
    state = setSelectedPath(state, "/work/swarm/docs/a.md");
    expect(state.selected).toBe("/work/swarm/docs/a.md");
    expect(setSelectedPath(state, null).selected).toBeNull();
    expect(setFilter(state, "readme").filter).toBe("readme");
    expect(setTreeError(state, "boom").treeError).toBe("boom");
  });
});

describe("fileTree reveal / filter / flatten", () => {
  it("ancestorDirs lists root + ancestor dirs, excluding file target by default", () => {
    expect(ancestorDirs("/work/swarm/docs/nested/b.md", ROOTS)).toEqual([
      "/work/swarm",
      "/work/swarm/docs",
      "/work/swarm/docs/nested",
    ]);
    expect(ancestorDirs("/work/swarm/docs/nested", ROOTS, true)).toEqual([
      "/work/swarm",
      "/work/swarm/docs",
      "/work/swarm/docs/nested",
    ]);
    expect(ancestorDirs("/work/swarm", ROOTS)).toEqual(["/work/swarm"]);
    expect(ancestorDirs("/outside/x", ROOTS.slice(0, 2))).toEqual([]);
  });

  it("revealAncestors expands all needed dirs and returns the same state when unchanged", () => {
    let state = createFileTreeState({ roots: ROOTS });
    const revealed = revealAncestors(state, "/work/swarm/docs/nested/b.md");
    expect([...revealed.expanded].sort()).toEqual([
      "/work/swarm",
      "/work/swarm/docs",
      "/work/swarm/docs/nested",
    ]);
    expect(state.expanded.size).toBe(0);
    expect(revealAncestors(revealed, "/work/swarm/docs/nested/b.md")).toBe(revealed);
    // Without a "/" root, paths outside every root are a no-op.
    const noRootMatch = createFileTreeState({ roots: ROOTS.slice(0, 2) });
    expect(revealAncestors(noRootMatch, "/outside/x")).toBe(noRootMatch);
    // With a "/" root, outside paths expand the "/" and child directories.
    const withRoot = revealAncestors(state, "/outside/x");
    expect(withRoot.expanded.has("/")).toBe(true);
    expect(withRoot.expanded.has("/outside")).toBe(true);
  });

  it("nodeMatches matches names and loaded descendants case-insensitively", () => {
    const state = makeTree();
    expect(nodeMatches(state, file("/work/swarm/readme.md"), "")).toBe(true);
    expect(nodeMatches(state, file("/work/swarm/readme.md"), "READ")).toBe(true);
    expect(nodeMatches(state, file("/work/swarm/readme.md"), "nope")).toBe(false);
    expect(nodeMatches(state, dir("/work/swarm/docs"), "nested")).toBe(true);
    expect(nodeMatches(state, dir("/work/swarm/docs"), "b.md")).toBe(true);
    expect(nodeMatches(state, dir("/work/swarm/src"), "readme")).toBe(false);
    expect(nodeMatches(state, dir("/work/swarm/unloaded"), "anything")).toBe(false);
  });

  it("flattenVisibleTree emits roots and expanded children with depth/expanded/active", () => {
    let state = makeTree();
    const collapsed = flattenVisibleTree(state);
    // Roots render in declared order: Swarm, Repo (sub), Root (/).
    expect(collapsed.map((r) => [r.entry.path, r.depth, r.expanded, r.active])).toEqual([
      ["/work/swarm", 0, false, false],
      ["/work/swarm/sub", 0, false, false],
      ["/", 0, false, false],
    ]);

    state = expandPath(state, "/work/swarm");
    state = setSelectedPath(state, "/work/swarm/readme.md");
    const rows = flattenVisibleTree(state);
    const swarmIndex = rows.findIndex((r) => r.entry.path === "/work/swarm");
    expect(rows[swarmIndex]?.expanded).toBe(true);
    expect(rows.slice(swarmIndex + 1, swarmIndex + 4).map((r) => [r.entry.path, r.depth])).toEqual([
      ["/work/swarm/docs", 1],
      ["/work/swarm/readme.md", 1],
      ["/work/swarm/src", 1],
    ]);
    const readme = rows.find((r) => r.entry.path === "/work/swarm/readme.md");
    expect(readme?.active).toBe(true);
    expect(readme?.matched).toBe(false);

    // Active directory marks the dir row active.
    state = setActivePath(state, "/work/swarm/docs");
    expect(flattenVisibleTree(state).find((r) => r.entry.path === "/work/swarm/docs")?.active).toBe(true);
  });

  it("filterLoadedTree keeps matching entries and their ancestors, auto-expanding matches", () => {
    let state = makeTree();
    state = setFilter(state, "b.md");
    const rows = filterLoadedTree(state);
    const paths = rows.map((r) => r.entry.path);
    // b.md lives under docs/nested; all ancestors stay visible even though collapsed.
    expect(paths).toContain("/work/swarm");
    expect(paths).toContain("/work/swarm/docs");
    expect(paths).toContain("/work/swarm/docs/nested");
    expect(paths).toContain("/work/swarm/docs/nested/b.md");
    expect(paths).not.toContain("/work/swarm/readme.md");
    expect(paths).not.toContain("/work/swarm/src");
    expect(rows.find((r) => r.entry.path === "/work/swarm/docs/nested/b.md")?.matched).toBe(true);
    expect(rows.find((r) => r.entry.path === "/work/swarm/docs")?.matched).toBe(false);
    expect(rows.find((r) => r.entry.path === "/work/swarm/docs")?.expanded).toBe(true);

    // Filter override works without mutating state.
    expect(flattenVisibleTree(state, "readme").map((r) => r.entry.path)).toContain("/work/swarm/readme.md");
    expect(state.filter).toBe("b.md");
  });

  it("activeRootPath resolves the active root and syncRootsFromListing preserves identity when unchanged", () => {
    let state = makeTree();
    state = setActivePath(state, "/work/swarm/docs");
    expect(activeRootPath(state)).toBe("/work/swarm");
    state = setActivePath(state, "/work/swarm/sub/x.ts");
    expect(activeRootPath(state)).toBe("/work/swarm/sub");
    state = setActivePath(state, "/outside");
    expect(activeRootPath(state)).toBe("/");
    const same = syncRootsFromListing(state, [...ROOTS]);
    expect(same).toBe(state);
    const changed = syncRootsFromListing(state, [{ name: "New", path: "/new" }]);
    expect(changed).not.toBe(state);
    expect(changed.roots).toEqual([{ name: "New", path: "/new" }]);
    expect(syncRootsFromListing(state, [])).toBe(state);
  });
});

describe("fileTree auto-reload tick policy (planAutoTick)", () => {
  it("stat-only polling: unchanged/error ticks with a selected file never refresh dirs", () => {
    for (const status of ["unchanged", "error", "none"] as const) {
      for (let tick = 1; tick <= 16; tick += 1) {
        expect(planAutoTick({ status, hasSelection: true, tick }).refreshDirs).toBe(false);
      }
    }
  });

  it("changed/removed ticks with a selected file refresh dirs immediately", () => {
    for (let tick = 1; tick <= 5; tick += 1) {
      expect(planAutoTick({ status: "changed", hasSelection: true, tick }).refreshDirs).toBe(true);
      expect(planAutoTick({ status: "removed", hasSelection: true, tick }).refreshDirs).toBe(true);
    }
  });

  it("pure tree browsing (no selection) refreshes on a throttled sweep (default every 8 ticks)", () => {
    for (let tick = 1; tick <= 24; tick += 1) {
      expect(planAutoTick({ status: "unchanged", hasSelection: false, tick }).refreshDirs).toBe(
        tick % 8 === 0,
      );
    }
    expect(planAutoTick({ status: "unchanged", hasSelection: false, tick: 3, sweepEvery: 3 }).refreshDirs).toBe(true);
    expect(planAutoTick({ status: "unchanged", hasSelection: false, tick: 4, sweepEvery: 3 }).refreshDirs).toBe(false);
    expect(planAutoTick({ status: "unchanged", hasSelection: false, tick: 8, sweepEvery: 0 }).refreshDirs).toBe(false);
  });

  it("changed/removed still refresh without a selection; error/unchanged follow the sweep", () => {
    expect(planAutoTick({ status: "changed", hasSelection: false, tick: 1 }).refreshDirs).toBe(true);
    expect(planAutoTick({ status: "removed", hasSelection: false, tick: 2 }).refreshDirs).toBe(true);
    expect(planAutoTick({ status: "error", hasSelection: false, tick: 7 }).refreshDirs).toBe(false);
    expect(planAutoTick({ status: "error", hasSelection: false, tick: 8 }).refreshDirs).toBe(true);
  });
});
