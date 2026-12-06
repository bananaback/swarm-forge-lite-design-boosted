"""Contract tests for ``tools/workbench.py`` and parallel 3-workbench isolation."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PACK = Path(__file__).resolve().parents[2]


def _workbench_module():
    spec = importlib.util.spec_from_file_location(
        "workbench", PACK / "tools" / "workbench.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _git_out(root: Path, *args: str) -> str:
    proc = _git(root, *args)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def _tree_snapshot(root: Path) -> dict[str, bytes]:
    """Return every non-``.git`` file under *root* as relative path -> bytes."""
    snapshot: dict[str, bytes] = {}
    for item in sorted(root.rglob("*")):
        if not item.is_file() or item.is_symlink():
            continue
        rel = item.relative_to(root)
        if rel.parts and rel.parts[0] == ".git":
            continue
        snapshot[rel.as_posix()] = item.read_bytes()
    return snapshot


def _worktree_paths(root: Path) -> set[Path]:
    """Return the absolute paths listed by ``git worktree list`` for *root*."""
    paths: set[Path] = set()
    for line in _git_out(root, "worktree", "list", "--porcelain").splitlines():
        if line.startswith("worktree "):
            paths.add(Path(line.removeprefix("worktree ")).resolve())
    return paths


def _branches(root: Path) -> set[str]:
    output = _git_out(root, "branch", "--format=%(refname:short)")
    return {line.strip() for line in output.splitlines() if line.strip()}


def _find_ruff() -> str:
    found = shutil.which("ruff")
    if found:
        return found
    for candidate in (
        Path(sys.executable).parent / "ruff",
        Path.home() / ".pyenv" / "shims" / "ruff",
        Path.home() / ".local" / "bin" / "ruff",
    ):
        if candidate.is_file():
            return str(candidate)
    return ""


def _make_pack(
    tmp_path: Path,
    *,
    concurrency: dict | None = None,
    toolchains: dict | None = None,
    project_toolchain: str = "default",
) -> tuple[Path, Path]:
    pack = tmp_path / "pack"
    proj = tmp_path / "proj"
    (proj / "app").mkdir(parents=True, exist_ok=True)
    (proj / "tests" / "unit").mkdir(parents=True, exist_ok=True)
    (proj / "app" / "__init__.py").write_text("", encoding="utf-8")
    (proj / "app" / "calc.py").write_text(
        "def add(left: int, right: int) -> int:\n    return left + right\n",
        encoding="utf-8",
    )
    (proj / "tests" / "unit" / "test_calc.py").write_text(
        "from app.calc import add\n\n\n"
        "def test_add() -> None:\n"
        "    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )

    config_data: dict = {
        "selector_env": "PACK_PROJECT",
        "default_project": "demo",
        "projects": {
            "demo": {
                "project_root": str(proj),
                "source_roots": ["app"],
                "unit_paths": "tests/unit",
                "lint_paths": ".",
                "artifacts_root": "<PACK>/tmp/demo",
                "toolchain": project_toolchain,
            }
        },
    }
    if concurrency is not None:
        config_data["concurrency"] = concurrency
    if toolchains is not None:
        config_data["toolchains"] = toolchains

    cfg_path = pack / "config" / "pack.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(config_data, indent=2), encoding="utf-8")
    return pack, proj


def test_help_exits_zero(run_tool):
    result = run_tool("tools/workbench.py", "--help")
    assert result.returncode == 0, result.stderr
    assert "create" in result.stdout
    assert "land" in result.stdout
    assert "clean" in result.stdout


def test_create_env_status_and_clean_with_defaults(tmp_path, monkeypatch, capsys):
    pack, _ = _make_pack(tmp_path)
    wb = _workbench_module()
    monkeypatch.setattr(wb, "PACK", pack)

    assert wb.main(["create", "T01", "--project", "demo"]) == 0
    capsys.readouterr()

    wdir = pack / "tmp" / "wb" / "T01"
    for sub in ("artifacts", "build", "scratch"):
        assert (wdir / sub).is_dir()
    meta = json.loads((wdir / "meta.json").read_text(encoding="utf-8"))
    assert meta["wb_id"] == "T01"
    assert meta["project"] == "demo"
    assert meta["max_agents"] == 12
    assert meta["pytest_workers_per_agent"] == 2
    assert (wdir / "env.sh").is_file()

    assert wb.main(["env", "T01", "--json"]) == 0
    env_json = json.loads(capsys.readouterr().out)
    assert env_json["SWARM_WB"] == "T01"
    assert env_json["PACK_PROJECT"] == "demo"
    assert env_json["SWARM_WORKERS"] == "2"
    assert env_json["SWARM_ARTIFACTS_DIR"] == str((wdir / "artifacts").resolve())

    assert wb.main(["env", "T01", "--shell"]) == 0
    shell_out = capsys.readouterr().out
    assert "export SWARM_WB=T01" in shell_out

    receipt = wdir / "artifacts" / "receipts" / "unit.json"
    receipt.write_text('{"exit_code": 0}\n', encoding="utf-8")

    assert wb.main(["status", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert len(rows) == 1
    assert rows[0]["wb_id"] == "T01"
    assert rows[0]["receipt_count"] == 1
    assert rows[0]["disk_bytes"] > 0

    assert wb.main(["clean", "T01"]) == 0
    capsys.readouterr()
    assert not wdir.exists()


def test_toolchain_injection_and_invalid_wb_id(tmp_path, monkeypatch, capsys):
    pack, _ = _make_pack(
        tmp_path,
        toolchains={
            "remote_gpu": {
                "python": "/opt/py312/bin/python3",
                "ruff": "/opt/bin/ruff",
                "cxx": "/usr/bin/aarch64-g++",
                "cmake": "/usr/bin/cmake",
                "uv_cache": "<PACK>/tmp/custom-uv",
                "extra_path": ["/opt/cuda/bin", "<PROJECT>/bin"],
            }
        },
        project_toolchain="remote_gpu",
    )
    wb = _workbench_module()
    monkeypatch.setattr(wb, "PACK", pack)

    assert wb.main(["create", "../evil"]) == 1
    assert "invalid workbench id" in capsys.readouterr().err

    assert wb.main(["create", "wb-tc", "--toolchain", "remote_gpu"]) == 0
    capsys.readouterr()
    assert wb.main(["env", "wb-tc", "--json"]) == 0
    env_json = json.loads(capsys.readouterr().out)
    assert env_json["CXX"] == "/usr/bin/aarch64-g++"
    assert env_json["CMAKE"] == "/usr/bin/cmake"
    assert env_json["UV_CACHE_DIR"] == str((pack / "tmp" / "custom-uv").resolve())
    assert env_json["PATH"].startswith(f"/opt/cuda/bin{os.pathsep}")


def test_concurrency_cap_enforced_and_clean_all_skips_active(
    tmp_path, monkeypatch, capsys
):
    pack, _ = _make_pack(
        tmp_path,
        concurrency={"max_agents": 2, "pytest_workers_per_agent": 4},
    )
    wb = _workbench_module()
    monkeypatch.setattr(wb, "PACK", pack)

    assert wb.main(["create", "wb-1"]) == 0
    assert wb.main(["create", "wb-2"]) == 0
    capsys.readouterr()

    assert wb.main(["create", "wb-3"]) == 1
    assert "concurrency cap reached" in capsys.readouterr().err

    active_task = pack / "local" / "boards" / "g1" / "tasks" / "T01.json"
    active_task.parent.mkdir(parents=True, exist_ok=True)
    active_task.write_text(
        json.dumps({"id": "T01", "status": "in_progress", "wb": "wb-1"}),
        encoding="utf-8",
    )

    assert wb.main(["clean", "--all", "--json"]) == 0
    cleaned = json.loads(capsys.readouterr().out)["removed"]
    assert cleaned == ["wb-2"]
    assert (pack / "tmp" / "wb" / "wb-1").is_dir()
    assert wb.main(["create", "wb-3"]) == 0


def test_parallel_three_workbenches_zero_collisions(tmp_path, monkeypatch):
    ruff_bin = _find_ruff()
    tc: dict[str, object] = {"python": sys.executable}
    if ruff_bin:
        tc["ruff"] = ruff_bin
        tc["extra_path"] = [str(Path(ruff_bin).parent)]

    pack, proj = _make_pack(
        tmp_path,
        concurrency={"max_agents": 3, "pytest_workers_per_agent": 2},
        toolchains={"py": tc},
        project_toolchain="py",
    )
    wb = _workbench_module()
    monkeypatch.setattr(wb, "PACK", pack)

    wb_ids = ("T01", "T02", "T03")
    envs: dict[str, dict[str, str]] = {}
    for wid in wb_ids:
        created = wb.create_workbench(pack, wid, project="demo", toolchain="py")
        envs[wid] = dict(created["env"])

    cfg_path = str((pack / "config" / "pack.json").resolve())
    gates = ["coverage", "lcov", "crap", "dry", "unit"]
    if ruff_bin:
        gates.insert(0, "lint")

    def run_worker(wid: str) -> tuple[str, int, str, str]:
        proc_env = dict(os.environ)
        proc_env.pop("PACK_PROJECT", None)
        proc_env.update(envs[wid])
        proc_env["SWARM_CONFIG"] = cfg_path
        proc = subprocess.run(
            [sys.executable, str(PACK / "tools" / "gate.py"), *gates],
            cwd=PACK,
            env=proc_env,
            capture_output=True,
            text=True,
            check=False,
        )
        return wid, proc.returncode, proc.stdout, proc.stderr

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(run_worker, wb_ids))

    for wid, code, stdout, stderr in results:
        assert code == 0, (
            f"{wid} failed ({code}):\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}"
        )
        art = pack / "tmp" / "wb" / wid / "artifacts"
        assert (art / ".coverage").is_file()
        assert (art / "target" / "coverage" / "python" / "lcov.info").is_file()
        assert (art / ".metrics" / "crap.edn").is_file()
        assert (art / ".metrics" / "dry.edn").is_file()
        assert (art / ".pytest_cache").is_dir()
        for gate_name in gates:
            receipt = art / "receipts" / f"{gate_name}.json"
            assert receipt.is_file()
            payload = json.loads(receipt.read_text(encoding="utf-8"))
            assert payload["exit_code"] == 0

    assert not (proj / ".coverage").exists()
    assert not (proj / ".metrics").exists()
    if ruff_bin:
        assert not (proj / ".ruff_cache").exists()


def test_workbench_text_output_errors_and_force_clean(tmp_path, monkeypatch, capsys):
    pack, _ = _make_pack(
        tmp_path,
        toolchains={"default": {"python": sys.executable}},
    )
    wb = _workbench_module()
    monkeypatch.setattr(wb, "PACK", pack)

    assert wb.main(["status"]) == 0
    assert "No workbenches." in capsys.readouterr().out
    assert wb.main(["clean", "--all"]) == 0
    assert "no inactive workbenches" in capsys.readouterr().out
    assert wb.main(["clean"]) == 1
    assert "specify <wb-id> or --all" in capsys.readouterr().err

    assert wb.main(["create", "wb-text", "--json"]) == 0
    meta = json.loads(capsys.readouterr().out)
    assert meta["wb_id"] == "wb-text"

    # Re-create preserves created_at; corrupting meta.json triggers fallback
    assert wb.main(["create", "wb-text"]) == 0
    assert "workbench wb-text ready:" in capsys.readouterr().out

    # Populate a >1KB file so _human_size exercises KB formatting in status table
    scratch_big = pack / "tmp" / "wb" / "wb-text" / "scratch" / "big.bin"
    scratch_big.write_bytes(b"x" * 2048)

    # Malformed active board task JSON is ignored safely; valid active task blocks clean without --force
    tasks_dir = pack / "local" / "boards" / "g1" / "tasks"
    tasks_dir.mkdir(parents=True)
    (tasks_dir / "bad.json").write_text("{broken", encoding="utf-8")
    (tasks_dir / "T01.json").write_text(
        json.dumps({"id": "T01", "status": "in_progress", "wb": "wb-text"}),
        encoding="utf-8",
    )

    assert wb.main(["status"]) == 0
    table = capsys.readouterr().out
    assert "| wb-text |" in table
    assert "KB" in table
    assert "| yes |" in table

    assert wb.main(["clean", "wb-text"]) == 1
    assert "active on a board task" in capsys.readouterr().err

    assert wb.main(["clean", "wb-text", "--force"]) == 0
    assert "removed: wb-text" in capsys.readouterr().out

    # Error cases: unknown project, unknown toolchain, missing workbench
    assert wb.main(["create", "wb-err", "--project", "nope"]) == 1
    assert "unknown project" in capsys.readouterr().err
    assert wb.main(["create", "wb-err", "--toolchain", "nope"]) == 1
    assert "unknown toolchain" in capsys.readouterr().err
    assert wb.main(["env", "missing-wb"]) == 1
    assert "workbench not found" in capsys.readouterr().err
    assert wb.main(["clean", "missing-wb"]) == 1
    assert "workbench not found" in capsys.readouterr().err

    # Corrupt meta.json on load_meta
    wdir = pack / "tmp" / "wb" / "wb-badmeta"
    wdir.mkdir(parents=True)
    (wdir / "meta.json").write_text("[]", encoding="utf-8")
    assert wb.main(["env", "wb-badmeta"]) == 1
    assert "invalid metadata" in capsys.readouterr().err


def test_evict_inactive_frees_oldest_inactive_workbench_only(
    tmp_path, monkeypatch, capsys
):
    pack, _ = _make_pack(
        tmp_path,
        concurrency={"max_agents": 2, "pytest_workers_per_agent": 2},
    )
    wb = _workbench_module()
    monkeypatch.setattr(wb, "PACK", pack)

    # Create two workbenches: oldest is active, second is inactive
    assert wb.main(["create", "wb-active"]) == 0
    assert wb.main(["create", "wb-stale"]) == 0
    tasks_dir = pack / "local" / "boards" / "g1" / "tasks"
    tasks_dir.mkdir(parents=True)
    (tasks_dir / "T01.json").write_text(
        json.dumps({"id": "T01", "status": "in_progress", "wb": "wb-active"}),
        encoding="utf-8",
    )
    capsys.readouterr()

    # Without --evict-inactive, fails with active/inactive hint
    assert wb.main(["create", "wb-new"]) == 1
    assert "--evict-inactive" in capsys.readouterr().err

    # --evict-inactive evicts wb-stale while preserving wb-active
    assert wb.main(["create", "wb-new", "--evict-inactive", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["evicted"] == ["wb-stale"]
    assert payload["env"]["PYTHONDONTWRITEBYTECODE"] == "1"
    assert not (pack / "tmp" / "wb" / "wb-stale").exists()
    assert (pack / "tmp" / "wb" / "wb-active").is_dir()

    # If wb-new is also active, all 2/2 are active -> evict refuses safely
    (tasks_dir / "T02.json").write_text(
        json.dumps({"id": "T02", "status": "in_progress", "wb": "wb-new"}),
        encoding="utf-8",
    )
    assert wb.main(["create", "wb-third", "--evict-inactive"]) == 1
    assert "all 2 workbenches are active" in capsys.readouterr().err


def _init_git_repo(proj: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=proj, check=True)
    subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=proj, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=proj, check=True)
    subprocess.run(["git", "add", "."], cwd=proj, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=proj, check=True)


def _enable_worktree_mode(pack: Path, **entry_overrides) -> None:
    cfg_path = pack / "config" / "pack.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    entry = cfg["projects"]["demo"]
    entry["isolation_mode"] = "worktree"
    entry.update(entry_overrides)
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


def _make_worktree_pack(
    tmp_path: Path, *, concurrency: dict | None = None, **entry_overrides
) -> tuple[Path, Path]:
    pack, proj = _make_pack(tmp_path, concurrency=concurrency)
    _enable_worktree_mode(pack, **entry_overrides)
    _init_git_repo(proj)
    return pack, proj


def test_link_worktree_deps_skips_escape_and_never_clobbers_real_dir(tmp_path):
    wb = _workbench_module()
    base = tmp_path / "proj"
    repo = tmp_path / "wb" / "repo"
    repo.mkdir(parents=True)
    (base / "node_modules" / "pkg").mkdir(parents=True)
    (base / "node_modules" / "pkg" / "index.js").write_text("base\n", encoding="utf-8")
    (base / "real").mkdir()
    (base / "real" / "base.txt").write_text("base\n", encoding="utf-8")
    (base / "venv").mkdir()
    (base / "venv" / "pyvenv.cfg").write_text("home = /usr\n", encoding="utf-8")
    (tmp_path / "outside_dep").mkdir()
    (tmp_path / "outside_dep" / "secret.txt").write_text("secret\n", encoding="utf-8")
    # Real directories already inside the worktree must never be replaced.
    (repo / "node_modules").mkdir()
    (repo / "node_modules" / "worktree.txt").write_text("worktree\n", encoding="utf-8")
    (repo / "real").mkdir()
    (repo / "real" / "worktree.txt").write_text("worktree\n", encoding="utf-8")

    wb._link_worktree_deps(
        base,
        repo,
        {
            "worktree_symlinks": [
                "../outside_dep",
                "nested/../../outside_dep",
                "node_modules",
                "real",
                "venv",
            ]
        },
    )

    # No symlink escaped the worktree to the sibling dependency.
    escaped = tmp_path / "wb" / "outside_dep"
    assert not escaped.exists()
    assert not escaped.is_symlink()
    # Existing real directories are untouched, not converted to symlinks.
    assert not (repo / "node_modules").is_symlink()
    assert (repo / "node_modules" / "worktree.txt").read_text(encoding="utf-8") == (
        "worktree\n"
    )
    assert not (repo / "real").is_symlink()
    assert (repo / "real" / "worktree.txt").read_text(encoding="utf-8") == "worktree\n"
    # A normal dependency is still linked to the base copy.
    assert (repo / "venv").is_symlink()
    assert (repo / "venv").resolve() == (base / "venv").resolve()


def test_worktree_create_fails_cleanly_when_root_missing_or_not_git(
    tmp_path, monkeypatch, capsys
):
    pack, proj = _make_pack(tmp_path)
    _enable_worktree_mode(pack)
    wb = _workbench_module()
    monkeypatch.setattr(wb, "PACK", pack)

    # project_root does not exist at all
    cfg_path = pack / "config" / "pack.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["projects"]["demo"]["project_root"] = str(tmp_path / "missing-proj")
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    assert wb.main(["create", "wt-missing"]) == 1
    err = capsys.readouterr().err
    assert err.startswith("workbench: project_root not found for worktree:")
    wdir = pack / "tmp" / "wb" / "wt-missing"
    assert not (wdir / "repo").exists()
    assert not (wdir / "meta.json").exists()
    assert not (wdir / "env.sh").exists()

    # project_root exists but is not a git repository
    cfg["projects"]["demo"]["project_root"] = str(proj)
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    assert wb.main(["create", "wt-nongit"]) == 1
    err = capsys.readouterr().err
    assert "workbench: failed to create git worktree at" in err
    assert "not a git repository" in err
    wdir = pack / "tmp" / "wb" / "wt-nongit"
    assert not (wdir / "repo").exists()
    assert not (wdir / "meta.json").exists()
    assert not (wdir / "env.sh").exists()


def test_worktree_symlinks_untracked_land_and_clean_prunes(
    tmp_path, monkeypatch, capsys
):
    pack, proj = _make_pack(tmp_path, concurrency={"max_agents": 4})
    # Add ignored dependency folders that should be symlinked, not copied
    (proj / ".gitignore").write_text(
        "node_modules/\nweb/node_modules/\n", encoding="utf-8"
    )
    (proj / "node_modules" / "pkg").mkdir(parents=True)
    (proj / "node_modules" / "pkg" / "index.js").write_text(
        "module.exports=1;\n", encoding="utf-8"
    )
    (proj / "web" / "node_modules" / "react").mkdir(parents=True)
    (proj / "web" / "node_modules" / "react" / "index.js").write_text(
        "export default {};\n", encoding="utf-8"
    )
    (proj / "web" / "package.json").write_text("{}\n", encoding="utf-8")
    _init_git_repo(proj)
    _enable_worktree_mode(pack, gates_cwd="web")

    wb = _workbench_module()
    monkeypatch.setattr(wb, "PACK", pack)

    assert wb.main(["create", "wt-1", "--project", "demo"]) == 0
    capsys.readouterr()

    wt_repo = pack / "tmp" / "wb" / "wt-1" / "repo"
    assert (wt_repo / "node_modules").is_symlink()
    assert (wt_repo / "web" / "node_modules").is_symlink()
    assert (wt_repo / "node_modules").resolve() == (proj / "node_modules").resolve()
    assert (wt_repo / "web" / "node_modules").resolve() == (
        proj / "web" / "node_modules"
    ).resolve()

    # Make tracked edit and untracked file inside worktree
    (wt_repo / "app" / "calc.py").write_text(
        "def add(left: int, right: int) -> int:\n    return left + right + 1\n",
        encoding="utf-8",
    )
    (wt_repo / "app" / "extra.py").write_text("VAL = 42\n", encoding="utf-8")

    # Dry-run land leaves base untouched
    assert wb.main(["land", "wt-1", "--dry-run", "--json"]) == 0
    dry_res = json.loads(capsys.readouterr().out)
    assert dry_res["dry_run"] is True
    assert dry_res["applied"] is False
    assert dry_res["untracked_files"] == ["app/extra.py"]
    assert dry_res["tracked_patch_bytes"] > 0
    assert not (proj / "app" / "extra.py").exists()
    assert (proj / "app" / "calc.py").read_text(encoding="utf-8") == (
        "def add(left: int, right: int) -> int:\n    return left + right\n"
    )

    # Real land applies tracked diff + untracked file without committing
    assert wb.main(["land", "wt-1", "--json"]) == 0
    landed = json.loads(capsys.readouterr().out)
    assert landed["applied"] is True
    assert landed["untracked_files"] == ["app/extra.py"]
    assert (proj / "app" / "calc.py").read_text(encoding="utf-8") == (
        "def add(left: int, right: int) -> int:\n    return left + right + 1\n"
    )
    assert (proj / "app" / "extra.py").read_text(encoding="utf-8") == "VAL = 42\n"
    status = _git(proj, "status", "--porcelain")
    assert status.returncode == 0, status.stderr
    assert status.stdout == " M app/calc.py\n?? app/extra.py\n"

    # Clean removes worktree and prunes git worktree list
    assert wb.main(["clean", "wt-1"]) == 0
    capsys.readouterr()
    wdir = pack / "tmp" / "wb" / "wt-1"
    assert not wdir.exists()
    assert (wt_repo.resolve()) not in _worktree_paths(proj)


def test_land_commits_ahead_diffs_from_base_head_without_base_commit(
    tmp_path, monkeypatch, capsys
):
    pack, proj = _make_worktree_pack(tmp_path)
    wb = _workbench_module()
    monkeypatch.setattr(wb, "PACK", pack)

    created = wb.create_workbench(pack, "wt-commits", project="demo")
    base_head = created["base_head"]
    assert base_head == _git_out(proj, "rev-parse", "HEAD")
    wt_repo = Path(created["worktree_path"])

    (wt_repo / "app" / "calc.py").write_text(
        "def add(left: int, right: int) -> int:\n    return left + right + 7\n",
        encoding="utf-8",
    )
    _git(wt_repo, "add", "app/calc.py")
    commit = _git(wt_repo, "commit", "-q", "-m", "committed change")
    assert commit.returncode == 0, commit.stderr
    assert _git_out(wt_repo, "rev-list", "--count", f"{base_head}..HEAD") == "1"

    assert wb.main(["land", "wt-commits", "--json"]) == 0
    landed = json.loads(capsys.readouterr().out)
    assert landed["applied"] is True
    assert landed["tracked_patch_bytes"] > 0
    assert landed["untracked_files"] == []

    # The committed change is applied to the base working tree, not committed.
    assert (proj / "app" / "calc.py").read_text(encoding="utf-8") == (
        "def add(left: int, right: int) -> int:\n    return left + right + 7\n"
    )
    assert _git_out(proj, "rev-parse", "HEAD") == base_head
    assert _git_out(proj, "status", "--porcelain") == "M app/calc.py"
    # The worktree branch still owns its commit.
    assert _git_out(proj, "rev-list", "--count", f"{base_head}..swarm/wt-commits") == (
        "1"
    )


def test_land_rejects_shared_mode_cleanly(tmp_path, monkeypatch, capsys):
    pack, _ = _make_pack(tmp_path)
    wb = _workbench_module()
    monkeypatch.setattr(wb, "PACK", pack)

    assert wb.main(["create", "wb-shared", "--project", "demo"]) == 0
    capsys.readouterr()
    assert wb.main(["land", "wb-shared"]) == 1
    err = capsys.readouterr().err
    assert err == (
        "workbench: workbench 'wb-shared' uses isolation_mode='shared'; "
        "land requires 'worktree'\n"
    )


def test_land_zero_change_reports_no_patch_and_leaves_base_untouched(
    tmp_path, monkeypatch, capsys
):
    pack, proj = _make_worktree_pack(tmp_path)
    wb = _workbench_module()
    monkeypatch.setattr(wb, "PACK", pack)

    assert wb.main(["create", "wt-zero", "--project", "demo"]) == 0
    capsys.readouterr()
    base_head = _git_out(proj, "rev-parse", "HEAD")
    before = _tree_snapshot(proj)

    assert wb.main(["land", "wt-zero", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result == {
        "wb_id": "wt-zero",
        "applied": False,
        "tracked_patch_bytes": 0,
        "untracked_files": [],
        "dry_run": False,
    }
    assert _tree_snapshot(proj) == before
    assert _git_out(proj, "rev-parse", "HEAD") == base_head
    assert _git_out(proj, "status", "--porcelain") == ""


def test_land_tracked_conflict_fails_loudly_and_preserves_base(
    tmp_path, monkeypatch, capsys
):
    pack, proj = _make_worktree_pack(tmp_path)
    wb = _workbench_module()
    monkeypatch.setattr(wb, "PACK", pack)

    assert wb.main(["create", "wt-conflict", "--project", "demo"]) == 0
    capsys.readouterr()
    wt_repo = pack / "tmp" / "wb" / "wt-conflict" / "repo"
    (wt_repo / "app" / "calc.py").write_text(
        "def add(left: int, right: int) -> int:\n    return left + right + 1\n",
        encoding="utf-8",
    )
    # A dirty base with a conflicting edit makes `git apply --check` fail.
    (proj / "app" / "calc.py").write_text(
        "def add(left: int, right: int) -> int:\n    return left + right + 2\n",
        encoding="utf-8",
    )
    base_head = _git_out(proj, "rev-parse", "HEAD")
    before = _tree_snapshot(proj)

    assert wb.main(["land", "wt-conflict"]) == 1
    err = capsys.readouterr().err
    assert err.startswith("workbench: conflict landing wt-conflict onto ")
    assert "patch failed" in err or "does not apply" in err
    assert _tree_snapshot(proj) == before
    assert _git_out(proj, "rev-parse", "HEAD") == base_head


def test_cleanup_worktree_deletes_merged_branch_preserves_unmerged(
    tmp_path, monkeypatch
):
    pack, proj = _make_worktree_pack(tmp_path)
    wb = _workbench_module()
    monkeypatch.setattr(wb, "PACK", pack)

    base_head = _git_out(proj, "rev-parse", "HEAD")
    merged = wb.create_workbench(pack, "wt-merged", project="demo")
    unmerged = wb.create_workbench(pack, "wt-unmerged", project="demo")

    merged_repo = Path(merged["worktree_path"])
    (merged_repo / "app" / "merged.py").write_text("MERGED = 1\n", encoding="utf-8")
    _git(merged_repo, "add", "app/merged.py")
    assert _git(merged_repo, "commit", "-q", "-m", "merged").returncode == 0
    merge = _git(proj, "merge", "--ff-only", "swarm/wt-merged")
    assert merge.returncode == 0, merge.stderr
    assert "swarm/wt-merged" in _branches(proj)

    unmerged_repo = Path(unmerged["worktree_path"])
    (unmerged_repo / "app" / "pending.py").write_text("PENDING = 1\n", encoding="utf-8")
    _git(unmerged_repo, "add", "app/pending.py")
    assert _git(unmerged_repo, "commit", "-q", "-m", "pending").returncode == 0
    assert _git_out(proj, "rev-list", "--count", f"{base_head}..swarm/wt-unmerged") == (
        "1"
    )

    wb._cleanup_worktree(pack / "tmp" / "wb" / "wt-merged")
    wb._cleanup_worktree(pack / "tmp" / "wb" / "wt-unmerged")

    live = _worktree_paths(proj)
    assert merged_repo.resolve() not in live
    assert unmerged_repo.resolve() not in live
    assert not merged_repo.exists()
    assert not unmerged_repo.exists()
    branches = _branches(proj)
    assert "swarm/wt-merged" not in branches
    assert "swarm/wt-unmerged" in branches
    assert _git_out(proj, "branch", "--contains", "swarm/wt-unmerged") != ""
    assert _git_out(proj, "rev-list", "--count", f"{base_head}..swarm/wt-unmerged") == (
        "1"
    )
