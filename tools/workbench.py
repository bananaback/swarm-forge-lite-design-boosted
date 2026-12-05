#!/usr/bin/env python3
"""Manage per-agent workbenches under ``<PACK>/tmp/wb/``.

    python3 tools/workbench.py create <wb-id> [--project <p>] [--toolchain <t>]
    python3 tools/workbench.py env <wb-id> [--json | --shell]
    python3 tools/workbench.py status [--json]
    python3 tools/workbench.py clean [<wb-id> | --all]

Supports default ``isolation_mode="shared"`` (folder sandboxes on one shared
checkout) and opt-in ``isolation_mode="worktree"`` (managed git worktree at
``<PACK>/tmp/wb/<wb-id>/repo`` on branch ``swarm/<wb-id>``).
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]
if str(PACK / "tools" / "shared") not in sys.path:
    sys.path.insert(0, str(PACK / "tools" / "shared"))

import packconfig

DEFAULT_MAX_AGENTS = 3
DEFAULT_PYTEST_WORKERS = 3


class WorkbenchError(RuntimeError):
    """Raised when a workbench operation fails validation or preconditions."""


def validate_wb_id(wb_id: str) -> str:
    """Validate a workbench identifier so it cannot escape ``tmp/wb/``."""
    text = wb_id.strip()
    if (
        not text
        or text != wb_id
        or text in {".", ".."}
        or text.startswith(".")
        or "/" in text
        or "\\" in text
        or any(ch.isspace() for ch in text)
    ):
        raise WorkbenchError(f"invalid workbench id {wb_id!r}")
    return text


def wb_root(pack: Path) -> Path:
    """Return the root folder containing all workbenches."""
    return (pack / "tmp" / "wb").resolve()


def wb_dir(pack: Path, wb_id: str) -> Path:
    """Return the directory for one validated workbench."""
    return wb_root(pack) / validate_wb_id(wb_id)


def _isolation_mode(entry: dict) -> str:
    mode = str(entry.get("isolation_mode") or "shared").strip().lower()
    if mode not in {"shared", "worktree"}:
        raise WorkbenchError(
            f"invalid isolation_mode {mode!r}; expected 'shared' or 'worktree'"
        )
    return mode


def _ensure_worktree(base_root: Path, wdir: Path, wb_id: str) -> tuple[Path, str]:
    repo_dir = (wdir / "repo").resolve()
    branch = f"swarm/{wb_id}"
    if repo_dir.is_dir() and (repo_dir / ".git").exists():
        return repo_dir, branch
    if not base_root.is_dir():
        raise WorkbenchError(f"project_root not found for worktree: {base_root}")
    proc = subprocess.run(
        ["git", "-C", str(base_root), "worktree", "add", "-B", branch, str(repo_dir), "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise WorkbenchError(f"failed to create git worktree at {repo_dir}: {detail}")
    return repo_dir, branch


def _cleanup_worktree(wdir: Path) -> None:
    meta_path = wdir / "meta.json"
    if not meta_path.is_file():
        return
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(meta, dict) or meta.get("isolation_mode") != "worktree":
        return
    wt_path = str(meta.get("worktree_path") or "").strip()
    base_root = str(meta.get("base_project_root") or "").strip()
    if wt_path and base_root and Path(base_root).is_dir():
        subprocess.run(
            ["git", "-C", base_root, "worktree", "remove", "--force", wt_path],
            capture_output=True,
            text=True,
            check=False,
        )
        subprocess.run(
            ["git", "-C", base_root, "worktree", "prune"],
            capture_output=True,
            text=True,
            check=False,
        )


def _utc_now() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat()


def _expand_token(text: str, pack: Path, project_root: Path, artifacts: Path) -> str:
    return (
        text.replace("<PACK>", str(pack))
        .replace("<PROJECT>", str(project_root))
        .replace("<ARTIFACTS>", str(artifacts))
    )


def _concurrency_settings(config: dict) -> tuple[int, int]:
    conc = config.get("concurrency") or {}
    max_agents = max(1, int(conc.get("max_agents", DEFAULT_MAX_AGENTS)))
    workers = max(1, int(conc.get("pytest_workers_per_agent", DEFAULT_PYTEST_WORKERS)))
    return max_agents, workers


def _select_project(pack: Path, project: str = "") -> tuple[dict, str, dict, Path]:
    try:
        config = packconfig.load(pack)
    except packconfig.ConfigError as error:
        raise WorkbenchError(str(error)) from error
    projects = config.get("projects") or {}
    if project:
        if project not in projects:
            known = ", ".join(sorted(projects)) or "<none>"
            raise WorkbenchError(f"unknown project {project!r}; known: {known}")
        name = project
    else:
        prior = os.environ.get(config.get("selector_env", "PACK_PROJECT"))
        try:
            name, _ = packconfig.select(config, pack=pack)
        except packconfig.ConfigError as error:
            raise WorkbenchError(str(error)) from error
        finally:
            if prior is None:
                os.environ.pop(config.get("selector_env", "PACK_PROJECT"), None)
    entry = projects[name]
    project_root = (pack / str(entry["project_root"])).resolve()
    return config, name, entry, project_root


def _resolve_toolchain(
    config: dict, entry: dict, requested: str = ""
) -> tuple[str, dict]:
    toolchains = config.get("toolchains") or {}
    if requested:
        tc = toolchains.get(requested)
        if not isinstance(tc, dict):
            known = ", ".join(sorted(toolchains)) or "<none>"
            raise WorkbenchError(f"unknown toolchain {requested!r}; known: {known}")
        return requested, dict(tc)
    configured = str(entry.get("toolchain") or "").strip()
    if configured:
        tc = toolchains.get(configured)
        return configured, dict(tc) if isinstance(tc, dict) else {}
    if isinstance(toolchains.get("default"), dict):
        return "default", dict(toolchains["default"])
    return "default", {}


def _existing_wb_names(pack: Path) -> list[str]:
    root = wb_root(pack)
    if not root.is_dir():
        return []
    return sorted(
        entry.name
        for entry in root.iterdir()
        if entry.is_dir() and not entry.name.startswith(".")
    )


def _active_board_wbs(pack: Path) -> set[str]:
    boards_dir = pack / "local" / "boards"
    if not boards_dir.is_dir():
        return set()
    active: set[str] = set()
    for task_file in boards_dir.glob("*/tasks/*.json"):
        try:
            task = json.loads(task_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(task, dict) or task.get("status") != "in_progress":
            continue
        wb_name = str(task.get("wb") or "").strip()
        if wb_name:
            active.add(wb_name)
        goal_id = task_file.parent.parent.name
        task_id = str(task.get("id") or task_file.stem).strip()
        if task_id:
            active.add(f"{goal_id}-{task_id}")
    return active


def resolve_env_map(
    pack: Path,
    meta: dict,
    *,
    config: dict | None = None,
    base_env: dict[str, str] | None = None,
) -> tuple[dict[str, str], list[str]]:
    """Build resolved environment variables and extra PATH entries for a workbench."""
    wb_id = validate_wb_id(str(meta["wb_id"]))
    wdir = wb_dir(pack, wb_id)
    artifacts = (wdir / "artifacts").resolve()
    scratch = (wdir / "scratch").resolve()
    project_name = str(meta.get("project") or "")
    tc_name = str(meta.get("toolchain") or "")
    workers = str(meta.get("pytest_workers_per_agent", DEFAULT_PYTEST_WORKERS))

    cfg = config
    if cfg is None:
        try:
            cfg = packconfig.load(pack)
        except packconfig.ConfigError:
            cfg = {}
    projects = cfg.get("projects") or {}
    entry = projects.get(project_name, {}) if project_name else {}
    raw_root = entry.get("project_root")
    wt_override = str(meta.get("worktree_path") or "").strip()
    if wt_override:
        project_root = Path(wt_override).resolve()
    else:
        project_root = (pack / str(raw_root)).resolve() if raw_root else pack.resolve()
    toolchains = cfg.get("toolchains") or {}
    tc = toolchains.get(tc_name)
    tc = dict(tc) if isinstance(tc, dict) else {}

    env: dict[str, str] = {
        "SWARM_WB": wb_id,
        "SWARM_ARTIFACTS_DIR": str(artifacts),
    }
    if project_name:
        env["PACK_PROJECT"] = project_name
    if meta.get("isolation_mode") == "worktree" and meta.get("worktree_path"):
        env["SWARM_WORKTREE_PATH"] = str(meta["worktree_path"])
        env["SWARM_WORKTREE_BRANCH"] = str(meta.get("worktree_branch") or "")

    uv_cache = tc.get("uv_cache") or (entry.get("gate_env") or {}).get("UV_CACHE_DIR")
    env["UV_CACHE_DIR"] = (
        _expand_token(str(uv_cache), pack, project_root, artifacts)
        if uv_cache
        else str((pack / "tmp" / "uvcache").resolve())
    )
    env["RUFF_CACHE_DIR"] = str((scratch / ".ruff_cache").resolve())

    raw_extra = tc.get("extra_path") or []
    extra_items = [raw_extra] if isinstance(raw_extra, str) else list(raw_extra)
    extra_paths = [
        _expand_token(str(item), pack, project_root, artifacts)
        for item in extra_items
        if str(item).strip()
    ]
    if extra_paths:
        current_path = (base_env if base_env is not None else os.environ).get(
            "PATH", ""
        )
        env["PATH"] = (
            os.pathsep.join([*extra_paths, current_path])
            if current_path
            else os.pathsep.join(extra_paths)
        )
    if tc.get("cxx"):
        env["CXX"] = _expand_token(str(tc["cxx"]), pack, project_root, artifacts)
    if tc.get("cmake"):
        env["CMAKE"] = _expand_token(str(tc["cmake"]), pack, project_root, artifacts)
    env["SWARM_WORKERS"] = workers
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env, extra_paths


def format_env_shell(env: dict[str, str], extra_paths: list[str]) -> str:
    """Format workbench environment variables as POSIX shell exports."""
    lines: list[str] = []
    for key, value in env.items():
        if key == "PATH" and extra_paths:
            prefix = shlex.quote(os.pathsep.join(extra_paths))
            lines.append(f'export PATH={prefix}:"${{PATH:-}}"')
        else:
            lines.append(f"export {key}={shlex.quote(value)}")
    return "\n".join(lines) + "\n"


def _evict_oldest_inactive(
    pack: Path, existing: list[str], *, needed: int
) -> list[str]:
    """Remove up to *needed* oldest inactive workbenches; raise if blocked."""
    active = _active_board_wbs(pack)
    root = wb_root(pack)
    candidates: list[tuple[str, float, str]] = []
    for name in existing:
        if name in active:
            continue
        wdir = root / name
        created = ""
        meta_path = wdir / "meta.json"
        if meta_path.is_file():
            try:
                loaded = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    created = str(loaded.get("created_at") or "")
            except (OSError, ValueError):
                created = ""
        mtime = wdir.stat().st_mtime if wdir.exists() else 0.0
        candidates.append((created, mtime, name))
    candidates.sort(key=lambda item: (item[0] == "", item[0], item[1], item[2]))
    if len(candidates) < needed:
        raise WorkbenchError(
            f"all {len(existing)} workbenches are active on in_progress board tasks; "
            "complete a task or pass --force"
        )
    evicted: list[str] = []
    for _, _, name in candidates[:needed]:
        _cleanup_worktree(root / name)
        shutil.rmtree(root / name)
        evicted.append(name)
    return evicted


def create_workbench(
    pack: Path,
    wb_id: str,
    *,
    project: str = "",
    toolchain: str = "",
    force: bool = False,
    evict_inactive: bool = False,
) -> dict:
    """Create an isolated workbench directory with ``meta.json`` and ``env.sh``."""
    clean_id = validate_wb_id(wb_id)
    config, project_name, entry, base_project_root = _select_project(pack, project)
    iso_mode = _isolation_mode(entry)
    max_agents, workers = _concurrency_settings(config)
    existing = _existing_wb_names(pack)
    evicted: list[str] = []
    if clean_id not in existing and len(existing) >= max_agents and not force:
        if evict_inactive:
            evicted = _evict_oldest_inactive(
                pack, existing, needed=len(existing) - max_agents + 1
            )
        else:
            active_count = len([n for n in existing if n in _active_board_wbs(pack)])
            inactive_count = len(existing) - active_count
            raise WorkbenchError(
                f"concurrency cap reached ({len(existing)}/{max_agents} workbenches: "
                f"{active_count} active, {inactive_count} inactive); "
                "clean an inactive workbench or pass --evict-inactive"
            )
    tc_name, _ = _resolve_toolchain(config, entry, toolchain)

    wdir = wb_dir(pack, clean_id)
    for sub in ("artifacts/receipts", "build", "scratch"):
        (wdir / sub).mkdir(parents=True, exist_ok=True)

    meta_path = wdir / "meta.json"
    created_at = _utc_now()
    if meta_path.is_file():
        try:
            old_meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(old_meta, dict) and old_meta.get("created_at"):
                created_at = str(old_meta["created_at"])
        except (OSError, ValueError):
            pass

    worktree_path = ""
    worktree_branch = ""
    if iso_mode == "worktree":
        wt_dir, wt_branch = _ensure_worktree(base_project_root, wdir, clean_id)
        worktree_path = str(wt_dir)
        worktree_branch = wt_branch

    meta = {
        "wb_id": clean_id,
        "project": project_name,
        "toolchain": tc_name,
        "isolation_mode": iso_mode,
        "created_at": created_at,
        "max_agents": max_agents,
        "pytest_workers_per_agent": workers,
    }
    if worktree_path:
        meta["worktree_path"] = worktree_path
        meta["worktree_branch"] = worktree_branch
        meta["base_project_root"] = str(base_project_root)
    meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")

    env, extra_paths = resolve_env_map(pack, meta, config=config)
    env_sh = "#!/usr/bin/env bash\n" + format_env_shell(env, extra_paths)
    env_sh_path = wdir / "env.sh"
    env_sh_path.write_text(env_sh, encoding="utf-8")
    env_sh_path.chmod(0o755)
    return {**meta, "path": str(wdir), "env": env, "evicted": evicted}


def load_meta(pack: Path, wb_id: str) -> dict:
    """Load ``meta.json`` for an existing workbench."""
    wdir = wb_dir(pack, wb_id)
    meta_path = wdir / "meta.json"
    if not wdir.is_dir() or not meta_path.is_file():
        raise WorkbenchError(f"workbench not found: {wb_id}")
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise WorkbenchError(f"cannot read {meta_path}: {error}") from error
    if not isinstance(data, dict):
        raise WorkbenchError(f"{meta_path}: invalid metadata")
    return data


def list_workbenches(pack: Path) -> list[dict]:
    """Return status rows for every workbench under ``tmp/wb/``."""
    root = wb_root(pack)
    if not root.is_dir():
        return []
    active = _active_board_wbs(pack)
    rows: list[dict] = []
    for name in _existing_wb_names(pack):
        wdir = root / name
        meta_path = wdir / "meta.json"
        meta: dict = {}
        if meta_path.is_file():
            try:
                loaded = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    meta = loaded
            except (OSError, ValueError):
                meta = {}
        disk_bytes = sum(
            item.stat().st_size
            for item in wdir.rglob("*")
            if item.is_file() and not item.is_symlink()
        )
        receipts_dir = wdir / "artifacts" / "receipts"
        receipt_count = (
            len(list(receipts_dir.glob("*.json"))) if receipts_dir.is_dir() else 0
        )
        rows.append(
            {
                "wb_id": str(meta.get("wb_id") or name),
                "project": str(meta.get("project") or ""),
                "toolchain": str(meta.get("toolchain") or ""),
                "isolation_mode": str(meta.get("isolation_mode") or "shared"),
                "worktree_path": str(meta.get("worktree_path") or ""),
                "created_at": str(meta.get("created_at") or ""),
                "disk_bytes": disk_bytes,
                "receipt_count": receipt_count,
                "active": name in active,
                "path": str(wdir),
            }
        )
    return rows


def clean_workbenches(
    pack: Path,
    wb_id: str | None = None,
    *,
    clean_all: bool = False,
    force: bool = False,
) -> list[str]:
    """Remove a specific workbench or all inactive workbenches."""
    active = set() if force else _active_board_wbs(pack)
    if wb_id:
        clean_id = validate_wb_id(wb_id)
        wdir = wb_dir(pack, clean_id)
        if not wdir.is_dir():
            raise WorkbenchError(f"workbench not found: {clean_id}")
        if clean_id in active:
            raise WorkbenchError(
                f"workbench {clean_id!r} is active on a board task; pass --force to remove"
            )
        _cleanup_worktree(wdir)
        shutil.rmtree(wdir)
        return [clean_id]
    if clean_all:
        root = wb_root(pack)
        if not root.is_dir():
            return []
        removed: list[str] = []
        for name in _existing_wb_names(pack):
            if name in active:
                continue
            _cleanup_worktree(root / name)
            shutil.rmtree(root / name)
            removed.append(name)
        return removed
    raise WorkbenchError("specify <wb-id> or --all")


def _human_size(num_bytes: int) -> str:
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024.0 or unit == "GB":
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{num_bytes} B"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="workbench.py",
        description="Manage per-agent workbenches under tmp/wb/ (shared or opt-in worktree).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_create = sub.add_parser("create", help="create an isolated workbench folder")
    p_create.add_argument("wb_id", help="workbench identifier (e.g. T01 or goal-T01)")
    p_create.add_argument(
        "--project", default="", help="project name; default: selected"
    )
    p_create.add_argument("--toolchain", default="", help="toolchain name override")
    p_create.add_argument(
        "--force", action="store_true", help="bypass concurrency cap check"
    )
    p_create.add_argument(
        "--evict-inactive",
        action="store_true",
        help="evict oldest inactive workbench when at concurrency cap",
    )
    p_create.add_argument("--json", action="store_true", help="output JSON")

    p_env = sub.add_parser("env", help="print resolved workbench environment")
    p_env.add_argument("wb_id", help="workbench identifier")
    mode = p_env.add_mutually_exclusive_group()
    mode.add_argument("--json", action="store_true", help="print environment as JSON")
    mode.add_argument(
        "--shell", action="store_true", help="print POSIX shell exports (default)"
    )

    p_status = sub.add_parser("status", help="list existing workbenches")
    p_status.add_argument("--json", action="store_true", help="output JSON")

    p_clean = sub.add_parser(
        "clean", help="remove one workbench or all inactive workbenches"
    )
    p_clean.add_argument("wb_id", nargs="?", default="", help="workbench identifier")
    p_clean.add_argument(
        "--all", action="store_true", help="remove all inactive workbenches"
    )
    p_clean.add_argument(
        "--force", action="store_true", help="remove even if bound to an active task"
    )
    p_clean.add_argument("--json", action="store_true", help="output JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "create":
            result = create_workbench(
                PACK,
                args.wb_id,
                project=args.project,
                toolchain=args.toolchain,
                force=args.force,
                evict_inactive=args.evict_inactive,
            )
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                print(
                    f"workbench {result['wb_id']} ready: {result['path']} "
                    f"(project={result['project']}, mode={result['isolation_mode']}, "
                    f"toolchain={result['toolchain']}, workers={result['pytest_workers_per_agent']})"
                )
            return 0

        if args.command == "env":
            meta = load_meta(PACK, args.wb_id)
            env, extra_paths = resolve_env_map(PACK, meta)
            if args.json:
                print(json.dumps(env, indent=2))
            else:
                print(format_env_shell(env, extra_paths), end="")
            return 0

        if args.command == "status":
            rows = list_workbenches(PACK)
            if args.json:
                print(json.dumps(rows, indent=2))
                return 0
            if not rows:
                print("No workbenches.")
                return 0
            print("| WB | Project | Mode | Toolchain | Size | Receipts | Active |")
            print("|---|---|---|---|---|---|---|")
            for row in rows:
                print(
                    f"| {row['wb_id']} | {row['project'] or '-'} | {row['isolation_mode']} | "
                    f"{row['toolchain'] or '-'} | {_human_size(row['disk_bytes'])} | "
                    f"{row['receipt_count']} | {'yes' if row['active'] else 'no'} |"
                )
            return 0

        if args.command == "clean":
            removed = clean_workbenches(
                PACK,
                args.wb_id or None,
                clean_all=args.all,
                force=args.force,
            )
            if args.json:
                print(json.dumps({"removed": removed}, indent=2))
            elif removed:
                print(f"removed: {', '.join(removed)}")
            else:
                print("clean: no inactive workbenches to remove")
            return 0
    except WorkbenchError as error:
        print(f"workbench: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
