"""Rules 29 and 31 — the gate runner maps names to project commands.

The protocol names gates; the project owns the command. These tests pin the
mapping, the override, and the promise that the underlying exit code is the
gate's exit code.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

PACK = Path(__file__).resolve().parents[2]


def _gate_module():
    spec = importlib.util.spec_from_file_location("gate", PACK / "tools" / "gate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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


def inserted_cache_dir(command) -> str:
    """The `cache_dir` a gate command spells, or ``''`` when it spells none."""
    for index, part in enumerate(command):
        if part == "-o" and index + 1 < len(command):
            following = str(command[index + 1])
            if following.startswith("cache_dir="):
                return following.split("=", 1)[1]
        if str(part).startswith("--override-ini=cache_dir="):
            return str(part).split("=", 1)[1]
    return ""


def test_defaults_cover_the_python_reference(tmp_path, monkeypatch):
    monkeypatch.delenv("SWARM_WB", raising=False)
    monkeypatch.delenv("PACK_PROJECT", raising=False)
    gate = _gate_module()

    gates = gate.resolve(tmp_path / "proj", _entry())

    assert set(gates) >= {
        "lint",
        "format_check",
        "unit",
        "acceptance",
        "dry",
        "crap",
        "coverage",
        "lcov",
    }
    assert gates["unit"][0][-1] == "tests/unit"
    # A default pytest gate keeps its cache in the pack, not the project tree.
    expected = (PACK / "tmp" / ".cache" / "pytest" / "main").resolve()
    assert inserted_cache_dir(gates["unit"][0]) == str(expected)
    assert inserted_cache_dir(gates["coverage"][0]) == str(expected)


def test_config_overrides_a_default(tmp_path):
    gate = _gate_module()
    entry = _entry(gates={"unit": ["echo", "custom"]})

    gates = gate.resolve(tmp_path / "proj", entry)

    assert gates["unit"][0] == ["echo", "custom"]
    assert "config" in gates["unit"][1]


def test_project_token_expands(tmp_path):
    gate = _gate_module()

    command = gate._expand(["run", "<PROJECT>/x"], tmp_path / "proj")

    assert command == ["run", f"{tmp_path}/proj/x"]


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


def test_an_unknown_gate_is_a_user_error(run_tool, tmp_path):
    config = _config(tmp_path, ["true"])

    result = run_tool("tools/gate.py", "nope", env={"SWARM_CONFIG": str(config)})

    assert result.returncode == 1
    assert "unknown gate" in result.stderr


def test_dry_run_prints_the_command_and_runs_nothing(run_tool, tmp_path):
    config = _config(tmp_path, ["false"])

    result = run_tool(
        "tools/gate.py", "boom", "--dry-run", env={"SWARM_CONFIG": str(config)}
    )

    assert result.returncode == 0
    assert "command:" in result.stderr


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


def test_resolve_honors_thresholds_multi_sources_and_baseline(tmp_path):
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

    assert gates["lint"][0][0] == "/custom/ruff"
    dry_cmd = gates["dry"][0]
    assert dry_cmd[0] == "/custom/python"
    assert dry_cmd.count("--source-root") == 2
    assert "--threshold" in dry_cmd and "0.9" in dry_cmd
    assert "--min-lines" in dry_cmd and "6" in dry_cmd
    assert "--min-nodes" in dry_cmd and "30" in dry_cmd
    assert "--baseline" in dry_cmd
    assert "--changed" in dry_cmd
    cov_cmd = gates["coverage"][0]
    assert "--branch" in cov_cmd
    assert any(arg.startswith("--source=") for arg in cov_cmd)


def test_multi_gate_passthrough_and_receipt_with_swarm_wb(run_tool, tmp_path):
    import shutil
    import sys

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
        receipt = wb_root / "gates" / "receipts" / "ok1.json"
        assert receipt.is_file()
        payload = json.loads(receipt.read_text(encoding="utf-8"))
        assert payload["gate"] == "ok1"
        assert payload["exit_code"] == 0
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
    import sys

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
    monkeypatch.setenv("PACK_PROJECT", "demo")
    monkeypatch.delenv("UV_CACHE_DIR", raising=False)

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

    # the pack-local pytest cache is injected for every pytest command
    monkeypatch.setenv("SWARM_WB", "wb-1")
    injected = gate._inject_pack_pytest_cache(["python3", "-m", "pytest", "-q"])
    cache_bucket = (pack / "tmp" / ".cache" / "pytest" / "wb-1").resolve()
    assert inserted_cache_dir(injected) == str(cache_bucket)
    assert gate._inject_pack_pytest_cache(["python3", "-m", "unittest"]) == [
        "python3",
        "-m",
        "unittest",
    ]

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
    assert "gate:" in capsys.readouterr().err

    # _environment keeps every fallback cache under <PACK>/tmp/.cache
    monkeypatch.delenv("RUFF_CACHE_DIR", raising=False)
    monkeypatch.delenv("UV_CACHE_DIR", raising=False)
    monkeypatch.delenv("CCACHE_DIR", raising=False)
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    env = gate._environment(
        "demo",
        {"project_root": str(proj)},
        proj,
        artifacts=tmp_path / "wb-art",
    )
    cache_root = (pack / "tmp" / ".cache").resolve()
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"
    assert env["RUFF_CACHE_DIR"] == str(cache_root / "ruff")
    assert env["UV_CACHE_DIR"] == str(cache_root / "uv")
    assert env["CCACHE_DIR"] == str(cache_root / "ccache")
