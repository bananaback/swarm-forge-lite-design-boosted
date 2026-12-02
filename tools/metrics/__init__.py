"""Pure-Python stdlib code quality metrics (CRAP and DRY).

Zero external dependencies: uses Python 3.11+ ``ast`` and stdlib only.
"""

from __future__ import annotations

import ast
import os
import subprocess
from pathlib import Path

SKIP_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".idea",
        ".venv",
        "venv",
        "node_modules",
        "vendor",
        "target",
        "dist",
        "build",
        "out",
        "coverage",
        ".metrics",
        "testdata",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
    }
)

TEST_DIRS = frozenset({"test", "tests", "spec", "specs", "__tests__"})


class GitError(Exception):
    """Raised when git cannot inspect the working tree."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def is_test_file(path: Path) -> bool:
    """Return True if *path* (ideally relative to a source root) is a test file."""
    name = path.name
    if name == "conftest.py":
        return True
    if name.endswith("_test.py") or (name.startswith("test_") and name.endswith(".py")):
        return True
    return any(part in TEST_DIRS for part in path.parts)


def iter_python_files(roots: list[Path]) -> list[Path]:
    """Walk *roots* and return sorted unique non-test Python files."""
    files: set[Path] = set()
    for root in roots:
        if not root.exists():
            continue
        if root.is_file():
            if root.suffix == ".py":
                files.add(root.resolve())
            continue
        root_resolved = root.resolve()
        for dirpath, dirnames, filenames in os.walk(root_resolved):
            dirnames[:] = [
                name
                for name in dirnames
                if name not in SKIP_DIRS and name not in TEST_DIRS
            ]
            for name in filenames:
                if not name.endswith(".py"):
                    continue
                candidate = (Path(dirpath) / name).resolve()
                rel = candidate.relative_to(root_resolved)
                if not is_test_file(rel):
                    files.add(candidate)
    return sorted(files, key=lambda p: p.as_posix())


def resolve_user_path(raw: str, project_root: Path) -> Path:
    """Resolve an option path: absolute, CWD-relative if it exists, else relative to *project_root*."""
    candidate = Path(raw)
    if candidate.is_absolute():
        return candidate.resolve()
    cwd_candidate = candidate.resolve()
    if cwd_candidate.exists():
        return cwd_candidate
    return (project_root / candidate).resolve()


def _git_bytes(anchor: Path, *args: str) -> bytes:
    result = subprocess.run(
        ["git", "-C", os.fspath(anchor), *args],
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        msg = os.fsdecode(result.stderr).strip() or "git status failed"
        raise GitError(result.returncode, msg)
    return result.stdout


def changed_python_files(
    anchors: list[Path], include_tests: bool = False
) -> list[Path]:
    """Discover added/modified Python files via ``git -C <anchor>``."""
    found: set[Path] = set()
    for anchor in anchors:
        anchor_resolved = anchor.resolve()
        if not anchor_resolved.exists():
            continue
        top_raw = _git_bytes(anchor_resolved, "rev-parse", "--show-toplevel")
        toplevel = Path(os.fsdecode(top_raw).strip()).resolve()
        status_raw = _git_bytes(
            anchor_resolved,
            "status",
            "--porcelain",
            "-z",
            "--no-renames",
            "--untracked-files=all",
            "--",
            ".",
        )
        for entry in status_raw.split(b"\0"):
            if len(entry) <= 3:
                continue
            rel_str = os.fsdecode(entry[3:])
            candidate = (toplevel / rel_str).resolve()
            if not candidate.is_file() or candidate.suffix != ".py":
                continue
            if not candidate.is_relative_to(anchor_resolved):
                continue
            rel = candidate.relative_to(anchor_resolved)
            if not SKIP_DIRS.isdisjoint(rel.parts):
                continue
            if not include_tests and is_test_file(rel):
                continue
            found.add(candidate)
    return sorted(found, key=lambda p: p.as_posix())


def strip_docstring(body: list[ast.stmt]) -> list[ast.stmt]:
    """Return *body* without its leading string-literal docstring statement."""
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        return body[1:]
    return body


def decorator_name(dec: ast.expr) -> str:
    """Extract the terminal attribute or identifier name of a decorator expression."""
    node = dec.func if isinstance(dec, ast.Call) else dec
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def is_protocol_class(cls: ast.ClassDef) -> bool:
    """Return True if *cls* inherits directly from ``Protocol``."""
    for base in cls.bases:
        target = base.value if isinstance(base, ast.Subscript) else base
        if isinstance(target, ast.Name) and target.id == "Protocol":
            return True
        if isinstance(target, ast.Attribute) and target.attr == "Protocol":
            return True
    return False


def is_not_implemented_raise(stmt: ast.stmt) -> bool:
    """Return True if *stmt* is ``raise NotImplementedError`` or ``raise NotImplementedError(...)``."""
    if not isinstance(stmt, ast.Raise) or stmt.exc is None:
        return False
    exc = stmt.exc.func if isinstance(stmt.exc, ast.Call) else stmt.exc
    if isinstance(exc, ast.Name):
        return exc.id == "NotImplementedError"
    if isinstance(exc, ast.Attribute):
        return exc.attr == "NotImplementedError"
    return False


def is_stub_body(body: list[ast.stmt]) -> bool:
    """Return True if *body* has only docstring, ``...``, ``pass``, or ``raise NotImplementedError``."""
    stmts = strip_docstring(body)
    if not stmts:
        return True
    if len(stmts) != 1:
        return False
    stmt = stmts[0]
    if isinstance(stmt, ast.Pass):
        return True
    if (
        isinstance(stmt, ast.Expr)
        and isinstance(stmt.value, ast.Constant)
        and stmt.value.value is Ellipsis
    ):
        return True
    return is_not_implemented_raise(stmt)


def is_abstract_or_stub(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    in_protocol: bool = False,
) -> bool:
    """Return True for ``Protocol`` methods, ``@abstractmethod``, ``@overload``, and stub bodies."""
    for dec in fn.decorator_list:
        if decorator_name(dec) in {"abstractmethod", "overload"}:
            return True
    if in_protocol:
        return True
    return is_stub_body(fn.body)


def relative_to_sources(
    file: Path,
    source_roots: list[Path],
    fallback_root: Path,
) -> tuple[str, Path | None]:
    """Return ``(display_path, matching_source_root)`` for *file*."""
    resolved = file.resolve()
    matching = [sr for sr in source_roots if resolved.is_relative_to(sr)]
    if matching:
        best = max(matching, key=lambda sr: len(sr.parts))
        return resolved.relative_to(best).as_posix(), best
    if resolved.is_relative_to(fallback_root):
        return resolved.relative_to(fallback_root).as_posix(), None
    return resolved.as_posix(), None
