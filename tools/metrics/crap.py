"""Pure-Python AST CRAP (Change Risk Anti-Patterns) analyzer.

CRAP = CC^2 * (1 - coverage/100)^3 + CC

Uses Python 3.11+ stdlib ``ast`` only (zero tree-sitter dependencies).
"""

from __future__ import annotations

import ast
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote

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
    crap_baseline_payload,
    edn_float,
    edn_string,
    evaluate_crap_baseline,
    load_baseline,
    write_baseline,
)

DEFAULT_THRESHOLD = 10.0


class CoverageMissingError(Exception):
    """Raised when ``--use-existing-coverage`` finds no LCOV report on disk."""


_LCOV_DA = re.compile(r"DA:(\d+),(-|\d+)")
_LCOV_BRDA = re.compile(r"BRDA:(\d+),([^,]*),([^,]*),(-|\d+)")

HELP = """\
Usage: crap [options] [path-or-filter ...]

Analyze Python functions and methods with the CRAP metric:
CRAP = CC^2 * (1 - coverage)^3 + CC. Writes .metrics/crap.edn and prints a
report sorted worst first.

Options:
  -h, --help                    Print this help and exit.
  --root <path>                 Project/artifacts root. .metrics/crap.edn is
                                written here. Default: current directory.
  -s, --source-root <path>      Walk this Python source tree instead of --root.
                                May be repeated.
  --changed                     Analyze added and modified Python files from
                                git status anchored at --source-root.
  --strict-changed              Disallow --baseline exemptions for git-changed
                                files.
  --no-coverage                 Score complexity only. Coverage and CRAP are N/A.
  --use-existing-coverage       Read LCOV coverage already on disk under --root.
  --coverage-command <cmd>      Run this command in --root, then read LCOV.
  --threshold <number>          Fail (exit 2) when CRAP exceeds this.
                                Default: 10.
  --baseline <path>             Ratchet against a JSON/EDN baseline file.
  --write-baseline <path>       Record current > threshold breaches to <path>.

Arguments:
  path              File or directory to analyze. Explicit test paths are kept.
  filter            Only analyze source files whose path contains this text.
"""


@dataclass(frozen=True)
class FunctionSpec:
    """Extracted Python function/method ready for coverage scoring."""

    name: str
    namespace: str
    cc: int
    line: int
    end_line: int
    body_start: int
    body_end: int
    excluded_lines: frozenset[int]
    file: str
    abs_path: Path


@dataclass(frozen=True)
class CrapEntry:
    """One scored row in the CRAP report and ``.metrics/crap.edn``."""

    name: str
    namespace: str
    file: str
    line: int
    end_line: int
    cc: int
    coverage: float | None
    crap: float | None
    abs_path: Path


@dataclass
class LcovFile:
    """Aggregated line and branch hit counts for one source file."""

    lines: dict[int, int] = field(default_factory=dict)
    branches: dict[tuple[int, str, str], int] = field(default_factory=dict)

    def merge_line(self, line: int, hits: int) -> None:
        self.lines[line] = self.lines.get(line, 0) + hits

    def merge_branch(self, line: int, block: str, branch: str, taken: int) -> None:
        key = (line, block, branch)
        self.branches[key] = self.branches.get(key, 0) + taken


def normalize_path(path: str) -> str:
    """Normalize slashes and leading prefixes for LCOV path matching."""
    text = unquote(path).replace("\\", "/")
    text = text.removeprefix("file:")
    while text.startswith("./"):
        text = text[2:]
    while "//" in text:
        text = text.replace("//", "/")
    return text


def _segments(path: str) -> list[str]:
    return [part for part in normalize_path(path).split("/") if part]


def _parse_int_or_zero(token: str) -> int:
    if token == "-":
        return 0
    try:
        return max(0, int(token))
    except ValueError:
        return 0


def parse_lcov(
    text: str, target: dict[str, LcovFile] | None = None
) -> dict[str, LcovFile]:
    """Parse LCOV text, summing duplicate ``SF:`` blocks and line/branch hits."""
    records: dict[str, LcovFile] = target if target is not None else {}
    current: LcovFile | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("SF:"):
            sf_key = normalize_path(line[3:].strip())
            current = records.setdefault(sf_key, LcovFile())
        elif line == "end_of_record":
            current = None
        elif current is not None:
            if match := _LCOV_DA.match(line):
                current.merge_line(
                    int(match.group(1)), _parse_int_or_zero(match.group(2))
                )
            elif branch := _LCOV_BRDA.match(line):
                current.merge_branch(
                    int(branch.group(1)),
                    branch.group(2),
                    branch.group(3),
                    _parse_int_or_zero(branch.group(4)),
                )
    return records


def _lcov_paths(root: Path) -> list[Path]:
    candidates: list[Path] = []
    direct = root / "lcov.info"
    if direct.is_file():
        candidates.append(direct)
    candidates.extend(sorted(root.glob("target/coverage/**/lcov.info")))
    candidates.extend(sorted(root.glob("coverage/**/lcov.info")))
    seen: set[Path] = set()
    unique: list[Path] = []
    for path in candidates:
        resolved = path.resolve()
        if resolved not in seen and path.is_file():
            seen.add(resolved)
            unique.append(path)
    return unique


def load_lcov_bundle(root: Path) -> dict[str, LcovFile]:
    """Load and sum all LCOV reports found under *root*."""
    merged: dict[str, LcovFile] = {}
    for path in _lcov_paths(root):
        text = path.read_text(encoding="utf-8", errors="replace")
        parse_lcov(text, merged)
    return merged


def _candidates(source_path: str) -> list[str]:
    relative = normalize_path(source_path)
    absolute = (
        normalize_path(str(Path(source_path).resolve())) if source_path else relative
    )
    no_src = re.sub(r"^src/", "", relative)
    abs_no_src = re.sub(r"/src/", "/", absolute)
    found: list[str] = []
    for value in (relative, absolute, no_src, abs_no_src):
        if value and value not in found:
            found.append(value)
    return found


def _longer_source_owns(
    key_parts: list[str], source_len: int, source_parts: list[tuple[str, ...]]
) -> bool:
    for other in source_parts:
        if len(other) <= source_len:
            continue
        if len(other) <= len(key_parts) and key_parts[-len(other) :] == list(other):
            return True
    return False


def _another_source_ends_with(
    key_parts: list[str],
    source_parts: list[tuple[str, ...]],
    own: set[tuple[str, ...]],
) -> bool:
    for other in source_parts:
        if other in own or len(other) < len(key_parts):
            continue
        if list(other[-len(key_parts) :]) == key_parts:
            return True
    return False


def select_lcov_key(
    keys: list[str], source_path: str, source_parts: list[tuple[str, ...]]
) -> str | None:
    """Resolve an LCOV ``SF:`` key for *source_path* without cross-file collisions."""
    items = [(k, normalize_path(k)) for k in keys]
    candidates = _candidates(source_path)
    for cand in candidates:
        for orig, norm in items:
            if norm == cand:
                return orig

    parts_of = [(c, _segments(c)) for c in candidates if _segments(c)]
    forward: list[tuple[int, str]] = []
    for _c, parts in parts_of:
        for orig, norm in items:
            key_parts = _segments(norm)
            if len(key_parts) < len(parts) or key_parts[-len(parts) :] != parts:
                continue
            if _longer_source_owns(key_parts, len(parts), source_parts):
                continue
            forward.append((len(key_parts) - len(parts), orig))
    if forward:
        smallest = min(extra for extra, _k in forward)
        matched = list(dict.fromkeys(k for extra, k in forward if extra == smallest))
        return matched[0] if len(matched) == 1 else None

    own = {tuple(parts) for _c, parts in parts_of}
    reverse: list[str] = []
    for _c, parts in parts_of:
        for orig, norm in items:
            key_parts = _segments(norm)
            if not key_parts or len(key_parts) >= len(parts):
                continue
            if parts[-len(key_parts) :] != key_parts:
                continue
            if _another_source_ends_with(key_parts, source_parts, own):
                continue
            reverse.append(orig)
    unique = list(dict.fromkeys(reverse))
    return unique[0] if len(unique) == 1 else None


def coverage_for_span(
    record: LcovFile | None,
    body_start: int,
    body_end: int,
    excluded_lines: frozenset[int] = frozenset(),
) -> float:
    """Compute combined line + branch coverage over a function body span."""
    if record is None:
        return 0.0
    covered_lines = 0
    total_lines = 0
    for line in range(body_start, body_end + 1):
        if line in excluded_lines:
            continue
        hits = record.lines.get(line)
        if hits is None:
            continue
        total_lines += 1
        if hits > 0:
            covered_lines += 1

    covered_branches = 0
    total_branches = 0
    for (line, _block, _branch), taken in record.branches.items():
        if line < body_start or line > body_end or line in excluded_lines:
            continue
        total_branches += 1
        if taken > 0:
            covered_branches += 1

    total = total_lines + total_branches
    if total == 0:
        return 0.0
    pct = 100.0 * (covered_lines + covered_branches) / total
    return max(0.0, min(100.0, pct))


def cyclomatic_complexity(fn_node: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    """Compute McCabe cyclomatic complexity of *fn_node*, skipping nested classes."""
    cc = 1
    stack: list[ast.AST] = list(ast.iter_child_nodes(fn_node))
    while stack:
        node = stack.pop()
        if isinstance(node, ast.ClassDef):
            continue
        if isinstance(
            node,
            (ast.If, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler, ast.IfExp),
        ):
            cc += 1
        elif isinstance(node, ast.comprehension):
            cc += 1 + len(node.ifs)
        elif isinstance(node, ast.BoolOp):
            cc += max(0, len(node.values) - 1)
        elif isinstance(node, ast.match_case):
            cc += 1
            if node.guard is not None:
                cc += 1
        elif isinstance(node, ast.MatchOr):
            cc += max(0, len(node.patterns) - 1)
        stack.extend(ast.iter_child_nodes(node))
    return cc


def _nested_class_lines(
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> frozenset[int]:
    excluded: set[int] = set()
    stack: list[ast.AST] = list(ast.iter_child_nodes(fn_node))
    while stack:
        node = stack.pop()
        if isinstance(node, ast.ClassDef):
            decs = [d.lineno for d in node.decorator_list if hasattr(d, "lineno")]
            start = min([node.lineno, *decs])
            end = node.end_lineno or node.lineno
            excluded.update(range(start, end + 1))
            continue
        stack.extend(ast.iter_child_nodes(node))
    return frozenset(excluded)


def _body_span(fn_node: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[int, int]:
    stmts = strip_docstring(fn_node.body)
    if not stmts:
        start = fn_node.lineno
    else:
        first = stmts[0]
        decs = getattr(first, "decorator_list", [])
        dec_lines = [d.lineno for d in decs if hasattr(d, "lineno")]
        start = min([first.lineno, *dec_lines]) if dec_lines else first.lineno
    end = fn_node.end_lineno or (stmts[-1].end_lineno if stmts else None) or start
    return start, max(start, end)


def module_namespace(
    file: Path,
    source_root: Path | None,
    fallback_root: Path,
) -> str:
    """Compute dotted module namespace relative to *source_root* (e.g. ``app.pipeline.foo``)."""
    resolved = file.resolve()
    if source_root is not None and resolved.is_relative_to(source_root):
        rel = resolved.relative_to(source_root)
        parts = list(rel.parts)
        parts[-1] = parts[-1].removesuffix(".py")
        if parts[-1] == "__init__":
            parts.pop()
        if source_root.name and source_root.name != "src":
            mod_parts = [source_root.name, *parts]
        else:
            mod_parts = parts
        return ".".join(mod_parts) if mod_parts else "__init__"
    if resolved.is_relative_to(fallback_root):
        rel = resolved.relative_to(fallback_root)
        parts = list(rel.parts)
        parts[-1] = parts[-1].removesuffix(".py")
        if parts[-1] == "__init__":
            parts.pop()
        return ".".join(parts) if parts else "__init__"
    return resolved.stem


def extract_functions(
    source: str,
    file: Path,
    source_roots: list[Path],
    fallback_root: Path,
) -> list[FunctionSpec]:
    """Extract scorable Python functions and methods from *source*."""
    tree = ast.parse(source, filename=str(file))
    display_file, matched_sr = relative_to_sources(file, source_roots, fallback_root)
    mod_ns = module_namespace(file, matched_sr, fallback_root)
    found: list[FunctionSpec] = []

    def walk_body(stmts: list[ast.stmt], classes: list[str], in_protocol: bool) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.ClassDef):
                walk_class(stmt, classes)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if not is_abstract_or_stub(stmt, in_protocol=in_protocol):
                    ns = f"{mod_ns}.{'.'.join(classes)}" if classes else mod_ns
                    body_start, body_end = _body_span(stmt)
                    end_ln = stmt.end_lineno or body_end
                    found.append(
                        FunctionSpec(
                            name=stmt.name,
                            namespace=ns,
                            cc=cyclomatic_complexity(stmt),
                            line=stmt.lineno,
                            end_line=end_ln,
                            body_start=body_start,
                            body_end=body_end,
                            excluded_lines=_nested_class_lines(stmt),
                            file=display_file,
                            abs_path=file.resolve(),
                        )
                    )
                # Walk nested classes inside function bodies, skip nested functions.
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
    return found


def crap_score(cc: int, coverage_pct: float | None) -> float | None:
    """Compute ``CC^2 * (1 - cov/100)^3 + CC`` with coverage clamped to ``[0, 100]``."""
    if coverage_pct is None:
        return None
    clamped = max(0.0, min(100.0, float(coverage_pct)))
    uncovered = 1.0 - (clamped / 100.0)
    return (float(cc) ** 2) * (uncovered**3) + float(cc)


def _round_metric(value: float | None) -> float | None:
    return None if value is None else round(float(value), 4)


def _bind_source_parts(files: list[Path]) -> list[tuple[str, ...]]:
    seen: set[tuple[str, ...]] = set()
    out: list[tuple[str, ...]] = []
    for file in files:
        for cand in _candidates(file.resolve().as_posix()):
            parts = tuple(_segments(cand))
            if parts and parts not in seen:
                seen.add(parts)
                out.append(parts)
    return out


def analyze_files(
    files: list[Path],
    source_roots: list[Path],
    fallback_root: Path,
    lcov: dict[str, LcovFile] | None,
) -> list[CrapEntry]:
    """Parse *files*, score complexity + coverage, and sort worst CRAP first."""
    lcov_keys = list(lcov) if lcov is not None else []
    source_parts = _bind_source_parts(files) if lcov is not None else []
    entries: list[CrapEntry] = []

    for file in files:
        resolved = file.resolve()
        source = resolved.read_text(encoding="utf-8", errors="replace")
        try:
            specs = extract_functions(source, resolved, source_roots, fallback_root)
        except SyntaxError as exc:
            print(f"crap: syntax error in {resolved}: {exc}", file=sys.stderr)
            continue

        file_cov: LcovFile | None = None
        if lcov is not None and lcov_keys:
            matched_key = select_lcov_key(lcov_keys, resolved.as_posix(), source_parts)
            if matched_key is not None:
                file_cov = lcov[matched_key]

        for spec in specs:
            if lcov is None:
                cov = None
            else:
                cov = _round_metric(
                    coverage_for_span(
                        file_cov,
                        spec.body_start,
                        spec.body_end,
                        spec.excluded_lines,
                    )
                )
            score = _round_metric(crap_score(spec.cc, cov))
            entries.append(
                CrapEntry(
                    name=spec.name,
                    namespace=spec.namespace,
                    file=spec.file,
                    line=spec.line,
                    end_line=spec.end_line,
                    cc=spec.cc,
                    coverage=cov,
                    crap=score,
                    abs_path=spec.abs_path,
                )
            )

    entries.sort(
        key=lambda e: (
            1 if e.crap is None else 0,
            -(e.crap if e.crap is not None else 0.0),
            -e.cc,
            e.namespace,
            e.name,
            e.file,
            e.line,
        )
    )
    return entries


def render_edn(entries: list[CrapEntry], threshold: float | None) -> str:
    """Render ``.metrics/crap.edn`` matching the v2 + umlview schema."""
    scored = [e.crap for e in entries if e.crap is not None]
    worst = max(scored) if scored else None
    rows: list[str] = []
    for entry in entries:
        rows.append(
            "  {"
            f":name {edn_string(entry.name)}, "
            f":namespace {edn_string(entry.namespace)}, "
            f":file {edn_string(entry.file)}, "
            f":line {entry.line}, "
            f":end-line {entry.end_line}, "
            f":cc {entry.cc}, "
            f":complexity {entry.cc}, "
            f":coverage {edn_float(entry.coverage)}, "
            f":crap {edn_float(entry.crap)}"
            "}"
        )
    header = (
        f"{{:threshold {edn_float(threshold)}, :worst {edn_float(worst)}, :entries ["
    )
    if rows:
        return header + "\n" + "\n".join(rows) + "\n]}\n"
    return header + "]}\n"


def write_metrics(
    entries: list[CrapEntry], root: Path, threshold: float | None
) -> Path:
    """Write ``<root>/.metrics/crap.edn`` and return its path."""
    path = root / ".metrics" / "crap.edn"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_edn(entries, threshold), encoding="utf-8")
    return path


def format_report(entries: list[CrapEntry]) -> str:
    """Format a human-readable CRAP report table."""
    name_width = max([30, *(min(48, len(e.name)) for e in entries)])
    ns_width = max([35, *(min(72, len(e.namespace)) for e in entries)])
    header = (
        f"{'Function':<{name_width}} {'Namespace':<{ns_width}} "
        f"{'CC':>4} {'Cov%':>7} {'CRAP':>8}"
    )
    lines = [
        "CRAP Report",
        "===========",
        "Languages: python",
        "",
        header,
        "-" * len(header),
    ]
    for entry in entries:
        cov_str = "  N/A " if entry.coverage is None else f"{entry.coverage:5.1f}%"
        crap_str = "     N/A" if entry.crap is None else f"{entry.crap:8.1f}"
        lines.append(
            f"{entry.name:<{name_width}} {entry.namespace:<{ns_width}} "
            f"{entry.cc:4d} {cov_str} {crap_str}"
        )
    lines.append("")
    return "\n".join(lines)


@dataclass
class Options:
    action: str
    message: str = ""
    exit_code: int = 0
    project_root: Path = field(default_factory=lambda: Path("."))
    source_roots: list[str] = field(default_factory=list)
    positionals: list[str] = field(default_factory=list)
    no_coverage: bool = False
    use_existing_coverage: bool = False
    coverage_command: str | None = None
    threshold: float = DEFAULT_THRESHOLD
    changed: bool = False
    strict_changed: bool = False
    baseline: Path | None = None
    write_baseline: Path | None = None


def _take(args: list[str], index: int, option: str) -> str:
    if index + 1 >= len(args) or not args[index + 1] or args[index + 1].startswith("-"):
        raise ValueError(f"{option} requires a value")
    return args[index + 1]


def parse_args(argv: list[str] | None = None) -> Options:
    args = list(sys.argv[1:] if argv is None else argv)
    if any(arg in {"-h", "--help"} for arg in args):
        return Options(action="help", message=HELP, exit_code=0)
    options = Options(action="analyze")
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
            elif arg == "--coverage-command":
                options.coverage_command = _take(args, index, arg)
                index += 2
            elif arg == "--threshold":
                raw = _take(args, index, arg)
                try:
                    options.threshold = float(raw)
                except ValueError as exc:
                    raise ValueError("--threshold requires a number") from exc
                index += 2
            elif arg == "--baseline":
                options.baseline = Path(_take(args, index, arg))
                index += 2
            elif arg == "--write-baseline":
                options.write_baseline = Path(_take(args, index, arg))
                index += 2
            elif arg == "--no-coverage":
                options.no_coverage = True
                index += 1
            elif arg == "--use-existing-coverage":
                options.use_existing_coverage = True
                index += 1
            elif arg == "--changed":
                options.changed = True
                index += 1
            elif arg == "--strict-changed":
                options.strict_changed = True
                index += 1
            elif arg.startswith("-"):
                raise ValueError(f"Unknown option: {arg}")
            else:
                options.positionals.append(arg)
                index += 1
    except ValueError as exc:
        return Options(action="help", message=f"{exc}\n\n{HELP}", exit_code=1)

    if options.no_coverage and options.coverage_command:
        return Options(
            action="help",
            message=f"--no-coverage cannot be combined with --coverage-command\n\n{HELP}",
            exit_code=1,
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

    if options.changed:
        files = changed_python_files(source_roots)
    elif options.source_roots:
        files = iter_python_files(source_roots)
    elif existing:
        files = iter_python_files(existing)
    else:
        files = iter_python_files([root])

    if filters:
        files = [p for p in files if any(f in p.as_posix() for f in filters)]
    return sorted({p.resolve() for p in files}, key=lambda p: p.as_posix())


def _run_python_coverage(root: Path, source_roots: list[Path]) -> None:
    report = root / "target" / "coverage" / "python" / "lcov.info"
    report.parent.mkdir(parents=True, exist_ok=True)
    data_file = report.parent / ".coverage"
    report.unlink(missing_ok=True)
    data_file.unlink(missing_ok=True)
    py = sys.executable
    if (
        subprocess.run(
            [py, "-c", "import coverage"], capture_output=True, check=False
        ).returncode
        != 0
    ):
        print("crap: coverage module not installed; scoring 0%.", file=sys.stderr)
        return
    src_arg = ",".join(str(sr) for sr in source_roots)
    run_cmd = [
        py,
        "-m",
        "coverage",
        "run",
        "--branch",
        f"--data-file={data_file}",
        f"--source={src_arg}",
    ]
    if (
        subprocess.run(
            [py, "-c", "import pytest"], capture_output=True, check=False
        ).returncode
        == 0
    ):
        run_cmd.extend(["-m", "pytest", "-q"])
    else:
        run_cmd.extend(["-m", "unittest", "discover", "-s", "."])
    cwd = (
        source_roots[0].parent
        if len(source_roots) == 1 and source_roots[0] != root
        else root
    )
    subprocess.run(run_cmd, cwd=cwd, check=False)
    if data_file.exists():
        subprocess.run(
            [
                py,
                "-m",
                "coverage",
                "lcov",
                f"--data-file={data_file}",
                "-o",
                str(report),
            ],
            cwd=cwd,
            check=False,
        )


def _load_coverage(
    options: Options, root: Path, source_roots: list[Path]
) -> dict[str, LcovFile] | None:
    if options.no_coverage:
        return None
    if options.use_existing_coverage:
        if not _lcov_paths(root):
            raise CoverageMissingError(
                f"crap: no existing LCOV coverage report found under {root}; "
                "run coverage + lcov gates first (or omit --use-existing-coverage)."
            )
        return load_lcov_bundle(root)
    if options.coverage_command:
        proc = subprocess.run(
            shlex.split(options.coverage_command), cwd=root, check=False
        )
        if proc.returncode != 0:
            print(
                f"Coverage command exited {proc.returncode}. Existing reports will not be read.",
                file=sys.stderr,
            )
            return {}
        return load_lcov_bundle(root)
    _run_python_coverage(root, source_roots)
    return load_lcov_bundle(root)


def _evaluate_gate(
    options: Options,
    entries: list[CrapEntry],
    root: Path,
    source_roots: list[Path],
) -> int:
    if options.write_baseline is not None:
        bl_path = resolve_user_path(str(options.write_baseline), root)
        payload = crap_baseline_payload(entries, options.threshold)
        write_baseline(bl_path, payload)
        print(
            f"Wrote CRAP baseline ({len(payload)} entries) to {bl_path}",
            file=sys.stderr,
        )
        return 0

    strict_files: set[Path] | None = None
    if options.strict_changed:
        strict_files = set(changed_python_files(source_roots))

    if options.baseline is not None:
        bl_path = resolve_user_path(str(options.baseline), root)
        baseline = load_baseline(bl_path)
        regressions, new_breaches = evaluate_crap_baseline(
            entries, baseline, options.threshold, strict_changed_files=strict_files
        )
        for entry, reason in regressions:
            print(
                f"CRAP baseline regression: {entry.namespace}:{entry.name} ({reason})",
                file=sys.stderr,
            )
        for entry in new_breaches:
            print(
                f"CRAP threshold exceeded: {entry.namespace}:{entry.name} "
                f"({entry.crap:.1f} > {options.threshold:.1f})",
                file=sys.stderr,
            )
        return 2 if (regressions or new_breaches) else 0

    scored = [e.crap for e in entries if e.crap is not None]
    if scored and max(scored) > options.threshold:
        print(
            f"CRAP threshold exceeded: {max(scored):.1f} > {options.threshold:.1f}",
            file=sys.stderr,
        )
        return 2
    return 0


def run(argv: list[str] | None = None) -> int:
    """Run the CRAP CLI and return an integer exit status."""
    options = parse_args(argv)
    if options.action == "help":
        stream = sys.stdout if options.exit_code == 0 else sys.stderr
        print(
            options.message,
            file=stream,
            end="" if options.message.endswith("\n") else "\n",
        )
        return options.exit_code

    root = options.project_root.resolve()
    source_roots = _resolve_source_roots(options, root)
    try:
        files = _select_files(options, root, source_roots)
    except GitError as exc:
        print(exc.message, file=sys.stderr)
        return exc.code

    if not files:
        print("No source files to analyze.")
        write_metrics([], root, options.threshold)
        return 0

    try:
        lcov = _load_coverage(options, root, source_roots)
    except CoverageMissingError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    entries = analyze_files(files, source_roots, root, lcov)
    metrics_file = write_metrics(entries, root, options.threshold)
    print(format_report(entries), end="", flush=True)
    print(f"Wrote {metrics_file}", file=sys.stderr)

    try:
        return _evaluate_gate(options, entries, root, source_roots)
    except GitError as exc:
        print(exc.message, file=sys.stderr)
        return exc.code


def main(argv: list[str] | None = None) -> None:
    """Entry point for ``python3 -m metrics.crap``."""
    sys.exit(run(argv))


if __name__ == "__main__":
    main()
