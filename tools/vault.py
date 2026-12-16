#!/usr/bin/env python3
"""Self-contained sidecar vault CLI for SwarmForge Lite.

    python3 tools/vault.py init <project> [--path <dir>] [--git] [--dry-run] [--json]
    python3 tools/vault.py status [--project <p>] [--json]
    python3 tools/vault.py audit [--project <p>] [--json]

A sidecar vault is the project's design, specs, features, and acceptance runner
living *outside* the target application repository, under
``<pack>/local/vault/<project>`` (or an explicit ``sidecar_root``).  The target
checkout stays a pure application repo: no ``design/``, ``docs/specs/``,
``AGENTS.md``, or ``.swarmforge.json`` could ever leak into it because every
scaffold write is rooted at the vault directory.

``audit_repo_zero_leak`` proves that invariant against both tracked files and
working-tree dirty/untracked files, so a stray sidecar artifact in the app repo
fails loudly before it gets committed.

Pure Python 3.11+ stdlib only.
"""

from __future__ import annotations

import argparse
import inspect
import json
import os
import subprocess
import sys
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]
if str(PACK / "tools" / "shared") not in sys.path:
    sys.path.insert(0, str(PACK / "tools" / "shared"))

import packconfig

DESIGN_FILES = ("overlay.json", "runtime.json", "policy.json")
DEFAULT_SIDECAR_FORBIDDEN_PATHS = (
    "design/",
    "docs/specs/",
    "tests/features/",
    "AGENTS.md",
    "PROJECT.md",
    ".swarmforge.json",
    ".swarmforge/",
)
_WALK_SKIP_DIRS = frozenset({".git", ".venv", "__pycache__", "node_modules"})

_DESIGN_STUBS = {
    "overlay.json": {
        "nodes": [],
        "edges": [],
        "annotations": {},
    },
    "runtime.json": {
        "title": "<project> — runtime architecture",
        "canvas": [1200, 700],
        "zones": [],
        "nodes": [],
        "edges": [],
    },
    "policy.json": {
        "title": "<project>",
        "root": "app",
        "prefix": "",
        "order": [],
        "levels": [],
        "foreign": [],
        "edge_kinds": {},
        "omit": [],
        "proposals": [],
    },
}

_ACCEPTANCE_TEMPLATE = '''#!/usr/bin/env python3
"""Standalone sidecar acceptance runner (stdlib only).

Run inside a sidecar vault or with ``SWARM_SIDECAR_ROOT`` pointing at it:

- prepends ``SWARM_WORKDIR`` (an active worktree) to ``sys.path`` so tests
  exercise the worktree rather than the main checkout;
- discovers ``*.feature`` files under ``<sidecar>/features``;
- writes its report under ``SWARM_ARTIFACTS_DIR`` (default: ``<sidecar>/tmp``),
  never into the target application repository.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def _prepend(path: str) -> None:
    if path and path not in sys.path:
        sys.path.insert(0, path)


WORKDIR = os.environ.get("SWARM_WORKDIR", "").strip()
WORKDIR_PATH = str(Path(WORKDIR).expanduser().resolve()) if WORKDIR else ""
if WORKDIR_PATH:
    _prepend(WORKDIR_PATH)

HERE = Path(__file__).resolve().parent
SIDECAR_ROOT = Path(
    os.environ.get("SWARM_SIDECAR_ROOT", "").strip() or HERE.parent
).expanduser().resolve()
FEATURES_DIR = SIDECAR_ROOT / "features"
ARTIFACTS_DIR = Path(
    os.environ.get("SWARM_ARTIFACTS_DIR", "").strip() or (HERE.parent / "tmp")
).expanduser().resolve()


def discover_features() -> list[Path]:
    if not FEATURES_DIR.is_dir():
        return []
    return sorted(FEATURES_DIR.rglob("*.feature"))


def select_features(features: list[Path], tag: str) -> list[Path]:
    if not tag:
        return list(features)
    needle = tag if tag.startswith("@") else "@" + tag
    selected: list[Path] = []
    for item in features:
        try:
            text = item.read_text(encoding="utf-8")
        except OSError:
            continue
        if needle in text:
            selected.append(item)
    return selected


def main() -> int:
    tag = os.environ.get("SWARM_ACCEPTANCE_TAG", "").strip()
    raw_workers = os.environ.get("SWARM_WORKERS", "").strip()
    try:
        workers = max(1, int(raw_workers)) if raw_workers else 1
    except ValueError:
        workers = 1

    features = discover_features()
    selected = select_features(features, tag)
    ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    report = {
        "ok": True,
        "workdir": WORKDIR_PATH,
        "workdir_prepended": bool(WORKDIR_PATH and WORKDIR_PATH in sys.path),
        "sidecar_root": str(SIDECAR_ROOT),
        "artifacts_dir": str(ARTIFACTS_DIR),
        "workers": workers,
        "acceptance_tag": tag,
        "features_dir": str(FEATURES_DIR),
        "features": [
            path.relative_to(FEATURES_DIR).as_posix() for path in features
        ],
        "selected_features": [
            path.relative_to(FEATURES_DIR).as_posix() for path in selected
        ],
    }
    report_path = ARTIFACTS_DIR / "acceptance_report.json"
    report_path.write_text(json.dumps(report, indent=2) + "\\n", encoding="utf-8")
    print(
        f"acceptance: {len(features)} feature file(s) discovered, "
        f"{len(selected)} selected (workers={workers}, tag={tag or '-'}) "
        f"-> {report_path}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


class VaultError(RuntimeError):
    """Raised when a sidecar vault path or scaffold is invalid."""


def _validate_project_name(project_name: str) -> str:
    name = project_name if isinstance(project_name, str) else ""
    if not name:
        raise VaultError("project name must be non-empty")
    if any(ch.isspace() for ch in name):
        raise VaultError(f"project name {project_name!r} must not contain whitespace")
    if "/" in name or "\\" in name:
        raise VaultError(f"project name {project_name!r} must not contain path separators")
    if ".." in name:
        raise VaultError(f"project name {project_name!r} must not contain '..'")
    if name.startswith("."):
        raise VaultError(f"project name {project_name!r} must not start with '.'")
    return name


def default_vault_path(pack: Path, project_name: str) -> Path:
    """Return the canonical sidecar vault path for one project."""
    name = _validate_project_name(project_name)
    return (Path(pack) / "local" / "vault" / name).resolve()


def _render_design_template(filename: str, raw: str, project_name: str) -> str:
    rendered = raw.replace("<project>", project_name)
    try:
        data = json.loads(rendered)
    except ValueError as error:
        raise VaultError(f"invalid design template {filename}: {error}") from error
    return json.dumps(data, indent=2) + "\n"


def _design_body(pack: Path, filename: str, project_name: str) -> str:
    source = Path(pack) / "examples" / "design" / filename
    if source.is_file():
        raw = source.read_text(encoding="utf-8")
        return _render_design_template(filename, raw, project_name)
    stub = json.loads(json.dumps(_DESIGN_STUBS[filename]))
    if "title" in stub:
        stub["title"] = str(stub["title"]).replace("<project>", project_name)
    return json.dumps(stub, indent=2) + "\n"


def init_vault(
    pack: Path,
    project_name: str,
    *,
    vault_path: Path | None = None,
    init_git: bool = False,
    dry_run: bool = False,
) -> dict:
    """Scaffold a self-contained sidecar vault outside every target repo."""
    name = _validate_project_name(project_name)
    pack = Path(pack).resolve()
    if vault_path is not None:
        vault = Path(vault_path).expanduser().resolve()
    else:
        vault = default_vault_path(pack, name)

    if vault.exists() and not vault.is_dir():
        raise VaultError(f"vault path is not a directory: {vault}")

    created: list[str] = []
    kept: list[str] = []

    def _plan(rel: str, is_dir: bool) -> bool:
        target = vault / rel
        exists = target.is_dir() if is_dir else target.is_file()
        (kept if exists else created).append(rel)
        return not exists

    def _mkdir(rel: str) -> None:
        if dry_run:
            return
        target = vault / rel
        target.mkdir(parents=True, exist_ok=True)

    def _write(rel: str, body: str) -> None:
        if dry_run:
            return
        target = vault / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")

    if not dry_run:
        vault.mkdir(parents=True, exist_ok=True)

    for filename in DESIGN_FILES:
        rel = f"design/{filename}"
        if _plan(rel, is_dir=False):
            _write(rel, _design_body(pack, filename, name))

    for rel in ("docs/specs", "features"):
        if _plan(rel, is_dir=True):
            _mkdir(rel)

    acceptance_rel = "acceptance/run_acceptance.py"
    if _plan(acceptance_rel, is_dir=False):
        _write(acceptance_rel, _ACCEPTANCE_TEMPLATE)

    git_initialized = (vault / ".git").exists()
    if init_git and not dry_run and not git_initialized:
        try:
            result = subprocess.run(
                ["git", "-C", str(vault), "init", "-q"],
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise VaultError(f"git init failed in {vault}: {error}") from error
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise VaultError(f"git init failed in {vault}: {detail}")
        git_initialized = (vault / ".git").exists()

    return {
        "project": name,
        "vault": str(vault),
        "created": created,
        "kept": kept,
        "git_initialized": bool(git_initialized),
        "dry_run": bool(dry_run),
    }


def _local_find_sidecar_leaks(paths, entry: dict) -> list[str]:
    """Fallback leak detector matching the S1 ``packconfig`` helper contract."""
    import fnmatch

    forbidden = entry.get("sidecar_forbidden_paths") or DEFAULT_SIDECAR_FORBIDDEN_PATHS
    if isinstance(forbidden, str):
        forbidden = (forbidden,)
    rules: list[str] = []
    for item in forbidden:
        if isinstance(item, str) and item.strip():
            rules.append(item.strip().replace("\\", "/"))
    leaks: set[str] = set()
    for raw in paths or []:
        path = str(raw).replace("\\", "/")
        while path.startswith("./"):
            path = path[2:]
        if path.endswith(".feature"):
            leaks.add(path)
        for rule in rules:
            if any(token in rule for token in "*?["):
                if fnmatch.fnmatch(path, rule) or fnmatch.fnmatch(path, rule.rstrip("/") + "/*"):
                    leaks.add(path)
            elif rule.endswith("/"):
                bare = rule.rstrip("/")
                if path == bare or path.startswith(rule):
                    leaks.add(path)
            elif path == rule or path.startswith(rule + "/"):
                leaks.add(path)
    return sorted(leaks)


def _local_sidecar_dir(pack: Path, project_name: str, entry: dict) -> Path | None:
    raw = str(entry.get("sidecar_root") or "").strip()
    if not raw:
        return None
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = Path(pack) / path
    return path.resolve()


def _invoke_sidecar_dir(helper, pack: Path, project_name: str, entry: dict):
    """Call S1's ``sidecar_dir`` regardless of its parameter order."""
    calls: list[tuple[list, dict]] = []
    try:
        signature = inspect.signature(helper)
    except (TypeError, ValueError):
        signature = None
    if signature is not None:
        args: list = []
        kwargs: dict = {}
        for param in signature.parameters.values():
            if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
                continue
            lname = param.name.lower()
            if "pack" in lname or lname == "root":
                value = pack
            elif "entry" in lname or "config" in lname:
                value = entry
            elif "project" in lname or lname in {"name", "project_name"}:
                value = project_name
            else:
                continue
            if param.kind == param.KEYWORD_ONLY:
                kwargs[param.name] = value
            else:
                args.append(value)
        if args or kwargs:
            calls.append((args, kwargs))
    for argtuple in (
        (pack, project_name, entry),
        (pack, entry, project_name),
        (pack, project_name),
        (pack, entry),
    ):
        calls.append((list(argtuple), {}))
    for args, kwargs in calls:
        try:
            result = helper(*args, **kwargs)
        except Exception:
            continue
        if result is not None:
            return result
    return None


def _resolve_sidecar_root(pack: Path, project_name: str, entry: dict) -> Path | None:
    helper = getattr(packconfig, "sidecar_dir", None)
    if callable(helper):
        result = _invoke_sidecar_dir(helper, pack, project_name, entry)
        if result is not None:
            return Path(result).expanduser().resolve()
    return _local_sidecar_dir(pack, project_name, entry)


def _git(cwd: Path, *args: str):
    try:
        return subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _collect_repo_paths(project_root: Path) -> list[str]:
    """List tracked + dirty/untracked repo paths, or walk a plain directory."""
    top_result = _git(project_root, "rev-parse", "--show-toplevel")
    if top_result is not None and top_result.returncode == 0 and top_result.stdout.strip():
        top = Path(top_result.stdout.strip().splitlines()[0]).resolve()
        candidates: set[str] = set()

        def add_repo_path(raw: str) -> None:
            if not raw:
                return
            candidate = (top / raw)
            try:
                rel = candidate.relative_to(project_root)
            except ValueError:
                try:
                    rel = candidate.resolve().relative_to(project_root)
                except (OSError, ValueError):
                    return
            if rel.parts:
                candidates.add(rel.as_posix())

        tracked = _git(top, "ls-files")
        if tracked is not None and tracked.returncode == 0:
            for line in tracked.stdout.splitlines():
                add_repo_path(line)

        status = _git(top, "status", "--porcelain", "-z", "--untracked-files=all")
        if status is not None and status.returncode == 0:
            chunks = status.stdout.split("\0")
            index = 0
            while index < len(chunks):
                entry = chunks[index]
                index += 1
                if not entry:
                    continue
                if len(entry) < 4:
                    continue
                code = entry[:2]
                raw_path = entry[3:]
                add_repo_path(raw_path)
                if "R" in code or "C" in code:
                    if index < len(chunks):
                        add_repo_path(chunks[index])
                        index += 1
        return sorted(candidates)

    if not project_root.is_dir():
        return []
    paths: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(project_root):
        dirnames[:] = sorted(
            name for name in dirnames if name not in _WALK_SKIP_DIRS
        )
        base = Path(dirpath)
        for filename in sorted(filenames):
            rel = (base / filename).relative_to(project_root)
            paths.add(rel.as_posix())
    return sorted(paths)


def audit_repo_zero_leak(
    pack: Path, *, project: str = "", config: dict | None = None
) -> dict:
    """Verify no sidecar artifact lives inside the target application repo."""
    pack = Path(pack).resolve()
    data = config if config is not None else packconfig.load(pack)
    projects = data.get("projects") or {}
    if project:
        if project not in projects:
            known = ", ".join(sorted(projects)) or "<none configured>"
            raise VaultError(f"unknown project {project!r}; known: {known}")
        proj_name = project
    else:
        proj_name, _ = packconfig.select(data, pack=pack)
    entry = projects.get(proj_name)
    if not isinstance(entry, dict) or not entry.get("project_root"):
        raise VaultError(f"project {proj_name!r} has no project_root in the config")
    raw_root = Path(str(entry["project_root"]))
    project_root = (
        raw_root.resolve()
        if raw_root.is_absolute()
        else (pack / raw_root).resolve()
    )

    paths = _collect_repo_paths(project_root)
    leak_finder = getattr(packconfig, "find_sidecar_leaks", None)
    if not callable(leak_finder):
        leak_finder = _local_find_sidecar_leaks
    try:
        raw_leaks = leak_finder(paths, entry)
    except TypeError:
        raw_leaks = _local_find_sidecar_leaks(paths, entry)
    leaks = list(raw_leaks or [])
    if all(isinstance(item, str) for item in leaks):
        leaks = sorted(set(leaks))

    sidecar_root = _resolve_sidecar_root(pack, proj_name, entry)
    return {
        "ok": len(leaks) == 0,
        "project": proj_name,
        "sidecar": bool(str(entry.get("sidecar_root") or "").strip()),
        "sidecar_root": str(sidecar_root) if sidecar_root else "",
        "project_root": str(project_root),
        "leaks": leaks,
    }


def vault_status(
    pack: Path, *, project: str = "", config: dict | None = None
) -> dict:
    """Report sidecar layout facts and the zero-leak audit for one project."""
    audit = audit_repo_zero_leak(pack, project=project, config=config)
    sidecar_root_text = audit.get("sidecar_root", "")
    vault = Path(sidecar_root_text) if sidecar_root_text else None
    exists = bool(vault is not None and vault.is_dir())

    specs = 0
    features = 0
    design_files: list[str] = []
    has_git = False
    if exists and vault is not None:
        specs_dir = vault / "docs" / "specs"
        if specs_dir.is_dir():
            specs = len(list(specs_dir.glob("*.md")))
        features_dir = vault / "features"
        if features_dir.is_dir():
            features = len(list(features_dir.rglob("*.feature")))
        design_dir = vault / "design"
        if design_dir.is_dir():
            design_files = sorted(
                path.name for path in design_dir.glob("*.json") if path.is_file()
            )
        has_git = (vault / ".git").exists()

    return {
        "project": audit["project"],
        "mode": "sidecar" if audit["sidecar"] else "in-repo",
        "sidecar_root": sidecar_root_text,
        "exists": exists,
        "specs": specs,
        "features": features,
        "design_files": design_files,
        "has_git": has_git,
        "zero_leak": audit["ok"],
        "leaks": audit["leaks"],
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vault",
        description="Manage a self-contained sidecar vault and audit app repos for leaks.",
    )
    sub = parser.add_subparsers(dest="command")

    init_parser = sub.add_parser("init", help="scaffold a sidecar vault")
    init_parser.add_argument("project", help="project name")
    init_parser.add_argument("--path", default="", help="explicit vault directory")
    init_parser.add_argument("--git", action="store_true", help="run git init in the vault")
    init_parser.add_argument(
        "--dry-run", action="store_true", help="print the plan, write nothing"
    )
    init_parser.add_argument("--json", action="store_true", help="machine-readable output")

    status_parser = sub.add_parser("status", help="show sidecar vault status")
    status_parser.add_argument("--project", default="", help="project name; default: selected")
    status_parser.add_argument("--json", action="store_true", help="machine-readable output")

    audit_parser = sub.add_parser("audit", help="audit the app repo for sidecar leaks")
    audit_parser.add_argument("--project", default="", help="project name; default: selected")
    audit_parser.add_argument("--json", action="store_true", help="machine-readable output")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return 0
        return code if isinstance(code, int) else 1
    if not getattr(args, "command", None):
        parser.print_help()
        return 0

    if args.command == "init":
        try:
            result = init_vault(
                PACK,
                args.project,
                vault_path=Path(args.path) if args.path else None,
                init_git=args.git,
                dry_run=args.dry_run,
            )
        except VaultError as error:
            print(f"vault: {error}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            action = "would initialize" if result["dry_run"] else "initialized"
            print(f"{action} vault: {result['vault']}")
            print(f"created: {len(result['created'])}, kept: {len(result['kept'])}")
            for rel in result["created"]:
                print(f"  + {rel}")
            for rel in result["kept"]:
                print(f"  = {rel}")
            if result["git_initialized"]:
                print("git: initialized")
        return 0

    try:
        if args.command == "status":
            result = vault_status(PACK, project=args.project)
            code = 0
        else:
            result = audit_repo_zero_leak(PACK, project=args.project)
            code = 0 if result["ok"] else 1
    except (VaultError, packconfig.ConfigError) as error:
        print(f"vault: {error}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, indent=2))
    elif args.command == "status":
        print(f"project: {result['project']}")
        print(f"mode: {result['mode']}")
        print(f"sidecar_root: {result['sidecar_root'] or '-'}")
        print(f"exists: {result['exists']}")
        print(f"specs: {result['specs']}, features: {result['features']}")
        print(f"design: {', '.join(result['design_files']) or '-'}")
        print(f"git: {'yes' if result['has_git'] else 'no'}")
        print(f"zero_leak: {result['zero_leak']}")
        for leak in result["leaks"]:
            print(f"  leak: {leak}")
    else:
        print(f"project: {result['project']}")
        print(f"zero_leak: {result['ok']}")
        for leak in result["leaks"]:
            print(f"  leak: {leak}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
