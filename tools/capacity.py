#!/usr/bin/env python3
"""Adaptive agent-pool sizing for one machine and one project.

The pool an agent swarm can safely run is bounded by three independent
ceilings: free RAM, free disk for worktrees, and a hard administrative cap.
``recommend_capacity`` measures the first two, honors the configured caps, and
reports the tightest bound together with the derived pool settings.

This module is pure stdlib and read-only: it provisions nothing and starts no
process except a short ``git ls-files`` probe when estimating worktree size.

    python3 tools/capacity.py [--project <p>] [--json]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]
if str(PACK / "tools" / "shared") not in sys.path:
    sys.path.insert(0, str(PACK / "tools" / "shared"))
if str(PACK / "tools") not in sys.path:
    sys.path.insert(0, str(PACK / "tools"))

import packconfig
import slots as slots_tool

DEFAULT_AGENT_RAM_MB = 350
DEFAULT_MEMORY_FLOOR_MB = 1500
DEFAULT_MIN_FREE_DISK_GB = 2.0
DEFAULT_HARD_MAX_AGENTS = 64
MIN_WORKTREE_MB = 50
FALLBACK_WORKTREE_MB = 256

#: A read-only ``git ls-files`` probe should answer in milliseconds.
_GIT_TIMEOUT_SECONDS = 10.0

_MIB = 1024.0 * 1024.0
_KIB_PER_MIB = 1024.0


def _parse_meminfo(path: Path) -> dict[str, float]:
    """Parse ``Key: <value> kB`` lines, returning values in kB.

    Returns an empty mapping when the file is missing or unreadable so the
    caller can fall back to ``sysconf``.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    values: dict[str, float] = {}
    for line in text.splitlines():
        key, sep, rest = line.partition(":")
        if not sep:
            continue
        parts = rest.strip().split()
        if not parts:
            continue
        try:
            value = float(parts[0])
        except ValueError:
            continue
        values[key.strip()] = value
    return values


def _sysconf_memory_mb() -> float:
    """Return physical memory in MiB from POSIX ``sysconf``, or 0.0 on error."""
    try:
        pages = os.sysconf("SC_PHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
    except (AttributeError, OSError, ValueError):
        return 0.0
    if pages <= 0 or page_size <= 0:
        return 0.0
    return (pages * page_size) / _MIB


def _read_cgroup_bytes(path: Path) -> int | None:
    """Read a non-negative integer from a cgroup v2 ``memory.*`` file."""
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw or raw == "max":
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value >= 0 else None


def read_memory_mb(
    *,
    meminfo_path: Path = Path("/proc/meminfo"),
    cgroup_max_path: Path = Path("/sys/fs/cgroup/memory.max"),
    cgroup_current_path: Path = Path("/sys/fs/cgroup/memory.current"),
) -> tuple[float, float]:
    """Return ``(mem_total_mb, mem_available_mb)`` clamped to cgroup v2 limits.

    Host totals come from ``/proc/meminfo`` (falling back to ``MemFree +
    Buffers + Cached`` when ``MemAvailable`` is absent, and to POSIX
    ``sysconf`` when the file is unreadable). A finite cgroup v2
    ``memory.max`` clamps both the total and the available budget.
    """
    values = _parse_meminfo(meminfo_path)
    if "MemTotal" in values:
        mem_total_mb = values["MemTotal"] / _KIB_PER_MIB
        if "MemAvailable" in values:
            mem_available_mb = values["MemAvailable"] / _KIB_PER_MIB
        else:
            mem_available_mb = (
                values.get("MemFree", 0.0)
                + values.get("Buffers", 0.0)
                + values.get("Cached", 0.0)
            ) / _KIB_PER_MIB
    else:
        mem_total_mb = _sysconf_memory_mb()
        mem_available_mb = mem_total_mb
    mem_available_mb = max(0.0, mem_available_mb)

    cg_max_bytes = _read_cgroup_bytes(cgroup_max_path)
    if cg_max_bytes is not None and cg_max_bytes > 0:
        cg_max_mb = cg_max_bytes / _MIB
        mem_total_mb = min(mem_total_mb, cg_max_mb)
        cg_current_bytes = _read_cgroup_bytes(cgroup_current_path)
        if cg_current_bytes is not None:
            cg_current_mb = cg_current_bytes / _MIB
            cg_available_mb = max(0.0, cg_max_mb - cg_current_mb)
            mem_available_mb = min(mem_available_mb, cg_available_mb)

    return round(mem_total_mb, 2), round(mem_available_mb, 2)


def estimate_worktree_mb(repo_root: Path) -> float:
    """Estimate one worktree's footprint in MiB from the repo's tracked files.

    Runs ``git ls-files -z`` under *repo_root*, sums existing regular tracked
    files (ignoring symlinks and missing paths), multiplies by ``1.5`` for
    checkout overhead, and floors at :data:`MIN_WORKTREE_MB`. Outside a git
    repository — or if git fails — the conservative
    :data:`FALLBACK_WORKTREE_MB` is returned.
    """
    root = Path(repo_root)
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z"],
            capture_output=True,
            check=False,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        return float(FALLBACK_WORKTREE_MB)
    if result.returncode != 0:
        return float(FALLBACK_WORKTREE_MB)

    total_bytes = 0
    for raw in result.stdout.split(b"\0"):
        if not raw:
            continue
        rel = raw.decode("utf-8", errors="surrogateescape")
        path = root / rel
        try:
            if path.is_symlink() or not path.is_file():
                continue
            total_bytes += path.stat().st_size
        except OSError:
            continue
    estimated_mb = (total_bytes * 1.5) / _MIB
    return max(float(MIN_WORKTREE_MB), estimated_mb)


def count_active_agents(pack: Path) -> int:
    """Count distinct active agent workbenches for *pack*.

    Merges held slot holders from :func:`slots.slot_status` with every
    ``<pack>/tmp/queue/*/active/*.json`` record, deduplicating by ``wb_id``
    (falling back to ``task_id`` or the filename stem). Missing or unreadable
    state yields 0.
    """
    pack = Path(pack)
    active: set[str] = set()

    try:
        rows = slots_tool.slot_status(pack)
    except (OSError, RuntimeError, ValueError):
        rows = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("held"):
            continue
        wb_id = row.get("wb_id")
        if isinstance(wb_id, str) and wb_id.strip():
            active.add(wb_id.strip())

    queue_root = pack / "tmp" / "queue"
    if queue_root.is_dir():
        try:
            queue_files = sorted(queue_root.glob("*/active/*.json"))
        except OSError:
            queue_files = []
        for path in queue_files:
            identifier: str | None = None
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = None
            if isinstance(data, dict):
                for key in ("wb_id", "task_id"):
                    value = data.get(key)
                    if isinstance(value, str) and value.strip():
                        identifier = value.strip()
                        break
            if identifier is None:
                identifier = path.stem.strip()
            if identifier:
                active.add(identifier)

    return len(active)


def _positive_int(value: object) -> int | None:
    """Return *value* as an int when it is a positive non-bool integer."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


def _non_negative_int(value: object) -> int | None:
    """Return *value* as an int when it is a non-negative non-bool integer."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


def _resolve_project_root(pack: Path, config: dict, project: str) -> Path:
    """Resolve the selected project's root, falling back to *pack*."""
    projects = config.get("projects")
    if not isinstance(projects, dict):
        projects = {}
    name = project.strip() if isinstance(project, str) else ""
    if not name:
        try:
            name, _ = packconfig.select(config, pack=pack)
        except packconfig.ConfigError:
            return pack
    entry = projects.get(name)
    if isinstance(entry, dict) and entry.get("project_root"):
        return (pack / str(entry["project_root"])).resolve()
    return pack


def recommend_capacity(
    pack: Path,
    *,
    project: str = "",
    config: dict | None = None,
    mem_total_mb: float | None = None,
    mem_available_mb: float | None = None,
    cpu_count: int | None = None,
    free_disk_gb: float | None = None,
    active_agents: int | None = None,
    agent_ram_mb: int | None = None,
    memory_floor_mb: int | None = None,
    hard_max_agents: int | None = None,
    estimated_worktree_mb: float | None = None,
) -> dict:
    """Recommend the safe agent pool size and derived concurrency settings.

    Every input can be supplied explicitly (tests, callers with fresh
    measurements); omitted values are measured from the host, config, and
    pack state. The returned mapping always carries the same keys, with
    ``limiting_factor`` naming the ceiling that set ``max_agents``.
    """
    pack = Path(pack)
    if config is None:
        try:
            config = packconfig.load(pack)
        except packconfig.ConfigError:
            config = {}
    if not isinstance(config, dict):
        config = {}

    project_root = _resolve_project_root(pack, config, project)

    if mem_total_mb is None or mem_available_mb is None:
        measured_total, measured_available = read_memory_mb()
        if mem_total_mb is None:
            mem_total_mb = measured_total
        if mem_available_mb is None:
            mem_available_mb = measured_available
    mem_total_mb = float(mem_total_mb)
    mem_available_mb = float(mem_available_mb)

    resolved_cpu = int(cpu_count) if cpu_count is not None else (os.cpu_count() or 4)

    if free_disk_gb is None:
        try:
            free_disk_gb = shutil.disk_usage(pack).free / (1024**3)
        except OSError:
            free_disk_gb = 0.0
    free_disk_gb = float(free_disk_gb)

    if active_agents is None:
        active_agents = count_active_agents(pack)
    active_agents = int(active_agents)

    concurrency = config.get("concurrency")
    if not isinstance(concurrency, dict):
        concurrency = {}
    admission = config.get("admission")
    if not isinstance(admission, dict):
        admission = {}

    resolved_agent_ram = _positive_int(agent_ram_mb)
    if resolved_agent_ram is None:
        resolved_agent_ram = _positive_int(concurrency.get("agent_ram_mb"))
    if resolved_agent_ram is None:
        resolved_agent_ram = DEFAULT_AGENT_RAM_MB

    resolved_floor = _non_negative_int(memory_floor_mb)
    if resolved_floor is None:
        resolved_floor = _non_negative_int(admission.get("memory_floor_mb"))
    if resolved_floor is None:
        resolved_floor = DEFAULT_MEMORY_FLOOR_MB

    resolved_hard_max = _positive_int(hard_max_agents)
    if resolved_hard_max is None:
        resolved_hard_max = _positive_int(concurrency.get("hard_max_agents"))
    if resolved_hard_max is None:
        resolved_hard_max = DEFAULT_HARD_MAX_AGENTS

    if estimated_worktree_mb is not None:
        resolved_worktree = float(estimated_worktree_mb)
    else:
        resolved_worktree = float(estimate_worktree_mb(project_root))
    if resolved_worktree <= 0.0:
        resolved_worktree = float(FALLBACK_WORKTREE_MB)

    ram_ceiling = max(
        1,
        int(max(0.0, mem_available_mb - resolved_floor) // resolved_agent_ram),
    )
    disk_ceiling = max(
        1,
        int(
            max(
                0.0,
                (free_disk_gb * 1024.0)
                - (DEFAULT_MIN_FREE_DISK_GB * 1024.0),
            )
            // resolved_worktree
        ),
    )
    configured_cap = _positive_int(concurrency.get("max_agents"))

    candidates: list[tuple[str, int]] = [
        ("ram", ram_ceiling),
        ("disk", disk_ceiling),
        ("hard_cap", resolved_hard_max),
    ]
    ceilings = {"ram": ram_ceiling, "disk": disk_ceiling, "hard_cap": resolved_hard_max}
    if configured_cap is not None:
        candidates.append(("config_cap", configured_cap))
        ceilings["config_cap"] = configured_cap

    max_agents = min(value for _, value in candidates)
    limiting_factor = next(
        (
            name
            for name in ("config_cap", "ram", "disk", "hard_cap")
            if name in ceilings and ceilings[name] == max_agents
        ),
        min(candidates, key=lambda item: (item[1], item[0]))[0],
    )

    available_slots = max(0, max_agents - active_agents)
    recommended_pytest_workers = (
        1 if max_agents > 2 else max(1, min(2, resolved_cpu))
    )
    configured_worktrees = _positive_int(concurrency.get("max_worktrees"))
    max_worktrees = (
        configured_worktrees
        if configured_worktrees is not None
        else max(32, max_agents * 2)
    )
    max_gate_weight = max(4, resolved_cpu)

    return {
        "max_agents": max_agents,
        "active_agents": active_agents,
        "available_slots": available_slots,
        "limiting_factor": limiting_factor,
        "max_worktrees": max_worktrees,
        "recommended_pytest_workers": recommended_pytest_workers,
        "max_gate_weight": max_gate_weight,
        "mem_total_mb": mem_total_mb,
        "mem_available_mb": mem_available_mb,
        "mem_floor_mb": resolved_floor,
        "agent_ram_mb": resolved_agent_ram,
        "cpu_count": resolved_cpu,
        "free_disk_gb": free_disk_gb,
        "estimated_worktree_mb": resolved_worktree,
        "configured_cap": configured_cap,
    }


def _format_summary(result: dict) -> str:
    """Render one recommendation as a compact human-readable block."""
    lines = [
        f"max_agents: {result['max_agents']} "
        f"(limited by {result['limiting_factor']})",
        f"active_agents: {result['active_agents']} "
        f"available_slots: {result['available_slots']}",
        f"memory: {result['mem_available_mb']:.0f} MiB available of "
        f"{result['mem_total_mb']:.0f} MiB "
        f"(floor {result['mem_floor_mb']} MiB, "
        f"{result['agent_ram_mb']} MiB/agent)",
        f"disk: {result['free_disk_gb']:.1f} GiB free, "
        f"~{result['estimated_worktree_mb']:.1f} MiB/worktree",
        f"cpu_count: {result['cpu_count']} "
        f"pytest_workers: {result['recommended_pytest_workers']} "
        f"gate_weight: {result['max_gate_weight']}",
        f"max_worktrees: {result['max_worktrees']}",
        f"configured_cap: {result['configured_cap']}",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--project", default="", help="project name; default: PACK_PROJECT"
    )
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument(
        "--agent-ram-mb",
        type=int,
        default=None,
        help=f"RAM per agent in MiB (default: config or {DEFAULT_AGENT_RAM_MB})",
    )
    parser.add_argument(
        "--memory-floor-mb",
        type=int,
        default=None,
        help=f"memory kept free in MiB (default: config or {DEFAULT_MEMORY_FLOOR_MB})",
    )
    parser.add_argument(
        "--hard-cap",
        type=int,
        default=None,
        help=f"administrative agent cap (default: config or {DEFAULT_HARD_MAX_AGENTS})",
    )
    args = parser.parse_args(argv)

    result = recommend_capacity(
        PACK,
        project=args.project,
        agent_ram_mb=args.agent_ram_mb,
        memory_floor_mb=args.memory_floor_mb,
        hard_max_agents=args.hard_cap,
    )
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(_format_summary(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
