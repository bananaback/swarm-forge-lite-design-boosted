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
    assert low["heavy_slots"] == 1
    assert low["light_slots"] == 2
    assert low["threads_per_gate"] == 2
    assert low["node_max_old_space_mb"] == 1024
    assert low["nice_increment"] == 10

    high = gatepool.resolve_limits(cpus=16, ram_gib=32.0)
    assert high["heavy_slots"] == 4
    assert high["light_slots"] == 4
    assert high["threads_per_gate"] == 4
    assert high["node_max_old_space_mb"] == 2048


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


def test_classify_gate_distinguishes_light_and_heavy():
    for name in ("lint", "format_check", "lcov"):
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
    assert "--enable-source-maps" in env["NODE_OPTIONS"]
    assert "--max-old-space-size=1024" in env["NODE_OPTIONS"]

    already = gatepool.resource_env(
        {"node_max_old_space_mb": 1024},
        {"NODE_OPTIONS": "--max-old-space-size=4096"},
    )
    assert already["NODE_OPTIONS"] == "--max-old-space-size=4096"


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
        with gatepool.acquire_slot(pack, "unit", conc, poll_interval=0.02):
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
