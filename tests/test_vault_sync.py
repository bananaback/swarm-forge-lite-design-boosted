"""Contract tests for sidecar watermark sync (``sf vault sync``) and resilience.

These pin the elevator-simple drift workflow:

- ``uninitialized`` -> ``sync --mark`` -> ``synced``;
- teammate commits touching app code, tests, and manifests are mapped to the
  affected sidecar specs/features/tests/manifests;
- ``--strict`` fails on drift and passes again after re-marking;
- pre-existing tracked forbidden files are recorded as a baseline so clean
  teammate files do not block the zero-leak audit, while any newly added,
  modified, or untracked leak still fails both vault and preflight;
- preflight fails when the sidecar watermark is behind HEAD or its history
  diverged, and stays unchanged for non-sidecar projects;
- ``--diff`` surfaces bounded diff stat/excerpt plus docs and baseline deltas;
- ``--mark`` refuses blind rubber-stamping over drift, divergence, or active
  leaks unless ``--ack``/``--verify`` or ``--force`` is supplied.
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
        "sf vault sync --diff",
        "sf arch classes diff",
        "sf arch check",
        "sf spec check",
        'sf vault sync --mark --verify --ack "<summary>"',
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

    refused = _run_cli(
        "sync", "--project", "demo", "--mark", "--strict", "--json", config=config
    )
    assert refused.returncode == 1
    assert "--ack" in refused.stderr

    re_marked = _run_cli(
        "sync",
        "--project",
        "demo",
        "--mark",
        "--ack",
        "reconciled teammate drift",
        "--strict",
        "--json",
        config=config,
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


def test_preflight_fails_when_head_advances_past_watermark(tmp_path):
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
    assert sidecar["status"] == "fail"
    assert sidecar["detail"] == (
        f"sidecar watermark {last[:10]} is 1 commit(s) behind HEAD"
    )
    assert sidecar["fix"] == (
        "run `sf vault sync --diff` to reconcile affected specs/features, then "
        '`sf vault sync --mark --verify --ack "<summary>"`'
    )
    assert report["ok"] is False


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


# ---------------------------------------------------------------------------
# upstream doc changes, baseline deltas, and bounded --diff inspection
# ---------------------------------------------------------------------------


_COMPLETE_SPEC = """# auth spec

## Responsibility
Auth.

## Structure
Auth.

## Classes
None.

## Flow
Flow.

## Design rules
Rules.

## Rejected
None.
"""


def test_upstream_doc_changes_flags_docs_features_and_openapi(tmp_path):
    module = _vault_module("vault_sync_upstream_docs")
    scene = _build_scene(tmp_path)
    project = scene["project"]
    module.sync_vault(
        scene["pack"], project="demo", mark=True, config=scene["config"]
    )

    _write(project / "README.md", "# readme\n")
    _write(project / "docs" / "handbook.txt", "guide\n")
    _write(project / "tests" / "features" / "auth.feature", "Feature: Auth\n")
    _write(project / "api" / "openapi.yaml", "openapi: 3.0.0\n")
    _write(project / "app" / "code.py", "VALUE = 1\n")
    _commit_all(project, "docs, feature, and code change")

    result = module.sync_vault(
        scene["pack"], project="demo", config=scene["config"]
    )
    assert result["status"] == "code_drift"
    assert result["upstream_doc_changes"] == [
        "README.md",
        "api/openapi.yaml",
        "docs/handbook.txt",
        "tests/features/auth.feature",
    ]
    assert "app/code.py" not in result["upstream_doc_changes"]

    cli = _run_cli(
        "sync", "--project", "demo", config=scene["config_path"]
    )
    assert cli.returncode == 0, cli.stderr
    assert "upstream_doc_changes:" in cli.stdout
    assert "README.md" in cli.stdout


def test_baseline_forbidden_delta_reports_added_and_removed(tmp_path):
    module = _vault_module("vault_sync_baseline_delta")
    scene = _build_scene(tmp_path, baseline_agents=True)
    project = scene["project"]
    config = scene["config"]

    marked = module.sync_vault(
        scene["pack"], project="demo", mark=True, config=config
    )
    assert marked["repo_baseline_forbidden"] == ["AGENTS.md"]
    assert marked["new_baseline_forbidden"] == ["AGENTS.md"]
    assert marked["removed_baseline_forbidden"] == []

    synced = module.sync_vault(scene["pack"], project="demo", config=config)
    assert synced["new_baseline_forbidden"] == []
    assert synced["removed_baseline_forbidden"] == []

    _write(project / "PROJECT.md", "# project doc\n")
    _commit_all(project, "add project doc")
    added = module.sync_vault(scene["pack"], project="demo", config=config)
    assert added["new_baseline_forbidden"] == ["PROJECT.md"]
    assert added["removed_baseline_forbidden"] == []

    text_added = _run_cli("sync", "--project", "demo", config=scene["config_path"])
    assert text_added.returncode == 0, text_added.stderr
    assert "new_baseline_forbidden" in text_added.stdout
    assert "PROJECT.md" in text_added.stdout

    marked_again = module.sync_vault(
        scene["pack"],
        project="demo",
        mark=True,
        ack="accepted PROJECT.md baseline",
        config=config,
    )
    assert marked_again["repo_baseline_forbidden"] == ["AGENTS.md", "PROJECT.md"]
    assert marked_again["new_baseline_forbidden"] == ["PROJECT.md"]
    assert marked_again["removed_baseline_forbidden"] == []

    _git(project, "rm", "-q", "AGENTS.md")
    _commit_all(project, "remove baseline agents doc")
    removed = module.sync_vault(scene["pack"], project="demo", config=config)
    assert removed["new_baseline_forbidden"] == []
    assert removed["removed_baseline_forbidden"] == ["AGENTS.md"]

    text_removed = _run_cli(
        "sync", "--project", "demo", config=scene["config_path"]
    )
    assert text_removed.returncode == 0, text_removed.stderr
    assert "removed_baseline_forbidden" in text_removed.stdout
    assert "AGENTS.md" in text_removed.stdout


def test_diff_inspection_is_bounded_and_optional(tmp_path):
    module = _vault_module("vault_sync_diff")
    scene = _build_scene(tmp_path)
    project = scene["project"]
    config = scene["config"]
    module.sync_vault(scene["pack"], project="demo", mark=True, config=config)

    _write(
        project / "app" / "large.py",
        "".join(f"VALUE_{index} = {index}\n" for index in range(400)),
    )
    _commit_all(project, "large app change")

    without_diff = module.sync_vault(
        scene["pack"], project="demo", config=config
    )
    assert without_diff["diff_stat"] == ""
    assert without_diff["diff_excerpt"] == ""
    assert without_diff["arch_diff"] == ""

    with_diff = module.sync_vault(
        scene["pack"], project="demo", include_diff=True, config=config
    )
    assert "app/large.py" in with_diff["diff_stat"]
    assert "app/large.py" in with_diff["diff_excerpt"]
    assert with_diff["diff_excerpt"].endswith("... [truncated]")
    assert len(with_diff["diff_excerpt"].splitlines()) <= 242
    assert len(with_diff["diff_excerpt"].encode("utf-8")) <= 16384 + 64
    assert with_diff["arch_diff"] == ""

    # With an overlay present the arch diff is best-effort and never raises.
    _write(
        scene["vault"] / "design" / "overlay.json",
        json.dumps({"nodes": [], "edges": [], "annotations": {}}),
    )
    with_overlay = module.sync_vault(
        scene["pack"], project="demo", include_diff=True, config=config
    )
    assert isinstance(with_overlay["arch_diff"], str)

    cli = _run_cli(
        "sync", "--project", "demo", "--diff", config=scene["config_path"]
    )
    assert cli.returncode == 0, cli.stderr
    assert "diff_stat:" in cli.stdout
    assert "diff_excerpt:" in cli.stdout
    assert "... [truncated]" in cli.stdout


# ---------------------------------------------------------------------------
# history divergence
# ---------------------------------------------------------------------------


def test_history_diverged_detection_and_preflight_failure(tmp_path):
    module = _vault_module("vault_sync_diverged")
    preflight = _preflight_module("vault_sync_diverged_preflight")
    scene = _build_scene(tmp_path)
    project = scene["project"]
    config = scene["config"]

    _write(project / "app" / "feature_b.py", "B = 1\n")
    _commit_all(project, "teammate feature b")
    marked = module.sync_vault(
        scene["pack"], project="demo", mark=True, config=config
    )
    old_sha = marked["last_synced_sha"]

    _git(project, "reset", "--hard", "HEAD~1")
    _write(project / "app" / "feature_c.py", "C = 1\n")
    _commit_all(project, "rewritten feature c")
    head = _git(project, "rev-parse", "HEAD")

    result = module.sync_vault(scene["pack"], project="demo", config=config)
    assert result["status"] == "history_diverged"
    assert result["history_diverged"] is True
    assert result["last_synced_sha"] == old_sha
    assert result["head_sha"] == head
    assert result["commits_behind"] == 1
    assert any(row["path"] == "app/feature_c.py" for row in result["changed_files"])
    assert result["next"] == [
        "sf vault sync --diff",
        "sf arch classes diff",
        "sf arch check",
        "sf spec check",
        'sf vault sync --mark --verify --ack "<summary>"',
    ]

    with pytest.raises(module.VaultError) as excinfo:
        module.sync_vault(
            scene["pack"], project="demo", mark=True, config=config
        )
    assert "history_diverged" in str(excinfo.value)
    assert "--ack" in str(excinfo.value)

    report = preflight.run_preflight(scene["pack"], project="demo", fetch=False)
    sidecar = next(
        check for check in report["checks"] if check["id"] == "sidecar-isolation"
    )
    assert sidecar["status"] == "fail"
    assert sidecar["detail"] == (
        f"sidecar watermark {old_sha[:10]} is no longer an ancestor of HEAD "
        "(history_diverged)"
    )
    assert sidecar["fix"] == (
        "run `sf vault sync --diff` to inspect rebased changes, reconcile "
        'vault specs/features, then run `sf vault sync --mark --verify '
        '--ack "<summary>"`'
    )
    assert report["ok"] is False


def test_unknown_watermark_reports_history_diverged_without_crashing(tmp_path):
    module = _vault_module("vault_sync_unknown_watermark")
    scene = _build_scene(tmp_path)
    module.write_sync_state(
        scene["vault"],
        {
            "schema_version": 1,
            "last_synced_sha": "0" * 40,
            "synced_at": "2025-01-01T00:00:00+00:00",
            "base_ref": "HEAD",
            "repo_baseline_forbidden": [],
        },
    )

    result = module.sync_vault(
        scene["pack"], project="demo", config=scene["config"]
    )
    assert result["status"] == "history_diverged"
    assert result["history_diverged"] is True
    assert result["commits_behind"] == 0
    assert result["commits"] == []
    assert result["changed_files"] == []


# ---------------------------------------------------------------------------
# --mark guards: ack, force, leaks, verify
# ---------------------------------------------------------------------------


def test_mark_refuses_drift_without_ack_or_force(tmp_path):
    module = _vault_module("vault_sync_mark_guard")
    scene = _build_scene(tmp_path)
    project = scene["project"]
    config = scene["config"]
    marked = module.sync_vault(
        scene["pack"], project="demo", mark=True, config=config
    )
    old_sha = marked["last_synced_sha"]

    _write(project / "app" / "drift.py", "VALUE = 1\n")
    _commit_all(project, "teammate drift")

    with pytest.raises(module.VaultError) as excinfo:
        module.sync_vault(
            scene["pack"], project="demo", mark=True, config=config
        )
    message = str(excinfo.value)
    assert "sf vault sync --diff" in message
    assert "--ack" in message
    assert "--force" in message
    state = json.loads(
        module.sync_state_path(scene["vault"]).read_text(encoding="utf-8")
    )
    assert state["last_synced_sha"] == old_sha

    cli = _run_cli(
        "sync",
        "--project",
        "demo",
        "--mark",
        "--json",
        config=scene["config_path"],
    )
    assert cli.returncode == 1
    assert "--ack" in cli.stderr


def test_mark_ack_records_audit_fields(tmp_path):
    module = _vault_module("vault_sync_mark_ack")
    scene = _build_scene(tmp_path)
    project = scene["project"]
    config = scene["config"]
    initial = module.sync_vault(
        scene["pack"], project="demo", mark=True, config=config
    )
    old_sha = initial["last_synced_sha"]

    _write(project / "app" / "auth" / "change.py", "VALUE = 1\n")
    _commit_all(project, "reconcile auth drift")

    marked = module.sync_vault(
        scene["pack"],
        project="demo",
        mark=True,
        ack="  reconciled auth change  ",
        config=config,
    )
    assert marked["status"] == "marked"
    state = module.read_sync_state(scene["vault"])
    assert state is not None
    assert state["last_ack"] == "reconciled auth change"
    assert state["prev_synced_sha"] == old_sha
    assert state["forced"] is False
    assert state["verified_checks"] == []
    assert state["last_synced_sha"] == marked["last_synced_sha"]


def test_mark_force_overrides_drift_and_records_forced(tmp_path):
    module = _vault_module("vault_sync_mark_force")
    scene = _build_scene(tmp_path)
    project = scene["project"]
    config = scene["config"]
    initial = module.sync_vault(
        scene["pack"], project="demo", mark=True, config=config
    )
    old_sha = initial["last_synced_sha"]

    _write(project / "app" / "drift.py", "VALUE = 1\n")
    _commit_all(project, "teammate drift")

    forced = module.sync_vault(
        scene["pack"], project="demo", mark=True, force=True, config=config
    )
    assert forced["status"] == "marked"
    state = module.read_sync_state(scene["vault"])
    assert state is not None
    assert state["forced"] is True
    assert state["prev_synced_sha"] == old_sha
    assert state["last_ack"] == ""


def test_mark_refuses_active_leaks_unless_forced(tmp_path):
    module = _vault_module("vault_sync_mark_leak")
    scene = _build_scene(tmp_path)
    project = scene["project"]
    config = scene["config"]
    module.sync_vault(scene["pack"], project="demo", mark=True, config=config)

    leak = _write(project / "tests" / "features" / "new.feature", "Feature: New\n")
    with pytest.raises(module.VaultError) as excinfo:
        module.sync_vault(
            scene["pack"], project="demo", mark=True, config=config
        )
    assert "tests/features/new.feature" in str(excinfo.value)

    cli = _run_cli(
        "sync",
        "--project",
        "demo",
        "--mark",
        "--json",
        config=scene["config_path"],
    )
    assert cli.returncode == 1
    assert "tests/features/new.feature" in cli.stderr

    forced = module.sync_vault(
        scene["pack"], project="demo", mark=True, force=True, config=config
    )
    assert forced["status"] == "marked"
    state = module.read_sync_state(scene["vault"])
    assert state is not None
    assert state["forced"] is True
    leak.unlink()


def test_mark_refuses_dirty_baseline_forbidden_file(tmp_path):
    module = _vault_module("vault_sync_mark_dirty_baseline")
    scene = _build_scene(tmp_path, baseline_agents=True)
    project = scene["project"]
    config = scene["config"]
    marked = module.sync_vault(
        scene["pack"], project="demo", mark=True, config=config
    )
    assert marked["repo_baseline_forbidden"] == ["AGENTS.md"]

    (project / "AGENTS.md").write_text("# dirty edit\n", encoding="utf-8")
    with pytest.raises(module.VaultError) as excinfo:
        module.sync_vault(
            scene["pack"], project="demo", mark=True, config=config
        )
    assert "AGENTS.md" in str(excinfo.value)


def test_mark_verify_enforces_arch_and_spec_checks(tmp_path):
    module = _vault_module("vault_sync_mark_verify")
    scene = _build_scene(tmp_path)
    vault = scene["vault"]
    config = scene["config"]
    state_path = module.sync_state_path(vault)

    # Default scene spec lacks the required sections: arch check fails.
    with pytest.raises(module.VaultError) as arch_error:
        module.sync_vault(
            scene["pack"],
            project="demo",
            mark=True,
            verify=True,
            config=config,
        )
    assert "arch check" in str(arch_error.value)
    assert not state_path.exists()

    # Valid spec, malformed feature: spec check fails.
    _write(vault / "docs" / "specs" / "02-auth.md", _COMPLETE_SPEC)
    feature = _write(vault / "features" / "auth.feature", "not a feature\n")
    with pytest.raises(module.VaultError) as spec_error:
        module.sync_vault(
            scene["pack"],
            project="demo",
            mark=True,
            verify=True,
            config=config,
        )
    assert "spec check" in str(spec_error.value)

    # Both checks pass: verified_checks is recorded.
    feature.write_text(
        "Feature: Auth\n  Scenario: token flow\n    Given a user\n",
        encoding="utf-8",
    )
    marked = module.sync_vault(
        scene["pack"],
        project="demo",
        mark=True,
        verify=True,
        config=config,
    )
    assert marked["status"] == "marked"
    state = module.read_sync_state(vault)
    assert state is not None
    assert state["verified_checks"] == ["arch check", "spec check"]
