"""Zero-leak sidecar installs and refusal guards for repo-writing tools.

Rules pinned here:

- `install.py apply --sidecar` keeps config vault paths inside the pack (or an
  explicit custom vault) and never creates or modifies a byte in the project;
- `--scaffold` with `--sidecar` still never writes harness files into the repo;
- `init_docs.py` refuses to write AGENTS.md/PROJECT.md into a sidecar-mode repo
  without `--force`, and still writes outside the repo or with `--force`;
- `export_contract.py` refuses to export into a sidecar-mode repo without
  `--force`.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]


def _module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _write(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _snapshot(root: Path) -> dict:
    if not root.exists():
        return {"dirs": [], "files": {}}
    dirs = sorted(
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.is_dir()
    )
    files = {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }
    return {"dirs": dirs, "files": files}


def _install_pack(tmp_path: Path) -> Path:
    pack = tmp_path / "pack"
    _write(
        pack / "examples" / "design" / "runtime.json",
        json.dumps(
            {
                "title": "<project> — runtime architecture",
                "canvas": [1200, 700],
                "zones": [],
                "nodes": [],
                "edges": [],
            }
        ),
    )
    _write(pack / "examples" / "design" / "overlay.json", "{}")
    _write(
        pack / "examples" / "design" / "policy.json",
        json.dumps(
            {
                "title": "<project>",
                "root": "app",
                "prefix": "",
                "order": [],
                "levels": [],
                "foreign": [],
                "edge_kinds": {},
                "omit": [],
                "proposals": [],
            }
        ),
    )
    _write(
        pack / "PROJECT.md.example",
        "# <name>\n\nproject: <project_root>\n"
        "docs: <docs_root>\ndesign: <design_root>\nartifacts: <artifacts_root>\n",
    )
    _write(pack / ".gitignore", "tmp/\n")
    return pack


def _project_tree(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    _write(root / "app" / "demo" / "core.py", "class Thing:\n    pass\n")
    _write(root / "tests" / "unit" / "test_core.py", "def test_x():\n    pass\n")
    _write(root / "tests" / "features" / "demo.feature", "Feature: demo\n")
    _write(root / "docs" / "specs" / "01-demo.md", "# demo\n")
    return root


def _read_config(pack: Path) -> dict:
    return json.loads(
        (pack / "config" / "pack.local.json").read_text(encoding="utf-8")
    )


def test_apply_sidecar_auto_writes_vault_only_and_leaves_project_untouched(
    tmp_path, monkeypatch
):
    install = _module("install_sidecar_auto", PACK / "tools" / "install.py")
    pack = _install_pack(tmp_path)
    project = _project_tree(tmp_path)
    monkeypatch.setattr(install, "PACK", pack)
    before = _snapshot(project)

    code = install.main(
        ["apply", "--root", str(project), "--name", "demo", "--sidecar"]
    )

    assert code == 0
    assert _snapshot(project) == before
    vault = pack / "local" / "vault" / "demo"
    for filename in ("runtime.json", "overlay.json", "policy.json"):
        assert (vault / "design" / filename).is_file()
    assert (vault / "docs" / "specs").is_dir()
    assert (vault / "features").is_dir()
    runner = vault / "acceptance" / "run_acceptance.py"
    assert runner.is_file()
    runner_text = runner.read_text(encoding="utf-8")
    assert "SWARM_WORKDIR" in runner_text
    assert "SWARM_ARTIFACTS_DIR" in runner_text

    entry = _read_config(pack)["projects"]["demo"]
    expected_root = "<PACK>/local/vault/demo"
    assert entry["sidecar_root"] == expected_root
    assert entry["docs_root"] == f"{expected_root}/docs"
    assert entry["design_root"] == f"{expected_root}/design"
    assert entry["policy_file"] == f"{expected_root}/design/policy.json"
    assert entry["features"] == f"{expected_root}/features"
    assert entry["baseline_file"] == f"{expected_root}/baseline.json"
    assert entry["gates"]["acceptance"] == [
        "python3",
        f"{expected_root}/acceptance/run_acceptance.py",
    ]
    assert (
        entry["acceptance_command"]
        == f"python3 {expected_root}/acceptance/run_acceptance.py"
    )
    assert (pack / "PROJECT.md").is_file()
    assert (pack / "tmp" / "demo").is_dir()


def test_apply_sidecar_explicit_path_uses_that_vault(tmp_path, monkeypatch):
    install = _module("install_sidecar_custom", PACK / "tools" / "install.py")
    pack = _install_pack(tmp_path)
    project = _project_tree(tmp_path)
    custom = tmp_path / "custom_vault"
    monkeypatch.setattr(install, "PACK", pack)
    before = _snapshot(project)

    code = install.main(
        [
            "apply",
            "--root",
            str(project),
            "--name",
            "demo",
            "--sidecar",
            str(custom),
        ]
    )

    assert code == 0
    assert _snapshot(project) == before
    resolved = str(custom.resolve())
    for filename in ("runtime.json", "overlay.json", "policy.json"):
        assert (custom / "design" / filename).is_file()
    assert (custom / "docs" / "specs").is_dir()
    assert (custom / "features").is_dir()
    assert (custom / "acceptance" / "run_acceptance.py").is_file()
    assert not (pack / "local" / "vault" / "demo").exists()

    entry = _read_config(pack)["projects"]["demo"]
    assert entry["sidecar_root"] == resolved
    assert entry["docs_root"] == f"{resolved}/docs"
    assert entry["design_root"] == f"{resolved}/design"
    assert entry["policy_file"] == f"{resolved}/design/policy.json"
    assert entry["features"] == f"{resolved}/features"
    assert entry["baseline_file"] == f"{resolved}/baseline.json"
    assert entry["acceptance_command"] == (
        f"python3 {resolved}/acceptance/run_acceptance.py"
    )


def test_apply_sidecar_with_scaffold_never_touches_the_repo(tmp_path, monkeypatch):
    install = _module("install_sidecar_scaffold", PACK / "tools" / "install.py")
    pack = _install_pack(tmp_path)
    project = _project_tree(tmp_path)
    monkeypatch.setattr(install, "PACK", pack)
    before = _snapshot(project)

    code = install.main(
        [
            "apply",
            "--root",
            str(project),
            "--name",
            "demo",
            "--sidecar",
            "--scaffold",
        ]
    )

    assert code == 0
    assert _snapshot(project) == before
    assert not (project / "pyproject.toml").exists()
    assert not (project / ".gitignore").exists()
    assert not (project / "design").exists()
    vault = pack / "local" / "vault" / "demo"
    assert (vault / "docs" / "specs" / "01-core.md").is_file()
    assert (vault / "design" / "runtime.json").is_file()


def _sidecar_config(tmp_path: Path, project: Path) -> Path:
    config = {
        "selector_env": "PACK_PROJECT",
        "default_project": "demo",
        "projects": {
            "demo": {
                "project_root": str(project),
                "sidecar_root": "<PACK>/local/vault/demo",
                "source_roots": ["app"],
                "unit_paths": "tests/unit",
                "features": "<PACK>/local/vault/demo/features",
                "docs_root": "<PACK>/local/vault/demo/docs",
                "design_root": "<PACK>/local/vault/demo/design",
                "policy_file": "<PACK>/local/vault/demo/design/policy.json",
            }
        },
    }
    path = tmp_path / "pack.local.json"
    _write(path, json.dumps(config))
    return path


def _prepare_env(monkeypatch, config_path: Path) -> None:
    monkeypatch.setenv("SWARM_CONFIG", str(config_path))
    monkeypatch.delenv("PACK_PROJECT", raising=False)
    monkeypatch.delenv("SWARM_ARTIFACTS_DIR", raising=False)
    monkeypatch.delenv("SWARM_WB", raising=False)


def test_init_docs_refuses_sidecar_repo_then_allows_force_or_outside(
    tmp_path, monkeypatch, capsys
):
    module = _module("init_docs_sidecar_guard", PACK / "tools" / "init_docs.py")
    project = _project_tree(tmp_path)
    config_path = _sidecar_config(tmp_path, project)
    _prepare_env(monkeypatch, config_path)
    before = _snapshot(project)

    code = module.main(["--project", "demo"])

    assert code == 1
    err = capsys.readouterr().err
    assert "refused" in err
    assert "sidecar" in err
    assert _snapshot(project) == before

    explicit = module.main(["--project", "demo", "--target", str(project)])
    assert explicit == 1
    assert _snapshot(project) == before

    outside = tmp_path / "outside"
    outside.mkdir()
    assert module.main(["--project", "demo", "--target", str(outside)]) == 0
    assert (outside / "AGENTS.md").is_file()
    assert (outside / "PROJECT.md").is_file()
    assert _snapshot(project) == before

    assert module.main(["--project", "demo", "--force"]) == 0
    assert (project / "AGENTS.md").is_file()
    assert (project / "PROJECT.md").is_file()


def _export_pack(tmp_path: Path) -> tuple[Path, Path, Path]:
    pack = tmp_path / "pack"
    project = tmp_path / "proj"
    _write(project / "app" / "core" / "__init__.py")
    _write(project / "app" / "__init__.py")
    _write(project / "app" / "core" / "mathx.py", "def add(a, b):\n    return a + b\n")
    _write(project / "tests" / "unit" / "test_mathx.py", "def test_add():\n    assert 1\n")
    _write(project / "tests" / "features" / "demo.feature", "Feature: demo\n")
    _write(project / "tests" / "acceptance" / "run_acceptance.py", "print('ok')\n")
    _write(project / "design" / "policy.json", json.dumps({"levels": [["core"]]}))
    _write(project / "design" / "baseline.json", "{}\n")
    config = {
        "selector_env": "PACK_PROJECT",
        "default_project": "demo",
        "thresholds": {"crap": 9.5, "dry": 0.78, "min_lines": 4, "min_nodes": 20},
        "projects": {
            "demo": {
                "project_root": str(project),
                "sidecar_root": "<PACK>/local/vault/demo",
                "source_roots": ["app"],
                "unit_paths": "tests/unit",
                "features": "tests/features",
                "docs_root": "docs",
                "design_root": "design",
                "policy_file": "design/policy.json",
                "baseline_file": "design/baseline.json",
            }
        },
    }
    config_path = pack / "config" / "pack.local.json"
    _write(config_path, json.dumps(config))
    return pack, project, config_path


def test_export_contract_refuses_sidecar_repo_without_force(
    tmp_path, monkeypatch, capsys
):
    module = _module(
        "export_contract_sidecar_guard", PACK / "tools" / "export_contract.py"
    )
    pack, project, config_path = _export_pack(tmp_path)
    monkeypatch.setattr(module, "PACK", pack)
    _prepare_env(monkeypatch, config_path)
    monkeypatch.chdir(tmp_path)
    before = _snapshot(project)

    code = module.main(["--project", "demo"])

    assert code == 1
    err = capsys.readouterr().err
    assert "refused" in err
    assert "sidecar" in err
    assert _snapshot(project) == before

    inside = project / "nested"
    assert module.main(["--project", "demo", "--target", str(inside)]) == 1
    assert not inside.exists()
    assert _snapshot(project) == before

    staging = tmp_path / "staging"
    assert module.main(["--project", "demo", "--target", str(staging)]) == 0
    assert (staging / "AGENTS.md").is_file()
    assert _snapshot(project) == before

    assert module.main(["--project", "demo", "--force"]) == 0
    assert (project / "AGENTS.md").is_file()
    assert (project / "Makefile").is_file()


def test_detect_artifact_mode_classifies_in_repo_hybrid_and_sidecar_without_walking_heavy_dirs(
    tmp_path, monkeypatch
):
    install = _module("install_mode_preflight", PACK / "tools" / "install.py")
    preflight = _module("preflight_skip_dirs", PACK / "tools" / "preflight.py")
    pack = _install_pack(tmp_path)
    monkeypatch.setattr(install, "PACK", pack)

    # 1) Restricted repo: absent artifacts even when node_modules holds decoys
    restricted = tmp_path / "restricted-app"
    _write(restricted / "src" / "app.py", "def run():\n    return 1\n")
    _write(
        restricted / "node_modules" / "pkg" / "design" / "policy.json",
        "{}",
    )
    _write(
        restricted / ".venv" / "lib" / "docs" / "specs" / "01-fake.md",
        "# fake\n",
    )
    report_sidecar = install.detect(restricted)
    assert report_sidecar["recommended_mode"] == "sidecar"
    assert report_sidecar["detected_in_repo_artifacts"] == []
    assert report_sidecar["sidecar_vault_exists"] is False

    # Non-git fallback in preflight._repo_files skips heavy vendor/cache dirs
    scanned = preflight._repo_files(restricted)
    assert scanned == ["src/app.py"]

    # 2) Repo carrying SwarmForge artifacts with no sidecar vault -> in-repo
    in_repo = tmp_path / "mature-app"
    _write(in_repo / "app" / "core.py", "class Core:\n    pass\n")
    _write(in_repo / "design" / "policy.json", "{}")
    _write(in_repo / "tests" / "features" / "flow.feature", "Feature: flow\n")
    report_in_repo = install.detect(in_repo)
    assert report_in_repo["recommended_mode"] == "in-repo"
    assert "design/policy.json" in report_in_repo["detected_in_repo_artifacts"]
    assert "tests/features/*.feature" in report_in_repo["detected_in_repo_artifacts"]
    assert report_in_repo["sidecar_vault_exists"] is False

    # 3) Both in-repo artifacts and local vault present -> hybrid
    _write(
        pack / "local" / "vault" / "mature-app" / "docs" / "specs" / "01-core.md",
        "# core\n",
    )
    report_hybrid = install.detect(in_repo)
    assert report_hybrid["recommended_mode"] == "hybrid"
    assert report_hybrid["sidecar_vault_exists"] is True
    assert "recommended_mode: `hybrid`" in install.brief(report_hybrid)

    # 4) Multi-service repo: artifacts live one level down inside service dirs,
    # while a node_modules decoy at the same depth must not be traversed.
    multi = tmp_path / "multi-service"
    _write(multi / "service-a" / "design" / "policy.json", "{}")
    _write(
        multi / "service-a" / "tests" / "features" / "flow.feature",
        "Feature: flow\n",
    )
    _write(
        multi / "node_modules" / "pkg" / "design" / "policy.json",
        "{}",
    )
    report_multi = install.detect(multi)
    assert report_multi["recommended_mode"] == "in-repo"
    assert (
        "service-a/design/policy.json"
        in report_multi["detected_in_repo_artifacts"]
    )
    assert (
        "service-a/tests/features/*.feature"
        in report_multi["detected_in_repo_artifacts"]
    )
    assert all(
        "node_modules" not in item
        for item in report_multi["detected_in_repo_artifacts"]
    )


def test_apply_answers_defaults_to_auto_concurrency_weighted_admission_and_worktrees(
    tmp_path, monkeypatch
):
    install = _module("install_auto_conc", PACK / "tools" / "install.py")
    packschema = _module(
        "packschema_auto_conc", PACK / "tools" / "shared" / "packschema.py"
    )
    pack = _install_pack(tmp_path)
    project = _project_tree(tmp_path)
    monkeypatch.setattr(install, "PACK", pack)

    install.apply_answers(
        pack,
        {
            "name": "demo",
            "root": str(project),
            "source_roots": ["app"],
            "sidecar": "auto",
        },
    )
    cfg = _read_config(pack)
    errors, warnings = packschema.validate(cfg, packschema.load(PACK))
    assert errors == []
    assert warnings == []
    assert cfg["concurrency"]["max_agents"] == "auto"
    assert cfg["concurrency"]["max_worktrees"] == 32
    assert cfg["admission"]["weighted"] is True
    assert cfg["admission"]["memory_floor_mb"] == 1500
    assert cfg["projects"]["demo"]["worktree_mode"] is True
