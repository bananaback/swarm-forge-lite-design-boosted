#!/usr/bin/env python3
"""Generate compact (~1.5k-2k token) self-contained role briefs.

    python3 tools/brief.py <role> [--board <goal>] [--task <id>] [--project <p>] [--wb <id>]
    python3 tools/brief.py coder --board g1 --task T01 --wb g1-T01
    python3 tools/brief.py --help

Roles: planner-lead, consultant, coder, test-reviewer, refactorer, architect.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]
if str(PACK / "tools" / "shared") not in sys.path:
    sys.path.insert(0, str(PACK / "tools" / "shared"))
if str(PACK / "tools") not in sys.path:
    sys.path.insert(0, str(PACK / "tools"))

import board as board_tool
import gate as gate_tool
import native as native_tool
import packconfig

ROLES = (
    "planner-lead",
    "consultant",
    "coder",
    "test-reviewer",
    "refactorer",
    "architect",
)

ROLE_RULES: dict[str, dict[str, list[str]]] = {
    "planner-lead": {
        "boundaries": [
            "Own PLAN.md, specs, design, and board tasks; edit zero project source or tests.",
            "Keep parallel tasks strictly disjoint on write_scope (or use opt-in isolation_mode=worktree).",
            "Never run git commit or git push.",
        ],
        "done_when": [
            "`board validate` exits 0 with acyclic tasks and bounded scopes.",
            "`sf.py spec check` exits 0 and PLAN.md covers scope, risks, verification.",
        ],
    },
    "consultant": {
        "boundaries": [
            "Advisory review only: edit zero project source, tests, or board files.",
            "Cite concrete file paths, line numbers, and `arch`/`metrics` outputs.",
            "No git commits, pushes, or worktrees.",
        ],
        "done_when": [
            "Risks, seam boundaries, and missing edge cases are returned concisely.",
            "Task decomposition keeps write_scope disjoint across parallel agents.",
        ],
    },
    "coder": {
        "boundaries": [
            "Tests first (red -> green); edit ONLY files in write_scope + test_scope.",
            "Do not run CRAP/DRY quality refactors or redesign architecture.",
            "Follow project lint/docstring rules; run sf gate from the pack root (not inside the worktree); no ad-hoc git commits.",
        ],
        "done_when": [
            "All listed scenarios pass in test_scope.",
            "Task-declared gates exit 0 inside SWARM_WB (gate writes artifacts/receipts/<gate>.json -> board verify consumes them).",
        ],
    },
    "test-reviewer": {
        "boundaries": [
            "Read-only verdict: NEVER edit source, tests, or feature files.",
            "Inspect only changed tests in test_scope; map every test to a scenario.",
            "Reject weak oracles (`is not None`, bare `raises`), mock-of-subject, or missing boundaries.",
        ],
        "done_when": [
            "`unit` (and `acceptance` if configured) pass twice with identical outcomes.",
            "Receipt `<task>-test-reviewer.json` recorded with verdict `accept` or `reject`.",
        ],
    },
    "refactorer": {
        "boundaries": [
            "Improve structure WITHOUT changing behavior; edit only write_scope + test_scope.",
            "Do not edit feature files, add behavior, or run git commit/push/worktrees.",
            "Reduce worst CRAP <= threshold and remove unbaselined DRY clones.",
        ],
        "done_when": [
            "`coverage`, `lcov`, `crap`, `dry`, `lint`, `format_check`, `unit` exit 0 in SWARM_WB.",
        ],
    },
    "architect": {
        "boundaries": [
            "Final structural gate; edit only write_scope files touched by this task.",
            "Do not add behavior, edit feature files, or run git commit/push/worktrees.",
            "Enforce Dependency Rule (inward), acyclic packages, and clean module seams.",
        ],
        "done_when": [
            "`uml validate`, `arch classes validate`, and `board verify` exit 0.",
            "All required gates exit 0 inside SWARM_WB.",
        ],
    },
}


class BriefError(RuntimeError):
    """Raised when a brief cannot be resolved from pack or board config."""


def _resolve_context(
    pack: Path,
    *,
    board_id: str = "",
    task_id: str = "",
    project: str = "",
    wb_id: str = "",
) -> dict:
    if task_id and not board_id:
        raise BriefError("--task requires --board <goal-id>")

    board_data: dict = {}
    task_data: dict = {}
    research_brief = ""
    if board_id:
        try:
            bdir = board_tool.board_dir(pack, board_id)
            board_data = board_tool._read_json(bdir / "board.json", "board.json")
            research_file = (bdir / "RESEARCH.md").resolve()
            if research_file.is_file():
                research_brief = str(research_file)
            if task_id:
                clean_task = board_tool._validate_id(task_id, "task_id")
                task_data = board_tool._read_json(
                    bdir / "tasks" / f"{clean_task}.json", f"task {clean_task}"
                )
        except board_tool.BoardError as error:
            raise BriefError(str(error)) from error

    try:
        config = packconfig.load(pack)
    except packconfig.ConfigError as error:
        raise BriefError(str(error)) from error

    projects = config.get("projects") or {}
    chosen_project = (
        project.strip()
        or str(task_data.get("project") or "").strip()
        or str(board_data.get("project") or "").strip()
    )
    if chosen_project:
        if chosen_project not in projects:
            known = ", ".join(sorted(projects)) or "<none>"
            raise BriefError(f"unknown project {chosen_project!r}; known: {known}")
        project_name = chosen_project
    else:
        prior = os.environ.get(config.get("selector_env", "PACK_PROJECT"))
        try:
            project_name, _ = packconfig.select(config, pack=pack)
        except packconfig.ConfigError as error:
            raise BriefError(str(error)) from error
        finally:
            if prior is None:
                os.environ.pop(config.get("selector_env", "PACK_PROJECT"), None)

    entry = projects[project_name]
    project_root = (pack / str(entry["project_root"])).resolve()
    isolation_mode = str(entry.get("isolation_mode") or "shared").strip().lower()
    wb_candidate = (
        wb_id.strip()
        or str(task_data.get("wb") or "").strip()
        or os.environ.get("SWARM_WB", "").strip()
        or (f"{board_id}-{task_id}" if board_id and task_id else "")
    )
    if wb_candidate:
        wb_meta_file = pack / "tmp" / "wb" / wb_candidate / "meta.json"
        if wb_meta_file.is_file():
            try:
                wb_meta = json.loads(wb_meta_file.read_text(encoding="utf-8"))
                wt_override = str(wb_meta.get("worktree_path") or "").strip()
                if wt_override and Path(wt_override).is_dir():
                    project_root = Path(wt_override).resolve()
                    isolation_mode = "worktree"
            except (OSError, ValueError):
                pass
    source_roots = [
        str((project_root / rel).resolve()) for rel in (entry.get("source_roots") or [])
    ]
    docs_root = (project_root / str(entry.get("docs_root") or "docs")).resolve()
    specs_dir = (docs_root / "specs").resolve()
    features_rel = entry.get("features") or "tests/features"
    features_dir = (project_root / str(features_rel)).resolve()

    resolved_wb = (
        wb_id.strip()
        or str(task_data.get("wb") or "").strip()
        or os.environ.get("SWARM_WB", "").strip()
    )
    if not resolved_wb and board_id and task_id:
        resolved_wb = f"{board_id}-{task_id}"
    if resolved_wb:
        artifacts_dir = (pack / "tmp" / "wb" / resolved_wb / "artifacts").resolve()
        wb_exists = (pack / "tmp" / "wb" / resolved_wb / "meta.json").is_file()
    else:
        artifacts_dir = packconfig.artifacts_dir(pack, entry, project_root)
        resolved_wb = "<wb-id>"
        wb_exists = False

    available_gates = sorted(
        gate_tool.resolve(project_root, entry, config=config, artifacts=artifacts_dir)
    )
    scoped_files = list(task_data.get("write_scope") or []) + list(
        task_data.get("test_scope") or []
    )
    native_mode = native_tool.has_native_paths(scoped_files)
    remote_name = str(entry.get("remote") or "").strip()
    raw_research = task_data.get("research")
    if raw_research is True:
        research = "required"
    elif isinstance(raw_research, str):
        research = raw_research.strip()
    else:
        research = ""

    return {
        "project": project_name,
        "board_id": board_id,
        "task_id": task_id,
        "wb": resolved_wb,
        "wb_exists": wb_exists,
        "isolation_mode": isolation_mode,
        "available_gates": available_gates,
        "native_mode": native_mode,
        "remote": remote_name,
        "research": research,
        "research_brief": research_brief,
        "task": task_data,
        "paths": {
            "project_root": str(project_root),
            "source_roots": source_roots,
            "specs_dir": str(specs_dir),
            "features_dir": str(features_dir),
            "artifacts_dir": str(artifacts_dir),
        },
    }


def _native_scope_args(ctx: dict) -> str:
    root = Path(ctx["paths"]["project_root"])
    write_scope = list((ctx["task"] or {}).get("write_scope") or [])
    native_files = [
        str((root / rel).resolve())
        for rel in write_scope
        if native_tool.has_native_paths([rel])
    ]
    return " ".join(native_files) or str(root)


def _role_commands(role: str, ctx: dict) -> list[str]:
    wb = ctx["wb"]
    board_id = ctx["board_id"] or "<goal-id>"
    task_id = ctx["task_id"] or "<task-id>"
    project = ctx["project"]
    available = set(ctx.get("available_gates") or [])
    native_mode = bool(ctx.get("native_mode"))
    remote_name = str(ctx.get("remote") or "")
    task_gates = [g for g in (ctx["task"].get("gates") or []) if g]
    gate_prefix = f"SWARM_WB={wb} PACK_PROJECT={project} python3 tools/sf.py gate"

    if role == "planner-lead":
        return [
            f"PACK_PROJECT={project} python3 tools/sf.py doctor",
            f"PACK_PROJECT={project} python3 tools/sf.py spec check",
            f"python3 tools/sf.py board validate {board_id}",
            f"python3 tools/sf.py board next {board_id}",
        ]
    if role == "consultant":
        return [
            f"PACK_PROJECT={project} python3 tools/sf.py arch classes validate",
            f"PACK_PROJECT={project} python3 tools/sf.py arch runtime validate",
            f"{gate_prefix} dry --dry-run",
        ]
    if role == "coder":
        gates = " ".join(task_gates) if task_gates else "lint format_check unit"
        cmds = [
            f"{gate_prefix} {gates}",
            f"PACK_PROJECT={project} python3 tools/sf.py arch classes validate",
        ]
        if native_mode:
            cmds.append(f"python3 tools/sf.py native audit {_native_scope_args(ctx)}")
            if remote_name:
                cmds.append(f"python3 tools/sf.py remote probe {remote_name}")
        return cmds
    if role == "test-reviewer":
        test_gates = [
            g for g in ("unit", "property", "acceptance") if g in available
        ] or ["unit"]
        return [
            f"{gate_prefix} {' '.join(test_gates)}",
            f"python3 tools/sf.py board receipt {board_id} {task_id} test-reviewer --verdict accept",
        ]
    if role == "refactorer":
        return [
            f"{gate_prefix} coverage lcov crap dry",
            f"{gate_prefix} lint format_check unit",
        ]
    default_arch_gates = [
        g
        for g in ("lint", "format_check", "dry", "unit", "property", "acceptance")
        if g in available
    ] or ["lint", "format_check", "dry", "unit"]
    gates = " ".join(task_gates) if task_gates else " ".join(default_arch_gates)
    cmds = [
        f"PACK_PROJECT={project} python3 tools/sf.py uml validate",
        f"PACK_PROJECT={project} python3 tools/sf.py arch classes validate",
        f"{gate_prefix} {gates}",
    ]
    if native_mode:
        cmds.append(
            f"python3 tools/sf.py native audit {_native_scope_args(ctx)} --strict"
        )
    verify_cmd = f"python3 tools/sf.py board verify {board_id} {task_id}"
    if ctx.get("isolation_mode") == "worktree":
        verify_cmd += f" --project-root {ctx['paths']['project_root']}"
    cmds.append(verify_cmd)
    return cmds


def build_brief(
    pack: Path,
    role: str,
    *,
    board_id: str = "",
    task_id: str = "",
    project: str = "",
    wb_id: str = "",
) -> dict:
    """Build a compact role prompt and structured metadata."""
    if role not in ROLES:
        raise BriefError(f"unknown role {role!r}; expected one of {', '.join(ROLES)}")
    ctx = _resolve_context(
        pack,
        board_id=board_id,
        task_id=task_id,
        project=project,
        wb_id=wb_id,
    )
    rules = ROLE_RULES[role]
    paths = ctx["paths"]
    task = ctx["task"]
    commands = _role_commands(role, ctx)

    contract = {
        "title": str(task.get("title") or "(no task selected)"),
        "write_scope": list(task.get("write_scope") or []),
        "test_scope": list(task.get("test_scope") or []),
        "scenarios": list(task.get("scenarios") or []),
        "toolchain": str(task.get("toolchain") or "python"),
    }

    header_bits = [f"project={ctx['project']}", f"wb={ctx['wb']}"]
    if ctx["board_id"]:
        header_bits.append(f"board={ctx['board_id']}")
    if ctx["task_id"]:
        header_bits.append(f"task={ctx['task_id']}")

    wb_status = (
        "ready"
        if ctx["wb_exists"]
        else (
            f"NOT CREATED — run `python3 tools/sf.py wb create {ctx['wb']} --project {ctx['project']}`"
            if ctx["wb"] != "<wb-id>"
            else "unset (pass --wb or SWARM_WB)"
        )
    )

    lines = [
        f"# Brief: {role} ({', '.join(header_bits)})",
        "",
        "## Boundaries & Done When",
        *[f"- {item}" for item in rules["boundaries"]],
        *[f"- Done: {item}" for item in rules["done_when"]],
        "",
        "## Paths",
        f"- project_root: `{paths['project_root']}`",
        f"- source_roots: {', '.join(f'`{p}`' for p in paths['source_roots']) or '-'}",
        f"- specs_dir: `{paths['specs_dir']}`",
        f"- features_dir: `{paths['features_dir']}`",
        f"- artifacts_dir: `{paths['artifacts_dir']}`",
        *(
            [f"- research_brief: `{ctx['research_brief']}` (read before coding)"]
            if ctx["research_brief"]
            else []
        ),
        f"- wb_status: {wb_status}",
        "",
        "## Task Contract",
        f"- title: {contract['title']}",
        f"- write_scope: {', '.join(contract['write_scope']) or '-'}",
        f"- test_scope: {', '.join(contract['test_scope']) or '-'}",
        f"- scenarios: {', '.join(contract['scenarios']) or '-'}",
        f"- toolchain: {contract['toolchain']}",
        f"- available_gates: {', '.join(ctx['available_gates']) or '-'}",
        *(
            ["- native_mode: enabled (follow protocol/native-plugin.md)"]
            if ctx["native_mode"]
            else []
        ),
        *(
            [f"- research: {ctx['research']} (follow protocol/research.md)"]
            if ctx["research"]
            else []
        ),
        "",
        "## Commands",
        "```sh",
        *commands,
        "```",
    ]
    prompt = "\n".join(lines) + "\n"
    return {
        "role": role,
        "project": ctx["project"],
        "board": ctx["board_id"],
        "task": ctx["task_id"],
        "wb": ctx["wb"],
        "wb_exists": ctx["wb_exists"],
        "available_gates": ctx["available_gates"],
        "native_mode": ctx["native_mode"],
        "remote": ctx["remote"],
        "research": ctx["research"],
        "research_brief": ctx["research_brief"],
        "paths": paths,
        "contract": contract,
        "commands": commands,
        "char_count": len(prompt),
        "word_count": len(prompt.split()),
        "prompt": prompt,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="brief.py",
        description="Generate compact (~1.5k-2k token) role packets.",
    )
    parser.add_argument("role", choices=ROLES, help="target SwarmForge role")
    parser.add_argument("--board", default="", help="board goal-id")
    parser.add_argument("--task", default="", help="task-id inside the board")
    parser.add_argument("--project", default="", help="project name override")
    parser.add_argument("--wb", default="", help="workbench id override")
    parser.add_argument("--json", action="store_true", help="output JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        result = build_brief(
            PACK,
            args.role,
            board_id=args.board,
            task_id=args.task,
            project=args.project,
            wb_id=args.wb,
        )
    except BriefError as error:
        print(f"brief: {error}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(result["prompt"], end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
