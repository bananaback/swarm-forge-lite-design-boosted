"""Pure-stdlib native C/C++/CUDA/GStreamer verification helpers."""

from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path

NATIVE_EXTENSIONS = frozenset(
    {".c", ".cc", ".cpp", ".cxx", ".cu", ".cuh", ".h", ".hpp", ".hh", ".hxx"}
)
NATIVE_FILENAMES = frozenset(
    {"CMakeLists.txt", "Makefile", "GNUmakefile", "meson.build"}
)
LOCAL_NATIVE_TOOLS = (
    "gcc",
    "g++",
    "clang++",
    "clang-tidy",
    "clang-format",
    "cppcheck",
    "cmake",
    "ninja",
    "gdb",
    "valgrind",
    "bear",
    "nm",
    "ldd",
)


class NativeError(RuntimeError):
    """Raised when a native verification operation fails preconditions."""


def has_native_paths(paths: Iterable[str | os.PathLike[str]]) -> bool:
    """Return True if any path looks like a native C/C++/CUDA/build file."""
    for raw in paths:
        text = os.fspath(raw).strip()
        if not text:
            continue
        p = Path(text.replace("\\", "/"))
        if p.name in NATIVE_FILENAMES:
            return True
        if p.suffix.lower() in NATIVE_EXTENSIONS:
            return True
    return False


__all__ = [
    "LOCAL_NATIVE_TOOLS",
    "NATIVE_EXTENSIONS",
    "NATIVE_FILENAMES",
    "NativeError",
    "has_native_paths",
]
