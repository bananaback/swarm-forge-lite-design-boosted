#!/usr/bin/env python3
"""POSIX atomic work-stealing DAG queue.

Queue layout under ``<pack>/tmp/queue/<goal_id>/``::

    goal.json
    pending/<task_id>.json
    ready/<task_id>.json
    active/<task_id>.json
    merge_queue/<task_id>.json
    landed/<task_id>.json
    failed/<task_id>.json

Workers race to claim ready tasks with ``os.rename(ready, active)``: the move
is atomic on POSIX, so at most one worker wins a task.  A losing worker gets
``FileNotFoundError`` and simply tries the next candidate.  Every JSON update
is written to a sibling temp file and installed with ``os.replace``, so a
reader never observes a half-written document.

Priority is critical-path first.  A task's critical depth is the length of the
longest chain of tasks downstream of it (a leaf has depth 1, a task whose
dependent has depth ``d`` has depth ``1 + max(d)``).  Claiming the deepest
ready task first keeps workers off the tail of the DAG.

CLI::

    python3 tools/queue.py init <goal_id> [--pack DIR]
    python3 tools/queue.py load <goal_id> <tasks.json|-> [--json]
    python3 tools/queue.py claim <goal_id> [--worker W] [--json]
    python3 tools/queue.py status <goal_id> [--json]
    ...

Pure Python stdlib; POSIX only (relies on atomic ``os.replace`` / ``os.rename``).
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import shutil
import sys
import uuid
from pathlib import Path
from typing import Any

PACK = Path(__file__).resolve().parents[1]
_SHARED = PACK / "tools" / "shared"
if str(_SHARED) not in sys.path:
    sys.path.insert(0, str(_SHARED))

import packconfig

STATES = ("pending", "ready", "active", "merge_queue", "landed", "failed")


class QueueError(RuntimeError):
    """Base class for queue failures."""


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _parse_iso(value: Any) -> datetime.datetime | None:
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        try:
            parsed = datetime.datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed.astimezone(datetime.timezone.utc)


def validate_id(raw: str, label: str = "id") -> str:
    """Validate an identifier that will be used as a path component."""
    if not isinstance(raw, str) or not raw:
        raise QueueError(f"invalid {label}: must be a non-empty string")
    if not raw.strip():
        raise QueueError(f"invalid {label} {raw!r}: whitespace only")
    if any(ch.isspace() for ch in raw):
        raise QueueError(f"invalid {label} {raw!r}: contains whitespace")
    if "/" in raw or "\\" in raw:
        raise QueueError(f"invalid {label} {raw!r}: contains a path separator")
    if ".." in raw:
        raise QueueError(f"invalid {label} {raw!r}: contains '..'")
    if raw.startswith("."):
        raise QueueError(f"invalid {label} {raw!r}: must not start with '.'")
    if "\x00" in raw:
        raise QueueError(f"invalid {label} {raw!r}: contains NUL")
    return raw


def queue_dir(pack: Path, goal_id: str) -> Path:
    goal = validate_id(goal_id, "goal_id")
    return Path(pack) / "tmp" / "queue" / goal


def write_json_atomic(path: Path, data: Any) -> None:
    """Write JSON via a same-directory temp file and an atomic ``os.replace``."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


# Backwards-friendly private alias.
_write_json_atomic = write_json_atomic


def _read_json(path: Path) -> Any:
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def init_queue(
    pack: Path,
    goal_id: str,
    *,
    project: str = "",
    base_ref: str = "HEAD",
    branch: str = "",
) -> dict:
    """Create the queue layout and ``goal.json``; idempotent if it exists."""
    goal = validate_id(goal_id, "goal_id")
    qdir = queue_dir(pack, goal)
    for state in STATES:
        (qdir / state).mkdir(parents=True, exist_ok=True)
    goal_path = qdir / "goal.json"
    if goal_path.is_file():
        try:
            existing = _read_json(goal_path)
        except (OSError, json.JSONDecodeError) as error:
            raise QueueError(f"unreadable goal metadata at {goal_path}: {error}") from error
        if isinstance(existing, dict):
            return existing
        raise QueueError(f"invalid goal metadata at {goal_path}")
    metadata = {
        "goal_id": goal,
        "project": str(project),
        "base_ref": str(base_ref),
        "branch": str(branch),
        "created_at": _now_iso(),
    }
    write_json_atomic(goal_path, metadata)
    return metadata


def compute_critical_depths(tasks_by_id: dict[str, dict]) -> dict[str, int]:
    """Longest downstream dependency chain per task, with cycle detection.

    A leaf (no dependents) has depth 1; a task with dependents has depth
    ``1 + max(depth[dependent])``.  Raises :class:`QueueError` on any cycle.
    Dependencies absent from ``tasks_by_id`` are ignored (not loaded yet).
    """
    if not isinstance(tasks_by_id, dict):
        raise QueueError("tasks_by_id must be a mapping of task_id -> task")

    dependents: dict[str, list[str]] = {str(tid): [] for tid in tasks_by_id}
    for tid, task in tasks_by_id.items():
        key = str(tid)
        if not isinstance(task, dict):
            continue
        raw_deps = task.get("depends_on") or []
        if isinstance(raw_deps, str):
            raw_deps = [raw_deps]
        for dep in raw_deps:
            dep_id = str(dep)
            if dep_id in dependents and key not in dependents[dep_id]:
                dependents[dep_id].append(key)

    # 0/absent = unvisited, 1 = on the DFS stack, 2 = done (depth known)
    color: dict[str, int] = {}
    depth: dict[str, int] = {}

    def visit(tid: str) -> int:
        state = color.get(tid, 0)
        if state == 1:
            raise QueueError(f"dependency cycle detected involving task {tid!r}")
        if state == 2:
            return depth[tid]
        color[tid] = 1
        child_depths = [visit(child) for child in dependents.get(tid, ())]
        depth[tid] = 1 + max(child_depths) if child_depths else 1
        color[tid] = 2
        return depth[tid]

    for tid in list(tasks_by_id):
        visit(str(tid))
    return depth


def _normalize_str_list(value: Any, label: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        values = [value]
    elif isinstance(value, (list, tuple)):
        values = list(value)
    else:
        raise QueueError(f"{label} must be a list of strings")
    result: list[str] = []
    for item in values:
        if not isinstance(item, str):
            raise QueueError(f"{label} must contain strings, got {item!r}")
        result.append(item)
    return result


def _normalize_int(value: Any, default: int, label: str) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        return int(value)
    try:
        return int(value)
    except (TypeError, ValueError) as error:
        raise QueueError(f"{label} must be an integer, got {value!r}") from error


def _all_tasks(pack: Path, goal_id: str) -> dict[str, dict]:
    tasks: dict[str, dict] = {}
    for state in STATES:
        for task in list_state(pack, goal_id, state):
            tid = str(task.get("task_id", ""))
            if tid:
                tasks[tid] = task
    return tasks


def _normalize_task(task: dict, state: str) -> dict:
    if not isinstance(task, dict):
        raise QueueError("task must be a JSON object")
    tid = validate_id(task.get("task_id"), "task_id")  # type: ignore[arg-type]
    depends_on = _normalize_str_list(task.get("depends_on"), "depends_on")
    for dep in depends_on:
        validate_id(dep, "depends_on")
    now = _now_iso()
    record: dict[str, Any] = {
        "task_id": tid,
        "title": str(task.get("title") or ""),
        "description": str(task.get("description") or ""),
        "depends_on": depends_on,
        "priority": _normalize_int(task.get("priority"), 0, "priority"),
        "write_scope": _normalize_str_list(task.get("write_scope"), "write_scope"),
        "test_scope": _normalize_str_list(task.get("test_scope"), "test_scope"),
        "tag": str(task.get("tag") or ""),
        "attempts": _normalize_int(task.get("attempts"), 0, "attempts"),
        "max_attempts": _normalize_int(task.get("max_attempts"), 3, "max_attempts"),
        "status": state,
        "created_at": str(task.get("created_at") or now),
        "wb_id": str(task.get("wb_id") or ""),
        "worker": str(task.get("worker") or ""),
        "claimed_at": str(task.get("claimed_at") or ""),
        "commit_sha": str(task.get("commit_sha") or ""),
        "landed_sha": str(task.get("landed_sha") or ""),
        "last_error": str(task.get("last_error") or ""),
        "report_path": str(task.get("report_path") or ""),
        "completed_at": str(task.get("completed_at") or ""),
        "landed_at": str(task.get("landed_at") or ""),
    }
    if "error_history" in task and isinstance(task["error_history"], list):
        record["error_history"] = list(task["error_history"])
    for key, value in task.items():
        if key not in record:
            record[key] = value
    return record


def add_task(pack: Path, goal_id: str, task: dict) -> dict:
    """Validate, normalize, cycle-check and persist a new task."""
    goal = validate_id(goal_id, "goal_id")
    if not isinstance(task, dict):
        raise QueueError("task must be a JSON object")
    tid = validate_id(task.get("task_id"), "task_id")  # type: ignore[arg-type]

    qdir = queue_dir(pack, goal)
    if not (qdir / "goal.json").is_file():
        init_queue(pack, goal)

    existing = _all_tasks(pack, goal)
    if tid in existing:
        raise QueueError(f"duplicate task_id {tid!r} already exists in queue")

    landed_ids = {t.get("task_id") for t in list_state(pack, goal, "landed")}
    normalized = _normalize_task(task, "pending")
    deps = normalized["depends_on"]
    state = "ready" if all(dep in landed_ids for dep in deps) else "pending"
    normalized["status"] = state

    combined = dict(existing)
    combined[tid] = normalized
    compute_critical_depths(combined)

    write_json_atomic(qdir / state / f"{tid}.json", normalized)
    return normalized


def load_dag(pack: Path, goal_id: str, tasks: list[dict]) -> dict:
    """Validate a whole batch before writing, add every task, then promote."""
    goal = validate_id(goal_id, "goal_id")
    if not isinstance(tasks, list):
        raise QueueError("tasks must be a list of task objects")
    qdir = queue_dir(pack, goal)
    if not (qdir / "goal.json").is_file():
        init_queue(pack, goal)

    existing = _all_tasks(pack, goal)
    batch: dict[str, dict] = {}
    for raw in tasks:
        if not isinstance(raw, dict):
            raise QueueError("every task must be a JSON object")
        tid = validate_id(raw.get("task_id"), "task_id")  # type: ignore[arg-type]
        if tid in batch:
            raise QueueError(f"duplicate task_id {tid!r} in batch")
        if tid in existing:
            raise QueueError(f"duplicate task_id {tid!r} already exists in queue")
        batch[tid] = {
            "task_id": tid,
            "depends_on": _normalize_str_list(raw.get("depends_on"), "depends_on"),
        }

    combined = dict(existing)
    combined.update(batch)
    compute_critical_depths(combined)

    loaded_ids: list[str] = []
    for raw in tasks:
        added = add_task(pack, goal, raw)
        loaded_ids.append(added["task_id"])

    promote_unblocked(pack, goal)

    loaded_set = set(loaded_ids)
    ready_ids = sorted(
        t["task_id"] for t in list_state(pack, goal, "ready") if t.get("task_id") in loaded_set
    )
    pending_ids = sorted(
        t["task_id"] for t in list_state(pack, goal, "pending") if t.get("task_id") in loaded_set
    )
    return {
        "goal_id": goal,
        "loaded": len(tasks),
        "ready": ready_ids,
        "pending": pending_ids,
    }


def list_state(pack: Path, goal_id: str, state: str) -> list[dict]:
    """Return all task records in a state directory, sorted by task_id."""
    if state not in STATES:
        raise QueueError(f"unknown state {state!r}; expected one of {', '.join(STATES)}")
    state_dir = queue_dir(pack, goal_id) / state
    if not state_dir.is_dir():
        return []
    tasks: list[dict] = []
    for path in state_dir.glob("*.json"):
        if path.name.startswith(".") or not path.is_file():
            continue
        try:
            record = _read_json(path)
        except FileNotFoundError:
            # A concurrent worker moved the file between glob and open.
            continue
        except (OSError, json.JSONDecodeError) as error:
            raise QueueError(f"unreadable task file {path}: {error}") from error
        if not isinstance(record, dict):
            raise QueueError(f"invalid task record in {path}")
        if not record.get("task_id"):
            record["task_id"] = path.stem
        tasks.append(record)
    tasks.sort(key=lambda item: str(item.get("task_id", "")))
    return tasks


def promote_unblocked(pack: Path, goal_id: str) -> list[str]:
    """Move pending tasks whose dependencies are all landed into ready."""
    qdir = queue_dir(pack, goal_id)
    landed_ids = {t.get("task_id") for t in list_state(pack, goal_id, "landed")}
    pending = list_state(pack, goal_id, "pending")
    ready_dir = qdir / "ready"
    ready_dir.mkdir(parents=True, exist_ok=True)
    promoted: list[str] = []
    for task in pending:
        tid = str(task.get("task_id", ""))
        deps = task.get("depends_on") or []
        if isinstance(deps, str):
            deps = [deps]
        if not all(dep in landed_ids for dep in deps):
            continue
        src = qdir / "pending" / f"{tid}.json"
        dst = ready_dir / f"{tid}.json"
        task["status"] = "ready"
        try:
            write_json_atomic(src, task)
            os.replace(src, dst)
        except FileNotFoundError:
            continue
        promoted.append(tid)
    promoted.sort()
    return promoted


def claim_next(pack: Path, goal_id: str, *, worker: str = "") -> dict | None:
    """Atomically claim the highest critical-path ready task, or None."""
    goal = validate_id(goal_id, "goal_id")
    qdir = queue_dir(pack, goal)
    if not (qdir / "goal.json").is_file():
        raise QueueError(
            f"queue for goal {goal!r} is not initialized: missing {qdir / 'goal.json'}"
        )
    all_tasks = _all_tasks(pack, goal)
    try:
        depths = compute_critical_depths(all_tasks)
    except QueueError:
        depths = {tid: 1 for tid in all_tasks}

    candidates = list_state(pack, goal, "ready")
    if not candidates:
        return None

    def sort_key(task: dict) -> tuple[int, int, str]:
        tid = str(task.get("task_id", ""))
        depth = depths.get(tid, 1)
        try:
            depth_int = int(depth)
        except (TypeError, ValueError):
            depth_int = 1
        try:
            priority = int(task.get("priority", 0) or 0)
        except (TypeError, ValueError):
            priority = 0
        return (-depth_int, -priority, tid)

    candidates.sort(key=sort_key)
    active_dir = qdir / "active"
    active_dir.mkdir(parents=True, exist_ok=True)

    for candidate in candidates:
        tid = str(candidate.get("task_id", ""))
        if not tid:
            continue
        ready_path = qdir / "ready" / f"{tid}.json"
        active_path = active_dir / f"{tid}.json"
        # Read before the race; if another worker steals it, os.rename fails.
        try:
            record = _read_json(ready_path)
        except FileNotFoundError:
            continue
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(record, dict):
            continue
        try:
            os.rename(ready_path, active_path)
        except FileNotFoundError:
            # Lost the race to another worker; try the next candidate.
            continue
        record["status"] = "active"
        record["worker"] = str(worker)
        record["claimed_at"] = _now_iso()
        record["attempts"] = _normalize_int(record.get("attempts"), 0, "attempts") + 1
        write_json_atomic(active_path, record)
        return record
    return None


def complete_task(
    pack: Path,
    goal_id: str,
    task_id: str,
    *,
    commit_sha: str,
    wb_id: str = "",
    report_path: str = "",
) -> dict:
    """Move an active task to merge_queue with its commit metadata."""
    tid = validate_id(task_id, "task_id")
    qdir = queue_dir(pack, goal_id)
    active_path = qdir / "active" / f"{tid}.json"
    merge_path = qdir / "merge_queue" / f"{tid}.json"
    if not active_path.is_file():
        raise QueueError(f"task {tid!r} is not in active/")
    try:
        record = _read_json(active_path)
    except FileNotFoundError as error:
        raise QueueError(f"task {tid!r} is not in active/") from error
    if not isinstance(record, dict):
        raise QueueError(f"invalid task record at {active_path}")
    merge_path.parent.mkdir(parents=True, exist_ok=True)
    os.replace(active_path, merge_path)
    record["status"] = "merge_queue"
    record["commit_sha"] = str(commit_sha) if commit_sha is not None else ""
    if wb_id:
        record["wb_id"] = str(wb_id)
    if report_path:
        record["report_path"] = str(report_path)
    record["completed_at"] = _now_iso()
    write_json_atomic(merge_path, record)
    return record


def land_task(
    pack: Path,
    goal_id: str,
    task_id: str,
    *,
    landed_sha: str = "",
) -> dict:
    """Move a merge_queue task to landed and promote newly unblocked tasks."""
    tid = validate_id(task_id, "task_id")
    qdir = queue_dir(pack, goal_id)
    merge_path = qdir / "merge_queue" / f"{tid}.json"
    landed_path = qdir / "landed" / f"{tid}.json"
    if not merge_path.is_file():
        raise QueueError(f"task {tid!r} is not in merge_queue/")
    try:
        record = _read_json(merge_path)
    except FileNotFoundError as error:
        raise QueueError(f"task {tid!r} is not in merge_queue/") from error
    if not isinstance(record, dict):
        raise QueueError(f"invalid task record at {merge_path}")
    landed_path.parent.mkdir(parents=True, exist_ok=True)
    os.replace(merge_path, landed_path)
    record["status"] = "landed"
    record["landed_sha"] = str(landed_sha) if landed_sha else str(record.get("commit_sha") or "")
    record["landed_at"] = _now_iso()
    write_json_atomic(landed_path, record)
    promoted = promote_unblocked(pack, goal_id)
    return {"task": record, "promoted": promoted}


def _find_task_path(pack: Path, goal_id: str, task_id: str, states: list[str]) -> tuple[Path, dict, str]:
    qdir = queue_dir(pack, goal_id)
    for state in states:
        path = qdir / state / f"{task_id}.json"
        if not path.is_file():
            continue
        try:
            record = _read_json(path)
        except FileNotFoundError:
            continue
        except (OSError, json.JSONDecodeError) as error:
            raise QueueError(f"unreadable task file {path}: {error}") from error
        if not isinstance(record, dict):
            raise QueueError(f"invalid task record at {path}")
        return path, record, state
    raise QueueError(f"task {task_id!r} not found in {', '.join(states)}")


def _append_error(record: dict, reason: str) -> None:
    if reason:
        record["last_error"] = str(reason)
        history = record.get("error_history")
        if not isinstance(history, list):
            history = []
        history.append(str(reason))
        record["error_history"] = history
    else:
        record.setdefault("last_error", "")


def requeue_task(
    pack: Path,
    goal_id: str,
    task_id: str,
    *,
    reason: str = "",
    from_state: str = "",
) -> dict:
    """Return a failed attempt to ready, or to failed once attempts are spent."""
    tid = validate_id(task_id, "task_id")
    if from_state:
        if from_state not in STATES:
            raise QueueError(
                f"unknown state {from_state!r}; expected one of {', '.join(STATES)}"
            )
        search = [from_state]
    else:
        search = ["active", "merge_queue"]
    src, record, _state = _find_task_path(pack, goal_id, tid, search)
    qdir = queue_dir(pack, goal_id)
    _append_error(record, reason)

    attempts = _normalize_int(record.get("attempts"), 0, "attempts")
    max_attempts = _normalize_int(record.get("max_attempts"), 3, "max_attempts")
    if attempts < max_attempts:
        target_state = "ready"
        record["status"] = "ready"
        record["worker"] = ""
        record["claimed_at"] = ""
    else:
        target_state = "failed"
        record["status"] = "failed"
        record["failed_at"] = _now_iso()
    record["requeued_at"] = _now_iso()

    dst = qdir / target_state / f"{tid}.json"
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        write_json_atomic(src, record)
        if src != dst:
            os.replace(src, dst)
    except FileNotFoundError as error:
        raise QueueError(f"task {tid!r} disappeared during requeue") from error
    return record


def fail_task(
    pack: Path,
    goal_id: str,
    task_id: str,
    *,
    reason: str = "",
) -> dict:
    """Move a task from any live state to failed/."""
    tid = validate_id(task_id, "task_id")
    src, record, _state = _find_task_path(
        pack, goal_id, tid, ["active", "ready", "merge_queue", "pending"]
    )
    qdir = queue_dir(pack, goal_id)
    _append_error(record, reason)
    record["status"] = "failed"
    record["failed_at"] = _now_iso()
    dst = qdir / "failed" / f"{tid}.json"
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        write_json_atomic(src, record)
        if src != dst:
            os.replace(src, dst)
    except FileNotFoundError as error:
        raise QueueError(f"task {tid!r} disappeared during fail") from error
    return record


def find_stragglers(pack: Path, goal_id: str, *, stale_seconds: float = 600.0) -> list[dict]:
    """Active tasks whose ``claimed_at`` age exceeds ``stale_seconds``."""
    now = datetime.datetime.now(datetime.timezone.utc)
    stragglers: list[dict] = []
    for task in list_state(pack, goal_id, "active"):
        claimed = _parse_iso(task.get("claimed_at"))
        if claimed is None:
            continue
        age = (now - claimed).total_seconds()
        if age > stale_seconds:
            stragglers.append(task)
    stragglers.sort(key=lambda item: str(item.get("task_id", "")))
    return stragglers


def queue_status(pack: Path, goal_id: str, *, stale_seconds: float = 600.0) -> dict:
    """Summarize goal metadata, per-state counts, tasks and active stragglers."""
    goal = validate_id(goal_id, "goal_id")
    qdir = queue_dir(pack, goal)
    goal_path = qdir / "goal.json"
    goal_meta: dict = {}
    if goal_path.is_file():
        try:
            loaded = _read_json(goal_path)
        except FileNotFoundError:
            loaded = {}
        except (OSError, json.JSONDecodeError) as error:
            raise QueueError(f"unreadable goal metadata at {goal_path}: {error}") from error
        if isinstance(loaded, dict):
            goal_meta = loaded
    counts: dict[str, int] = {}
    tasks: dict[str, list[dict]] = {}
    for state in STATES:
        state_tasks = list_state(pack, goal, state)
        tasks[state] = state_tasks
        counts[state] = len(state_tasks)
    return {
        "goal_id": goal,
        "goal": goal_meta,
        "counts": counts,
        "tasks": tasks,
        "stragglers": find_stragglers(pack, goal, stale_seconds=stale_seconds),
    }


def clean_queue(pack: Path, goal_id: str, *, force: bool = False) -> bool:
    """Remove the queue directory; refuse busy queues unless ``force``.

    Returns True when the queue directory was removed, False when it did not
    exist or was refused because ``active/`` or ``merge_queue/`` is non-empty.
    """
    goal = validate_id(goal_id, "goal_id")
    qdir = queue_dir(pack, goal)
    if not qdir.exists():
        return False
    if not force:
        if list_state(pack, goal, "active") or list_state(pack, goal, "merge_queue"):
            return False
    shutil.rmtree(qdir)
    return True


# --- CLI -----------------------------------------------------------------


def _extract_global_flags(argv: list[str]) -> tuple[Path, bool, list[str]]:
    """Pull ``--pack`` and ``--json`` out of argv so they work anywhere."""
    pack_raw: str | None = None
    as_json = False
    cleaned: list[str] = []
    idx = 0
    while idx < len(argv):
        arg = argv[idx]
        if arg == "--json":
            as_json = True
            idx += 1
            continue
        if arg == "--pack":
            if idx + 1 >= len(argv):
                raise QueueError("--pack requires a path")
            pack_raw = argv[idx + 1]
            idx += 2
            continue
        if arg.startswith("--pack="):
            pack_raw = arg.split("=", 1)[1]
            idx += 1
            continue
        cleaned.append(arg)
        idx += 1
    if pack_raw is None:
        pack_raw = os.environ.get("SWARM_QUEUE_PACK") or ""
    pack = Path(pack_raw) if pack_raw else Path(PACK)
    return pack, as_json, cleaned


def _resolve_goal(args: argparse.Namespace) -> str:
    goal = getattr(args, "goal_id", None) or getattr(args, "goal_opt", None)
    if not goal:
        raise QueueError("a goal_id is required")
    return validate_id(goal, "goal_id")


def _read_json_source(value: str) -> Any:
    if value == "-":
        text = sys.stdin.read()
    else:
        candidate = Path(value)
        if candidate.is_file():
            text = candidate.read_text(encoding="utf-8")
        else:
            text = value
    try:
        return json.loads(text)
    except json.JSONDecodeError as error:
        raise QueueError(f"invalid JSON input: {error}") from error


def _split_list(values: list[str] | None) -> list[str]:
    result: list[str] = []
    for value in values or []:
        for part in str(value).split(","):
            part = part.strip()
            if part:
                result.append(part)
    return result


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="queue.py",
        description="POSIX atomic work-stealing DAG queue.",
        epilog="Global options accepted anywhere: --pack DIR, --json",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_goal_arg(p: argparse.ArgumentParser) -> None:
        p.add_argument("goal_id", nargs="?", help="goal id")
        p.add_argument("--goal", "--goal-id", dest="goal_opt", default=None)

    p_init = sub.add_parser("init", help="initialize a goal queue")
    add_goal_arg(p_init)
    p_init.add_argument("--project", default="")
    p_init.add_argument("--base-ref", dest="base_ref", default="HEAD")
    p_init.add_argument("--branch", default="")

    p_add = sub.add_parser("add", help="add one task")
    add_goal_arg(p_add)
    p_add.add_argument("task", nargs="?", default=None, help="task JSON, file, or -")
    p_add.add_argument("--task", dest="task_opt", default=None)
    p_add.add_argument("--task-id", dest="task_id", default=None)
    p_add.add_argument("--title", default="")
    p_add.add_argument("--description", default="")
    p_add.add_argument("--depends-on", action="append", default=[])
    p_add.add_argument("--priority", type=int, default=0)
    p_add.add_argument("--write-scope", action="append", default=[])
    p_add.add_argument("--test-scope", action="append", default=[])
    p_add.add_argument("--tag", default="")
    p_add.add_argument("--attempts", type=int, default=0)
    p_add.add_argument("--max-attempts", type=int, default=3)

    p_load = sub.add_parser("load", help="load a DAG from JSON file or -")
    add_goal_arg(p_load)
    p_load.add_argument("source", nargs="?", default=None, help="JSON file or -")
    p_load.add_argument("--file", dest="file_opt", default=None)

    p_claim = sub.add_parser("claim", help="claim the next ready task")
    add_goal_arg(p_claim)
    p_claim.add_argument("--worker", default="")

    p_complete = sub.add_parser("complete", help="move an active task to merge_queue")
    add_goal_arg(p_complete)
    p_complete.add_argument("task_id")
    p_complete.add_argument("commit_sha_pos", nargs="?", default=None)
    p_complete.add_argument("--commit-sha", "--sha", dest="commit_sha", default=None)
    p_complete.add_argument("--wb-id", "--wb", dest="wb_id", default="")
    p_complete.add_argument("--report-path", "--report", dest="report_path", default="")

    p_land = sub.add_parser("land", help="move a merge_queue task to landed")
    add_goal_arg(p_land)
    p_land.add_argument("task_id")
    p_land.add_argument("landed_sha_pos", nargs="?", default=None)
    p_land.add_argument("--landed-sha", dest="landed_sha", default=None)

    p_requeue = sub.add_parser("requeue", help="requeue or fail a task")
    add_goal_arg(p_requeue)
    p_requeue.add_argument("task_id")
    p_requeue.add_argument("--reason", default="")
    p_requeue.add_argument("--from-state", dest="from_state", default="")

    p_fail = sub.add_parser("fail", help="move a task to failed")
    add_goal_arg(p_fail)
    p_fail.add_argument("task_id")
    p_fail.add_argument("--reason", default="")

    p_status = sub.add_parser("status", help="print queue status")
    add_goal_arg(p_status)
    p_status.add_argument("--stale-seconds", dest="stale_seconds", type=float, default=600.0)

    p_clean = sub.add_parser("clean", help="remove the queue directory")
    add_goal_arg(p_clean)
    p_clean.add_argument("--force", action="store_true")

    return parser


def _emit(result: Any, as_json: bool, text: str) -> None:
    if as_json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(text)


_QUEUE_LIFECYCLE = (
    "ready/ -> claim -> active/ -> complete -> merge_queue/ -> land -> landed/"
)
_QUEUE_TASK_SCHEMA = (
    '[{"id": "T01", "title": "...", "write_scope": [...], '
    '"test_scope": [...], "depends_on": []}]'
)


def _task_current_state(pack: Path, goal_id: str, task_id: str) -> str:
    if not goal_id or not task_id:
        return ""
    try:
        qdir = queue_dir(pack, goal_id)
    except QueueError:
        return ""
    for state in STATES:
        if (qdir / state / f"{task_id}.json").is_file():
            return state
    return ""


def _format_queue_error(
    pack: Path,
    command: str,
    goal_id: str,
    task_id: str,
    error: BaseException,
) -> str:
    text = str(error)
    lower = text.lower()
    if command == "load" and (
        "json" in lower
        or "task_id" in lower
        or (
            "task" in lower
            and any(word in lower for word in ("object", "list", "invalid", "must be"))
        )
        or "must be" in lower
    ):
        return packconfig.format_cli_error(
            "queue",
            text,
            expected=f"valid task list JSON matching schema: {_QUEUE_TASK_SCHEMA}",
            next_cmd=(
                "fix the task list JSON and re-run "
                "python3 tools/sf.py queue load <goal-id> <file>"
            ),
        )
    if goal_id:
        try:
            qdir = queue_dir(pack, goal_id)
        except QueueError:
            qdir = None
        if qdir is not None and not (qdir / "goal.json").is_file():
            return packconfig.format_cli_error(
                "queue",
                text,
                expected="initialized queue directory for <goal-id>",
                next_cmd=(
                    "python3 tools/sf.py queue init <goal-id> --project <p>"
                ),
            )
    if (
        command in ("complete", "land")
        or "is not in active/" in text
        or "is not in merge_queue/" in text
    ):
        current = _task_current_state(pack, goal_id, task_id)
        needed = (
            "active/"
            if command == "complete" or "is not in active/" in text
            else "merge_queue/"
        )
        state_note = f"current state: {current}/; " if current else ""
        expected = (
            f"task in {needed} before `{command or 'transition'}` "
            f"({state_note}lifecycle: {_QUEUE_LIFECYCLE})"
        )
        return packconfig.format_cli_error(
            "queue",
            text,
            expected=expected,
            next_cmd="python3 tools/sf.py queue status <goal-id> --project <p>",
        )
    return packconfig.format_cli_error(
        "queue",
        text,
        expected="valid queue operation and task record",
        next_cmd="python3 tools/sf.py queue --help",
    )


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    parser = _build_parser()
    pack = Path(PACK)
    command = ""
    goal = ""
    task_id = ""
    try:
        pack, as_json, cleaned = _extract_global_flags(raw)
        args = parser.parse_args(cleaned)
        command = args.command

        if command == "init":
            goal = _resolve_goal(args)
            result = init_queue(
                pack,
                goal,
                project=args.project,
                base_ref=args.base_ref,
                branch=args.branch,
            )
            _emit(result, as_json, f"initialized queue {goal}")
            return 0

        if command == "add":
            goal = _resolve_goal(args)
            source = args.task_opt if args.task_opt is not None else args.task
            if source is not None:
                task = _read_json_source(source)
                if not isinstance(task, dict):
                    raise QueueError("task JSON must be an object")
            else:
                task = {
                    "task_id": args.task_id,
                    "title": args.title,
                    "description": args.description,
                    "depends_on": _split_list(args.depends_on),
                    "priority": args.priority,
                    "write_scope": _split_list(args.write_scope),
                    "test_scope": _split_list(args.test_scope),
                    "tag": args.tag,
                    "attempts": args.attempts,
                    "max_attempts": args.max_attempts,
                }
            result = add_task(pack, goal, task)
            _emit(result, as_json, f"added task {result['task_id']} ({result['status']})")
            return 0

        if command == "load":
            goal = _resolve_goal(args)
            source = args.file_opt if args.file_opt is not None else args.source
            if source is None:
                raise QueueError("load requires a JSON file or -")
            payload = _read_json_source(source)
            if isinstance(payload, list):
                tasks = payload
            elif isinstance(payload, dict) and isinstance(payload.get("tasks"), list):
                tasks = payload["tasks"]
            elif isinstance(payload, dict) and "task_id" in payload:
                tasks = [payload]
            else:
                raise QueueError("load JSON must be a list or an object with 'tasks'")
            result = load_dag(pack, goal, tasks)
            _emit(
                result,
                as_json,
                f"loaded {result['loaded']} tasks "
                f"(ready={len(result['ready'])}, pending={len(result['pending'])})",
            )
            return 0

        if command == "claim":
            goal = _resolve_goal(args)
            result = claim_next(pack, goal, worker=args.worker)
            _emit(
                result,
                as_json,
                f"claimed {result['task_id']}" if result else "no ready tasks",
            )
            return 0

        if command == "complete":
            goal = _resolve_goal(args)
            task_id = args.task_id
            sha = args.commit_sha
            if sha is None:
                sha = args.commit_sha_pos or ""
            result = complete_task(
                pack,
                goal,
                args.task_id,
                commit_sha=sha,
                wb_id=args.wb_id,
                report_path=args.report_path,
            )
            _emit(result, as_json, f"completed {result['task_id']} ({result['commit_sha']})")
            return 0

        if command == "land":
            goal = _resolve_goal(args)
            task_id = args.task_id
            sha = args.landed_sha
            if sha is None:
                sha = args.landed_sha_pos or ""
            result = land_task(pack, goal, args.task_id, landed_sha=sha)
            _emit(
                result,
                as_json,
                f"landed {result['task']['task_id']} "
                f"(promoted={','.join(result['promoted']) or '-'})",
            )
            return 0

        if command == "requeue":
            goal = _resolve_goal(args)
            task_id = args.task_id
            result = requeue_task(
                pack,
                goal,
                args.task_id,
                reason=args.reason,
                from_state=args.from_state,
            )
            _emit(result, as_json, f"requeued {result['task_id']} -> {result['status']}")
            return 0

        if command == "fail":
            goal = _resolve_goal(args)
            task_id = args.task_id
            result = fail_task(pack, goal, args.task_id, reason=args.reason)
            _emit(result, as_json, f"failed {result['task_id']}")
            return 0

        if command == "status":
            goal = _resolve_goal(args)
            result = queue_status(pack, goal, stale_seconds=args.stale_seconds)
            if as_json:
                print(json.dumps(result, indent=2, sort_keys=True))
            else:
                print(f"goal {result['goal_id']}")
                for state in STATES:
                    print(f"  {state}: {result['counts'][state]}")
                print(f"  stragglers: {len(result['stragglers'])}")
            return 0

        if command == "clean":
            goal = _resolve_goal(args)
            removed = clean_queue(pack, goal, force=args.force)
            result = {"goal_id": goal, "cleaned": removed}
            _emit(
                result,
                as_json,
                f"cleaned queue {goal}" if removed else f"queue {goal} not cleaned",
            )
            return 0 if removed else 1

        raise QueueError(f"unknown command {command!r}")
    except QueueError as error:
        print(
            _format_queue_error(pack, command, goal, task_id, error),
            file=sys.stderr,
        )
        return 1
    except (OSError, ValueError) as error:
        print(
            _format_queue_error(pack, command, goal, task_id, error),
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
