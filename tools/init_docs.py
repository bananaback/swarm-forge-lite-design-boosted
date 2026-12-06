#!/usr/bin/env python3
"""Bootstrap tracked per-repo project docs from ``templates/project/``.

    python3 tools/init_docs.py [--project <p>] [--root <path>] [--dir <rel>] [--dry-run] [--force] [--json]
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

import packconfig

DOC_FILES = (
    "AGENTS.md",
    "PROJECT.md",
    "CHARTER.md",
    "MILESTONES.md",
    "WISHLIST.md",
    "TASKBOARD.md",
)


def _templates_dir(pack: Path) -> Path:
    candidate = pack / "templates" / "project"
    if candidate.is_dir():
        return candidate
    fallback = Path(__file__).resolve().parents[1] / "templates" / "project"
    if fallback.is_dir():
        return fallback
    raise FileNotFoundError(f"missing templates/project directory under {pack}")


def init_project_docs(
    pack: Path,
    project_root: Path,
    project_name: str,
    *,
    docs_dir_rel: str = ".",
    dry_run: bool = False,
    force: bool = False,
) -> list[str]:
    """Create missing project-level Markdown docs from ``templates/project/``."""
    tpl_dir = _templates_dir(pack)
    target_dir = (project_root / (docs_dir_rel.strip() or ".")).resolve()
    pack_rel = os.path.relpath(pack.resolve(), target_dir).replace(os.sep, "/")
    actions: list[str] = []

    if not dry_run:
        target_dir.mkdir(parents=True, exist_ok=True)

    for filename in DOC_FILES:
        src = tpl_dir / filename
        if not src.is_file():
            continue
        dst = target_dir / filename
        if dst.exists() and not force:
            actions.append(f"kept: {dst}")
            continue
        rendered = (
            src.read_text(encoding="utf-8")
            .replace("{{PROJECT_NAME}}", project_name)
            .replace("{{PACK_REL}}", pack_rel)
        )
        verb = "overwrite" if dst.exists() else "write"
        actions.append(f"{verb}: {dst}")
        if not dry_run:
            dst.write_text(rendered, encoding="utf-8")
    return actions


def _resolve_target(
    pack: Path, project: str, root: str, docs_dir: str
) -> tuple[str, Path, str]:
    if root.strip():
        resolved_root = Path(root).expanduser().resolve()
        name = project.strip() or resolved_root.name
        return name, resolved_root, docs_dir.strip() or "."

    config = packconfig.load(pack)
    projects = config.get("projects") or {}
    if project.strip():
        name = project.strip()
        if name not in projects:
            known = ", ".join(sorted(projects)) or "<none>"
            raise packconfig.ConfigError(f"unknown project {name!r}; known: {known}")
    else:
        name, _ = packconfig.select(config, pack=pack)
    entry = projects[name]
    resolved_root = (pack / str(entry["project_root"])).resolve()
    rel = docs_dir.strip() or str(entry.get("project_docs_root") or ".").strip() or "."
    return name, resolved_root, rel


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="init_docs.py",
        description="Bootstrap tracked per-repo project docs (AGENTS, PROJECT, CHARTER, MILESTONES, WISHLIST, TASKBOARD).",
    )
    parser.add_argument("--project", default="", help="project key in pack config")
    parser.add_argument(
        "--root", default="", help="explicit project root path (optional)"
    )
    parser.add_argument(
        "--dir",
        default="",
        help="relative subdir inside project root (default: project_docs_root or '.')",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="preview changes without writing"
    )
    parser.add_argument(
        "--force", action="store_true", help="overwrite existing doc files"
    )
    parser.add_argument("--json", action="store_true", help="output JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        name, proj_root, docs_rel = _resolve_target(
            PACK, args.project, args.root, args.dir
        )
        if not proj_root.is_dir():
            print(f"init-docs: project root not found: {proj_root}", file=sys.stderr)
            return 1
        actions = init_project_docs(
            PACK,
            proj_root,
            name,
            docs_dir_rel=docs_rel,
            dry_run=args.dry_run,
            force=args.force,
        )
    except (packconfig.ConfigError, FileNotFoundError, OSError) as error:
        print(f"init-docs: {error}", file=sys.stderr)
        return 1

    if args.json:
        print(
            json.dumps(
                {
                    "project": name,
                    "project_root": str(proj_root),
                    "docs_dir": docs_rel,
                    "dry_run": args.dry_run,
                    "actions": actions,
                },
                indent=2,
            )
        )
    else:
        for line in actions:
            print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
