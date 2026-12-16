"""Adaptive agent-pool capacity: measurements, caps, CLI, and active counting."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from collections import namedtuple
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACK / "tools"))

import capacity
import slots

EXPECTED_KEYS = {
    "max_agents",
    "active_agents",
    "available_slots",
    "limiting_factor",
    "max_worktrees",
    "recommended_pytest_workers",
    "max_gate_weight",
    "mem_total_mb",
    "mem_available_mb",
    "mem_floor_mb",
    "agent_ram_mb",
    "cpu_count",
    "free_disk_gb",
    "estimated_worktree_mb",
    "configured_cap",
}


def _write_meminfo(path: Path, lines: list[str]) -> Path:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _make_pack(tmp_path: Path) -> Path:
    pack = tmp_path / "pack"
    (pack / "tmp").mkdir(parents=True)
    return pack


def _recommend(pack: Path, **overrides) -> dict:
    params: dict = {
        "config": {},
        "mem_total_mb": 65536.0,
        "mem_available_mb": 65536.0,
        "cpu_count": 4,
        "free_disk_gb": 1000.0,
        "active_agents": 0,
        "estimated_worktree_mb": 256.0,
    }
    params.update(overrides)
    return capacity.recommend_capacity(pack, **params)


# --- memory measurement ----------------------------------------------------


def test_read_memory_mb_uses_host_meminfo_when_cgroup_is_unlimited(tmp_path):
    meminfo = _write_meminfo(
        tmp_path / "meminfo",
        [
            "MemTotal:       16777216 kB",
            "MemFree:         1048576 kB",
            "MemAvailable:    8388608 kB",
            "Buffers:          262144 kB",
            "Cached:          2097152 kB",
        ],
    )
    cg_max = tmp_path / "memory.max"
    cg_max.write_text("max\n", encoding="utf-8")
    cg_current = tmp_path / "memory.current"
    cg_current.write_text("0\n", encoding="utf-8")

    total, available = capacity.read_memory_mb(
        meminfo_path=meminfo,
        cgroup_max_path=cg_max,
        cgroup_current_path=cg_current,
    )

    assert total == 16384.0
    assert available == 8192.0


def test_read_memory_mb_clamps_to_tighter_cgroup_v2_cap(tmp_path):
    meminfo = _write_meminfo(
        tmp_path / "meminfo",
        [
            "MemTotal:       33554432 kB",  # 32 GiB
            "MemAvailable:   25165824 kB",  # 24 GiB
        ],
    )
    cg_max = tmp_path / "memory.max"
    cg_max.write_text(str(6 * 1024**3), encoding="utf-8")  # 6 GiB
    cg_current = tmp_path / "memory.current"
    cg_current.write_text(str(2 * 1024**3), encoding="utf-8")  # 2 GiB used

    total, available = capacity.read_memory_mb(
        meminfo_path=meminfo,
        cgroup_max_path=cg_max,
        cgroup_current_path=cg_current,
    )

    assert total == 6144.0
    assert available == 4096.0


def test_read_memory_mb_without_mem_available_sums_free_buffers_cached(tmp_path):
    meminfo = _write_meminfo(
        tmp_path / "meminfo",
        [
            "MemTotal:        8388608 kB",  # 8 GiB
            "MemFree:         1048576 kB",  # 1 GiB
            "Buffers:          524288 kB",  # 0.5 GiB
            "Cached:          1572864 kB",  # 1.5 GiB
        ],
    )
    missing_cg = tmp_path / "no-cgroup-max"
    missing_current = tmp_path / "no-cgroup-current"

    total, available = capacity.read_memory_mb(
        meminfo_path=meminfo,
        cgroup_max_path=missing_cg,
        cgroup_current_path=missing_current,
    )

    assert total == 8192.0
    assert available == 3072.0


def test_read_memory_mb_missing_meminfo_falls_back_to_sysconf(
    monkeypatch, tmp_path
):
    def fake_sysconf(name: str) -> int:
        values = {"SC_PHYS_PAGES": 1024 * 1024, "SC_PAGE_SIZE": 4096}
        return values[name]

    monkeypatch.setattr(capacity.os, "sysconf", fake_sysconf)

    total, available = capacity.read_memory_mb(
        meminfo_path=tmp_path / "missing-meminfo",
        cgroup_max_path=tmp_path / "missing-cg-max",
        cgroup_current_path=tmp_path / "missing-cg-current",
    )

    assert total == 4096.0
    assert available == 4096.0


# --- worktree size estimation ---------------------------------------------


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_estimate_worktree_mb_from_real_git_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    (repo / "big.bin").write_bytes(b"x" * (40 * 1024 * 1024))
    (repo / "small.txt").write_text("hello", encoding="utf-8")
    (repo / "link").symlink_to("big.bin")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    # Untracked files must not influence the estimate.
    untracked = repo / "untracked.bin"
    with open(untracked, "wb") as handle:
        handle.truncate(100 * 1024 * 1024)

    expected = ((40 * 1024 * 1024 + 5) * 1.5) / (1024 * 1024)
    result = capacity.estimate_worktree_mb(repo)

    assert result == pytest.approx(expected, rel=1e-6)
    assert result > capacity.MIN_WORKTREE_MB


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_estimate_worktree_mb_floors_at_minimum(tmp_path):
    repo = tmp_path / "tiny-repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    (repo / "tiny.txt").write_text("tiny", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)

    assert capacity.estimate_worktree_mb(repo) == float(capacity.MIN_WORKTREE_MB)


def test_estimate_worktree_mb_non_git_falls_back(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "file.txt").write_text("not a repo", encoding="utf-8")

    assert capacity.estimate_worktree_mb(plain) == float(
        capacity.FALLBACK_WORKTREE_MB
    )


# --- capacity recommendation ----------------------------------------------


def test_recommend_capacity_weak_machine_is_ram_bound(tmp_path):
    pack = _make_pack(tmp_path)

    result = _recommend(
        pack,
        mem_total_mb=4096.0,
        mem_available_mb=4096.0,
    )

    assert result["max_agents"] == 7
    assert result["max_agents"] < 16
    assert result["limiting_factor"] == "ram"
    assert result["available_slots"] == 7
    assert result["recommended_pytest_workers"] == 1


def test_recommend_capacity_strong_machine_uses_hard_cap(tmp_path):
    pack = _make_pack(tmp_path)

    result = _recommend(
        pack,
        mem_total_mb=65536.0,
        mem_available_mb=65536.0,
    )

    assert result["max_agents"] == capacity.DEFAULT_HARD_MAX_AGENTS
    assert result["max_agents"] >= 32
    assert result["limiting_factor"] == "hard_cap"
    assert result["recommended_pytest_workers"] == 1
    assert result["max_worktrees"] == 128
    assert result["configured_cap"] is None


def test_recommend_capacity_disk_bound_machine(tmp_path):
    pack = _make_pack(tmp_path)

    result = _recommend(
        pack,
        free_disk_gb=2.5,
        estimated_worktree_mb=256.0,
    )

    # (2.5 * 1024 - 2.0 * 1024) // 256 == 2
    assert result["max_agents"] == 2
    assert result["limiting_factor"] == "disk"
    assert result["recommended_pytest_workers"] == 2


def test_recommend_capacity_honors_explicit_config_cap(tmp_path):
    pack = _make_pack(tmp_path)

    result = _recommend(pack, config={"concurrency": {"max_agents": 3}})

    assert result["configured_cap"] == 3
    assert result["max_agents"] == 3
    assert result["limiting_factor"] == "config_cap"


def test_recommend_capacity_treats_auto_config_cap_as_unset(tmp_path):
    pack = _make_pack(tmp_path)

    result = _recommend(pack, config={"concurrency": {"max_agents": "auto"}})

    assert result["configured_cap"] is None
    assert result["max_agents"] == capacity.DEFAULT_HARD_MAX_AGENTS
    assert result["limiting_factor"] == "hard_cap"


def test_recommend_capacity_available_slots_decrement_with_active_agents(tmp_path):
    pack = _make_pack(tmp_path)
    config = {"concurrency": {"max_agents": 5}}

    result = _recommend(pack, config=config, active_agents=2)
    assert result["max_agents"] == 5
    assert result["active_agents"] == 2
    assert result["available_slots"] == 3

    saturated = _recommend(pack, config=config, active_agents=9)
    assert saturated["available_slots"] == 0


def test_recommend_capacity_reads_config_defaults_and_explicit_overrides(tmp_path):
    pack = _make_pack(tmp_path)
    config = {
        "concurrency": {
            "agent_ram_mb": 500,
            "hard_max_agents": 20,
            "max_worktrees": 40,
        },
        "admission": {"memory_floor_mb": 2000},
    }

    result = _recommend(
        pack,
        config=config,
        mem_total_mb=8192.0,
        mem_available_mb=8192.0,
        cpu_count=8,
    )

    assert result["agent_ram_mb"] == 500
    assert result["mem_floor_mb"] == 2000
    assert result["max_agents"] == 12  # (8192 - 2000) // 500
    assert result["limiting_factor"] == "ram"
    assert result["max_worktrees"] == 40
    assert result["max_gate_weight"] == 8

    overridden = _recommend(
        pack,
        config=config,
        mem_total_mb=8192.0,
        mem_available_mb=8192.0,
        cpu_count=8,
        agent_ram_mb=1000,
        memory_floor_mb=1500,
        hard_max_agents=8,
    )

    assert overridden["agent_ram_mb"] == 1000
    assert overridden["mem_floor_mb"] == 1500
    assert overridden["max_agents"] == 6  # (8192 - 1500) // 1000
    assert overridden["limiting_factor"] == "ram"


def test_recommend_capacity_degrades_gracefully_without_config(
    monkeypatch, tmp_path
):
    pack = _make_pack(tmp_path)

    def raise_config_error(*_args, **_kwargs):
        raise capacity.packconfig.ConfigError("no pack config")

    monkeypatch.setattr(capacity.packconfig, "load", raise_config_error)

    result = capacity.recommend_capacity(
        pack,
        mem_total_mb=16384.0,
        mem_available_mb=8192.0,
        cpu_count=4,
        free_disk_gb=500.0,
        active_agents=0,
        estimated_worktree_mb=256.0,
    )

    assert set(result) == EXPECTED_KEYS
    assert result["max_agents"] == 19  # (8192 - 1500) // 350
    assert result["limiting_factor"] == "ram"
    assert result["configured_cap"] is None


def test_recommend_capacity_resolves_selected_project_root(
    monkeypatch, tmp_path
):
    pack = _make_pack(tmp_path)
    project_root = (tmp_path / "project").resolve()
    project_root.mkdir()
    config = {
        "selector_env": "PACK_PROJECT",
        "default_project": "demo",
        "projects": {"demo": {"project_root": "../project"}},
    }
    monkeypatch.setattr(capacity.packconfig, "load", lambda *_a, **_k: config)
    seen: list[Path] = []

    def fake_estimate(root: Path) -> float:
        seen.append(root)
        return 100.0

    monkeypatch.setattr(capacity, "estimate_worktree_mb", fake_estimate)

    result = capacity.recommend_capacity(
        pack,
        project="demo",
        mem_total_mb=16384.0,
        mem_available_mb=8192.0,
        cpu_count=4,
        free_disk_gb=500.0,
        active_agents=0,
    )

    assert seen == [project_root]
    assert result["estimated_worktree_mb"] == 100.0


# --- active agent counting -------------------------------------------------


def test_count_active_agents_deduplicates_slots_and_queue_json(tmp_path):
    pack = _make_pack(tmp_path)
    assert capacity.count_active_agents(pack) == 0

    queue = pack / "tmp" / "queue" / "wave-1" / "active"
    queue.mkdir(parents=True)
    (queue / "a.json").write_text(json.dumps({"wb_id": "g1-T01"}), encoding="utf-8")
    (queue / "b.json").write_text(json.dumps({"wb_id": "g1-T02"}), encoding="utf-8")
    (queue / "c.json").write_text(json.dumps({"task_id": "g1-T03"}), encoding="utf-8")
    (queue / "g1-T04.json").write_text("{}", encoding="utf-8")

    with slots.acquire_slot(
        pack, "fast", max_slots=2, wait_seconds=1, wb_id="g1-T01"
    ):
        with slots.acquire_slot(
            pack, "heavy", max_slots=2, wait_seconds=1, wb_id="g1-T01"
        ):
            with slots.acquire_slot(pack, "fast", max_slots=2, wait_seconds=1):
                # Held slot g1-T01 overlaps the queue and two tiers; the
                # wb_id-less slot is ignored. Unique ids: T01..T04.
                assert capacity.count_active_agents(pack) == 4


# --- CLI -------------------------------------------------------------------


def test_cli_help_exits_zero():
    result = subprocess.run(
        [sys.executable, str(PACK / "tools" / "capacity.py"), "--help"],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )

    assert result.returncode == 0
    assert "usage" in result.stdout.lower()
    assert "--json" in result.stdout


def test_cli_json_output(monkeypatch, capsys, tmp_path):
    pack = _make_pack(tmp_path)
    monkeypatch.setattr(capacity, "PACK", pack)
    monkeypatch.setattr(capacity, "read_memory_mb", lambda: (16384.0, 8192.0))
    monkeypatch.setattr(capacity, "count_active_agents", lambda _pack: 0)
    monkeypatch.setattr(capacity, "estimate_worktree_mb", lambda _root: 256.0)
    DiskUsage = namedtuple("DiskUsage", "total used free")
    monkeypatch.setattr(
        capacity.shutil,
        "disk_usage",
        lambda _path: DiskUsage(100 * 1024**3, 0, 100 * 1024**3),
    )

    code = capacity.main(
        [
            "--json",
            "--agent-ram-mb",
            "1000",
            "--memory-floor-mb",
            "2000",
            "--hard-cap",
            "4",
        ]
    )

    assert code == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert set(data) == EXPECTED_KEYS
    assert data["mem_total_mb"] == 16384.0
    assert data["mem_available_mb"] == 8192.0
    assert data["mem_floor_mb"] == 2000
    assert data["agent_ram_mb"] == 1000
    assert data["max_agents"] == 4
    assert data["limiting_factor"] == "hard_cap"


def test_cli_human_summary(monkeypatch, capsys, tmp_path):
    pack = _make_pack(tmp_path)
    monkeypatch.setattr(capacity, "PACK", pack)
    monkeypatch.setattr(capacity, "read_memory_mb", lambda: (16384.0, 8192.0))
    monkeypatch.setattr(capacity, "count_active_agents", lambda _pack: 0)
    monkeypatch.setattr(capacity, "estimate_worktree_mb", lambda _root: 256.0)
    DiskUsage = namedtuple("DiskUsage", "total used free")
    monkeypatch.setattr(
        capacity.shutil,
        "disk_usage",
        lambda _path: DiskUsage(100 * 1024**3, 0, 100 * 1024**3),
    )

    code = capacity.main([])

    assert code == 0
    captured = capsys.readouterr()
    assert "max_agents:" in captured.out
    assert "limited by" in captured.out
