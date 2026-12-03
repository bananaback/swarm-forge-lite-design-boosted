"""Pure-stdlib static analyzer for C++ / CUDA / GStreamer / NVBuf media code."""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from pathlib import Path

from . import NATIVE_EXTENSIONS, NativeError

SKIP_DIRS = frozenset({".git", "build", "node_modules", "__pycache__"})

_IGNORE_RE = re.compile(r"sf-native:\s*ignore\b(.*)$")
_CUDA_DEVICE_SYNC_RE = re.compile(r"\bcudaDeviceSynchronize\s*\(")
_CUDA_MEMCPY_RE = re.compile(r"\bcudaMemcpy\s*\(")
_KERNEL_LAUNCH_RE = re.compile(r"<<<")
_KERNEL_END_RE = re.compile(r">>>")
_CUDA_ERR_CHECK_RE = re.compile(r"\b(?:cudaGetLastError|cudaPeekAtLastError)\b")
_NVBUF_MAP_RE = re.compile(r"\bNvBufSurfaceMap\s*\(")
_NVBUF_UNMAP_RE = re.compile(r"\bNvBufSurfaceUnMap\s*\(")
_GST_MAP_RE = re.compile(r"\bgst_buffer_map\s*\(")
_GST_UNMAP_RE = re.compile(r"\bgst_buffer_unmap\s*\(")
_DGPU_MEM_RE = re.compile(r"\bNVBUF_MEM_CUDA_DEVICE\b")
_TOKEN_RE = re.compile(r'"C"|[A-Za-z_][A-Za-z0-9_]*|[{}();]|\S')


def _parse_ignore_comment(comment_text: str) -> set[str]:
    """Extract suppressed rule IDs (or ``'*'`` for all) from a comment."""
    match = _IGNORE_RE.search(comment_text)
    if not match:
        return set()
    tail = match.group(1).strip()
    if not tail:
        return {"*"}
    for stop in ("--", "#", "(", ";", "*/"):
        if stop in tail:
            tail = tail.split(stop, 1)[0].strip()
    if not tail:
        return {"*"}
    tokens = [
        tok
        for tok in re.split(r"[\s,]+", tail)
        if tok and re.fullmatch(r"[a-z][a-z0-9-]*", tok)
    ]
    return set(tokens) if tokens else {"*"}


def _is_ident_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def _prev_non_ws_token(text: str, idx: int) -> str:
    j = idx - 1
    while j >= 0 and text[j].isspace():
        j -= 1
    end = j + 1
    while j >= 0 and _is_ident_char(text[j]):
        j -= 1
    return text[j + 1 : end]


def _scrub_source(text: str) -> tuple[list[str], dict[int, set[str]]]:
    """Strip comments and string/char literals while preserving exact line numbers."""
    out: list[str] = []
    suppressions: dict[int, set[str]] = {}
    n = len(text)
    i = 0
    line = 1

    def add_suppression(target_line: int, comment: str) -> None:
        rules = _parse_ignore_comment(comment)
        if rules:
            suppressions.setdefault(target_line, set()).update(rules)

    while i < n:
        ch = text[i]
        if ch == "\n":
            out.append("\n")
            line += 1
            i += 1
            continue

        # Line comment: // ...
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            start = i
            while i < n and text[i] != "\n":
                out.append(" ")
                i += 1
            add_suppression(line, text[start:i])
            continue

        # Block comment: /* ... */
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            start = i
            start_line = line
            out.append("  ")
            i += 2
            while i < n:
                if text[i] == "*" and i + 1 < n and text[i + 1] == "/":
                    out.append("  ")
                    i += 2
                    break
                if text[i] == "\n":
                    out.append("\n")
                    line += 1
                else:
                    out.append(" ")
                i += 1
            add_suppression(start_line, text[start:i])
            continue

        # C++ raw string literal: R"delim(...)delim"
        if (
            ch == "R"
            and i + 1 < n
            and text[i + 1] == '"'
            and (i == 0 or not _is_ident_char(text[i - 1]))
        ):
            delim_end = text.find("(", i + 2)
            if delim_end != -1 and delim_end - (i + 2) <= 16:
                delim = text[i + 2 : delim_end]
                if not any(c.isspace() or c in ")\\" for c in delim):
                    closer = f'){delim}"'
                    out.extend(" " * (delim_end + 1 - i))
                    i = delim_end + 1
                    while i < n:
                        if text.startswith(closer, i):
                            out.extend(" " * len(closer))
                            i += len(closer)
                            break
                        if text[i] == "\n":
                            out.append("\n")
                            line += 1
                        else:
                            out.append(" ")
                        i += 1
                    continue

        # Normal string literal: "..."
        if ch == '"':
            j = i + 1
            buf = ['"']
            closed = False
            while j < n:
                c = text[j]
                if c == "\\" and j + 1 < n:
                    if text[j + 1] == "\n":
                        buf.append(" \n")
                        line += 1
                    else:
                        buf.append("  ")
                    j += 2
                    continue
                if c == '"':
                    buf.append('"')
                    j += 1
                    closed = True
                    break
                if c == "\n":
                    buf.append("\n")
                    line += 1
                else:
                    buf.append(" ")
                j += 1
            raw_lit = text[i:j]
            if closed and raw_lit == '"C"' and _prev_non_ws_token(text, i) == "extern":
                out.append('"C"')
            else:
                out.extend(buf)
            i = j
            continue

        # Char literal: '...'
        if ch == "'":
            out.append("'")
            i += 1
            while i < n:
                c = text[i]
                if c == "\\" and i + 1 < n:
                    if text[i + 1] == "\n":
                        out.append(" \n")
                        line += 1
                    else:
                        out.append("  ")
                    i += 2
                    continue
                if c == "'":
                    out.append("'")
                    i += 1
                    break
                if c == "\n":
                    out.append("\n")
                    line += 1
                else:
                    out.append(" ")
                i += 1
            continue

        out.append(ch)
        i += 1

    scrubbed = "".join(out)
    return scrubbed.splitlines(), suppressions


def _is_suppressed(suppressions: dict[int, set[str]], line_no: int, rule: str) -> bool:
    rules = suppressions.get(line_no)
    return bool(rules and ("*" in rules or rule in rules))


def _finding(
    file: str, line: int, rule: str, severity: str, message: str, remedy: str
) -> dict:
    return {
        "file": file,
        "line": line,
        "rule": rule,
        "severity": severity,
        "message": message,
        "remedy": remedy,
    }


def _check_extern_c_throws(
    lines: list[str],
    suppressions: dict[int, set[str]],
    file: str,
) -> list[dict]:
    tokens: list[tuple[int, str]] = []
    for idx, line_text in enumerate(lines, start=1):
        for match in _TOKEN_RE.finditer(line_text):
            tokens.append((idx, match.group(0)))

    findings: list[dict] = []
    brace_depth = 0
    paren_depth = 0
    extern_c_depths: list[int] = []
    try_depths: list[int] = []
    pending_extern_c = False
    pending_try = False

    i = 0
    n = len(tokens)
    while i < n:
        line_no, tok = tokens[i]
        if tok == "extern" and i + 1 < n and tokens[i + 1][1] == '"C"':
            pending_extern_c = True
            pending_try = False
            i += 2
            continue

        if tok == "try":
            pending_try = True
            i += 1
            continue

        if tok == "(":
            paren_depth += 1
            pending_try = False
        elif tok == ")":
            paren_depth = max(0, paren_depth - 1)
            pending_try = False
        elif tok == "{":
            brace_depth += 1
            if pending_extern_c and paren_depth == 0:
                extern_c_depths.append(brace_depth)
                pending_extern_c = False
            if pending_try:
                try_depths.append(brace_depth)
                pending_try = False
        elif tok == "}":
            pending_try = False
            while extern_c_depths and extern_c_depths[-1] == brace_depth:
                extern_c_depths.pop()
            while try_depths and try_depths[-1] == brace_depth:
                try_depths.pop()
            brace_depth = max(0, brace_depth - 1)
        elif tok == ";":
            pending_try = False
            if pending_extern_c and paren_depth == 0:
                pending_extern_c = False
        elif tok == "throw":
            pending_try = False
            is_empty_spec = (
                i + 2 < n and tokens[i + 1][1] == "(" and tokens[i + 2][1] == ")"
            )
            if (
                not is_empty_spec
                and extern_c_depths
                and not try_depths
                and not _is_suppressed(suppressions, line_no, "extern-c-throw")
            ):
                findings.append(
                    _finding(
                        file,
                        line_no,
                        "extern-c-throw",
                        "error",
                        'Uncaught `throw` inside extern "C" linkage boundary causes undefined behavior',
                        "Wrap the body in `try { ... } catch (...)` and return a C error code.",
                    )
                )
        else:
            pending_try = False
        i += 1

    return findings


def _check_unbalanced_pair(
    lines: list[str],
    suppressions: dict[int, set[str]],
    file: str,
    *,
    rule: str,
    map_re: re.Pattern[str],
    unmap_re: re.Pattern[str],
    map_name: str,
    unmap_name: str,
    remedy: str,
) -> list[dict]:
    map_lines: list[int] = []
    unmap_count = 0
    for idx, line_text in enumerate(lines, start=1):
        for _ in map_re.finditer(line_text):
            if not _is_suppressed(suppressions, idx, rule):
                map_lines.append(idx)
        unmap_count += len(unmap_re.findall(line_text))
    if len(map_lines) > unmap_count:
        return [
            _finding(
                file,
                map_lines[-1],
                rule,
                "error",
                f"Unbalanced {map_name} ({len(map_lines)} map vs {unmap_count} {unmap_name})",
                remedy,
            )
        ]
    return []


def audit_text(
    text: str,
    *,
    file: str = "<memory>",
    embedded: bool = False,
    arch: str = "",
) -> list[dict]:
    """Analyze a single source string and return finding dictionaries."""
    lines, suppressions = _scrub_source(text)
    arch_low = arch.strip().lower()
    is_embedded = embedded or arch_low.startswith(("sm_87", "jetson"))

    findings: list[dict] = []
    for idx, line_text in enumerate(lines):
        line_no = idx + 1
        if _CUDA_DEVICE_SYNC_RE.search(line_text) and not _is_suppressed(
            suppressions, line_no, "cuda-device-sync"
        ):
            findings.append(
                _finding(
                    file,
                    line_no,
                    "cuda-device-sync",
                    "error",
                    "Blocking cudaDeviceSynchronize() stalls all host threads and streams",
                    "Use async `cudaStreamSynchronize(stream)` or CUDA event synchronization.",
                )
            )

        if _CUDA_MEMCPY_RE.search(line_text) and not _is_suppressed(
            suppressions, line_no, "sync-memcpy"
        ):
            findings.append(
                _finding(
                    file,
                    line_no,
                    "sync-memcpy",
                    "warn",
                    "Synchronous cudaMemcpy() blocks the host and breaks stream concurrency",
                    "Prefer `cudaMemcpyAsync(..., stream)` or zero-copy NVMM/NvBufSurface.",
                )
            )

        if _KERNEL_LAUNCH_RE.search(line_text) and not _is_suppressed(
            suppressions, line_no, "unchecked-kernel-launch"
        ):
            end_idx = idx
            if not _KERNEL_END_RE.search(line_text):
                for look in range(idx + 1, min(len(lines), idx + 5)):
                    if _KERNEL_END_RE.search(lines[look]):
                        end_idx = look
                        break
            window = "\n".join(lines[idx : min(len(lines), end_idx + 7)])
            if not _CUDA_ERR_CHECK_RE.search(window):
                findings.append(
                    _finding(
                        file,
                        line_no,
                        "unchecked-kernel-launch",
                        "error",
                        "CUDA kernel launch <<<...>>> has no cudaGetLastError/cudaPeekAtLastError check within 6 lines",
                        "Call `cudaPeekAtLastError()` or `cudaGetLastError()` immediately after launch.",
                    )
                )

        if (
            is_embedded
            and _DGPU_MEM_RE.search(line_text)
            and not _is_suppressed(suppressions, line_no, "embedded-dgpu-mem")
        ):
            findings.append(
                _finding(
                    file,
                    line_no,
                    "embedded-dgpu-mem",
                    "warn",
                    "NVBUF_MEM_CUDA_DEVICE is incompatible with Jetson/Tegra unified memory pipelines",
                    "Use `NVBUF_MEM_SURFACE_ARRAY` or `NVBUF_MEM_CUDA_UNIFIED` on Tegra.",
                )
            )

    findings.extend(_check_extern_c_throws(lines, suppressions, file))
    findings.extend(
        _check_unbalanced_pair(
            lines,
            suppressions,
            file,
            rule="unmatched-nvbuf-map",
            map_re=_NVBUF_MAP_RE,
            unmap_re=_NVBUF_UNMAP_RE,
            map_name="NvBufSurfaceMap()",
            unmap_name="NvBufSurfaceUnMap()",
            remedy="Ensure every `NvBufSurfaceMap()` is paired with `NvBufSurfaceUnMap()` on all exit paths.",
        )
    )
    findings.extend(
        _check_unbalanced_pair(
            lines,
            suppressions,
            file,
            rule="unmatched-gst-map",
            map_re=_GST_MAP_RE,
            unmap_re=_GST_UNMAP_RE,
            map_name="gst_buffer_map()",
            unmap_name="gst_buffer_unmap()",
            remedy="Ensure every `gst_buffer_map()` is paired with `gst_buffer_unmap()` on all exit paths.",
        )
    )

    findings.sort(key=lambda item: (item["file"], item["line"], item["rule"]))
    return findings


def audit_file(path: Path, *, embedded: bool = False, arch: str = "") -> list[dict]:
    """Read and audit a single native source file."""
    text = path.read_text(encoding="utf-8", errors="replace")
    return audit_text(text, file=str(path), embedded=embedded, arch=arch)


def _iter_native_files(paths: Iterable[Path]) -> list[Path]:
    collected: list[Path] = []
    seen: set[Path] = set()
    for raw in paths:
        target = Path(raw)
        if not target.exists():
            raise NativeError(f"path not found: {target}")
        if target.is_file():
            resolved = target.resolve()
            if resolved not in seen:
                seen.add(resolved)
                collected.append(target)
            continue
        if target.is_dir():
            for root, dirnames, filenames in os.walk(target):
                dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
                root_path = Path(root)
                for fname in sorted(filenames):
                    fpath = root_path / fname
                    if fpath.suffix.lower() not in NATIVE_EXTENSIONS:
                        continue
                    resolved = fpath.resolve()
                    if resolved not in seen:
                        seen.add(resolved)
                        collected.append(fpath)
    return collected


def audit_paths(
    paths: list[Path],
    *,
    embedded: bool = False,
    arch: str = "",
) -> dict:
    """Audit files and directories recursively and return structured findings."""
    files = _iter_native_files(paths)
    findings: list[dict] = []
    for fpath in files:
        findings.extend(audit_file(fpath, embedded=embedded, arch=arch))
    findings.sort(key=lambda item: (item["file"], item["line"], item["rule"]))
    errors = sum(1 for item in findings if item["severity"] == "error")
    warnings = sum(1 for item in findings if item["severity"] == "warn")
    return {
        "files_scanned": len(files),
        "errors": errors,
        "warnings": warnings,
        "findings": findings,
    }


__all__ = [
    "SKIP_DIRS",
    "audit_file",
    "audit_paths",
    "audit_text",
]
