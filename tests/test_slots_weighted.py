"""Weighted, memory-aware admission control in ``tools/slots.py``."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACK / "tools"))

import slots


@pytest.fixture(name="pack_root")
def pack_root_fixture(tmp_path: Path) -> Path:
    root = tmp_path / "pack"
    (root / "tmp").mkdir(parents=True)
    return root


def _high_mem() -> float:
    return 8192.0


def _low_mem() -> float:
    return 100.0


# --- weights and config ----------------------------------------------------


def test_weight_for_gate_maps_known_gates_and_defaults_unknown():
    assert slots.weight_for_gate("lint") == 1
    assert slots.weight_for_gate("format_check") == 1
    assert slots.weight_for_gate("unit") == 2
    assert slots.weight_for_gate("acceptance") == 3
    assert slots.weight_for_gate("coverage") == 4
    assert slots.weight_for_gate("timing") == 4
    assert slots.weight_for_gate("acceptance_timing") == 3
    assert slots.weight_for_gate("something-new") == slots.DEFAULT_UNKNOWN_WEIGHT
    assert slots.GATE_WEIGHTS["coverage"] == 4
    assert slots.DEFAULT_MEMORY_FLOOR_MB == 1500


def test_weighted_limits_defaults():
    expected = {
        "weighted": False,
        "max_weight": max(4, os.cpu_count() or 4),
        "memory_floor_mb": 1500,
        "slot_wait_seconds": 300,
    }
    assert slots.weighted_limits_from_config(None) == expected
    assert slots.weighted_limits_from_config({}) == expected


def test_weighted_limits_reads_admission_block_and_direct_mapping():
    config = {
        "admission": {
            "weighted": True,
            "max_weight": 9,
            "memory_floor_mb": 2048,
            "slot_wait_seconds": 45,
        }
    }
    expected = {
        "weighted": True,
        "max_weight": 9,
        "memory_floor_mb": 2048,
        "slot_wait_seconds": 45,
    }
    assert slots.weighted_limits_from_config(config) == expected

    direct = {
        "weighted": True,
        "max_weight": 7,
        "memory_floor_mb": 1024,
        "slot_wait_seconds": 0,
    }
    assert slots.weighted_limits_from_config(direct) == direct


@pytest.mark.parametrize("bad", [True, False, "many", None, "4"])
def test_weighted_limits_reject_booleans_and_garbage(bad):
    default_max = max(4, os.cpu_count() or 4)
    limits = slots.weighted_limits_from_config(
        {
            "admission": {
                "max_weight": bad,
                "memory_floor_mb": bad,
                "slot_wait_seconds": bad,
                "weighted": bad,
            }
        }
    )
    assert limits == {
        "weighted": bad if isinstance(bad, bool) else False,
        "max_weight": default_max,
        "memory_floor_mb": 1500,
        "slot_wait_seconds": 300,
    }


def test_weighted_limits_clamp_low_values_and_keep_zero_wait():
    limits = slots.weighted_limits_from_config(
        {"admission": {"max_weight": 0, "memory_floor_mb": -10, "slot_wait_seconds": -1}}
    )
    assert limits["max_weight"] == 1
    assert limits["memory_floor_mb"] == 0
    assert limits["slot_wait_seconds"] == 0


def test_limits_from_config_still_returns_exactly_the_three_legacy_keys():
    limits = slots.limits_from_config(
        {
            "admission": {
                "max_fast_gates": 8,
                "max_heavy_gates": 2,
                "slot_wait_seconds": 30,
                "weighted": True,
                "max_weight": 10,
            }
        }
    )
    assert set(limits) == {"max_fast_gates", "max_heavy_gates", "slot_wait_seconds"}


def test_available_memory_mb_reads_memavailable(tmp_path: Path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(
        "MemTotal:       16384000 kB\n"
        "MemFree:         1000000 kB\n"
        "MemAvailable:    4194304 kB\n"
        "Buffers:          100000 kB\n"
        "Cached:          2000000 kB\n",
        encoding="utf-8",
    )
    assert slots.available_memory_mb(meminfo) == pytest.approx(4096.0)


def test_available_memory_mb_falls_back_to_free_buffers_cached(tmp_path: Path):
    meminfo = tmp_path / "meminfo"
    meminfo.write_text(
        "MemFree:         1024000 kB\n"
        "Buffers:          102400 kB\n"
        "Cached:          1024000 kB\n",
        encoding="utf-8",
    )
    # (1024000 + 102400 + 1024000) / 1024 = 2100 MiB
    assert slots.available_memory_mb(meminfo) == pytest.approx(2100.0)


def test_available_memory_mb_returns_none_when_missing_or_unparseable(tmp_path: Path):
    assert slots.available_memory_mb(tmp_path / "nope") is None
    bad = tmp_path / "bad"
    bad.write_text("MemAvailable: not-a-number kB\n", encoding="utf-8")
    assert slots.available_memory_mb(bad) is None


# --- weighted concurrency --------------------------------------------------


def test_light_gates_share_the_pool_up_to_max_weight(pack_root):
    with slots.acquire_weighted_slot(
        pack_root, "lint", max_weight=3, wait_seconds=1, mem_probe=_high_mem
    ) as first:
        with slots.acquire_weighted_slot(
            pack_root, "lint", max_weight=3, wait_seconds=1, mem_probe=_high_mem
        ) as second:
            with slots.acquire_weighted_slot(
                pack_root, "lint", max_weight=3, wait_seconds=1, mem_probe=_high_mem
            ) as third:
                assert first["weight"] == 1
                assert second["weight"] == 1
                assert third["weight"] == 1
                with pytest.raises(slots.SlotTimeoutError) as excinfo:
                    with slots.acquire_weighted_slot(
                        pack_root,
                        "lint",
                        max_weight=3,
                        wait_seconds=0.2,
                        mem_probe=_high_mem,
                    ):
                        pytest.fail("a full weighted pool must not admit")
                assert excinfo.value.tier == "weighted"
                assert len(excinfo.value.holders) == 3

    # Once everything released, the pool is usable again.
    with slots.acquire_weighted_slot(
        pack_root, "lint", max_weight=3, wait_seconds=1, mem_probe=_high_mem
    ) as holder:
        assert holder["weight"] == 1


def test_heavy_gate_blocks_while_light_holder_is_active_then_unblocks(pack_root):
    with slots.acquire_weighted_slot(
        pack_root, "unit", max_weight=4, wait_seconds=1, mem_probe=_high_mem
    ):
        with pytest.raises(slots.SlotTimeoutError) as excinfo:
            with slots.acquire_weighted_slot(
                pack_root,
                "acceptance",
                max_weight=4,
                wait_seconds=0.2,
                mem_probe=_high_mem,
            ):
                pytest.fail("2 + 3 exceeds max_weight 4")
        assert excinfo.value.holders[0]["gate"] == "unit"

    # The weight-3 job fits now that the weight-2 holder released.
    with slots.acquire_weighted_slot(
        pack_root, "acceptance", max_weight=4, wait_seconds=1, mem_probe=_high_mem
    ) as holder:
        assert holder["weight"] == 3


def test_oversized_job_is_admitted_when_pool_is_empty(pack_root):
    # Even weight > max_weight admits one job from an empty pool (no deadlock).
    with slots.acquire_weighted_slot(
        pack_root,
        "coverage",
        weight=8,
        max_weight=4,
        wait_seconds=0.2,
        mem_probe=_high_mem,
    ) as holder:
        assert holder["weight"] == 8


def test_weighted_waiter_unblocks_when_holder_releases(pack_root):
    acquired = threading.Event()
    release = threading.Event()
    errors: list[BaseException] = []

    def holder() -> None:
        try:
            with slots.acquire_weighted_slot(
                pack_root,
                "coverage",
                max_weight=4,
                wait_seconds=2,
                mem_probe=_high_mem,
            ):
                acquired.set()
                release.wait(timeout=5)
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    thread = threading.Thread(target=holder)
    thread.start()
    try:
        assert acquired.wait(timeout=2), "holder thread never acquired"

        def releaser() -> None:
            time.sleep(0.25)
            release.set()

        threading.Thread(target=releaser).start()
        started = time.monotonic()
        with slots.acquire_weighted_slot(
            pack_root, "lint", max_weight=4, wait_seconds=2, mem_probe=_high_mem
        ) as waiter:
            elapsed = time.monotonic() - started
            assert waiter["weight"] == 1
        assert elapsed >= 0.2
    finally:
        release.set()
        thread.join(timeout=5)
    assert not errors, errors


def test_wait_seconds_zero_waits_indefinitely_for_holder_release(pack_root):
    acquired = threading.Event()
    release = threading.Event()
    errors: list[BaseException] = []

    def holder() -> None:
        try:
            with slots.acquire_weighted_slot(
                pack_root,
                "coverage",
                max_weight=4,
                wait_seconds=2,
                mem_probe=_high_mem,
            ):
                acquired.set()
                release.wait(timeout=5)
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.append(exc)

    thread = threading.Thread(target=holder)
    thread.start()
    try:
        assert acquired.wait(timeout=2), "holder thread never acquired"

        def releaser() -> None:
            time.sleep(0.3)
            release.set()

        threading.Thread(target=releaser).start()
        started = time.monotonic()
        # wait_seconds=0 must NOT raise SlotTimeoutError; it waits for the
        # weight-4 holder to release before admitting this weight-1 job.
        with slots.acquire_weighted_slot(
            pack_root,
            "lint",
            max_weight=4,
            wait_seconds=0,
            mem_probe=_high_mem,
        ) as waiter:
            elapsed = time.monotonic() - started
            assert waiter["weight"] == 1
        assert elapsed >= 0.25, elapsed
    finally:
        release.set()
        thread.join(timeout=5)
    assert not errors, errors


# --- memory backpressure ---------------------------------------------------


def test_low_memory_blocks_new_job_until_memory_recovers(pack_root):
    mem = {"mb": 200.0}
    acquired = threading.Event()
    finished = threading.Event()
    errors: list[BaseException] = []

    with slots.acquire_weighted_slot(
        pack_root,
        "lint",
        max_weight=4,
        wait_seconds=1,
        mem_probe=lambda: mem["mb"],
    ):
        def waiter() -> None:
            try:
                with slots.acquire_weighted_slot(
                    pack_root,
                    "unit",
                    max_weight=4,
                    wait_seconds=2,
                    mem_probe=lambda: mem["mb"],
                ):
                    acquired.set()
            except BaseException as exc:  # pragma: no cover - surfaced below
                errors.append(exc)
            finally:
                finished.set()

        thread = threading.Thread(target=waiter)
        thread.start()
        try:
            # Memory is below the 1500 MiB floor and a holder exists: wait.
            assert not acquired.wait(timeout=0.2)
            mem["mb"] = 4096.0
            assert acquired.wait(timeout=2), "job did not resume after memory rose"
        finally:
            mem["mb"] = 4096.0
            thread.join(timeout=5)
        assert not errors, errors

    assert finished.is_set()


def test_low_memory_times_out_when_budget_expires(pack_root):
    with slots.acquire_weighted_slot(
        pack_root,
        "lint",
        max_weight=4,
        wait_seconds=1,
        mem_probe=_low_mem,
    ):
        started = time.monotonic()
        with pytest.raises(slots.SlotTimeoutError) as excinfo:
            with slots.acquire_weighted_slot(
                pack_root,
                "unit",
                max_weight=4,
                wait_seconds=0.2,
                mem_probe=_low_mem,
            ):
                pytest.fail("memory below floor must block while pool is busy")
        elapsed = time.monotonic() - started
        assert elapsed >= 0.15, elapsed
        assert excinfo.value.holders[0]["gate"] == "lint"


def test_low_memory_still_admits_first_job_on_empty_pool(pack_root):
    with slots.acquire_weighted_slot(
        pack_root,
        "coverage",
        max_weight=4,
        wait_seconds=0.2,
        mem_probe=_low_mem,
    ) as holder:
        assert holder["gate"] == "coverage"
        assert holder["weight"] == 4


# --- stale holder cleanup --------------------------------------------------


def test_stale_unlocked_holder_lock_file_is_pruned(pack_root):
    holders_dir = pack_root / "tmp" / ".slots" / "holders"
    holders_dir.mkdir(parents=True)
    stale = holders_dir / "999999-deadbeef.lock"
    stale.write_text(
        json.dumps(
            {
                "pid": 999999,
                "gate": "coverage",
                "wb_id": "gone",
                "weight": 4,
                "started_at": "2020-01-01T00:00:00+00:00",
                "token": "deadbeef",
            }
        ),
        encoding="utf-8",
    )

    # Merger/admission observes the file unlocked, prunes it, and does not
    # count its weight against the pool.
    with slots.acquire_weighted_slot(
        pack_root, "lint", max_weight=1, wait_seconds=1, mem_probe=_high_mem
    ) as holder:
        assert holder["weight"] == 1
        assert not stale.exists()

    assert not stale.exists()


def test_weighted_status_prunes_stale_files_and_reports_holders(pack_root):
    holders_dir = pack_root / "tmp" / ".slots" / "holders"
    holders_dir.mkdir(parents=True)
    stale = holders_dir / "123-dead.lock"
    stale.write_text("{}\n", encoding="utf-8")

    empty = slots.weighted_status(
        pack_root, max_weight=6, memory_floor_mb=1500, mem_probe=_high_mem
    )
    assert empty == {
        "max_weight": 6,
        "used_weight": 0,
        "available_weight": 6,
        "memory_floor_mb": 1500,
        "mem_available_mb": 8192.0,
        "holders": [],
    }
    assert not stale.exists()

    with slots.acquire_weighted_slot(
        pack_root,
        "coverage",
        max_weight=6,
        wait_seconds=1,
        wb_id="g1-T07",
        mem_probe=_high_mem,
    ):
        status = slots.weighted_status(
            pack_root, max_weight=6, memory_floor_mb=1500, mem_probe=_high_mem
        )
        assert status["used_weight"] == 4
        assert status["available_weight"] == 2
        assert len(status["holders"]) == 1
        holder = status["holders"][0]
        assert holder["gate"] == "coverage"
        assert holder["wb_id"] == "g1-T07"
        assert holder["weight"] == 4
        assert holder["pid"] == os.getpid()
        assert holder["token"]

    after = slots.weighted_status(
        pack_root, max_weight=6, memory_floor_mb=1500, mem_probe=_high_mem
    )
    assert after["used_weight"] == 0
    assert after["holders"] == []
    # Holder files are cleaned up on release.
    assert list(holders_dir.glob("*.lock")) == []


def test_weighted_status_uses_available_memory_when_probe_absent(pack_root):
    status = slots.weighted_status(pack_root, max_weight=5, memory_floor_mb=2500)
    assert status["max_weight"] == 5
    assert status["memory_floor_mb"] == 2500
    assert status["mem_available_mb"] is None or isinstance(
        status["mem_available_mb"], float
    )
    assert status["used_weight"] == 0
