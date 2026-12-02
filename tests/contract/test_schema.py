"""The config schema rejects a broken install and warns about dead keys."""

from __future__ import annotations

import sys
from pathlib import Path

PACK = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PACK / "tools" / "shared"))

import packschema


def _valid() -> dict:
    return {
        "default_project": "demo",
        "projects": {"demo": {"project_root": "../proj", "source_roots": ["app"]}},
    }


def test_a_minimal_config_is_valid():
    errors, warnings = packschema.validate(_valid(), packschema.load(PACK))

    assert errors == []
    assert warnings == []


def test_a_missing_source_root_is_an_error():
    config = _valid()
    del config["projects"]["demo"]["source_roots"]

    errors, _ = packschema.validate(config, packschema.load(PACK))

    assert any("source_roots" in problem for problem in errors)


def test_a_relative_project_root_is_still_a_string():
    errors, _ = packschema.validate(_valid(), packschema.load(PACK))

    assert not any("project_root" in problem for problem in errors)


def test_an_empty_projects_map_is_an_error():
    errors, _ = packschema.validate({"projects": {}}, packschema.load(PACK))

    assert errors


def test_an_unknown_key_warns_but_does_not_fail():
    config = _valid()
    config["projects"]["demo"]["typo_key"] = 1

    errors, warnings = packschema.validate(config, packschema.load(PACK))

    assert errors == []
    assert any("typo_key" in warning for warning in warnings)


def test_toolchains_concurrency_and_example_config_are_valid():
    import json

    schema = packschema.load(PACK)
    example = json.loads(
        (PACK / "config" / "pack.example.json").read_text(encoding="utf-8")
    )
    errors, warnings = packschema.validate(example, schema)

    assert errors == []
    assert warnings == []

    cfg = _valid()
    cfg["toolchains"] = {
        "py312": {"python": "python3", "extra_path": ["/usr/local/bin"]}
    }
    cfg["concurrency"] = {"max_agents": 4, "pytest_workers_per_agent": 2}
    cfg["projects"]["demo"].update(
        {
            "toolchain": "py312",
            "baseline_file": "baseline.json",
            "crap_args": ["--no-coverage"],
            "dry_args": ["--changed"],
        }
    )
    errors, warnings = packschema.validate(cfg, schema)
    assert errors == []
    assert warnings == []


def test_concurrency_minimum_is_enforced():
    cfg = _valid()
    cfg["concurrency"] = {"max_agents": 0}
    errors, _ = packschema.validate(cfg, packschema.load(PACK))

    assert any("max_agents" in err for err in errors)
