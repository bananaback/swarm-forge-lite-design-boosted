#!/usr/bin/env python3
"""SwarmForge Lite unified CLI (`sf`).

python3 tools/sf.py doctor [--project <p>] [--json]
python3 tools/sf.py gate <name>... [-- <extra args>]
python3 tools/sf.py spec check [--project <p>]
python3 tools/sf.py arch <command...>
python3 tools/sf.py uml <command...>
python3 tools/sf.py board <command...>
python3 tools/sf.py wb <command...>
python3 tools/sf.py brief <command...>
python3 tools/sf.py native <check|audit|parse|abi|soak|run> ...
python3 tools/sf.py remote <list|probe|exec> ...
python3 tools/sf.py clean [--project <p>] [--boards] [--all] [--force] [--dry-run]
python3 tools/sf.py install <inspect|apply> ...
python3 tools/sf.py update <check|diff|trial|pick|apply|upstream|rollback>
python3 tools/sf.py selftest [--gates] [--coverage]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]
if str(PACK / "tools" / "shared") not in sys.path:
    sys.path.insert(0, str(PACK / "tools" / "shared"))

import packconfig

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
    "uml": (PACK / "tools" / "umlview", "Manage module-grade UML diagrams"),
    "board": (PACK / "tools" / "board.py", "Inspect and update the task board"),
    "wb": (PACK / "tools" / "workbench.py", "Manage isolated agent workbenches"),
    "brief": (PACK / "tools" / "brief.py", "Generate compact agent briefs"),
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
    "init-docs": (
        PACK / "tools" / "init_docs.py",
        "Bootstrap tracked per-repo project docs (AGENTS, PROJECT, CHARTER, MILESTONES, WISHLIST, TASKBOARD)",
    ),
    "update": (
        PACK / "tools" / "update.py",
        "Check, diff, trial, pick, apply, upstream, or rollback harness updates",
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

TOP_HELP = """\
usage: sf.py [-h] [--project PROJECT] <command> [args...]

SwarmForge Lite unified CLI.

commands:
  doctor    Check install health and project readiness
  gate      Run one or more named quality gates
  spec      Validate specs, Gherkin features, and IR duplication
  arch      Query, validate, and render architecture views
  uml       Manage module-grade UML diagrams
  board     Inspect and update the task board
  wb        Manage isolated agent workbenches
  brief     Generate compact agent briefs
  native    Run optional C++/CUDA/GStreamer native checks, soak, and parsers
  remote    Probe or run optional commands on a configured remote GPU target
  clean     Remove stale scratch files under tmp/ safely
  install   Inspect a project and write local harness wiring
  init-docs Bootstrap tracked per-repo project docs (AGENTS, PROJECT, CHARTER, MILESTONES, WISHLIST, TASKBOARD)
  update    Check, diff, trial, pick, apply, upstream, or rollback harness updates
  selftest  Run harness self-checks and contract suite

Run `sf.py <command> --help` for subcommand options.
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
        if entry.is_dir() and entry.name not in {"wb", "uvcache"}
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


def _unfinished_boards(boards_dir: Path) -> list[tuple[str, int]]:
    """Return ``(goal_id, unfinished_task_count)`` for active/incomplete boards."""
    unfinished: list[tuple[str, int]] = []
    for entry in sorted(boards_dir.iterdir()):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        tasks_dir = entry / "tasks"
        if not tasks_dir.is_dir():
            continue
        pending = 0
        for task_file in tasks_dir.glob("*.json"):
            try:
                data = json.loads(task_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pending += 1
                continue
            if not isinstance(data, dict) or data.get("status") != "done":
                pending += 1
        if pending > 0:
            unfinished.append((entry.name, pending))
    return unfinished


def _cmd_clean(args: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="sf.py clean",
        description=(
            "Safely remove stale scratch files under tmp/<project>/, plus "
            "optional hot local/boards/ and tmp/wb/ state."
        ),
    )
    parser.add_argument(
        "--project", default="", help="limit cleanup to one project under tmp/"
    )
    parser.add_argument(
        "--boards",
        action="store_true",
        help="also remove local/boards/ hot board state",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="also remove tmp/wb/ workbenches and local/boards/ hot boards",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="remove unfinished boards under local/boards/ too",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="print paths without deleting"
    )
    parsed = parser.parse_args(args)

    tmp_root = PACK / "tmp"
    removed = 0
    for proj_dir in _clean_targets(tmp_root, parsed.project):
        for pattern in STALE_PATTERNS:
            for match in sorted(proj_dir.glob(pattern)):
                _remove_path(match, parsed.dry_run)
                removed += 1
    if parsed.all:
        wb_dir = tmp_root / "wb"
        if wb_dir.is_dir():
            if not parsed.dry_run:
                tools_dir = Path(__file__).resolve().parent
                if (tools_dir / "workbench.py").is_file():
                    if str(tools_dir) not in sys.path:
                        sys.path.insert(0, str(tools_dir))
                    import workbench as workbench_tool

                    workbench_tool.clean_workbenches(PACK, clean_all=True, force=True)
            if wb_dir.exists() or parsed.dry_run:
                _remove_path(wb_dir, parsed.dry_run)
                removed += 1
    blocked = False
    if parsed.all or parsed.boards:
        boards_dir = PACK / "local" / "boards"
        if boards_dir.is_dir():
            unfinished = _unfinished_boards(boards_dir)
            if unfinished and not parsed.force:
                details = ", ".join(
                    f"{goal} ({count} unfinished)" for goal, count in unfinished
                )
                print(
                    f"clean: warning — keeping {boards_dir} ({details}); "
                    "pass --force (or finish boards) to remove",
                    file=sys.stderr,
                )
                blocked = not parsed.dry_run
            else:
                _remove_path(boards_dir, parsed.dry_run)
                removed += 1
    if removed == 0 and not blocked:
        print("clean: nothing to remove")
    return 1 if blocked else 0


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
    print(f"sf: unknown command {command!r}\n\n{TOP_HELP}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
