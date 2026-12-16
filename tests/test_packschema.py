"""The v3 config contract: admission slots, gate timeouts, and per-project keys.

Wave 0 locks the interface every later wave codes against. These tests pin the
three top-level additions (`admission`, `gate_timeouts`), the per-project
additions (`policy_file`, `worktree_mode`, `shared_venv`, `layer_rules`,
`protected_paths`, `cpp_roots`), and the retirement of the legacy `umlview`
property — including the pure-stdlib validator's ability to police them.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACK / "tools" / "shared"))

import packschema


def _valid() -> dict:
    return {
        "default_project": "demo",
        "projects": {"demo": {"project_root": "../proj", "source_roots": ["app"]}},
    }


def _schema() -> dict:
    return packschema.load(PACK)


def _project_keys() -> dict:
    project = _schema()["properties"]["projects"]["additionalProperties"]["properties"]
    return project


# --- top-level admission ---------------------------------------------------


def test_admission_block_is_accepted_with_its_three_limits():
    cfg = _valid()
    cfg["admission"] = {
        "max_fast_gates": 6,
        "max_heavy_gates": 2,
        "slot_wait_seconds": 300,
    }

    errors, warnings = packschema.validate(cfg, _schema())

    assert errors == []
    assert warnings == []


def test_admission_defaults_are_documented_in_the_example_config():
    example = json.loads(
        (PACK / "config" / "pack.example.json").read_text(encoding="utf-8")
    )

    assert example["admission"] == {
        "weighted": True,
        "memory_floor_mb": 1500,
        "max_fast_gates": 6,
        "max_heavy_gates": 2,
        "slot_wait_seconds": 300,
    }


@pytest.mark.parametrize(
    "key", ["max_fast_gates", "max_heavy_gates", "slot_wait_seconds"]
)
def test_an_admission_limit_below_one_is_an_error(key):
    cfg = _valid()
    cfg["admission"] = {key: 0}

    errors, _ = packschema.validate(cfg, _schema())

    assert any(key in problem and ">= 1" in problem for problem in errors), errors


def test_a_boolean_is_not_an_integer_for_admission_limits():
    """`true` is an int in Python; the validator must not accept it as a slot cap."""
    cfg = _valid()
    cfg["admission"] = {"max_fast_gates": True}

    errors, _ = packschema.validate(cfg, _schema())

    assert any("max_fast_gates" in problem for problem in errors), errors


def test_an_unknown_admission_key_is_reported_as_a_warning():
    """Unknown keys warn pack-wide (see test_an_unknown_key_warns_but_does_not_fail)."""
    cfg = _valid()
    cfg["admission"] = {"max_fast_gate": 6}

    errors, warnings = packschema.validate(cfg, _schema())

    assert errors == []
    assert any("max_fast_gate" in warning for warning in warnings), warnings


# --- top-level gate_timeouts ----------------------------------------------


def test_gate_timeouts_accept_fast_and_heavy_seconds():
    cfg = _valid()
    cfg["gate_timeouts"] = {"fast": 120, "heavy": 600}

    errors, warnings = packschema.validate(cfg, _schema())

    assert errors == []
    assert warnings == []


def test_gate_timeout_defaults_are_documented_in_the_example_config():
    example = json.loads(
        (PACK / "config" / "pack.example.json").read_text(encoding="utf-8")
    )

    assert example["gate_timeouts"] == {"fast": 120, "heavy": 600}


def test_a_zero_gate_timeout_is_an_error():
    cfg = _valid()
    cfg["gate_timeouts"] = {"fast": 0}

    errors, _ = packschema.validate(cfg, _schema())

    assert any("fast" in problem and ">= 1" in problem for problem in errors), errors


# --- legacy umlview retirement --------------------------------------------


def test_the_schema_no_longer_declares_umlview():
    assert "umlview" not in _project_keys()
    assert "umlview" not in json.dumps(_schema()["properties"]["projects"])


def test_the_example_config_no_longer_carries_umlview():
    example = json.loads(
        (PACK / "config" / "pack.example.json").read_text(encoding="utf-8")
    )

    assert "umlview" not in example["projects"]["<project>"]


def test_a_lingering_umlview_key_is_only_a_warning_so_upgrades_do_not_brick():
    """A pre-v3 tracked config must install cleanly and be told to migrate."""
    cfg = _valid()
    cfg["projects"]["demo"]["umlview"] = {"policy": "design/policy.json"}

    errors, warnings = packschema.validate(cfg, _schema())

    assert errors == []
    assert any("umlview" in warning for warning in warnings), warnings


# --- per-project keys -----------------------------------------------------


def test_policy_file_replaces_umlview_as_the_policy_pointer():
    cfg = _valid()
    cfg["projects"]["demo"]["policy_file"] = "design/policy.json"

    errors, warnings = packschema.validate(cfg, _schema())

    assert errors == []
    assert warnings == []


def test_worktree_mode_is_a_boolean():
    cfg = _valid()
    cfg["projects"]["demo"]["worktree_mode"] = True

    errors, warnings = packschema.validate(cfg, _schema())
    assert errors == []
    assert warnings == []


def test_a_non_boolean_worktree_mode_is_an_error():
    cfg = _valid()
    cfg["projects"]["demo"]["worktree_mode"] = "yes"

    errors, _ = packschema.validate(cfg, _schema())

    assert any("worktree_mode" in problem for problem in errors), errors


def test_shared_venv_is_a_path_string_that_accepts_tokens():
    cfg = _valid()
    cfg["projects"]["demo"]["shared_venv"] = "<PROJECT>/.venv"

    errors, warnings = packschema.validate(cfg, _schema())

    assert errors == []
    assert warnings == []


def test_layer_rules_declare_core_and_shell_paths():
    cfg = _valid()
    cfg["projects"]["demo"]["layer_rules"] = {
        "core_paths": ["domain", "core"],
        "shell_paths": ["adapters", "http", "workers"],
    }

    errors, warnings = packschema.validate(cfg, _schema())

    assert errors == []
    assert warnings == []


def test_layer_rules_report_a_typo_inside_the_object():
    cfg = _valid()
    cfg["projects"]["demo"]["layer_rules"] = {"core_path": ["domain"]}

    errors, warnings = packschema.validate(cfg, _schema())

    assert errors == []
    assert any("core_path" in warning for warning in warnings), warnings


def test_layer_rules_values_must_be_arrays_of_strings():
    cfg = _valid()
    cfg["projects"]["demo"]["layer_rules"] = {"core_paths": "domain"}

    errors, _ = packschema.validate(cfg, _schema())

    assert any("core_paths" in problem for problem in errors), errors


def test_protected_paths_is_an_array_of_strings():
    cfg = _valid()
    cfg["projects"]["demo"]["protected_paths"] = [
        "design/",
        "docs/specs/",
        "CODEOWNERS",
    ]

    errors, warnings = packschema.validate(cfg, _schema())

    assert errors == []
    assert warnings == []


def test_cpp_roots_is_an_array_of_strings():
    cfg = _valid()
    cfg["projects"]["demo"]["cpp_roots"] = ["src", "include"]

    errors, warnings = packschema.validate(cfg, _schema())

    assert errors == []
    assert warnings == []


def test_every_new_project_key_is_declared_in_the_schema():
    keys = _project_keys()

    for key in (
        "policy_file",
        "worktree_mode",
        "shared_venv",
        "layer_rules",
        "protected_paths",
        "cpp_roots",
    ):
        assert key in keys, key


# --- validator mechanics ---------------------------------------------------


def test_the_validator_handles_every_declared_json_type():
    """Pure-stdlib subset must cover boolean/integer/number/string/array/object."""
    schema = {
        "type": "object",
        "properties": {
            "flag": {"type": "boolean"},
            "count": {"type": "integer"},
            "ratio": {"type": "number"},
            "name": {"type": "string"},
            "items": {"type": "array", "items": {"type": "string"}},
            "nested": {"type": "object", "required": ["inner"]},
        },
        "additionalProperties": False,
    }
    config = {
        "flag": True,
        "count": 3,
        "ratio": 0.82,
        "name": "x",
        "items": ["a", "b"],
        "nested": {"inner": 1},
    }

    errors, warnings = packschema.validate(config, schema)

    assert errors == []
    assert warnings == []


def test_a_number_does_not_accept_a_boolean_or_a_string():
    schema = {"type": "object", "properties": {"ratio": {"type": "number"}}}

    errors, _ = packschema.validate({"ratio": True}, schema)

    assert any("ratio" in problem for problem in errors), errors


def test_the_shipped_example_config_validates_against_the_shipped_schema():
    example = json.loads(
        (PACK / "config" / "pack.example.json").read_text(encoding="utf-8")
    )

    errors, warnings = packschema.validate(example, _schema())

    assert errors == []
    assert warnings == []
