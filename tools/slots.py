#!/usr/bin/env python3
"""Admission control: a fixed pool of ``fcntl.flock`` gate slots.

Ten to twenty agents share one machine, and a gate is the only place the pack
runs unconstrained work. Without a cap, twenty ``pytest`` runs and two
``coverage`` sweeps thrash the CPU and the box dies. This module is the cap.

Two tiers, because the work is not equal:

- ``fast`` — lint, format, unit, dry, crap: cheap and highly parallel.
- ``heavy`` — coverage, lcov, acceptance, full, property, native builds:
  expensive, so the pool is small on purpose.

A slot is a lock file under ``<PACK>/tmp/.slots/<tier>-<index>.lock``. Holding
the file's advisory lock *is* holding the slot: the kernel releases it when the
process dies, so a killed agent can never leak a slot and wedge the pool. Holder
metadata is written into the locked file so a waiter can report exactly who is
in the way instead of timing out with a bare "busy".

Pure stdlib, POSIX only. ``msvcrt`` is deliberately unsupported: the harness
runs on Linux agents, and pretending otherwise would ship an untested code path.

    with acquire_slot(pack, "fast", max_slots=6, wait_seconds=300, gate="lint"):
        run_the_gate()
"""

from __future__ import annotations

import contextlib
import datetime
import errno
import json
import os
import signal
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

try:  # POSIX only; the pack targets Linux agent hosts.
    import fcntl
except ImportError as exc:  # pragma: no cover - platform guard
    raise SystemExit(
        "slots: fcntl is unavailable on this platform; "
        "admission control requires a POSIX host"
    ) from exc

TIER_FAST = "fast"
TIER_HEAVY = "heavy"
TIERS = (TIER_FAST, TIER_HEAVY)

# Mirrors the schema defaults in config/pack.schema.json `admission`.
DEFAULT_MAX_FAST = 6
DEFAULT_MAX_HEAVY = 2
DEFAULT_WAIT_SECONDS = 300

# Weighted, memory-aware admission defaults. Memory numbers are MiB.
DEFAULT_MEMORY_FLOOR_MB = 1500
DEFAULT_UNKNOWN_WEIGHT = 4
GATE_WEIGHTS: dict[str, int] = {
    "lint": 1,
    "format_check": 1,
    "arch": 1,
    "crap": 1,
    "dry": 1,
    "unit": 2,
    "fast": 2,
    "verify-task": 2,
    "lcov": 2,
    "acceptance": 3,
    "property": 3,
    "coverage": 4,
    "full": 4,
    "timing": 4,
    "unit_timing": 3,
    "acceptance_timing": 3,
}

# How long a single acquisition attempt sleeps between slot probes, in seconds.
POLL_INTERVAL = 0.05
# Diagnostics never need nanosecond fidelity, but they do need a stable clock.
_START = time.monotonic()


class SlotError(RuntimeError):
    """Base class for admission-control failures."""


class SlotTimeoutError(SlotError):
    """Every slot in the tier stayed busy for the whole wait budget.

    Carries ``holders`` so the caller can name the blocking agents; a timeout
    that cannot say *who* is blocking is not actionable at 3am.
    """

    def __init__(
        self,
        tier: str,
        max_slots: int,
        wait_seconds: int,
        holders: list[dict] | None = None,
    ) -> None:
        self.tier = tier
        self.max_slots = max_slots
        self.wait_seconds = wait_seconds
        self.holders = list(holders or [])
        super().__init__(self._message())

    def _message(self) -> str:
        headline = (
            f"no free {self.tier} gate slot after {self.wait_seconds:g}s "
            f"(pool size {self.max_slots})"
        )
        lines = [headline]
        if self.holders:
            lines.append("active holders:")
            for holder in self.holders:
                lines.append(
                    "  "
                    f"{holder.get('tier', self.tier)}-{holder.get('index', '?')}: "
                    f"pid={holder.get('pid', '?')} "
                    f"wb={holder.get('wb_id') or '-'} "
                    f"gate={holder.get('gate') or '-'} "
                    f"since={holder.get('started_at') or '-'}"
                )
        else:
            lines.append("no holder metadata readable (slots locked by other users?)")
        lines.append(
            "NEXT: wait for a slot, raise admission."
            f"max_{self.tier}_gates, or pass a larger --slot-wait-seconds"
        )
        return "\n".join(lines)


def slots_dir(pack: Path) -> Path:
    """Return the slot directory, creating it if needed."""
    path = (Path(pack) / "tmp" / ".slots").resolve()
    path.mkdir(parents=True, exist_ok=True)
    return path


def slot_path(pack: Path, tier: str, index: int) -> Path:
    """Return the lock-file path for one ``(tier, index)`` slot."""
    validate_tier(tier)
    if index < 0:
        raise SlotError(f"slot index must be >= 0, got {index}")
    return slots_dir(pack) / f"{tier}-{index}.lock"


def validate_tier(tier: str) -> str:
    """Reject an unknown tier so a typo cannot invent a third unbounded pool."""
    if tier not in TIERS:
        raise SlotError(f"unknown slot tier {tier!r}; expected one of {', '.join(TIERS)}")
    return tier


def limits_from_config(config: dict | None) -> dict[str, int]:
    """Read the admission limits out of a loaded pack config.

    Missing or malformed values fall back to the schema defaults rather than
    failing: admission control must never be the reason a gate cannot run.
    """
    admission = (config or {}).get("admission")
    if not isinstance(admission, dict):
        # A caller may hand us either a full pack config or an already-resolved
        # limits mapping; accept both rather than silently reverting to defaults.
        candidate = config or {}
        admission = (
            candidate
            if any(str(key).startswith("max_") or key == "slot_wait_seconds" for key in candidate)
            else {}
        )

    def _positive(key: str, default: int) -> int:
        raw = admission.get(key, default)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return default
        return max(1, int(raw))

    return {
        "max_fast_gates": _positive("max_fast_gates", DEFAULT_MAX_FAST),
        "max_heavy_gates": _positive("max_heavy_gates", DEFAULT_MAX_HEAVY),
        "slot_wait_seconds": _positive("slot_wait_seconds", DEFAULT_WAIT_SECONDS),
    }


def weight_for_gate(gate: str) -> int:
    """Return the admission weight for *gate*, defaulting for unknown gates."""
    return GATE_WEIGHTS.get(gate, DEFAULT_UNKNOWN_WEIGHT)


def available_memory_mb(meminfo_path: Path = Path("/proc/meminfo")) -> float | None:
    """Read available memory in MiB from a Linux-style ``meminfo`` file.

    Prefers ``MemAvailable`` and falls back to ``MemFree + Buffers + Cached``.
    Returns ``None`` when the file is unreadable or carries no usable fields.
    """
    try:
        text = Path(meminfo_path).read_text(encoding="utf-8")
    except OSError:
        return None
    values: dict[str, float] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        name, _, rest = line.partition(":")
        fields = rest.split()
        if not fields:
            continue
        try:
            values[name.strip()] = float(fields[0])
        except ValueError:
            continue
    if "MemAvailable" in values:
        return values["MemAvailable"] / 1024.0
    fallback = ("MemFree", "Buffers", "Cached")
    if all(key in values for key in fallback):
        return sum(values[key] for key in fallback) / 1024.0
    return None


def _default_max_weight() -> int:
    return max(4, os.cpu_count() or 4)


def weighted_limits_from_config(config: dict | None) -> dict:
    """Read weighted admission settings from a pack config or direct mapping.

    Booleans are rejected for numeric fields (``True`` is not ``1`` here) and
    malformed values fall back to the defaults. A ``slot_wait_seconds`` of
    ``0`` means "wait indefinitely" for the weighted pool.
    """
    admission = (config or {}).get("admission")
    if not isinstance(admission, dict):
        candidate = config or {}
        keys = {"weighted", "max_weight", "memory_floor_mb", "slot_wait_seconds"}
        admission = candidate if any(key in candidate for key in keys) else {}

    raw_weighted = admission.get("weighted", False)
    weighted = raw_weighted if isinstance(raw_weighted, bool) else False

    def _int(key: str, default: int, minimum: int) -> int:
        raw = admission.get(key, default)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            return default
        return max(minimum, int(raw))

    return {
        "weighted": weighted,
        "max_weight": _int("max_weight", _default_max_weight(), 1),
        "memory_floor_mb": _int(
            "memory_floor_mb", DEFAULT_MEMORY_FLOOR_MB, 0
        ),
        "slot_wait_seconds": _int(
            "slot_wait_seconds", DEFAULT_WAIT_SECONDS, 0
        ),
    }


def max_slots_for(tier: str, limits: dict[str, int]) -> int:
    """Map a tier onto its configured pool size."""
    key = f"max_{validate_tier(tier)}_gates"
    return max(1, int(limits.get(key, DEFAULT_MAX_FAST if tier == TIER_FAST else DEFAULT_MAX_HEAVY)))


def _iso_now() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat()


def _holder_metadata(
    *,
    tier: str,
    index: int,
    gate: str = "",
    wb_id: str = "",
    extra: dict | None = None,
) -> dict:
    payload = {
        "tier": tier,
        "index": index,
        "pid": os.getpid(),
        "gate": gate or "",
        "wb_id": wb_id or "",
        "started_at": _iso_now(),
        "token": uuid.uuid4().hex,
    }
    if extra:
        payload["extra"] = dict(extra)
    return payload


def _write_metadata(handle, payload: dict) -> None:
    """Rewrite the locked file with this holder's metadata."""
    handle.seek(0)
    handle.truncate()
    json.dump(payload, handle)
    handle.flush()
    try:
        os.fsync(handle.fileno())
    except OSError:  # pragma: no cover - fsync unsupported on some mounts
        pass


def _read_metadata(path: Path) -> dict | None:
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


@dataclass
class _Locked:
    """An open lock file plus its descriptor, released by :meth:`release`."""

    path: Path
    handle: object
    released: bool = False

    def release(self) -> None:
        if self.released:
            return
        self.released = True
        try:
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        except OSError:  # pragma: no cover - unlocking a closed fd
            pass
        try:
            self.handle.close()
        except OSError:  # pragma: no cover
            pass


def _open_locked(path: Path) -> _Locked | None:
    """Open *path* and try to lock it exclusively without blocking."""
    # The descriptor is owned by _Locked and closed on release, so it must
    # outlive this function: a context manager here would close the lock.
    handle = open(path, "a+", encoding="utf-8")  # noqa: SIM115
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        handle.close()
        if error.errno in (errno.EACCES, errno.EAGAIN):
            return None
        raise
    return _Locked(path=path, handle=handle)


def _active_holders(pack: Path, tier: str, max_slots: int) -> list[dict]:
    """Report every slot in the tier whose lock is currently held."""
    holders: list[dict] = []
    for index in range(max_slots):
        path = slot_path(pack, tier, index)
        if not path.exists():
            continue
        probe = _open_locked(path)
        if probe is not None:
            # We could take it, so nobody holds it: release and move on.
            probe.release()
            continue
        metadata = _read_metadata(path) or {}
        metadata.setdefault("tier", tier)
        metadata.setdefault("index", index)
        holders.append(metadata)
    return holders


@contextlib.contextmanager
def acquire_slot(
    pack: Path,
    tier: str,
    *,
    max_slots: int | None = None,
    wait_seconds: int | None = None,
    gate: str = "",
    wb_id: str = "",
    extra: dict | None = None,
    poll_interval: float = POLL_INTERVAL,
) -> Iterator[dict]:
    """Hold one slot of *tier* for the duration of the ``with`` block.

    Yields the holder metadata dict so a caller can log which slot it owns.
    Raises :class:`SlotTimeoutError` when the whole pool stays busy for
    *wait_seconds*.
    """
    validate_tier(tier)
    limits = limits_from_config(None)
    resolved_max = max(1, int(max_slots if max_slots is not None else limits[f"max_{tier}_gates"]))
    raw_wait = wait_seconds if wait_seconds is not None else limits["slot_wait_seconds"]
    # Keep fractional waits intact: a 0.2s probe budget must not truncate to 0.
    resolved_wait = max(0.0, float(raw_wait))

    directory = slots_dir(pack)
    if not directory.is_dir():  # pragma: no cover - mkdir raced or removed
        raise SlotError(f"slot directory vanished: {directory}")

    deadline = time.monotonic() + resolved_wait
    locked: _Locked | None = None
    index = -1
    last_index = 0
    while True:
        # Rotate the probe start so one agent cannot monopolise slot 0.
        for offset in range(resolved_max):
            candidate = (last_index + offset) % resolved_max
            got = _open_locked(slot_path(pack, tier, candidate))
            if got is not None:
                locked, index, last_index = got, candidate, candidate
                break
        if locked is not None:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise SlotTimeoutError(
                tier,
                resolved_max,
                resolved_wait,
                _active_holders(pack, tier, resolved_max),
            )
        time.sleep(min(poll_interval, remaining))

    metadata = _holder_metadata(
        tier=tier, index=index, gate=gate, wb_id=wb_id, extra=extra
    )
    assert isinstance(locked, _Locked)
    try:
        _write_metadata(locked.handle, metadata)
    except OSError:  # pragma: no cover - metadata is advisory, never fatal
        pass

    # A SIGTERM must still release the slot, or a polite kill wedges the pool.
    previous: dict[int, object] = {}

    def _release_on_signal(signum, _frame):
        locked.release()
        raise SystemExit(128 + signum)

    for signum in (signal.SIGTERM, signal.SIGINT):
        try:
            previous[signum] = signal.getsignal(signum)
            signal.signal(signum, _release_on_signal)
        except (ValueError, OSError):  # pragma: no cover - non-main thread
            previous.pop(signum, None)
    try:
        yield metadata
    finally:
        for signum, handler in previous.items():
            try:
                signal.signal(signum, handler)
            except (ValueError, OSError):  # pragma: no cover
                pass
        locked.release()


def slot_status(pack: Path, tier: str | None = None, config: dict | None = None) -> list[dict]:
    """Describe every slot, held or free, for diagnostics and tests.

    Each row carries ``tier``, ``index``, ``held``, and — when held — the
    ``pid``/``gate``/``wb_id``/``started_at`` of the holder.
    """
    limits = limits_from_config(config)
    tiers = (validate_tier(tier),) if tier else TIERS
    rows: list[dict] = []
    for name in tiers:
        size = max_slots_for(name, limits)
        held = {int(item.get("index", -1)): item for item in _active_holders(pack, name, size)}
        for index in range(size):
            holder = held.get(index)
            row: dict = {"tier": name, "index": index, "held": holder is not None}
            if holder is not None:
                row.update(
                    {
                        "pid": holder.get("pid"),
                        "gate": holder.get("gate") or "",
                        "wb_id": holder.get("wb_id") or "",
                        "started_at": holder.get("started_at") or "",
                    }
                )
            rows.append(row)
    return rows


def _weighted_holders_dir(pack: Path) -> Path:
    return slots_dir(pack) / "holders"


def _holder_weight(holder: dict) -> int:
    raw = holder.get("weight", 1)
    if isinstance(raw, bool):
        return 1
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return 1


def _active_weighted_holders(pack: Path) -> list[dict]:
    """Return live weighted holders and prune lock files left by dead ones."""
    holders_dir = _weighted_holders_dir(pack)
    if not holders_dir.is_dir():
        return []
    holders: list[dict] = []
    for path in sorted(holders_dir.glob("*.lock")):
        try:
            probe = _open_locked(path)
        except OSError:
            continue
        if probe is not None:
            # Nobody holds the flock, so its owner died without cleanup.
            probe.release()
            path.unlink(missing_ok=True)
            continue
        metadata = _read_metadata(path) or {}
        metadata.setdefault("weight", 1)
        holders.append(metadata)
    return holders


@contextlib.contextmanager
def acquire_weighted_slot(
    pack: Path,
    gate: str,
    *,
    weight: int | None = None,
    max_weight: int | None = None,
    memory_floor_mb: int | None = None,
    wait_seconds: float | None = None,
    wb_id: str = "",
    extra: dict | None = None,
    poll_interval: float = POLL_INTERVAL,
    mem_probe: Callable[[], float | None] | None = None,
) -> Iterator[dict]:
    """Hold an admission slot weighted by *gate* under a memory floor.

    Unlike :func:`acquire_slot`, the pool is not a set of fixed indices: the
    sum of active holder weights must stay within *max_weight* and the machine
    must show at least *memory_floor_mb* available. An empty pool always
    admits one holder so a low-memory host or an oversized job cannot deadlock.
    A *wait_seconds* of ``0`` waits indefinitely.
    """
    job_weight = max(1, int(weight if weight is not None else weight_for_gate(gate)))
    resolved_max = max(
        1,
        int(max_weight if max_weight is not None else _default_max_weight()),
    )
    floor_mb = (
        DEFAULT_MEMORY_FLOOR_MB
        if memory_floor_mb is None
        else max(0, int(memory_floor_mb))
    )
    resolved_wait = float(
        DEFAULT_WAIT_SECONDS if wait_seconds is None else wait_seconds
    )

    limits_dir = slots_dir(pack)
    holders_dir = limits_dir / "holders"
    holders_dir.mkdir(parents=True, exist_ok=True)
    admit_path = limits_dir / ".admit.lock"

    deadline = time.monotonic() + resolved_wait if resolved_wait > 0 else None
    token = uuid.uuid4().hex
    locked: _Locked | None = None
    holder_path: Path | None = None
    metadata: dict = {}
    backoff = 1.0

    while locked is None:
        active: list[dict] = []
        with open(admit_path, "a+", encoding="utf-8") as admit:
            fcntl.flock(admit.fileno(), fcntl.LOCK_EX)
            try:
                active = _active_weighted_holders(pack)
                used_weight = sum(_holder_weight(h) for h in active)
                mem_mb = mem_probe() if mem_probe is not None else available_memory_mb()
                weight_ok = (
                    used_weight + job_weight <= resolved_max
                    or used_weight == 0
                )
                mem_ok = (
                    mem_mb is None
                    or mem_mb >= floor_mb
                    or used_weight == 0
                )
                if weight_ok and mem_ok:
                    candidate_path = holders_dir / f"{os.getpid()}-{token}.lock"
                    candidate = _open_locked(candidate_path)
                    if candidate is not None:
                        metadata = {
                            "pid": os.getpid(),
                            "gate": gate or "",
                            "wb_id": wb_id or "",
                            "weight": job_weight,
                            "started_at": _iso_now(),
                            "token": token,
                        }
                        if extra:
                            metadata["extra"] = dict(extra)
                        try:
                            _write_metadata(candidate.handle, metadata)
                        except OSError:  # pragma: no cover - metadata is advisory
                            pass
                        locked = candidate
                        holder_path = candidate_path
            finally:
                try:
                    fcntl.flock(admit.fileno(), fcntl.LOCK_UN)
                except OSError:  # pragma: no cover
                    pass
        if locked is not None:
            break
        now = time.monotonic()
        if deadline is not None and now >= deadline:
            raise SlotTimeoutError("weighted", resolved_max, resolved_wait, active)
        sleep_for = min(0.5, poll_interval * backoff)
        if deadline is not None:
            sleep_for = min(sleep_for, max(0.0, deadline - now))
        backoff = min(backoff * 2.0, 20.0)
        time.sleep(max(0.0, sleep_for))

    assert isinstance(locked, _Locked)
    assert holder_path is not None

    previous: dict[int, object] = {}

    def _release_on_signal(signum, _frame):
        locked.release()
        try:
            holder_path.unlink(missing_ok=True)
        except OSError:  # pragma: no cover
            pass
        raise SystemExit(128 + signum)

    for signum in (signal.SIGTERM, signal.SIGINT):
        try:
            previous[signum] = signal.getsignal(signum)
            signal.signal(signum, _release_on_signal)
        except (ValueError, OSError):  # pragma: no cover - non-main thread
            previous.pop(signum, None)
    try:
        yield metadata
    finally:
        for signum, handler in previous.items():
            try:
                signal.signal(signum, handler)
            except (ValueError, OSError):  # pragma: no cover
                pass
        locked.release()
        holder_path.unlink(missing_ok=True)


def weighted_status(
    pack: Path,
    *,
    max_weight: int | None = None,
    memory_floor_mb: int | None = None,
    mem_probe: Callable[[], float | None] | None = None,
) -> dict:
    """Report weighted pool pressure and the active holders."""
    resolved_max = max(
        1,
        int(max_weight if max_weight is not None else _default_max_weight()),
    )
    floor_mb = (
        DEFAULT_MEMORY_FLOOR_MB
        if memory_floor_mb is None
        else max(0, int(memory_floor_mb))
    )
    active = _active_weighted_holders(pack)
    used_weight = sum(_holder_weight(holder) for holder in active)
    mem_mb = mem_probe() if mem_probe is not None else available_memory_mb()
    return {
        "max_weight": resolved_max,
        "used_weight": used_weight,
        "available_weight": max(0, resolved_max - used_weight),
        "memory_floor_mb": floor_mb,
        "mem_available_mb": mem_mb,
        "holders": active,
    }
