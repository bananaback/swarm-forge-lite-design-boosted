"""Contract tests for sidecar watermark sync (``sf vault sync``) and resilience.

These pin the elevator-simple drift workflow:

- ``uninitialized`` -> ``sync --mark`` -> ``synced``;
- teammate commits touching app code, tests, and manifests are mapped to the
  affected sidecar specs/features/tests/manifests;
- ``--strict`` fails on drift and passes again after re-marking;
- pre-existing tracked forbidden files are recorded as a baseline so clean
  teammate files do not block the zero-leak audit, while any newly added,
  modified, or untracked leak still fails both vault and preflight;
- preflight warns when the sidecar watermark is behind HEAD and stays unchanged
  for non-sidecar projects.
"""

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
VAULT_RUNNER = PACK / "tools" / "vault.py"


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch):
    for key in (
        "PACK_PROJECT",
        "SWARM_CONFIG",
        "SWARM_WB",
        "SWARM_ARTIFACTS_DIR",
        "SWARM_SIDECAR_ROOT",
    ):
        monkeypatch.delenv(key, raising=False)


def _vault_module(name: str = "vault_sync_under_test"):
    spec = importlib.util.spec_from_file_location(name, VAULT_RUNNER)
    module = importlib.util.module_from_spec(spec)
    assert spec is not None and spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _preflight_module(name: str = "vault_sync_preflight_under_test"):
    spec = importlib.util.spec_from_file_location(
        name, PACK / "tools" / "preflight.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec is not None and spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, f"git {' '.join(args)}: {result.stderr}"
    return result.stdout.strip()


def _init_git(root: Path) -> None:
    if shutil.which("git") is None:
        pytest.skip("git executable not available")
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "tests@example.com")
    _git(root, "config", "user.name", "Vault Sync Tests")


def _commit_all(root: Path, message: str) -> None:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", message)


def _write(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _build_scene(
    tmp_path: Path,
    *,
    sidecar: bool = True,
    baseline_agents: bool = False,
) -> dict:
    pack = tmp_path / "pack"
    pack.mkdir()
    project = tmp_path / "app-repo"
    _write(project / "app" / "main.py", "def main():\n    return 0\n")
    _write(
        project / "tests" / "unit" / "test_main.py",
        "def test_main():\n    assert True\n",
    )
    _write(project / "pyproject.toml", "[project]\nname = 'demo'\n")
    if baseline_agents:
        _write(project / "AGENTS.md", "# Team agents\n\nDo things.\n")
    _init_git(project)
    _commit_all(project, "initial commit")

    vault = tmp_path / "sidecar-vault"
    _write(vault / "docs" / "specs" / "02-auth.md", "# auth spec\n")
    _write(
        vault / "features" / "auth.feature",
        "Feature: Auth\n  Scenario: token flow\n    Given a user\n",
    )
    entry: dict = {
        "project_root": str(project),
        "source_roots": ["app"],
        "unit_paths": "tests/unit",
        "test_paths": ["tests"],
        "specs": {"02-auth.md": "auth"},
        "subsystems": [
            {"number": "02", "label": "auth", "packages": ["auth"]}
        ],
        "features": str(vault / "features") if sidecar else "tests/features",
        "docs_root": str(vault / "docs") if sidecar else "docs",
    }
    if sidecar:
        entry["design_root"] = str(vault / "design")
        entry["sidecar_root"] = str(vault)
        entry["policy_file"] = str(vault / "design" / "policy.json")
        _write(vault / "design" / "policy.json", json.dumps({"levels": []}))
    config = {
        "selector_env": "PACK_PROJECT",
        "default_project": "demo",
        "projects": {"demo": entry},
        "concurrency": {"max_agents": 1},
    }
    _write(pack / "config" / "pack.json", json.dumps(config, indent=2))
    return {
        "pack": pack,
        "project": project,
        "vault": vault,
        "entry": entry,
        "config": config,
        "config_path": pack / "config" / "pack.json",
    }


def _run_cli(
    *args: str, config: Path | None = None
) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    for key in list(env):
        if key.startswith("SWARM_"):
            env.pop(key)
    env.pop("PACK_PROJECT", None)
    if config is not None:
        env["SWARM_CONFIG"] = str(config)
    return subprocess.run(
        [sys.executable, str(VAULT_RUNNER), *args],
        cwd=PACK,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


# ---------------------------------------------------------------------------
# sync state helpers + uninitialized -> mark -> synced
# ---------------------------------------------------------------------------


def test_sync_state_helpers_are_safe_and_atomic(tmp_path):
    module = _vault_module("vault_sync_helpers")
    vault = tmp_path / "vault"
    vault.mkdir()

    assert module.sync_state_path(vault) == vault / "sync.json"
    assert module.read_sync_state(vault) is None
    (vault / "sync.json").write_text("{not json", encoding="utf-8")
    assert module.read_sync_state(vault) is None
    (vault / "sync.json").write_text(
        json.dumps({"schema_version": 99}), encoding="utf-8"
    )
    assert module.read_sync_state(vault) is None

    state = {
        "schema_version": 1,
        "last_synced_sha": "abc123",
        "synced_at": "2025-01-01T00:00:00+00:00",
        "base_ref": "HEAD",
        "repo_baseline_forbidden": ["AGENTS.md"],
    }
    path = module.write_sync_state(vault, state)
    assert path == vault / "sync.json"
    assert module.read_sync_state(vault) == state
    leftovers = [p.name for p in vault.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []


def test_uninitialized_then_mark_then_synced(tmp_path):
    module = _vault_module("vault_sync_lifecycle")
    scene = _build_scene(tmp_path)
    head = _git(scene["project"], "rev-parse", "HEAD")

    uninitialized = module.sync_vault(
        scene["pack"], project="demo", config=scene["config"]
    )
    assert uninitialized["status"] == "uninitialized"
    assert uninitialized["last_synced_sha"] == ""
    assert uninitialized["head_sha"] == head
    assert uninitialized["commits_behind"] == 0
    assert uninitialized["changed_files"] == []
    assert any(
        "sf vault sync --mark" in step for step in uninitialized["next"]
    )

    marked = module.sync_vault(
        scene["pack"], project="demo", mark=True, config=scene["config"]
    )
    assert marked["status"] == "marked"
    assert marked["last_synced_sha"] == head
    assert marked["head_sha"] == head
    assert marked["commits_behind"] == 0
    assert marked["repo_baseline_forbidden"] == []
    assert marked["changed_files"] == []

    state_path = module.sync_state_path(scene["vault"])
    assert state_path.is_file()
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["schema_version"] == 1
    assert state["last_synced_sha"] == head
    assert state["base_ref"] == "HEAD"
    assert isinstance(state["synced_at"], str) and state["synced_at"]
    assert state["repo_baseline_forbidden"] == []

    synced = module.sync_vault(
        scene["pack"], project="demo", config=scene["config"]
    )
    assert synced["status"] == "synced"
    assert synced["last_synced_sha"] == head
    assert synced["head_sha"] == head
    assert synced["commits_behind"] == 0
    assert synced["changed_files"] == []
    assert synced["affected_specs"] == []
    assert synced["affected_features"] == []
    assert synced["affected_tests"] == []
    assert synced["manifest_changes"] == []


# ---------------------------------------------------------------------------
# drift mapping
# ---------------------------------------------------------------------------


def test_teammate_commit_maps_to_specs_features_tests_and_manifests(tmp_path):
    module = _vault_module("vault_sync_mapping")
    scene = _build_scene(tmp_path)
    marked = module.sync_vault(
        scene["pack"], project="demo", mark=True, config=scene["config"]
    )
    project = scene["project"]

    _write(
        project / "app" / "auth" / "token.py",
        "def issue():\n    return 'token'\n",
    )
    _write(
        project / "pyproject.toml",
        "[project]\nname = 'demo'\nversion = '0.2.0'\n",
    )
    _write(
        project / "tests" / "unit" / "test_auth.py",
        "def test_token():\n    assert True\n",
    )
    _commit_all(project, "teammate: auth token and manifest")
    head = _git(project, "rev-parse", "HEAD")

    result = module.sync_vault(
        scene["pack"], project="demo", config=scene["config"]
    )

    assert result["status"] == "code_drift"
    assert result["last_synced_sha"] == marked["last_synced_sha"]
    assert result["head_sha"] == head
    assert result["commits_behind"] == 1
    assert len(result["commits"]) == 1
    assert "teammate: auth token and manifest" in result["commits"][0]

    statuses = {row["path"]: row["status"] for row in result["changed_files"]}
    assert statuses["app/auth/token.py"] == "A"
    assert statuses["pyproject.toml"] == "M"
    assert statuses["tests/unit/test_auth.py"] == "A"

    assert result["affected_specs"] == ["02-auth.md"]
    assert result["affected_features"] == ["auth.feature"]
    assert result["affected_tests"] == ["tests/unit/test_auth.py"]
    assert result["manifest_changes"] == ["pyproject.toml"]
    assert result["next"] == [
        "sf arch check",
        "sf spec check",
        "sf gate fast",
        "sf vault sync --mark",
    ]


def test_cli_strict_exits_one_on_drift_and_zero_after_mark(tmp_path):
    scene = _build_scene(tmp_path)
    config = scene["config_path"]

    marked = _run_cli(
        "sync", "--project", "demo", "--mark", "--strict", "--json", config=config
    )
    assert marked.returncode == 0, marked.stderr
    assert json.loads(marked.stdout)["status"] == "marked"

    _write(
        scene["project"] / "app" / "auth" / "token.py",
        "VALUE = 1\n",
    )
    _commit_all(scene["project"], "teammate drift")

    drift = _run_cli(
        "sync", "--project", "demo", "--strict", "--json", config=config
    )
    assert drift.returncode == 1
    assert json.loads(drift.stdout)["status"] == "code_drift"

    non_strict = _run_cli("sync", "--project", "demo", "--json", config=config)
    assert non_strict.returncode == 0
    assert json.loads(non_strict.stdout)["status"] == "code_drift"

    re_marked = _run_cli(
        "sync", "--project", "demo", "--mark", "--strict", "--json", config=config
    )
    assert re_marked.returncode == 0, re_marked.stderr
    assert json.loads(re_marked.stdout)["status"] == "marked"

    synced = _run_cli(
        "sync", "--project", "demo", "--strict", "--json", config=config
    )
    assert synced.returncode == 0, synced.stderr
    assert json.loads(synced.stdout)["status"] == "synced"


# ---------------------------------------------------------------------------
# teammate baseline resilience
# ---------------------------------------------------------------------------


def test_baseline_forbidden_file_passes_while_new_or_modified_leaks_fail(tmp_path):
    module = _vault_module("vault_sync_baseline")
    preflight = _preflight_module("vault_sync_preflight_baseline")
    scene = _build_scene(tmp_path, baseline_agents=True)
    project = scene["project"]
    pack = scene["pack"]

    before = module.audit_repo_zero_leak(
        pack, project="demo", config=scene["config"]
    )
    assert before["ok"] is False
    assert "AGENTS.md" in before["leaks"]

    marked = module.sync_vault(
        pack, project="demo", mark=True, config=scene["config"]
    )
    assert marked["repo_baseline_forbidden"] == ["AGENTS.md"]

    audit = module.audit_repo_zero_leak(
        pack, project="demo", config=scene["config"]
    )
    assert audit["ok"] is True
    assert audit["leaks"] == []
    report = preflight.run_preflight(pack, project="demo", fetch=False)
    sidecar = next(
        check for check in report["checks"] if check["id"] == "sidecar-isolation"
    )
    assert sidecar["status"] == "pass", sidecar

    for leak_rel in ("tests/features/new.feature", "design/overlay.json"):
        leak_path = _write(project / leak_rel, "leaked\n")
        try:
            leaked = module.audit_repo_zero_leak(
                pack, project="demo", config=scene["config"]
            )
            assert leaked["ok"] is False
            assert leak_rel in leaked["leaks"]
            report = preflight.run_preflight(pack, project="demo", fetch=False)
            check = next(
                row
                for row in report["checks"]
                if row["id"] == "sidecar-isolation"
            )
            assert check["status"] == "fail", check
            assert leak_rel in check["detail"]
        finally:
            leak_path.unlink(missing_ok=True)

    agents = project / "AGENTS.md"
    agents.write_text("# modified agents\n", encoding="utf-8")
    modified = module.audit_repo_zero_leak(
        pack, project="demo", config=scene["config"]
    )
    assert modified["ok"] is False
    assert "AGENTS.md" in modified["leaks"]
    report = preflight.run_preflight(pack, project="demo", fetch=False)
    check = next(
        row for row in report["checks"] if row["id"] == "sidecar-isolation"
    )
    assert check["status"] == "fail", check
    assert "AGENTS.md" in check["detail"]


# ---------------------------------------------------------------------------
# preflight watermark + non-sidecar invariance
# ---------------------------------------------------------------------------


def test_preflight_warns_when_head_advances_past_watermark(tmp_path):
    module = _vault_module("vault_sync_preflight_warn")
    preflight = _preflight_module("vault_sync_preflight_warn_mod")
    scene = _build_scene(tmp_path)
    marked = module.sync_vault(
        scene["pack"], project="demo", mark=True, config=scene["config"]
    )
    last = marked["last_synced_sha"]

    _write(scene["project"] / "app" / "drift.py", "VALUE = 1\n")
    _commit_all(scene["project"], "teammate advance")

    report = preflight.run_preflight(scene["pack"], project="demo", fetch=False)
    sidecar = next(
        check for check in report["checks"] if check["id"] == "sidecar-isolation"
    )
    assert sidecar["status"] == "warn"
    assert sidecar["detail"] == (
        f"sidecar watermark {last[:10]} is 1 commit(s) behind HEAD"
    )
    assert "sf vault sync" in sidecar["fix"]
    assert "sf vault sync --mark" in sidecar["fix"]
    assert report["ok"] is True


def test_non_sidecar_preflight_is_unchanged(tmp_path):
    preflight = _preflight_module("vault_sync_preflight_plain")
    scene = _build_scene(tmp_path, sidecar=False)

    report = preflight.run_preflight(scene["pack"], project="demo", fetch=False)

    assert report["ok"] is True, report
    assert [check["id"] for check in report["checks"]] == [
        "upstream-drift",
        "base-health",
        "storage",
    ]
