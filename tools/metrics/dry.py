"""Pure-Python AST structural duplication (DRY) detector.

Uses Python 3.11+ stdlib ``ast`` only (zero tree-sitter dependencies).
"""

from __future__ import annotations

import ast
import sys
from dataclasses import dataclass, field
from pathlib import Path

from . import (
    GitError,
    changed_python_files,
    is_abstract_or_stub,
    is_protocol_class,
    iter_python_files,
    relative_to_sources,
    resolve_user_path,
    strip_docstring,
)
from .baseline import (
    dry_baseline_payload,
    edn_float,
    edn_string,
    evaluate_dry_baseline,
    load_baseline,
    write_baseline,
)

DEFAULT_THRESHOLD = 0.82
DEFAULT_MIN_LINES = 4
DEFAULT_MIN_NODES = 20

HELP = """\
Usage: dry [options] [path-or-filter ...]

Find candidate duplicate Python functions and methods using normalized AST
fingerprints and Jaccard similarity. Prints a report and writes .metrics/dry.edn.

Options:
  -h, --help                    Print this help and exit.
  --root <path>                 Project/artifacts root. .metrics/dry.edn is
                                written here. Default: current directory.
  -s, --source-root <path>      Walk this Python source tree instead of --root.
                                May be repeated.
  --changed                     Compare git-changed files (via --source-root)
                                against all scanned functions.
  --threshold N                 Minimum similarity score, default 0.82.
  --min-lines N                 Minimum source lines in a function, default 4.
  --min-nodes N                 Minimum normalized AST nodes, default 20.
  --format F                    text or edn, default text.
  --edn                         Same as --format edn.
  --text                        Same as --format text.
  --baseline <path>             Ratchet against a JSON/EDN baseline file.
  --write-baseline <path>       Record current duplicate pairs to <path>.

Arguments:
  path              File or directory to compare. Explicit test paths are kept.
  filter            Only compare source files whose path contains this text.

Exit codes:
  0  report written; no new/unbaselined pair meets the threshold
  1  usage error
  2  at least one non-baselined pair meets --threshold, or unknown format
"""


class K:
    """A keyword atom in the normalized AST tree."""

    __slots__ = ("name",)

    def __init__(self, name: str) -> None:
        self.name = name

    def __repr__(self) -> str:
        return ":" + self.name


def _pr_atom(node: K | str) -> str:
    if isinstance(node, K):
        return ":" + node.name
    if isinstance(node, str):
        escaped = node.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    raise TypeError(f"cannot print {node!r}")


def _printed(node: list) -> dict[int, str]:
    done: dict[int, str] = {}
    stack: list[tuple[list, bool]] = [(node, False)]
    while stack:
        current, expanded = stack.pop()
        key = id(current)
        if expanded:
            pieces = [
                done[id(child)] if isinstance(child, list) else _pr_atom(child)
                for child in current
            ]
            done[key] = "[" + " ".join(pieces) + "]"
            continue
        if key in done:
            continue
        stack.append((current, True))
        for child in reversed(current):
            if isinstance(child, list):
                stack.append((child, False))
    return done


def node_count(node: list | K | str) -> int:
    """Count all nodes and atoms in a normalized tree."""
    if not isinstance(node, list):
        return 1
    total = 0
    stack: list = [node]
    while stack:
        current = stack.pop()
        total += 1
        if isinstance(current, list):
            stack.extend(current)
    return total


def fingerprints(node: list | K | str) -> frozenset[str]:
    """Return the set of printed strings for every subtree and atom in *node*."""
    if not isinstance(node, list):
        return frozenset({_pr_atom(node)})
    atoms: set[str] = set()
    pending: list = [node]
    while pending:
        current = pending.pop()
        if isinstance(current, list):
            pending.extend(current)
        else:
            atoms.add(_pr_atom(current))
    return frozenset(set(_printed(node).values()) | atoms)


def jaccard(left: frozenset[str], right: frozenset[str]) -> float:
    """Compute Jaccard similarity ``|A & B| / |A | B|``."""
    union = left | right
    if not union:
        return 0.0
    return len(left & right) / len(union)


def _norm_children_of(node: ast.AST, mode: str) -> list[tuple[ast.AST, str]]:
    if isinstance(node, ast.Name):
        return []
    if isinstance(node, ast.Constant):
        return []
    if isinstance(node, (ast.operator, ast.boolop, ast.unaryop, ast.cmpop)):
        return []
    if isinstance(node, ast.Attribute):
        return [(node.value, "norm")]
    if isinstance(node, ast.Call):
        jobs: list[tuple[ast.AST, str]] = [(node.func, "callee")]
        jobs.extend((arg, "norm") for arg in node.args)
        jobs.extend((kw.value, "norm") for kw in node.keywords)
        return jobs
    if isinstance(node, ast.JoinedStr):
        return [(v, "norm") for v in node.values if isinstance(v, ast.FormattedValue)]
    if isinstance(node, ast.FormattedValue):
        return [(node.value, "norm")]
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        jobs = []
        for default in node.args.defaults:
            jobs.append((default, "norm"))
        for default in node.args.kw_defaults:
            if default is not None:
                jobs.append((default, "norm"))
        for stmt in strip_docstring(node.body):
            jobs.append((stmt, "norm"))
        return jobs
    if isinstance(node, ast.ClassDef):
        jobs = [(b, "norm") for b in node.bases]
        jobs.extend((kw.value, "norm") for kw in node.keywords)
        jobs.extend((stmt, "norm") for stmt in strip_docstring(node.body))
        return jobs
    if isinstance(node, ast.BinOp):
        return [(node.left, "norm"), (node.op, "norm"), (node.right, "norm")]
    if isinstance(node, ast.AugAssign):
        return [(node.target, "norm"), (node.op, "norm"), (node.value, "norm")]
    if isinstance(node, ast.UnaryOp):
        return [(node.op, "norm"), (node.operand, "norm")]
    if isinstance(node, ast.BoolOp):
        return [(node.op, "norm"), *((v, "norm") for v in node.values)]
    if isinstance(node, ast.Compare):
        jobs = [(node.left, "norm")]
        jobs.extend((op, "norm") for op in node.ops)
        jobs.extend((comp, "norm") for comp in node.comparators)
        return jobs
    if isinstance(node, ast.ExceptHandler):
        jobs = [(node.type, "norm")] if node.type is not None else []
        jobs.extend((stmt, "norm") for stmt in node.body)
        return jobs
    if isinstance(node, ast.MatchAs):
        return [(node.pattern, "norm")] if node.pattern is not None else []
    if isinstance(node, ast.MatchStar):
        return []
    if isinstance(node, ast.MatchMapping):
        jobs = [(k, "norm") for k in node.keys]
        jobs.extend((p, "norm") for p in node.patterns)
        return jobs
    if isinstance(node, (ast.Global, ast.Nonlocal, ast.alias)):
        return []

    jobs = []
    for field_name in node._fields:
        if field_name in {"ctx", "type_comment", "type_params"}:
            continue
        val = getattr(node, field_name)
        if isinstance(val, ast.AST):
            jobs.append((val, "norm"))
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, ast.AST):
                    jobs.append((item, "norm"))
    return jobs


def _assemble_node(
    node: ast.AST, mode: str, cache: dict[tuple[int, str], list | K | str]
) -> list | K | str:
    if isinstance(node, ast.Name):
        return [K("symbol"), node.id] if mode == "callee" else K("symbol")
    if isinstance(node, ast.Constant):
        return K("literal")
    if isinstance(node, (ast.operator, ast.boolop, ast.unaryop, ast.cmpop)):
        return [K("op"), type(node).__name__]
    if isinstance(node, ast.Attribute):
        obj = cache[(id(node.value), "norm")]
        attr = [K("symbol"), node.attr] if mode == "callee" else K("symbol")
        return [K("Attribute"), obj, attr]
    if isinstance(node, ast.Call):
        out: list = [K("Call"), cache[(id(node.func), "callee")]]
        out.extend(cache[(id(arg), "norm")] for arg in node.args)
        for kw in node.keywords:
            kw_key = kw.arg if kw.arg is not None else "*"
            out.append([K("keyword"), kw_key, cache[(id(kw.value), "norm")]])
        return out
    if isinstance(node, ast.JoinedStr):
        fvs = [
            cache[(id(v), "norm")]
            for v in node.values
            if isinstance(v, ast.FormattedValue)
        ]
        if not fvs:
            return K("literal")
        has_lit = any(
            isinstance(v, ast.Constant) and isinstance(v.value, str) and v.value != ""
            for v in node.values
        )
        if has_lit:
            return [K("JoinedStr"), K("literal"), *fvs]
        return [K("JoinedStr"), *fvs]
    if isinstance(node, ast.FormattedValue):
        parts: list = [K("FormattedValue"), cache[(id(node.value), "norm")]]
        if node.format_spec is not None:
            parts.append(K("literal"))
        return parts
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        arg_nodes: list = [K("args")]
        for _ in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            arg_nodes.append(K("arg"))
        if node.args.vararg is not None:
            arg_nodes.append(K("vararg"))
        if node.args.kwarg is not None:
            arg_nodes.append(K("kwarg"))
        for default in node.args.defaults:
            arg_nodes.append([K("default"), cache[(id(default), "norm")]])
        for default in node.args.kw_defaults:
            if default is not None:
                arg_nodes.append([K("kw_default"), cache[(id(default), "norm")]])
        body_norm = [cache[(id(s), "norm")] for s in strip_docstring(node.body)]
        return [K(type(node).__name__), arg_nodes, *body_norm]
    if isinstance(node, ast.ClassDef):
        out = [K("ClassDef")]
        out.extend(cache[(id(b), "norm")] for b in node.bases)
        out.extend(cache[(id(kw.value), "norm")] for kw in node.keywords)
        out.extend(cache[(id(s), "norm")] for s in strip_docstring(node.body))
        return out
    if isinstance(node, ast.BinOp):
        return [
            K("BinOp"),
            cache[(id(node.left), "norm")],
            cache[(id(node.op), "norm")],
            cache[(id(node.right), "norm")],
        ]
    if isinstance(node, ast.AugAssign):
        return [
            K("AugAssign"),
            cache[(id(node.target), "norm")],
            cache[(id(node.op), "norm")],
            cache[(id(node.value), "norm")],
        ]
    if isinstance(node, ast.UnaryOp):
        return [
            K("UnaryOp"),
            cache[(id(node.op), "norm")],
            cache[(id(node.operand), "norm")],
        ]
    if isinstance(node, ast.BoolOp):
        return [
            K("BoolOp"),
            cache[(id(node.op), "norm")],
            *(cache[(id(v), "norm")] for v in node.values),
        ]
    if isinstance(node, ast.Compare):
        parts = [K("Compare"), cache[(id(node.left), "norm")]]
        parts.extend(cache[(id(op), "norm")] for op in node.ops)
        parts.extend(cache[(id(c), "norm")] for c in node.comparators)
        return parts
    if isinstance(node, ast.ExceptHandler):
        exc_type = (
            cache[(id(node.type), "norm")] if node.type is not None else K("none")
        )
        return [
            K("ExceptHandler"),
            exc_type,
            *(cache[(id(s), "norm")] for s in node.body),
        ]
    if isinstance(node, ast.MatchAs):
        pat = (
            cache[(id(node.pattern), "norm")]
            if node.pattern is not None
            else K("wildcard")
        )
        return [K("MatchAs"), pat]
    if isinstance(node, ast.MatchStar):
        return K("MatchStar")
    if isinstance(node, ast.MatchMapping):
        parts = [K("MatchMapping")]
        parts.extend(cache[(id(k), "norm")] for k in node.keys)
        parts.extend(cache[(id(p), "norm")] for p in node.patterns)
        if node.rest is not None:
            parts.append(K("rest"))
        return parts
    if isinstance(node, (ast.Global, ast.Nonlocal)):
        return [K(type(node).__name__), *(K("symbol") for _ in node.names)]
    if isinstance(node, ast.alias):
        return [K("alias"), node.name]

    parts = [K(type(node).__name__)]
    for field_name in node._fields:
        if field_name in {"ctx", "type_comment", "type_params"}:
            continue
        val = getattr(node, field_name)
        if isinstance(val, ast.AST):
            parts.append(cache[(id(val), "norm")])
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, ast.AST):
                    parts.append(cache[(id(item), "norm")])
                elif item is None:
                    parts.append(K("none"))
        elif isinstance(val, bool | int | float):
            parts.append(K("literal"))
        elif isinstance(val, str):
            parts.append(K("symbol"))
    return parts


def normalize_ast(root: ast.AST) -> list | K | str:
    """Iteratively normalize an AST subtree into nested ``K``/list tokens."""
    cache: dict[tuple[int, str], list | K | str] = {}
    stack: list[tuple[ast.AST, str, bool]] = [(root, "norm", False)]
    while stack:
        current, mode, expanded = stack.pop()
        key = (id(current), mode)
        if expanded:
            cache[key] = _assemble_node(current, mode, cache)
            continue
        if key in cache:
            continue
        children = _norm_children_of(current, mode)
        if not children:
            cache[key] = _assemble_node(current, mode, cache)
            continue
        stack.append((current, mode, True))
        for child, child_mode in reversed(children):
            stack.append((child, child_mode, False))
    return cache[(id(root), "norm")]


@dataclass(frozen=True)
class DryEntry:
    """One normalized function/method ready for similarity comparison."""

    name: str
    qualname: str
    file: str
    start_line: int
    end_line: int
    nodes: int
    fingerprints: frozenset[str]
    abs_path: Path


@dataclass(frozen=True)
class Span:
    """Location of one side of a duplicate pair."""

    file: str
    name: str
    start_line: int
    end_line: int
    abs_path: Path


@dataclass(frozen=True)
class Duplicate:
    """A pair of functions whose structural similarity meets the threshold."""

    score: float
    language: str
    left: Span
    right: Span
    left_nodes: int
    right_nodes: int


def extract_entries(
    source: str,
    file: Path,
    source_roots: list[Path],
    fallback_root: Path,
) -> list[DryEntry]:
    """Extract normalized non-stub Python functions and methods from *source*."""
    tree = ast.parse(source, filename=str(file))
    display_file, _sr = relative_to_sources(file, source_roots, fallback_root)
    resolved = file.resolve()
    entries: list[DryEntry] = []

    def walk_body(stmts: list[ast.stmt], classes: list[str], in_protocol: bool) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.ClassDef):
                walk_class(stmt, classes)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if not is_abstract_or_stub(stmt, in_protocol=in_protocol):
                    norm = normalize_ast(stmt)
                    end_ln = stmt.end_lineno or stmt.lineno
                    qual = f"{'.'.join(classes)}.{stmt.name}" if classes else stmt.name
                    entries.append(
                        DryEntry(
                            name=stmt.name,
                            qualname=qual,
                            file=display_file,
                            start_line=stmt.lineno,
                            end_line=end_ln,
                            nodes=node_count(norm),
                            fingerprints=fingerprints(norm),
                            abs_path=resolved,
                        )
                    )
                walk_nested_classes(stmt)

    def walk_class(cls: ast.ClassDef, parent_classes: list[str]) -> None:
        walk_body(cls.body, [*parent_classes, cls.name], is_protocol_class(cls))

    def walk_nested_classes(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        stack: list[ast.AST] = list(ast.iter_child_nodes(fn))
        while stack:
            node = stack.pop()
            if isinstance(node, ast.ClassDef):
                walk_class(node, [])
                continue
            stack.extend(ast.iter_child_nodes(node))

    walk_body(tree.body, [], False)
    return entries


def scan_files(
    files: list[Path],
    source_roots: list[Path],
    fallback_root: Path,
    min_lines: int,
    min_nodes: int,
) -> tuple[list[DryEntry], list[str]]:
    """Scan *files* and keep functions meeting *min_lines* and *min_nodes*."""
    entries: list[DryEntry] = []
    warnings: list[str] = []
    for file in files:
        resolved = file.resolve()
        source = resolved.read_text(encoding="utf-8", errors="replace")
        try:
            found = extract_entries(source, resolved, source_roots, fallback_root)
        except SyntaxError as exc:
            warnings.append(f"{resolved}: syntax error: {exc}")
            continue
        for entry in found:
            lines = entry.end_line - entry.start_line + 1
            if lines >= min_lines and entry.nodes >= min_nodes:
                entries.append(entry)
    return entries, warnings


def _same_span(left: DryEntry, right: DryEntry) -> bool:
    return (
        left.abs_path == right.abs_path
        and left.start_line == right.start_line
        and left.end_line == right.end_line
    )


def find_duplicates(
    entries: list[DryEntry],
    threshold: float,
    changed_files: set[Path] | None = None,
) -> list[Duplicate]:
    """Compare all scanned entries; when *changed_files* is set, require >= 1 changed side."""
    found: list[Duplicate] = []
    for idx, left in enumerate(entries):
        for right in entries[idx + 1 :]:
            if _same_span(left, right):
                continue
            if changed_files is not None and (
                left.abs_path not in changed_files
                and right.abs_path not in changed_files
            ):
                continue
            score = jaccard(left.fingerprints, right.fingerprints)
            if score < threshold:
                continue
            found.append(
                Duplicate(
                    score=score,
                    language="python",
                    left=Span(
                        left.file,
                        left.qualname,
                        left.start_line,
                        left.end_line,
                        left.abs_path,
                    ),
                    right=Span(
                        right.file,
                        right.qualname,
                        right.start_line,
                        right.end_line,
                        right.abs_path,
                    ),
                    left_nodes=left.nodes,
                    right_nodes=right.nodes,
                )
            )
    found.sort(
        key=lambda c: (
            -c.score,
            c.left.file,
            c.left.start_line,
            c.right.file,
            c.right.start_line,
        )
    )
    return found


def format_text(candidates: list[Duplicate]) -> str:
    """Format duplicate candidates in human-readable text."""
    if not candidates:
        return "No duplicate candidates found.\n"
    blocks: list[str] = []
    for cand in candidates:
        blocks.append(
            f"DUPLICATE score={cand.score:.2f}\n"
            f"  {cand.left.file}:{cand.left.start_line}-{cand.left.end_line} ({cand.left.name})\n"
            f"  {cand.right.file}:{cand.right.start_line}-{cand.right.end_line} ({cand.right.name})"
        )
    return "\n\n".join(blocks) + "\n"


def _span_edn(span: Span) -> str:
    return (
        f"{{:file {edn_string(span.file)}, "
        f":name {edn_string(span.name)}, "
        f":start-line {span.start_line}, :end-line {span.end_line}}}"
    )


def render_edn(candidates: list[Duplicate]) -> str:
    """Render ``.metrics/dry.edn`` matching the v2 schema."""
    if not candidates:
        return "{:candidates []}\n"
    rows = []
    for cand in candidates:
        rows.append(
            "\n".join(
                [
                    f" {{:score {edn_float(cand.score, precision=12)}",
                    f"  :language {edn_string(cand.language)}",
                    f"  :left {_span_edn(cand.left)}",
                    f"  :right {_span_edn(cand.right)}",
                    f"  :left-nodes {cand.left_nodes}",
                    f"  :right-nodes {cand.right_nodes}}}",
                ]
            )
        )
    return "{:candidates [\n" + "\n".join(rows) + "\n]}\n"


def write_metrics(candidates: list[Duplicate], root: Path) -> Path:
    """Write ``<root>/.metrics/dry.edn`` and return its path."""
    path = root / ".metrics" / "dry.edn"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_edn(candidates), encoding="utf-8")
    return path


@dataclass
class Options:
    action: str
    message: str = ""
    exit_code: int = 0
    project_root: Path = field(default_factory=lambda: Path("."))
    source_roots: list[str] = field(default_factory=list)
    positionals: list[str] = field(default_factory=list)
    threshold: float = DEFAULT_THRESHOLD
    min_lines: int = DEFAULT_MIN_LINES
    min_nodes: int = DEFAULT_MIN_NODES
    format: str = "text"
    changed: bool = False
    baseline: Path | None = None
    write_baseline: Path | None = None


def _take(args: list[str], index: int, option: str) -> str:
    if index + 1 >= len(args) or not args[index + 1] or args[index + 1].startswith("-"):
        raise ValueError(f"{option} requires a value")
    return args[index + 1]


def _number(value: str, option: str) -> float:
    try:
        return float(value)
    except ValueError as exc:
        raise ValueError(f"{option} requires a number") from exc


def _count(value: str, option: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise ValueError(f"{option} requires an integer") from exc
    if parsed < 0:
        raise ValueError(f"{option} requires a non-negative integer")
    return parsed


def parse_args(argv: list[str] | None = None) -> Options:
    args = list(sys.argv[1:] if argv is None else argv)
    if any(arg in {"-h", "--help"} for arg in args):
        return Options(action="help", message=HELP, exit_code=0)
    options = Options(action="scan")
    index = 0
    try:
        while index < len(args):
            arg = args[index]
            if arg in {"-s", "--source-root"}:
                options.source_roots.append(_take(args, index, arg))
                index += 2
            elif arg == "--root":
                options.project_root = Path(_take(args, index, arg))
                index += 2
            elif arg == "--threshold":
                options.threshold = _number(_take(args, index, arg), arg)
                index += 2
            elif arg == "--min-lines":
                options.min_lines = _count(_take(args, index, arg), arg)
                index += 2
            elif arg == "--min-nodes":
                options.min_nodes = _count(_take(args, index, arg), arg)
                index += 2
            elif arg == "--format":
                options.format = _take(args, index, arg)
                index += 2
            elif arg == "--edn":
                options.format = "edn"
                index += 1
            elif arg == "--text":
                options.format = "text"
                index += 1
            elif arg == "--changed":
                options.changed = True
                index += 1
            elif arg == "--baseline":
                options.baseline = Path(_take(args, index, arg))
                index += 2
            elif arg == "--write-baseline":
                options.write_baseline = Path(_take(args, index, arg))
                index += 2
            elif arg.startswith("-"):
                raise ValueError(f"Unknown option: {arg}")
            else:
                options.positionals.append(arg)
                index += 1
    except ValueError as exc:
        return Options(action="help", message=f"{exc}\n\n{HELP}", exit_code=1)

    if options.format not in {"text", "edn"}:
        return Options(
            action="format",
            message=f"Unknown format: {options.format}\n",
            exit_code=2,
        )
    return options


def _resolve_source_roots(options: Options, root: Path) -> list[Path]:
    if not options.source_roots:
        return [root]
    return [resolve_user_path(raw, root) for raw in options.source_roots]


def _select_files(options: Options, root: Path, source_roots: list[Path]) -> list[Path]:
    existing: list[Path] = []
    filters: list[str] = []
    for raw in options.positionals:
        cand = Path(raw)
        resolved = (
            cand.resolve()
            if cand.is_absolute() or cand.exists()
            else (root / cand).resolve()
        )
        if resolved.exists():
            existing.append(resolved)
        else:
            filters.append(raw)

    if options.source_roots:
        files = iter_python_files(source_roots)
    elif existing:
        files = iter_python_files(existing)
    else:
        files = iter_python_files([root])

    if filters:
        files = [p for p in files if any(f in p.as_posix() for f in filters)]
    return sorted({p.resolve() for p in files}, key=lambda p: p.as_posix())


def run(argv: list[str] | None = None) -> int:
    """Run the DRY CLI and return an integer exit status."""
    options = parse_args(argv)
    if options.action == "help":
        stream = sys.stdout if options.exit_code == 0 else sys.stderr
        print(
            options.message,
            file=stream,
            end="" if options.message.endswith("\n") else "\n",
        )
        return options.exit_code
    if options.action == "format":
        print(options.message, file=sys.stderr, end="")
        return options.exit_code

    root = options.project_root.resolve()
    source_roots = _resolve_source_roots(options, root)

    changed_set: set[Path] | None = None
    if options.changed:
        try:
            changed_list = changed_python_files(source_roots)
        except GitError as exc:
            print(exc.message, file=sys.stderr)
            return exc.code
        if not changed_list:
            print("No source files to analyze.")
            write_metrics([], root)
            return 0
        changed_set = set(changed_list)

    files = _select_files(options, root, source_roots)
    if not files:
        print("No source files to analyze.")
        write_metrics([], root)
        return 0

    entries, warnings = scan_files(
        files, source_roots, root, options.min_lines, options.min_nodes
    )
    for warning in warnings:
        print(f"dry: {warning}", file=sys.stderr)

    candidates = find_duplicates(entries, options.threshold, changed_files=changed_set)
    metrics_file = write_metrics(candidates, root)
    if options.format == "edn":
        print(render_edn(candidates), end="")
    else:
        print(format_text(candidates), end="")
    print(f"Wrote {metrics_file}", file=sys.stderr)

    if options.write_baseline is not None:
        bl_path = resolve_user_path(str(options.write_baseline), root)
        payload = dry_baseline_payload(candidates)
        write_baseline(bl_path, payload)
        print(
            f"Wrote DRY baseline ({len(payload)} pairs) to {bl_path}", file=sys.stderr
        )
        return 0

    if options.baseline is not None:
        bl_path = resolve_user_path(str(options.baseline), root)
        baseline = load_baseline(bl_path)
        regressions, new_pairs = evaluate_dry_baseline(candidates, baseline)
        for cand, reason in regressions:
            print(
                f"DRY baseline regression: {cand.left.file}::{cand.left.name} <-> "
                f"{cand.right.file}::{cand.right.name} ({reason})",
                file=sys.stderr,
            )
        for cand in new_pairs:
            print(
                f"DRY new clone ({cand.score:.2f}): {cand.left.file}::{cand.left.name} <-> "
                f"{cand.right.file}::{cand.right.name}",
                file=sys.stderr,
            )
        return 2 if (regressions or new_pairs) else 0

    return 2 if candidates else 0


def main(argv: list[str] | None = None) -> None:
    """Entry point for ``python3 -m metrics.dry``."""
    sys.exit(run(argv))


if __name__ == "__main__":
    main()
