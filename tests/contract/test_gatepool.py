"""Contract tests for ``tools/shared/gatepool.py`` resource-gated execution."""

from __future__ import annotations

import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PACK = Path(__file__).resolve().parents[2]
if str(PACK / "tools" / "shared") not in sys.path:
    sys.path.insert(0, str(PACK / "tools" / "shared"))

import gatepool


def test_resolve_limits_auto_tunes_low_and_high_spec_hosts():
    low = gatepool.resolve_limits(cpus=4, ram_gib=3.7)
    assert low == {
        "heavy_slots": 1,
        "light_slots": 2,
        "threads_per_gate": 2,
        "node_max_old_space_mb": 1024,
        "nice_increment": 10,
    }

    mid = gatepool.resolve_limits(cpus=8, ram_gib=16.0)
    assert mid == {
        "heavy_slots": 2,
        "light_slots": 4,
        "threads_per_gate": 2,
        "node_max_old_space_mb": 2048,
        "nice_increment": 10,
    }

    high = gatepool.resolve_limits(cpus=16, ram_gib=32.0)
    assert high == {
        "heavy_slots": 4,
        "light_slots": 4,
        "threads_per_gate": 4,
        "node_max_old_space_mb": 2048,
        "nice_increment": 10,
    }


def test_resolve_limits_honors_explicit_concurrency_overrides():
    cfg = {
        "max_concurrent_heavy_gates": 3,
        "max_concurrent_light_gates": 5,
        "threads_per_gate": 1,
        "node_max_old_space_mb": 512,
        "nice_increment": 0,
    }
    limits = gatepool.resolve_limits(cfg, cpus=4, ram_gib=3.7)
    assert limits == {
        "heavy_slots": 3,
        "light_slots": 5,
        "threads_per_gate": 1,
        "node_max_old_space_mb": 512,
        "nice_increment": 0,
    }


def test_resolve_limits_clamps_bad_overrides_to_floor_or_default():
    limits = gatepool.resolve_limits(
        {
            "max_concurrent_heavy_gates": 0,
            "max_concurrent_light_gates": -9,
            "threads_per_gate": 0,
            "node_max_old_space_mb": -1,
            "nice_increment": -5,
        },
        cpus=4,
        ram_gib=3.7,
    )
    assert limits == {
        "heavy_slots": 1,
        "light_slots": 1,
        "threads_per_gate": 1,
        "node_max_old_space_mb": 256,
        "nice_increment": 0,
    }

    # Non-integer values fall back to host defaults, not to zero or a crash.
    fallback = gatepool.resolve_limits(
        {
            "max_concurrent_heavy_gates": "many",
            "max_concurrent_light_gates": None,
            "threads_per_gate": [],
            "node_max_old_space_mb": "big",
            "nice_increment": "low",
        },
        cpus=4,
        ram_gib=3.7,
    )
    assert fallback == {
        "heavy_slots": 1,
        "light_slots": 2,
        "threads_per_gate": 2,
        "node_max_old_space_mb": 1024,
        "nice_increment": 10,
    }

    # Numeric strings are accepted; a non-dict override is ignored entirely.
    numeric = gatepool.resolve_limits(
        {"max_concurrent_heavy_gates": "3"}, cpus=4, ram_gib=3.7
    )
    assert numeric["heavy_slots"] == 3
    assert gatepool.resolve_limits("bogus", cpus=4, ram_gib=3.7) == gatepool.resolve_limits(
        None, cpus=4, ram_gib=3.7
    )


def test_host_resources_returns_cpu_count_and_ram_shape(monkeypatch):
    monkeypatch.setattr(gatepool, "_read_linux_mem_gib", lambda: 12.5)
    resources = gatepool.host_resources()
    assert set(resources) == {"logical_cpus", "total_ram_gib"}
    assert isinstance(resources["logical_cpus"], int)
    assert isinstance(resources["total_ram_gib"], float)
    assert resources["logical_cpus"] >= 1
    assert resources["total_ram_gib"] == 12.5

    monkeypatch.setattr(gatepool, "_read_linux_mem_gib", lambda: None)
    fallback = gatepool.host_resources()
    assert fallback["total_ram_gib"] == 8.0
    assert fallback["logical_cpus"] == resources["logical_cpus"]


def test_classify_gate_distinguishes_light_and_heavy():
    for name in ("lint", "format_check", "lcov", " LINT "):
        assert gatepool.classify_gate(name) == "light"
    for name in ("unit", "acceptance", "build", "coverage", "typecheck", "crap", "dry"):
        assert gatepool.classify_gate(name) == "heavy"


def test_resource_env_caps_threads_and_node_without_clobbering():
    env = gatepool.resource_env(
        {"threads_per_gate": 2, "node_max_old_space_mb": 1024},
        {"OMP_NUM_THREADS": "4", "NODE_OPTIONS": "--enable-source-maps"},
    )
    assert env["OMP_NUM_THREADS"] == "4"
    assert env["RAYON_NUM_THREADS"] == "2"
    assert env["OPENBLAS_NUM_THREADS"] == "2"
    assert env["MKL_NUM_THREADS"] == "2"
    assert env["NUMEXPR_NUM_THREADS"] == "2"
    assert env["UV_CONCURRENT_INSTALLS"] == "2"
    assert "--enable-source-maps" in env["NODE_OPTIONS"]
    assert "--max-old-space-size=1024" in env["NODE_OPTIONS"]

    clues = gatepool.resource_env(
        {"node_max_old_space_mb": 1024},
        {"NODE_OPTIONS": "--max-old-space-size=4096"},
    )
    assert clues["NODE_OPTIONS"] == "--max-old-space-size=4096"

    empty = gatepool.resource_env(
        {"threads_per_gate": 1, "node_max_old_space_mb": 256}
    )
    assert empty["RAYON_NUM_THREADS"] == "1"
    assert empty["OMP_NUM_THREADS"] == "1"
    assert empty["NODE_OPTIONS"] == "--max-old-space-size=256"


def test_make_nice_preexec_zero_is_none_and_positive_is_callable():
    assert gatepool.make_nice_preexec(0) is None
    assert gatepool.make_nice_preexec(-3) is None

    preexec = gatepool.make_nice_preexec(10)
    assert callable(preexec)
    preexec()  # must not raise even when the process cannot be reniced further


def test_acquire_slot_serializes_heavy_gates_across_concurrent_threads(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("SWARM_GATE_POOL", raising=False)
    pack = tmp_path / "pack"
    pack.mkdir(parents=True)
    conc = {"max_concurrent_heavy_gates": 1, "max_concurrent_light_gates": 2}

    active = 0
    max_seen = 0
    guard = threading.Lock()

    def worker() -> None:
        nonlocal active, max_seen
        with gatepool.acquire_slot(pack, "unit", conc, poll_interval=0.02) as slot:
            assert slot == {"kind": "heavy", "slot": 0, "capacity": 1}
            with guard:
                active += 1
                max_seen = max(max_seen, active)
            time.sleep(0.05)
            with guard:
                active -= 1

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(worker) for _ in range(4)]
        for fut in futures:
            fut.result()

    assert max_seen == 1
    assert (pack / "tmp" / ".gate_slots" / "heavy-0.lock").is_file()


def test_light_gate_acquires_slot_while_heavy_slot_is_held(tmp_path, monkeypatch):
    monkeypatch.delenv("SWARM_GATE_POOL", raising=False)
    pack = tmp_path / "pack"
    pack.mkdir(parents=True)
    conc = {"max_concurrent_heavy_gates": 1, "max_concurrent_light_gates": 2}

    with gatepool.acquire_slot(pack, "unit", conc) as heavy:
        assert heavy == {"kind": "heavy", "slot": 0, "capacity": 1}

        result: dict = {}

        def grab_light() -> None:
            with gatepool.acquire_slot(
                pack, "lint", conc, poll_interval=0.02
            ) as light:
                result["slot"] = light

        thread = threading.Thread(target=grab_light)
        thread.start()
        thread.join(timeout=2)

        assert not thread.is_alive(), "light gate blocked behind the heavy slot"
        assert result["slot"] == {"kind": "light", "slot": 0, "capacity": 2}
        assert (pack / "tmp" / ".gate_slots" / "light-0.lock").is_file()

        # A second heavy gate cannot sneak in while the first is held.
        acquired = threading.Event()

        def grab_heavy() -> None:
            with gatepool.acquire_slot(pack, "unit", conc, poll_interval=0.02):
                acquired.set()

        contender = threading.Thread(target=grab_heavy)
        contender.start()
        assert not acquired.wait(0.3)
        assert contender.is_alive()

    # Releasing the heavy slot lets the waiter proceed.
    contender.join(timeout=2)
    assert not contender.is_alive()
    assert acquired.is_set()


def test_swarm_gate_pool_off_bypasses_slot_locking(tmp_path, monkeypatch):
    pack = tmp_path / "pack"
    pack.mkdir(parents=True)
    conc = {"max_concurrent_heavy_gates": 1, "max_concurrent_light_gates": 1}

    for flag in ("off", "0", "disabled"):
        monkeypatch.setenv("SWARM_GATE_POOL", flag)
        nested: dict = {}

        def grab_twice(target: dict = nested) -> None:
            # A real lock would block or time out while the outer context
            # holds the only heavy slot; bypass must return immediately.
            with (
                gatepool.acquire_slot(pack, "unit", conc) as outer,
                gatepool.acquire_slot(pack, "unit", conc) as inner,
            ):
                target["slots"] = (outer, inner)

        thread = threading.Thread(target=grab_twice, daemon=True)
        thread.start()
        thread.join(timeout=2)
        assert not thread.is_alive(), f"SWARM_GATE_POOL={flag} still locked"
        assert nested["slots"] == (
            {"kind": "heavy", "slot": -1, "capacity": 0},
            {"kind": "heavy", "slot": -1, "capacity": 0},
        )

    assert not (pack / "tmp" / ".gate_slots").exists()
