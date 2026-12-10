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
    gates: dict | None = None,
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
                "gates": gates or {},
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
    assert "clean" in result.stdout


def test_create_env_status_and_clean_with_defaults(tmp_path, monkeypatch, capsys):
    pack, _ = _make_pack(tmp_path)
    wb = _workbench_module()
    monkeypatch.setattr(wb, "PACK", pack)
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)

    assert wb.main(["create", "T01", "--project", "demo"]) == 0
    capsys.readouterr()

    wdir = pack / "tmp" / "wb" / "T01"
    # Exactly four buckets plus the two tool-owned root files — no artifacts/,
    # no build/.
    assert sorted(entry.name for entry in wdir.iterdir()) == [
        "env.sh",
        "gates",
        "logs",
        "meta.json",
        "reports",
        "scratch",
    ]
    assert (wdir / "gates" / "receipts").is_dir()
    assert not (wdir / "artifacts").exists()
    assert not (wdir / "build").exists()
    meta = json.loads((wdir / "meta.json").read_text(encoding="utf-8"))
    assert meta["wb_id"] == "T01"
    assert meta["project"] == "demo"
    assert meta["max_agents"] == 3
    assert meta["pytest_workers_per_agent"] == 3
    assert (wdir / "env.sh").is_file()

    assert wb.main(["env", "T01", "--json"]) == 0
    env_json = json.loads(capsys.readouterr().out)
    gates = str((wdir / "gates").resolve())
    assert env_json["SWARM_WB"] == "T01"
    assert env_json["PACK_PROJECT"] == "demo"
    assert env_json["SWARM_WORKERS"] == "3"
    assert env_json["SWARM_ARTIFACTS_DIR"] == gates
    assert env_json["SWARM_GATES_DIR"] == gates
    assert env_json["SWARM_REPORTS_DIR"] == str((wdir / "reports").resolve())
    assert env_json["SWARM_LOGS_DIR"] == str((wdir / "logs").resolve())
    assert env_json["SWARM_SCRATCH_DIR"] == str((wdir / "scratch").resolve())
    assert env_json["PYTEST_ADDOPTS"] == (
        f"-o cache_dir={(pack / 'tmp' / '.cache' / 'pytest' / 'T01').resolve()}"
    )
    assert env_json["UV_CACHE_DIR"] == str((pack / "tmp" / ".cache" / "uv").resolve())
    assert env_json["RUFF_CACHE_DIR"] == str(
        (pack / "tmp" / ".cache" / "ruff" / "T01").resolve()
    )
    assert env_json["CCACHE_DIR"] == str(
        (pack / "tmp" / ".cache" / "ccache").resolve()
    )

    assert wb.main(["env", "T01", "--shell"]) == 0
    shell_out = capsys.readouterr().out
    assert "export SWARM_WB=T01" in shell_out
    assert f"export SWARM_GATES_DIR={gates}" in shell_out
    assert f"export SWARM_REPORTS_DIR={(wdir / 'reports').resolve()}" in shell_out

    # tmp/latest/<project> addresses the workbench by project, relatively.
    link = pack / "tmp" / "latest" / "demo"
    assert link.is_symlink()
    assert os.readlink(link) == os.path.join("..", "wb", "T01")
    assert link.resolve() == wdir.resolve()

    receipt = wdir / "gates" / "receipts" / "unit.json"
    receipt.write_text('{"exit_code": 0}\n', encoding="utf-8")

    assert wb.main(["status", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert len(rows) == 1
    assert rows[0]["wb_id"] == "T01"
    assert rows[0]["receipt_count"] == 1
    assert rows[0]["disk_bytes"] > 0
    assert rows[0]["stray"] == []

    assert wb.main(["clean", "T01"]) == 0
    capsys.readouterr()
    assert not wdir.exists()
    # No workbench is left for the project, so the stale link is dropped too.
    assert not link.is_symlink()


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
    assert env_json["RUFF_CACHE_DIR"] == str(
        (pack / "tmp" / ".cache" / "ruff" / "wb-tc").resolve()
    )
    assert env_json["CCACHE_DIR"] == str(
        (pack / "tmp" / ".cache" / "ccache").resolve()
    )
    assert env_json["PATH"].startswith(f"/opt/cuda/bin{os.pathsep}")


def test_concurrency_cap_enforced_and_clean_all_removes_every_workbench(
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

    # workbenches are plain sandboxes now: nothing outside them marks one busy
    assert wb.main(["clean", "--all", "--json"]) == 0
    cleaned = json.loads(capsys.readouterr().out)["removed"]
    assert cleaned == ["wb-1", "wb-2"]
    assert not (pack / "tmp" / "wb" / "wb-1").is_dir()
    assert wb.main(["create", "wb-3"]) == 0


def _pytest_cov_available() -> bool:
    """Can the gate's interpreter start coverage inside every xdist worker?

    A bare ``coverage run --parallel-mode -m pytest -n N`` instruments only the
    controller process: the workers are separate interpreters that never start
    coverage, so ``coverage combine`` leaves a data file with zero executed
    lines and CRAP then scores the whole app as untested.  The runner's own
    ``--cov`` plugin is the documented working route for ``-n`` runs, but it is
    an optional project dependency, so the fixture below falls back to a
    genuinely serial ``coverage run`` (one worker, controller traces the tests).
    """
    completed = subprocess.run(
        [sys.executable, "-c", "import pytest_cov"],
        capture_output=True,
        check=False,
    )
    return completed.returncode == 0


def test_parallel_three_workbenches_zero_collisions(tmp_path, monkeypatch):
    ruff_bin = _find_ruff()
    tc: dict[str, object] = {"python": sys.executable}
    if ruff_bin:
        tc["ruff"] = ruff_bin
        tc["extra_path"] = [str(Path(ruff_bin).parent)]

    # Coverage must really collect: the fixture used to inherit the generated
    # parallel-coverage gate, which records nothing under xdist and asserted a
    # green gate over a 0%-coverage run.  Pick the route the plugin supports,
    # and the worker count that goes with it.
    plugin_route = _pytest_cov_available()
    coverage_gate = (
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "--cov=<PROJECT>/app",
            "--cov-branch",
            "--cov-report=",
            "tests/unit",
        ]
        if plugin_route
        else [
            sys.executable,
            "-m",
            "coverage",
            "run",
            "--branch",
            "--source=<PROJECT>/app",
            "--data-file",
            "<ARTIFACTS>/.coverage",
            "-m",
            "pytest",
            "-q",
            "tests/unit",
        ]
    )
    pack, proj = _make_pack(
        tmp_path,
        concurrency={
            "max_agents": 3,
            "pytest_workers_per_agent": 2 if plugin_route else 1,
        },
        toolchains={"py": tc},
        project_toolchain="py",
        gates={"coverage": coverage_gate},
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

    # gate.py resolves its own caches against the real pack's PACK constant, not
    # the fixture's, so the per-workbench pytest buckets it drops there are
    # cleaned up rather than left behind by the suite.
    real_pytest_cache = PACK / "tmp" / ".cache" / "pytest"
    try:
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(run_worker, wb_ids))

        for wid, code, stdout, stderr in results:
            assert code == 0, (
                f"{wid} failed ({code}):\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}"
            )
            art = pack / "tmp" / "wb" / wid / "gates"
            assert (art / ".coverage").is_file()
            assert (art / "target" / "coverage" / "python" / "lcov.info").is_file()
            assert (art / ".metrics" / "crap.edn").is_file()
            assert (art / ".metrics" / "dry.edn").is_file()
            for gate_name in gates:
                receipt = art / "receipts" / f"{gate_name}.json"
                assert receipt.is_file()
                payload = json.loads(receipt.read_text(encoding="utf-8"))
                assert payload["exit_code"] == 0

        assert not (proj / ".coverage").exists()
        assert not (proj / ".metrics").exists()
        assert not (proj / ".pytest_cache").exists()
        if ruff_bin:
            assert not (proj / ".ruff_cache").exists()
    finally:
        for wid in wb_ids:
            shutil.rmtree(real_pytest_cache / wid, ignore_errors=True)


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
    assert "specify <wb-id>, --project <p>, or --all" in capsys.readouterr().err

    assert wb.main(["create", "wb-text", "--json"]) == 0
    meta = json.loads(capsys.readouterr().out)
    assert meta["wb_id"] == "wb-text"

    # Re-create preserves created_at; corrupting meta.json triggers fallback
    assert wb.main(["create", "wb-text"]) == 0
    assert "workbench wb-text ready:" in capsys.readouterr().out

    # Populate a >1KB file so _human_size exercises KB formatting in status table
    scratch_big = pack / "tmp" / "wb" / "wb-text" / "scratch" / "big.bin"
    scratch_big.write_bytes(b"x" * 2048)


    assert wb.main(["status"]) == 0
    table = capsys.readouterr().out
    assert "| wb-text |" in table
    assert "KB" in table
    assert "Active" not in table

    assert wb.main(["clean", "wb-text"]) == 0
    assert "removed: wb-text" in capsys.readouterr().out

    # already removed above: cleaning it again is a clear error, not a crash
    assert wb.main(["clean", "wb-text", "--force"]) == 1
    assert "not found" in capsys.readouterr().err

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


def test_evict_inactive_frees_the_oldest_workbench(tmp_path, monkeypatch, capsys):
    pack, _ = _make_pack(
        tmp_path,
        concurrency={"max_agents": 2, "pytest_workers_per_agent": 2},
    )
    wb = _workbench_module()
    monkeypatch.setattr(wb, "PACK", pack)

    assert wb.main(["create", "wb-old"]) == 0
    assert wb.main(["create", "wb-new"]) == 0
    capsys.readouterr()

    # Cap reached without --evict-inactive
    assert wb.main(["create", "wb-third"]) == 1
    assert "--evict-inactive" in capsys.readouterr().err

    # --evict-inactive reclaims the oldest sandbox, keeping the newer one
    assert wb.main(["create", "wb-third", "--evict-inactive", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["evicted"] == ["wb-old"]
    assert payload["env"]["PYTHONDONTWRITEBYTECODE"] == "1"
    assert not (pack / "tmp" / "wb" / "wb-old").exists()
    assert (pack / "tmp" / "wb" / "wb-new").is_dir()

    # Forcing past the cap still works when nothing may be evicted
    assert wb.main(["create", "wb-fourth", "--force"]) == 0


# --- the four-bucket layout, migration, latest link, strays ----------------

SECOND_PROJECT = {
    "project_root": "",
    "source_roots": ["app"],
    "artifacts_root": "<PACK>/tmp/other",
    "toolchain": "default",
}


def _add_second_project(pack: Path, tmp_path: Path, name: str = "other") -> Path:
    """Give the fixture pack a second project so clean-by-project is testable."""
    other = tmp_path / name
    (other / "app").mkdir(parents=True, exist_ok=True)
    (other / "app" / "mod.py").write_text("z = 1\n", encoding="utf-8")
    cfg_path = pack / "config" / "pack.json"
    config = json.loads(cfg_path.read_text(encoding="utf-8"))
    config["projects"][name] = {**SECOND_PROJECT, "project_root": str(other)}
    cfg_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
    return other


def test_legacy_artifacts_and_build_are_migrated_so_receipts_survive(
    tmp_path, monkeypatch, capsys
):
    pack, _ = _make_pack(tmp_path)
    wb = _workbench_module()
    monkeypatch.setattr(wb, "PACK", pack)

    wdir = pack / "tmp" / "wb" / "legacy"
    (wdir / "artifacts" / "receipts").mkdir(parents=True)
    (wdir / "artifacts" / "receipts" / "unit.json").write_text(
        '{"exit_code": 0}\n', encoding="utf-8"
    )
    (wdir / "artifacts" / "coverage").mkdir()
    (wdir / "artifacts" / "coverage" / "lcov.info").write_text("TN:\n", encoding="utf-8")
    (wdir / "build" / "obj").mkdir(parents=True)
    (wdir / "build" / "obj" / "out.o").write_text("x", encoding="utf-8")
    (wdir / "meta.json").write_text(
        json.dumps({"wb_id": "legacy", "project": "demo"}), encoding="utf-8"
    )

    assert wb.main(["env", "legacy", "--json"]) == 0
    env_json = json.loads(capsys.readouterr().out)

    assert env_json["SWARM_ARTIFACTS_DIR"] == str((wdir / "gates").resolve())
    assert json.loads(
        (wdir / "gates" / "receipts" / "unit.json").read_text(encoding="utf-8")
    )["exit_code"] == 0
    assert (wdir / "gates" / "coverage" / "lcov.info").is_file()
    assert (wdir / "scratch" / "build" / "obj" / "out.o").is_file()
    assert not (wdir / "artifacts").exists()
    assert not (wdir / "build").exists()

    assert wb.main(["status", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["receipt_count"] == 1
    assert rows[0]["stray"] == []


def test_create_migrates_a_legacy_directory_instead_of_recreating_buckets(
    tmp_path, monkeypatch, capsys
):
    pack, _ = _make_pack(tmp_path)
    wb = _workbench_module()
    monkeypatch.setattr(wb, "PACK", pack)

    wdir = pack / "tmp" / "wb" / "legacy"
    (wdir / "artifacts" / "receipts").mkdir(parents=True)
    (wdir / "artifacts" / "receipts" / "lint.json").write_text("{}", encoding="utf-8")
    (wdir / "meta.json").write_text(
        json.dumps(
            {"wb_id": "legacy", "project": "demo", "created_at": "2026-01-01T00:00:00Z"}
        ),
        encoding="utf-8",
    )

    assert wb.main(["create", "legacy", "--project", "demo", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)

    assert payload["migrated"] == ["artifacts -> gates"]
    assert payload["created_at"] == "2026-01-01T00:00:00Z"
    assert (wdir / "gates" / "receipts" / "lint.json").is_file()
    assert not (wdir / "artifacts").exists()


def test_a_colliding_legacy_receipt_is_parked_beside_the_tool_copy(
    tmp_path, monkeypatch, capsys
):
    pack, _ = _make_pack(tmp_path)
    wb = _workbench_module()
    monkeypatch.setattr(wb, "PACK", pack)

    wdir = pack / "tmp" / "wb" / "legacy"
    (wdir / "gates" / "receipts").mkdir(parents=True)
    (wdir / "gates" / "receipts" / "unit.json").write_text(
        '{"exit_code": 1}\n', encoding="utf-8"
    )
    (wdir / "artifacts" / "receipts").mkdir(parents=True)
    (wdir / "artifacts" / "receipts" / "unit.json").write_text(
        '{"exit_code": 0}\n', encoding="utf-8"
    )
    (wdir / "meta.json").write_text(
        json.dumps({"wb_id": "legacy", "project": "demo"}), encoding="utf-8"
    )

    assert wb.main(["env", "legacy", "--json"]) == 0
    capsys.readouterr()

    assert (wdir / "gates" / "receipts" / "unit.json").read_text(
        encoding="utf-8"
    ) == '{"exit_code": 1}\n'
    parked = wdir / "gates" / "receipts" / "unit.json.legacy"
    assert parked.read_text(encoding="utf-8") == '{"exit_code": 0}\n'
    assert not (wdir / "artifacts").exists()


def test_latest_is_relative_and_follows_the_newest_workbench_per_project(
    tmp_path, monkeypatch, capsys
):
    pack, _ = _make_pack(tmp_path)
    wb = _workbench_module()
    monkeypatch.setattr(wb, "PACK", pack)

    assert wb.main(["create", "first"]) == 0
    assert wb.main(["create", "second"]) == 0
    capsys.readouterr()

    link = pack / "tmp" / "latest" / "demo"
    assert link.is_symlink()
    assert not os.path.isabs(os.readlink(link))
    assert os.readlink(link) == os.path.join("..", "wb", "second")
    assert link.resolve() == (pack / "tmp" / "wb" / "second").resolve()
    assert wb.latest_link(pack, "demo") == link

    # `wb env` re-points at the newest workbench of that project, not the one named.
    assert wb.main(["env", "first", "--json"]) == 0
    capsys.readouterr()
    assert os.readlink(link) == os.path.join("..", "wb", "second")

    # Cleaning the newest re-points the link instead of leaving it dangling.
    assert wb.main(["clean", "second"]) == 0
    capsys.readouterr()
    assert os.readlink(link) == os.path.join("..", "wb", "first")

    # Cleaning the last one drops the link entirely.
    assert wb.main(["clean", "first"]) == 0
    capsys.readouterr()
    assert not link.is_symlink()
    assert not link.exists()


def test_latest_is_updated_on_create_through_the_library_api(
    tmp_path, monkeypatch
):
    pack, _ = _make_pack(tmp_path)
    wb = _workbench_module()
    monkeypatch.setattr(wb, "PACK", pack)

    created = wb.create_workbench(pack, "T01", project="demo")

    assert created["latest"] == os.path.join("..", "wb", "T01")
    assert wb.newest_workbench(pack, "demo") == "T01"
    assert wb.project_workbenches(pack, "demo") == ["T01"]
    assert wb.point_latest(pack, "") == ""
    assert wb.point_latest(pack, "no-such-project") == ""
    assert not (pack / "tmp" / "latest" / "no-such-project").exists()


def test_clean_by_project_removes_only_that_projects_workbenches(
    tmp_path, monkeypatch, capsys
):
    pack, _ = _make_pack(tmp_path)
    _add_second_project(pack, tmp_path)
    wb = _workbench_module()
    monkeypatch.setattr(wb, "PACK", pack)

    assert wb.main(["create", "demo-1", "--project", "demo"]) == 0
    assert wb.main(["create", "other-1", "--project", "other"]) == 0
    assert wb.main(["create", "demo-2", "--project", "demo"]) == 0
    capsys.readouterr()

    assert os.readlink(pack / "tmp" / "latest" / "demo") == os.path.join(
        "..", "wb", "demo-2"
    )

    assert wb.main(["clean", "--project", "demo", "--json"]) == 0
    removed = json.loads(capsys.readouterr().out)["removed"]
    assert sorted(removed) == ["demo-1", "demo-2"]
    assert not (pack / "tmp" / "wb" / "demo-1").exists()
    assert not (pack / "tmp" / "wb" / "demo-2").exists()
    assert (pack / "tmp" / "wb" / "other-1").is_dir()
    assert not (pack / "tmp" / "latest" / "demo").is_symlink()
    assert os.readlink(pack / "tmp" / "latest" / "other") == os.path.join(
        "..", "wb", "other-1"
    )


def test_stray_entries_are_reported_but_never_block(tmp_path, monkeypatch, capsys):
    pack, _ = _make_pack(tmp_path)
    wb = _workbench_module()
    monkeypatch.setattr(wb, "PACK", pack)

    assert wb.main(["create", "clean-wb"]) == 0
    capsys.readouterr()
    wdir = pack / "tmp" / "wb" / "clean-wb"
    (wdir / "stray.txt").write_text("x", encoding="utf-8")

    project_artifacts = pack / "tmp" / "demo"
    (project_artifacts / "receipts").mkdir(parents=True)
    (project_artifacts / "receipts" / "unit.json").write_text("{}", encoding="utf-8")
    (project_artifacts / "coverage").mkdir()
    (project_artifacts / "stray.bin").write_text("x", encoding="utf-8")

    entries = wb.stray_entries(pack)
    assert any("stray.txt" in entry for entry in entries)
    assert any("stray.bin" in entry for entry in entries)
    assert not any("receipts" in entry for entry in entries)
    assert not any("coverage" in entry for entry in entries)

    assert wb.main(["status", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["stray"] == ["stray.txt"]

    assert wb.main(["status"]) == 0
    table = capsys.readouterr().out
    assert "warning:" in table
    assert "stray.txt" in table
    assert "stray.bin" in table
    assert "| clean-wb * |" in table

    # A stray is a warning, never a failure: the clean still succeeds.
    assert wb.main(["clean", "clean-wb"]) == 0
    captured = capsys.readouterr()
    assert "warning:" in captured.err
    assert not wdir.exists()


def test_stray_entries_scope_to_one_project(tmp_path, monkeypatch, capsys):
    pack, _ = _make_pack(tmp_path)
    wb = _workbench_module()
    monkeypatch.setattr(wb, "PACK", pack)

    assert wb.main(["create", "clean-wb"]) == 0
    capsys.readouterr()
    wdir = pack / "tmp" / "wb" / "clean-wb"
    (wdir / "stray.txt").write_text("x", encoding="utf-8")
    project_artifacts = pack / "tmp" / "demo"
    project_artifacts.mkdir(parents=True, exist_ok=True)
    (project_artifacts / "stray.bin").write_text("x", encoding="utf-8")

    demo = wb.stray_entries(pack, project="demo")
    assert any("stray.txt" in entry for entry in demo)
    assert any("stray.bin" in entry for entry in demo)
    assert wb.stray_entries(pack, project="other") == []


def test_env_shell_exports_every_bucket_and_cache(tmp_path, monkeypatch, capsys):
    pack, _ = _make_pack(tmp_path)
    wb = _workbench_module()
    monkeypatch.setattr(wb, "PACK", pack)
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)

    assert wb.main(["create", "T01", "--project", "demo"]) == 0
    capsys.readouterr()
    env_sh = (pack / "tmp" / "wb" / "T01" / "env.sh").read_text(encoding="utf-8")

    wdir = pack / "tmp" / "wb" / "T01"
    for bucket, key in (
        ("gates", "SWARM_GATES_DIR"),
        ("reports", "SWARM_REPORTS_DIR"),
        ("logs", "SWARM_LOGS_DIR"),
        ("scratch", "SWARM_SCRATCH_DIR"),
    ):
        assert f"export {key}={wdir / bucket}" in env_sh
    assert f"export SWARM_ARTIFACTS_DIR={wdir / 'gates'}" in env_sh
    assert (
        f"export PYTEST_ADDOPTS='-o cache_dir="
        f"{(pack / 'tmp' / '.cache' / 'pytest' / 'T01')}'"
        in env_sh
    )


def test_resolve_env_map_inherits_an_existing_pytest_addopts(tmp_path, monkeypatch):
    pack, _ = _make_pack(tmp_path)
    wb = _workbench_module()
    monkeypatch.setattr(wb, "PACK", pack)

    meta = {"wb_id": "T01", "project": "demo"}
    env, _ = wb.resolve_env_map(pack, meta, base_env={"PYTEST_ADDOPTS": "-p no:cacheprovider"})

    assert env["PYTEST_ADDOPTS"] == (
        f"-p no:cacheprovider -o cache_dir="
        f"{(pack / 'tmp' / '.cache' / 'pytest' / 'T01').resolve()}"
    )


def test_a_workbench_holding_a_gate_slot_is_skipped_unless_forced(
    tmp_path, monkeypatch, capsys
):
    """A held admission slot is the "in use" marker `clean` must respect."""
    pack, _ = _make_pack(tmp_path)
    wb = _workbench_module()
    monkeypatch.setattr(wb, "PACK", pack)

    assert wb.main(["create", "busy-wb", "--project", "demo"]) == 0
    assert wb.main(["create", "idle-wb", "--project", "demo"]) == 0
    capsys.readouterr()

    slots = wb.slots_tool
    with slots.acquire_slot(
        pack, "fast", max_slots=1, wait_seconds=1, gate="unit", wb_id="busy-wb"
    ):
        assert wb.active_workbenches(pack) == {"busy-wb"}

        assert wb.main(["clean", "--project", "demo"]) == 0
        captured = capsys.readouterr()
        assert "active: busy-wb skipped" in captured.err
        assert "removed: idle-wb" in captured.out
        assert (pack / "tmp" / "wb" / "busy-wb").is_dir()
        assert not (pack / "tmp" / "wb" / "idle-wb").exists()
        # latest follows the survivor, not the deleted newest.
        assert os.readlink(pack / "tmp" / "latest" / "demo") == os.path.join(
            "..", "wb", "busy-wb"
        )

        # Naming the active workbench directly is a clear refusal, not a delete.
        assert wb.main(["clean", "busy-wb"]) == 1
        assert "admission slot" in capsys.readouterr().err
        assert (pack / "tmp" / "wb" / "busy-wb").is_dir()

    # Slot released -> the workbench is inactive and removable again.
    assert wb.active_workbenches(pack) == set()
    assert wb.main(["clean", "busy-wb"]) == 0
    assert not (pack / "tmp" / "wb" / "busy-wb").exists()

    # --force removes an active workbench on request.
    assert wb.main(["create", "forced", "--project", "demo"]) == 0
    capsys.readouterr()
    with slots.acquire_slot(
        pack, "heavy", max_slots=1, wait_seconds=1, gate="coverage", wb_id="forced"
    ):
        assert wb.main(["clean", "forced", "--force"]) == 0
    assert not (pack / "tmp" / "wb" / "forced").exists()


def test_stray_warnings_are_capped_per_scope_so_workbench_roots_stay_visible(
    tmp_path, monkeypatch, capsys
):
    pack, _ = _make_pack(tmp_path)
    wb = _workbench_module()
    monkeypatch.setattr(wb, "PACK", pack)

    assert wb.main(["create", "T01", "--project", "demo"]) == 0
    capsys.readouterr()
    wdir = pack / "tmp" / "wb" / "T01"
    (wdir / "loose.txt").write_text("x", encoding="utf-8")
    project_artifacts = pack / "tmp" / "demo"
    project_artifacts.mkdir(parents=True, exist_ok=True)
    for index in range(30):
        (project_artifacts / f"junk-{index:02d}.log").write_text("x", encoding="utf-8")

    entries = wb.stray_entries(pack)
    assert len(entries) == 31
    lines = wb.stray_warning_lines(entries)

    assert any("loose.txt" in line for line in lines)
    assert sum("more stray entries in this scope" in line for line in lines) == 1
    assert len(lines) == wb.MAX_STRAY_WARNINGS + 2
