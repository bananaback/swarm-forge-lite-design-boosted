"""v4 CLI delegation and schema contract for high-concurrency config."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACK / "tools" / "shared"))

import packschema


def _load_sf():
    spec = importlib.util.spec_from_file_location("sf_v4", PACK / "tools" / "sf.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _valid() -> dict:
    return {
        "default_project": "demo",
        "projects": {"demo": {"project_root": "../proj", "source_roots": ["app"]}},
    }


def _schema() -> dict:
    return packschema.load(PACK)


# --- sf CLI delegation -----------------------------------------------------


def test_sf_delegates_v4_control_plane_commands():
    sf = _load_sf()

    expected = {
        "capacity": "capacity.py",
        "queue": "task_queue.py",
        "integrate": "integrate.py",
        "run": "supervisor.py",
    }
    for command, filename in expected.items():
        assert command in sf.DELEGATED, command
        target = sf.DELEGATED[command][0]
        assert target == PACK / "tools" / filename, (command, target)


def test_sf_queue_tmp_entry_and_help_document_v4_commands():
    sf = _load_sf()

    assert "queue" in sf.TOOL_TMP_ENTRIES
    for command in ("capacity", "queue", "integrate", "run"):
        assert command in sf.TOP_HELP, command


# --- schema v4 keys --------------------------------------------------------


def test_schema_accepts_auto_pool_and_weighted_admission_and_supervisor():
    config = _valid()
    config["concurrency"] = {
        "max_agents": "auto",
        "pytest_workers_per_agent": 2,
        "max_worktrees": 32,
        "agent_ram_mb": 350,
        "hard_max_agents": 64,
    }
    config["admission"] = {
        "max_fast_gates": 6,
        "max_heavy_gates": 2,
        "slot_wait_seconds": 300,
        "weighted": True,
        "max_weight": 8,
        "memory_floor_mb": 1500,
    }
    config["supervisor"] = {
        "worker_command": ["python3", "tools/worker_entry.py"],
        "reconciler_command": "tools/reconcile.py",
        "batch_size": 8,
        "task_timeout_seconds": 900,
        "merge_gate": "full",
    }

    errors, warnings = packschema.validate(config, _schema())

    assert errors == []
    assert warnings == []


def test_schema_still_accepts_integer_max_agents():
    config = _valid()
    config["concurrency"] = {"max_agents": 4}

    errors, warnings = packschema.validate(config, _schema())

    assert errors == []
    assert warnings == []


@pytest.mark.parametrize(
    "key,value,needle",
    [
        ("max_worktrees", 0, ">= 1"),
        ("agent_ram_mb", 63, ">= 64"),
        ("hard_max_agents", 0, ">= 1"),
        ("max_agents", 0, ">= 1"),
    ],
)
def test_schema_rejects_invalid_concurrency_values(key, value, needle):
    config = _valid()
    config["concurrency"] = {key: value}

    errors, _ = packschema.validate(config, _schema())

    assert any(key in problem and needle in problem for problem in errors), errors


def test_schema_rejects_wrong_concurrency_types():
    config = _valid()
    config["concurrency"] = {"max_worktrees": "many", "agent_ram_mb": "lots"}

    errors, _ = packschema.validate(config, _schema())

    assert any("max_worktrees" in problem for problem in errors), errors
    assert any("agent_ram_mb" in problem for problem in errors), errors


@pytest.mark.parametrize(
    "admission,needle",
    [
        ({"weighted": "yes"}, "boolean"),
        ({"max_weight": 0}, ">= 1"),
        ({"max_weight": True}, "integer"),
        ({"memory_floor_mb": -1}, ">= 0"),
    ],
)
def test_schema_rejects_invalid_weighted_admission_values(admission, needle):
    config = _valid()
    config["admission"] = admission

    errors, _ = packschema.validate(config, _schema())

    assert errors
    assert any(needle in problem for problem in errors), errors


@pytest.mark.parametrize(
    "supervisor,needle",
    [
        ({"worker_command": 42}, "string or array"),
        ({"batch_size": 0}, ">= 1"),
        ({"task_timeout_seconds": 0}, ">= 1"),
        ({"merge_gate": 1}, "expected string"),
    ],
)
def test_schema_rejects_invalid_supervisor_values(supervisor, needle):
    config = _valid()
    config["supervisor"] = supervisor

    errors, _ = packschema.validate(config, _schema())

    assert any(needle in problem for problem in errors), errors


def test_schema_warns_on_unknown_supervisor_key():
    config = _valid()
    config["supervisor"] = {"worker_command": ["python3"], "typo": 1}

    errors, warnings = packschema.validate(config, _schema())

    assert errors == []
    assert any("typo" in warning for warning in warnings), warnings


# --- shipped example -------------------------------------------------------


def test_pack_example_validates_with_zero_errors_and_warnings():
    example = json.loads(
        (PACK / "config" / "pack.example.json").read_text(encoding="utf-8")
    )

    errors, warnings = packschema.validate(example, _schema())

    assert errors == []
    assert warnings == []
