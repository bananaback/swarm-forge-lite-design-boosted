#!/usr/bin/env python3
"""Export the repo-native quality contract into a project checkout.

    python3 tools/export_contract.py
    python3 tools/export_contract.py --project <p> --target <dir> --dry-run
    python3 tools/export_contract.py --include-standalone-gate --json

The export is deliberately harness-agnostic: it names no tool of this pack and
asks nothing of the machine beyond Python and git, so a teammate who never
installs the harness still gets identical enforcement. Every written file is
plain text in the project repository and belongs to the project, not to this
pack.

What lands in the target (default: the resolved project root):

    AGENTS.md                  the engineering standard every harness reads
    CLAUDE.md                  a one-screen pointer at AGENTS.md
    Makefile                   `check-fast` / `check`, or a fenced block
    .pre-commit-config.yaml    fast lint, format, and layer checks
    .githooks/pre-push         `make check` plus the ratchet guard
    CODEOWNERS                 review ownership of the contract files
    scripts/quality_gate.py    optional, standalone: CRAP, DRY, layers, ratchet

There is deliberately no CI configuration: this team has no runners, so
enforcement is git hooks, pre-commit, and CODEOWNERS review, all local.

Exit codes: 0 success, 1 usage or configuration error.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
from dataclasses import dataclass, field
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]
if str(PACK / "tools" / "shared") not in sys.path:
    sys.path.insert(0, str(PACK / "tools" / "shared"))

import packconfig

MARKER = "managed-by: quality-contract"
BLOCK_BEGIN = "# BEGIN QUALITY-GATE"
BLOCK_END = "# END QUALITY-GATE"
FORBIDDEN = ("swarm-forge", "swarmforge", "SWARM_WB", "PACK_PROJECT", "sf.py")
CI_PATHS = (".gitlab-ci.yml", ".github")
DEFAULT_THRESHOLDS = {"crap": 10.0, "dry": 0.82, "min_lines": 4, "min_nodes": 20}
DEFAULT_UNIT = "tests/unit"
DEFAULT_ACCEPTANCE = "tests/acceptance/run_acceptance.py"

AGENTS_MD = r"""# Engineering Standard

This is the one instruction file for this repository. Cursor, Claude Code,
Codex, Antigravity, and DeepSeek all read it, so it stays harness-neutral: it
describes the work, never a particular editor or agent.

## 1. Red, then green

Write the failing test first, run it, and read the failure. It must fail for the
reason you intended, not because of a typo or a missing import. Then make the
smallest change that passes, and refactor only while everything is green.

Oracles are exact. Assert the value you expect:

- `assert total == 7` — not `assert total`
- `assert exc.value.args == ("bad code",)` — not `assert exc`
- `pytest.raises(ValueError, match="bad code")` — a named, specific exception

A test that cannot fail is not a test, and these are not oracles:

- `assert value is not None`
- bare truthiness: `assert value`, `if value:` as the only assertion
- `pytest.raises(Exception)` or any other catch-all exception class

If you delete an assertion to get green, you changed the specification, not the
defect. Say so in review instead.

## 2. Unit tests and acceptance tests stay separate

Unit tests live in `@@UNIT@@`. They exercise one behaviour, with no network,
no sleeps, and no shared fixtures; they run in milliseconds, and they are the
tests you run while iterating.

Acceptance tests are the `.feature` scenarios under `@@FEATURES@@`. They state
business behaviour in plain language and belong to the specification, not to
whoever implements it. Never rewrite a scenario to match a broken
implementation. When acceptance finds a defect, add a unit test that pins it.

## 3. Architecture has teeth

- **Core/Shell Dependency Rule.** Shell (boundaries, adapters, handlers) may
  depend on core. Core may never depend on shell, in any edge kind: import,
  call, inheritance, composition, or annotation.
- **Zero dependency cycles.** The gate runs a strongly-connected-component
  check over the real first-party import graph. A cycle is a defect, not a
  style choice.
- **CRAP <= @@CRAP@@** per function. Change risk, not vanity: high complexity
  has to be paid for with tests.
- **DRY < @@DRY@@** similarity. Two functions more alike than that are one
  function with two names, so extract instead of copy.

Decisions live in `@@POLICY@@` and in the specs under `@@SPECS@@`. When code
and policy disagree, stop and settle it in review before writing more code.

## 4. Two commands, no other ceremony

```text
make check-fast   while iterating: lint, format, changed tests, and changed
                  complexity, duplication, and layer checks — under 3 seconds
make check        before every commit and every push: branch coverage, lcov,
                  strict-changed CRAP and DRY against @@BASELINE@@, the
                  dependency rule and cycle check, then the acceptance suite
```

`check-fast` is a smoke alarm. Only `check` is a verdict, and only a green
`check` may be pushed.

## 5. Protected paths

These files define the quality contract itself. Never weaken them, and never
edit them inside a feature change; they move only through architectural review,
which `CODEOWNERS` enforces:

- `@@POLICY@@` — layer ranks and dependency rules
- `@@SPECS@@` — the specification
- `@@FEATURES@@` — the acceptance scenarios
- `@@BASELINE@@` — accepted debt, which may only shrink
- `AGENTS.md`, `CLAUDE.md`, `Makefile`, `.pre-commit-config.yaml`,
  `.githooks/`, `scripts/quality_gate.py` — the enforcement itself

## 6. Enforcement is local

By design this repository has no CI service. What protects the contract is the
git hooks in `.githooks/`, the pre-commit hooks, `make check`, and CODEOWNERS
review. There is nothing else to catch a slip, so never add a bypass: a new
`pytest.mark.skip`, an `xfail`, a `# noqa`, or a quietly raised threshold will
bounce the push. Fix the code instead.

<!-- @@MARKER@@ -->
"""

CLAUDE_MD = r"""# Claude entry point

Read [AGENTS.md](AGENTS.md). It is the single source of the engineering
standard for this repository: red/green tests with exact oracles, unit tests
kept separate from `.feature` acceptance tests, the Core/Shell Dependency Rule,
no dependency cycles, CRAP `<= @@CRAP@@`, DRY `< @@DRY@@`, and the protected
paths that only architectural review may change.

While iterating run `make check-fast`. Before committing or pushing run
`make check` and wait for green. Enforcement here is entirely local — git
hooks, pre-commit, and CODEOWNERS review; there is no CI service.

<!-- @@MARKER@@ -->
"""

MAKEFILE_BLOCK = r"""# BEGIN QUALITY-GATE — generated block: edits inside it are overwritten.
# Enforcement is local: git hooks, pre-commit, and CODEOWNERS review, no CI.
PY ?= python3
QUALITY_GATE ?= $(PY) scripts/quality_gate.py
RUFF ?= ruff
PYTEST ?= $(PY) -m pytest
COVERAGE ?= $(PY) -m coverage
QUALITY_DIR ?= .quality
SOURCE_ROOTS ?= @@SOURCE_ARGS@@
COVERAGE_SOURCE ?= @@COVERAGE_SOURCE@@
UNIT_TESTS ?= @@UNIT@@
ACCEPTANCE_CMD ?= @@ACCEPTANCE@@
POLICY ?= @@POLICY@@
BASELINE ?= @@BASELINE@@
CRAP_THRESHOLD ?= @@CRAP@@
DRY_THRESHOLD ?= @@DRY@@
MIN_LINES ?= @@MIN_LINES@@
MIN_NODES ?= @@MIN_NODES@@

# Parallel test runs when the xdist plugin is available, single process when not.
PYTEST_N ?= $(shell $(PY) -c "import importlib.util as u; raise SystemExit(0 if u.find_spec('xdist') else 1)" 2>/dev/null && echo -n '-n auto')
# Test files touched in the working tree, so iterating stays under three seconds.
CHANGED_TESTS := $(shell git status --porcelain -- '*.py' 2>/dev/null | awk '{print $$NF}' | grep -E '(^|/)tests/.*test_.*\.py$$' | tr '\n' ' ')
TEST_SELECTION = $(if $(CHANGED_TESTS),$(CHANGED_TESTS),$(UNIT_TESTS))

.PHONY: check check-fast quality-gate install-hooks

# The verdict: full branch coverage, strict ratchet, architecture, acceptance.
check: quality-gate
	$(RUFF) check .
	$(RUFF) format --check .
	mkdir -p $(QUALITY_DIR)
	COVERAGE_FILE=$(QUALITY_DIR)/.coverage $(COVERAGE) run --branch --parallel-mode --source=$(COVERAGE_SOURCE) -m pytest $(PYTEST_N) -q $(UNIT_TESTS)
	COVERAGE_FILE=$(QUALITY_DIR)/.coverage $(COVERAGE) combine
	COVERAGE_FILE=$(QUALITY_DIR)/.coverage $(COVERAGE) lcov -o $(QUALITY_DIR)/lcov.info
	$(QUALITY_GATE) crap $(SOURCE_ROOTS) --lcov $(QUALITY_DIR)/lcov.info --threshold $(CRAP_THRESHOLD) --baseline $(BASELINE) --strict-changed
	$(QUALITY_GATE) dry $(SOURCE_ROOTS) --threshold $(DRY_THRESHOLD) --min-lines $(MIN_LINES) --min-nodes $(MIN_NODES) --baseline $(BASELINE)
	$(QUALITY_GATE) arch $(SOURCE_ROOTS) --policy $(POLICY)
	$(ACCEPTANCE_CMD)

# The smoke alarm: lint, format, changed tests, changed-file quality. Keep it fast.
check-fast: quality-gate
	$(RUFF) check .
	$(RUFF) format --check .
	$(PYTEST) $(PYTEST_N) -q $(TEST_SELECTION)
	$(QUALITY_GATE) crap $(SOURCE_ROOTS) --no-coverage --threshold $(CRAP_THRESHOLD) --changed
	$(QUALITY_GATE) dry $(SOURCE_ROOTS) --threshold $(DRY_THRESHOLD) --min-lines $(MIN_LINES) --min-nodes $(MIN_NODES) --changed
	$(QUALITY_GATE) arch $(SOURCE_ROOTS) --policy $(POLICY) --changed

quality-gate:
	@test -f scripts/quality_gate.py || { echo "make: scripts/quality_gate.py is missing — re-export the contract with the standalone gate, or set QUALITY_GATE=<script>." >&2; exit 1; }

# Install the hooks once per clone: the hook dir is tracked, the wiring is not.
install-hooks:
	chmod +x .githooks/pre-push
	mkdir -p .git/hooks
	ln -sf ../../.githooks/pre-push .git/hooks/pre-push
	-pre-commit install
	@echo "hooks installed: .git/hooks/pre-push -> .githooks/pre-push"
# END QUALITY-GATE
"""

PRECOMMIT_YAML = r"""# @@MARKER@@
# Fast local gate for staged files. Enforcement here is local by design:
# git hooks, pre-commit, and CODEOWNERS review — this repository has no CI.
minimum_pre_commit_version: "3.0.0"
repos:
  - repo: local
    hooks:
      - id: ruff-check
        name: ruff check (staged Python)
        entry: ruff check
        language: system
        types: [python]
      - id: ruff-format-check
        name: ruff format --check (staged Python)
        entry: ruff format --check
        language: system
        types: [python]
      - id: architecture
        name: dependency cycles and layer rule (staged Python)
        entry: @@ARCH_ENTRY@@
        language: system
        pass_filenames: false
        types: [python]
"""

PRE_PUSH = r"""#!/bin/sh
# @@MARKER@@
# Local verdict before a push: the full gate, then the ratchet guard.
# There is no CI service for this repository, so this hook is the last line.
set -u

ZERO=0000000000000000000000000000000000000000
base=""
while read -r _local_ref local_sha _remote_ref remote_sha; do
    [ "$local_sha" = "$ZERO" ] && continue
    if [ "$remote_sha" = "$ZERO" ]; then
        base=$(git rev-list --max-parents=0 HEAD | tail -n 1)
    else
        base=$remote_sha
    fi
done

if [ -z "$base" ]; then
    base=$(git rev-parse --verify HEAD 2>/dev/null || echo "")
fi

if [ ! -f scripts/quality_gate.py ]; then
    echo "pre-push: scripts/quality_gate.py is missing." >&2
    echo "pre-push: re-export the contract with the standalone gate, then retry." >&2
    exit 1
fi

echo "pre-push: make check" >&2
if ! make check; then
    echo "pre-push: make check failed — fix the code, do not bypass the hook." >&2
    exit 1
fi

if [ -n "$base" ]; then
    echo "pre-push: ratchet guard against $base" >&2
    if ! python3 scripts/quality_gate.py ratchet --root . --base "$base"; then
        echo "pre-push: the ratchet guard rejected this push." >&2
        exit 1
    fi
fi

echo "pre-push: contract intact" >&2
exit 0
"""

CODEOWNERS = r"""# @@MARKER@@
# Ownership of the quality contract. A change here needs architectural review.
# The patterns below are the protected paths; nothing else is gated by review.

/design/ @@@OWNER@@
/design/** @@@OWNER@@
/@@SPECS@@ @@@OWNER@@
/@@FEATURES@@/ @@@OWNER@@
/AGENTS.md @@@OWNER@@
/CLAUDE.md @@@OWNER@@
/Makefile @@@OWNER@@
/.pre-commit-config.yaml @@@OWNER@@
/.githooks/ @@@OWNER@@
/scripts/quality_gate.py @@@OWNER@@
"""

QUALITY_GATE_TEMPLATE = r'''#!/usr/bin/env python3
# managed-by: quality-contract
"""Standalone quality gate: CRAP, DRY, layer rule, cycles, and the ratchet guard.

Pure Python standard library: no installation, no third-party package, no
network. Keep this file in `scripts/` and every rule below is enforced on the
machine that holds the checkout.

    python3 scripts/quality_gate.py --help
    python3 scripts/quality_gate.py crap --source-root app --lcov .quality/lcov.info
    python3 scripts/quality_gate.py crap --source-root app --no-coverage
    python3 scripts/quality_gate.py dry --source-root app
    python3 scripts/quality_gate.py arch --source-root app --policy design/policy.json
    python3 scripts/quality_gate.py ratchet --base origin/main
    python3 scripts/quality_gate.py all --source-root app --lcov .quality/lcov.info

`crap` refuses to score without coverage unless `--no-coverage` is passed, so a
gate can never look green merely because it measured nothing.

Exit codes: 0 clean, 1 usage or environment error, 2 rule violation.
"""

from __future__ import annotations

import argparse
import ast
import io
import json
import re
import subprocess
import sys
import tokenize
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

DEFAULT_CRAP = @@CRAP@@
DEFAULT_DRY = @@DRY@@
DEFAULT_MIN_LINES = @@MIN_LINES@@
DEFAULT_MIN_NODES = @@MIN_NODES@@
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
SKIP_DIRS = frozenset(
    {
        "__pycache__",
        ".git",
        ".venv",
        "venv",
        "env",
        "node_modules",
        "build",
        "dist",
        ".quality",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".hypothesis",
        ".tox",
        ".eggs",
    }
)


class GateError(RuntimeError):
    """The checkout or the arguments do not allow the gate to run."""


# --- files and git ---------------------------------------------------------


def iter_python_files(roots: Sequence[Path]) -> list[Path]:
    """Every Python file under *roots*, skipping caches and vendored trees."""
    found: list[Path] = []
    for root in roots:
        if root.is_file() and root.suffix == ".py":
            found.append(root.resolve())
            continue
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*.py")):
            if any(part in SKIP_DIRS for part in path.parts):
                continue
            found.append(path.resolve())
    return sorted(set(found))


def git(root: Path, *args: str) -> tuple[int, str]:
    """Run one git command in *root* and return ``(exit code, stdout)``."""
    result = subprocess.run(
        ["git", *args], cwd=root, capture_output=True, text=True, check=False
    )
    return result.returncode, result.stdout


def git_root(start: Path) -> Path | None:
    """The repository root for *start*, or None when it is not a checkout."""
    code, out = git(start, "rev-parse", "--show-toplevel")
    if code != 0 or not out.strip():
        return None
    return Path(out.strip()).resolve()


def changed_files(root: Path) -> set[Path]:
    """Absolute paths of the added or modified Python files, from `git status`."""
    code, out = git(root, "status", "--porcelain")
    if code != 0:
        raise GateError(f"cannot read git status in {root}")
    changed: set[Path] = set()
    for line in out.splitlines():
        if len(line) < 4:
            continue
        entry = line[3:].strip().strip('"')
        if " -> " in entry:
            entry = entry.split(" -> ", 1)[1].strip().strip('"')
        if entry.endswith(".py"):
            changed.add((root / entry).resolve())
    return changed


def read_text(path: Path) -> str:
    """Read a text file without failing on a stray bad byte."""
    return path.read_text(encoding="utf-8", errors="replace")


def relative_name(path: Path, roots: Sequence[Path]) -> str:
    """The shortest name for *path* that is stable inside *roots*."""
    for root in roots:
        base = root if root.is_dir() else root.parent
        try:
            return str(path.resolve().relative_to(base.resolve()))
        except ValueError:
            continue
    return path.name


def report(problems: Sequence[str]) -> int:
    """Print every problem to stderr and return the exit code that follows."""
    for problem in problems:
        print(problem, file=sys.stderr)
    return 2 if problems else 0


# --- coverage --------------------------------------------------------------


_LCOV_SF = re.compile(r"^SF:(.+)$")
_LCOV_DA = re.compile(r"^DA:(\d+),(-|\d+)")


def load_lcov(path: Path, root: Path) -> dict[Path, dict[int, int]]:
    """Parse an LCOV report into ``{absolute file: {line: hits}}``."""
    if not path.is_file():
        raise GateError(f"coverage report not found: {path} (run make check-coverage)")
    coverage: dict[Path, dict[int, int]] = {}
    current: dict[int, int] | None = None
    for raw in read_text(path).splitlines():
        record = _LCOV_SF.match(raw)
        if record:
            candidate = Path(record.group(1))
            resolved = candidate if candidate.is_absolute() else root / candidate
            current = coverage.setdefault(resolved.resolve(), {})
            continue
        data = _LCOV_DA.match(raw)
        if data and current is not None:
            current[int(data.group(1))] = (
                0 if data.group(2) == "-" else int(data.group(2))
            )
    return coverage


# --- per-function metrics --------------------------------------------------


@dataclass(frozen=True)
class Function:
    """One function or method with the structure the metrics need."""

    path: Path
    rel: str
    qualname: str
    lineno: int
    end_lineno: int
    complexity: int


BRANCH_NODES = (
    ast.If,
    ast.For,
    ast.AsyncFor,
    ast.While,
    ast.IfExp,
    ast.Assert,
    ast.comprehension,
    ast.ExceptHandler,
    ast.match_case,
)
NESTED_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)


def own_nodes(node: ast.AST) -> Iterator[ast.AST]:
    """Nodes belonging to *node* only, never to a nested scope."""
    stack = list(ast.iter_child_nodes(node))
    while stack:
        current = stack.pop()
        if isinstance(current, NESTED_SCOPES):
            continue
        yield current
        stack.extend(ast.iter_child_nodes(current))


def cyclomatic(node: ast.FunctionDef | ast.AsyncFunctionDef) -> int:
    """Cyclomatic complexity: 1 + decision points, nested scopes excluded."""
    total = 1
    for child in own_nodes(node):
        if isinstance(child, BRANCH_NODES):
            total += 1
        elif isinstance(child, ast.BoolOp):
            total += max(len(child.values) - 1, 0)
        elif isinstance(child, ast.Try):
            total += len(child.handlers)
        elif isinstance(child, ast.Match):
            total += 1
    return total


def scopes(tree: ast.AST, prefix: str = "") -> Iterator[tuple[str, ast.AST]]:
    """Every function and method in *tree*, qualified by its enclosing class."""
    for node in ast.iter_child_nodes(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            name = f"{prefix}{node.name}"
            yield name, node
            yield from scopes(node, f"{name}.")
        elif isinstance(node, ast.ClassDef):
            yield from scopes(node, f"{prefix}{node.name}.")


def functions_in(path: Path, rel: str) -> list[Function]:
    """Every function and method in *path*, in source order."""
    try:
        tree = ast.parse(read_text(path))
    except SyntaxError as error:
        print(f"skip {rel}: {error.msg}", file=sys.stderr)
        return []
    found: list[Function] = []
    for qualname, node in scopes(tree):
        start = node.lineno
        end = getattr(node, "end_lineno", start) or start
        found.append(
            Function(
                path=path,
                rel=rel,
                qualname=qualname,
                lineno=start,
                end_lineno=end,
                complexity=cyclomatic(node),
            )
        )
    return found


def coverage_fraction(
    lines: dict[int, int] | None, start: int, end: int
) -> float | None:
    """Fraction of instrumented lines in ``[start, end]`` that executed."""
    if lines is None:
        return None
    hits = [value for number, value in lines.items() if start <= number <= end]
    if not hits:
        return None
    return sum(1 for value in hits if value > 0) / len(hits)


def crap_score(cc: int, coverage: float | None) -> float | None:
    """CRAP = CC^2 * (1 - coverage)^3 + CC, or None without coverage."""
    if coverage is None:
        return None
    return cc * cc * (1.0 - coverage) ** 3 + cc


def baseline_entries(data: object) -> dict[str, dict]:
    """Read a baseline document as ``{key: record}``."""
    if not isinstance(data, dict):
        return {}
    inner = data.get("entries")
    if isinstance(inner, dict):
        data = inner
    return {str(key): value for key, value in data.items() if isinstance(value, dict)}


def load_baseline(path: Path | None) -> dict[str, dict]:
    """Load a ratchet baseline, or an empty one when none is configured."""
    if path is None or str(path) == "":
        return {}
    if not path.is_file():
        raise GateError(f"baseline not found: {path}")
    return baseline_entries(json.loads(read_text(path)))


def selected_files(args: argparse.Namespace, known: Sequence[Path]) -> set[Path]:
    """The files this run may report on: everything, or only git changes."""
    if not args.changed:
        return set(known)
    root = Path(args.root).expanduser().resolve()
    if git_root(root) is None:
        raise GateError(f"not a git checkout, cannot use --changed: {root}")
    return changed_files(root)


def roots_of(args: argparse.Namespace) -> list[Path]:
    """Resolve and validate the ``--source-root`` values."""
    roots = [Path(value).expanduser().resolve() for value in args.source_root]
    missing = [str(root) for root in roots if not root.exists()]
    if missing:
        raise GateError(f"source root not found: {', '.join(missing)}")
    return roots


# --- CRAP ------------------------------------------------------------------


def cmd_crap(args: argparse.Namespace) -> int:
    """Fail when a function's CRAP, or its complexity, exceeds the budget."""
    roots = roots_of(args)
    if not args.lcov and not args.no_coverage:
        raise GateError(
            "no coverage report: pass --lcov <file> (from make check-coverage), "
            "or --no-coverage to enforce the complexity budget instead"
        )
    coverage = (
        load_lcov(Path(args.lcov).expanduser().resolve(), Path.cwd())
        if args.lcov
        else None
    )
    baseline = load_baseline(
        Path(args.baseline).expanduser() if args.baseline else None
    )
    functions = [
        function
        for path in iter_python_files(roots)
        for function in functions_in(path, relative_name(path, roots))
    ]
    changed = selected_files(args, [function.path for function in functions])
    problems: list[str] = []
    scored: list[tuple[float, Function]] = []
    complexity_only: list[Function] = []
    for function in functions:
        fraction = coverage_fraction(
            coverage.get(function.path) if coverage is not None else None,
            function.lineno,
            function.end_lineno,
        )
        score = crap_score(function.complexity, fraction)
        if function.path not in changed:
            continue
        if score is None:
            complexity_only.append(function)
            if function.complexity > args.max_complexity:
                problems.append(
                    f"complexity {function.complexity} > {args.max_complexity} at "
                    f"{function.rel}:{function.lineno} {function.qualname}"
                )
            continue
        scored.append((score, function))
        if score <= args.threshold:
            continue
        record = baseline.get(f"{function.rel}::{function.qualname}")
        if record is not None and not args.strict_changed:
            previous = record.get("crap")
            if previous is not None and score <= float(previous) + 1e-9:
                continue
        share = (fraction or 0.0) * 100
        problems.append(
            f"CRAP {score:.1f} > {args.threshold:.1f} (cc={function.complexity}, "
            f"coverage={share:.0f}%) at {function.rel}:{function.lineno} "
            f"{function.qualname}"
        )
    head = (
        f"functions: {len(functions)}  measured: {len(scored)}  "
        f"complexity-only: {len(complexity_only)}"
    )
    print(head)
    for score, function in sorted(scored, key=lambda row: row[0], reverse=True)[:10]:
        print(
            f"  {score:7.1f}  cc={function.complexity:<3} "
            f"{function.rel}:{function.lineno} {function.qualname}"
        )
    if complexity_only:
        print(
            f"  no coverage for {len(complexity_only)} function(s): "
            f"complexity budget {args.max_complexity} applied instead"
        )
    return report(problems)


# --- DRY -------------------------------------------------------------------


@dataclass(frozen=True)
class Duplicate:
    """Two functions whose structure is near-identical."""

    left: Function
    right: Function
    score: float


def shape_tokens(node: ast.AST) -> list[str]:
    """Structure-only token stream: node kinds and depth, never symbols."""
    tokens: list[str] = []
    stack: list[tuple[ast.AST, int]] = [(node, 0)]
    while stack:
        current, depth = stack.pop()
        tokens.append(f"{depth}:{type(current).__name__}")
        for child in reversed(list(ast.iter_child_nodes(current))):
            stack.append((child, depth + 1))
    return tokens


def shingles(tokens: Sequence[str], size: int = 3) -> frozenset[str]:
    """Overlapping n-grams of the token stream: the similarity fingerprint."""
    if len(tokens) <= size:
        return frozenset(tokens)
    return frozenset(
        " ".join(tokens[index : index + size])
        for index in range(len(tokens) - size + 1)
    )


def jaccard(left: frozenset[str], right: frozenset[str]) -> float:
    """Similarity of two fingerprints: ``|A & B| / |A | B|``."""
    union = left | right
    if not union:
        return 0.0
    return len(left & right) / len(union)


@dataclass(frozen=True)
class DryBudget:
    """How small and how common a pair must be before it is reported."""

    threshold: float = DEFAULT_DRY
    min_lines: int = DEFAULT_MIN_LINES
    min_nodes: int = DEFAULT_MIN_NODES


def shapes_of(
    roots: Sequence[Path], budget: DryBudget
) -> list[tuple[Function, frozenset[str]]]:
    """Fingerprint every function big enough to be worth comparing."""
    shapes: list[tuple[Function, frozenset[str]]] = []
    for path in iter_python_files(roots):
        rel = relative_name(path, roots)
        try:
            tree = ast.parse(read_text(path))
        except SyntaxError:
            continue
        for qualname, node in scopes(tree):
            end = getattr(node, "end_lineno", node.lineno) or node.lineno
            if end - node.lineno + 1 < budget.min_lines:
                continue
            fingerprint = shingles(shape_tokens(node))
            if len(fingerprint) < budget.min_nodes:
                continue
            shapes.append(
                (
                    Function(
                        path=path,
                        rel=rel,
                        qualname=qualname,
                        lineno=node.lineno,
                        end_lineno=end,
                        complexity=0,
                    ),
                    fingerprint,
                )
            )
    return shapes


def find_duplicates(
    shapes: Sequence[tuple[Function, frozenset[str]]], threshold: float
) -> list[Duplicate]:
    """Every pair at or above *threshold*, worst first."""
    found: list[Duplicate] = []
    for index, (left, left_shape) in enumerate(shapes):
        for right, right_shape in shapes[index + 1 :]:
            smallest = min(len(left_shape), len(right_shape))
            largest = max(len(left_shape), len(right_shape))
            if largest and smallest / largest < threshold:
                continue
            score = jaccard(left_shape, right_shape)
            if score >= threshold:
                found.append(Duplicate(left=left, right=right, score=score))
    return sorted(found, key=lambda pair: pair.score, reverse=True)


def pair_key(pair: Duplicate) -> str:
    """Order-independent baseline key for a duplicate pair."""
    left = f"{pair.left.rel}::{pair.left.qualname}"
    right = f"{pair.right.rel}::{pair.right.qualname}"
    return f"{min(left, right)} <-> {max(left, right)}"


def cmd_dry(args: argparse.Namespace) -> int:
    """Fail when two functions are near-duplicates and not already baselined."""
    roots = roots_of(args)
    baseline = load_baseline(
        Path(args.baseline).expanduser() if args.baseline else None
    )
    budget = DryBudget(
        threshold=args.threshold,
        min_lines=args.min_lines,
        min_nodes=args.min_nodes,
    )
    pairs = find_duplicates(shapes_of(roots, budget), args.threshold)
    changed = selected_files(args, [])
    print(f"duplicate pairs at >= {args.threshold:.2f}: {len(pairs)}")
    for pair in pairs[:10]:
        print(
            f"  {pair.score:.2f}  {pair.left.rel}:{pair.left.lineno} "
            f"{pair.left.qualname}  <->  {pair.right.rel}:{pair.right.lineno} "
            f"{pair.right.qualname}"
        )
    problems: list[str] = []
    for pair in pairs:
        if (
            args.changed
            and pair.left.path not in changed
            and pair.right.path not in changed
        ):
            continue
        record = baseline.get(pair_key(pair))
        if record is not None:
            previous = record.get("score")
            if previous is not None and pair.score <= float(previous) + 1e-6:
                continue
        problems.append(
            f"DRY {pair.score:.2f} >= {args.threshold:.2f}: "
            f"{pair.left.rel}:{pair.left.lineno} {pair.left.qualname} duplicates "
            f"{pair.right.rel}:{pair.right.lineno} {pair.right.qualname}"
        )
    return report(problems)


# --- architecture ----------------------------------------------------------


@dataclass(frozen=True)
class Module:
    """One importable module of the analysed source tree."""

    path: Path
    name: str
    imports: tuple[str, ...]


def package_base(root: Path) -> Path:
    """The directory module names are relative to.

    A source root that is itself a package (`app/__init__.py`) is named from its
    parent, so ids keep the `app.` prefix that imports in the tree actually use.
    """
    if root.is_dir() and (root / "__init__.py").is_file():
        return root.parent
    return root if root.is_dir() else root.parent


def module_names(roots: Sequence[Path]) -> dict[str, Path]:
    """Map dotted module name to its file."""
    table: dict[str, Path] = {}
    for root in roots:
        base = package_base(root)
        for path in iter_python_files([root]):
            try:
                relative = path.resolve().relative_to(base.resolve())
            except ValueError:
                continue
            parts = list(relative.parts)
            if parts[-1] == "__init__.py":
                parts = parts[:-1]
            else:
                parts[-1] = parts[-1][: -len(".py")]
            if parts and all(part.isidentifier() for part in parts):
                table[".".join(parts)] = path.resolve()
    return table


def resolve_import(node: ast.ImportFrom, module: str) -> list[str]:
    """Absolute targets of a (possibly relative) ``from ... import``."""
    if node.level == 0:
        return [node.module] if node.module else []
    parts = module.split(".")
    package = parts if module.endswith("__init__") else parts[:-1]
    trim = node.level - 1
    if trim and trim <= len(package):
        package = package[:-trim]
    target = [*package, *(node.module.split(".") if node.module else [])]
    return [".".join(target)] if target else []


def import_aliases(roots: Sequence[Path], table: dict[str, Path]) -> dict[str, str]:
    """Map the names imports actually spell onto the ids this scan assigns.

    A source root that is not itself a package (`app/core/...` without
    `app/__init__.py`) is named from the root, while the tree still imports
    `app.core.thing`. Both spellings have to resolve to the same module, or the
    dependency rule and the cycle check would silently see no edges at all.
    """
    aliases: dict[str, str] = {}
    for root in roots:
        stem = root.name if root.is_dir() else root.stem
        if not stem or not stem.isidentifier():
            continue
        for name in table:
            if name == stem or name.startswith(stem + "."):
                aliases[name] = name
            else:
                aliases[f"{stem}.{name}"] = name
    return aliases


def imports_of(
    path: Path, module: str, resolve: dict[str, str]
) -> tuple[str, ...]:
    """First-party modules *path* imports, resolved to the nearest known id."""
    try:
        tree = ast.parse(read_text(path))
    except SyntaxError:
        return ()
    names: set[str] = set()
    for node in ast.walk(tree):
        candidates: list[str] = []
        if isinstance(node, ast.Import):
            candidates = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            candidates = resolve_import(node, module)
            for base in list(candidates):
                for alias in node.names:
                    candidates.append(f"{base}.{alias.name}")
        for name in candidates:
            if name in resolve:
                names.add(resolve[name])
                continue
            prefix = name
            while "." in prefix:
                prefix = prefix.rsplit(".", 1)[0]
                if prefix in resolve:
                    names.add(resolve[prefix])
                    break
    return tuple(sorted(names))


def scan_modules(roots: Sequence[Path]) -> list[Module]:
    """Build the first-party import graph for *roots*."""
    table = module_names(roots)
    resolve = import_aliases(roots, table)
    resolve.update({name: name for name in table})
    return [
        Module(
            path=table[name],
            name=name,
            imports=imports_of(table[name], name, resolve),
        )
        for name in sorted(table)
    ]


def tarjan_cycles(modules: Sequence[Module]) -> list[list[str]]:
    """Non-trivial strongly connected components, sorted: the real cycles."""
    graph = {module.name: list(module.imports) for module in modules}
    index_of: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    cycles: list[list[str]] = []
    counter = 0
    for start in sorted(graph):
        if start in index_of:
            continue
        index_of[start] = low[start] = counter
        counter += 1
        stack.append(start)
        on_stack.add(start)
        work: list[tuple[str, int]] = [(start, 0)]
        while work:
            node, position = work[-1]
            neighbours = graph[node]
            if position < len(neighbours):
                work[-1] = (node, position + 1)
                nxt = neighbours[position]
                if nxt not in index_of:
                    index_of[nxt] = low[nxt] = counter
                    counter += 1
                    stack.append(nxt)
                    on_stack.add(nxt)
                    work.append((nxt, 0))
                elif nxt in on_stack:
                    low[node] = min(low[node], index_of[nxt])
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
            if low[node] == index_of[node]:
                component: list[str] = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    component.append(member)
                    if member == node:
                        break
                if len(component) > 1:
                    cycles.append(sorted(component))
    return sorted(cycles)


DEFAULT_POLICY_ROOT = "app"


def load_policy(path: Path | None) -> dict:
    """Read a layer policy document, if one is configured."""
    if path is None or not path.is_file():
        return {}
    data = json.loads(read_text(path))
    return data if isinstance(data, dict) else {}


def policy_levels(policy: dict) -> list[list[str]]:
    """The layer ranks a policy declares, outermost last."""
    levels = policy.get("levels")
    if not isinstance(levels, list):
        return []
    return [
        [str(item) for item in group] for group in levels if isinstance(group, list)
    ]


def layer_name(module: str, policy: dict) -> str:
    """Drop the source package prefix so a policy says `core`, not `app.core`."""
    root = str(policy.get("root") or DEFAULT_POLICY_ROOT).strip("/.")
    if root and (module == root or module.startswith(root + ".")):
        return module[len(root) :].lstrip(".")
    return module


def ranks(levels: Sequence[Sequence[str]]) -> dict[str, int]:
    """Map each layer name to its rank: smaller ranks are inner layers."""
    table: dict[str, int] = {}
    for rank, group in enumerate(levels):
        for name in group:
            table[name] = rank
    return table


def rank_of(module: str, table: dict[str, int]) -> int | None:
    """Resolve a module's rank by exact name, then by longest dotted prefix."""
    parts = module.split(".")
    for depth in range(len(parts), 0, -1):
        found = table.get(".".join(parts[:depth]))
        if found is not None:
            return found
    return None


def dependency_violations(modules: Sequence[Module], policy: dict) -> list[str]:
    """An inner module may never import an outer one."""
    table = ranks(policy_levels(policy))
    problems: list[str] = []
    for module in modules:
        source = rank_of(layer_name(module.name, policy), table)
        if source is None:
            continue
        for target in module.imports:
            destination = rank_of(layer_name(target, policy), table)
            if destination is None or source >= destination:
                continue
            problems.append(
                f"dependency rule: {module.name} (rank {source}) imports "
                f"{target} (rank {destination})"
            )
    return sorted(set(problems))


def cmd_arch(args: argparse.Namespace) -> int:
    """Fail on dependency cycles, and on dependency-rule violations when ranked."""
    roots = roots_of(args)
    policy = load_policy(Path(args.policy).expanduser() if args.policy else None)
    levels = policy_levels(policy)
    modules = scan_modules(roots)
    changed = selected_files(args, [module.path for module in modules])
    problems: list[str] = []
    print(f"modules: {len(modules)}  layers: {len(levels)}")
    for cycle in tarjan_cycles(modules):
        members = {module.path for module in modules if module.name in cycle}
        if not members & changed:
            print(f"  pre-existing cycle (unchanged): {' -> '.join(cycle)}")
            continue
        problems.append("dependency cycle: " + " -> ".join([*cycle, cycle[0]]))
    if not levels:
        print("  no layer policy: dependency rule skipped")
        return report(problems)
    paths = {module.name: module.path for module in modules}
    for violation in dependency_violations(modules, policy):
        source = violation.split(": ", 1)[1].split(" ", 1)[0]
        if paths.get(source) in changed:
            problems.append(violation)
    return report(problems)


# --- ratchet guard ---------------------------------------------------------


CODE_SUPPRESSIONS = (
    (re.compile(r"@pytest\.mark\.(?:skip|skipif|xfail)\b"), "skip/xfail marker"),
    (re.compile(r"\bpytest\.(?:skip|xfail)\("), "runtime skip"),
)
COMMENT_SUPPRESSIONS = (
    (re.compile(r"\bnoqa\b"), "noqa suppression"),
    (re.compile(r"\btype:\s*ignore\b"), "type: ignore suppression"),
)
SCENARIO = re.compile(
    r"^\s*(?:Scenario|Scenario Outline|Scenario Template|Example)\s*:"
)
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_NOT_CODE = frozenset({tokenize.STRING, tokenize.NL, tokenize.NEWLINE, tokenize.INDENT})

GIT_ZERO = re.compile(r"^0+$")


def scenario_count(text: str) -> int:
    """How many acceptance scenarios a feature file states."""
    return sum(1 for line in text.splitlines() if SCENARIO.match(line))


def git_show(root: Path, ref_path: str) -> str:
    """The contents of *ref_path* at *ref*, or an empty string."""
    code, out = git(root, "show", ref_path)
    return out if code == 0 else ""


def resolve_base(root: Path, requested: str) -> str:
    """Resolve a branch, tag, or revision to the commit it names."""
    if not requested or GIT_ZERO.match(requested):
        raise GateError("no base revision to compare against")
    code, out = git(root, "rev-parse", "--verify", f"{requested}^{{commit}}")
    if code != 0 or not out.strip():
        raise GateError(f"cannot resolve base revision: {requested}")
    return out.strip()


def merge_base(root: Path, base: str) -> str:
    """The commit where *base* and HEAD diverged, falling back to *base*."""
    code, out = git(root, "merge-base", base, "HEAD")
    return out.strip() if code == 0 and out.strip() else base


def default_base(root: Path) -> str:
    """The first base revision this checkout can actually resolve."""
    for candidate in ("origin/main", "origin/master", "main", "master"):
        code, out = git(root, "rev-parse", "--verify", f"{candidate}^{{commit}}")
        if code == 0 and out.strip():
            return out.strip()
    raise GateError(
        "cannot find a base revision: pass --base <ref> (for example origin/main)"
    )


def baseline_growth(root: Path, base: str) -> list[str]:
    """Recorded debt must never grow and new exemptions must never appear."""
    previous = baseline_entries(
        json.loads(git_show(root, f"{base}:design/baseline.json") or "{}")
    )
    path = root / "design" / "baseline.json"
    current = baseline_entries(json.loads(read_text(path)) if path.is_file() else {})
    problems: list[str] = []
    for key, record in current.items():
        before = previous.get(key)
        if before is None:
            problems.append(f"ratchet: new baseline exemption {key}")
            continue
        for field_name in ("crap", "score", "cc", "coverage"):
            before_value = before.get(field_name)
            after_value = record.get(field_name)
            if not isinstance(before_value, (int, float)):
                continue
            if not isinstance(after_value, (int, float)):
                continue
            if after_value > before_value + 1e-9:
                problems.append(
                    f"ratchet: {key} {field_name} grew {before_value} -> {after_value}"
                )
    return problems


THRESHOLD_KEYS = (
    "crap",
    "dry",
    "crap_threshold",
    "dry_threshold",
    "max_crap",
    "max_dry",
)


def declared_thresholds(data: object) -> dict[str, float]:
    """Every numeric ceiling a policy or baseline document declares."""
    found: dict[str, float] = {}
    if not isinstance(data, dict):
        return found
    for block in ("thresholds", "budgets", "limits"):
        values = data.get(block)
        if isinstance(values, dict):
            for key, value in values.items():
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    found[f"{block}.{key}"] = float(value)
    for key in THRESHOLD_KEYS:
        value = data.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            found[key] = float(value)
    return found


def threshold_relaxation(root: Path, base: str) -> list[str]:
    """A ceiling may be tightened, never loosened."""
    problems: list[str] = []
    for name in ("design/policy.json", "design/baseline.json"):
        before = declared_thresholds(
            json.loads(git_show(root, f"{base}:{name}") or "{}")
        )
        path = root / name
        after = declared_thresholds(
            json.loads(read_text(path)) if path.is_file() else {}
        )
        for key, value in after.items():
            previous = before.get(key)
            if previous is not None and value > previous + 1e-9:
                problems.append(f"ratchet: {name} {key} relaxed {previous} -> {value}")
    return problems


def scenarios_at(root: Path, base: str) -> int:
    """Acceptance scenarios stated at *base*."""
    code, out = git(root, "ls-tree", "-r", "--name-only", base, "--", "tests/features")
    if code != 0:
        return 0
    return sum(
        scenario_count(git_show(root, f"{base}:{name}"))
        for name in out.splitlines()
        if name.endswith(".feature")
    )


def scenarios_now(root: Path) -> int:
    """Acceptance scenarios stated in the working tree."""
    features = root / "tests" / "features"
    if not features.is_dir():
        return 0
    return sum(
        scenario_count(read_text(path)) for path in sorted(features.rglob("*.feature"))
    )


def diff_suppressions(root: Path, base: str) -> list[str]:
    """`@pytest.mark.skip` and `# noqa` may not arrive with a change."""
    code, diff = git(root, "diff", "--unified=0", base, "--", "*.py")
    if code != 0:
        return []
    problems: list[str] = []
    parts: list[tuple[str, int, str]] = []
    name = ""
    number = 0
    for raw in diff.splitlines():
        if raw.startswith("+++ "):
            name = raw[4:].strip()
            name = name.removeprefix("b/")
            continue
        hunk = HUNK.match(raw)
        if hunk:
            number = int(hunk.group(1))
            continue
        if raw.startswith("+") and not raw.startswith("+++"):
            parts.append((name, number, raw[1:]))
            number += 1
    return problems + _scan(root, parts)


def untracked_suppressions(root: Path) -> list[str]:
    """A brand-new file may not arrive carrying its own suppressions."""
    code, out = git(root, "ls-files", "--others", "--exclude-standard", "--", "*.py")
    if code != 0:
        return []
    added: list[tuple[str, int, str]] = []
    for name in out.splitlines():
        path = root / name
        if not path.is_file():
            continue
        added.extend(
            (name, number, line)
            for number, line in enumerate(read_text(path).splitlines(), start=1)
        )
    return _scan(root, added)


def line_parts(path: Path) -> dict[int, tuple[str, str]]:
    """Split each line into its code and its comment, so strings never count.

    A marker that merely appears inside a string literal — a regex, a help
    text, this guard's own table — is not a suppression, and a scan that could
    not tell the difference would reject its own source.
    """
    text = read_text(path)
    lines = text.splitlines()
    code: dict[int, list[str]] = {number: [] for number in range(1, len(lines) + 1)}
    comments: dict[int, list[str]] = {number: [] for number in range(1, len(lines) + 1)}
    try:
        tokens = tokenize.generate_tokens(io.StringIO(text).readline)
        for token in tokens:
            number = token.start[0]
            if number not in code:
                continue
            if token.type == tokenize.COMMENT:
                comments[number].append(token.string)
            elif token.type not in _NOT_CODE:
                code[number].append(token.string)
    except (IndentationError, tokenize.TokenError, SyntaxError):
        return {number: (line, line) for number, line in enumerate(lines, start=1)}
    return {
        number: ("".join(code[number]), " ".join(comments[number])) for number in code
    }


def match_suppression(code: str, comment: str, name: str, number: int) -> list[str]:
    """Every suppression marker on one line, labelled with where it is."""
    found = [
        f"ratchet: new {label} at {name}:{number}"
        for pattern, label in CODE_SUPPRESSIONS
        if pattern.search(code)
    ]
    found.extend(
        f"ratchet: new {label} at {name}:{number}"
        for pattern, label in COMMENT_SUPPRESSIONS
        if pattern.search(comment)
    )
    return found


def _scan(root: Path, added: Sequence[tuple[str, int, str]]) -> list[str]:
    """Judge added lines by their code and their comments, never by strings."""
    by_file: dict[str, list[int]] = {}
    for name, number, _ in added:
        by_file.setdefault(name, []).append(number)
    parts: dict[str, dict[int, tuple[str, str]]] = {}
    for name, numbers in by_file.items():
        path = root / name
        parts[name] = (
            line_parts(path) if path.is_file() else dict.fromkeys(numbers, ("", ""))
        )
    problems: list[str] = []
    for name, number, raw in added:
        code, comment = parts.get(name, {}).get(number, (raw, raw))
        problems.extend(match_suppression(code, comment, name, number))
    return problems


def ratchet_problems(root: Path, base: str) -> list[str]:
    """Every way one push can weaken the recorded quality contract."""
    problems = baseline_growth(root, base)
    problems.extend(threshold_relaxation(root, base))
    before = scenarios_at(root, base)
    after = scenarios_now(root)
    if after < before:
        problems.append(f"ratchet: acceptance scenarios deleted {before} -> {after}")
    problems.extend(diff_suppressions(root, base))
    problems.extend(untracked_suppressions(root))
    return problems


def cmd_ratchet(args: argparse.Namespace) -> int:
    """Fail when the pushed commits weaken instead of earning the contract."""
    root = Path(args.root).expanduser().resolve()
    if git_root(root) is None:
        raise GateError(f"not a git checkout: {root}")
    base = merge_base(
        root, args.base and resolve_base(root, args.base) or default_base(root)
    )
    problems = ratchet_problems(root, base)
    if problems:
        print(
            "RATCHET GUARD FAILED: the recorded quality contract was weakened, "
            f"not earned (compared against {base[:12]}).",
            file=sys.stderr,
        )
        return report(problems)
    print(f"ratchet: clean against {base[:12]}")
    return 0


# --- command line ----------------------------------------------------------


def add_source_options(command: argparse.ArgumentParser) -> None:
    """The selection every analyser shares, accepted before or after the verb."""
    command.add_argument(
        "--root",
        default=argparse.SUPPRESS,
        help="checkout root used for git queries (default: current directory)",
    )
    command.add_argument(
        "--source-root",
        action="append",
        default=None,
        help="Python source tree to analyse; repeatable (default: .)",
    )
    command.add_argument(
        "--changed",
        action="store_true",
        help="report only files git says are modified or added",
    )


def build_parser() -> argparse.ArgumentParser:
    """The command line this script exposes."""
    parser = argparse.ArgumentParser(
        prog="quality_gate.py",
        description=(
            "Standalone quality gate: CRAP, DRY, dependency rule, dependency "
            "cycles, and the ratchet guard. Standard library only."
        ),
    )
    parser.add_argument(
        "--root",
        default=".",
        help="checkout root used for git queries (default: current directory)",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    crap = commands.add_parser("crap", help="CC^2 * (1 - coverage)^3 + CC per function")
    add_source_options(crap)
    crap.add_argument("--threshold", type=float, default=DEFAULT_CRAP)
    crap.add_argument("--max-complexity", type=int, default=DEFAULT_CRAP)
    crap.add_argument("--lcov", default="", help="coverage report to score against")
    crap.add_argument("--no-coverage", action="store_true", help="complexity only")
    crap.add_argument("--baseline", default="", help="ratchet baseline JSON")
    crap.add_argument(
        "--strict-changed",
        action="store_true",
        help="a changed file gets no baseline exemption",
    )
    crap.set_defaults(func=cmd_crap)

    dry = commands.add_parser("dry", help="near-duplicate functions, by fingerprint")
    add_source_options(dry)
    dry.add_argument("--threshold", type=float, default=DEFAULT_DRY)
    dry.add_argument("--min-lines", type=int, default=DEFAULT_MIN_LINES)
    dry.add_argument("--min-nodes", type=int, default=DEFAULT_MIN_NODES)
    dry.add_argument("--baseline", default="", help="ratchet baseline JSON")
    dry.set_defaults(func=cmd_dry)

    arch = commands.add_parser("arch", help="dependency rule and dependency cycles")
    add_source_options(arch)
    arch.add_argument("--policy", default="design/policy.json", help="layer policy")
    arch.set_defaults(func=cmd_arch)

    ratchet = commands.add_parser("ratchet", help="anti-tampering guard")
    ratchet.add_argument(
        "--root",
        default=argparse.SUPPRESS,
        help="checkout root used for git queries (default: current directory)",
    )
    ratchet.add_argument(
        "--base", default="", help="base revision (default: origin/main)"
    )
    ratchet.set_defaults(func=cmd_ratchet)

    everything = commands.add_parser("all", help="arch, crap, and dry in one pass")
    add_source_options(everything)
    everything.add_argument("--threshold", type=float, default=DEFAULT_CRAP)
    everything.add_argument("--max-complexity", type=int, default=DEFAULT_CRAP)
    everything.add_argument("--dry-threshold", type=float, default=DEFAULT_DRY)
    everything.add_argument("--lcov", default="")
    everything.add_argument("--no-coverage", action="store_true")
    everything.add_argument("--baseline", default="")
    everything.add_argument("--policy", default="design/policy.json")
    everything.set_defaults(func=cmd_all)
    return parser


def cmd_all(args: argparse.Namespace) -> int:
    """Run the architecture, CRAP, and DRY gates over the same selection."""
    source = args.source_root
    code = cmd_arch(
        argparse.Namespace(
            root=args.root,
            source_root=source,
            changed=args.changed,
            policy=args.policy,
        )
    )
    code |= cmd_crap(
        argparse.Namespace(
            root=args.root,
            source_root=source,
            changed=args.changed,
            threshold=args.threshold,
            max_complexity=args.max_complexity,
            lcov=args.lcov,
            no_coverage=args.no_coverage,
            baseline=args.baseline,
            strict_changed=True,
        )
    )
    code |= cmd_dry(
        argparse.Namespace(
            root=args.root,
            source_root=source,
            changed=args.changed,
            threshold=args.dry_threshold,
            min_lines=DEFAULT_MIN_LINES,
            min_nodes=DEFAULT_MIN_NODES,
            baseline=args.baseline,
        )
    )
    return code


def main(argv: list[str] | None = None) -> int:
    """Run the gate and return an exit status."""
    args = build_parser().parse_args(argv)
    if getattr(args, "source_root", None) is None:
        args.source_root = ["."]
    try:
        return int(args.func(args))
    except GateError as error:
        print(f"quality_gate: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError) as error:
        print(f"quality_gate: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
'''


@dataclass(frozen=True)
class Facts:
    """Everything the generated files need to know about this project."""

    project_name: str
    project: Path
    target: Path
    source_args: str
    coverage_source: str
    unit: str
    features: str
    specs: str
    acceptance: str
    policy: str
    baseline: str
    thresholds: dict[str, float]
    owner: str
    include_gate: bool


@dataclass
class PlannedFile:
    """One file the export intends to produce."""

    path: Path
    label: str
    kind: str
    content: str
    executable: bool = False
    status: str = ""
    reason: str = ""
    payload: dict[str, str] = field(default_factory=dict)


def _render(template: str, replacements: dict[str, str]) -> str:
    """Substitute ``@@TOKEN@@`` placeholders in one template."""
    text = template
    for token, value in replacements.items():
        text = text.replace(f"@@{token}@@", value)
    return text


def thresholds(config: dict) -> dict[str, float]:
    """The CRAP, DRY, and size budgets this project actually uses."""
    values = dict(DEFAULT_THRESHOLDS)
    configured = config.get("thresholds") or {}
    for key in values:
        value = configured.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            values[key] = float(value)
    return values


def _number(value: float) -> str:
    """Render a budget the way a Makefile and a document both read it."""
    return f"{value:g}"


def _acceptance(project: Path, entry: dict, features: str) -> str:
    """A neutral, complete acceptance command, interpreter included."""
    consequent = Path(features).parent / "acceptance" / "run_acceptance.py"
    if (project / consequent).is_file():
        return f"$(PY) {_project_relative(project / consequent, project)}"
    declared = entry.get("acceptance_command")
    if isinstance(declared, str) and declared.strip():
        cleaned = _neutral_command(declared, project)
        if cleaned is not None:
            return cleaned
    return f"$(PY) {_locate(project, [DEFAULT_ACCEPTANCE], DEFAULT_ACCEPTANCE)}"


def _neutral_command(command: str, project: Path) -> str | None:
    """Keep a declared command only when it is brand-free and project-relative."""
    try:
        parts = shlex.split(command)
    except ValueError:
        return None
    while parts and "=" in parts[0] and not parts[0].startswith("-"):
        parts.pop(0)
    if not parts:
        return None
    if any(_leak(part) for part in parts):
        return None
    rewritten: list[str] = []
    for part in parts:
        absolute = Path(part).expanduser()
        if not absolute.is_absolute():
            rewritten.append(part)
            continue
        try:
            rewritten.append(
                absolute.resolve().relative_to(project.resolve()).as_posix()
            )
        except ValueError:
            return None
    if rewritten[0] in {"python3", "python"}:
        rewritten[0] = "$(PY)"
    return " ".join(rewritten)


def _leak(text: str) -> str:
    """The first branding token in *text*, or an empty string."""
    lowered = text.lower()
    for token in FORBIDDEN:
        if token.lower() in lowered:
            return token
    return ""


def _source_roots(entry: dict) -> list[str]:
    """The project's declared Python source roots, as project-relative paths."""
    declared = entry.get("source_roots") or []
    roots = [str(item).strip() for item in declared if str(item).strip()]
    return roots or ["."]


def _locate(
    project: Path,
    candidates: list[str],
    fallback: str,
    *,
    directory: bool = False,
) -> str:
    """Pick the first candidate that exists, rendered relative to the project.

    The export target may be a staging directory, but the generated files are
    meant to be committed at the project root, so that root — never the
    operator's layout — is the frame every written path uses.
    """
    for name in candidates:
        if not name:
            continue
        found = project / name
        if found.is_dir() if directory else found.is_file():
            return _project_relative(found, project)
    return fallback


def _project_relative(path: Path, project: Path) -> str:
    """Render *path* relative to the project root, as POSIX.

    Generated files are meant to be committed at the project root, so every
    path they spell is relative to that root — never to wherever the operator
    happened to run the export from, and never an absolute host path.
    """
    resolved = path.resolve()
    root = project.resolve()
    try:
        return resolved.relative_to(root).as_posix()
    except ValueError as error:
        raise packconfig.ConfigError(
            f"{path} is outside the project root {root}; the exported contract "
            "can only describe paths inside the project it belongs to"
        ) from error


def build_facts(
    project_name: str,
    entry: dict,
    project: Path,
    target: Path,
    config: dict,
    *,
    include_gate: bool,
    owner: str,
) -> Facts:
    """Collect the derived paths and budgets for every generated file."""
    roots = _project_roots(_source_roots(entry), project)
    design_root = _project_roots([str(entry.get("design_root") or "design")], project)[
        0
    ]
    declared_features = str(entry.get("features") or "tests/features")
    features = _locate(project, [declared_features], declared_features, directory=True)
    unit = _locate(
        project,
        [str(entry.get("unit_paths") or "")],
        DEFAULT_UNIT,
        directory=True,
    )
    specs = (
        Path(str(entry.get("docs_root") or "docs").strip("/")) / "specs"
    ).as_posix()
    design_prefix = "" if design_root == "." else f"{design_root}/"
    policy = _locate(
        project,
        [str(entry.get("policy_file") or ""), f"{design_prefix}policy.json"],
        f"{design_prefix}policy.json",
    )
    baseline = _locate(
        project,
        [str(entry.get("baseline_file") or ""), f"{design_prefix}baseline.json"],
        f"{design_prefix}baseline.json",
    )
    return Facts(
        project_name=project_name,
        project=project,
        target=target,
        source_args=" ".join(f"--source-root {root}" for root in roots),
        coverage_source=_coverage_source(roots),
        unit=unit,
        features=features,
        specs=specs,
        acceptance=_acceptance(project, entry, features),
        policy=policy,
        baseline=baseline,
        thresholds=thresholds(config),
        owner=owner,
        include_gate=include_gate,
    )


def _project_roots(roots: list[str], project: Path) -> list[str]:
    """Normalise declared source roots to clean, project-relative POSIX paths."""
    normalised: list[str] = []
    for root in roots:
        candidate = Path(root)
        if candidate.is_absolute():
            candidate = Path(_project_relative(candidate, project))
        cleaned = Path(os.path.normpath(candidate.as_posix())).as_posix()
        normalised.append("." if cleaned in {"", "."} else cleaned.lstrip("./") or ".")
    return normalised


def _coverage_source(roots: list[str]) -> str:
    """The path list `coverage --source` wants: commas, never a stray dot."""
    usable = [root for root in roots if root not in {"", "."}]
    return ",".join(usable) if usable else "."


def _replacements(facts: Facts) -> dict[str, str]:
    """The placeholder values shared by the generated documents."""
    budgets = facts.thresholds
    return {
        "MARKER": MARKER,
        "CRAP": _number(budgets["crap"]),
        "DRY": _number(budgets["dry"]),
        "MIN_LINES": str(int(budgets["min_lines"])),
        "MIN_NODES": str(int(budgets["min_nodes"])),
        "UNIT": facts.unit,
        "FEATURES": facts.features,
        "SPECS": f"{facts.specs}/",
        "POLICY": facts.policy,
        "BASELINE": facts.baseline,
        "ACCEPTANCE": facts.acceptance,
        "SOURCE_ARGS": facts.source_args,
        "COVERAGE_SOURCE": facts.coverage_source,
        "OWNER": facts.owner,
        "ARCH_ENTRY": (
            "python3 scripts/quality_gate.py arch "
            f"{facts.source_args} --policy {facts.policy} --changed"
        ),
    }


def quality_gate_script(facts: Facts) -> str:
    """The standalone gate, stamped with this project's real budgets."""
    return _render(QUALITY_GATE_TEMPLATE, _replacements(facts))


def planned_files(facts: Facts) -> list[PlannedFile]:
    """Every file this export writes, in a stable order."""
    values = _replacements(facts)
    plan = [
        PlannedFile(
            path=facts.target / "AGENTS.md",
            label="AGENTS.md",
            kind="write",
            content=_render(AGENTS_MD, values),
        ),
        PlannedFile(
            path=facts.target / "CLAUDE.md",
            label="CLAUDE.md",
            kind="write",
            content=_render(CLAUDE_MD, values),
        ),
        PlannedFile(
            path=facts.target / "Makefile",
            label="Makefile",
            kind="block",
            content=_render(MAKEFILE_BLOCK, values),
        ),
        PlannedFile(
            path=facts.target / ".pre-commit-config.yaml",
            label=".pre-commit-config.yaml",
            kind="write",
            content=_render(PRECOMMIT_YAML, values),
        ),
        PlannedFile(
            path=facts.target / ".githooks" / "pre-push",
            label=".githooks/pre-push",
            kind="write",
            content=_render(PRE_PUSH, values),
            executable=True,
        ),
        PlannedFile(
            path=facts.target / "CODEOWNERS",
            label="CODEOWNERS",
            kind="write",
            content=_render(CODEOWNERS, values),
        ),
    ]
    if facts.include_gate:
        plan.append(
            PlannedFile(
                path=facts.target / "scripts" / "quality_gate.py",
                label="scripts/quality_gate.py",
                kind="write",
                content=quality_gate_script(facts),
                executable=True,
            )
        )
    return plan


def merged_text(original: str, block: str) -> str:
    """Put *block* into *original*, replacing a previous fenced block in place."""
    if BLOCK_BEGIN in original and BLOCK_END in original:
        head, _, rest = original.partition(BLOCK_BEGIN)
        _, _, tail = rest.partition(BLOCK_END)
        suffix = tail.split("\n", 1)[1] if "\n" in tail else ""
        return head + block + suffix
    if not original.strip():
        return block
    body = original if original.endswith("\n") else original + "\n"
    return body + "\n" + block


def classify(item: PlannedFile) -> PlannedFile:
    """Decide whether this file is created, updated, unchanged, or skipped."""
    path = item.path
    exists = path.is_file()
    if item.kind == "block":
        original = path.read_text(encoding="utf-8") if exists else ""
        result = merged_text(original, item.content)
        item.payload["text"] = result
        if not exists:
            item.status = "created"
        elif result == original:
            item.status = "unchanged"
        else:
            item.status = "updated"
        return item
    item.payload["text"] = item.content
    if not exists:
        item.status = "created"
        return item
    current = path.read_text(encoding="utf-8")
    if current == item.content:
        item.status = "unchanged"
    elif MARKER in current:
        item.status = "updated"
    else:
        item.status = "skipped"
        item.reason = "exists and was not generated by this export"
    return item


def _write(item: PlannedFile) -> None:
    """Write one planned file, creating its parents and setting its mode."""
    item.path.parent.mkdir(parents=True, exist_ok=True)
    item.path.write_text(item.payload["text"], encoding="utf-8")
    if item.executable:
        mode = item.path.stat().st_mode
        item.path.chmod(mode | 0o111)


def _size(text: str) -> str:
    """A short, readable size for a report line."""
    length = len(text.encode("utf-8"))
    if length < 1024:
        return f"{length} B"
    return f"{length / 1024:.1f} KiB"


def _leaks(items: list[PlannedFile]) -> list[str]:
    """Every branding leak in the generated content, with where it was found."""
    found: list[str] = []
    for item in items:
        text = item.payload.get("text", item.content)
        token = _leak(text)
        if token:
            found.append(f"{item.label}: {token!r}")
        for line_number, line in enumerate(text.splitlines(), start=1):
            token = _leak(line)
            if token:
                found.append(
                    f"{item.label}:{line_number}: {token!r} — {line.strip()[:70]}"
                )
    return sorted(set(found))


HOME_PATH = re.compile(r"(^|[\s`'\"=(:])/home/")
WINDOWS_PATH = re.compile(r"^[A-Za-z]:[\\/]|\\\\[A-Za-z0-9_.-]+\\")


def _absolute_leaks(items: list[PlannedFile], facts: Facts) -> list[str]:
    """No generated file may name where the operator's checkout happens to sit.

    The export is handed to another teammate's clone, so an absolute path would
    be wrong there and would leak a home directory into a tracked repository —
    the same leak class the harness's own hygiene rule bans. Paths are built
    project-relative by construction; this guard is the proof.
    """
    prefixes = {
        str(facts.project.resolve()): "the project root",
        str(PACK): "the harness checkout",
        str(Path.home()): "the home directory",
    }
    found: list[str] = []
    for item in items:
        text = item.payload.get("text", item.content)
        for line_number, line in enumerate(text.splitlines(), start=1):
            where = f"{item.label}:{line_number}"
            for prefix, label in prefixes.items():
                if len(prefix) > 1 and prefix in line:
                    found.append(
                        f"{where}: absolute path to {label}: {line.strip()[:70]}"
                    )
            if HOME_PATH.search(line):
                found.append(f"{where}: home directory path: {line.strip()[:70]}")
            if WINDOWS_PATH.search(line):
                found.append(f"{where}: absolute path: {line.strip()[:70]}")
    return sorted(set(found))


def _forbidden_ci(target: Path, created: list[str]) -> list[str]:
    """Paths this export must never produce, whether or not they exist."""
    return [path for path in created if path in CI_PATHS or path.startswith(".github/")]


def execute(items: list[PlannedFile], *, dry_run: bool) -> list[PlannedFile]:
    """Classify every planned file and write the ones that changed."""
    results = [classify(item) for item in items]
    if dry_run:
        return results
    for item in results:
        if item.status in {"created", "updated"}:
            _write(item)
    return results


def _report_text(facts: Facts, results: list[PlannedFile], *, dry_run: bool) -> str:
    """The human-readable export report."""
    header = (
        f"export-contract: project={facts.project_name} "
        f"target={facts.target} mode={'dry-run' if dry_run else 'write'}"
    )
    lines = [header]
    for item in results:
        text = item.payload.get("text", item.content)
        suffix = f" — {item.reason}" if item.reason else ""
        lines.append(f"  {item.status:<10} {item.label} ({_size(text)}){suffix}")
    counts: dict[str, int] = {}
    for item in results:
        counts[item.status] = counts.get(item.status, 0) + 1
    summary = ", ".join(f"{counts[key]} {key}" for key in sorted(counts))
    lines.append(f"{len(results)} file(s): {summary}")
    if not facts.include_gate:
        lines.append(
            "note: scripts/quality_gate.py was not included; re-run with the "
            "standalone gate so make targets and hooks can run."
        )
    if facts.target.resolve() != facts.project.resolve():
        lines.append(
            f"note: paths are relative to the project root ({facts.project}), not "
            "to --target; commit these files at the project root."
        )
    lines.append(
        "note: no CI configuration is created — enforcement is local hooks, "
        "pre-commit, and CODEOWNERS review."
    )
    if not dry_run:
        lines.append("next: run `make install-hooks` once per clone.")
    return "\n".join(lines)


def _report_json(facts: Facts, results: list[PlannedFile], *, dry_run: bool) -> str:
    """The machine-readable export report."""
    counts: dict[str, int] = {}
    for item in results:
        counts[item.status] = counts.get(item.status, 0) + 1
    payload = {
        "project": facts.project_name,
        "target": str(facts.target),
        "dry_run": dry_run,
        "include_standalone_gate": facts.include_gate,
        "thresholds": facts.thresholds,
        "counts": counts,
        "files": [
            {
                "path": item.label,
                "kind": item.kind,
                "status": item.status,
                "bytes": len(item.payload.get("text", item.content).encode("utf-8")),
                "reason": item.reason,
            }
            for item in results
        ],
        "branding_leaks": _leaks(results),
        "absolute_path_leaks": _absolute_leaks(results, facts),
        "paths_relative_to": "project_root",
        "ci_files_created": _forbidden_ci(
            facts.target, [item.label for item in results]
        ),
    }
    return json.dumps(payload, indent=2)


def _resolve(args: argparse.Namespace, config: dict) -> tuple[str, dict, Path]:
    """Resolve the selected project, its config entry, and the export target."""
    if args.project:
        os.environ[config.get("selector_env", "PACK_PROJECT")] = args.project
    name, _ = packconfig.select(config, pack=PACK)
    entry = config["projects"][name]
    project = (PACK / str(entry["project_root"])).resolve()
    if not project.is_dir():
        raise packconfig.ConfigError(f"project tree not found: {project}")
    target = Path(args.target).expanduser().resolve() if args.target else project
    return name, entry, target


def main(argv: list[str] | None = None) -> int:
    """Export the contract and return an exit status."""
    parser = argparse.ArgumentParser(
        prog="export-contract",
        description=(
            "Write the repo-native quality contract (AGENTS.md, Makefile, hooks, "
            "CODEOWNERS) into a project checkout."
        ),
    )
    parser.add_argument("--project", default="", help="project name to export for")
    parser.add_argument(
        "--target",
        default="",
        help="directory to write into (default: the resolved project root)",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="print the plan and write nothing"
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="allow writing into a sidecar-mode project repo",
    )
    parser.add_argument(
        "--include-standalone-gate",
        action="store_true",
        help="also write scripts/quality_gate.py, the dependency-free gate",
    )
    parser.add_argument("--json", action="store_true", help="print the report as JSON")
    parser.add_argument(
        "--owner",
        default="@architecture-reviewers",
        help="CODEOWNERS owner for the contract files",
    )
    args = parser.parse_args(argv)

    try:
        config = packconfig.load(PACK)
        name, entry, target = _resolve(args, config)
    except packconfig.ConfigError as error:
        print(f"export-contract: {error}", file=sys.stderr)
        return 1

    sidecar_root = str(entry.get("sidecar_root") or "").strip()
    if sidecar_root and not args.force:
        project = (PACK / str(entry["project_root"])).resolve()
        if target == project or project in target.parents:
            print(
                f"export-contract: refused — project '{name}' is in sidecar mode "
                f"(sidecar_root={sidecar_root}); do not export "
                "AGENTS.md/Makefile/CODEOWNERS/hooks into the sidecar-mode repo "
                "(pass --force to override)",
                file=sys.stderr,
            )
            return 1

    facts = build_facts(
        name,
        entry,
        (PACK / str(entry["project_root"])).resolve(),
        target,
        config,
        include_gate=args.include_standalone_gate,
        owner=args.owner,
    )
    items = planned_files(facts)
    results = [classify(item) for item in items]
    leaks = _leaks(results)
    if leaks:
        print(
            "export-contract: refusing to write branded content:\n  "
            + "\n  ".join(leaks),
            file=sys.stderr,
        )
        return 1
    absolute = _absolute_leaks(results, facts)
    if absolute:
        print(
            "export-contract: refusing to write absolute host paths — generated "
            "files must be portable to another clone:\n  " + "\n  ".join(absolute),
            file=sys.stderr,
        )
        return 1
    ci = _forbidden_ci(target, [item.label for item in results])
    if ci:
        print(
            f"export-contract: refusing to create CI configuration: {', '.join(ci)}",
            file=sys.stderr,
        )
        return 1
    if not args.dry_run:
        target.mkdir(parents=True, exist_ok=True)
        for item in results:
            if item.status in {"created", "updated"}:
                _write(item)

    print(
        _report_json(facts, results, dry_run=args.dry_run)
        if args.json
        else _report_text(facts, results, dry_run=args.dry_run)
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
