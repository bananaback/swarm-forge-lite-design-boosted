#!/usr/bin/env python3
"""Generate compact (~1.5k-2k token) self-contained role briefs.

    python3 tools/brief.py <role> [--project <p>] [--wb <id>]
    python3 tools/brief.py coder --wb wb-01
    python3 tools/brief.py --help

Roles: planner-lead, builder, verifier, coder, test-reviewer,
refactorer, architect.

A brief names the workbench's four buckets so a role never invents a path: the
tool-owned ``gates/`` (also ``SWARM_ARTIFACTS_DIR``), ``reports/`` with its fixed
``research.md`` / ``builder.md`` / ``review-r<N>.md`` filenames, ``logs/`` with
``<role>-<step>.log``, and ``scratch/`` for throwaway probes.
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

import gate as gate_tool
import native as native_tool
import packconfig

ROLES = (
    "planner-lead",
    "builder",
    "verifier",
    "coder",
    "test-reviewer",
    "refactorer",
    "architect",
)

ROLE_RULES: dict[str, dict[str, list[str]]] = {
    "planner-lead": {
        "boundaries": [
            "Own the specs, the design policy, and the plan; edit zero project source or tests.",
            "Query `sf capacity` to size the adaptive pool; lock Wave 0 seams and the task DAG.",
            "Dispatch via `sf queue` / `sf run` onto the `swarm/<goal-id>` staging branch; the operator merges `main` once at the end.",
            "Keep parallel tasks strictly disjoint on write_scope; one MVCC worktree per task.",
            "Never run git commit or git push.",
        ],
        "done_when": [
            "`sf.py spec check` exits 0 and the dispatch names scope, risks, and verification.",
            "The capacity-sized DAG is loaded into `sf queue` and Wave 0 seams are locked.",
        ],
    },
    "builder": {
        "boundaries": [
            "Own the whole inner loop: red test first, minimal green, then sculpt.",
            "Work in an MVCC worktree from `swarm/<goal-id>`; never touch protected paths.",
            "Edit ONLY write_scope + test_scope; one statement per line; no comments.",
            "Sculpt in place (worst CRAP <= 10.0, DRY < 0.82); never commit or push.",
        ],
        "done_when": [
            "`sf gate fast` / `sf gate verify-task` exit 0 (flattened workers in swarm mode).",
            "Worst changed CRAP <= 10.0, changed DRY < 0.82, properties you claim exist.",
        ],
    },
    "verifier": {
        "boundaries": [
            "Read-only fresh-context audit: never edit source, tests, or feature files.",
            "Map every changed test to a scenario; name the wrong code each one rejects.",
            "No behavior changes, no refactors, no commits -- findings and one receipt.",
        ],
        "done_when": [
            "Per task: `sf gate verify-task [--tag <t>]` + `sf arch check` exit 0 (add `native arch` for C/C++).",
            "Batched `sf gate full` passes on `swarm/<goal-id>` (or standalone on the final branch); record accept or reject.",
        ],
    },
    "coder": {
        "boundaries": [
            "Tests first (red -> green); edit ONLY files in write_scope + test_scope.",
            "Do not run CRAP/DRY quality refactors or redesign architecture.",
            "One statement per line; no comments/docstrings except pragmas; no commits.",
        ],
        "done_when": [
            "All listed scenarios pass in test_scope.",
            "Required gates (`lint`, `format_check`, `unit`) exit 0 inside SWARM_WB.",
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
            "Do not edit feature files, add behavior, or run git commit/push.",
            "Reduce worst CRAP <= threshold and remove unbaselined DRY clones.",
        ],
        "done_when": [
            "`coverage`, `lcov`, `crap`, `dry`, `lint`, `format_check`, `unit` exit 0 in SWARM_WB.",
        ],
    },
    "architect": {
        "boundaries": [
            "Final structural gate; edit only write_scope files touched by this task.",
            "Do not add behavior, edit feature files, or run git commit/push.",
            "Enforce Dependency Rule (inward), acyclic packages, and clean module seams.",
        ],
        "done_when": [
            "`arch check` and `arch classes validate` exit 0.",
            "All required gates exit 0 inside SWARM_WB.",
        ],
    },
}


class BriefError(RuntimeError):
    """Raised when a brief cannot be resolved from the pack config."""


class _BriefArgumentParser(argparse.ArgumentParser):
    """Argparse parser that turns usage errors into self-correcting guidance."""

    def error(self, message: str) -> None:
        roles = ", ".join(ROLES)
        print(
            packconfig.format_cli_error(
                "brief",
                message,
                expected=f"valid role for brief: {roles}",
                next_cmd=(
                    "python3 tools/sf.py brief builder --project <p> "
                    "--wb <wb-id>"
                ),
            ),
            file=sys.stderr,
        )
        self.exit(2)


def _resolve_context(
    pack: Path,
    *,
    project: str = "",
    wb_id: str = "",
) -> dict:

    try:
        config = packconfig.load(pack)
    except packconfig.ConfigError as error:
        raise BriefError(str(error)) from error

    projects = config.get("projects") or {}
    chosen_project = (
        project.strip()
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
    source_roots = [
        str((project_root / rel).resolve()) for rel in (entry.get("source_roots") or [])
    ]
    docs_root = (project_root / str(entry.get("docs_root") or "docs")).resolve()
    specs_dir = (docs_root / "specs").resolve()
    features_rel = entry.get("features") or "tests/features"
    features_dir = (project_root / str(features_rel)).resolve()

    resolved_wb = wb_id.strip() or os.environ.get("SWARM_WB", "").strip()
    if resolved_wb:
        wb_root = pack / "tmp" / "wb" / resolved_wb
        gates_dir = (wb_root / "gates").resolve()
        reports_dir = (wb_root / "reports").resolve()
        logs_dir = (wb_root / "logs").resolve()
        scratch_dir = (wb_root / "scratch").resolve()
        # The tool-owned bucket is what gates call SWARM_ARTIFACTS_DIR.
        artifacts_dir = gates_dir
        wb_exists = (wb_root / "meta.json").is_file()
    else:
        template = pack / "tmp" / "wb" / "<wb-id>"
        wb_root = template
        gates_dir = template / "gates"
        reports_dir = template / "reports"
        logs_dir = template / "logs"
        scratch_dir = template / "scratch"
        artifacts_dir = packconfig.artifacts_dir(pack, entry, project_root)
        resolved_wb = "<wb-id>"
        wb_exists = False

    # `resolve` returns single-command leaves; the composites (`fast`, `full`)
    # are expansions over those leaves and are equally runnable, so briefs must
    # advertise them too or every role invents its own step list.
    available_gates = sorted(
        gate_tool.gate_names(
            gate_tool.resolve(
                project_root, entry, config=config, artifacts=artifacts_dir
            )
        )
    )
    native_mode = native_tool.has_native_paths(
        list(entry.get("source_roots") or [])
    )
    remote_name = str(entry.get("remote") or "").strip()

    raw_sidecar = str(entry.get("sidecar_root") or "").strip()
    sidecar_root = ""
    if raw_sidecar:
        expanded_sidecar = (
            raw_sidecar.replace("<PACK>", str(pack))
            .replace("<PROJECT>", str(project_root))
            .replace("<ARTIFACTS>", str(artifacts_dir))
        )
        sidecar_path = Path(expanded_sidecar).expanduser()
        if not sidecar_path.is_absolute():
            sidecar_path = pack / sidecar_path
        sidecar_root = str(sidecar_path.resolve())

    context = {
        "project": project_name,
        "wb": resolved_wb,
        "wb_exists": wb_exists,
        "available_gates": available_gates,
        "native_mode": native_mode,
        "remote": remote_name,
        "paths": {
            "project_root": str(project_root),
            "source_roots": source_roots,
            "specs_dir": str(specs_dir),
            "features_dir": str(features_dir),
            "wb_root": str(wb_root),
            "artifacts_dir": str(artifacts_dir),
            "gates_dir": str(gates_dir),
            "reports_dir": str(reports_dir),
            "logs_dir": str(logs_dir),
            "scratch_dir": str(scratch_dir),
        },
    }
    if sidecar_root:
        context["mode"] = "sidecar"
        context["sidecar_root"] = sidecar_root
        context["paths"]["sidecar_root"] = sidecar_root
    return context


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
    project = ctx["project"]
    available = set(ctx.get("available_gates") or [])
    native_mode = bool(ctx.get("native_mode"))
    remote_name = str(ctx.get("remote") or "")
    task_gates: list[str] = []
    gate_prefix = f"SWARM_WB={wb} PACK_PROJECT={project} python3 tools/sf.py gate"

    if role == "planner-lead":
        return [
            f"PACK_PROJECT={project} python3 tools/sf.py doctor",
            f"PACK_PROJECT={project} python3 tools/sf.py spec check",
        ]
    if role == "builder":
        cmds = [
            f"{gate_prefix} fast",
            f"PACK_PROJECT={project} python3 tools/sf.py arch check",
        ]
        if native_mode:
            cmds.append(f"python3 tools/sf.py native arch {_native_scope_args(ctx)}")
        return cmds
    if role == "verifier":
        cmds = [
            f"{gate_prefix} full",
            f"PACK_PROJECT={project} python3 tools/sf.py arch check",
            f"PACK_PROJECT={project} python3 tools/sf.py arch classes validate",
        ]
        if native_mode:
            cmds.append(
                f"python3 tools/sf.py native arch {_native_scope_args(ctx)} --strict"
            )
        return cmds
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
        return [f"{gate_prefix} {' '.join(test_gates)}"]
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
        f"PACK_PROJECT={project} python3 tools/sf.py arch check",
        f"PACK_PROJECT={project} python3 tools/sf.py arch classes validate",
        f"{gate_prefix} {gates}",
    ]
    if native_mode:
        cmds.append(
            f"python3 tools/sf.py native audit {_native_scope_args(ctx)} --strict"
        )
    return cmds


def build_brief(
    pack: Path,
    role: str,
    *,
    project: str = "",
    wb_id: str = "",
) -> dict:
    """Build a compact role prompt and structured metadata."""
    if role not in ROLES:
        raise BriefError(f"unknown role {role!r}; expected one of {', '.join(ROLES)}")
    ctx = _resolve_context(
        pack,
        project=project,
        wb_id=wb_id,
    )
    rules = ROLE_RULES[role]
    paths = ctx["paths"]
    commands = _role_commands(role, ctx)
    boundaries = list(rules["boundaries"])
    if ctx.get("mode") == "sidecar":
        boundaries.append(
            "Sidecar zero-leak: specs/design/features live in sidecar_root; "
            "never commit them into project_root."
        )

    header_bits = [f"project={ctx['project']}", f"wb={ctx['wb']}"]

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
        *[f"- {item}" for item in boundaries],
        *[f"- Done: {item}" for item in rules["done_when"]],
        "",
        "## Paths",
        f"- project_root: `{paths['project_root']}`",
        *(
            ["- mode: sidecar", f"- sidecar_root: {paths['sidecar_root']}"]
            if ctx.get("mode") == "sidecar"
            else []
        ),
        f"- source_roots: {', '.join(f'`{p}`' for p in paths['source_roots']) or '-'}",
        f"- specs_dir: `{paths['specs_dir']}`",
        f"- features_dir: `{paths['features_dir']}`",
        f"- artifacts_dir: `{paths['artifacts_dir']}` (the gates bucket)",
        f"- wb_status: {wb_status}",
        "",
        "## Workbench Buckets",
        f"- gates_dir: `{paths['gates_dir']}` — tool-owned receipts; never hand-edit",
        f"- reports_dir: `{paths['reports_dir']}` — write research.md, builder.md, "
        + "review-r<N>.md",
        f"- logs_dir: `{paths['logs_dir']}` — write <role>-<step>.log",
        f"- scratch_dir: `{paths['scratch_dir']}` — throwaway probes, wiped on close",
        "",
        "## Gates",
        f"- available_gates: {', '.join(ctx['available_gates']) or '-'}",
        *(
            ["- native_mode: enabled (follow protocol/native-plugin.md)"]
            if ctx["native_mode"]
            else []
        ),
        "",
        "## Commands",
        "```sh",
        *commands,
        "```",
    ]
    prompt = "\n".join(lines) + "\n"
    result = {
        "role": role,
        "project": ctx["project"],
        "wb": ctx["wb"],
        "wb_exists": ctx["wb_exists"],
        "available_gates": ctx["available_gates"],
        "native_mode": ctx["native_mode"],
        "remote": ctx["remote"],
        "paths": paths,
        "commands": commands,
        "char_count": len(prompt),
        "word_count": len(prompt.split()),
        "prompt": prompt,
    }
    if ctx.get("mode") == "sidecar":
        result["mode"] = "sidecar"
        result["sidecar_root"] = ctx["sidecar_root"]
    return result


def _build_parser() -> argparse.ArgumentParser:
    parser = _BriefArgumentParser(
        prog="brief.py",
        description="Generate compact (~1.5k-2k token) role packets.",
        epilog=(
            "examples:\n"
            "  python3 tools/sf.py brief builder --project <p> --wb <wb-id>\n"
            "  python3 tools/sf.py brief verifier --project <p> --wb <wb-id> --json\n"
            "  python3 tools/sf.py brief planner-lead --project <p>"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("role", choices=ROLES, help="target SwarmForge role")
    parser.add_argument("--project", default="", help="project name override")
    parser.add_argument("--wb", default="", help="workbench id override")
    parser.add_argument("--json", action="store_true", help="output JSON")
    return parser


def _format_brief_error(error: BaseException) -> str:
    text = str(error)
    lower = text.lower()
    roles = ", ".join(ROLES)
    if "unknown role" in lower:
        expected = f"valid role for brief: {roles}"
    elif "unknown project" in lower or "no project selected" in lower:
        expected = (
            "existing project selected for brief: pass --project <p> or set "
            "PACK_PROJECT"
        )
    elif "workbench" in lower:
        expected = (
            "existing workbench for brief: pass --wb <wb-id> or create it "
            "with sf wb create"
        )
    elif "config" in lower:
        expected = (
            "readable pack config for brief: config/pack.local.json or "
            "config/pack.json"
        )
    else:
        expected = f"valid brief request (roles for brief: {roles})"
    if roles not in expected:
        expected = f"{expected}; roles for brief: {roles}"
    return packconfig.format_cli_error(
        "brief",
        text,
        expected=expected,
        next_cmd=(
            "python3 tools/sf.py brief builder --project <p> --wb <wb-id>"
        ),
    )


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        result = build_brief(
            PACK,
            args.role,
            project=args.project,
            wb_id=args.wb,
        )
    except BriefError as error:
        print(_format_brief_error(error), file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(result["prompt"], end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
