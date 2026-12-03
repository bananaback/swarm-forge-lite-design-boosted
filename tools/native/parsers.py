"""Pure-stdlib output parsers for native toolchains, sanitizers, and profilers."""

from __future__ import annotations

import csv
import io
import re

_PTXAS_ENTRY_RE = re.compile(r"Compiling entry function\s+'([^']+)'\s+for\s+'([^']+)'")
_PTXAS_FUNC_RE = re.compile(r"Function properties for\s+(\S+)")
_PTXAS_STACK_RE = re.compile(
    r"(\d+)\s+bytes\s+stack\s+frame,\s*(\d+)\s+bytes\s+spill\s+stores,\s*(\d+)\s+bytes\s+spill\s+loads"
)
_PTXAS_REGS_RE = re.compile(r"Used\s+(\d+)\s+registers")
_PTXAS_SMEM_RE = re.compile(r"(\d+)\s+bytes\s+smem")
_PTXAS_LMEM_RE = re.compile(r"(\d+)\s+bytes\s+lmem")

_ASAN_ERR_RE = re.compile(r"(?:ERROR|FATAL):\s*AddressSanitizer:\s*(.+)")
_LSAN_ERR_RE = re.compile(r"ERROR:\s*LeakSanitizer:\s*(.+)")
_LSAN_SUMMARY_RE = re.compile(
    r"SUMMARY:\s*(?:Address|Leak)Sanitizer:\s*(\d+)\s+byte\(s\)\s+leaked"
)
_LSAN_LEAK_LINE_RE = re.compile(
    r"(Direct|Indirect)\s+leak\s+of\s+(\d+)\s+byte\(s\)\s+in\s+(\d+)\s+object\(s\)"
)
_UBSAN_ERR_RE = re.compile(r"^(.*?:\d+(?::\d+)?:\s*)?runtime error:\s*(.+)")
_TSAN_ERR_RE = re.compile(r"(?:WARNING|FATAL):\s*ThreadSanitizer:\s*(.+)")
_CSAN_ISSUE_RE = re.compile(
    r"^=+\s*((?:Invalid|Race reported|Uninitialized|Barrier error).*)$"
)
_CSAN_LEAK_RE = re.compile(r"^=+\s*Leaked\s+(\d+)\s+bytes\b(.*)$")
_CSAN_SUMMARY_RE = re.compile(r"^=+\s*ERROR SUMMARY:\s*(\d+)\s+errors?")

_GST_ALIVE_RE = re.compile(r"\bobject-alive\s*,")
_GST_SCHEMA_RE = re.compile(
    r"gst_tracer_record_build_format|new format string:|\bobject-alive\.class\b"
)
_GST_TYPE_RE = re.compile(r"type-name=\(string\)\"?([^\",;\s]+)\"?")
_GST_ADDR_RE = re.compile(r"address=\(gpointer\)([^,;\s]+)")
_GST_REF_RE = re.compile(r"ref-count=\(uint\)(\d+)")
_GST_LEAKS_DETECTED_RE = re.compile(r"\bLeaks detected\b")

_NM_LINE_RE = re.compile(r"^(?:[0-9a-fA-F]+\s+)?([A-Za-z?])\s+(\S+)$")
_LDD_UNDEF_RE = re.compile(r"undefined symbol:\s*(\S+)")
_LDD_NOT_FOUND_RE = re.compile(r"^\s*(\S+)\s*=>\s*not found\b")

_TEGRA_RAM_RE = re.compile(r"\bRAM\s+(\d+)/(\d+)MB\b")
_TEGRA_SWAP_RE = re.compile(r"\bSWAP\s+(\d+)/(\d+)MB\b")
_TEGRA_CPU_RE = re.compile(r"\bCPU\s+\[([^\]]+)\]")
_TEGRA_CPU_CORE_RE = re.compile(r"(\d+)%@")
_TEGRA_EMC_RE = re.compile(r"\bEMC_FREQ\s+(\d+)%")
_TEGRA_GR3D_RE = re.compile(r"\bGR3D_FREQ\s+(\d+)%")
_TEGRA_VIC_RE = re.compile(r"\bVIC_FREQ\s+(\d+)%")
_TEGRA_TEMP_RE = re.compile(r"\b([A-Za-z0-9_]+)@([+-]?\d+(?:\.\d+)?)C\b")


def _result(
    tool: str,
    *,
    ok: bool,
    summary: str,
    metrics: dict,
    findings: list[dict],
) -> dict:
    return {
        "ok": ok,
        "tool": tool,
        "summary": summary,
        "metrics": metrics,
        "findings": findings,
    }


def _to_float(raw: str | None) -> float | None:
    if raw is None:
        return None
    cleaned = raw.strip().rstrip("%").replace(",", "")
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _to_int(raw: str | None) -> int | None:
    val = _to_float(raw)
    return int(val) if val is not None else None


def parse_ptxas(
    text: str,
    *,
    max_regs: int | None = None,
    fail_on_spill: bool = True,
) -> dict:
    """Parse ``ptxas -v`` / ``nvcc -Xptxas -v`` resource and spill output."""
    kernels: list[dict] = []
    by_name: dict[str, dict] = {}
    current: dict | None = None

    def get_or_create(name: str, arch: str = "") -> dict:
        existing = by_name.get(name)
        if existing is not None:
            if arch and not existing["arch"]:
                existing["arch"] = arch
            return existing
        entry = {
            "name": name,
            "arch": arch,
            "registers": 0,
            "smem_bytes": 0,
            "lmem_bytes": 0,
            "stack_frame_bytes": 0,
            "spill_stores_bytes": 0,
            "spill_loads_bytes": 0,
        }
        kernels.append(entry)
        by_name[name] = entry
        return entry

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m_entry = _PTXAS_ENTRY_RE.search(line)
        if m_entry:
            current = get_or_create(m_entry.group(1), m_entry.group(2))
            continue

        m_func = _PTXAS_FUNC_RE.search(line)
        if m_func:
            current = get_or_create(m_func.group(1))
            continue

        m_stack = _PTXAS_STACK_RE.search(line)
        if m_stack:
            if current is None:
                current = get_or_create("<unknown>")
            current["stack_frame_bytes"] = int(m_stack.group(1))
            current["spill_stores_bytes"] = int(m_stack.group(2))
            current["spill_loads_bytes"] = int(m_stack.group(3))
            continue

        m_regs = _PTXAS_REGS_RE.search(line)
        if m_regs:
            if current is None:
                current = get_or_create("<unknown>")
            current["registers"] = int(m_regs.group(1))
            m_smem = _PTXAS_SMEM_RE.search(line)
            if m_smem:
                current["smem_bytes"] = int(m_smem.group(1))
            m_lmem = _PTXAS_LMEM_RE.search(line)
            if m_lmem:
                current["lmem_bytes"] = int(m_lmem.group(1))

    findings: list[dict] = []
    for k in kernels:
        has_spill = (
            k["lmem_bytes"] > 0
            or k["spill_stores_bytes"] > 0
            or k["spill_loads_bytes"] > 0
        )
        if fail_on_spill and has_spill:
            findings.append(
                {
                    "severity": "error",
                    "rule": "ptxas-spill",
                    "kernel": k["name"],
                    "message": (
                        f"Kernel {k['name']} spilled registers: "
                        f"lmem={k['lmem_bytes']}B, "
                        f"spill_stores={k['spill_stores_bytes']}B, "
                        f"spill_loads={k['spill_loads_bytes']}B"
                    ),
                }
            )
        if max_regs is not None and k["registers"] > max_regs:
            findings.append(
                {
                    "severity": "error",
                    "rule": "ptxas-max-regs",
                    "kernel": k["name"],
                    "message": (
                        f"Kernel {k['name']} uses {k['registers']} registers "
                        f"(exceeds max_regs={max_regs})"
                    ),
                }
            )

    max_regs_seen = max((k["registers"] for k in kernels), default=0)
    total_spill = sum(k["spill_stores_bytes"] + k["spill_loads_bytes"] for k in kernels)
    total_lmem = sum(k["lmem_bytes"] for k in kernels)
    ok = len(findings) == 0
    summary = (
        f"{len(kernels)} kernel(s), max_regs={max_regs_seen}, "
        f"spill_bytes={total_spill}, lmem_bytes={total_lmem}"
    )
    return _result(
        "ptxas",
        ok=ok,
        summary=summary,
        metrics={
            "kernel_count": len(kernels),
            "kernels": kernels,
            "max_registers": max_regs_seen,
            "total_spill_bytes": total_spill,
            "total_lmem_bytes": total_lmem,
        },
        findings=findings,
    )


def parse_sanitizer(text: str) -> dict:
    """Parse ASan / LSan / UBSan / TSan / NVIDIA compute-sanitizer output."""
    findings: list[dict] = []
    sanitizers: set[str] = set()
    lsan_summary_bytes = 0
    lsan_line_bytes = 0
    csan_leaked_bytes = 0
    reported_errors = 0

    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue

        m_asan = _ASAN_ERR_RE.search(line)
        if m_asan:
            sanitizers.add("AddressSanitizer")
            findings.append(
                {
                    "severity": "error",
                    "sanitizer": "AddressSanitizer",
                    "line": line_no,
                    "message": m_asan.group(1).strip(),
                }
            )
            continue

        m_lsan = _LSAN_ERR_RE.search(line)
        if m_lsan:
            sanitizers.add("LeakSanitizer")
            findings.append(
                {
                    "severity": "error",
                    "sanitizer": "LeakSanitizer",
                    "line": line_no,
                    "message": m_lsan.group(1).strip(),
                }
            )
            continue

        m_lsan_line = _LSAN_LEAK_LINE_RE.search(line)
        if m_lsan_line:
            sanitizers.add("LeakSanitizer")
            leak_bytes = int(m_lsan_line.group(2))
            lsan_line_bytes += leak_bytes
            findings.append(
                {
                    "severity": "error",
                    "sanitizer": "LeakSanitizer",
                    "line": line_no,
                    "message": line,
                }
            )
            continue

        m_lsan_sum = _LSAN_SUMMARY_RE.search(line)
        if m_lsan_sum:
            lsan_summary_bytes += int(m_lsan_sum.group(1))
            continue

        m_ubsan = _UBSAN_ERR_RE.match(line)
        if m_ubsan:
            sanitizers.add("UBSan")
            findings.append(
                {
                    "severity": "error",
                    "sanitizer": "UBSan",
                    "line": line_no,
                    "message": line,
                }
            )
            continue

        m_tsan = _TSAN_ERR_RE.search(line)
        if m_tsan:
            sanitizers.add("ThreadSanitizer")
            findings.append(
                {
                    "severity": "error",
                    "sanitizer": "ThreadSanitizer",
                    "line": line_no,
                    "message": m_tsan.group(1).strip(),
                }
            )
            continue

        m_csan = _CSAN_ISSUE_RE.match(line)
        if m_csan:
            sanitizers.add("compute-sanitizer")
            findings.append(
                {
                    "severity": "error",
                    "sanitizer": "compute-sanitizer",
                    "line": line_no,
                    "message": m_csan.group(1).strip(),
                }
            )
            continue

        m_csan_leak = _CSAN_LEAK_RE.match(line)
        if m_csan_leak:
            nbytes = int(m_csan_leak.group(1))
            if nbytes > 0:
                sanitizers.add("compute-sanitizer")
                csan_leaked_bytes += nbytes
                findings.append(
                    {
                        "severity": "error",
                        "sanitizer": "compute-sanitizer",
                        "line": line_no,
                        "message": f"Leaked {nbytes} bytes{m_csan_leak.group(2)}",
                    }
                )
            continue

        m_csan_sum = _CSAN_SUMMARY_RE.match(line)
        if m_csan_sum:
            reported_errors = max(reported_errors, int(m_csan_sum.group(1)))

    leaked_bytes = (
        lsan_summary_bytes if lsan_summary_bytes > 0 else lsan_line_bytes
    ) + csan_leaked_bytes
    error_count = max(reported_errors, len(findings))
    ok = error_count == 0 and leaked_bytes == 0 and not findings
    summary = (
        "clean (0 sanitizer errors)"
        if ok
        else f"{error_count} error(s), {leaked_bytes} leaked byte(s) "
        f"[{', '.join(sorted(sanitizers)) or 'sanitizer'}]"
    )
    return _result(
        "sanitizer",
        ok=ok,
        summary=summary,
        metrics={
            "sanitizers_triggered": sorted(sanitizers),
            "error_count": error_count,
            "leaked_bytes": leaked_bytes,
        },
        findings=findings,
    )


def parse_gst_leaks(text: str) -> dict:
    """Parse ``GST_TRACERS=leaks`` trace output and aggregate by GType."""
    by_type: dict[str, int] = {}
    objects: list[dict] = []
    leaks_detected = False

    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        if _GST_LEAKS_DETECTED_RE.search(raw_line):
            leaks_detected = True
        if _GST_SCHEMA_RE.search(raw_line):
            continue
        if not _GST_ALIVE_RE.search(raw_line):
            continue
        m_type = _GST_TYPE_RE.search(raw_line)
        type_name = m_type.group(1) if m_type else "<unknown>"
        m_addr = _GST_ADDR_RE.search(raw_line)
        address = m_addr.group(1) if m_addr else ""
        if type_name == "%s" and address == "%p":
            continue
        m_ref = _GST_REF_RE.search(raw_line)
        ref_count = int(m_ref.group(1)) if m_ref else None
        by_type[type_name] = by_type.get(type_name, 0) + 1
        objects.append(
            {
                "line": line_no,
                "type_name": type_name,
                "address": address,
                "ref_count": ref_count,
            }
        )

    total_leaked = len(objects)
    if leaks_detected and total_leaked == 0:
        total_leaked = 1
        findings = [
            {
                "severity": "error",
                "rule": "gst-leak",
                "type_name": "<unknown>",
                "message": "GStreamer reported 'Leaks detected' without object-alive details",
            }
        ]
    else:
        findings = [
            {
                "severity": "error",
                "rule": "gst-leak",
                "type_name": tname,
                "count": count,
                "message": f"Leaked {count} {tname} object(s)",
            }
            for tname, count in sorted(by_type.items())
        ]

    ok = total_leaked == 0
    summary = (
        "0 leaked GStreamer objects"
        if ok
        else f"{total_leaked} leaked object(s) across {len(by_type) or 1} type(s)"
    )
    return _result(
        "gst-leaks",
        ok=ok,
        summary=summary,
        metrics={
            "total_leaked": total_leaked,
            "by_type": dict(sorted(by_type.items())),
            "objects": objects,
        },
        findings=findings,
    )


def parse_abi(
    nm_text: str,
    ldd_text: str = "",
    *,
    required_symbols: list[str] | None = None,
) -> dict:
    """Parse ``nm -D --defined-only`` and ``ldd -r`` output for ABI readiness."""
    defined_symbols: list[str] = []
    defined_lookup: set[str] = set()
    undefined_symbols: list[str] = []

    for raw_line in nm_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = _NM_LINE_RE.match(line)
        if not match:
            continue
        sym_type, sym_name = match.group(1), match.group(2)
        if sym_type == "U":
            if sym_name not in undefined_symbols:
                undefined_symbols.append(sym_name)
            continue
        defined_symbols.append(sym_name)
        defined_lookup.add(sym_name)
        defined_lookup.add(sym_name.split("@", 1)[0])

    missing_libs: list[str] = []
    for raw_line in ldd_text.splitlines():
        m_undef = _LDD_UNDEF_RE.search(raw_line)
        if m_undef:
            sym = m_undef.group(1).strip()
            if sym not in undefined_symbols:
                undefined_symbols.append(sym)
            continue
        m_missing = _LDD_NOT_FOUND_RE.match(raw_line)
        if m_missing:
            lib = m_missing.group(1).strip()
            if lib not in missing_libs:
                missing_libs.append(lib)

    required = list(required_symbols or [])
    missing_required = [
        sym
        for sym in required
        if sym not in defined_lookup and sym.split("@", 1)[0] not in defined_lookup
    ]

    findings: list[dict] = []
    for sym in missing_required:
        findings.append(
            {
                "severity": "error",
                "rule": "abi-missing-symbol",
                "symbol": sym,
                "message": f"Required exported symbol missing: {sym}",
            }
        )
    for sym in undefined_symbols:
        findings.append(
            {
                "severity": "error",
                "rule": "abi-undefined-symbol",
                "symbol": sym,
                "message": f"Undefined dynamic symbol: {sym}",
            }
        )
    for lib in missing_libs:
        findings.append(
            {
                "severity": "error",
                "rule": "abi-missing-lib",
                "library": lib,
                "message": f"Missing shared library dependency: {lib}",
            }
        )

    ok = not missing_required and not undefined_symbols and not missing_libs
    summary = (
        f"ABI ok ({len(defined_symbols)} exported symbols)"
        if ok
        else f"ABI failed: {len(missing_required)} missing required, "
        f"{len(undefined_symbols)} undefined, {len(missing_libs)} missing libs"
    )
    return _result(
        "abi",
        ok=ok,
        summary=summary,
        metrics={
            "defined_count": len(defined_symbols),
            "defined_symbols": sorted(set(defined_symbols)),
            "undefined_symbols": undefined_symbols,
            "missing_libs": missing_libs,
            "missing_required_symbols": missing_required,
        },
        findings=findings,
    )


def _nsys_time_scale_ms(headers: list[str]) -> float:
    for h in headers:
        low = h.lower()
        if "total time" in low:
            if "(ns)" in low:
                return 1e-6
            if "(us)" in low:
                return 1e-3
            if "(ms)" in low:
                return 1.0
            if "(s)" in low:
                return 1000.0
    return 1e-6


def _extract_nsys_row(headers: list[str], values: list[str]) -> dict | None:
    if len(values) < 3:
        return None
    mapping = {headers[i]: values[i] for i in range(min(len(headers), len(values)))}
    time_pct = _to_float(mapping.get("Time (%)"))
    name = (mapping.get("Name") or mapping.get("Operation") or "").strip()
    if not name or time_pct is None:
        return None
    total_raw = None
    for k, v in mapping.items():
        if k.lower().startswith("total time"):
            total_raw = _to_float(v)
            break
    scale = _nsys_time_scale_ms(headers)
    total_ms = (total_raw * scale) if total_raw is not None else 0.0
    instances = _to_int(
        mapping.get("Instances") or mapping.get("Num Calls") or mapping.get("Count")
    )
    return {
        "name": name,
        "time_pct": round(time_pct, 3),
        "total_time_ms": round(total_ms, 4),
        "instances": instances if instances is not None else 0,
    }


def _parse_nsys_csv_blocks(lines: list[str]) -> list[dict]:
    rows: list[dict] = []
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if "Time (%)" in line and "," in line:
            block = [line]
            i += 1
            while i < len(lines) and lines[i].strip():
                if "Time (%)" in lines[i] and "," in lines[i]:
                    break
                block.append(lines[i])
                i += 1
            reader = csv.reader(io.StringIO("\n".join(block)))
            parsed_block = list(reader)
            if parsed_block:
                headers = [h.strip() for h in parsed_block[0]]
                for vals in parsed_block[1:]:
                    row = _extract_nsys_row(headers, [v.strip() for v in vals])
                    if row:
                        rows.append(row)
            continue
        i += 1
    return rows


def _parse_nsys_text_blocks(lines: list[str]) -> list[dict]:
    rows: list[dict] = []
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if (
            "Time (%)" in line
            and i + 1 < len(lines)
            and set(lines[i + 1].strip().replace(" ", "")) <= {"-"}
            and "---" in lines[i + 1]
        ):
            headers = [h.strip() for h in re.split(r"\s{2,}", line) if h.strip()]
            i += 2
            while i < len(lines) and lines[i].strip():
                vals = [v.strip() for v in re.split(r"\s{2,}", lines[i].strip())]
                row = _extract_nsys_row(headers, vals)
                if row:
                    rows.append(row)
                i += 1
            continue
        i += 1
    return rows


def parse_nsys(text: str) -> dict:
    """Parse ``nsys stats`` CSV or text table output."""
    lines = text.splitlines()
    rows = _parse_nsys_csv_blocks(lines)
    if not rows:
        rows = _parse_nsys_text_blocks(lines)

    memcpy_pct = 0.0
    memcpy_ms = 0.0
    sync_calls = 0
    sync_ms = 0.0
    kernels: list[dict] = []

    for row in rows:
        name = row["name"]
        low = name.lower()
        if "memcpy" in low:
            memcpy_pct += row["time_pct"]
            memcpy_ms += row["total_time_ms"]
        elif "cudadevicesynchronize" in low:
            sync_calls += row["instances"]
            sync_ms += row["total_time_ms"]
        elif not re.match(r"^cuda[A-Z]", name) and not name.startswith("[CUDA"):
            kernels.append(row)

    kernels.sort(key=lambda r: (r["time_pct"], r["total_time_ms"]), reverse=True)
    top_kernels = kernels[:10]

    findings: list[dict] = []
    if sync_calls > 0:
        findings.append(
            {
                "severity": "warn",
                "rule": "nsys-device-sync",
                "calls": sync_calls,
                "total_time_ms": round(sync_ms, 4),
                "message": (
                    f"cudaDeviceSynchronize called {sync_calls} time(s) "
                    f"({round(sync_ms, 3)} ms)"
                ),
            }
        )

    ok = len(rows) > 0
    summary = (
        f"{len(kernels)} kernel(s), memcpy={round(memcpy_pct, 2)}% "
        f"({round(memcpy_ms, 3)} ms), device_sync_calls={sync_calls}"
        if ok
        else "no nsys stats rows parsed"
    )
    return _result(
        "nsys",
        ok=ok,
        summary=summary,
        metrics={
            "row_count": len(rows),
            "top_kernels": top_kernels,
            "memcpy_pct": round(memcpy_pct, 3),
            "memcpy_ms": round(memcpy_ms, 4),
            "cuda_device_sync_calls": sync_calls,
            "cuda_device_sync_ms": round(sync_ms, 4),
        },
        findings=findings,
    )


_NCU_TALL_FIELD_MAP = {
    "Achieved Occupancy": ("achieved_occupancy_pct", _to_float),
    "Memory Throughput": ("memory_throughput_pct", _to_float),
    "Compute (SM) Throughput": ("compute_throughput_pct", _to_float),
    "Registers Per Thread": ("registers_per_thread", _to_int),
}


def _parse_ncu_wide_rows(reader: csv.DictReader) -> list[dict]:
    kernels: list[dict] = []
    for row in reader:
        name = (row.get("Kernel Name") or "").strip()
        if not name:
            continue
        occ = _to_float(row.get("Achieved Occupancy"))
        mem = _to_float(row.get("Memory Throughput"))
        comp = _to_float(row.get("Compute (SM) Throughput"))
        regs = _to_int(row.get("Registers Per Thread"))
        # Skip ncu's optional unit subheader row ("", "%", "%", "%", "register/thread")
        if occ is None and mem is None and comp is None and regs is None:
            continue
        kernels.append(
            {
                "kernel_name": name,
                "achieved_occupancy_pct": occ,
                "memory_throughput_pct": mem,
                "compute_throughput_pct": comp,
                "registers_per_thread": regs,
            }
        )
    return kernels


def _parse_ncu_tall_rows(reader: csv.DictReader) -> list[dict]:
    grouped: dict[tuple[str, str], dict] = {}
    has_metric: set[tuple[str, str]] = set()
    for row in reader:
        name = (row.get("Kernel Name") or "").strip()
        if not name:
            continue
        key = ((row.get("ID") or "").strip(), name)
        entry = grouped.get(key)
        if entry is None:
            entry = {
                "kernel_name": name,
                "achieved_occupancy_pct": None,
                "memory_throughput_pct": None,
                "compute_throughput_pct": None,
                "registers_per_thread": None,
            }
            grouped[key] = entry
        metric_name = (row.get("Metric Name") or "").strip()
        raw_val = row.get("Metric Value")
        if _to_float(raw_val) is not None:
            has_metric.add(key)
        mapped = _NCU_TALL_FIELD_MAP.get(metric_name)
        if mapped is not None:
            field, converter = mapped
            parsed_val = converter(raw_val)
            if parsed_val is not None:
                entry[field] = parsed_val
    return [entry for key, entry in grouped.items() if key in has_metric]


def parse_ncu(text: str) -> dict:
    """Parse ``ncu --csv`` kernel metrics (tall or wide) via ``csv.DictReader``."""
    lines = text.splitlines()
    start_idx = next(
        (
            idx
            for idx, line in enumerate(lines)
            if "Kernel Name" in line and "," in line
        ),
        None,
    )
    kernels: list[dict] = []
    findings: list[dict] = []

    if start_idx is not None:
        reader = csv.DictReader(io.StringIO("\n".join(lines[start_idx:])))
        fieldnames = set(reader.fieldnames or ())
        if {"Metric Name", "Metric Value"}.issubset(fieldnames):
            kernels = _parse_ncu_tall_rows(reader)
        else:
            kernels = _parse_ncu_wide_rows(reader)
        for entry in kernels:
            name = entry["kernel_name"]
            occ = entry["achieved_occupancy_pct"]
            mem = entry["memory_throughput_pct"]
            comp = entry["compute_throughput_pct"]
            if occ is not None and occ < 25.0:
                findings.append(
                    {
                        "severity": "warn",
                        "rule": "ncu-low-occupancy",
                        "kernel": name,
                        "message": f"Kernel {name} has low achieved occupancy ({occ:.1f}% < 25%)",
                    }
                )
            if mem is not None and comp is not None and mem < 25.0 and comp < 25.0:
                findings.append(
                    {
                        "severity": "warn",
                        "rule": "ncu-low-throughput",
                        "kernel": name,
                        "message": (
                            f"Kernel {name} has low SM ({comp:.1f}%) and memory "
                            f"({mem:.1f}%) throughput (< 25%)"
                        ),
                    }
                )

    ok = len(kernels) > 0
    summary = (
        f"{len(kernels)} kernel(s) profiled, {len(findings)} hint(s)"
        if ok
        else "no ncu CSV kernel rows parsed"
    )
    return _result(
        "ncu",
        ok=ok,
        summary=summary,
        metrics={"kernel_count": len(kernels), "kernels": kernels},
        findings=findings,
    )


def parse_tegrastats(text: str) -> dict:
    """Parse Jetson ``tegrastats`` samples into RAM/GPU/EMC/VIC/thermal metrics."""
    ram_used: list[int] = []
    ram_total = 0
    swap_used: list[int] = []
    gr3d_vals: list[int] = []
    emc_vals: list[int] = []
    vic_vals: list[int] = []
    cpu_vals: list[float] = []
    temps: list[float] = []
    samples = 0

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m_ram = _TEGRA_RAM_RE.search(line)
        m_gr3d = _TEGRA_GR3D_RE.search(line)
        m_emc = _TEGRA_EMC_RE.search(line)
        if not (m_ram or m_gr3d or m_emc):
            continue
        samples += 1
        if m_ram:
            ram_used.append(int(m_ram.group(1)))
            ram_total = max(ram_total, int(m_ram.group(2)))
        m_swap = _TEGRA_SWAP_RE.search(line)
        if m_swap:
            swap_used.append(int(m_swap.group(1)))
        if m_emc:
            emc_vals.append(int(m_emc.group(1)))
        if m_gr3d:
            gr3d_vals.append(int(m_gr3d.group(1)))
        m_vic = _TEGRA_VIC_RE.search(line)
        if m_vic:
            vic_vals.append(int(m_vic.group(1)))
        m_cpu = _TEGRA_CPU_RE.search(line)
        if m_cpu:
            cores = [int(v) for v in _TEGRA_CPU_CORE_RE.findall(m_cpu.group(1))]
            if cores:
                cpu_vals.append(sum(cores) / len(cores))
        for _sensor, temp_str in _TEGRA_TEMP_RE.findall(line):
            temps.append(float(temp_str))

    peak_ram = max(ram_used, default=0)
    mean_ram = round(sum(ram_used) / len(ram_used), 2) if ram_used else 0.0
    peak_swap = max(swap_used, default=0)
    mean_gr3d = round(sum(gr3d_vals) / len(gr3d_vals), 2) if gr3d_vals else 0.0
    max_gr3d = max(gr3d_vals, default=0)
    mean_emc = round(sum(emc_vals) / len(emc_vals), 2) if emc_vals else 0.0
    mean_vic = round(sum(vic_vals) / len(vic_vals), 2) if vic_vals else 0.0
    max_temp = max(temps, default=0.0)
    mean_cpu = round(sum(cpu_vals) / len(cpu_vals), 2) if cpu_vals else 0.0

    findings: list[dict] = []
    if peak_swap > 0:
        findings.append(
            {
                "severity": "warn",
                "rule": "tegrastats-swap",
                "message": f"Swap usage detected on Jetson (peak_swap_mb={peak_swap})",
            }
        )
    if max_temp >= 85.0:
        findings.append(
            {
                "severity": "error",
                "rule": "tegrastats-thermal",
                "message": f"Thermal limit reached (max_temp_c={max_temp} >= 85.0C)",
            }
        )

    ok = samples > 0 and peak_swap == 0 and max_temp < 85.0
    summary = (
        f"{samples} sample(s), peak_ram={peak_ram}/{ram_total}MB, "
        f"mean_gr3d={mean_gr3d}%, max_temp={max_temp}C"
        if samples > 0
        else "no tegrastats samples parsed"
    )
    return _result(
        "tegrastats",
        ok=ok,
        summary=summary,
        metrics={
            "samples": samples,
            "peak_ram_mb": peak_ram,
            "mean_ram_mb": mean_ram,
            "ram_total_mb": ram_total,
            "peak_swap_mb": peak_swap,
            "mean_gr3d_pct": mean_gr3d,
            "max_gr3d_pct": max_gr3d,
            "mean_emc_pct": mean_emc,
            "mean_vic_pct": mean_vic,
            "mean_cpu_pct": mean_cpu,
            "max_temp_c": max_temp,
        },
        findings=findings,
    )


PARSERS = {
    "ptxas": parse_ptxas,
    "sanitizer": parse_sanitizer,
    "gst-leaks": parse_gst_leaks,
    "abi": parse_abi,
    "nsys": parse_nsys,
    "ncu": parse_ncu,
    "tegrastats": parse_tegrastats,
}

__all__ = [
    "PARSERS",
    "parse_abi",
    "parse_gst_leaks",
    "parse_ncu",
    "parse_nsys",
    "parse_ptxas",
    "parse_sanitizer",
    "parse_tegrastats",
]
