"""Git worktree isolation and cleanup for parallel swarm workers."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any


def _run_git(args: list[str], cwd: Path | str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        msg = (proc.stderr or proc.stdout).strip() or f"git {' '.join(args)} failed"
        raise RuntimeError(msg)
    return proc.stdout.strip()


def detect_git_info(cwd: Path | str) -> dict[str, Any]:
    path = Path(cwd).resolve()
    try:
        root = _run_git(["rev-parse", "--show-toplevel"], path)
        common_raw = _run_git(["rev-parse", "--git-common-dir"], path)
        common_dir = (path / common_raw).resolve()
        return {"isGit": True, "root": root, "gitCommonDir": str(common_dir)}
    except RuntimeError:
        return {"isGit": False, "root": str(path), "gitCommonDir": None}


def prepare_workspace(
    *,
    mode: str = "inherit",
    cwd: Path | str | None = None,
    swarm_id: str,
    worker_name: str,
    worktrees_dir: Path | str,
    base_ref: str = "HEAD",
) -> dict[str, Any]:
    base_cwd = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()
    if mode == "inherit":
        git = detect_git_info(base_cwd)
        return {
            "mode": "inherit",
            "cwd": str(base_cwd),
            "repoRoot": git["root"] if git["isGit"] else None,
            "gitCommonDir": git["gitCommonDir"],
            "branch": None,
            "managedWorktree": False,
        }

    if mode not in {"share", "branch"}:
        raise ValueError(
            f'Invalid workspace mode "{mode}". Expected "inherit", "share", or "branch".'
        )

    git = detect_git_info(base_cwd)
    if not git["isGit"]:
        raise RuntimeError(
            f'Workspace mode "{mode}" requires a git repository, but "{base_cwd}" is not inside one.'
        )

    repo_root = Path(git["root"])
    wt_root = Path(worktrees_dir) / swarm_id
    wt_root.mkdir(parents=True, exist_ok=True)
    wt_path = wt_root / worker_name
    branch = f"dsh-swarm/{swarm_id}/{worker_name}"

    if wt_path.exists() or wt_path.is_symlink():
        try:
            _run_git(["worktree", "remove", "--force", str(wt_path)], repo_root)
        except RuntimeError:
            shutil.rmtree(wt_path, ignore_errors=True)

    _run_git(["worktree", "add", "-B", branch, str(wt_path), base_ref], repo_root)

    # Symlink gitignored node_modules so JS tests work without reinstalling or dirtying status.
    src_modules = repo_root / "node_modules"
    dst_modules = wt_path / "node_modules"
    if src_modules.exists() and not dst_modules.exists():
        ignored = subprocess.run(
            ["git", "-C", str(repo_root), "check-ignore", "-q", "node_modules"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if ignored.returncode == 0:
            try:
                os.symlink(src_modules, dst_modules, target_is_directory=True)
                if git["gitCommonDir"]:
                    exclude_dir = Path(git["gitCommonDir"]) / "info"
                    exclude_file = exclude_dir / "exclude"
                    exclude_dir.mkdir(parents=True, exist_ok=True)
                    existing = (
                        exclude_file.read_text(encoding="utf-8")
                        if exclude_file.is_file()
                        else ""
                    )
                    if "node_modules" not in existing.splitlines():
                        prefix = "" if (not existing or existing.endswith("\n")) else "\n"
                        with open(exclude_file, "a", encoding="utf-8") as fh:
                            fh.write(f"{prefix}node_modules\n")
            except OSError:
                pass

    return {
        "mode": mode,
        "cwd": str(wt_path),
        "repoRoot": str(repo_root),
        "gitCommonDir": git["gitCommonDir"],
        "branch": branch,
        "managedWorktree": True,
    }


def cleanup_workspace(worker: dict[str, Any]) -> dict[str, Any]:
    if not worker.get("managedWorktree") or not worker.get("workspacePath"):
        return {"removed": False}
    repo_root = worker.get("repoRoot") or str(Path.cwd())
    wt_path = Path(worker["workspacePath"])
    try:
        if wt_path.exists() or wt_path.is_symlink():
            _run_git(["worktree", "remove", "--force", str(wt_path)], repo_root)
        try:
            _run_git(["worktree", "prune"], repo_root)
        except RuntimeError:
            pass
        return {
            "removed": True,
            "path": str(wt_path),
            "branch": worker.get("branch"),
        }
    except RuntimeError as exc:
        return {"removed": False, "error": str(exc)}
