#!/usr/bin/env python3
"""Write the two standard repository docs into a project, tracked in its repo.

    python3 tools/init_docs.py [--project <p>] [--target <dir>] [--force] [--dry-run] [--json]

Why exactly two files, and no more
----------------------------------
`AGENTS.md` and `PROJECT.md` are the only two names the wider world already
agrees on. Every agent harness reads `AGENTS.md`; humans read `PROJECT.md`.
Inventing extra house documents (charters, milestone tables, wish lists, task
boards) invites exactly the ownership argument this pack avoids: a teammate
adopts the standard, and ignores the rest. So this tool writes those two and
nothing else.

Placement, not just content
---------------------------
Both files belong **inside the project repository and tracked by git**, not in
the pack and not at some workspace root above it:

- a harness resolves `AGENTS.md` from the repository it opened, so a file one
  directory up is invisible once work starts inside the project;
- tracked means versioned, reviewable, `CODEOWNERS`-protectable, and carried by
  every clone, so drift shows up as a diff instead of festering;
- untracked scratch docs have no history, no owner, and silently disagree with
  reality. That is how the previous workspace-root copy ended up claiming the
  code lived on an sshfs mount months after the mount was retired.

The pack keeps the templates under `templates/project/` and stays project
neutral; the project owns its instantiated copies.

What it writes
--------------
- `AGENTS.md`   cold-start read order, gate commands, protected paths, search
                rules, and the CodeGraph hint
- `PROJECT.md`  environment and architecture record

Placeholders `{{PROJECT_NAME}}` and `{{PACK_REL}}` are rendered from the pack
config, so the result names the real project and a real relative path to the
pack.

Safety
------
Never overwrites an existing file unless `--force` is given, never writes outside
the project root, and `--dry-run` prints the plan and touches nothing.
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

_BUILTIN_PROJECT_TEMPLATE = """# {{PROJECT_NAME}} — Project Record

> Tracked environment and architecture record for this repository.
> Replace every `<placeholder>` with a verified fact. Delete sections that do not
> apply rather than leaving them blank.

## What This Is

<One paragraph: what the system does, who operates it, what a correct run looks
like. Name the runtime it deploys to.>

## Layout

| Area | Path | Notes |
|---|---|---|
| Source | `<source_roots>` | |
| Unit / property tests | `<unit_paths>` | |
| Behavioural specs | `<features>` | Gherkin `.feature` |
| Structural specs | `<docs_root>/specs/` | `NN-*.md` |
| Design data | `<design_root>/` | `policy.json`, `runtime.json`, overlays |
| Scratch | pack `tmp/<project>/` | never committed |

## Host and Toolchains

- **Operating system / arch:** `<os-arch>`
- **Python:** `<python-path>` (interpreter the gates use)
- **Formatters and linters:** `<ruff config path, or "defaults">` — run plain
  `ruff check` with no extra flags
- **Native toolchain (if any):** `<compiler / cmake / CUDA / TensorRT versions>`
- **GPU / edge target (if any):** `<device and constraints>`

## Branches and Promotion

Promotion is **fast-forward only**, in this order:

```
<working branch>  ->  <integration branch>  ->  <demo/live branch>
```

- Work happens on the working branch.
- The demo branch moves only when the operator explicitly asks for a sync.
- `pull.ff = only` and `merge.ff = only` are set, so a non-fast-forward
  promotion fails loudly instead of creating a merge commit.

## Remotes and Deployment

| Target | Host | Path | Notes |
|---|---|---|---|
| `<>` | `<>` | `<>` | `<deployed by git pull on the device>` |

- Deploy by pulling on the target, not by writing through a mount.
- Large assets (weights, engines, recordings) are **not** in git. They live on
  the device and are provisioned out of band.

## Constraints and Invariants

- `<lint/format rules, test commands, protected paths, out-of-scope trees>`
- `<anything a new agent would otherwise learn by breaking>`

## Known Debt

- `<pre-existing failures or accepted gaps, each with the reason>`

## History

- `<dated decisions that changed how the repository works>`
"""

_BUILTIN_TEMPLATES = {"PROJECT.md": _BUILTIN_PROJECT_TEMPLATE}


class _InlineTemplate:
    """In-memory template used when an ignored template file is absent."""

    def __init__(self, name: str, text: str):
        self.name = name
        self.text = text

    def is_file(self) -> bool:
        return True

    def read_text(self, encoding: str = "utf-8") -> str:
        return self.text

    def __str__(self) -> str:
        return f"<builtin:{self.name}>"

    def __fspath__(self) -> str:
        return str(self)


class _TemplateRoot:
    """Template directory that falls back to built-in text for ignored files."""

    def __init__(self, root: Path):
        self.root = root

    def __truediv__(self, name: str):
        candidate = self.root / name
        if candidate.is_file():
            return candidate
        fallback = _BUILTIN_TEMPLATES.get(name)
        if fallback is not None:
            return _InlineTemplate(name, fallback)
        return candidate

    def __str__(self) -> str:
        return str(self.root)

    def __fspath__(self) -> str:
        return str(self.root)


TEMPLATES = _TemplateRoot(PACK / "templates" / "project")
# The whole point: the standard two, nothing invented.
DOCS = ("AGENTS.md", "PROJECT.md")


class InitDocsError(RuntimeError):
    """Raised when the docs cannot be rendered safely."""


def render(text: str, *, project_name: str, pack_rel: str) -> str:
    """Substitute the two supported placeholders."""
    return (
        text.replace("{{PROJECT_NAME}}", project_name)
        .replace("{{PACK_REL}}", pack_rel)
    )


def plan(
    project_root: Path,
    *,
    project_name: str,
    force: bool = False,
    only: tuple[str, ...] | None = None,
) -> list[dict]:
    """Return one row per doc: what would happen, without writing anything."""
    try:
        pack_rel = os.path.relpath(PACK, project_root)
    except ValueError:  # pragma: no cover - different drives on Windows
        pack_rel = str(PACK)
    names = tuple(only) if only else DOCS
    unknown = [n for n in names if n not in DOCS]
    if unknown:
        raise InitDocsError(
            f"unknown doc(s) {', '.join(unknown)}; expected one of {', '.join(DOCS)}"
        )
    rows: list[dict] = []
    for name in names:
        template = TEMPLATES / name
        target = project_root / name
        if not template.is_file():
            rows.append(
                {"doc": name, "action": "error", "reason": f"missing template {template}"}
            )
            continue
        if target.is_file() and not force:
            rows.append({"doc": name, "action": "skipped", "reason": "already exists"})
            continue
        body = render(
            template.read_text(encoding="utf-8"),
            project_name=project_name,
            pack_rel=pack_rel,
        )
        if target.is_file():
            existing = target.read_text(encoding="utf-8")
            if existing == body:
                rows.append(
                    {"doc": name, "action": "unchanged", "reason": "already up to date"}
                )
                continue
            action = "updated"
        else:
            action = "created"
        rows.append(
            {
                "doc": name,
                "action": action,
                "path": str(target),
                "body": body,
            }
        )
    return rows


def resolve_target(
    config: dict, name: str, target: str | None
) -> Path:
    """Resolve where the docs go: explicit --target, else the project root."""
    if target:
        return Path(target).expanduser().resolve()
    entry = (config.get("projects") or {}).get(name)
    if not isinstance(entry, dict) or not entry.get("project_root"):
        raise InitDocsError(
            f"project {name!r} has no project_root in the config"
        )
    return (PACK / str(entry["project_root"])).resolve()


def write_rows(
    rows: list[dict], project_root: Path, *, dry_run: bool, quiet: bool = False
) -> int:
    """Apply the plan; return an exit code.

    ``quiet`` keeps stdout clean for ``--json``: a machine-readable run must not
    have human progress lines mixed into the document it emits.
    """
    written = 0
    say = (lambda *_a, **_k: None) if quiet else print
    for row in rows:
        action = row["action"]
        if action == "error":
            print(f"init-docs: {row['reason']}", file=sys.stderr)
            return 1
        if action in {"created", "updated"}:
            if dry_run:
                say(f"would {action}: {row['doc']}")
            else:
                target = Path(row["path"])
                resolved = target.resolve()
                if project_root not in resolved.parents and resolved != project_root:
                    print(
                        f"init-docs: refusing to write outside the project: {resolved}",
                        file=sys.stderr,
                    )
                    return 1
                resolved.write_text(row["body"], encoding="utf-8")
                say(f"{action}: {row['doc']}")
                written += 1
        else:
            reason = row.get("reason", "")
            say(f"{action}: {row['doc']}" + (f" ({reason})" if reason else ""))
    if not dry_run and written == 0:
        say("init-docs: nothing to do")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="init-docs", description=__doc__.split("\n")[1]
    )
    parser.add_argument("--project", default="", help="project name; default: selected")
    parser.add_argument("--target", default="", help="explicit directory (default: project root)")
    parser.add_argument(
        "--only",
        action="append",
        choices=DOCS,
        default=None,
        help="restrict to one doc (repeatable); default: both",
    )
    parser.add_argument("--force", action="store_true", help="overwrite existing docs")
    parser.add_argument("--dry-run", action="store_true", help="print the plan, write nothing")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)

    try:
        config = packconfig.load(PACK)
        if args.project:
            os.environ["PACK_PROJECT"] = args.project
        name, _ = packconfig.select(config, pack=PACK)
    except packconfig.ConfigError as error:
        print(f"init-docs: {error}", file=sys.stderr)
        return 1

    try:
        project_root = resolve_target(config, name, args.target or None)
    except InitDocsError as error:
        print(f"init-docs: {error}", file=sys.stderr)
        return 1
    entry = (config.get("projects") or {}).get(name)
    if isinstance(entry, dict) and not args.force:
        sidecar_root = str(entry.get("sidecar_root") or "").strip()
        configured_root = entry.get("project_root")
        if sidecar_root and configured_root:
            repo_root = (PACK / str(configured_root)).resolve()
            resolved_target = project_root.resolve()
            inside_repo = (
                resolved_target == repo_root or repo_root in resolved_target.parents
            )
            if inside_repo:
                print(
                    f"init-docs: refused — project '{name}' is in sidecar mode "
                    f"(sidecar_root={sidecar_root}); do not leak AGENTS.md/PROJECT.md "
                    "into the target repo (pass --force to override)",
                    file=sys.stderr,
                )
                return 1
    if not project_root.is_dir():
        print(f"init-docs: project root not found: {project_root}", file=sys.stderr)
        return 1

    try:
        rows = plan(
            project_root,
            project_name=name,
            force=args.force,
            only=tuple(args.only) if args.only else None,
        )
    except InitDocsError as error:
        print(f"init-docs: {error}", file=sys.stderr)
        return 1
    if args.json:
        print(
            json.dumps(
                {
                    "project": name,
                    "target": str(project_root),
                    "dry_run": args.dry_run,
                    "docs": [{k: v for k, v in row.items() if k != "body"} for row in rows],
                },
                indent=2,
            )
        )
    code = write_rows(
        rows, project_root, dry_run=args.dry_run, quiet=args.json
    )
    if code == 0 and not args.json:
        print(
            "\nBoth files belong in git: `git add AGENTS.md PROJECT.md` and review "
            "them like code."
        )
    return code


if __name__ == "__main__":
    raise SystemExit(main())
