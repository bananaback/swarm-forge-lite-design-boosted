"""Contract tests for the self-contained sidecar vault CLI (``tools/vault.py``).

Rules pinned here:

- ``default_vault_path`` rejects every project name that could escape the vault
  root and resolves under ``<pack>/local/vault/<project>``;
- ``init_vault`` scaffolds design/specs/features/acceptance *inside* the vault,
  never clobbers existing files, never touches the target application repo,
  and can optionally initialize git;
- the generated ``acceptance/run_acceptance.py`` parses and runs standalone,
  prepending ``SWARM_WORKDIR`` and writing artifacts under
  ``SWARM_ARTIFACTS_DIR`` (or the vault's own ``tmp/``);
- ``audit_repo_zero_leak`` passes a clean app repo and names exact leaks for
  tracked *and* untracked sidecar artifacts;
- ``vault_status`` reports sidecar mode, file counts, and zero-leak state;
- the CLI supports ``init``, ``status --json``, ``audit`` (0 clean / 1 leak),
  and ``--help``.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[1]
RUNNER = PACK / "tools" / "vault.py"


def _module():
    spec = importlib.util.spec_from_file_location("vault_tool_under_test", RUNNER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _config(project_root: Path, *, sidecar_root: str | Path | None = None, name: str = "demo") -> dict:
    entry: dict = {"project_root": str(project_root)}
    if sidecar_root is not None:
        entry["sidecar_root"] = str(sidecar_root)
    return {
        "selector_env": "PACK_PROJECT",
        "default_project": name,
        "projects": {name: entry},
    }


def _write_config(path: Path, project_root: Path, *, sidecar_root: str | Path | None = None, name: str = "demo") -> Path:
    path.write_text(json.dumps(_config(project_root, sidecar_root=sidecar_root, name=name)), encoding="utf-8")
    return path


def _clean_app(tmp_path: Path, name: str = "demo") -> Path:
    project = tmp_path / "workspace" / name
    (project / "app").mkdir(parents=True)
    (project / "tests" / "unit").mkdir(parents=True)
    (project / "app" / "main.py").write_text("def main():\n    return 0\n", encoding="utf-8")
    (project / "tests" / "unit" / "test_main.py").write_text(
        "def test_main():\n    assert True\n", encoding="utf-8"
    )
    return project


def _snapshot(root: Path) -> dict[str, bytes]:
    if not root.exists():
        return {}
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"git {' '.join(args)} failed: {result.stderr}"
    return result


def _init_git(root: Path) -> None:
    if shutil.which("git") is None:
        pytest.skip("git executable not available")
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "tests@example.com")
    _git(root, "config", "user.name", "Vault Tests")


def _commit_all(root: Path, message: str = "snapshot") -> None:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", message)


def _run_cli(*args: str, config: Path | None = None, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    for key in list(env):
        if key.startswith("SWARM_"):
            env.pop(key)
    env.pop("PACK_PROJECT", None)
    if config is not None:
        env["SWARM_CONFIG"] = str(config)
    env.update(extra_env or {})
    return subprocess.run(
        [sys.executable, str(RUNNER), *args],
        cwd=PACK,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


# ---------------------------------------------------------------------------
# default_vault_path
# ---------------------------------------------------------------------------


def test_default_vault_path_resolves_under_pack_local_vault(tmp_path):
    module = _module()
    pack = tmp_path / "pack"
    pack.mkdir()

    result = module.default_vault_path(pack, "demo")

    assert result == (pack / "local" / "vault" / "demo").resolve()


@pytest.mark.parametrize(
    "bad_name",
    [
        "",
        "   ",
        "bad name",
        "bad\tname",
        "bad\nname",
        "a/b",
        "a\\b",
        "..",
        "foo..bar",
        ".hidden",
        "../escape",
    ],
)
def test_default_vault_path_rejects_unsafe_project_names(tmp_path, bad_name):
    module = _module()
    pack = tmp_path / "pack"
    pack.mkdir()

    with pytest.raises(module.VaultError):
        module.default_vault_path(pack, bad_name)


# ---------------------------------------------------------------------------
# init_vault
# ---------------------------------------------------------------------------


def test_init_vault_scaffolds_inside_default_vault_and_never_touches_target(tmp_path):
    module = _module()
    pack = tmp_path / "pack"
    pack.mkdir()
    target = _clean_app(tmp_path)
    before = _snapshot(target)

    result = module.init_vault(pack, "demo")

    vault = (pack / "local" / "vault" / "demo").resolve()
    assert result["project"] == "demo"
    assert result["vault"] == str(vault)
    assert result["dry_run"] is False
    assert result["git_initialized"] is False
    assert result["kept"] == []
    assert set(result["created"]) >= {
        "design/overlay.json",
        "design/runtime.json",
        "design/policy.json",
        "docs/specs",
        "features",
        "acceptance/run_acceptance.py",
    }
    for filename in ("overlay.json", "runtime.json", "policy.json"):
        payload = json.loads((vault / "design" / filename).read_text(encoding="utf-8"))
        assert isinstance(payload, dict)
    policy = json.loads((vault / "design" / "policy.json").read_text(encoding="utf-8"))
    assert policy["levels"] == []
    assert policy["prefix"] == ""
    assert (vault / "docs" / "specs").is_dir()
    assert (vault / "features").is_dir()
    assert (vault / "acceptance" / "run_acceptance.py").is_file()
    # The scaffold is rooted entirely in the vault; the target repo is untouched.
    assert _snapshot(target) == before
    assert not (target / "design").exists()
    assert not (target / "features").exists()


def test_init_vault_never_overwrites_existing_files_and_is_idempotent(tmp_path):
    module = _module()
    pack = tmp_path / "pack"
    pack.mkdir()
    vault = (pack / "local" / "vault" / "demo").resolve()

    module.init_vault(pack, "demo")
    hand_written = '{"nodes": ["kept"], "edges": [], "annotations": {}}\n'
    (vault / "design" / "overlay.json").write_text(hand_written, encoding="utf-8")
    (vault / "docs" / "specs" / "01-core.md").write_text("# spec\n", encoding="utf-8")
    (vault / "features" / "x.feature").write_text("Feature: x\n", encoding="utf-8")
    (vault / "acceptance" / "run_acceptance.py").write_text(
        "print('custom')\n", encoding="utf-8"
    )

    second = module.init_vault(pack, "demo")

    assert second["created"] == []
    assert set(second["kept"]) >= {
        "design/overlay.json",
        "design/runtime.json",
        "design/policy.json",
        "docs/specs",
        "features",
        "acceptance/run_acceptance.py",
    }
    assert (vault / "design" / "overlay.json").read_text(encoding="utf-8") == hand_written
    assert (vault / "docs" / "specs" / "01-core.md").read_text(encoding="utf-8") == "# spec\n"
    assert (vault / "features" / "x.feature").read_text(encoding="utf-8") == "Feature: x\n"
    assert (
        vault / "acceptance" / "run_acceptance.py"
    ).read_text(encoding="utf-8") == "print('custom')\n"


def test_init_vault_dry_run_writes_nothing(tmp_path):
    module = _module()
    pack = tmp_path / "pack"
    pack.mkdir()

    result = module.init_vault(pack, "demo", init_git=True, dry_run=True)

    assert result["dry_run"] is True
    assert result["git_initialized"] is False
    assert not (pack / "local").exists()
    assert "design/overlay.json" in result["created"]


def test_init_vault_renders_examples_from_pack_when_present(tmp_path):
    module = _module()
    pack = tmp_path / "pack"
    examples = pack / "examples" / "design"
    examples.mkdir(parents=True)
    for name in ("overlay.json", "runtime.json", "policy.json"):
        shutil.copy(PACK / "examples" / "design" / name, examples / name)
    vault_path = tmp_path / "custom-vault"

    result = module.init_vault(pack, "demo", vault_path=vault_path)

    vault = vault_path.resolve()
    assert result["vault"] == str(vault)
    assert not (pack / "local").exists()
    policy = json.loads((vault / "design" / "policy.json").read_text(encoding="utf-8"))
    assert policy["title"] == "demo"
    runtime = json.loads((vault / "design" / "runtime.json").read_text(encoding="utf-8"))
    assert runtime["title"] == "demo — runtime architecture"
    assert (vault / "acceptance" / "run_acceptance.py").is_file()


def test_init_vault_optional_git_init(tmp_path):
    module = _module()
    if shutil.which("git") is None:
        pytest.skip("git executable not available")
    pack = tmp_path / "pack"
    pack.mkdir()

    result = module.init_vault(pack, "demo", init_git=True)

    vault = (pack / "local" / "vault" / "demo").resolve()
    assert result["git_initialized"] is True
    assert (vault / ".git").is_dir()
    # A second call keeps the repository and reports it initialized.
    again = module.init_vault(pack, "demo", init_git=True)
    assert again["git_initialized"] is True
    assert again["created"] == []


# ---------------------------------------------------------------------------
# generated acceptance runner
# ---------------------------------------------------------------------------


def test_generated_run_acceptance_parses_and_runs_standalone(tmp_path):
    module = _module()
    pack = tmp_path / "pack"
    pack.mkdir()
    module.init_vault(pack, "demo")
    vault = (pack / "local" / "vault" / "demo").resolve()
    runner = vault / "acceptance" / "run_acceptance.py"

    ast.parse(runner.read_text(encoding="utf-8"))

    env = {key: value for key, value in os.environ.items() if not key.startswith("SWARM_")}
    env.pop("PACK_PROJECT", None)
    first = subprocess.run(
        [sys.executable, str(runner)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert first.returncode == 0, first.stderr
    default_report = vault / "tmp" / "acceptance_report.json"
    assert default_report.is_file()
    report = json.loads(default_report.read_text(encoding="utf-8"))
    assert report["features"] == []
    assert report["sidecar_root"] == str(vault)


def test_generated_run_acceptance_honors_workdir_artifacts_and_env(tmp_path):
    module = _module()
    pack = tmp_path / "pack"
    pack.mkdir()
    module.init_vault(pack, "demo")
    vault = (pack / "local" / "vault" / "demo").resolve()
    runner = vault / "acceptance" / "run_acceptance.py"
    (vault / "features" / "demo.feature").write_text(
        "@smoke\nFeature: demo\n", encoding="utf-8"
    )
    (vault / "features" / "other.feature").write_text(
        "Feature: other\n", encoding="utf-8"
    )

    workdir = tmp_path / "worktree"
    workdir.mkdir()
    artifacts = tmp_path / "artifacts"
    sidecar_root = tmp_path / "alt-sidecar"
    (sidecar_root / "features").mkdir(parents=True)
    (sidecar_root / "features" / "alt.feature").write_text(
        "@smoke\nFeature: alt\n", encoding="utf-8"
    )

    env = {key: value for key, value in os.environ.items() if not key.startswith("SWARM_")}
    env.pop("PACK_PROJECT", None)
    env.update(
        {
            "SWARM_WORKDIR": str(workdir),
            "SWARM_ARTIFACTS_DIR": str(artifacts),
            "SWARM_SIDECAR_ROOT": str(sidecar_root),
            "SWARM_WORKERS": "3",
            "SWARM_ACCEPTANCE_TAG": "@smoke",
        }
    )

    result = subprocess.run(
        [sys.executable, str(runner)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    report_path = artifacts / "acceptance_report.json"
    assert report_path.is_file()
    assert not (vault / "tmp" / "acceptance_report.json").exists()
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["workdir"] == str(workdir.resolve())
    assert report["workdir_prepended"] is True
    assert report["sidecar_root"] == str(sidecar_root.resolve())
    assert report["artifacts_dir"] == str(artifacts.resolve())
    assert report["workers"] == 3
    assert report["acceptance_tag"] == "@smoke"
    assert report["features"] == ["alt.feature"]
    assert report["selected_features"] == ["alt.feature"]


# ---------------------------------------------------------------------------
# audit_repo_zero_leak
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("use_git", [False, True])
def test_audit_repo_zero_leak_passes_clean_app_repo(tmp_path, use_git):
    module = _module()
    pack = tmp_path / "pack"
    pack.mkdir()
    project = _clean_app(tmp_path)
    if use_git:
        _init_git(project)
        _commit_all(project)

    result = module.audit_repo_zero_leak(
        pack, project="demo", config=_config(project)
    )

    assert result["ok"] is True
    assert result["project"] == "demo"
    assert result["sidecar"] is False
    assert result["leaks"] == []
    assert result["project_root"] == str(project.resolve())


@pytest.mark.parametrize(
    "leak",
    [
        "design/overlay.json",
        "AGENTS.md",
        "tests/features/x.feature",
        ".swarmforge.json",
    ],
)
@pytest.mark.parametrize("tracked", [False, True])
def test_audit_repo_zero_leak_names_tracked_and_untracked_git_leaks(
    tmp_path, leak, tracked
):
    module = _module()
    pack = tmp_path / "pack"
    pack.mkdir()
    project = _clean_app(tmp_path)
    _init_git(project)
    _commit_all(project)

    leak_path = project / leak
    leak_path.parent.mkdir(parents=True, exist_ok=True)
    leak_path.write_text("{}" if leak.endswith(".json") else "leak\n", encoding="utf-8")
    if tracked:
        _git(project, "add", leak)
        _git(project, "commit", "-q", "-m", "leak")

    result = module.audit_repo_zero_leak(
        pack, project="demo", config=_config(project)
    )

    assert result["ok"] is False
    assert leak in result["leaks"]


def test_audit_repo_zero_leak_walks_non_git_working_tree(tmp_path):
    module = _module()
    pack = tmp_path / "pack"
    pack.mkdir()
    project = _clean_app(tmp_path)
    leaks = [
        "design/overlay.json",
        "AGENTS.md",
        "tests/features/x.feature",
        ".swarmforge.json",
        "nested/new.feature",
    ]
    for rel in leaks:
        path = project / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}" if rel.endswith(".json") else "leak\n", encoding="utf-8")

    result = module.audit_repo_zero_leak(
        pack, project="demo", config=_config(project)
    )

    assert result["ok"] is False
    assert set(leaks) <= set(result["leaks"])


def test_audit_repo_zero_leak_reports_sidecar_root(tmp_path):
    module = _module()
    pack = tmp_path / "pack"
    pack.mkdir()
    project = _clean_app(tmp_path)
    sidecar = tmp_path / "vaults" / "demo"
    sidecar.mkdir(parents=True)

    absolute = module.audit_repo_zero_leak(
        pack, project="demo", config=_config(project, sidecar_root=sidecar)
    )
    relative = module.audit_repo_zero_leak(
        pack, project="demo", config=_config(project, sidecar_root="local/vault/demo")
    )

    assert absolute["sidecar"] is True
    assert absolute["sidecar_root"] == str(sidecar.resolve())
    assert relative["sidecar"] is True
    assert relative["sidecar_root"] == str((pack / "local" / "vault" / "demo").resolve())


# ---------------------------------------------------------------------------
# vault_status
# ---------------------------------------------------------------------------


def test_vault_status_reports_sidecar_counts_and_zero_leak(tmp_path):
    module = _module()
    pack = tmp_path / "pack"
    pack.mkdir()
    project = _clean_app(tmp_path)
    vault = (pack / "local" / "vault" / "demo").resolve()
    config = _config(project, sidecar_root=vault)
    module.init_vault(pack, "demo")
    (vault / "docs" / "specs" / "01-core.md").write_text("# core\n", encoding="utf-8")
    (vault / "features" / "sub").mkdir(parents=True)
    (vault / "features" / "sub" / "a.feature").write_text("Feature: a\n", encoding="utf-8")
    (vault / "features" / "sub" / "b.feature").write_text("Feature: b\n", encoding="utf-8")

    status = module.vault_status(pack, project="demo", config=config)

    assert status["project"] == "demo"
    assert status["mode"] == "sidecar"
    assert status["sidecar_root"] == str(vault)
    assert status["exists"] is True
    assert status["specs"] == 1
    assert status["features"] == 2
    assert status["design_files"] == [
        "overlay.json",
        "policy.json",
        "runtime.json",
    ]
    assert status["has_git"] is False
    assert status["zero_leak"] is True
    assert status["leaks"] == []

    (project / "AGENTS.md").write_text("leak\n", encoding="utf-8")
    leaked = module.vault_status(pack, project="demo", config=config)
    assert leaked["zero_leak"] is False
    assert "AGENTS.md" in leaked["leaks"]


def test_vault_status_reports_in_repo_mode_without_sidecar(tmp_path):
    module = _module()
    pack = tmp_path / "pack"
    pack.mkdir()
    project = _clean_app(tmp_path)

    status = module.vault_status(pack, project="demo", config=_config(project))

    assert status["mode"] == "in-repo"
    assert status["exists"] is False
    assert status["specs"] == 0
    assert status["features"] == 0
    assert status["design_files"] == []
    assert status["has_git"] is False
    assert status["zero_leak"] is True


def test_vault_status_reports_git_initialized_vault(tmp_path):
    module = _module()
    if shutil.which("git") is None:
        pytest.skip("git executable not available")
    pack = tmp_path / "pack"
    pack.mkdir()
    project = _clean_app(tmp_path)
    vault = (pack / "local" / "vault" / "demo").resolve()
    module.init_vault(pack, "demo", init_git=True)

    status = module.vault_status(
        pack, project="demo", config=_config(project, sidecar_root=vault)
    )

    assert status["mode"] == "sidecar"
    assert status["exists"] is True
    assert status["has_git"] is True


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_cli_help_is_clean():
    result = _run_cli("--help")

    assert result.returncode == 0
    assert "init" in result.stdout
    assert "status" in result.stdout
    assert "audit" in result.stdout


def test_cli_init_status_and_audit(tmp_path):
    pack = tmp_path / "pack"
    pack.mkdir()
    project = _clean_app(tmp_path)
    vault = pack / "local" / "vault" / "demo"
    config = _write_config(tmp_path / "pack.json", project, sidecar_root=vault)

    init_result = _run_cli(
        "init", "demo", "--path", str(vault), "--json", config=config
    )
    assert init_result.returncode == 0, init_result.stderr
    payload = json.loads(init_result.stdout)
    assert payload["project"] == "demo"
    assert payload["vault"] == str(vault.resolve())
    assert "design/overlay.json" in payload["created"]
    assert (vault / "acceptance" / "run_acceptance.py").is_file()

    status_result = _run_cli(
        "status", "--project", "demo", "--json", config=config
    )
    assert status_result.returncode == 0, status_result.stderr
    status = json.loads(status_result.stdout)
    assert status["project"] == "demo"
    assert status["mode"] == "sidecar"
    assert status["exists"] is True
    assert status["design_files"] == [
        "overlay.json",
        "policy.json",
        "runtime.json",
    ]
    assert status["zero_leak"] is True

    clean_audit = _run_cli(
        "audit", "--project", "demo", "--json", config=config
    )
    assert clean_audit.returncode == 0, clean_audit.stderr
    assert json.loads(clean_audit.stdout)["ok"] is True

    (project / "AGENTS.md").write_text("leak\n", encoding="utf-8")
    leaked_audit = _run_cli(
        "audit", "--project", "demo", "--json", config=config
    )
    assert leaked_audit.returncode == 1
    leaked_payload = json.loads(leaked_audit.stdout)
    assert leaked_payload["ok"] is False
    assert "AGENTS.md" in leaked_payload["leaks"]


def test_cli_init_invalid_project_name_fails_cleanly(tmp_path):
    result = _run_cli("init", "../escape", "--path", str(tmp_path / "vault"))

    assert result.returncode == 1
    assert "vault:" in result.stderr
