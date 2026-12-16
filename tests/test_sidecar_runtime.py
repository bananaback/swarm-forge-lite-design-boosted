"""Sidecar vault mode and zero-leak guard across the runtime tools.

These tests build a real temporary git repository, a sidecar vault outside the
app repo, and a pack config.  They exercise ``integrate.commit_workbench``,
``workbench.resolve_env_map``, ``gate``, ``brief``, ``doctor`` and
``preflight`` end to end against real git state.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[1]


def _load(name: str, relative: str):
    spec = importlib.util.spec_from_file_location(name, PACK / relative)
    module = importlib.util.module_from_spec(spec)
    assert spec is not None and spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch):
    for key in (
        "PACK_PROJECT",
        "SWARM_WB",
        "SWARM_WORKDIR",
        "SWARM_WORKTREE",
        "SWARM_ARTIFACTS_DIR",
        "SWARM_SIDECAR_ROOT",
        "SWARM_CONFIG",
        "SWARM_SWARM_MODE",
        "SWARM_WORKERS",
        "SWARM_ACCEPTANCE_TAG",
        "PYTEST_ADDOPTS",
        "COVERAGE_FILE",
    ):
        monkeypatch.delenv(key, raising=False)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result


def _write(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _write_schema(pack: Path) -> None:
    schema = json.loads(
        (PACK / "config" / "pack.schema.json").read_text(encoding="utf-8")
    )
    properties = schema["properties"]["projects"]["additionalProperties"]["properties"]
    properties["sidecar_root"] = {"type": "string"}
    properties["sidecar_forbidden_paths"] = {
        "type": "array",
        "items": {"type": "string"},
    }
    _write(pack / "config" / "pack.schema.json", json.dumps(schema, indent=2))


def _build_scene(tmp_path: Path, *, sidecar_mode: bool = True) -> dict:
    repo = tmp_path / "app-repo"
    repo.mkdir()
    _write(repo / "app" / "__init__.py", "")
    _write(repo / "app" / "x.py", "VALUE = 1\n")
    _write(
        repo / "tests" / "unit" / "test_existing.py",
        "def test_existing() -> None:\n    assert True\n",
    )
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init")

    vault = tmp_path / "sidecar-vault"
    _write(
        vault / "design" / "runtime.json",
        json.dumps(
            {
                "title": "sidecar",
                "canvas": [100, 100],
                "zones": [],
                "nodes": [],
                "edges": [],
            }
        ),
    )
    _write(
        vault / "design" / "overlay.json",
        json.dumps({"nodes": [], "edges": [], "annotations": {}}),
    )
    _write(
        vault / "design" / "policy.json",
        json.dumps(
            {
                "title": "sidecar",
                "root": "app",
                "prefix": "app",
                "levels": [],
                "proposals": [],
            }
        ),
    )
    _write(vault / "design" / "baseline.json", "{}\n")
    _write(vault / "docs" / "specs" / "demo.md", "# demo\n")
    _write(vault / "tests" / "features" / "demo.feature", "Feature: Demo\n")

    pack = tmp_path / "pack"
    _write(pack / "PROJECT.md", "# Project\n\n## Environment\n\nx\n")
    probe = (
        "import json, os; "
        "print(json.dumps({'SWARM_SIDECAR_ROOT': "
        "os.environ.get('SWARM_SIDECAR_ROOT')}))"
    )
    entry: dict = {
        "project_root": str(repo),
        "source_roots": ["app"],
        "unit_paths": "tests/unit",
        "lint_paths": ".",
        "artifacts_root": "<PACK>/tmp/sidecar",
        "specs": {"demo.md": "demo"},
        "gates": {"unit": [sys.executable, "-c", probe]},
    }
    if sidecar_mode:
        entry.update(
            {
                "docs_root": str(vault / "docs"),
                "design_root": str(vault / "design"),
                "features": str(vault / "tests" / "features"),
                "baseline_file": str(vault / "design" / "baseline.json"),
                "policy_file": str(vault / "design" / "policy.json"),
                "sidecar_root": str(vault),
            }
        )
    else:
        entry.update(
            {
                "docs_root": "docs",
                "design_root": None,
                "features": "tests/features",
            }
        )
        entry.pop("design_root")
    config = {
        "selector_env": "PACK_PROJECT",
        "default_project": "sidecar" if sidecar_mode else "plain",
        "projects": {"sidecar" if sidecar_mode else "plain": entry},
    }
    _write(pack / "config" / "pack.json", json.dumps(config, indent=2))
    _write_schema(pack)
    return {
        "pack": pack,
        "repo": repo,
        "vault": vault,
        "entry": entry,
        "project": "sidecar" if sidecar_mode else "plain",
    }


# ---------------------------------------------------------------------------
# 1. integrate.commit_workbench
# ---------------------------------------------------------------------------


def test_integrate_sidecar_mode_allows_app_and_unit_edits(tmp_path):
    scene = _build_scene(tmp_path)
    integrate = _load("sidecar_integrate_ok", "tools/integrate.py")
    created = integrate.workbench.create_workbench(
        scene["pack"], "wb-side", project="sidecar", worktree=True
    )
    wt = Path(created["worktree_path"])
    assert wt.is_dir()

    _write(wt / "app" / "x.py", "VALUE = 2\n")
    _write(
        wt / "tests" / "unit" / "test_x.py",
        "def test_x() -> None:\n    assert True\n",
    )

    result = integrate.commit_workbench(
        scene["pack"], "wb-side", message="sidecar app edit"
    )

    assert result["committed"] is True
    assert result["changed_files"] == ["app/x.py", "tests/unit/test_x.py"]
    assert _git(wt, "status", "--porcelain").stdout.strip() == ""


@pytest.mark.parametrize(
    "leak_rel",
    [
        "tests/features/leak.feature",
        "app/unexpected.feature",
        "AGENTS.md",
        ".swarmforge.json",
        ".swarmforge/config.json",
        "design/overlay.json",
        "docs/specs/spec.md",
        "PROJECT.md",
    ],
)
def test_integrate_sidecar_mode_rejects_leaked_files(tmp_path, leak_rel):
    scene = _build_scene(tmp_path)
    integrate = _load("sidecar_integrate_leak", "tools/integrate.py")
    created = integrate.workbench.create_workbench(
        scene["pack"], "wb-leak", project="sidecar", worktree=True
    )
    wt = Path(created["worktree_path"])
    head_before = _git(wt, "rev-parse", "HEAD").stdout.strip()
    _write(wt / leak_rel, "leaked\n")

    with pytest.raises(integrate.IntegrateError) as excinfo:
        integrate.commit_workbench(scene["pack"], "wb-leak")

    message = str(excinfo.value)
    assert leak_rel in message
    assert "sidecar" in message.lower()
    assert "zero-leak" in message.lower()
    assert _git(wt, "rev-parse", "HEAD").stdout.strip() == head_before


def test_integrate_sidecar_mode_respects_configured_forbidden_paths(tmp_path):
    scene = _build_scene(tmp_path)
    config_path = scene["pack"] / "config" / "pack.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["projects"]["sidecar"]["sidecar_forbidden_paths"] = ["secrets/"]
    config_path.write_text(json.dumps(config, indent=2), encoding="utf-8")

    integrate = _load("sidecar_integrate_custom", "tools/integrate.py")
    created = integrate.workbench.create_workbench(
        scene["pack"], "wb-custom", project="sidecar", worktree=True
    )
    wt = Path(created["worktree_path"])
    _write(wt / "secrets" / "token.txt", "shh\n")

    with pytest.raises(integrate.IntegrateError) as excinfo:
        integrate.commit_workbench(scene["pack"], "wb-custom")

    assert "secrets/token.txt" in str(excinfo.value)


# ---------------------------------------------------------------------------
# 2. workbench.resolve_env_map
# ---------------------------------------------------------------------------


def test_workbench_exports_sidecar_root_only_in_sidecar_mode(tmp_path):
    scene = _build_scene(tmp_path)
    workbench = _load("sidecar_workbench", "tools/workbench.py")
    meta = {"wb_id": "T01", "project": "sidecar"}

    env, _ = workbench.resolve_env_map(scene["pack"], meta)
    assert env["SWARM_SIDECAR_ROOT"] == str(scene["vault"].resolve())

    config = json.loads(
        (scene["pack"] / "config" / "pack.json").read_text(encoding="utf-8")
    )
    plain_entry = dict(config["projects"]["sidecar"])
    plain_entry.pop("sidecar_root")
    plain_config = {
        "selector_env": "PACK_PROJECT",
        "default_project": "sidecar",
        "projects": {"sidecar": plain_entry},
    }
    env_plain, _ = workbench.resolve_env_map(
        scene["pack"], meta, config=plain_config
    )
    assert "SWARM_SIDECAR_ROOT" not in env_plain


def test_workbench_resolves_relative_sidecar_root_against_pack(tmp_path):
    scene = _build_scene(tmp_path)
    workbench = _load("sidecar_workbench_relative", "tools/workbench.py")
    config = json.loads(
        (scene["pack"] / "config" / "pack.json").read_text(encoding="utf-8")
    )
    config["projects"]["sidecar"]["sidecar_root"] = "../sidecar-vault"
    env, _ = workbench.resolve_env_map(
        scene["pack"],
        {"wb_id": "T02", "project": "sidecar"},
        config=config,
    )
    assert env["SWARM_SIDECAR_ROOT"] == str(scene["vault"].resolve())


# ---------------------------------------------------------------------------
# 3. gate
# ---------------------------------------------------------------------------


def test_gate_exports_sidecar_root_when_running_a_gate(
    tmp_path, monkeypatch, capsys
):
    scene = _build_scene(tmp_path)
    gate = _load("sidecar_gate", "tools/gate.py")
    monkeypatch.setattr(gate, "PACK", scene["pack"])
    monkeypatch.setenv(
        "SWARM_CONFIG", str(scene["pack"] / "config" / "pack.json")
    )

    code = gate.main(["unit"])

    captured = capsys.readouterr()
    assert code == 0, captured.err
    row = json.loads(captured.out.strip().splitlines()[-1])
    assert row["SWARM_SIDECAR_ROOT"] == str(scene["vault"].resolve())


def test_gate_environment_preserves_explicit_sidecar_root(tmp_path, monkeypatch):
    scene = _build_scene(tmp_path)
    gate = _load("sidecar_gate_override", "tools/gate.py")
    entry = dict(scene["entry"])
    control = tmp_path / "control-vault"
    entry["gate_env"] = {"SWARM_SIDECAR_ROOT": str(control)}
    env = gate._environment(
        "sidecar",
        entry,
        scene["repo"],
        artifacts=scene["pack"] / "tmp" / "sidecar",
        pack=scene["pack"],
    )
    assert env["SWARM_SIDECAR_ROOT"] == str(control)

    monkeypatch.setenv("SWARM_SIDECAR_ROOT", str(control))
    env2 = gate._environment(
        "sidecar",
        scene["entry"],
        scene["repo"],
        artifacts=scene["pack"] / "tmp" / "sidecar",
        pack=scene["pack"],
    )
    assert env2["SWARM_SIDECAR_ROOT"] == str(control)


def test_gate_resolves_absolute_and_relative_baseline_file(tmp_path):
    scene = _build_scene(tmp_path)
    gate = _load("sidecar_gate_baseline", "tools/gate.py")
    entry = dict(scene["entry"])
    absolute_baseline = (scene["vault"] / "design" / "baseline.json").resolve()
    gates = gate.resolve(
        scene["repo"],
        entry,
        config={},
        artifacts=scene["pack"] / "tmp" / "sidecar",
        pack=scene["pack"],
    )
    assert str(absolute_baseline) in gates["dry"][0]

    relative_baseline = scene["repo"] / "custom-baseline.json"
    _write(relative_baseline, "{}\n")
    entry["baseline_file"] = "custom-baseline.json"
    gates_relative = gate.resolve(
        scene["repo"],
        entry,
        config={},
        artifacts=scene["pack"] / "tmp" / "sidecar",
        pack=scene["pack"],
    )
    assert str(relative_baseline.resolve()) in gates_relative["dry"][0]


# ---------------------------------------------------------------------------
# 4. brief
# ---------------------------------------------------------------------------


def test_brief_sidecar_mode_payload_and_prompt(tmp_path, monkeypatch, capsys):
    scene = _build_scene(tmp_path)
    brief = _load("sidecar_brief", "tools/brief.py")
    monkeypatch.setattr(brief, "PACK", scene["pack"])
    sidecar = str(scene["vault"].resolve())

    for role in brief.ROLES:
        result = brief.build_brief(scene["pack"], role, project="sidecar")
        assert result["mode"] == "sidecar"
        assert result["sidecar_root"] == sidecar
        assert result["char_count"] == len(result["prompt"])
        assert result["char_count"] < 4000, role
        assert "mode: sidecar" in result["prompt"]
        assert f"sidecar_root: {sidecar}" in result["prompt"]
        assert "Sidecar zero-leak:" in result["prompt"]

    assert brief.main(["coder", "--project", "sidecar", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "sidecar"
    assert payload["sidecar_root"] == sidecar
    assert payload["char_count"] < 4000


def test_brief_non_sidecar_payload_is_unchanged(tmp_path):
    scene = _build_scene(tmp_path, sidecar_mode=False)
    brief = _load("sidecar_brief_plain", "tools/brief.py")

    result = brief.build_brief(scene["pack"], "coder", project="plain")

    assert "mode" not in result
    assert "sidecar_root" not in result
    assert "mode: sidecar" not in result["prompt"]
    assert "Sidecar zero-leak:" not in result["prompt"]


# ---------------------------------------------------------------------------
# 5. doctor and preflight
# ---------------------------------------------------------------------------


def test_doctor_and_preflight_accept_clean_sidecar_repo(tmp_path):
    scene = _build_scene(tmp_path)
    doctor = _load("sidecar_doctor_clean", "tools/doctor.py")
    preflight = _load("sidecar_preflight_clean", "tools/preflight.py")
    config = doctor.packconfig.load(scene["pack"])
    sidecar = str(scene["vault"].resolve())

    rows = doctor.run(scene["pack"], config, "sidecar")
    assert [text for status, text in rows if status == "fail"] == []
    assert ("ok", f"mode: sidecar ({sidecar})") in rows
    assert ("ok", "zero-leak: clean") in rows

    report = preflight.run_preflight(scene["pack"], fetch=False)
    assert report["ok"] is True, report
    sidecar_check = next(
        check for check in report["checks"] if check["id"] == "sidecar-isolation"
    )
    assert sidecar_check["status"] == "pass"
    assert "zero-leak" in sidecar_check["detail"]
    assert "sidecar" in sidecar_check["detail"]


@pytest.mark.parametrize(
    "leak_rel",
    [
        "tests/features/leak.feature",
        "AGENTS.md",
        "design/runtime.json",
    ],
)
def test_doctor_and_preflight_fail_loudly_on_sidecar_leaks(tmp_path, leak_rel):
    scene = _build_scene(tmp_path)
    _write(scene["repo"] / leak_rel, "leaked\n")
    doctor = _load("sidecar_doctor_leak", "tools/doctor.py")
    preflight = _load("sidecar_preflight_leak", "tools/preflight.py")
    config = doctor.packconfig.load(scene["pack"])

    rows = doctor.run(scene["pack"], config, "sidecar")
    assert any(
        status == "fail" and "zero-leak" in text and leak_rel in text
        for status, text in rows
    ), rows

    report = preflight.run_preflight(scene["pack"], fetch=False)
    assert report["ok"] is False
    sidecar_check = next(
        check for check in report["checks"] if check["id"] == "sidecar-isolation"
    )
    assert sidecar_check["status"] == "fail"
    assert leak_rel in sidecar_check["detail"]
    assert "zero-leak" in sidecar_check["detail"]
    assert sidecar_check["fix"]


def test_doctor_and_preflight_fail_when_sidecar_root_is_missing(tmp_path):
    scene = _build_scene(tmp_path)
    shutil.rmtree(scene["vault"])
    doctor = _load("sidecar_doctor_missing", "tools/doctor.py")
    preflight = _load("sidecar_preflight_missing", "tools/preflight.py")
    config = doctor.packconfig.load(scene["pack"])
    sidecar = str(scene["vault"].resolve())

    rows = doctor.run(scene["pack"], config, "sidecar")
    assert any(
        status == "fail" and text == f"mode: sidecar ({sidecar})"
        for status, text in rows
    )

    report = preflight.run_preflight(scene["pack"], fetch=False)
    assert report["ok"] is False
    sidecar_check = next(
        check for check in report["checks"] if check["id"] == "sidecar-isolation"
    )
    assert sidecar_check["status"] == "fail"
    assert "sidecar_root missing" in sidecar_check["detail"]
