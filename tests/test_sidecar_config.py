"""Sidecar config resolution: schema keys, vault defaults, and leak detection."""

from __future__ import annotations

import json
import sys
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACK / "tools" / "shared"))

import packconfig
import packschema


def _valid() -> dict:
    return {
        "default_project": "demo",
        "projects": {"demo": {"project_root": "../proj", "source_roots": ["app"]}},
    }


def _write_config(path: Path, **projects) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "selector_env": "PACK_PROJECT",
                "default_project": next(iter(projects)),
                "projects": projects,
            }
        ),
        encoding="utf-8",
    )
    return path


# --- schema ----------------------------------------------------------------


def test_schema_accepts_sidecar_keys():
    cfg = _valid()
    cfg["projects"]["demo"]["sidecar_root"] = "<PACK>/local/vault/demo"
    cfg["projects"]["demo"]["sidecar_forbidden_paths"] = ["design/", "secrets/"]

    errors, warnings = packschema.validate(cfg, packschema.load(PACK))

    assert errors == []
    assert warnings == []


def test_schema_rejects_non_string_sidecar_root():
    cfg = _valid()
    cfg["projects"]["demo"]["sidecar_root"] = 42

    errors, _ = packschema.validate(cfg, packschema.load(PACK))

    assert any("sidecar_root" in problem for problem in errors), errors


def test_schema_rejects_non_array_sidecar_forbidden_paths():
    cfg = _valid()
    cfg["projects"]["demo"]["sidecar_forbidden_paths"] = "design/"

    errors, _ = packschema.validate(cfg, packschema.load(PACK))

    assert any("sidecar_forbidden_paths" in problem for problem in errors), errors


# --- load-time resolution --------------------------------------------------


def test_load_expands_sidecar_root_and_fills_vault_defaults(tmp_path):
    _write_config(
        tmp_path / "config" / "pack.json",
        demo={
            "project_root": f"{tmp_path}/demo",
            "source_roots": ["app"],
            "sidecar_root": "<PACK>/local/vault/demo",
            "features": "custom/features",
        },
    )

    loaded = packconfig.load(tmp_path)
    entry = loaded["projects"]["demo"]
    vault = (tmp_path / "local" / "vault" / "demo").resolve()

    assert entry["sidecar_root"] == str(vault)
    assert entry["docs_root"] == str(vault / "docs")
    assert entry["design_root"] == str(vault / "design")
    assert entry["policy_file"] == str(vault / "design" / "policy.json")
    assert entry["baseline_file"] == str(vault / "baseline.json")
    # An explicit non-empty override always wins over the vault default.
    assert entry["features"] == "custom/features"


def test_apply_sidecar_defaults_leaves_non_sidecar_entries_untouched(tmp_path):
    entry = {
        "project_root": f"{tmp_path}/demo",
        "source_roots": ["app"],
        "design_root": "design",
        "features": "",
    }
    data = {"projects": {"demo": dict(entry)}}

    result = packconfig._apply_sidecar_defaults(tmp_path, data)

    assert result["projects"]["demo"] == entry
    assert packconfig.sidecar_dir(tmp_path, entry) is None


def test_sidecar_dir_supports_absolute_and_home_paths(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))

    assert packconfig.sidecar_dir(
        tmp_path, {"sidecar_root": str(tmp_path / "abs" / "vault")}
    ) == (tmp_path / "abs" / "vault").resolve()
    assert packconfig.sidecar_dir(
        tmp_path, {"sidecar_root": "~/vault"}
    ) == (home / "vault").resolve()
    assert packconfig.sidecar_dir(tmp_path, {"sidecar_root": "  "}) is None


# --- leak detection --------------------------------------------------------


def test_find_sidecar_leaks_flags_forbidden_and_passes_normal_paths():
    entry = {}
    paths = [
        "design/overlay.json",
        "docs/specs/01-core.md",
        "tests/features/a.feature",
        "src/extra.feature",
        "AGENTS.md",
        "PROJECT.md",
        ".swarmforge.json",
        ".swarmforge/cfg",
        "app/core.py",
        "tests/unit/test_core.py",
    ]

    leaks = packconfig.find_sidecar_leaks(paths, entry)

    assert leaks == sorted(
        [
            "design/overlay.json",
            "docs/specs/01-core.md",
            "tests/features/a.feature",
            "src/extra.feature",
            "AGENTS.md",
            "PROJECT.md",
            ".swarmforge.json",
            ".swarmforge/cfg",
        ]
    )


def test_find_sidecar_leaks_normalizes_and_honours_custom_forbidden_paths():
    entry = {"sidecar_forbidden_paths": ["private/", "SECRET.md"]}
    paths = [
        ".\\design\\overlay.json",
        "./private/notes.txt",
        "private",
        "SECRET.md",
        "design/overlay.json",
        "app/core.py",
        "  ",
        "././app/core.py",
    ]

    leaks = packconfig.find_sidecar_leaks(paths, entry)

    # Custom rules replace the defaults, so `design/` is no longer forbidden.
    assert leaks == sorted(["private/notes.txt", "private", "SECRET.md"])
    assert "design/overlay.json" not in leaks


def test_find_sidecar_leaks_defaults_when_list_is_not_configured():
    entry = {"sidecar_forbidden_paths": None}

    assert packconfig.find_sidecar_leaks(
        ["design/overlay.json", "AGENTS.md"], entry
    ) == ["AGENTS.md", "design/overlay.json"]
    assert packconfig.DEFAULT_SIDECAR_FORBIDDEN_PATHS == (
        "design/",
        "docs/specs/",
        "tests/features/",
        "AGENTS.md",
        "PROJECT.md",
        ".swarmforge.json",
        ".swarmforge/",
    )
    assert packconfig.DEFAULT_SIDECAR_FORBIDDEN_SUFFIXES == (".feature",)
