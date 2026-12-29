#!/usr/bin/env python3
"""SwarmForge Lite unified CLI (`sf`).

python3 tools/sf.py doctor [--project <p>] [--json]
python3 tools/sf.py gate <name>... [-- <extra args>]
python3 tools/sf.py spec check [--project <p>]
python3 tools/sf.py arch <command...>
python3 tools/sf.py wb <command...>
python3 tools/sf.py brief <command...>
python3 tools/sf.py capacity [--project <p>] [--json]
python3 tools/sf.py queue <init|load|add|claim|complete|land|requeue|fail|status|clean> ...
python3 tools/sf.py integrate <init|commit-wb|train|status|clean> ...
python3 tools/sf.py run [--project <p>] [--json]
python3 tools/sf.py native <check|audit|parse|abi|soak|run|arch> ...
python3 tools/sf.py remote <list|probe|exec> ...
python3 tools/sf.py clean [--project <p>] [--all] [--force] [--dry-run]
python3 tools/sf.py install <inspect|apply> ...
python3 tools/sf.py vault <init|status|audit|sync> ...
python3 tools/sf.py selftest [--gates] [--coverage]
"""

from __future__ import annotations

import argparse
import difflib
import os
import shutil
import subprocess
import sys
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]
if str(PACK / "tools" / "shared") not in sys.path:
    sys.path.insert(0, str(PACK / "tools" / "shared"))
if str(PACK / "tools") not in sys.path:
    sys.path.insert(0, str(PACK / "tools"))

import packconfig
import workbench as workbench_tool

DELEGATED: dict[str, tuple[Path, str]] = {
    "doctor": (
        PACK / "tools" / "doctor.py",
        "Check install health and project readiness",
    ),
    "gate": (PACK / "tools" / "gate.py", "Run one or more named quality gates"),
    "arch": (
        PACK / "tools" / "design" / "arch.py",
        "Query, validate, and render architecture views",
    ),
    "preflight": (
        PACK / "tools" / "preflight.py",
        "Check drift, base health, and storage before a wave",
    ),
    "init-docs": (
        PACK / "tools" / "init_docs.py",
        "Write tracked AGENTS.md and PROJECT.md into a project",
    ),
    "export-contract": (
        PACK / "tools" / "export_contract.py",
        "Write the neutral repo-native quality contract into a project",
    ),
    "wb": (PACK / "tools" / "workbench.py", "Manage isolated agent workbenches"),
    "brief": (PACK / "tools" / "brief.py", "Generate compact agent briefs"),
    "capacity": (
        PACK / "tools" / "capacity.py",
        "Compute adaptive agent pool capacity from live RAM, disk, and CPU",
    ),
    "queue": (
        PACK / "tools" / "task_queue.py",
        "Manage POSIX atomic work-stealing DAG task queues",
    ),
    "integrate": (
        PACK / "tools" / "integrate.py",
        "Run MVCC/OCC speculative batched merge train onto swarm/<goal-id>",
    ),
    "run": (
        PACK / "tools" / "supervisor.py",
        "Run deterministic supervisor loop over a goal DAG",
    ),
    "swarm": (
        PACK / "tools" / "swarm_cli.py",
        "Coordinate multi-agent dsh workers on a shared task board with live Web UI",
    ),
    "native": (
        PACK / "tools" / "native",
        "Run optional C++/CUDA/GStreamer native checks, soak, and parsers",
    ),
    "remote": (
        PACK / "tools" / "remote.py",
        "Probe or run optional commands on a configured remote GPU target",
    ),
    "install": (
        PACK / "tools" / "install.py",
        "Inspect a project and write local harness wiring",
    ),
    "vault": (
        PACK / "tools" / "vault.py",
        "Manage self-contained sidecar vaults and zero-leak repo audits",
    ),
    "selftest": (
        PACK / "tools" / "selftest.py",
        "Run harness self-checks and contract suite",
    ),
}

STALE_PATTERNS = (
    "mutant",
    "probe",
    "review*",
    "pytest-*",
    "*.dry.json",
    ".pytest_cache",
)

#: Directories under ``tmp/`` that are tool state, never a project's scratch.
TOOL_TMP_ENTRIES = frozenset(
    {"wb", "wt", ".slots", ".cache", "latest", "queue", "uvcache", "swarm"}
)

VALID_COMMANDS = (
    "doctor",
    "gate",
    "spec",
    "arch",
    "preflight",
    "init-docs",
    "wb",
    "brief",
    "capacity",
    "queue",
    "integrate",
    "run",
    "swarm",
    "native",
    "remote",
    "clean",
    "install",
    "vault",
    "selftest",
    "export-contract",
)

TOP_HELP = """\
usage: sf.py [-h] [--project PROJECT] <command> [args...]

SwarmForge Lite unified CLI.

commands:
  doctor    Check install health and project readiness
  gate      Run one or more named quality gates
  spec      Validate specs, Gherkin features, and IR duplication
  arch      Check, query, validate, and render architecture views
  preflight Check drift, base health, and storage before a wave
  init-docs Write tracked AGENTS.md and PROJECT.md into a project
  wb        Manage isolated agent workbenches
  brief     Generate compact agent briefs
  capacity  Compute adaptive agent pool capacity from live RAM, disk, and CPU
  queue     Manage POSIX atomic work-stealing DAG task queues
  integrate Run MVCC/OCC speculative batched merge train onto swarm/<goal-id>
  run       Run deterministic supervisor loop over a goal DAG
  swarm     Coordinate multi-agent dsh workers on a shared task board + live Web UI
  native    Run optional C++/CUDA/GStreamer native checks, soak, arch, and parsers
  remote    Probe or run optional commands on a configured remote GPU target
  clean     Remove stale scratch under tmp/ plus workbenches
  install   Inspect a project and write local harness wiring
  vault     Manage self-contained sidecar vaults and zero-leak repo audits
  selftest  Run harness self-checks and contract suite
  export-contract Write the neutral repo-native quality contract into a project

Run `sf.py <command> --help` for subcommand options.

quick order:
  1. install:   python3 tools/sf.py install inspect --root <project> && python3 tools/sf.py install apply --root <project> --name <p> --sidecar
  2. workbench: python3 tools/sf.py wb create <wb-id> --project <p> --worktree && python3 tools/sf.py brief builder --project <p> --wb <wb-id>
  3. deliver:   python3 tools/sf.py queue init <goal-id> --project <p> && python3 tools/sf.py integrate init <goal-id> --project <p>
"""


def _run_subprocess(
    target: Path, args: list[str], extra_env: dict[str, str] | None = None
) -> int:
    env = dict(os.environ)
    if extra_env:
        env.update(extra_env)
    return subprocess.call([sys.executable, str(target), *args], env=env)


def _extract_project(args: list[str]) -> tuple[str | None, list[str]]:
    project: str | None = None
    cleaned: list[str] = []
    idx = 0
    while idx < len(args):
        arg = args[idx]
        if arg == "--":
            cleaned.extend(args[idx:])
            break
        if arg == "--project":
            if idx + 1 >= len(args):
                raise ValueError("sf: --project requires a value")
            project = args[idx + 1]
            idx += 2
            continue
        if arg.startswith("--project="):
            project = arg.split("=", 1)[1]
            idx += 1
            continue
        cleaned.append(arg)
        idx += 1
    return project, cleaned


def _delegate(command: str, args: list[str]) -> int:
    try:
        project, forwarded = _extract_project(args)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    extra_env: dict[str, str] | None = None
    if project is not None:
        extra_env = {"PACK_PROJECT": project}

    target, summary = DELEGATED[command]
    if not target.exists():
        if any(flag in forwarded for flag in ("-h", "--help")):
            print(
                f"usage: sf.py {command} [args...]\n\n{summary}.\n\n"
                f"Note: {target.relative_to(PACK)} is not installed yet."
            )
            return 0
        print(
            f"sf: {command} is not available yet (missing {target.relative_to(PACK)})",
            file=sys.stderr,
        )
        return 1
    return _run_subprocess(target, forwarded, extra_env=extra_env)


def _run_aps_checks(pack: Path, features_dir: Path, artifacts: Path) -> int:
    """Run Python APS parser + IR DRY checker when `tools/aps` is installed."""
    feature_files = (
        sorted(features_dir.rglob("*.feature")) if features_dir.is_dir() else []
    )
    if not feature_files:
        print(f"aps: no .feature files under {features_dir}")
        return 0

    aps_dir = pack / "tools" / "aps"
    if not (aps_dir / "__main__.py").is_file():
        bad = [
            f"{fpath}: missing Feature:"
            for fpath in feature_files
            if "Feature:" not in fpath.read_text(encoding="utf-8")
        ]
        if bad:
            for item in bad:
                print(f"spec: {item}", file=sys.stderr)
            return 1
        print(
            f"aps: {len(feature_files)} feature file(s) checked (tools/aps not installed)"
        )
        return 0

    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    tools_root = str(pack / "tools")
    env["PYTHONPATH"] = (
        f"{tools_root}{os.pathsep}{existing}" if existing else tools_root
    )
    aps_out = artifacts / "aps"
    aps_out.mkdir(parents=True, exist_ok=True)
    for fpath in feature_files:
        rel_stem = "_".join(fpath.relative_to(features_dir).with_suffix("").parts)
        ir_path = aps_out / f"{rel_stem}.ir.json"
        dry_path = aps_out / f"{rel_stem}.dry.json"
        for subcmd in (
            [sys.executable, "-m", "aps", "parse", str(fpath), str(ir_path)],
            [sys.executable, "-m", "aps", "dry", str(ir_path), str(dry_path)],
        ):
            step = subprocess.run(
                subcmd, env=env, capture_output=True, text=True, check=False
            )
            if step.returncode != 0:
                if step.stdout:
                    print(step.stdout.rstrip())
                if step.stderr:
                    print(step.stderr.rstrip(), file=sys.stderr)
                return step.returncode
    print(f"aps: {len(feature_files)} feature file(s) parsed and IR-DRY checked")
    return 0


def _cmd_spec(args: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="sf.py spec",
        description="Validate specs, Gherkin features, and IR duplication.",
    )
    sub = parser.add_subparsers(dest="action", required=True)
    check_p = sub.add_parser(
        "check", help="run APS parser, IR DRY check, and arch docs validate"
    )
    check_p.add_argument(
        "--project", default="", help="project name; default: PACK_PROJECT"
    )
    parsed = parser.parse_args(args)

    if parsed.action == "check":
        try:
            config = packconfig.load(PACK)
            if parsed.project:
                os.environ["PACK_PROJECT"] = parsed.project
            name, _ = packconfig.select(config, pack=PACK)
        except packconfig.ConfigError as error:
            print(f"spec: {error}", file=sys.stderr)
            return 1

        entry = config["projects"][name]
        project = (PACK / entry["project_root"]).resolve()
        artifacts = packconfig.artifacts_dir(PACK, entry, project)
        docs_code = _run_subprocess(
            PACK / "tools" / "design" / "arch.py",
            ["docs", "validate"],
            extra_env={"PACK_PROJECT": name},
        )
        if docs_code != 0:
            return docs_code

        features_rel = entry.get("features")
        if features_rel:
            features_dir = (project / features_rel).resolve()
            if features_dir.is_dir():
                aps_code = _run_aps_checks(PACK, features_dir, artifacts)
                if aps_code != 0:
                    return aps_code
        return 0
    return 0


def _clean_targets(tmp_root: Path, project: str) -> list[Path]:
    if project:
        proj_dir = tmp_root / project
        return [proj_dir] if proj_dir.is_dir() else []
    if not tmp_root.is_dir():
        return []
    return [
        entry
        for entry in sorted(tmp_root.iterdir())
        if entry.is_dir() and entry.name not in TOOL_TMP_ENTRIES
    ]


def _remove_path(path: Path, dry_run: bool) -> None:
    if dry_run:
        print(f"would remove: {path}")
        return
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()
    print(f"removed: {path}")


def _valid_project(project: str) -> bool:
    text = project.strip()
    return bool(
        text
        and text == project
        and text not in {".", ".."}
        and not text.startswith(".")
        and "/" not in text
        and "\\" not in text
    )


def _workbench_names(pack: Path, project: str = "") -> list[str]:
    """Workbench directory names, optionally only those of one project."""
    rows = workbench_tool.list_workbenches(pack)
    return [
        str(row.get("name") or row.get("wb_id"))
        for row in rows
        if not project or str(row.get("project") or "") == project
    ]


def _print_stray_warnings(pack: Path, project: str = "") -> None:
    for line in workbench_tool.stray_warning_lines(
        workbench_tool.stray_entries(pack, project=project)
    ):
        print(line, file=sys.stderr)


def _cmd_clean(args: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="sf.py clean",
        description=(
            "Remove stale scratch under tmp/<project>/ and, with --project or "
            "--all, the workbenches (and their worktrees) that belong to them."
        ),
    )
    parser.add_argument(
        "--project",
        default="",
        help="remove the whole tmp/<project>/ directory and every workbench "
        "whose meta.json names that project",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="also remove every workbench, tmp/wt/ checkouts, tmp/.slots, and "
        "tmp/latest",
    )
    parser.add_argument(
        "--force", action="store_true", help="also remove active workbenches"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="print paths without deleting"
    )
    parsed = parser.parse_args(args)

    tmp_root = PACK / "tmp"
    if parsed.project and not _valid_project(parsed.project):
        print(f"sf: invalid --project {parsed.project!r}", file=sys.stderr)
        return 2

    try:
        _print_stray_warnings(PACK, project=parsed.project)
        workbenches = _workbench_names(PACK, parsed.project)
        plan: list[Path] = []
        if parsed.project:
            targets = _clean_targets(tmp_root, parsed.project)
            plan.extend(targets)
        else:
            for proj_dir in _clean_targets(tmp_root, ""):
                for pattern in STALE_PATTERNS:
                    plan.extend(sorted(proj_dir.glob(pattern)))
            if parsed.all:
                for name in ("wb", "wt", ".slots", "latest"):
                    target = tmp_root / name
                    if target.is_dir() or target.is_symlink():
                        plan.append(target)

        if parsed.dry_run:
            busy = set() if parsed.force else workbench_tool.active_workbenches(PACK)
            for name in workbenches:
                wdir = tmp_root / "wb" / name
                if name in busy:
                    print(
                        f"would skip (active): {wdir} "
                        "(a gate holds an admission slot; --force overrides)"
                    )
                else:
                    print(f"would remove: {wdir}")
            for path in plan:
                print(f"would remove: {path}")
            if parsed.project:
                link = workbench_tool.latest_link(PACK, parsed.project)
                if link.is_symlink():
                    print(f"would repoint or drop: {link}")
            if not workbenches and not plan:
                print("clean: nothing to remove")
            return 0

        removed = 0
        busy = (
            set()
            if parsed.force
            else workbench_tool.active_workbenches(PACK)
        )
        if workbenches:
            done = workbench_tool.clean_workbenches(
                PACK,
                clean_all=not parsed.project,
                force=parsed.force,
                project=parsed.project,
            )
            for name in done:
                print(f"removed: {tmp_root / 'wb' / name}")
            for name in workbenches:
                if name in busy and name not in done:
                    print(
                        f"active: {tmp_root / 'wb' / name} skipped "
                        "(a gate holds an admission slot; pass --force)",
                        file=sys.stderr,
                    )
            removed += len(done)
        for path in plan:
            if path.exists() or path.is_symlink():
                _remove_path(path, False)
                removed += 1
        if removed == 0:
            print("clean: nothing to remove")
        return 0
    except workbench_tool.WorkbenchError as error:
        print(f"clean: {error}", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    idx = 0
    while idx < len(raw) and raw[idx].startswith("-"):
        flag = raw[idx]
        if flag in {"-h", "--help"}:
            print(TOP_HELP, end="")
            return 0
        if flag == "--project" and idx + 1 < len(raw):
            os.environ["PACK_PROJECT"] = raw[idx + 1]
            idx += 2
            continue
        if flag.startswith("--project="):
            os.environ["PACK_PROJECT"] = flag.split("=", 1)[1]
            idx += 1
            continue
        print(f"sf: unknown option {flag!r}\n\n{TOP_HELP}", file=sys.stderr)
        return 2

    if idx >= len(raw):
        print(TOP_HELP, end="")
        return 0

    command = raw[idx]
    rest = raw[idx + 1 :]
    if command == "spec":
        return _cmd_spec(rest)
    if command == "clean":
        return _cmd_clean(rest)
    if command in DELEGATED:
        return _delegate(command, rest)
    matches = difflib.get_close_matches(
        command, VALID_COMMANDS, n=2, cutoff=0.45
    )
    hint = f" (did you mean: {', '.join(matches)}?)" if matches else ""
    print(
        packconfig.format_cli_error(
            "sf",
            f"unknown command {command!r}{hint}",
            expected="one of: " + ", ".join(VALID_COMMANDS),
            next_cmd="python3 tools/sf.py --help",
        ),
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
