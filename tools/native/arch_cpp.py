"""Uncle Bob architecture + CRAP gate for C/C++ (pure stdlib, no compiler needed).

Three checks, all fed from one pass over the configured ``cpp_roots``:

1. **Include graph** — every ``#include "..."`` across ``cpp_roots`` is resolved
   both relative to the including file and relative to each root, so
   ``#include "core/port.h"`` and ``#include "../core/port.h"`` land on the same
   node. ``<system>`` includes are never graph nodes: the standard library is
   not part of the architecture under test.
2. **ADP + Dependency Rule** — the graph is handed to the existing Python
   primitives in :mod:`tools.arch.validate` (``tarjan_scc`` / ``find_cycles``
   for cycles, ``check_dependency_rule`` for layer ranks). Nothing here
   re-implements SCC or rank logic; C++ gets the exact same algorithms as Python.
3. **CRAP** — ``CC^2 * (1 - coverage)^3 + CC`` per C++ function, reusing
   :func:`tools.metrics.crap.crap_score`, :func:`~tools.metrics.crap.parse_lcov`
   and :func:`~tools.metrics.crap.coverage_for_span`. Cyclomatic complexity comes
   from ``lizard --csv`` **when that binary is installed** (an optional
   accelerator, invoked only as a subprocess — never imported) and otherwise
   from the pure-Python brace/control-flow scanner below, which is the required
   path.

Node ids are the file path relative to its ``cpp_root`` in dotted form
(``src/core/port.h`` -> ``core.port``), which is exactly what
``check_dependency_rule``'s longest-dotted-prefix ranking expects, so a
``policy.json`` with ``"levels": [["core"], ["shell"]]`` works for C++ unchanged.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

if __package__:
    from ..arch.metrics import layer_of_path
    from ..arch.validate import (
        check_dependency_rule,
        check_unranked,
        find_cycles,
        format_cycle,
    )
    from ..metrics import crap as crap_metrics
    from . import NATIVE_EXTENSIONS, NativeError
else:  # invoked as a plain script by a shell-out
    PACK_FALLBACK = Path(__file__).resolve().parents[2]
    if str(PACK_FALLBACK) not in sys.path:
        sys.path.insert(0, str(PACK_FALLBACK))
    from tools.arch.metrics import layer_of_path  # type: ignore[no-redef]
    from tools.arch.validate import (  # type: ignore[no-redef]
        check_dependency_rule,
        check_unranked,
        find_cycles,
        format_cycle,
    )
    from tools.metrics import crap as crap_metrics  # type: ignore[no-redef]
    from tools.native import NATIVE_EXTENSIONS, NativeError  # type: ignore[no-redef]

SKIP_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        "build",
        "out",
        "dist",
        "target",
        ".cache",
        ".ccache",
    }
)
HEADER_SUFFIXES = frozenset({".h", ".hh", ".hpp", ".hxx", ".cuh", ".inl", ".ipp"})
SOURCE_SUFFIXES = frozenset({".c", ".cc", ".cpp", ".cxx", ".cu"})

DEFAULT_THRESHOLD = crap_metrics.DEFAULT_THRESHOLD

_INCLUDE_RE = re.compile(
    r'^[ \t]*#[ \t]*include[ \t]*(?:"([^"\n]*)"|<([^>\n]*)>)', re.MULTILINE
)
_IDENT_BEFORE_PAREN = re.compile(r"([A-Za-z_~][A-Za-z0-9_:~]*)\s*$")
_CONTROL_KEYWORDS = frozenset(
    {"if", "for", "while", "switch", "catch", "case", "return", "sizeof", "decltype"}
)
_DECISION_RE = re.compile(r"\b(if|for|while|switch|catch|case)\b")


# --------------------------------------------------------------------------- #
# Lexing: mask comments (and optionally literals) without moving any offset.
# --------------------------------------------------------------------------- #


def mask_cpp_source(text: str, *, keep_literals: bool = False) -> str:
    """Blank ``//`` and ``/* */`` comments, preserving offsets and newlines.

    ``keep_literals=True`` copies string/char literal bodies verbatim, which is
    what the ``#include`` parser needs (the header name lives inside quotes).
    ``keep_literals=False`` blanks literal bodies too, so a ``"if (x)"`` string
    can never inflate a cyclomatic-complexity count.

    One shared lexer, two modes: the include parser and the complexity scanner
    can never disagree about where a comment ends.

    Limitation, stated rather than hidden: a C++ raw string (``R"d(...)d"``) is
    treated as an ordinary literal, so a hypothetical raw string containing a
    line that begins with ``#include`` would parse as an include. Raw strings in
    a header's top level are vanishingly rare and the failure is a loud warning,
    not a silent pass.
    """
    out: list[str] = []
    index = 0
    size = len(text)
    while index < size:
        char = text[index]
        following = text[index + 1] if index + 1 < size else ""
        if char == "/" and following == "/":
            while index < size and text[index] != "\n":
                out.append(" ")
                index += 1
            continue
        if char == "/" and following == "*":
            out.append("  ")
            index += 2
            while index < size:
                if text[index] == "*" and index + 1 < size and text[index + 1] == "/":
                    out.append("  ")
                    index += 2
                    break
                out.append("\n" if text[index] == "\n" else " ")
                index += 1
            continue
        if char in {'"', "'"}:
            quote = char
            out.append(quote)
            index += 1
            while index < size:
                current = text[index]
                if current == "\\" and index + 1 < size:
                    out.append(text[index : index + 2] if keep_literals else "  ")
                    index += 2
                    continue
                if current == quote:
                    out.append(quote)
                    index += 1
                    break
                if keep_literals:
                    out.append(current)
                else:
                    out.append("\n" if current == "\n" else " ")
                index += 1
            continue
        out.append(char)
        index += 1
    return "".join(out)


def mask_preprocessor_lines(text: str) -> str:
    """Blank whole preprocessor directives (including ``\\`` continuations)."""
    lines = text.split("\n")
    masked: list[str] = []
    continuing = False
    for line in lines:
        active = continuing or line.lstrip().startswith("#")
        continuing = active and line.rstrip().endswith("\\")
        masked.append(" " * len(line) if active else line)
    return "\n".join(masked)


# --------------------------------------------------------------------------- #
# Include graph
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class CppFile:
    """One C/C++ *module* reachable from a configured root.

    A module is the header plus the translation unit that implements it
    (``core/port.h`` + ``core/port.cpp``): architecturally they are one node, so
    an include of the header and a use of the implementation are the same
    dependency. ``paths`` holds every real file of the module (header first) so
    function/CRAP scanning never loses the ``.cpp``.
    """

    id: str
    paths: tuple[Path, ...]
    rel: str
    root: Path

    @property
    def path(self) -> Path:
        """The interface file: the header when there is one, else the source."""
        return self.paths[0]

    @property
    def is_header(self) -> bool:
        return self.path.suffix.lower() in HEADER_SUFFIXES


@dataclass
class IncludeGraph:
    """Resolved ``#include`` graph plus everything that failed to resolve."""

    roots: list[Path] = field(default_factory=list)
    files: dict[str, CppFile] = field(default_factory=dict)
    edges: list[tuple[str, str, str]] = field(default_factory=list)
    unresolved: list[dict[str, object]] = field(default_factory=list)

    @property
    def nodes(self) -> list[str]:
        return sorted(self.files)

    def to_pairs(self) -> list[tuple[str, str]]:
        return [(src, dst) for src, dst, _kind in self.edges]


def _iter_cpp_files(root: Path) -> list[Path]:
    if root.is_file():
        return [root] if root.suffix.lower() in NATIVE_EXTENSIONS else []
    if not root.is_dir():
        return []
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(name for name in dirnames if name not in SKIP_DIRS)
        for name in sorted(filenames):
            if Path(name).suffix.lower() in NATIVE_EXTENSIONS:
                found.append((Path(dirpath) / name).resolve())
    return found


def _node_id(root: Path, path: Path) -> str:
    """Dotted id of *path* relative to *root* (root name dropped when generic)."""
    try:
        rel = path.relative_to(root)
    except ValueError:  # pragma: no cover - guarded by callers
        rel = Path(path.name)
    parts = list(rel.with_suffix("").parts)
    prefix = [] if root.name in {"src", "include", "inc"} else [root.name]
    return ".".join([*prefix, *parts]) if [*prefix, *parts] else path.stem


def scan_include_graph(roots: list[Path]) -> IncludeGraph:
    """Walk *roots* and resolve every quoted ``#include`` into one graph."""
    resolved_roots = [root.resolve() for root in roots]
    graph = IncludeGraph(roots=resolved_roots)
    by_path: dict[Path, str] = {}
    member_paths: dict[str, list[Path]] = {}

    for root in resolved_roots:
        for path in _iter_cpp_files(root):
            node_id = _node_id(root, path)
            existing = graph.files.get(node_id)
            if existing is not None and existing.root != root:
                # Two roots mapping to one id would silently merge two different
                # modules into one node; say so instead.
                graph.unresolved.append(
                    {
                        "file": node_id,
                        "line": 0,
                        "target": str(path),
                        "reason": "duplicate node id (already bound to "
                        f"{existing.path})",
                    }
                )
                continue
            members = member_paths.setdefault(node_id, [])
            members.append(path)
            members.sort(key=lambda item: (0 if item.suffix.lower() in HEADER_SUFFIXES else 1, str(item)))
            graph.files[node_id] = CppFile(
                id=node_id,
                paths=tuple(members),
                rel=str(members[0].relative_to(root)),
                root=root,
            )
            for member in members:
                by_path[member] = node_id

    edge_set: set[tuple[str, str]] = set()
    for node in sorted(graph.files):
        entry = graph.files[node]
        for member in entry.paths:
            text = member.read_text(encoding="utf-8", errors="replace")
            masked = mask_cpp_source(text, keep_literals=True)
            for match in _INCLUDE_RE.finditer(masked):
                target = match.group(1)
                if target is None:
                    # <system> include: the standard library is not architecture.
                    continue
                target = target.strip()
                if not target:
                    continue
                destination = _resolve_include(member, target, resolved_roots, by_path)
                if destination is None:
                    graph.unresolved.append(
                        {
                            "file": node,
                            "line": masked.count("\n", 0, match.start()) + 1,
                            "target": target,
                            "path": str(member),
                        }
                    )
                    continue
                if destination != node:
                    edge_set.add((node, destination))

    graph.edges = [(src, dst, "include") for src, dst in sorted(edge_set)]
    return graph


def _resolve_include(
    path: Path,
    target: str,
    roots: list[Path],
    by_path: dict[Path, str],
) -> str | None:
    """Resolve a quoted include relative to the file, then relative to each root."""
    candidates = [path.parent / target]
    candidates.extend(root / target for root in roots)
    for candidate in candidates:
        key = candidate.resolve()
        if key in by_path:
            return by_path[key]
    return None


# --------------------------------------------------------------------------- #
# Architecture checks (reusing tools/arch/validate.py primitives)
# --------------------------------------------------------------------------- #


def find_include_cycles(graph: IncludeGraph) -> list[list[str]]:
    """Return one minimal cycle path per cyclic SCC (Tarjan ADP, reused)."""
    return find_cycles(graph.edges, nodes=graph.files, include_dependency=True)


def layer_levels(
    graph: IncludeGraph,
    layer_rules: dict | None,
) -> list[list[str]]:
    """Turn ``layer_rules`` into rank groups the shared ranker understands.

    ``check_dependency_rule`` ranks a node by the longest dotted prefix present
    in its level table, so handing it *file ids* grouped by layer gives exact,
    rule-driven Core/Shell ranks for C++ with zero new ranking code.
    """
    if not layer_rules:
        return []
    groups: dict[str, list[str]] = {"core": [], "shell": []}
    for node in graph.nodes:
        layer = layer_of_path(graph.files[node].rel, layer_rules, fallback="")
        if layer in groups:
            groups[layer].append(node)
    return [groups["core"], groups["shell"]]


def dependency_rule_violations(
    graph: IncludeGraph,
    levels: list[list[str]],
) -> list[tuple[str, str, str]]:
    """Core-must-not-depend-on-shell, across every include edge (reused)."""
    if not levels:
        return []
    return check_dependency_rule(graph.edges, levels)


def unranked_nodes(graph: IncludeGraph, levels: list[list[str]]) -> list[str]:
    """Files with no layer rank at all (reported, never silently treated as core)."""
    if not levels:
        return []
    return check_unranked(graph.nodes, levels)


# --------------------------------------------------------------------------- #
# Cyclomatic complexity
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class FunctionSpan:
    """One C/C++ function body ready for coverage + CRAP scoring."""

    name: str
    file_id: str
    path: Path
    line: int
    end_line: int
    cc: int


@dataclass(frozen=True)
class CrapRow:
    """One scored CRAP row for a C++ function."""

    name: str
    file: str
    line: int
    end_line: int
    cc: int
    coverage: float | None
    crap: float | None


def _complexity_of_body(body: str) -> int:
    """McCabe CC = 1 + decision points (branches and short-circuit operators)."""
    decisions = len(_DECISION_RE.findall(body))
    decisions += body.count("&&") + body.count("||") + body.count("?")
    return 1 + decisions


def _matching_open_paren(text: str, close_index: int) -> int | None:
    depth = 0
    for index in range(close_index, -1, -1):
        if text[index] == ")":
            depth += 1
        elif text[index] == "(":
            depth -= 1
            if depth == 0:
                return index
    return None


def _matching_close_brace(text: str, open_index: int) -> int | None:
    depth = 0
    for index in range(open_index, len(text)):
        if text[index] == "{":
            depth += 1
        elif text[index] == "}":
            depth -= 1
            if depth == 0:
                return index
    return None


_TRAILER_RE = re.compile(r"[\w\s:<>*&,\[\]()\-]*$")


def _function_name_before(text: str, brace_index: int) -> str | None:
    """Name of the function whose body opens at *brace_index*, or ``None``.

    The trailer between the parameter list and ``{`` may only hold qualifiers
    and a trailing return type (``const``, ``noexcept``, ``override``,
    ``-> T``), so an initialiser list or a ``struct``/``namespace`` header is
    correctly rejected.
    """
    window_start = max(0, brace_index - 400)
    head = text[window_start:brace_index]
    close = head.rfind(")")
    if close < 0:
        return None
    if not _TRAILER_RE.fullmatch(head[close + 1 :]):
        return None
    absolute_close = window_start + close
    open_index = _matching_open_paren(text, absolute_close)
    if open_index is None:
        return None
    match = _IDENT_BEFORE_PAREN.search(text[window_start:open_index])
    if not match:
        return None
    name = match.group(1)
    if name in _CONTROL_KEYWORDS:
        return None
    return name


def scan_function_spans(path: Path, file_id: str) -> list[FunctionSpan]:
    """Pure-Python brace/control-flow scanner: locate functions and score CC.

    Comments, literals and preprocessor directives are masked first so a
    directive body cannot unbalance the brace matching. A candidate function is
    a ``{`` whose preceding parameter list ends in ``)``; its matching ``}``
    bounds the body, and the CC is counted over exactly that span. Nested
    blocks (``if``, loops, lambdas) belong to the enclosing function and are not
    counted twice.
    """
    text = path.read_text(encoding="utf-8", errors="replace")
    masked = mask_preprocessor_lines(mask_cpp_source(text))
    spans: list[FunctionSpan] = []
    index = 0
    size = len(masked)
    while index < size:
        if masked[index] != "{":
            index += 1
            continue
        name = _function_name_before(masked, index)
        if name is None:
            index += 1
            continue
        close = _matching_close_brace(masked, index)
        if close is None:
            break
        body = masked[index : close + 1]
        start_line = masked.count("\n", 0, index) + 1
        end_line = masked.count("\n", 0, close) + 1
        spans.append(
            FunctionSpan(
                name=name,
                file_id=file_id,
                path=path,
                line=start_line,
                end_line=end_line,
                cc=_complexity_of_body(body),
            )
        )
        index = close + 1
    return spans


def lizard_available() -> bool:
    """True when the optional ``lizard`` accelerator is on PATH."""
    return shutil.which("lizard") is not None


def scan_function_spans_lizard(
    paths: list[Path], file_ids: dict[Path, str]
) -> list[FunctionSpan] | None:
    """Run ``lizard --csv`` as a subprocess; ``None`` means "fall back".

    ``lizard`` is never imported: it is a subprocess-only accelerator, so the
    portable path stays dependency-free. Any parse hiccup returns ``None`` and
    the caller re-runs the pure-Python scanner.
    """
    executable = shutil.which("lizard")
    if executable is None or not paths:
        return None
    try:
        process = subprocess.run(
            [executable, "--csv", *[str(path) for path in paths]],
            capture_output=True,
            text=True,
            check=False,
            timeout=300,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if process.returncode != 0:
        return None
    spans: list[FunctionSpan] = []
    reader = csv.reader(process.stdout.splitlines())
    for row in reader:
        if len(row) < 10:
            return None
        try:
            cc = int(row[1])
            start_line = int(row[8])
            end_line = int(row[9])
            file_path = Path(row[6]).resolve()
        except (ValueError, IndexError):
            return None
        file_id = file_ids.get(file_path)
        if file_id is None:
            continue
        spans.append(
            FunctionSpan(
                name=row[7] or "(anonymous)",
                file_id=file_id,
                path=file_path,
                line=start_line,
                end_line=end_line,
                cc=max(1, cc),
            )
        )
    return spans or None


def scan_complexity(
    files: dict[str, list[Path]],
    *,
    use_lizard: bool = True,
) -> tuple[list[FunctionSpan], str]:
    """Return ``(spans, engine)`` where engine is ``"lizard"`` or ``"stdlib"``."""
    by_path: dict[Path, str] = {}
    flat: list[Path] = []
    for file_id in sorted(files):
        for path in files[file_id]:
            by_path[path.resolve()] = file_id
            flat.append(path)
    if use_lizard:
        accelerated = scan_function_spans_lizard(flat, by_path)
        if accelerated is not None:
            return accelerated, "lizard"
    spans: list[FunctionSpan] = []
    for path in flat:
        file_id = by_path[path.resolve()]
        try:
            spans.extend(scan_function_spans(path, file_id))
        except OSError:
            continue
    return spans, "stdlib"


# --------------------------------------------------------------------------- #
# CRAP
# --------------------------------------------------------------------------- #


def _path_candidates(path: Path) -> list[str]:
    """Aliases an LCOV ``SF:`` record may use for *path*."""
    normalized = crap_metrics.normalize_path(str(path))
    absolute = crap_metrics.normalize_path(str(path.resolve()))
    stripped = re.sub(r"^src/", "", normalized)
    absolute_stripped = re.sub(r"/src/", "/", absolute)
    found: list[str] = []
    for value in (normalized, absolute, stripped, absolute_stripped):
        if value and value not in found:
            found.append(value)
    return found


def _source_parts(files: dict[str, list[Path]]) -> list[tuple[str, ...]]:
    parts: list[tuple[str, ...]] = []
    for paths in files.values():
        for path in paths:
            for candidate in _path_candidates(path):
                segments = tuple(part for part in candidate.split("/") if part)
                if segments and segments not in parts:
                    parts.append(segments)
    return parts


def _lookup_coverage(
    lcov: dict[str, crap_metrics.LcovFile],
    path: Path,
    source_parts: list[tuple[str, ...]],
) -> crap_metrics.LcovFile | None:
    if not lcov:
        return None
    key = crap_metrics.select_lcov_key(
        list(lcov), str(path.resolve()), source_parts
    )
    return lcov[key] if key is not None else None


def score_crap(
    spans: list[FunctionSpan],
    *,
    lcov: dict[str, crap_metrics.LcovFile] | None,
    files: dict[str, list[Path]],
    threshold: float = DEFAULT_THRESHOLD,
) -> list[CrapRow]:
    """Score every span and sort worst CRAP first (``None`` last)."""
    source_parts = _source_parts(files) if lcov else []
    rows: list[CrapRow] = []
    for span in spans:
        coverage: float | None = None
        if lcov:
            record = _lookup_coverage(lcov, span.path, source_parts)
            coverage = round(
                crap_metrics.coverage_for_span(record, span.line, span.end_line), 4
            )
        score = crap_metrics.crap_score(span.cc, coverage)
        rows.append(
            CrapRow(
                name=span.name,
                file=span.file_id,
                line=span.line,
                end_line=span.end_line,
                cc=span.cc,
                coverage=coverage,
                crap=None if score is None else round(score, 4),
            )
        )
    rows.sort(
        key=lambda row: (
            1 if row.crap is None else 0,
            -(row.crap if row.crap is not None else 0.0),
            -row.cc,
            row.file,
            row.name,
            row.line,
        )
    )
    return rows


def crap_breaches(rows: list[CrapRow], threshold: float) -> list[CrapRow]:
    """Rows strictly above *threshold* (``None`` coverage cannot breach)."""
    return [
        row for row in rows if row.crap is not None and row.crap > threshold
    ]


# --------------------------------------------------------------------------- #
# One structured report
# --------------------------------------------------------------------------- #


def check_project(
    roots: list[Path],
    *,
    levels: list[list[str]] | None = None,
    layer_rules: dict | None = None,
    lcov: dict[str, crap_metrics.LcovFile] | None = None,
    threshold: float = DEFAULT_THRESHOLD,
    use_lizard: bool = True,
    ignore_type_only: bool = True,
    strict_unranked: bool = False,
) -> dict:
    """Run the include graph, ADP, Dependency Rule and CRAP over *roots*.

    ``ignore_type_only`` exists for interface parity with the Python gate; C++
    has no ``if TYPE_CHECKING:`` equivalent, so it is accepted and unused.

    ``strict_unranked`` mirrors the Python gate: a file whose path matches no
    ``core_paths``/``shell_paths`` rule (and no explicit ``levels`` rank) is
    *reported* always, but only *fails* the gate when a project opts in. A
    composition root that legitimately sits outside both layers is a warning, not
    a build break.
    """
    del ignore_type_only  # C++ has no type-only include; kept for parity only.
    graph = scan_include_graph(roots)
    effective_levels = list(levels or [])
    if layer_rules:
        derived = layer_levels(graph, layer_rules)
        if any(derived):
            effective_levels = derived

    cycles = find_include_cycles(graph)
    violations = dependency_rule_violations(graph, effective_levels)
    unranked = unranked_nodes(graph, effective_levels)
    files = {node_id: list(entry.paths) for node_id, entry in graph.files.items()}
    spans, engine = scan_complexity(files, use_lizard=use_lizard)
    rows = score_crap(spans, lcov=lcov, files=files, threshold=threshold)
    breaches = crap_breaches(rows, threshold)

    problems: list[str] = []
    warnings: list[str] = [
        f"unresolved include in {entry['file']}:{entry['line']}: {entry['target']}"
        for entry in graph.unresolved
    ]
    for node in unranked:
        entry = f"unranked file: {node}"
        if strict_unranked:
            problems.append(entry)
        else:
            warnings.append(entry)
    for cycle in cycles:
        problems.append(f"include cycle: {format_cycle(cycle)}")
    for src, dst, kind in violations:
        problems.append(f"dependency rule: {src} -> {dst} ({kind})")
    for row in breaches:
        problems.append(
            f"crap threshold exceeded: {row.file}:{row.name} "
            f"({row.crap:.1f} > {threshold:.1f})"
        )
    scored = [row.crap for row in rows if row.crap is not None]
    return {
        "ok": not problems,
        "roots": [str(root) for root in graph.roots],
        "files": {
            node_id: [str(path) for path in entry.paths]
            for node_id, entry in graph.files.items()
        },
        "summary": {
            "file_count": len(graph.files),
            "edge_count": len(graph.edges),
            "cycle_count": len(cycles),
            "dependency_rule_violations": len(violations),
            "unranked_count": len(unranked),
            "unresolved_includes": len(graph.unresolved),
            "function_count": len(rows),
            "worst_crap": max(scored) if scored else None,
            "crap_breaches": len(breaches),
            "engine": engine,
            "threshold": threshold,
        },
        "cycles": [" -> ".join(cycle) for cycle in cycles],
        "dependency_rule_violations": [
            {"from": src, "to": dst, "kind": kind} for src, dst, kind in violations
        ],
        "unranked": unranked,
        "unresolved_includes": graph.unresolved,
        "crap": [
            {
                "name": row.name,
                "file": row.file,
                "line": row.line,
                "end_line": row.end_line,
                "cc": row.cc,
                "coverage": row.coverage,
                "crap": row.crap,
            }
            for row in rows
        ],
        "problems": problems,
        "warnings": warnings,
        "levels": effective_levels,
    }


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


HELP = """\
Usage: native arch [options] [path ...]

Uncle Bob C/C++ gate: #include ADP cycles, the Core/Shell Dependency Rule, and
CRAP <= 10.0 per function. Pure stdlib; `lizard` is used only if installed.

Options:
  -h, --help                 Print this help and exit.
  --cpp-root <dir>           Root to scan (repeatable). Default: the project's
                             configured cpp_roots, else the pack project root.
  --policy <file>            policy.json with levels / layer_rules.
  --lcov <file>              LCOV report (gcov/llvm-cov) for CRAP coverage.
  --threshold <number>       CRAP threshold. Default: 10.
  --no-lizard                Force the pure-Python complexity scanner.
  --json                     Emit a JSON report.
  --strict                   Treat warnings as failures.
  --strict-unranked          Fail when a file matches no layer rule (implied by
                             --strict).

Exit codes: 0 clean, 1 architecture violation (cycle, Dependency Rule,
unranked file, or unresolved include under --strict), 2 CRAP threshold exceeded.
"""


def _shared_packconfig(pack: Path):
    """Load ``tools/shared/packconfig`` by path, or ``None`` when absent.

    Imported through ``importlib`` rather than ``import`` so this module's
    top-level import graph stays exactly "stdlib + this pack's own packages":
    the config reader is an optional collaborator, not a hard dependency, and a
    native check must still run in a tree without ``tools/shared``.
    """
    module_path = pack / "tools" / "shared" / "packconfig.py"
    if not module_path.is_file():
        return None
    module_name = "swarmforge_shared_packconfig"
    if module_name in sys.modules:
        return sys.modules[module_name]
    import importlib.util

    spec = importlib.util.spec_from_file_location(module_name, module_path)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except (OSError, ImportError):
        return None
    sys.modules[module_name] = module
    return module


def _pack_config_defaults(pack: Path) -> tuple[list[Path], Path | None]:
    """Resolve ``cpp_roots`` and ``policy_file`` from the pack config, best effort."""
    packconfig = _shared_packconfig(pack)
    if packconfig is None:
        return [], None
    try:
        config = packconfig.load(pack)
        name, _source = packconfig.select(config)
        entry = (config.get("projects") or {}).get(name) or {}
        project = (pack / str(entry["project_root"])).resolve()
    except (RuntimeError, KeyError, OSError, TypeError, ValueError):
        return [], None
    workdir = os.environ.get("SWARM_WORKDIR", "").strip()
    if workdir and Path(workdir).is_dir():
        project = Path(workdir).expanduser().resolve()
    roots = [project / str(rel) for rel in entry.get("cpp_roots") or ()]
    policy_raw = entry.get("policy_file")
    policy = (project / str(policy_raw)).resolve() if policy_raw else None
    return [root.resolve() for root in roots if root.exists()], policy


def _load_policy(path: Path | None) -> dict:
    if path is None or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise NativeError(f"cannot read policy {path}: {error}") from error
    return data if isinstance(data, dict) else {}


def _load_lcov(path: Path | None) -> dict[str, crap_metrics.LcovFile] | None:
    if path is None:
        return None
    if not path.is_file():
        raise NativeError(f"LCOV report not found: {path}")
    return crap_metrics.parse_lcov(
        path.read_text(encoding="utf-8", errors="replace")
    )


def _emit(report: dict, *, as_json: bool, strict: bool) -> int:
    errors = list(report["problems"])
    warnings = list(report["warnings"])
    failed = bool(errors) or (strict and bool(warnings))
    if as_json:
        print(
            json.dumps(
                {**report, "ok": not failed, "strict": strict},
                indent=2,
            )
        )
    else:
        summary = report["summary"]
        status = "FAIL" if failed else "OK"
        print(
            f"C++ arch [{status}]: {summary['file_count']} files, "
            f"{summary['edge_count']} include edges, "
            f"{summary['cycle_count']} cycles, "
            f"{summary['dependency_rule_violations']} dependency-rule violations, "
            f"{summary['function_count']} functions scored "
            f"(CC engine: {summary['engine']})"
        )
        for problem in errors:
            print("  violation:", problem)
        for warning in warnings:
            print("  violation:" if strict else "  warning:", warning)
        for row in report["crap"][:10]:
            scope = "N/A" if row["coverage"] is None else f"{row['coverage']:5.1f}%"
            score = "N/A" if row["crap"] is None else f"{row['crap']:8.1f}"
            print(
                f"  {row['file']}:{row['line']} {row['name']:<28} "
                f"CC={row['cc']:3d} cov={scope} CRAP={score}"
            )
    if errors:
        return 2 if report["summary"]["crap_breaches"] else 1
    if strict and warnings:
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    """Entry point for ``sf native arch`` / ``python3 -m tools.native.arch_cpp``."""
    args = list(sys.argv[1:] if argv is None else argv)
    if any(arg in {"-h", "--help"} for arg in args):
        print(HELP, end="")
        return 0

    parser = argparse.ArgumentParser(
        prog="native arch",
        add_help=False,
        description="Uncle Bob C/C++ gate: include ADP, Dependency Rule, CRAP.",
    )
    parser.add_argument("paths", nargs="*")
    parser.add_argument("--cpp-root", dest="cpp_roots", action="append", default=[])
    parser.add_argument("--policy", default="")
    parser.add_argument("--lcov", default="")
    parser.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    parser.add_argument("--no-lizard", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--strict-unranked", action="store_true")
    try:
        options = parser.parse_args(args)
    except SystemExit:
        print(HELP, file=sys.stderr, end="")
        return 1

    pack = Path(__file__).resolve().parents[2]
    config_roots, config_policy = _pack_config_defaults(pack)
    roots = [Path(raw).expanduser().resolve() for raw in options.cpp_roots]
    roots.extend(Path(raw).expanduser().resolve() for raw in options.paths)
    if not roots:
        roots = config_roots
    if not roots:
        print(
            "native arch: no C/C++ roots: pass --cpp-root <dir> / <path>, "
            "or configure cpp_roots for the selected project",
            file=sys.stderr,
        )
        return 1

    for root in roots:
        if not root.exists():
            print(f"native arch: root not found: {root}", file=sys.stderr)
            return 1

    policy_path = Path(options.policy).expanduser().resolve() if options.policy else (
        config_policy
    )
    try:
        policy = _load_policy(policy_path)
        lcov = _load_lcov(
            Path(options.lcov).expanduser().resolve() if options.lcov else None
        )
    except NativeError as error:
        print(f"native arch: {error}", file=sys.stderr)
        return 1

    layer_rules = policy.get("layer_rules") if isinstance(policy, dict) else None
    levels = policy.get("levels") if isinstance(policy, dict) else None
    report = check_project(
        roots,
        levels=list(levels or []),
        layer_rules=layer_rules if isinstance(layer_rules, dict) else None,
        lcov=lcov,
        threshold=options.threshold,
        use_lizard=not options.no_lizard,
        strict_unranked=options.strict_unranked or options.strict,
    )
    return _emit(report, as_json=options.json, strict=options.strict)


__all__ = [
    "CppFile",
    "CrapRow",
    "FunctionSpan",
    "IncludeGraph",
    "check_project",
    "crap_breaches",
    "dependency_rule_violations",
    "find_include_cycles",
    "layer_levels",
    "lizard_available",
    "main",
    "mask_cpp_source",
    "mask_preprocessor_lines",
    "scan_complexity",
    "scan_function_spans",
    "scan_include_graph",
    "score_crap",
    "unranked_nodes",
]


if __name__ == "__main__":
    raise SystemExit(main())
