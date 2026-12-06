"""Rules 29 and 31 — the gate runner maps names to project commands.

The protocol names gates; the project owns the command. These tests pin the
mapping, the override, and the promise that the underlying exit code is the
gate's exit code.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

PACK = Path(__file__).resolve().parents[2]
_SWARM_ENV = (
    "SWARM_WB",
    "SWARM_ARTIFACTS_DIR",
    "SWARM_GATE_POOL",
    "SWARM_CONFIG",
    "PACK_PROJECT",
    "NODE_OPTIONS",
    "RAYON_NUM_THREADS",
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "UV_CONCURRENT_INSTALLS",
)


def _gate_module():
    spec = importlib.util.spec_from_file_location("gate", PACK / "tools" / "gate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _clear_swarm_env(monkeypatch) -> None:
    for key in _SWARM_ENV:
        monkeypatch.delenv(key, raising=False)


def _entry(**extra) -> dict:
    entry = {
        "project_root": "proj",
        "source_roots": ["app"],
        "unit_paths": "tests/unit",
        "lint_paths": ".",
        "artifacts_root": "tmp",
        "acceptance_command": "python3 tests/acceptance/run_acceptance.py",
    }
    entry.update(extra)
    return entry


def _make_pack(
    tmp_path: Path,
    entry_extra: dict | None = None,
    **top_level,
) -> tuple[Path, Path]:
    """Build a throwaway pack whose ``demo`` project points at ``tmp_path/proj``."""
    pack = tmp_path / "pack"
    (pack / "config").mkdir(parents=True)
    project = tmp_path / "proj"
    project.mkdir(exist_ok=True)
    entry = {
        "project_root": str(project),
        "source_roots": ["app"],
        "artifacts_root": "tmp",
    }
    entry.update(entry_extra or {})
    data = {
        "default_project": "demo",
        "projects": {"demo": entry},
        **top_level,
    }
    (pack / "config" / "pack.json").write_text(
        json.dumps(data), encoding="utf-8"
    )
    return pack, project


def _write_meta(pack: Path, wb_id: str, payload) -> Path:
    meta = pack / "tmp" / "wb" / wb_id / "meta.json"
    meta.parent.mkdir(parents=True)
    text = payload if isinstance(payload, str) else json.dumps(payload)
    meta.write_text(text, encoding="utf-8")
    return meta


def _use_pack(monkeypatch, gate, pack: Path) -> None:
    monkeypatch.setattr(gate, "PACK", pack)
    _clear_swarm_env(monkeypatch)
    monkeypatch.setenv("PACK_PROJECT", "demo")


def test_defaults_cover_the_python_reference(tmp_path, monkeypatch):
    _clear_swarm_env(monkeypatch)
    gate = _gate_module()

    gates = gate.resolve(tmp_path / "proj", _entry())

    assert set(gates) == {
        "lint",
        "format_check",
        "unit",
        "acceptance",
        "dry",
        "crap",
        "coverage",
        "lcov",
    }
    assert gates["lint"][0] == ["ruff", "check", "."]
    assert gates["format_check"][0] == ["ruff", "format", "--check", "."]
    unit = gates["unit"][0]
    assert unit[1:4] == ["-m", "pytest", "-q"]
    assert unit[-1] == "tests/unit"
    assert gates["acceptance"][0] == [
        sys.executable,
        "tests/acceptance/run_acceptance.py",
    ]
    for name, module in (
        ("dry", "dryer"),
        ("crap", "crapper"),
        ("coverage", "coverage"),
        ("lcov", "coverage"),
    ):
        assert gates[name][0][0] == sys.executable
        assert gates[name][0][1:3] == ["-m", module]
    assert all(origin == gate.DEFAULTS_NOTE for _, origin in gates.values())


def test_config_overrides_a_default(tmp_path):
    gate = _gate_module()
    entry = _entry(gates={"unit": ["echo", "custom"]})

    gates = gate.resolve(tmp_path / "proj", entry)

    assert gates["unit"] == (["echo", "custom"], "config/pack.gates")


def test_project_token_expands(tmp_path):
    gate = _gate_module()

    command = gate._expand(
        ["run", "<PROJECT>/x", "<PACK>/y", "<ARTIFACTS>/z"],
        tmp_path / "proj",
        artifacts=tmp_path / "art",
        pack=tmp_path / "pack",
    )

    assert command == [
        "run",
        f"{tmp_path}/proj/x",
        f"{tmp_path}/pack/y",
        f"{tmp_path}/art/z",
    ]


def test_typescript_default_gates_use_npm_and_npx(tmp_path, monkeypatch):
    _clear_swarm_env(monkeypatch)
    gate = _gate_module()
    project = tmp_path / "proj"
    project.mkdir()

    defaults = gate._typescript_default_gates(
        project, _entry(language="typescript")
    )

    assert defaults == {
        "typecheck": ["npx", "--no-install", "tsc", "--noEmit"],
        "lint": ["npm", "run", "lint"],
        "format_check": ["npm", "run", "format:check"],
        "unit": ["npm", "test"],
        "build": ["npm", "run", "build"],
    }


def test_typescript_detected_from_language_or_package_json(tmp_path, monkeypatch):
    _clear_swarm_env(monkeypatch)
    gate = _gate_module()

    explicit = gate.resolve(
        tmp_path / "explicit", _entry(language="TypeScript")
    )
    assert explicit["typecheck"][0] == ["npx", "--no-install", "tsc", "--noEmit"]
    assert explicit["unit"][0] == ["npm", "test"]

    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "package.json").write_text("{}", encoding="utf-8")
    detected = gate.resolve(pkg, _entry())
    assert detected["lint"][0] == ["npm", "run", "lint"]
    assert detected["build"][0] == ["npm", "run", "build"]

    # A Python project marker wins over a stray package.json.
    (pkg / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    python = gate.resolve(pkg, _entry())
    assert python["unit"][0][1:3] == ["-m", "pytest"]


def test_typescript_toolchain_overrides_npm_and_tsc(tmp_path, monkeypatch):
    _clear_swarm_env(monkeypatch)
    gate = _gate_module()
    config = {
        "toolchains": {
            "node": {
                "npm": "<PACK>/bin/npm",
                "tsc": "<PROJECT>/node_modules/.bin/tsc",
            }
        }
    }

    # Declared language and package.json auto-detection must both honor it.
    explicit = tmp_path / "explicit"
    explicit.mkdir()
    detected = tmp_path / "detected"
    detected.mkdir()
    (detected / "package.json").write_text("{}", encoding="utf-8")

    for project in (explicit, detected):
        gates = gate.resolve(
            project,
            _entry(language="typescript", toolchain="node")
            if project is explicit
            else _entry(toolchain="node"),
            config=config,
        )

        assert gates["typecheck"][0] == [
            str(project / "node_modules/.bin/tsc"),
            "--noEmit",
        ]
        assert gates["lint"][0] == [f"{PACK}/bin/npm", "run", "lint"]
        assert gates["format_check"][0] == [f"{PACK}/bin/npm", "run", "format:check"]
        assert gates["unit"][0] == [f"{PACK}/bin/npm", "test"]
        assert gates["build"][0] == [f"{PACK}/bin/npm", "run", "build"]


def _config(tmp_path: Path, gate_command: list[str]) -> Path:
    (tmp_path / "proj").mkdir(parents=True, exist_ok=True)
    config = tmp_path / "config" / "pack.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        json.dumps(
            {
                "selector_env": "PACK_PROJECT",
                "default_project": "demo",
                "projects": {
                    "demo": {
                        "project_root": str(tmp_path / "proj"),
                        "source_roots": ["app"],
                        "unit_paths": "tests/unit",
                        "artifacts_root": "tmp",
                        "gates": {"boom": gate_command},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return config


def test_the_gate_exit_code_is_returned_unchanged(run_tool, tmp_path):
    config = _config(tmp_path, ["python3", "-c", "import sys; sys.exit(7)"])

    result = run_tool("tools/gate.py", "boom", env={"SWARM_CONFIG": str(config)})

    assert result.returncode == 7
    assert "gate boom: FAIL (exit=7)" in result.stderr


def test_an_unknown_gate_is_a_user_error(run_tool, tmp_path):
    config = _config(tmp_path, ["true"])

    result = run_tool("tools/gate.py", "nope", env={"SWARM_CONFIG": str(config)})

    assert result.returncode == 1
    assert "unknown gate" in result.stderr


def test_dry_run_prints_the_command_and_runs_nothing(run_tool, tmp_path):
    marker = tmp_path / "ran-marker"
    config = _config(
        tmp_path,
        [sys.executable, "-c", f"open({str(marker)!r}, 'w').write('ran')"],
    )

    result = run_tool(
        "tools/gate.py", "boom", "--dry-run", env={"SWARM_CONFIG": str(config)}
    )

    assert result.returncode == 0
    assert "command:" in result.stderr
    assert str(marker) in result.stderr
    assert not marker.exists()


def test_a_disabled_capability_refuses_instead_of_passing(run_tool, tmp_path):
    (tmp_path / "proj").mkdir(parents=True, exist_ok=True)
    config = tmp_path / "config" / "pack.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        json.dumps(
            {
                "default_project": "demo",
                "projects": {
                    "demo": {
                        "project_root": str(tmp_path / "proj"),
                        "source_roots": ["app"],
                        "artifacts_root": "tmp",
                        "capabilities": {"duplication": False},
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    result = run_tool("tools/gate.py", "dry", env={"SWARM_CONFIG": str(config)})

    assert result.returncode == 1
    assert "disabled" in result.stderr


def test_resolve_honors_thresholds_multi_sources_and_baseline(tmp_path, monkeypatch):
    _clear_swarm_env(monkeypatch)
    gate = _gate_module()
    project = tmp_path / "proj"
    (project / "baseline.json").parent.mkdir(parents=True, exist_ok=True)
    (project / "baseline.json").write_text("{}", encoding="utf-8")
    entry = _entry(
        source_roots=["app", "lib"],
        baseline_file="baseline.json",
        dry_args=["--changed"],
        crap_args=["--no-coverage"],
        toolchain="custom",
    )
    config = {
        "thresholds": {"crap": 15, "dry": 0.9, "min_lines": 6, "min_nodes": 30},
        "toolchains": {"custom": {"python": "/custom/python", "ruff": "/custom/ruff"}},
    }

    gates = gate.resolve(project, entry, config=config)

    def value_after(command: list[str], flag: str) -> str:
        return command[command.index(flag) + 1]

    assert gates["lint"][0] == ["/custom/ruff", "check", "."]
    assert gates["format_check"][0] == ["/custom/ruff", "format", "--check", "."]
    assert gates["unit"][0] == [
        "/custom/python",
        "-m",
        "pytest",
        "-q",
        "tests/unit",
    ]

    dry_cmd = gates["dry"][0]
    assert dry_cmd[0] == "/custom/python"
    assert dry_cmd[1:3] == ["-m", "dryer"]
    assert dry_cmd.count("--source-root") == 2
    source_roots = [
        dry_cmd[index + 1]
        for index, part in enumerate(dry_cmd)
        if part == "--source-root"
    ]
    assert source_roots == [
        str((project / "app").resolve()),
        str((project / "lib").resolve()),
    ]
    assert value_after(dry_cmd, "--threshold") == "0.9"
    assert value_after(dry_cmd, "--min-lines") == "6"
    assert value_after(dry_cmd, "--min-nodes") == "30"
    assert value_after(dry_cmd, "--baseline") == str(
        (project / "baseline.json").resolve()
    )
    assert dry_cmd[-1] == "--changed"

    crap_cmd = gates["crap"][0]
    assert value_after(crap_cmd, "--threshold") == "15"
    assert "--no-coverage" in crap_cmd
    assert value_after(crap_cmd, "--baseline") == str(
        (project / "baseline.json").resolve()
    )

    cov_cmd = gates["coverage"][0]
    assert cov_cmd[:5] == [
        "/custom/python",
        "-m",
        "coverage",
        "run",
        "--branch",
    ]
    assert cov_cmd[5] == f"--source={(project / 'app').resolve()}"
    assert value_after(cov_cmd, "--data-file") == str(
        (project / "tmp" / ".coverage").resolve()
    )
    assert cov_cmd[-4:] == ["-m", "pytest", "-q", "tests/unit"]


def test_multi_gate_passthrough_and_receipt_with_swarm_wb(run_tool, tmp_path):
    (tmp_path / "proj").mkdir(parents=True, exist_ok=True)
    config = tmp_path / "config" / "pack.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(
        json.dumps(
            {
                "default_project": "demo",
                "projects": {
                    "demo": {
                        "project_root": str(tmp_path / "proj"),
                        "source_roots": ["app"],
                        "artifacts_root": "<PACK>/tmp/demo",
                        "gates": {
                            "ok1": [sys.executable, "-c", "print('one')"],
                            "echo": [
                                sys.executable,
                                "-c",
                                "import sys; print(' '.join(sys.argv[1:]))",
                            ],
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    wb_root = PACK / "tmp" / "wb" / "wb-test"
    try:
        multi = run_tool(
            "tools/gate.py",
            "ok1",
            "ok1",
            env={"SWARM_CONFIG": str(config), "SWARM_WB": "wb-test"},
        )
        assert multi.returncode == 0
        assert multi.stdout.count("one") == 2
        receipt = wb_root / "artifacts" / "receipts" / "ok1.json"
        assert receipt.is_file()
        payload = json.loads(receipt.read_text(encoding="utf-8"))
        assert payload["gate"] == "ok1"
        assert payload["project"] == "demo"
        assert payload["exit_code"] == 0
        assert payload["cwd"] == str((tmp_path / "proj").resolve())
        assert payload["command"][-1] == "print('one')"
        assert "duration_seconds" in payload and "timestamp" in payload
    finally:
        shutil.rmtree(wb_root, ignore_errors=True)

    pass_res = run_tool(
        "tools/gate.py",
        "echo",
        "--",
        "alpha",
        "beta",
        env={"SWARM_CONFIG": str(config)},
    )
    assert pass_res.returncode == 0
    assert "alpha beta" in pass_res.stdout


def test_gate_main_in_process_env_receipts_and_error_guards(
    tmp_path, monkeypatch, capsys
):
    gate = _gate_module()
    pack = tmp_path / "pack"
    proj = tmp_path / "proj"
    proj.mkdir(parents=True)
    (pack / "config").mkdir(parents=True)
    (pack / "config" / "pack.json").write_text(
        json.dumps(
            {
                "default_project": "demo",
                "toolchains": {
                    "tc": {
                        "python": sys.executable,
                        "extra_path": str(tmp_path / "bin"),
                        "cxx": "<PROJECT>/bin/g++",
                        "cmake": "/usr/bin/cmake",
                        "uv_cache": "<PACK>/tmp/uv-custom",
                    }
                },
                "projects": {
                    "demo": {
                        "project_root": str(proj),
                        "source_roots": ["app"],
                        "artifacts_root": "<PACK>/tmp/demo",
                        "toolchain": "tc",
                        "capabilities": {"duplication": False},
                        "gate_env": {"CUSTOM_VAR": "<ARTIFACTS>/x"},
                        "gates": {
                            "ok": [sys.executable, "-c", "print('ok')"],
                            "fail": [sys.executable, "-c", "import sys; sys.exit(3)"],
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(gate, "PACK", pack)
    _clear_swarm_env(monkeypatch)
    monkeypatch.setenv("PACK_PROJECT", "demo")

    # --project flag, --receipt-file, and toolchain env expansion
    receipt_file = tmp_path / "custom" / "ok.json"
    assert (
        gate.main(["--project", "demo", "--receipt-file", str(receipt_file), "ok"]) == 0
    )
    assert receipt_file.is_file()
    assert json.loads(receipt_file.read_text(encoding="utf-8"))["exit_code"] == 0
    assert "gate=ok" in capsys.readouterr().err

    # -- passthrough with multiple gates is rejected
    assert gate.main(["ok", "fail", "--", "-v"]) == 1
    assert "single gate" in capsys.readouterr().err

    # -- passthrough with single gate works in-process
    assert gate.main(["ok", "--"]) == 0

    # disabled capability & unknown gate
    assert gate.main(["dry"]) == 1
    assert "disabled" in capsys.readouterr().err
    assert gate.main(["missing_gate"]) == 1
    assert "unknown gate" in capsys.readouterr().err

    # failing gate returns exact exit code
    assert gate.main(["fail"]) == 3

    # _inject_wb_pytest_cache when SWARM_WB is active
    monkeypatch.setenv("SWARM_WB", "wb-1")
    injected = gate._inject_wb_pytest_cache(
        ["python3", "-m", "pytest", "-q"], tmp_path / "art"
    )
    assert injected == [
        "python3",
        "-m",
        "pytest",
        "-o",
        f"cache_dir={tmp_path / 'art' / '.pytest_cache'}",
        "-q",
    ]
    already = ["python3", "-m", "pytest", "-o", "cache_dir=/x", "-q"]
    assert gate._inject_wb_pytest_cache(already, tmp_path / "art") == already
    assert gate._inject_wb_pytest_cache(
        ["python3", "-m", "unittest"], tmp_path / "art"
    ) == [
        "python3",
        "-m",
        "unittest",
    ]
    monkeypatch.delenv("SWARM_WB")

    # missing gates_cwd and missing project_root
    cfg = json.loads((pack / "config" / "pack.json").read_text(encoding="utf-8"))
    cfg["projects"]["demo"]["gates_cwd"] = "missing_subdir"
    (pack / "config" / "pack.json").write_text(json.dumps(cfg), encoding="utf-8")
    assert gate.main(["ok"]) == 1
    assert "working directory not found" in capsys.readouterr().err

    cfg["projects"]["demo"]["project_root"] = str(tmp_path / "gone")
    (pack / "config" / "pack.json").write_text(json.dumps(cfg), encoding="utf-8")
    assert gate.main(["ok"]) == 1
    assert "project tree not found" in capsys.readouterr().err

    # Unknown project triggers ConfigError
    assert gate.main(["--project", "nope", "ok"]) == 1
    assert "unknown project 'nope'" in capsys.readouterr().err

    # _environment isolates RUFF_CACHE_DIR and PYTHONDONTWRITEBYTECODE into artifacts
    monkeypatch.delenv("RUFF_CACHE_DIR", raising=False)
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    env = gate._environment(
        "demo",
        {"project_root": str(proj)},
        proj,
        artifacts=tmp_path / "wb-art",
    )
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"
    assert env["RUFF_CACHE_DIR"] == str((tmp_path / "wb-art" / ".ruff_cache").resolve())


def test_worktree_mode_routes_execution_to_worktree_path(
    tmp_path, monkeypatch, capsys
):
    gate = _gate_module()
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    pack, _ = _make_pack(
        tmp_path,
        {
            "isolation_mode": "worktree",
            "gates": {
                "where": [
                    sys.executable,
                    "-c",
                    "import os; print('CWD=' + os.getcwd())",
                ]
            },
        },
    )
    _write_meta(
        pack,
        "wb-worktree",
        {"isolation_mode": "worktree", "worktree_path": str(worktree)},
    )
    _use_pack(monkeypatch, gate, pack)
    monkeypatch.setenv("SWARM_WB", "wb-worktree")

    assert gate.main(["where"]) == 0

    captured = capsys.readouterr()
    assert f"CWD={worktree.resolve()}" in captured.out
    assert f"cwd={worktree.resolve()}" in captured.err
    receipt = (
        pack
        / "tmp"
        / "wb"
        / "wb-worktree"
        / "artifacts"
        / "receipts"
        / "where.json"
    )
    payload = json.loads(receipt.read_text(encoding="utf-8"))
    assert payload["cwd"] == str(worktree.resolve())
    assert payload["exit_code"] == 0


def test_worktree_mode_without_workbench_meta_fails_loud(
    tmp_path, monkeypatch, capsys
):
    gate = _gate_module()
    pack, _ = _make_pack(
        tmp_path,
        {
            "isolation_mode": "worktree",
            "gates": {"ok": [sys.executable, "-c", "print('RAN')"]},
        },
    )
    _use_pack(monkeypatch, gate, pack)
    monkeypatch.setenv("SWARM_WB", "missing-wb")

    assert gate.main(["ok"]) == 1

    captured = capsys.readouterr()
    assert "workbench meta missing" in captured.err
    assert "SWARM_WB='missing-wb'" in captured.err
    assert "RAN" not in captured.out


def test_worktree_mode_with_missing_worktree_path_fails_loud(
    tmp_path, monkeypatch, capsys
):
    gate = _gate_module()
    pack, _ = _make_pack(
        tmp_path,
        {
            "isolation_mode": "worktree",
            "gates": {"ok": [sys.executable, "-c", "print('RAN')"]},
        },
    )
    _write_meta(
        pack,
        "wb-broken",
        {"isolation_mode": "worktree", "worktree_path": str(tmp_path / "gone")},
    )
    _use_pack(monkeypatch, gate, pack)
    monkeypatch.setenv("SWARM_WB", "wb-broken")

    assert gate.main(["ok"]) == 1

    captured = capsys.readouterr()
    assert "worktree_path is missing" in captured.err
    assert str(tmp_path / "gone") in captured.err
    assert "RAN" not in captured.out


def test_shared_isolation_allows_swarm_wb_without_meta(
    tmp_path, monkeypatch, capsys
):
    gate = _gate_module()
    pack, project = _make_pack(
        tmp_path,
        {
            "isolation_mode": "shared",
            "gates": {
                "where": [sys.executable, "-c", "import os; print('CWD=' + os.getcwd())"]
            },
        },
    )
    _use_pack(monkeypatch, gate, pack)
    monkeypatch.setenv("SWARM_WB", "shared-wb")

    assert gate.main(["where"]) == 0

    captured = capsys.readouterr()
    assert f"CWD={project.resolve()}" in captured.out
    assert "workbench meta missing" not in captured.err


def test_malformed_workbench_meta_fails_loud(tmp_path, monkeypatch, capsys):
    gate = _gate_module()
    pack, _ = _make_pack(
        tmp_path,
        {
            "isolation_mode": "worktree",
            "gates": {"ok": [sys.executable, "-c", "print('RAN')"]},
        },
    )
    _write_meta(pack, "wb-corrupt", "{this is not json")
    _use_pack(monkeypatch, gate, pack)
    monkeypatch.setenv("SWARM_WB", "wb-corrupt")

    assert gate.main(["ok"]) == 1

    captured = capsys.readouterr()
    assert "cannot read workbench meta" in captured.err
    assert "RAN" not in captured.out


def test_gate_injects_resource_env_without_clobbering_project_gate_env(
    tmp_path, monkeypatch
):
    script = (
        "import os;"
        "print('RAYON=' + os.environ.get('RAYON_NUM_THREADS', ''));"
        "print('OMP=' + os.environ.get('OMP_NUM_THREADS', ''));"
        "print('NODE=' + os.environ.get('NODE_OPTIONS', ''))"
    )
    pack, _ = _make_pack(
        tmp_path,
        {
            "gate_env": {
                "RAYON_NUM_THREADS": "project-rayon",
                "NODE_OPTIONS": "--enable-source-maps",
            },
            "gates": {"envshow": [sys.executable, "-c", script]},
        },
        concurrency={"threads_per_gate": 3, "node_max_old_space_mb": 768},
    )
    _clear_swarm_env(monkeypatch)
    environment = dict(os.environ)
    for key in _SWARM_ENV:
        environment.pop(key, None)
    environment["SWARM_CONFIG"] = str(pack / "config" / "pack.json")

    first = subprocess.run(
        [sys.executable, str(PACK / "tools" / "gate.py"), "envshow"],
        cwd=PACK,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert first.returncode == 0, first.stderr
    assert "RAYON=project-rayon" in first.stdout
    assert "OMP=3" in first.stdout
    assert "NODE=--enable-source-maps" in first.stdout
    assert "max-old-space-size" not in first.stdout

    # With no project NODE_OPTIONS, the pool injects its Node heap cap.
    config_path = pack / "config" / "pack.json"
    data = json.loads(config_path.read_text(encoding="utf-8"))
    del data["projects"]["demo"]["gate_env"]
    config_path.write_text(json.dumps(data), encoding="utf-8")

    second = subprocess.run(
        [sys.executable, str(PACK / "tools" / "gate.py"), "envshow"],
        cwd=PACK,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert second.returncode == 0, second.stderr
    assert "RAYON=3" in second.stdout
    assert "OMP=3" in second.stdout
    assert "NODE=--max-old-space-size=768" in second.stdout


def test_concurrent_gate_runs_serialize_under_single_heavy_slot(
    tmp_path, monkeypatch
):
    gate_log = tmp_path / "gate-events.log"
    script = (
        "import os, time\n"
        "with open(os.environ['GATE_LOG'], 'a') as fh:\n"
        "    fh.write('START %.6f\\n' % time.time())\n"
        "time.sleep(2.0)\n"
        "with open(os.environ['GATE_LOG'], 'a') as fh:\n"
        "    fh.write('END %.6f\\n' % time.time())\n"
    )
    pack, _ = _make_pack(
        tmp_path,
        {
            "gate_env": {"GATE_LOG": str(gate_log)},
            "gates": {"unit": [sys.executable, "-c", script]},
        },
        concurrency={
            "max_concurrent_heavy_gates": 1,
            "max_concurrent_light_gates": 1,
        },
    )
    _clear_swarm_env(monkeypatch)

    environment = dict(os.environ)
    for key in ("SWARM_WB", "SWARM_ARTIFACTS_DIR", "SWARM_GATE_POOL", "PACK_PROJECT"):
        environment.pop(key, None)
    environment["SWARM_CONFIG"] = str(pack / "config" / "pack.json")
    command = [sys.executable, str(PACK / "tools" / "gate.py"), "unit"]

    first = subprocess.Popen(
        command,
        cwd=PACK,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    second = None
    try:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if gate_log.exists() and "START" in gate_log.read_text(encoding="utf-8"):
                break
            time.sleep(0.02)
        else:
            raise AssertionError("first gate never started")

        second = subprocess.Popen(
            command,
            cwd=PACK,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        _, second_err = second.communicate(timeout=30)
        _, first_err = first.communicate(timeout=30)
    finally:
        for proc in (first, second):
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.communicate()

    assert first.returncode == 0, first_err
    assert second.returncode == 0, second_err
    assert "waiting for heavy execution slot" in second_err

    starts: list[float] = []
    ends: list[float] = []
    for line in gate_log.read_text(encoding="utf-8").splitlines():
        tag, value = line.split()
        (starts if tag == "START" else ends).append(float(value))
    assert len(starts) == len(ends) == 2

    intervals = sorted(zip(starts, ends))
    assert intervals[1][0] >= intervals[0][1], intervals

    active = max_active = 0
    for _, delta in sorted(
        [(start, 1) for start in starts] + [(end, -1) for end in ends],
        key=lambda point: (point[0], point[1]),
    ):
        active += delta
        max_active = max(max_active, active)
    assert max_active == 1


def test_config_error_and_invalid_project_fail_loud(run_tool, tmp_path):
    malformed = tmp_path / "malformed.json"
    malformed.write_text("{not json", encoding="utf-8")

    bad_config = run_tool(
        "tools/gate.py", "--list", env={"SWARM_CONFIG": str(malformed)}
    )
    assert bad_config.returncode == 1
    assert "gate:" in bad_config.stderr
    assert "cannot read" in bad_config.stderr

    config = _config(tmp_path, ["true"])
    unknown_project = run_tool(
        "tools/gate.py",
        "--project",
        "ghost",
        "--list",
        env={"SWARM_CONFIG": str(config)},
    )
    assert unknown_project.returncode == 1
    assert "unknown project 'ghost'" in unknown_project.stderr
