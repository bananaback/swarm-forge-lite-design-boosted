"""v4 high-concurrency scaling: workbench defaults, preflight estimate, gate."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[1]
_OMIT = object()


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch):
    for key in (
        "SWARM_WB",
        "SWARM_ARTIFACTS_DIR",
        "SWARM_WORKERS",
        "SWARM_SWARM_MODE",
        "SWARM_ACCEPTANCE_TAG",
        "PACK_PROJECT",
    ):
        monkeypatch.delenv(key, raising=False)


def _load(name: str, relative: str):
    spec = importlib.util.spec_from_file_location(name, PACK / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# workbench
# ---------------------------------------------------------------------------


def _make_workbench_pack(
    tmp_path: Path,
    *,
    concurrency=_OMIT,
    shared_venv: str = "",
    gate_env: dict | None = None,
) -> tuple[Path, Path]:
    pack = tmp_path / "pack"
    proj = tmp_path / "proj"
    (proj / "app").mkdir(parents=True, exist_ok=True)
    (proj / "app" / "calc.py").write_text("x = 1\n", encoding="utf-8")
    entry: dict = {
        "project_root": str(proj),
        "source_roots": ["app"],
        "unit_paths": "tests/unit",
        "lint_paths": ".",
        "artifacts_root": "<PACK>/tmp/demo",
        "gates": {},
    }
    if shared_venv:
        entry["shared_venv"] = shared_venv
    if gate_env:
        entry["gate_env"] = gate_env
    config: dict = {
        "selector_env": "PACK_PROJECT",
        "default_project": "demo",
        "projects": {"demo": entry},
    }
    if concurrency is not _OMIT:
        config["concurrency"] = concurrency
    cfg = pack / "config" / "pack.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(json.dumps(config, indent=2), encoding="utf-8")
    return pack, proj


def test_workbench_omitted_and_auto_max_agents_default_to_32(tmp_path):
    wb = _load("workbench_v4", "tools/workbench.py")
    assert wb.DEFAULT_MAX_WORKTREES == 32
    assert "queue" in wb.TMP_TOOL_ENTRIES

    assert wb._concurrency_settings({"concurrency": {}}) == (32, 1)
    assert wb._concurrency_settings(
        {"concurrency": {"max_agents": "auto"}}
    ) == (32, 1)
    assert wb._concurrency_settings(
        {"concurrency": {"max_worktrees": 8, "max_agents": 2}}
    ) == (8, 1)

    pack, _ = _make_workbench_pack(tmp_path, concurrency={})
    created = wb.create_workbench(pack, "T01", project="demo")
    assert created["max_agents"] == wb.DEFAULT_MAX_WORKTREES
    assert created["pytest_workers_per_agent"] == 1

    pack_auto, _ = _make_workbench_pack(
        tmp_path / "auto", concurrency={"max_agents": "auto"}
    )
    auto = wb.create_workbench(pack_auto, "T02", project="demo")
    assert auto["max_agents"] == wb.DEFAULT_MAX_WORKTREES


def test_workbench_explicit_max_agents_still_caps_creation(tmp_path):
    wb = _load("workbench_v4_cap", "tools/workbench.py")
    pack, _ = _make_workbench_pack(
        tmp_path, concurrency={"max_agents": 2, "pytest_workers_per_agent": 4}
    )
    wb.create_workbench(pack, "wb-1", project="demo")
    wb.create_workbench(pack, "wb-2", project="demo")
    with pytest.raises(wb.WorkbenchError, match="concurrency cap reached"):
        wb.create_workbench(pack, "wb-3", project="demo")


def test_workbench_pythonpath_starts_with_workdir_and_preserves_existing(tmp_path):
    wb = _load("workbench_v4_path", "tools/workbench.py")
    pack, proj = _make_workbench_pack(
        tmp_path,
        concurrency={},
        gate_env={"PYTHONPATH": "<PROJECT>/custom-lib"},
    )
    workdir = str(proj.resolve())
    env, _ = wb.resolve_env_map(
        pack,
        {"wb_id": "T01", "project": "demo"},
        base_env={"PYTHONPATH": os.pathsep.join([workdir, "/existing/lib"])},
    )
    parts = env["PYTHONPATH"].split(os.pathsep)
    assert env["SWARM_WORKDIR"] == workdir
    assert parts[0] == workdir
    assert parts.count(workdir) == 1
    assert "/existing/lib" in parts
    assert str((proj / "custom-lib").resolve()) in parts


def test_workbench_shared_venv_is_readonly(tmp_path):
    wb = _load("workbench_v4_venv", "tools/workbench.py")
    shared = tmp_path / "shared-venv"
    shared.mkdir()
    pack, _ = _make_workbench_pack(
        tmp_path, concurrency={}, shared_venv=str(shared)
    )
    env, _ = wb.resolve_env_map(
        pack, {"wb_id": "T01", "project": "demo"}
    )
    assert env["SWARM_VENV_MODE"] == "readonly"
    assert env["VIRTUAL_ENV"] == str(shared.resolve())


def test_workbench_isolated_venv_flag_creates_venv_and_marks_env(
    tmp_path, monkeypatch, capsys
):
    wb = _load("workbench_v4_iso", "tools/workbench.py")
    pack, _ = _make_workbench_pack(tmp_path, concurrency={})
    monkeypatch.setattr(wb, "PACK", pack)

    assert wb.main(["create", "iso", "--isolated-venv", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    wdir = pack / "tmp" / "wb" / "iso"
    venv = (wdir / "venv").resolve()
    assert venv.is_dir()
    assert payload["isolated_venv"] is True
    meta = json.loads((wdir / "meta.json").read_text(encoding="utf-8"))
    assert meta["isolated_venv"] is True
    env = payload["env"]
    assert env["SWARM_VENV_MODE"] == "isolated"
    assert env["VIRTUAL_ENV"] == str(venv)
    assert env["UV_PROJECT_ENVIRONMENT"] == str(venv)
    assert env["PATH"].split(os.pathsep)[0] == str(venv / "bin")


# ---------------------------------------------------------------------------
# preflight
# ---------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> None:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_preflight_estimate_worktree_mb_uses_tracked_size_floor(tmp_path):
    if shutil.which("git") is None:
        pytest.skip("git not available")
    preflight = _load("preflight_v4", "tools/preflight.py")
    repo = tmp_path / "repo"
    (repo / "app").mkdir(parents=True)
    (repo / "app" / "tiny.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "add", "-A")

    assert preflight.DEFAULT_PER_WORKTREE_MB == 1500
    assert preflight.estimate_worktree_mb(repo) == 50
    assert preflight.estimate_worktree_mb(tmp_path / "not-a-repo") == 256


def test_preflight_handles_auto_max_agents_without_crashing(tmp_path):
    preflight = _load("preflight_v4_auto", "tools/preflight.py")
    pack = tmp_path / "pack"
    proj = tmp_path / "proj"
    (proj / "app").mkdir(parents=True)
    (proj / "app" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    config = {
        "selector_env": "PACK_PROJECT",
        "default_project": "demo",
        "projects": {
            "demo": {
                "project_root": str(proj),
                "source_roots": ["app"],
                "artifacts_root": "<PACK>/tmp/demo",
                "gates": {},
            }
        },
        "concurrency": {"max_agents": "auto", "pytest_workers_per_agent": 1},
    }
    cfg = pack / "config" / "pack.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(json.dumps(config), encoding="utf-8")

    report = preflight.run_preflight(pack, fetch=False)
    assert report["project"] == "demo"
    assert isinstance(report["worktrees"], int)
    assert report["worktrees"] >= 1
    assert [row["id"] for row in report["checks"]] == [
        "upstream-drift",
        "base-health",
        "storage",
    ]


# ---------------------------------------------------------------------------
# gate
# ---------------------------------------------------------------------------


def _make_gate_pack(
    tmp_path: Path, gates: dict[str, list[str]], **entry_extra
) -> tuple[Path, Path, dict, dict]:
    root = tmp_path / "pack"
    project = tmp_path / "proj"
    project.mkdir(parents=True, exist_ok=True)
    entry: dict = {
        "project_root": str(project),
        "source_roots": ["app"],
        "unit_paths": "tests/unit",
        "lint_paths": ".",
        "artifacts_root": "<PACK>/tmp/artifacts",
        "gates": gates,
    }
    entry.update(entry_extra)
    config = {
        "selector_env": "PACK_PROJECT",
        "default_project": "demo",
        "projects": {"demo": entry},
    }
    cfg = root / "config" / "pack.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(json.dumps(config), encoding="utf-8")
    return root, project, entry, config


def _echo(name: str) -> list[str]:
    return [sys.executable, "-c", f"print('step {name}')"]


def test_gate_verify_task_is_fast_and_expands_with_changed_modifiers(tmp_path):
    gate = _load("gate_v4_verify", "tools/gate.py")
    root, project, entry, config = _make_gate_pack(
        tmp_path,
        {
            "lint": _echo("lint"),
            "format_check": _echo("format_check"),
            "unit": _echo("unit"),
            "crap": _echo("crap"),
            "dry": _echo("dry"),
        },
    )
    ctx = gate.make_context(
        root,
        "demo",
        entry,
        config,
        project=project,
        artifacts=root / "tmp" / "artifacts",
    )
    steps = gate.plan_gate(ctx, "verify-task")

    assert "verify-task" in gate.FAST_TIER_GATES
    assert gate.COMPOSITE_STEPS["verify-task"] == (
        "lint",
        "format_check",
        "unit",
        "crap",
        "dry",
    )
    assert [step.gate for step in steps] == [
        "lint",
        "format_check",
        "unit",
        "crap",
        "dry",
    ]
    assert "--changed" in steps[3].command
    assert "--changed" in steps[4].command


def test_gate_swarm_mode_flattens_pytest_workers(monkeypatch):
    gate = _load("gate_v4_swarm", "tools/gate.py")
    monkeypatch.setenv("SWARM_SWARM_MODE", "1")
    monkeypatch.delenv("SWARM_WORKERS", raising=False)
    assert (
        gate._pytest_workers({"concurrency": {"pytest_workers_per_agent": 4}})
        == 1
    )

    # An explicitly pinned SWARM_WORKERS still wins.
    monkeypatch.setenv("SWARM_WORKERS", "3")
    assert (
        gate._pytest_workers({"concurrency": {"pytest_workers_per_agent": 4}})
        == 3
    )


def test_gate_tag_exports_env_and_runs_acceptance_on_verify_task_dry_run(
    tmp_path, monkeypatch, capsys
):
    gate = _load("gate_v4_tag", "tools/gate.py")
    acceptance = [
        sys.executable,
        "-m",
        "pytest",
        "-q",
        "tests/features",
    ]
    root, project, entry, config = _make_gate_pack(
        tmp_path,
        {
            "lint": _echo("lint"),
            "format_check": _echo("format_check"),
            "unit": _echo("unit"),
            "crap": _echo("crap"),
            "dry": _echo("dry"),
            "acceptance": acceptance,
        },
    )

    ctx = gate.make_context(
        root,
        "demo",
        entry,
        config,
        project=project,
        artifacts=root / "tmp" / "artifacts",
        acceptance_tag="smoke",
    )
    assert ctx.env["SWARM_ACCEPTANCE_TAG"] == "smoke"
    steps = gate.plan_gate(ctx, "verify-task")
    assert [step.gate for step in steps][-1] == "acceptance"
    acceptance_step = steps[-1]
    assert acceptance_step.command[-2:] == ["-m", "smoke"]

    monkeypatch.setattr(gate, "PACK", root)
    monkeypatch.setenv("PACK_PROJECT", "demo")
    code = gate.main(["verify-task", "--tag", "smoke", "--dry-run"])
    captured = capsys.readouterr()
    assert code == 0, captured.err
    assert "step=acceptance" in captured.err
