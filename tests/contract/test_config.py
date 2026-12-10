"""Rules 32 and 35 — one config rule for every tool.

Precedence is `SWARM_CONFIG` > `config/pack.local.json` >
`config/pack.json`, values may carry the `<PACK>` token, a missing config names
the installer instead of raising a traceback, and `design_root` selects the
project-owned design folder with the legacy path as fallback.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PACK / "tools" / "shared"))

import packconfig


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


def _project(base: Path | None = None, **extra) -> dict:
    """A minimal project entry; absolute under `base`, else with <PACK> tokens."""
    root = f"{base}/demo" if base else "<PACK>/demo"
    tmp = f"{base}/tmp/demo" if base else "<PACK>/tmp/demo"
    entry = {"project_root": root, "source_roots": ["app"], "artifacts_root": tmp}
    entry.update(extra)
    return entry


def test_local_config_wins_over_the_legacy_file(tmp_path):
    _write_config(tmp_path / "config" / "pack.json", demo=_project())
    local = _write_config(tmp_path / "config" / "pack.local.json", demo=_project())

    assert packconfig.config_path(tmp_path) == local


def test_legacy_config_is_the_fallback(tmp_path):
    legacy = _write_config(tmp_path / "config" / "pack.json", demo=_project())

    assert packconfig.config_path(tmp_path) == legacy


def test_env_override_wins_over_both(tmp_path, monkeypatch):
    custom = _write_config(tmp_path / "elsewhere" / "custom.json", demo=_project())
    monkeypatch.setenv("SWARM_CONFIG", str(custom))

    assert packconfig.config_path(PACK) == custom.resolve()


def test_missing_config_names_the_installer(tmp_path, monkeypatch):
    monkeypatch.delenv("SWARM_CONFIG", raising=False)

    with pytest.raises(packconfig.ConfigError) as error:
        packconfig.config_path(tmp_path)

    assert "tools/install.py" in str(error.value)


def test_pack_token_expands_to_the_pack_root(tmp_path):
    _write_config(tmp_path / "config" / "pack.json", demo=_project())
    config = packconfig.load(tmp_path)

    assert config["projects"]["demo"]["project_root"] == f"{tmp_path}/demo"
    assert config["projects"]["demo"]["artifacts_root"] == f"{tmp_path}/tmp/demo"


def test_select_prefers_the_selector_then_the_default(tmp_path, monkeypatch):
    _write_config(tmp_path / "config" / "pack.json", demo=_project())
    config = packconfig.load(tmp_path)

    monkeypatch.setenv("PACK_PROJECT", "demo")
    assert packconfig.select(config) == ("demo", "PACK_PROJECT")

    monkeypatch.delenv("PACK_PROJECT")
    assert packconfig.select(config) == ("demo", "default_project")


def test_select_rejects_an_unknown_project(tmp_path, monkeypatch):
    _write_config(tmp_path / "config" / "pack.json", demo=_project())
    config = packconfig.load(tmp_path)

    monkeypatch.setenv("PACK_PROJECT", "ghost")

    with pytest.raises(packconfig.ConfigError) as error:
        packconfig.select(config)

    assert "ghost" in str(error.value)


def test_env_reports_the_project_owned_design_folder(run_tool, tmp_path):
    config = _write_config(
        tmp_path / "config" / "pack.json",
        demo=_project(tmp_path, design_root="design"),
    )

    result = run_tool(
        "tools/design/arch.py",
        "env",
        env={"SWARM_CONFIG": str(config), "PACK_PROJECT": "demo"},
    )

    assert result.returncode == 0, result.stderr
    assert f"design:       {tmp_path}/demo/design" in result.stdout
    assert "legacy" not in result.stdout


def test_env_warns_about_the_legacy_design_folder(run_tool, tmp_path):
    config = _write_config(tmp_path / "config" / "pack.json", demo=_project(tmp_path))

    result = run_tool(
        "tools/design/arch.py",
        "env",
        env={"SWARM_CONFIG": str(config), "PACK_PROJECT": "demo"},
    )

    assert result.returncode == 0, result.stderr
    assert "warning:" in result.stdout
    assert "legacy design path" in result.stdout


def test_a_missing_config_fails_with_a_sentence_not_a_traceback(run_tool, tmp_path):
    result = run_tool(
        "tools/design/arch.py",
        "env",
        env={"SWARM_CONFIG": str(tmp_path / "does-not-exist.json")},
    )

    assert result.returncode == 1
    assert "tools/install.py" in result.stderr
    assert "Traceback" not in result.stderr


def _reload_paths():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "paths_under_test", PACK / "tools" / "design" / "paths.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_paths_resolve_the_design_folder_from_design_root(tmp_path, monkeypatch):
    config = _write_config(
        tmp_path / "config" / "pack.json",
        demo=_project(tmp_path, design_root="design"),
    )
    monkeypatch.setenv("SWARM_CONFIG", str(config))
    monkeypatch.setenv("PACK_PROJECT", "demo")

    paths = _reload_paths()

    assert paths.LEGACY_DESIGN is False
    assert paths.RUNTIME.name == "runtime.json"
    assert paths.DESIGN.name == "overlay.json"
    assert paths.POLICY.name == "policy.json"


def test_paths_fall_back_to_the_legacy_design_files(tmp_path, monkeypatch):
    config = _write_config(tmp_path / "config" / "pack.json", demo=_project(tmp_path))
    monkeypatch.setenv("SWARM_CONFIG", str(config))
    monkeypatch.setenv("PACK_PROJECT", "demo")

    paths = _reload_paths()

    assert paths.LEGACY_DESIGN is True
    assert paths.DESIGN.name == "design.json"
    # A project that never adopted `design_root` keeps the policy file it has
    # always read; this is the last-resort fallback, not a second config key.
    assert paths.POLICY.name == "umlview.json"


def test_paths_read_the_configured_policy_file(tmp_path, monkeypatch):
    """`policy_file` is the one pointer now; the design folder is only the default."""
    config = _write_config(
        tmp_path / "config" / "pack.json",
        demo=_project(
            tmp_path,
            design_root="design",
            policy_file="design/rules/custom-policy.json",
        ),
    )
    monkeypatch.setenv("SWARM_CONFIG", str(config))
    monkeypatch.setenv("PACK_PROJECT", "demo")

    paths = _reload_paths()

    assert paths.LEGACY_DESIGN is False
    assert paths.POLICY == (
        (tmp_path / "demo" / "design" / "rules" / "custom-policy.json").resolve()
    )


def test_project_swarmforge_json_layers_under_local_config(tmp_path):
    proj = tmp_path / "demo"
    (proj / "app").mkdir(parents=True)
    (proj / ".swarmforge.json").write_text(
        json.dumps(
            {
                "unit_paths": "tests/from_proj",
                "baseline_file": "baseline.json",
                "gates": {"unit": ["pytest"], "extra": ["echo", "hi"]},
                "thresholds": {"crap": 8},
            }
        ),
        encoding="utf-8",
    )
    _write_config(
        tmp_path / "config" / "pack.local.json",
        demo=_project(
            tmp_path,
            unit_paths="tests/from_local",
            gates={"unit": ["uv", "run", "pytest"]},
        ),
    )

    loaded = packconfig.load(tmp_path)
    demo = loaded["projects"]["demo"]

    assert demo["unit_paths"] == "tests/from_local"
    assert demo["baseline_file"] == "baseline.json"
    assert demo["gates"]["unit"] == ["uv", "run", "pytest"]
    assert demo["gates"]["extra"] == ["echo", "hi"]
    assert loaded["thresholds"]["crap"] == 8


def test_swarm_wb_redirects_artifacts_root_and_gate_paths(tmp_path, monkeypatch):
    _write_config(
        tmp_path / "config" / "pack.local.json",
        demo=_project(
            tmp_path,
            gates={
                "coverage": [
                    "coverage",
                    "run",
                    "--data-file",
                    "<PACK>/tmp/demo/.coverage",
                ]
            },
        ),
    )
    monkeypatch.setenv("SWARM_WB", "wb-42")

    loaded = packconfig.load(tmp_path)
    expected = str((tmp_path / "tmp" / "wb" / "wb-42" / "gates").resolve())

    assert loaded["projects"]["demo"]["artifacts_root"] == expected
    assert (
        loaded["projects"]["demo"]["gates"]["coverage"][-1] == f"{expected}/.coverage"
    )


def test_artifacts_dir_resolves_workbench_gates_bucket(tmp_path, monkeypatch):
    """A workbench owns tool output in `gates/`, never legacy `artifacts/`."""
    entry = {"project_root": "proj", "artifacts_root": "tmp"}
    monkeypatch.delenv("SWARM_ARTIFACTS_DIR", raising=False)
    monkeypatch.setenv("SWARM_WB", "wb-g")

    assert (
        packconfig.artifacts_dir(tmp_path, entry)
        == (tmp_path / "tmp" / "wb" / "wb-g" / "gates").resolve()
    )

    # An explicit SWARM_ARTIFACTS_DIR still wins over the workbench bucket.
    monkeypatch.setenv("SWARM_ARTIFACTS_DIR", str(tmp_path / "explicit"))
    assert (
        packconfig.artifacts_dir(tmp_path, entry) == (tmp_path / "explicit").resolve()
    )

    # No workbench: the project's own artifacts_root is unchanged.
    monkeypatch.delenv("SWARM_ARTIFACTS_DIR")
    monkeypatch.delenv("SWARM_WB")
    project = tmp_path / "proj"
    assert (
        packconfig.artifacts_dir(tmp_path, entry, project)
        == (project / "tmp").resolve()
    )


def test_select_auto_detects_project_from_cwd(tmp_path, monkeypatch):
    monkeypatch.delenv("PACK_PROJECT", raising=False)
    root = tmp_path / "repo"
    (root / "svc_a" / "app").mkdir(parents=True)
    (root / "svc_b" / "app").mkdir(parents=True)
    _write_config(
        tmp_path / "config" / "pack.json",
        svc_a={
            "project_root": str(root),
            "source_roots": ["svc_a/app"],
            "gates_cwd": "svc_a",
        },
        svc_b={
            "project_root": str(root),
            "source_roots": ["svc_b/app"],
            "gates_cwd": "svc_b",
        },
    )
    config = packconfig.load(tmp_path)

    assert packconfig.select(config, pack=tmp_path, cwd=root / "svc_b" / "app") == (
        "svc_b",
        "cwd",
    )
    # The shared checkout root ties: re-pinned from a silent `default_project`
    # to a loud error, because guessing "svc_a" is how a control-server
    # worktree was once resolved as deepstream.
    with pytest.raises(packconfig.ConfigError) as error:
        packconfig.select(config, pack=tmp_path, cwd=root)

    assert "svc_a" in str(error.value)
    assert "svc_b" in str(error.value)
    assert "PACK_PROJECT" in str(error.value)


def _git(args: list[str], cwd: Path) -> str:
    """Run one git command in a throwaway repository under `tmp_path`."""
    result = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


def _make_repo(root: Path, paths: list[str]) -> Path:
    """A committed repository holding one file per relative path.

    An initial commit is required: `git worktree add` refuses a repository
    that has no HEAD to point at.
    """
    root.mkdir(parents=True, exist_ok=True)
    _git(["init", "-q"], root)
    _git(["config", "user.email", "test@example.com"], root)
    _git(["config", "user.name", "Test"], root)
    for rel in paths:
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n", encoding="utf-8")
    _git(["add", "-A"], root)
    _git(["commit", "-q", "-m", "init"], root)
    return root


def _linked_worktree(repo: Path, name: str) -> Path:
    """The `sf wb create --worktree` shape: a worktree beside the pack.

    The branch needs a name of its own: git rejects a leading dot there, while
    the worktree directory (``.wt-<id>`` in the pack) keeps it.
    """
    path = repo.parent / name
    branch = f"wt-{name.lstrip('.')}"
    _git(["worktree", "add", "-q", "-b", branch, str(path)], repo)
    return path


def test_select_resolves_a_linked_worktree_to_its_project(tmp_path, monkeypatch):
    """A worktree sits outside `project_root`; its repository still names the owner."""
    monkeypatch.delenv("PACK_PROJECT", raising=False)
    repo = _make_repo(tmp_path / "repo", ["svc/app/main.py"])
    worktree = _linked_worktree(repo, ".wt-only")
    _write_config(
        tmp_path / "config" / "pack.json",
        svc={"project_root": str(repo), "source_roots": ["svc/app"]},
    )
    config = packconfig.load(tmp_path)

    assert packconfig.select(config, pack=tmp_path, cwd=worktree / "svc" / "app") == (
        "svc",
        "cwd",
    )


def test_select_tells_two_projects_apart_inside_one_worktree(tmp_path, monkeypatch):
    """Both entries name one checkout, so the subtree path is what disambiguates."""
    monkeypatch.delenv("PACK_PROJECT", raising=False)
    repo = _make_repo(tmp_path / "repo", ["svc_a/app/a.py", "svc_b/app/b.py"])
    worktree = _linked_worktree(repo, ".wt-shared")
    _write_config(
        tmp_path / "config" / "pack.json",
        svc_a={
            "project_root": str(repo),
            "source_roots": ["svc_a/app"],
            "lint_paths": "svc_a",
        },
        svc_b={
            "project_root": str(repo),
            "source_roots": ["svc_b/app"],
            "lint_paths": "svc_b",
        },
    )
    config = packconfig.load(tmp_path)

    assert packconfig.select(config, pack=tmp_path, cwd=worktree / "svc_b" / "app") == (
        "svc_b",
        "cwd",
    )
    assert packconfig.select(config, pack=tmp_path, cwd=worktree / "svc_a") == (
        "svc_a",
        "cwd",
    )
    # The main checkout resolves the same way; only the path prefix differs.
    assert packconfig.select(config, pack=tmp_path, cwd=repo / "svc_a" / "app") == (
        "svc_a",
        "cwd",
    )


def test_select_refuses_a_worktree_root_two_projects_claim(tmp_path, monkeypatch):
    monkeypatch.delenv("PACK_PROJECT", raising=False)
    repo = _make_repo(tmp_path / "repo", ["svc_a/app/a.py", "svc_b/app/b.py"])
    worktree = _linked_worktree(repo, ".wt-shared")
    _write_config(
        tmp_path / "config" / "pack.json",
        svc_a={
            "project_root": str(repo),
            "source_roots": ["svc_a/app"],
            "lint_paths": "svc_a",
        },
        svc_b={
            "project_root": str(repo),
            "source_roots": ["svc_b/app"],
            "lint_paths": "svc_b",
        },
    )
    config = packconfig.load(tmp_path)

    for ambiguous in (worktree, repo):
        with pytest.raises(packconfig.ConfigError) as error:
            packconfig.select(config, pack=tmp_path, cwd=ambiguous)

        assert "svc_a" in str(error.value)
        assert "svc_b" in str(error.value)
        assert "PACK_PROJECT" in str(error.value)


def test_select_keeps_the_default_outside_every_checkout(tmp_path, monkeypatch):
    """The pack root is not a project checkout, so `default_project` still applies."""
    monkeypatch.delenv("PACK_PROJECT", raising=False)
    repo = _make_repo(tmp_path / "repo", ["svc/app/main.py"])
    _write_config(
        tmp_path / "config" / "pack.json",
        svc={"project_root": str(repo), "source_roots": ["svc/app"]},
    )
    config = packconfig.load(tmp_path)

    assert packconfig.select(config, pack=tmp_path, cwd=tmp_path) == (
        "svc",
        "default_project",
    )


def test_select_without_git_falls_back_to_the_path_rule(tmp_path, monkeypatch):
    """A checkout on a machine without git must still resolve, never crash."""
    monkeypatch.delenv("PACK_PROJECT", raising=False)
    repo = _make_repo(tmp_path / "repo", ["svc/app/main.py"])
    _write_config(
        tmp_path / "config" / "pack.json",
        svc={"project_root": str(repo), "source_roots": ["svc/app"]},
    )
    config = packconfig.load(tmp_path)
    no_git = tmp_path / "nobin"
    no_git.mkdir()
    monkeypatch.setenv("PATH", str(no_git))

    assert packconfig.select(config, pack=tmp_path, cwd=repo / "svc" / "app") == (
        "svc",
        "cwd",
    )


def test_select_outside_a_repository_falls_back_to_the_path_rule(tmp_path, monkeypatch):
    monkeypatch.delenv("PACK_PROJECT", raising=False)
    root = tmp_path / "plain"
    (root / "svc" / "app").mkdir(parents=True)
    _write_config(
        tmp_path / "config" / "pack.json",
        svc={"project_root": str(root), "source_roots": ["svc/app"]},
    )
    config = packconfig.load(tmp_path)

    assert packconfig.select(config, pack=tmp_path, cwd=root / "svc" / "app") == (
        "svc",
        "cwd",
    )
