"""Resource-gated execution slot pool and thread/memory caps for gates.

Prevents CPU and RAM thrashing when 10–20 agents run concurrently in isolated
worktrees or shared workbenches. Heavy gates (unit/acceptance/build/coverage/
typecheck/crap/dry) acquire bounded execution slots via non-blocking POSIX
``fcntl.flock`` locks while lightweight checks (lint/format_check/lcov) run
with higher concurrency. All limits auto-tune from host CPUs and RAM unless
explicitly overridden under ``concurrency`` in pack config.

Stdlib only.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import sys
import time
from pathlib import Path

LIGHT_GATES = frozenset({"lint", "format_check", "lcov"})
_THREAD_ENV_KEYS = (
    "RAYON_NUM_THREADS",
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "UV_CONCURRENT_INSTALLS",
)


def _read_linux_mem_gib() -> float | None:
    meminfo = Path("/proc/meminfo")
    if not meminfo.is_file():
        return None
    try:
        for line in meminfo.read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                parts = line.split()
                if len(parts) >= 2:
                    kb = int(parts[1])
                    return round(kb / (1024.0 * 1024.0), 1)
    except (OSError, ValueError):
        return None
    return None


def host_resources() -> dict[str, int | float]:
    """Return host logical CPUs and total RAM in GiB."""
    cpus = os.cpu_count() or 2
    ram_gib = _read_linux_mem_gib()
    return {
        "logical_cpus": int(cpus),
        "total_ram_gib": float(ram_gib if ram_gib is not None else 8.0),
    }


def classify_gate(gate_name: str) -> str:
    """Classify a gate name as ``'light'`` or ``'heavy'``."""
    return "light" if gate_name.strip().lower() in LIGHT_GATES else "heavy"


def _int_override(concurrency: dict, key: str, minimum: int, default: int) -> int:
    raw = concurrency.get(key)
    if raw is None:
        return default
    try:
        return max(minimum, int(raw))
    except (TypeError, ValueError):
        return default


def resolve_limits(
    concurrency: dict | None = None,
    *,
    cpus: int | None = None,
    ram_gib: float | None = None,
) -> dict[str, int]:
    """Compute heavy/light gate slot caps, thread caps, Node heap, and nice."""
    if cpus is None or ram_gib is None:
        info = host_resources()
        resolved_cpus = int(cpus if cpus is not None else info["logical_cpus"])
        resolved_ram = float(ram_gib if ram_gib is not None else info["total_ram_gib"])
    else:
        resolved_cpus = max(1, int(cpus))
        resolved_ram = max(0.5, float(ram_gib))

    if resolved_ram <= 6.0 or resolved_cpus <= 4:
        default_heavy = 1
        default_light = 2
    elif resolved_ram <= 16.0:
        default_heavy = 2
        default_light = min(4, max(2, resolved_cpus // 2))
    else:
        default_heavy = min(4, max(2, resolved_cpus // 4))
        default_light = min(4, max(2, resolved_cpus // 2))

    if resolved_cpus <= 8:
        default_threads = max(1, min(2, resolved_cpus // 2))
    else:
        default_threads = max(2, min(4, resolved_cpus // 4))

    default_node_mb = 1024 if resolved_ram <= 6.0 else 2048
    default_nice = 10

    conc = concurrency if isinstance(concurrency, dict) else {}
    return {
        "heavy_slots": _int_override(
            conc, "max_concurrent_heavy_gates", 1, default_heavy
        ),
        "light_slots": _int_override(
            conc, "max_concurrent_light_gates", 1, default_light
        ),
        "threads_per_gate": _int_override(conc, "threads_per_gate", 1, default_threads),
        "node_max_old_space_mb": _int_override(
            conc, "node_max_old_space_mb", 256, default_node_mb
        ),
        "nice_increment": _int_override(conc, "nice_increment", 0, default_nice),
    }


def resource_env(
    concurrency: dict | None = None,
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Return environment overrides capping native thread pools and Node heap."""
    limits = resolve_limits(concurrency)
    env = dict(base_env) if base_env is not None else {}
    threads = str(limits["threads_per_gate"])
    for key in _THREAD_ENV_KEYS:
        env.setdefault(key, threads)
    node_flag = f"--max-old-space-size={limits['node_max_old_space_mb']}"
    existing_node = env.get("NODE_OPTIONS", "").strip()
    if "--max-old-space-size" not in existing_node:
        env["NODE_OPTIONS"] = f"{existing_node} {node_flag}".strip()
    return env


def make_nice_preexec(nice_increment: int):
    """Return a POSIX ``preexec_fn`` that lowers child priority, or ``None``."""
    if nice_increment <= 0 or not hasattr(os, "nice"):
        return None

    def _renice() -> None:
        try:
            os.nice(nice_increment)
        except OSError:
            pass

    return _renice


@contextlib.contextmanager
def acquire_slot(
    pack: Path,
    gate_name: str,
    concurrency: dict | None = None,
    *,
    poll_interval: float = 0.15,
):
    """Acquire an inter-process heavy or light execution slot under ``tmp/.gate_slots``."""
    pool_flag = os.environ.get("SWARM_GATE_POOL", "").strip().lower()
    if pool_flag in {"0", "off", "false", "disabled"}:
        yield {"kind": classify_gate(gate_name), "slot": -1, "capacity": 0}
        return

    limits = resolve_limits(concurrency)
    kind = classify_gate(gate_name)
    capacity = limits["heavy_slots"] if kind == "heavy" else limits["light_slots"]
    slot_dir = (pack / "tmp" / ".gate_slots").resolve()
    slot_dir.mkdir(parents=True, exist_ok=True)

    acquired_fd: int | None = None
    acquired_idx = 0
    warned = False
    while acquired_fd is None:
        for idx in range(capacity):
            lock_path = slot_dir / f"{kind}-{idx}.lock"
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o666)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired_fd = fd
                acquired_idx = idx
                break
            except BlockingIOError:
                os.close(fd)
            except OSError:
                os.close(fd)
                raise
        if acquired_fd is None:
            if not warned:
                print(
                    f"gate: waiting for {kind} execution slot ({capacity}/{capacity} busy)...",
                    file=sys.stderr,
                )
                warned = True
            time.sleep(poll_interval)

    try:
        yield {"kind": kind, "slot": acquired_idx, "capacity": capacity}
    finally:
        try:
            fcntl.flock(acquired_fd, fcntl.LOCK_UN)
        finally:
            os.close(acquired_fd)
