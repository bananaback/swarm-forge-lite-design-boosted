#!/usr/bin/env python3
"""Speculative batched merge train with delta debugging.

A *staging branch* (``swarm/<goal-id>``) is checked out in its own isolated
integration worktree beside the pack (``<PACK PARENT>/.wt-int-<goal-id>``).
Workers land their commits through that worktree; the main checkout and the
``main`` branch are never touched.

``run_merge_train`` cherry-picks a batch of worker commits onto the staging
branch, then runs the project gate **once** for the whole batch.  If that gate
fails because two individually-green commits interact (a *write skew*), a
binary-search delta-debugging pass isolates the first culprit in ``O(log K)``
gate runs, rejects it, and re-applies the remaining commits, repeating until
the maximal green subset is left on the staging branch.  A cherry-pick that
conflicts is aborted, recorded, and skipped without stopping the rest of the
batch.

    python3 tools/integrate.py init <goal-id> [--project <p>] [--base-ref <r>]
    python3 tools/integrate.py commit-wb <wb-id> [--message <m>]
    python3 tools/integrate.py train <goal-id> [--batch-size N] [--gate <g>]
    python3 tools/integrate.py status <goal-id>
    python3 tools/integrate.py clean <goal-id> [--delete-branch]

Every subcommand accepts ``--json``.  ``tools/queue.py`` is imported lazily and
only when ``run_merge_train`` is asked to pull its own items (``items is
None``), so this module imports cleanly in a pack where the queue tool has not
been installed yet.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import importlib.util
import inspect
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

_TOOLS = Path(__file__).resolve().parent
PACK = _TOOLS.parent
for _candidate in (_TOOLS / "shared", _TOOLS):
    if str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

import gate
import packconfig
import preflight
import workbench

GIT_USER_NAME = "SwarmForge"
GIT_USER_EMAIL = "swarm@local"
_CHERRY_PICK_IDENTITY = [
    "-c",
    f"user.name={GIT_USER_NAME}",
    "-c",
    f"user.email={GIT_USER_EMAIL}",
]
MERGE_QUEUE_STATE = "merge_queue"


class IntegrateError(RuntimeError):
    """Raised when an integration operation cannot satisfy its preconditions."""


# ---------------------------------------------------------------------------
# staging branch / worktree names
# ---------------------------------------------------------------------------


def staging_branch_name(goal_id: str) -> str:
    """Return the staging branch name for *goal_id* (validated)."""
    return f"swarm/{workbench.validate_wb_id(goal_id)}"


def integration_wt_dir(pack: Path, goal_id: str) -> Path:
    """Return the isolated integration worktree path for *goal_id*."""
    return workbench.wt_root(Path(pack)) / (
        f".wt-int-{workbench.validate_wb_id(goal_id)}"
    )


# ---------------------------------------------------------------------------
# small git helpers
# ---------------------------------------------------------------------------


def _resolve_project(pack: Path, project: str = ""):
    """Return ``(project_name, entry, project_root, git_root)`` for *project*."""
    _config, project_name, entry, project_root = workbench._select_project(
        Path(pack), project
    )
    git_root = workbench.find_git_root(project_root)
    return project_name, entry, project_root, git_root


def _head_sha(path: Path) -> str:
    result = workbench._git(["rev-parse", "HEAD"], Path(path))
    if result.returncode != 0:
        return ""
    return result.stdout.strip()


def _branch_sha(git_root: Path, branch: str) -> str:
    result = workbench._git(
        ["rev-parse", "--verify", f"refs/heads/{branch}"], Path(git_root)
    )
    if result.returncode != 0:
        return ""
    return result.stdout.strip()


def _is_worktree_on_branch(wt_path: Path, branch: str) -> bool:
    if not wt_path.is_dir():
        return False
    inside = workbench._git(["rev-parse", "--is-inside-work-tree"], wt_path)
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        return False
    current = workbench._git(["symbolic-ref", "--short", "HEAD"], wt_path)
    return current.returncode == 0 and current.stdout.strip() == branch


def _remove_worktree(git_root: Path, wt_path: Path) -> None:
    """Best-effort removal of *wt_path* from *git_root*'s worktree list."""
    if wt_path.exists():
        workbench._git(["worktree", "remove", "--force", str(wt_path)], git_root)
        if wt_path.exists():
            shutil.rmtree(wt_path, ignore_errors=True)
    workbench._git(["worktree", "prune"], git_root)


def _reset_to(wt_path: Path, target: str) -> None:
    """Reset the attached staging worktree cleanly to *target*."""
    reset = workbench._git(["reset", "--hard", target], wt_path)
    if reset.returncode != 0:
        raise IntegrateError(
            f"git reset --hard {target} failed in {wt_path}: "
            f"{workbench._git_failure(reset)}"
        )
    clean = workbench._git(["clean", "-fd"], wt_path)
    if clean.returncode != 0:
        raise IntegrateError(
            f"git clean -fd failed in {wt_path}: {workbench._git_failure(clean)}"
        )


def _reset_to_branch(wt_path: Path, branch: str) -> str:
    checkout = workbench._git(["checkout", branch], wt_path)
    if checkout.returncode != 0:
        raise IntegrateError(
            f"git checkout {branch} failed in {wt_path}: "
            f"{workbench._git_failure(checkout)}"
        )
    reset = workbench._git(["reset", "--hard", branch], wt_path)
    if reset.returncode != 0:
        raise IntegrateError(
            f"git reset --hard {branch} failed in {wt_path}: "
            f"{workbench._git_failure(reset)}"
        )
    clean = workbench._git(["clean", "-fd"], wt_path)
    if clean.returncode != 0:
        raise IntegrateError(
            f"git clean -fd failed in {wt_path}: {workbench._git_failure(clean)}"
        )
    head = _head_sha(wt_path)
    if not head:
        raise IntegrateError(f"cannot resolve HEAD in {wt_path}")
    return head


def _cherry_pick(wt_path: Path, sha: str):
    return workbench._git([*_CHERRY_PICK_IDENTITY, "cherry-pick", sha], wt_path)


def _conflicted_files(wt_path: Path) -> list[str]:
    result = workbench._git(
        ["diff", "--name-only", "--diff-filter=U"], wt_path
    )
    if result.returncode != 0:
        return []
    return sorted(line.strip() for line in result.stdout.splitlines() if line.strip())


def _abort_cherry_pick(wt_path: Path) -> None:
    abort = workbench._git(["cherry-pick", "--abort"], wt_path)
    if abort.returncode != 0:
        workbench._git(["reset", "--hard", "HEAD"], wt_path)
    workbench._git(["clean", "-fd"], wt_path)


# ---------------------------------------------------------------------------
# init / status / clean staging
# ---------------------------------------------------------------------------


def init_staging(
    pack: Path,
    goal_id: str,
    *,
    project: str = "",
    base_ref: str = "HEAD",
) -> dict:
    """Create (or reuse) the staging branch and its isolated worktree."""
    pack = Path(pack)
    clean_id = workbench.validate_wb_id(goal_id)
    branch = staging_branch_name(clean_id)
    project_name, _entry, _project_root, git_root = _resolve_project(pack, project)
    base_sha = workbench.resolve_base_ref(git_root, base_ref)
    wt_path = integration_wt_dir(pack, clean_id)

    with workbench._git_lock(pack):
        if not _branch_sha(git_root, branch):
            created = workbench._git(["branch", branch, base_sha], git_root)
            if created.returncode != 0:
                raise IntegrateError(
                    f"cannot create staging branch {branch}: "
                    f"{workbench._git_failure(created)}"
                )
        if not _is_worktree_on_branch(wt_path, branch):
            if wt_path.exists():
                _remove_worktree(git_root, wt_path)
            try:
                wt_path.parent.mkdir(parents=True, exist_ok=True)
            except OSError as error:
                raise IntegrateError(
                    f"cannot create integration worktree root {wt_path.parent}: {error}"
                ) from error
            added = workbench._git(
                ["worktree", "add", str(wt_path), branch], git_root
            )
            if added.returncode != 0:
                shutil.rmtree(wt_path, ignore_errors=True)
                workbench._git(["worktree", "prune"], git_root)
                raise IntegrateError(
                    f"git worktree add failed for {wt_path}: "
                    f"{workbench._git_failure(added)}"
                )
        head = _head_sha(wt_path)
        if not head:
            raise IntegrateError(
                f"staging worktree {wt_path} was created but HEAD is unreadable"
            )

    return {
        "goal_id": clean_id,
        "branch": branch,
        "base_sha": base_sha,
        "head_sha": head,
        "worktree_path": str(wt_path),
        "project": project_name,
    }


def staging_status(
    pack: Path,
    goal_id: str,
    *,
    project: str = "",
    base_ref: str = "HEAD",
) -> dict:
    """Describe the staging branch, its worktree and commits ahead of base."""
    pack = Path(pack)
    clean_id = workbench.validate_wb_id(goal_id)
    branch = staging_branch_name(clean_id)
    _project_name, _entry, _project_root, git_root = _resolve_project(pack, project)
    base_sha = workbench.resolve_base_ref(git_root, base_ref)
    wt_path = integration_wt_dir(pack, clean_id)
    head_sha = _branch_sha(git_root, branch)
    exists = bool(head_sha)
    commits_ahead = 0
    if exists:
        count = workbench._git(
            ["rev-list", "--count", f"{base_sha}..{branch}"], git_root
        )
        if count.returncode == 0 and count.stdout.strip().lstrip("-").isdigit():
            commits_ahead = int(count.stdout.strip())
    wt_exists = wt_path.is_dir()
    return {
        "goal_id": clean_id,
        "branch": branch,
        "exists": exists,
        "branch_exists": exists,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "commits_ahead": commits_ahead,
        "worktree_path": str(wt_path) if wt_exists else "",
        "worktree_exists": wt_exists,
    }


def clean_staging(
    pack: Path,
    goal_id: str,
    *,
    project: str = "",
    delete_branch: bool = False,
) -> dict:
    """Remove the staging worktree and optionally delete its branch."""
    pack = Path(pack)
    clean_id = workbench.validate_wb_id(goal_id)
    branch = staging_branch_name(clean_id)
    _project_name, _entry, _project_root, git_root = _resolve_project(pack, project)
    wt_path = integration_wt_dir(pack, clean_id)
    worktree_existed = wt_path.exists()
    branch_existed = bool(_branch_sha(git_root, branch))
    with workbench._git_lock(pack):
        _remove_worktree(git_root, wt_path)
        worktree_removed = worktree_existed and not wt_path.exists()
        branch_deleted = False
        if delete_branch and branch_existed:
            deleted = workbench._git(["branch", "-D", branch], git_root)
            if deleted.returncode != 0:
                raise IntegrateError(
                    f"cannot delete staging branch {branch}: "
                    f"{workbench._git_failure(deleted)}"
                )
            branch_deleted = not _branch_sha(git_root, branch)
    return {
        "goal_id": clean_id,
        "branch": branch,
        "worktree_path": str(wt_path),
        "worktree_removed": worktree_removed,
        "branch_deleted": branch_deleted,
    }


# ---------------------------------------------------------------------------
# commit a workbench's isolated changes
# ---------------------------------------------------------------------------


def _status_paths(wt_path: Path) -> list[str]:
    result = workbench._git(["status", "--porcelain", "-uall"], wt_path)
    if result.returncode != 0:
        raise IntegrateError(
            f"git status failed in {wt_path}: {workbench._git_failure(result)}"
        )
    paths: list[str] = []
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        raw = line[3:].strip()
        if " -> " in raw:
            raw = raw.split(" -> ", 1)[1].strip()
        raw = raw.strip('"')
        if raw:
            paths.append(raw)
    return sorted(dict.fromkeys(paths))


def _protected_prefixes(entry: dict) -> list[str]:
    configured = entry.get("protected_paths")
    if isinstance(configured, list):
        return [str(item) for item in configured if str(item).strip()]
    return list(preflight.DEFAULT_PROTECTED_PATHS)


SIDECAR_FORBIDDEN_PATHS = (
    "design/",
    "docs/specs/",
    "tests/features/",
    "AGENTS.md",
    "PROJECT.md",
    ".swarmforge.json",
    ".swarmforge/",
)


def _sidecar_forbidden_paths(entry: dict) -> list[str]:
    configured = entry.get("sidecar_forbidden_paths")
    if isinstance(configured, (list, tuple)):
        return [str(item) for item in configured if str(item).strip()]
    return list(SIDECAR_FORBIDDEN_PATHS)


def _within(path: str, prefixes: list[str]) -> bool:
    cleaned = path.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    for prefix in prefixes:
        candidate = str(prefix).replace("\\", "/").strip()
        if candidate in {".", ""}:
            return True
        candidate = candidate.rstrip("/")
        if cleaned == candidate or cleaned.startswith(f"{candidate}/"):
            return True
    return False


def _is_sidecar_leak(path: str, patterns: list[str]) -> bool:
    cleaned = path.replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if cleaned.lower().endswith(".feature"):
        return True
    if _within(cleaned, patterns):
        return True
    for pattern in patterns:
        candidate = str(pattern).replace("\\", "/").strip()
        if any(ch in candidate for ch in "*?["):
            if fnmatch.fnmatchcase(cleaned, candidate):
                return True
            if fnmatch.fnmatchcase(cleaned.rsplit("/", 1)[-1], candidate):
                return True
    return False


def _verify_receipt(pack: Path, wb_id: str, name: str, wt_path: Path) -> None:
    receipt_path = (
        workbench.wb_dir(pack, wb_id) / "gates" / "receipts" / f"{name}.json"
    )
    if not receipt_path.is_file():
        raise IntegrateError(f"receipt not found: {receipt_path}")
    try:
        data = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise IntegrateError(f"cannot read receipt {receipt_path}: {error}") from error
    if not isinstance(data, dict):
        raise IntegrateError(f"receipt {name!r} is not a JSON object")
    if data.get("passed") is not True:
        raise IntegrateError(f"receipt {name!r} did not pass")
    current = gate.compute_tree_hash(wt_path)
    recorded = str(data.get("tree_hash") or "")
    if not recorded:
        raise IntegrateError(
            f"receipt {name!r} has no tree_hash: it cannot be matched to the "
            "current worktree"
        )
    if recorded != current:
        raise IntegrateError(
            f"receipt {name!r} is stale: recorded tree_hash {recorded} does not "
            f"match current worktree tree_hash {current}"
        )


def _git_identity_args(wt_path: Path) -> list[str]:
    args: list[str] = []
    name = workbench._git(["config", "user.name"], wt_path)
    if name.returncode != 0 or not name.stdout.strip():
        args.extend(["-c", f"user.name={GIT_USER_NAME}"])
    email = workbench._git(["config", "user.email"], wt_path)
    if email.returncode != 0 or not email.stdout.strip():
        args.extend(["-c", f"user.email={GIT_USER_EMAIL}"])
    return args


def commit_workbench(
    pack: Path,
    wb_id: str,
    *,
    message: str = "",
    require_receipt: str = "",
    clean_wb: bool = False,
    check_protected: bool = True,
) -> dict:
    """Commit the changes made in a workbench's isolated worktree."""
    pack = Path(pack)
    meta = workbench.load_meta(pack, wb_id)
    raw_wt = str(meta.get("worktree_path") or "").strip()
    if not raw_wt:
        raise IntegrateError(
            f"workbench {wb_id!r} has no worktree_path; create it with --worktree"
        )
    wt_path = Path(raw_wt).expanduser()
    if not wt_path.is_absolute():
        wt_path = (workbench.wb_dir(pack, wb_id) / wt_path).resolve()
    if not wt_path.is_dir():
        raise IntegrateError(f"workbench worktree not found: {wt_path}")

    changed = _status_paths(wt_path)
    project_name = str(meta.get("project") or "")
    _config, _resolved, entry, project_root = workbench._select_project(
        pack, project_name
    )
    if check_protected:
        protected = _protected_prefixes(entry)
        git_root = workbench.find_git_root(project_root)
        try:
            rel = project_root.resolve().relative_to(git_root.resolve()).as_posix()
        except ValueError:
            rel = ""
        prefix = "" if rel == "." else rel
        sidecar_root = str(entry.get("sidecar_root") or "").strip()
        sidecar_patterns = _sidecar_forbidden_paths(entry) if sidecar_root else []
        matched: list[str] = []
        for path in changed:
            candidates = [path]
            if prefix and path.startswith(f"{prefix}/"):
                candidates.append(path[len(prefix) + 1 :])
            if sidecar_root:
                hit = any(
                    _is_sidecar_leak(candidate, sidecar_patterns)
                    for candidate in candidates
                )
            else:
                hit = any(_within(candidate, protected) for candidate in candidates)
            if hit:
                matched.append(path)
        if matched:
            if sidecar_root:
                raise IntegrateError(
                    "sidecar zero-leak policy violation: refusing to commit "
                    "leaked file(s): "
                    + ", ".join(sorted(set(matched)))
                    + " — specs/design/features live in sidecar_root, never in "
                    "project_root"
                )
            raise IntegrateError(
                "refusing to commit protected path(s): " + ", ".join(sorted(set(matched)))
            )
    if require_receipt:
        _verify_receipt(pack, wb_id, require_receipt, wt_path)

    if not changed:
        sha = _head_sha(wt_path)
        if not sha:
            raise IntegrateError(f"cannot resolve HEAD in {wt_path}")
        if clean_wb:
            workbench.clean_workbenches(pack, wb_id)
        return {
            "wb_id": wb_id,
            "commit_sha": sha,
            "committed": False,
            "changed_files": [],
            "cleaned": bool(clean_wb),
        }

    staged = workbench._git(["add", "-A"], wt_path)
    if staged.returncode != 0:
        raise IntegrateError(
            f"git add -A failed in {wt_path}: {workbench._git_failure(staged)}"
        )
    commit_message = message.strip() or f"workbench {wb_id}: commit changes"
    commit = workbench._git(
        [*_git_identity_args(wt_path), "commit", "-m", commit_message], wt_path
    )
    if commit.returncode != 0:
        raise IntegrateError(
            f"git commit failed in {wt_path}: {workbench._git_failure(commit)}"
        )
    sha = _head_sha(wt_path)
    if not sha:
        raise IntegrateError(f"cannot resolve HEAD in {wt_path} after commit")
    if clean_wb:
        workbench.clean_workbenches(pack, wb_id)
    return {
        "wb_id": wb_id,
        "commit_sha": sha,
        "committed": True,
        "changed_files": changed,
        "cleaned": bool(clean_wb),
    }


# ---------------------------------------------------------------------------
# merge train + delta debugging
# ---------------------------------------------------------------------------


def _load_queue_tool(pack: Path | None = None):
    """Lazily load ``tools/task_queue.py``."""
    existing = sys.modules.get("task_queue")
    if existing is not None and hasattr(existing, "list_state"):
        return existing
    candidates = [_TOOLS / "task_queue.py"]
    if pack is not None:
        candidates.append(Path(pack) / "tools" / "task_queue.py")
    for queue_path in candidates:
        if not queue_path.is_file():
            continue
        digest = hashlib.sha256(
            str(queue_path.resolve()).encode("utf-8")
        ).hexdigest()[:12]
        name = f"_swarmforge_queue_tool_{digest}"
        cached = sys.modules.get(name)
        if cached is not None:
            return cached
        spec = importlib.util.spec_from_file_location(name, queue_path)
        if spec is not None and spec.loader is not None:
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            spec.loader.exec_module(module)
            return module
    try:
        import task_queue as queue_tool
    except ImportError as error:
        raise IntegrateError(
            "tools/task_queue.py is required when run_merge_train is called without "
            "explicit items"
        ) from error
    if not hasattr(queue_tool, "list_state"):
        raise IntegrateError(
            "tools/task_queue.py is not available (or does not define list_state); "
            "pass items explicitly or install the task_queue tool"
        )
    return queue_tool


def _item_task_id(item: dict) -> str:
    for key in ("task_id", "id", "wb_id", "task"):
        value = item.get(key)
        if value is not None and str(value).strip():
            return str(value)
    return ""


def _entry_parts(entry) -> tuple[dict, str]:
    if isinstance(entry, tuple) and len(entry) == 2:
        item, sha = entry
        return dict(item), str(sha or "")
    if isinstance(entry, dict):
        return dict(entry), str(entry.get("commit_sha") or entry.get("sha") or "")
    return {"commit_sha": str(entry)}, str(entry)


def _apply_subset(
    wt_path: Path, base_sha: str, entries: list
) -> tuple[list[tuple[dict, str]], list[tuple[dict, list[str], str]]]:
    """Reset to *base_sha* and cherry-pick *entries* in order.

    Returns ``(applied, conflicts)`` where ``applied`` is a list of
    ``(item, new_sha)`` and ``conflicts`` is a list of
    ``(item, conflicted_files, reason)``.
    """
    _reset_to(wt_path, base_sha)
    applied: list[tuple[dict, str]] = []
    conflicts: list[tuple[dict, list[str], str]] = []
    for entry in entries:
        item, fallback_sha = _entry_parts(entry)
        sha = str(item.get("commit_sha") or item.get("sha") or fallback_sha or "")
        if not sha:
            conflicts.append((item, [], "missing commit_sha"))
            continue
        picked = _cherry_pick(wt_path, sha)
        if picked.returncode == 0:
            new_sha = _head_sha(wt_path)
            if not new_sha:
                raise IntegrateError(
                    f"cherry-pick of {sha} succeeded but HEAD is unreadable in {wt_path}"
                )
            applied.append((item, new_sha))
            continue
        files = _conflicted_files(wt_path)
        reason = workbench._git_failure(picked)
        _abort_cherry_pick(wt_path)
        conflicts.append((item, files, reason))
    return applied, conflicts


def _bisect_culprit(
    base_sha: str,
    applied: list,
    wt_path: Path,
    run_gate: Callable[[Path], tuple[int, str]],
    *,
    pack: Path | None = None,
    known_output: str = "",
) -> tuple[int, str]:
    """Find the first failing prefix length-1 index of *applied*.

    The caller has already observed that applying the whole *applied* list
    fails the gate (with *known_output*).  Binary search over prefix lengths
    needs ``O(log K)`` gate runs and leaves the worktree at the minimal failing
    prefix.
    """
    if not applied:
        return -1, known_output
    low, high = 1, len(applied)
    failure_output = known_output
    while low < high:
        mid = (low + high) // 2
        if pack is not None:
            with workbench._git_lock(pack):
                _sub_applied, conflicts = _apply_subset(
                    wt_path, base_sha, applied[:mid]
                )
        else:
            _sub_applied, conflicts = _apply_subset(
                wt_path, base_sha, applied[:mid]
            )
        if conflicts:
            code = 1
            output = conflicts[0][2]
        else:
            code, output = run_gate(wt_path)
            if not isinstance(output, str):
                output = str(output)
        if code != 0:
            high = mid
            failure_output = output
        else:
            low = mid + 1
    return low - 1, failure_output


def _invoke_callback(callback: Callable, *args) -> None:
    """Call *callback* with as many of *args* as its signature accepts."""
    try:
        signature = inspect.signature(callback)
    except (TypeError, ValueError):
        callback(*args)
        return
    parameters = list(signature.parameters.values())
    has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in parameters)
    positional = [
        p
        for p in parameters
        if p.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if has_varargs or len(positional) >= len(args):
        callback(*args)
        return
    callback(*args[: len(positional)])


def _notify_outcomes(
    pack: Path,
    goal_id: str,
    *,
    items_is_none: bool,
    queue_tool,
    landed_entries: list[dict],
    failed_entries: list[dict],
    on_land: Callable | None,
    on_requeue: Callable | None,
) -> None:
    for entry in landed_entries:
        sha = str(entry.get("landed_sha") or entry.get("new_sha") or "")
        if on_land is not None:
            _invoke_callback(on_land, entry, sha)
        elif items_is_none and queue_tool is not None:
            queue_tool.land_task(
                pack, goal_id, _item_task_id(entry), landed_sha=sha
            )
    for entry in failed_entries:
        reason = str(entry.get("reason") or "")
        if on_requeue is not None:
            _invoke_callback(on_requeue, entry, reason)
        elif items_is_none and queue_tool is not None:
            queue_tool.requeue_task(
                pack,
                goal_id,
                _item_task_id(entry),
                reason=reason,
                from_state=MERGE_QUEUE_STATE,
            )


def _normalize_items(raw) -> list[dict]:
    if raw is None:
        return []
    if isinstance(raw, dict):
        for key in ("items", "tasks", "rows", "merge_queue"):
            value = raw.get(key)
            if isinstance(value, list):
                return [dict(item) if isinstance(item, dict) else {"task_id": str(item)} for item in value]
        return []
    return [dict(item) if isinstance(item, dict) else {"task_id": str(item)} for item in raw]


def run_merge_train(
    pack: Path,
    goal_id: str,
    *,
    batch_size: int = 8,
    gate_name: str = "full",
    project: str = "",
    items: list[dict] | None = None,
    gate_runner: Callable[[Path], tuple[int, str]] | None = None,
    dry_run: bool = False,
    on_land: Callable | None = None,
    on_requeue: Callable | None = None,
) -> dict:
    """Cherry-pick a batch onto staging, gate once, and delta-debug failures."""
    pack = Path(pack)
    clean_id = workbench.validate_wb_id(goal_id)
    branch = staging_branch_name(clean_id)
    wt_path = integration_wt_dir(pack, clean_id)
    project_name, _entry, _project_root, _git_root = _resolve_project(pack, project)

    if not _is_worktree_on_branch(wt_path, branch):
        if items is None:
            raise IntegrateError(
                f"staging branch {branch} and integration worktree {wt_path} "
                "are not initialized; run integrate init first"
            )
        init_staging(pack, clean_id, project=project_name)

    queue_tool = None
    if items is None:
        queue_tool = _load_queue_tool(pack)
        raw_items = queue_tool.list_state(pack, clean_id, MERGE_QUEUE_STATE)
        batch = _normalize_items(raw_items)
    else:
        batch = _normalize_items(items)
    if batch_size is not None:
        batch = batch[: max(0, int(batch_size))]

    if not batch:
        with workbench._git_lock(pack):
            head = _head_sha(wt_path)
        return {
            "goal_id": clean_id,
            "branch": branch,
            "head_sha": head,
            "landed": [],
            "conflicts": [],
            "rejected": [],
            "gate_runs": 0,
        }

    conflicts: list[dict] = []
    rejected: list[dict] = []
    gate_runs = 0

    with workbench._git_lock(pack):
        _reset_to_branch(wt_path, branch)
        batch_base = _head_sha(wt_path)
        if not batch_base:
            raise IntegrateError(f"cannot resolve batch base HEAD in {wt_path}")
        applied: list[tuple[dict, str]] = []
        for item in batch:
            sha = str(item.get("commit_sha") or item.get("sha") or "")
            if not sha:
                conflicts.append(
                    {
                        **item,
                        "status": "conflict",
                        "conflicted_files": [],
                        "reason": "missing commit_sha",
                    }
                )
                continue
            picked = _cherry_pick(wt_path, sha)
            if picked.returncode == 0:
                new_sha = _head_sha(wt_path)
                if not new_sha:
                    raise IntegrateError(
                        f"cherry-pick of {sha} succeeded but HEAD is unreadable "
                        f"in {wt_path}"
                    )
                applied.append((item, new_sha))
                continue
            files = _conflicted_files(wt_path)
            reason = workbench._git_failure(picked)
            _abort_cherry_pick(wt_path)
            conflicts.append(
                {
                    **item,
                    "status": "conflict",
                    "conflicted_files": files,
                    "reason": reason,
                }
            )

    if dry_run:
        with workbench._git_lock(pack):
            _reset_to(wt_path, batch_base)
            head = _head_sha(wt_path)
        return {
            "goal_id": clean_id,
            "branch": branch,
            "head_sha": head,
            "landed": [],
            "conflicts": conflicts,
            "rejected": [],
            "gate_runs": 0,
        }

    if not applied:
        head = _head_sha(wt_path)
        _notify_outcomes(
            pack,
            clean_id,
            items_is_none=items is None,
            queue_tool=queue_tool,
            landed_entries=[],
            failed_entries=conflicts,
            on_land=on_land,
            on_requeue=on_requeue,
        )
        return {
            "goal_id": clean_id,
            "branch": branch,
            "head_sha": head,
            "landed": [],
            "conflicts": conflicts,
            "rejected": [],
            "gate_runs": 0,
        }

    def run_gate(path: Path) -> tuple[int, str]:
        nonlocal gate_runs
        gate_runs += 1
        if gate_runner is not None:
            result = gate_runner(path)
            if isinstance(result, tuple) and len(result) == 2:
                return int(result[0]), str(result[1])
            if isinstance(result, int):
                return result, ""
            code, output = result
            return int(code), str(output)
        env = os.environ.copy()
        env["PACK_PROJECT"] = project_name
        env["SWARM_WORKDIR"] = str(path)
        env["SWARM_SWARM_MODE"] = "1"
        command = [
            sys.executable,
            str(pack / "tools" / "gate.py"),
            gate_name,
        ]
        try:
            completed = subprocess.run(
                command,
                cwd=str(path),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError as error:
            return 127, str(error)
        output = (completed.stdout or "") + (completed.stderr or "")
        return completed.returncode, output

    code, output = run_gate(wt_path)
    final_entries: list[tuple[dict, str]] = []
    if code == 0:
        final_entries = applied
    else:
        remaining = applied
        current_output = output
        while remaining:
            bad_idx, bad_output = _bisect_culprit(
                batch_base,
                remaining,
                wt_path,
                run_gate,
                pack=pack,
                known_output=current_output,
            )
            if bad_idx < 0 or bad_idx >= len(remaining):
                # Defensive: no culprit identified; reject the tail commit.
                bad_idx = len(remaining) - 1
                bad_output = current_output
            bad_item, _bad_sha = remaining[bad_idx]
            failure_text = bad_output if bad_output else current_output
            rejected.append(
                {
                    **bad_item,
                    "status": "rejected",
                    "reason": failure_text,
                    "gate_output": failure_text,
                }
            )
            candidate = remaining[:bad_idx] + remaining[bad_idx + 1 :]
            if not candidate:
                with workbench._git_lock(pack):
                    _reset_to(wt_path, batch_base)
                remaining = []
                final_entries = []
                break
            with workbench._git_lock(pack):
                reapplied, reapply_conflicts = _apply_subset(
                    wt_path, batch_base, candidate
                )
            for item, files, reason in reapply_conflicts:
                conflicts.append(
                    {
                        **item,
                        "status": "conflict",
                        "conflicted_files": files,
                        "reason": reason,
                    }
                )
            if not reapplied:
                with workbench._git_lock(pack):
                    _reset_to(wt_path, batch_base)
                remaining = []
                final_entries = []
                break
            next_code, next_output = run_gate(wt_path)
            if next_code == 0:
                final_entries = reapplied
                break
            remaining = reapplied
            current_output = next_output

    head_sha = _head_sha(wt_path)
    landed_entries = [
        {
            **item,
            "status": "landed",
            "new_sha": new_sha,
            "landed_sha": new_sha,
        }
        for item, new_sha in final_entries
    ]
    failed_entries = [*conflicts, *rejected]
    _notify_outcomes(
        pack,
        clean_id,
        items_is_none=items is None,
        queue_tool=queue_tool,
        landed_entries=landed_entries,
        failed_entries=failed_entries,
        on_land=on_land,
        on_requeue=on_requeue,
    )
    return {
        "goal_id": clean_id,
        "branch": branch,
        "head_sha": head_sha,
        "landed": landed_entries,
        "conflicts": conflicts,
        "rejected": rejected,
        "gate_runs": gate_runs,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="integrate.py",
        description=(
            "Speculative batched merge train with delta debugging over an "
            "isolated staging worktree."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="create the staging branch and worktree")
    p_init.add_argument("goal_id", help="goal identifier")
    p_init.add_argument("--project", default="", help="project name; default: selected")
    p_init.add_argument(
        "--base-ref", default="HEAD", help="base commit-ish (default: HEAD)"
    )
    p_init.add_argument("--json", action="store_true", help="output JSON")

    p_commit = sub.add_parser(
        "commit-wb", help="commit changes made in a workbench worktree"
    )
    p_commit.add_argument("wb_id", help="workbench identifier")
    p_commit.add_argument("--message", default="", help="commit message")
    p_commit.add_argument(
        "--require-receipt",
        default="",
        help="gate receipt name that must be passed and match the tree hash",
    )
    p_commit.add_argument(
        "--clean-wb", action="store_true", help="remove the workbench after commit"
    )
    p_commit.add_argument(
        "--no-check-protected",
        action="store_true",
        help="skip protected-path checks",
    )
    p_commit.add_argument("--json", action="store_true", help="output JSON")

    p_train = sub.add_parser(
        "train", help="run the speculative batched merge train"
    )
    p_train.add_argument("goal_id", help="goal identifier")
    p_train.add_argument("--project", default="", help="project name; default: selected")
    p_train.add_argument(
        "--batch-size", type=int, default=8, help="max items per batch (default: 8)"
    )
    p_train.add_argument(
        "--gate", default="full", help="gate name to run (default: full)"
    )
    p_train.add_argument(
        "--dry-run",
        action="store_true",
        help="report conflicts without advancing the staging branch",
    )
    p_train.add_argument("--json", action="store_true", help="output JSON")

    p_status = sub.add_parser("status", help="show staging branch status")
    p_status.add_argument("goal_id", help="goal identifier")
    p_status.add_argument("--project", default="", help="project name; default: selected")
    p_status.add_argument(
        "--base-ref", default="HEAD", help="base commit-ish (default: HEAD)"
    )
    p_status.add_argument("--json", action="store_true", help="output JSON")

    p_clean = sub.add_parser("clean", help="remove the staging worktree/branch")
    p_clean.add_argument("goal_id", help="goal identifier")
    p_clean.add_argument("--project", default="", help="project name; default: selected")
    p_clean.add_argument(
        "--delete-branch",
        action="store_true",
        help="also delete the staging branch",
    )
    p_clean.add_argument("--json", action="store_true", help="output JSON")
    return parser


def _format_integrate_error(goal_id: str, error: BaseException) -> str:
    text = str(error)
    lower = text.lower()
    goal = goal_id or "<goal-id>"
    if (
        "staging" in lower
        or "swarm/" in lower
        or "integration worktree" in lower
        or "not initialized" in lower
    ) and ("not initialized" in lower or "not created" in lower or "not found" in lower or "missing" in lower):
        return packconfig.format_cli_error(
            "integrate",
            text,
            expected="initialized staging branch swarm/<goal-id> and its integration worktree",
            next_cmd=(
                f"python3 tools/sf.py integrate init {goal} --project <p>"
            ),
        )
    if "sidecar" in lower and "leak" in lower:
        return packconfig.format_cli_error(
            "integrate",
            text,
            expected=(
                "no leaked sidecar paths (specs/design/features live in "
                "sidecar_root, never in project_root); run sf vault audit"
            ),
            next_cmd="python3 tools/sf.py vault audit",
        )
    if "protected path" in lower or "write_scope" in lower or "out-of-scope" in lower:
        return packconfig.format_cli_error(
            "integrate",
            text,
            expected=(
                "changes inside write_scope/test_scope (only task-assigned "
                "paths may change); run sf gate verify-task"
            ),
            next_cmd="python3 tools/sf.py gate verify-task",
        )
    if (
        "receipt" in lower
        or "tree_hash" in lower
        or "tree hash" in lower
    ):
        return packconfig.format_cli_error(
            "integrate",
            text,
            expected=(
                "receipt matching current tree_hash (run sf gate verify-task "
                "in the workbench, then re-verify)"
            ),
            next_cmd="python3 tools/sf.py gate verify-task",
        )
    return packconfig.format_cli_error(
        "integrate",
        text,
        expected=(
            "initialized staging branch and valid project/config "
            "for the integration goal"
        ),
        next_cmd=f"python3 tools/sf.py integrate init {goal} --project <p>",
    )


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    goal_id = str(getattr(args, "goal_id", "") or "")
    try:
        if args.command == "init":
            result = init_staging(
                PACK,
                args.goal_id,
                project=args.project,
                base_ref=args.base_ref,
            )
            text = (
                f"staging {result['branch']} at {result['head_sha'][:12]} "
                f"in {result['worktree_path']}"
            )
        elif args.command == "commit-wb":
            result = commit_workbench(
                PACK,
                args.wb_id,
                message=args.message,
                require_receipt=args.require_receipt,
                clean_wb=args.clean_wb,
                check_protected=not args.no_check_protected,
            )
            state = "committed" if result["committed"] else "nothing to commit"
            text = (
                f"{result['wb_id']}: {state} at {result['commit_sha'][:12]} "
                f"({len(result['changed_files'])} file(s))"
            )
        elif args.command == "train":
            result = run_merge_train(
                PACK,
                args.goal_id,
                batch_size=args.batch_size,
                gate_name=args.gate,
                project=args.project,
                dry_run=args.dry_run,
            )
            text = (
                f"train {result['branch']}: head={result['head_sha'][:12]} "
                f"landed={len(result['landed'])} "
                f"conflicts={len(result['conflicts'])} "
                f"rejected={len(result['rejected'])} "
                f"gate_runs={result['gate_runs']}"
            )
        elif args.command == "status":
            result = staging_status(
                PACK,
                args.goal_id,
                project=args.project,
                base_ref=args.base_ref,
            )
            if result["exists"]:
                text = (
                    f"{result['branch']}: head={result['head_sha'][:12]} "
                    f"ahead={result['commits_ahead']} "
                    f"worktree={result['worktree_path'] or '<none>'}"
                )
            else:
                text = f"{result['branch']}: not created"
        elif args.command == "clean":
            result = clean_staging(
                PACK,
                args.goal_id,
                project=args.project,
                delete_branch=args.delete_branch,
            )
            text = (
                f"{result['branch']}: worktree_removed={result['worktree_removed']} "
                f"branch_deleted={result['branch_deleted']}"
            )
        else:  # pragma: no cover - argparse enforces the choices
            parser.error(f"unknown command {args.command!r}")
            return 2
    except Exception as error:  # noqa: BLE001 - CLI never tracebacks
        print(_format_integrate_error(goal_id, error), file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
