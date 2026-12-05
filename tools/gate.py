#!/usr/bin/env python3
"""Run one or more named gates from the project config.

The protocol names **gates** — `lint`, `format_check`, `unit`, `acceptance`,
`coverage`, `lcov`, `dry`, `crap` — and the project maps a gate to the command
that implements it. That is what keeps the harness language-neutral: a project
that does not use Python changes its config, not the role prompts.

    python3 tools/gate.py unit
    python3 tools/gate.py lint format_check unit
    python3 tools/gate.py unit -- -k test_mqtt
    python3 tools/gate.py dry --dry-run
    python3 tools/gate.py --list

The gate's exit code is returned unchanged, so a caller can trust it exactly as
it would trust the underlying tool.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]
if str(PACK / "tools" / "shared") not in sys.path:
    sys.path.insert(0, str(PACK / "tools" / "shared"))

import packconfig

PACK_TOKEN = "<PACK>"
PROJECT_TOKEN = "<PROJECT>"
ARTIFACTS_TOKEN = "<ARTIFACTS>"
DEFAULTS_NOTE = "built from the project config"
DEFAULT_THRESHOLDS = {"crap": 10, "dry": 0.82, "min_lines": 4, "min_nodes": 20}

# A gate that depends on an optional capability refuses to run when the project
# disabled it, so a disabled check can never look like a passing one.
CAPABILITY = {"dry": "duplication", "crap": "crap", "acceptance": "gherkin"}


def _wb_active() -> bool:
    return bool(
        os.environ.get("SWARM_WB", "").strip()
        or os.environ.get("SWARM_ARTIFACTS_DIR", "").strip()
    )


def _expand_str(text: str, project: Path, artifacts: Path, pack: Path) -> str:
    return (
        text.replace(PACK_TOKEN, str(pack))
        .replace(PROJECT_TOKEN, str(project))
        .replace(ARTIFACTS_TOKEN, str(artifacts))
    )


def _expand(
    command: list[str],
    project: Path,
    *,
    artifacts: Path | None = None,
    pack: Path | None = None,
) -> list[str]:
    resolved_pack = pack or PACK
    resolved_artifacts = artifacts or (project / "tmp").resolve()
    return [
        _expand_str(part, project, resolved_artifacts, resolved_pack)
        for part in command
    ]


def _toolchain(entry: dict, config: dict | None) -> dict:
    tc_name = entry.get("toolchain")
    if not tc_name or not config:
        return {}
    toolchains = config.get("toolchains") or {}
    tc = toolchains.get(tc_name)
    return tc if isinstance(tc, dict) else {}


def _extra_args(raw) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, str):
        return shlex.split(raw)
    return [str(item) for item in raw]


def _default_gates(
    project: Path,
    entry: dict,
    *,
    thresholds: dict | None = None,
    config: dict | None = None,
    artifacts: Path | None = None,
) -> dict[str, list[str]]:
    """The Python reference implementation, derived from the project entry."""
    resolved_artifacts = artifacts or packconfig.artifacts_dir(PACK, entry, project)
    thresh = dict(DEFAULT_THRESHOLDS)
    thresh.update(thresholds or ((config or {}).get("thresholds") or {}))
    tc = _toolchain(entry, config)
    python_exe = (
        _expand_str(str(tc["python"]), project, resolved_artifacts, PACK)
        if tc.get("python")
        else sys.executable
    )
    ruff_exe = (
        _expand_str(str(tc["ruff"]), project, resolved_artifacts, PACK)
        if tc.get("ruff")
        else "ruff"
    )
    lint = entry.get("lint_paths", ".")
    unit = entry.get("unit_paths", "tests/unit")
    pytest_cache_args = (
        ["-o", f"cache_dir={resolved_artifacts / '.pytest_cache'}"]
        if _wb_active()
        else []
    )
    gates = {
        "lint": [ruff_exe, "check", lint],
        "format_check": [ruff_exe, "format", "--check", lint],
        "unit": [python_exe, "-m", "pytest", *pytest_cache_args, "-q", unit],
    }
    sources = entry.get("source_roots") or []
    if sources:
        source_args: list[str] = []
        for src in sources:
            source_args.extend(["--source-root", str((project / src).resolve())])
        first_source = (project / sources[0]).resolve()
        baseline_args: list[str] = []
        baseline_rel = entry.get("baseline_file")
        if baseline_rel:
            baseline_path = (project / str(baseline_rel)).resolve()
            if baseline_path.is_file():
                baseline_args = ["--baseline", str(baseline_path)]
        dry_extra = _extra_args(entry.get("dry_args"))
        crap_extra = _extra_args(entry.get("crap_args"))
        gates["dry"] = [
            python_exe,
            "-m",
            "dryer",
            "--root",
            str(resolved_artifacts),
            *source_args,
            "--threshold",
            str(thresh["dry"]),
            "--min-lines",
            str(int(thresh["min_lines"])),
            "--min-nodes",
            str(int(thresh["min_nodes"])),
            *baseline_args,
            *dry_extra,
        ]
        gates["crap"] = [
            python_exe,
            "-m",
            "crapper",
            "--root",
            str(resolved_artifacts),
            "--use-existing-coverage",
            *source_args,
            "--threshold",
            str(thresh["crap"]),
            *baseline_args,
            *crap_extra,
        ]
        gates["coverage"] = [
            python_exe,
            "-m",
            "coverage",
            "run",
            "--branch",
            f"--source={first_source}",
            "--data-file",
            str(resolved_artifacts / ".coverage"),
            "-m",
            "pytest",
            *pytest_cache_args,
            "-q",
            unit,
        ]
        gates["lcov"] = [
            python_exe,
            "-m",
            "coverage",
            "lcov",
            "--data-file",
            str(resolved_artifacts / ".coverage"),
            "-o",
            str(resolved_artifacts / "target" / "coverage" / "python" / "lcov.info"),
        ]
    acceptance = entry.get("acceptance_command")
    if acceptance:
        acc_cmd = shlex.split(acceptance)
        if acc_cmd and acc_cmd[0] == "python3":
            acc_cmd[0] = python_exe
        gates["acceptance"] = acc_cmd
    return gates


def resolve(
    project: Path,
    entry: dict,
    *,
    thresholds: dict | None = None,
    config: dict | None = None,
    artifacts: Path | None = None,
) -> dict[str, tuple[list[str], str]]:
    """Every gate as (command, where it came from). Config overrides defaults."""
    defaults = _default_gates(
        project, entry, thresholds=thresholds, config=config, artifacts=artifacts
    )
    gates = {name: (cmd, DEFAULTS_NOTE) for name, cmd in defaults.items()}
    for name, value in (entry.get("gates") or {}).items():
        command = shlex.split(value) if isinstance(value, str) else list(value)
        gates[name] = (command, "config/pack.gates")
    return gates


def _inject_wb_pytest_cache(command: list[str], artifacts: Path) -> list[str]:
    if not _wb_active():
        return command
    if any("cache_dir=" in part for part in command):
        return command
    if "pytest" not in command:
        return command
    idx = command.index("pytest")
    cache_arg = f"cache_dir={artifacts / '.pytest_cache'}"
    return [*command[: idx + 1], "-o", cache_arg, *command[idx + 1 :]]


def _home_cache_writable() -> bool:
    uv_cache = Path.home() / ".cache" / "uv"
    probe = uv_cache if uv_cache.exists() else Path.home() / ".cache"
    return probe.exists() and os.access(probe, os.W_OK)


def _environment(
    name: str,
    entry: dict,
    project: Path,
    *,
    config: dict | None = None,
    artifacts: Path | None = None,
) -> dict[str, str]:
    resolved_artifacts = artifacts or packconfig.artifacts_dir(PACK, entry, project)
    environment = dict(os.environ)
    environment["PACK_PROJECT"] = name
    environment["SWARM_ARTIFACTS_DIR"] = str(resolved_artifacts)
    environment.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    environment.setdefault(
        "RUFF_CACHE_DIR", str((resolved_artifacts / ".ruff_cache").resolve())
    )
    extra_py = [
        str(PACK / "tools"),
        str(PACK / "tools" / "shared"),
        str(PACK / "tools" / "refactorer"),
    ]
    existing_py = environment.get("PYTHONPATH", "")
    environment["PYTHONPATH"] = (
        os.pathsep.join([*extra_py, existing_py])
        if existing_py
        else os.pathsep.join(extra_py)
    )
    tc = _toolchain(entry, config)
    extra_path = tc.get("extra_path")
    if extra_path:
        raw_paths = [extra_path] if isinstance(extra_path, str) else list(extra_path)
        expanded_paths = [
            _expand_str(str(p), project, resolved_artifacts, PACK) for p in raw_paths
        ]
        existing_path = environment.get("PATH", "")
        environment["PATH"] = (
            os.pathsep.join([*expanded_paths, existing_path])
            if existing_path
            else os.pathsep.join(expanded_paths)
        )
    if tc.get("cxx"):
        environment["CXX"] = _expand_str(
            str(tc["cxx"]), project, resolved_artifacts, PACK
        )
    if tc.get("cmake"):
        environment["CMAKE"] = _expand_str(
            str(tc["cmake"]), project, resolved_artifacts, PACK
        )
    if tc.get("uv_cache") and "UV_CACHE_DIR" not in environment:
        environment["UV_CACHE_DIR"] = _expand_str(
            str(tc["uv_cache"]), project, resolved_artifacts, PACK
        )
    for key, value in (entry.get("gate_env") or {}).items():
        environment[key] = _expand_str(str(value), project, resolved_artifacts, PACK)
    if not environment.get("UV_CACHE_DIR") and not _home_cache_writable():
        environment["UV_CACHE_DIR"] = str(PACK / "tmp" / "uvcache")
    return environment


def _write_receipt(
    receipt_path: Path,
    *,
    project_name: str,
    gate_name: str,
    command: list[str],
    exit_code: int,
    duration_seconds: float,
) -> None:
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "gate": gate_name,
        "project": project_name,
        "command": command,
        "exit_code": exit_code,
        "duration_seconds": round(duration_seconds, 4),
        "timestamp": datetime.datetime.now(datetime.UTC).isoformat(),
    }
    receipt_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if "--" in raw:
        sep = raw.index("--")
        cli_args, passthrough = raw[:sep], raw[sep + 1 :]
    else:
        cli_args, passthrough = raw, []

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gates", nargs="*", help="gate name(s) to run")
    parser.add_argument(
        "--project", default="", help="project name; default: PACK_PROJECT"
    )
    parser.add_argument("--list", action="store_true", help="print the gate names")
    parser.add_argument(
        "--dry-run", action="store_true", help="print the command, run nothing"
    )
    parser.add_argument(
        "--receipt",
        action="store_true",
        help="write JSON receipt under artifacts/receipts",
    )
    parser.add_argument("--receipt-file", default="", help="explicit JSON receipt path")
    args = parser.parse_args(cli_args)

    try:
        config = packconfig.load(PACK)
        if args.project:
            os.environ["PACK_PROJECT"] = args.project
        name, _ = packconfig.select(config, pack=PACK)
    except packconfig.ConfigError as error:
        print(f"gate: {error}", file=sys.stderr)
        return 1

    entry = config["projects"][name]
    project = (PACK / entry["project_root"]).resolve()
    active_wb = os.environ.get("SWARM_WB", "").strip()
    if active_wb:
        wb_meta_path = PACK / "tmp" / "wb" / active_wb / "meta.json"
        if wb_meta_path.is_file():
            try:
                wb_meta = json.loads(wb_meta_path.read_text(encoding="utf-8"))
                wt_override = str(wb_meta.get("worktree_path") or "").strip()
                if wt_override and Path(wt_override).is_dir():
                    project = Path(wt_override).resolve()
            except (OSError, ValueError):
                pass
    if not project.is_dir():
        print(f"gate: project tree not found: {project}", file=sys.stderr)
        return 1
    artifacts = packconfig.artifacts_dir(PACK, entry, project)
    gates = resolve(project, entry, config=config, artifacts=artifacts)

    if args.list or not args.gates:
        print("\n".join(sorted(gates)))
        return 0
    if len(args.gates) > 1 and passthrough:
        print("gate: '--' passthrough requires a single gate", file=sys.stderr)
        return 1

    for gate_name in args.gates:
        capability = CAPABILITY.get(gate_name)
        if capability and (entry.get("capabilities") or {}).get(capability) is False:
            print(
                f"gate: capability {capability!r} is disabled for project {name}",
                file=sys.stderr,
            )
            return 1
        if gate_name not in gates:
            print(
                f"gate: unknown gate {gate_name!r}; known: {', '.join(sorted(gates))}",
                file=sys.stderr,
            )
            return 1

    workdir = (project / entry.get("gates_cwd", ".")).resolve()
    env = _environment(name, entry, project, config=config, artifacts=artifacts)
    want_receipt = bool(args.receipt or args.receipt_file or _wb_active())

    for gate_name in args.gates:
        command, origin = gates[gate_name]
        command = _expand(command, project, artifacts=artifacts, pack=PACK)
        command = _inject_wb_pytest_cache(command, artifacts)
        if passthrough:
            command = [*command, *passthrough]
        print(
            f"gate={gate_name} project={name} origin={origin} cwd={workdir}\n"
            f"command: {' '.join(command)}",
            file=sys.stderr,
        )
        if args.dry_run:
            continue
        if not workdir.is_dir():
            print(f"gate: gate working directory not found: {workdir}", file=sys.stderr)
            return 1
        artifacts.mkdir(parents=True, exist_ok=True)
        if env.get("UV_CACHE_DIR"):
            Path(env["UV_CACHE_DIR"]).mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        code = subprocess.call(command, cwd=workdir, env=env)
        elapsed = time.monotonic() - started
        if want_receipt:
            receipt_path = (
                Path(args.receipt_file).expanduser().resolve()
                if args.receipt_file
                else artifacts / "receipts" / f"{gate_name}.json"
            )
            _write_receipt(
                receipt_path,
                project_name=name,
                gate_name=gate_name,
                command=command,
                exit_code=code,
                duration_seconds=elapsed,
            )
        if code != 0:
            return code
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
