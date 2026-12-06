#!/usr/bin/env python3
"""DeepSeek-first + optional-frontier task board at ``<PACK>/local/boards/<goal-id>/``.

    python3 tools/board.py init <goal-id> [--project <p>] [--mode deepseek|frontier-consultant]
    python3 tools/board.py add-task <goal-id> <task-id> --title <t> [options]
    python3 tools/board.py update-task <goal-id> <task-id> [options]
    python3 tools/board.py validate <goal-id>
    python3 tools/board.py next <goal-id>
    python3 tools/board.py claim <goal-id> <task-id> [--owner <name>] [--wb]
    python3 tools/board.py verify <goal-id> <task-id> [--changed-file ...]
    python3 tools/board.py complete <goal-id> <task-id>
    python3 tools/board.py block <goal-id> <task-id> --reason <msg>
    python3 tools/board.py approve <goal-id>
    python3 tools/board.py status [<goal-id>]
    python3 tools/board.py clean [<goal-id> | --all] [--force] [--dry-run]

Plain Markdown + JSON files with zero database and zero git worktrees.
Parallelism uses disjoint ``write_scope`` locks and isolated workbenches.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import fcntl
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path, PurePosixPath

PACK = Path(__file__).resolve().parents[1]
if str(PACK / "tools" / "shared") not in sys.path:
    sys.path.insert(0, str(PACK / "tools" / "shared"))
if str(PACK / "tools") not in sys.path:
    sys.path.insert(0, str(PACK / "tools"))

import packconfig
import workbench

VALID_MODES = ("deepseek", "frontier-consultant")
VALID_BOARD_STATUSES = ("draft", "approved", "in_progress", "done")
VALID_TASK_STATUSES = ("queued", "in_progress", "done", "blocked")
VALID_VERDICTS = ("accept", "reject")
REQUIRED_TASK_KEYS = (
    "id",
    "title",
    "project",
    "depends_on",
    "write_scope",
    "test_scope",
    "scenarios",
    "toolchain",
    "gates",
    "status",
    "owner",
    "rejects",
    "max_rejects",
)


TASKBOARD_START = "<!-- SWARMFORGE:TASKBOARD:START -->"
TASKBOARD_END = "<!-- SWARMFORGE:TASKBOARD:END -->"


class BoardError(RuntimeError):
    """Raised when board validation, scheduling, or state transition fails."""


def _utc_now() -> str:
    return datetime.datetime.now(datetime.UTC).isoformat()


def _validate_id(value: str, label: str) -> str:
    text = value.strip()
    if (
        not text
        or text != value
        or text in {".", ".."}
        or text.startswith(".")
        or "/" in text
        or "\\" in text
        or any(ch.isspace() for ch in text)
    ):
        raise BoardError(f"invalid {label} {value!r}")
    return text


def normalize_scope_path(raw: str) -> str:
    """Normalize a relative POSIX scope path and reject escapes or absolutes."""
    if not isinstance(raw, str):
        raise BoardError(f"scope path must be a string, got {type(raw).__name__}")
    text = raw.strip()
    if not text:
        raise BoardError("scope path must not be empty")
    if "\\" in text:
        raise BoardError(f"scope path must use '/' separators: {raw!r}")
    if text.startswith("/") or (len(text) >= 2 and text[1] == ":"):
        raise BoardError(f"scope path must be relative, not absolute: {raw!r}")
    parts = [part for part in text.split("/") if part not in {"", "."}]
    if any(part == ".." for part in parts):
        raise BoardError(f"scope path must not escape with '..': {raw!r}")
    if not parts:
        return "."
    return str(PurePosixPath(*parts))


def paths_overlap(left: str, right: str) -> bool:
    """Return True if two relative scope paths collide or one contains the other."""
    norm_a = normalize_scope_path(left)
    norm_b = normalize_scope_path(right)
    if norm_a == "." or norm_b == ".":
        return True
    parts_a = tuple(norm_a.split("/"))
    parts_b = tuple(norm_b.split("/"))
    return parts_a == parts_b[: len(parts_a)] or parts_b == parts_a[: len(parts_b)]


def scopes_overlap(scope_a: list[str], scope_b: list[str]) -> bool:
    """Return True if any path in ``scope_a`` overlaps any path in ``scope_b``."""
    return any(paths_overlap(a, b) for a in scope_a for b in scope_b)


def path_within_scope(changed: str, allowed_scope: list[str]) -> bool:
    """Return True if a changed file path is covered by ``allowed_scope``."""
    if not allowed_scope:
        return False
    norm_changed = normalize_scope_path(changed)
    cand_parts = tuple(norm_changed.split("/"))
    for entry in allowed_scope:
        norm_entry = normalize_scope_path(entry)
        if norm_entry == ".":
            return True
        entry_parts = tuple(norm_entry.split("/"))
        if cand_parts[: len(entry_parts)] == entry_parts:
            return True
    return False


def boards_root(pack: Path) -> Path:
    return (pack / "local" / "boards").resolve()


def board_dir(pack: Path, goal_id: str) -> Path:
    return boards_root(pack) / _validate_id(goal_id, "goal_id")


def _atomic_write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path, label: str) -> dict:
    if not path.is_file():
        raise BoardError(f"missing {label}: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise BoardError(f"cannot read {path}: {error}") from error
    if not isinstance(data, dict):
        raise BoardError(f"{path}: expected JSON object")
    return data


@contextlib.contextmanager
def _board_lock(bdir: Path):
    bdir.mkdir(parents=True, exist_ok=True)
    lock_path = bdir / ".board.lock"
    with lock_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextlib.contextmanager
def _project_lock(pack: Path, project_name: str):
    root = boards_root(pack)
    root.mkdir(parents=True, exist_ok=True)
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in project_name) or "default"
    lock_path = root / f".project-{safe}.lock"
    with lock_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _other_boards_active_tasks(
    pack: Path, project_name: str, exclude_goal: str
) -> list[tuple[str, dict]]:
    root = boards_root(pack)
    if not root.is_dir():
        return []
    hits: list[tuple[str, dict]] = []
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or entry.name.startswith(".") or entry.name == exclude_goal:
            continue
        tasks_dir = entry / "tasks"
        if not tasks_dir.is_dir():
            continue
        for tpath in sorted(tasks_dir.glob("*.json")):
            try:
                data = _read_json(tpath, f"task {tpath.stem}")
            except BoardError:
                continue
            if data.get("status") != "in_progress":
                continue
            if project_name and str(data.get("project") or "") != project_name:
                continue
            hits.append((entry.name, data))
    return hits


def _resolve_taskboard_path(
    pack: Path, project: str = "", out_path: Path | None = None
) -> Path | None:
    if out_path is not None:
        return out_path.expanduser().resolve()
    try:
        config = packconfig.load(pack)
    except packconfig.ConfigError:
        return None
    projects = config.get("projects") or {}
    chosen = project.strip()
    if not chosen:
        try:
            chosen, _ = packconfig.select(config, pack=pack)
        except packconfig.ConfigError:
            return None
    entry = projects.get(chosen)
    if not isinstance(entry, dict) or not entry.get("project_root"):
        return None
    proj_root = (pack / str(entry["project_root"])).resolve()
    docs_rel = str(entry.get("project_docs_root") or ".").strip() or "."
    return (proj_root / docs_rel / "TASKBOARD.md").resolve()


def _maybe_auto_sync(pack: Path, project: str = "") -> None:
    try:
        target = _resolve_taskboard_path(pack, project)
        if target is not None and target.is_file():
            sync_taskboard(pack, project=project, out_path=target)
    except (BoardError, OSError, ValueError) as error:
        print(f"board sync warning: {error}", file=sys.stderr)


def _split_list_args(values: list[str] | None) -> list[str]:
    if not values:
        return []
    result: list[str] = []
    for item in values:
        for part in str(item).split(","):
            cleaned = part.strip()
            if cleaned and cleaned not in result:
                result.append(cleaned)
    return result


def _resolve_project_and_head(
    pack: Path, requested_project: str = ""
) -> tuple[str, str]:
    project_name = requested_project.strip()
    project_root: Path | None = None
    try:
        config = packconfig.load(pack)
    except packconfig.ConfigError as error:
        if not project_name:
            raise BoardError(str(error)) from error
        config = {}

    projects = config.get("projects") or {}
    if not project_name:
        prior = os.environ.get(config.get("selector_env", "PACK_PROJECT"))
        try:
            project_name, _ = packconfig.select(config, pack=pack)
        except packconfig.ConfigError as error:
            raise BoardError(str(error)) from error
        finally:
            if prior is None:
                os.environ.pop(config.get("selector_env", "PACK_PROJECT"), None)
    entry = projects.get(project_name)
    if isinstance(entry, dict) and entry.get("project_root"):
        project_root = (pack / str(entry["project_root"])).resolve()

    base_head = ""
    if project_root and project_root.is_dir():
        probe = subprocess.run(
            ["git", "-C", str(project_root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        if probe.returncode == 0:
            base_head = probe.stdout.strip()
    return project_name, base_head


def _load_tasks(bdir: Path) -> dict[str, dict]:
    tasks_dir = bdir / "tasks"
    if not tasks_dir.is_dir():
        return {}
    tasks: dict[str, dict] = {}
    for path in sorted(tasks_dir.glob("*.json")):
        data = _read_json(path, f"task {path.stem}")
        tid = str(data.get("id") or path.stem)
        tasks[tid] = data
    return tasks


def _plan_template(goal_id: str, project: str, mode: str, title: str) -> str:
    heading = title.strip() or goal_id
    consultant_note = (
        "- Frontier consultant review enabled before execution.\n"
        if mode == "frontier-consultant"
        else "- DeepSeek-first local execution.\n"
    )
    return (
        f"# {heading}\n\n"
        f"- **Goal ID:** `{goal_id}`\n"
        f"- **Project:** `{project}`\n"
        f"- **Mode:** `{mode}`\n\n"
        "## Scope\n\n"
        "- In scope: (list bounded files, modules, and scenarios)\n"
        "- Out of scope: (list explicit exclusions)\n\n"
        "## Architectural Decisions\n\n"
        f"{consultant_note}"
        "- Keep `write_scope` disjoint across parallel tasks; zero git worktrees.\n\n"
        "## Risks\n\n"
        "- (record invariants, interface boundaries, and failure modes)\n\n"
        "## Verification Plan\n\n"
        "- Per task: `SWARM_WB=<goal>-<task> python3 tools/sf.py gate lint format_check unit`\n"
        "- Board gate: `python3 tools/sf.py board verify <goal-id> <task-id>`\n"
    )


def init_board(
    pack: Path,
    goal_id: str,
    *,
    project: str = "",
    mode: str = "deepseek",
    title: str = "",
) -> dict:
    """Create a new task board folder with ``board.json`` and ``PLAN.md``."""
    clean_goal = _validate_id(goal_id, "goal_id")
    if mode not in VALID_MODES:
        raise BoardError(f"invalid mode {mode!r}; expected one of {VALID_MODES}")
    bdir = board_dir(pack, clean_goal)
    if (bdir / "board.json").exists():
        raise BoardError(f"board already exists: {bdir}")

    project_name, base_head = _resolve_project_and_head(pack, project)
    (bdir / "tasks").mkdir(parents=True, exist_ok=True)
    (bdir / "receipts").mkdir(parents=True, exist_ok=True)

    payload = {
        "goal_id": clean_goal,
        "title": title.strip() or clean_goal,
        "mode": mode,
        "project": project_name,
        "status": "draft",
        "base_head": base_head,
        "updated_at": _utc_now(),
    }
    _atomic_write_json(bdir / "board.json", payload)
    (bdir / "PLAN.md").write_text(
        _plan_template(clean_goal, project_name, mode, title),
        encoding="utf-8",
    )
    return {**payload, "path": str(bdir)}


def _normalize_research_focus(raw: str | bool) -> str:
    if isinstance(raw, bool):
        return "required" if raw else ""
    if not isinstance(raw, str):
        raise BoardError("'research' must be a non-empty string or boolean")
    cleaned = raw.strip()
    if not cleaned or cleaned.lower() == "none":
        return ""
    return cleaned


def add_task(
    pack: Path,
    goal_id: str,
    task_id: str,
    *,
    title: str,
    project: str = "",
    depends_on: list[str] | None = None,
    write_scope: list[str] | None = None,
    test_scope: list[str] | None = None,
    scenarios: list[str] | None = None,
    toolchain: str = "python",
    gates: list[str] | None = None,
    max_rejects: int = 2,
    notes: str = "",
    research: str | bool = "",
) -> dict:
    """Validate and write ``tasks/<task-id>.json`` under a board."""
    clean_goal = _validate_id(goal_id, "goal_id")
    clean_task = _validate_id(task_id, "task_id")
    clean_research = _normalize_research_focus(research)
    bdir = board_dir(pack, clean_goal)
    with _board_lock(bdir):
        board = _read_json(bdir / "board.json", "board.json")
        task_path = bdir / "tasks" / f"{clean_task}.json"
        if task_path.exists():
            raise BoardError(f"task already exists: {clean_task}")
        resolved_project = project.strip() or str(board.get("project") or "").strip()
        if not resolved_project:
            raise BoardError("project is required (pass --project or set on board)")
        if not title.strip():
            raise BoardError("task title must not be empty")
        if max_rejects < 1:
            raise BoardError("max_rejects must be >= 1")

        deps = [_validate_id(d, "dependency task_id") for d in (depends_on or [])]
        if clean_task in deps:
            raise BoardError(f"task {clean_task!r} cannot depend on itself")
        norm_write = [normalize_scope_path(p) for p in (write_scope or [])]
        norm_test = [normalize_scope_path(p) for p in (test_scope or [])]

        task = {
            "id": clean_task,
            "title": title.strip(),
            "project": resolved_project,
            "depends_on": deps,
            "write_scope": norm_write,
            "test_scope": norm_test,
            "scenarios": [s.strip() for s in (scenarios or []) if s.strip()],
            "toolchain": toolchain.strip() or "python",
            "gates": [g.strip() for g in (gates or []) if g.strip()],
            "status": "queued",
            "owner": "",
            "rejects": 0,
            "max_rejects": int(max_rejects),
            "notes": notes.strip(),
        }
        if clean_research:
            task["research"] = clean_research
        _atomic_write_json(task_path, task)
        board["updated_at"] = _utc_now()
        _atomic_write_json(bdir / "board.json", board)
    _maybe_auto_sync(pack, resolved_project)
    return task


def update_task(
    pack: Path,
    goal_id: str,
    task_id: str,
    *,
    title: str | None = None,
    depends_on: list[str] | None = None,
    clear_depends: bool = False,
    write_scope: list[str] | None = None,
    test_scope: list[str] | None = None,
    scenarios: list[str] | None = None,
    gates: list[str] | None = None,
    toolchain: str | None = None,
    max_rejects: int | None = None,
    status: str | None = None,
    notes: str | None = None,
    research: str | bool | None = None,
) -> dict:
    """Update fields on an existing ``tasks/<task-id>.json`` under ``_board_lock``."""
    clean_goal = _validate_id(goal_id, "goal_id")
    clean_task = _validate_id(task_id, "task_id")
    if depends_on is not None and clear_depends:
        raise BoardError("cannot combine --depends-on and --clear-depends")
    bdir = board_dir(pack, clean_goal)
    with _board_lock(bdir):
        board = _read_json(bdir / "board.json", "board.json")
        task_path = bdir / "tasks" / f"{clean_task}.json"
        task = _read_json(task_path, f"task {clean_task}")

        if title is not None:
            if not title.strip():
                raise BoardError("task title must not be empty")
            task["title"] = title.strip()
        if clear_depends:
            task["depends_on"] = []
        elif depends_on is not None:
            deps = [_validate_id(d, "dependency task_id") for d in depends_on]
            if clean_task in deps:
                raise BoardError(f"task {clean_task!r} cannot depend on itself")
            task["depends_on"] = deps
        if write_scope is not None:
            task["write_scope"] = [normalize_scope_path(p) for p in write_scope]
        if test_scope is not None:
            task["test_scope"] = [normalize_scope_path(p) for p in test_scope]
        if scenarios is not None:
            task["scenarios"] = [s.strip() for s in scenarios if s.strip()]
        if gates is not None:
            task["gates"] = [g.strip() for g in gates if g.strip()]
        if toolchain is not None:
            clean_tc = toolchain.strip()
            if not clean_tc:
                raise BoardError("toolchain must not be empty")
            task["toolchain"] = clean_tc
        if max_rejects is not None:
            if max_rejects < 1:
                raise BoardError("max_rejects must be >= 1")
            task["max_rejects"] = int(max_rejects)
        if status is not None:
            if status not in VALID_TASK_STATUSES:
                raise BoardError(f"invalid status {status!r}")
            task["status"] = status
        if notes is not None:
            task["notes"] = notes.strip()
        if research is not None:
            normalized = _normalize_research_focus(research)
            if not normalized:
                task.pop("research", None)
            else:
                task["research"] = normalized

        _atomic_write_json(task_path, task)
        board["updated_at"] = _utc_now()
        _atomic_write_json(bdir / "board.json", board)
        return task


def _detect_cycles(tasks: dict[str, dict]) -> list[list[str]]:
    state: dict[str, int] = {}
    stack: list[str] = []
    cycles: list[list[str]] = []

    def dfs(node: str) -> None:
        state[node] = 1
        stack.append(node)
        for dep in tasks[node].get("depends_on") or []:
            if dep not in tasks:
                continue
            dep_state = state.get(dep, 0)
            if dep_state == 1:
                idx = stack.index(dep)
                cycles.append([*stack[idx:], dep])
            elif dep_state == 0:
                dfs(dep)
        stack.pop()
        state[node] = 2

    for tid in sorted(tasks):
        if state.get(tid, 0) == 0:
            dfs(tid)
    return cycles


def _validate_task_record(path: Path, data: dict) -> list[str]:
    errors: list[str] = []
    stem = path.stem
    for key in REQUIRED_TASK_KEYS:
        if key not in data:
            errors.append(f"{stem}: missing required key {key!r}")
    tid = data.get("id")
    if tid != stem:
        errors.append(f"{stem}: id {tid!r} does not match filename {stem!r}")
    if data.get("status") not in VALID_TASK_STATUSES:
        errors.append(f"{stem}: invalid status {data.get('status')!r}")
    for list_key in ("depends_on", "write_scope", "test_scope", "scenarios", "gates"):
        val = data.get(list_key)
        if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
            errors.append(f"{stem}: {list_key!r} must be a list of strings")
    for int_key, minimum in (("rejects", 0), ("max_rejects", 1)):
        val = data.get(int_key)
        if not isinstance(val, int) or isinstance(val, bool) or val < minimum:
            errors.append(f"{stem}: {int_key!r} must be an integer >= {minimum}")
    for scope_key in ("write_scope", "test_scope"):
        val = data.get(scope_key)
        if isinstance(val, list):
            for raw in val:
                if not isinstance(raw, str):
                    continue
                try:
                    normalize_scope_path(raw)
                except BoardError as error:
                    errors.append(f"{stem}.{scope_key}: {error}")
    if "research" in data:
        val = data["research"]
        if not isinstance(val, bool) and (not isinstance(val, str) or not val.strip()):
            errors.append(f"{stem}: 'research' must be a non-empty string or boolean")
    return errors


def validate_board(pack: Path, goal_id: str) -> tuple[list[str], dict]:
    """Validate board metadata, task schemas, scope paths, refs, and DAG cycles."""
    clean_goal = _validate_id(goal_id, "goal_id")
    bdir = board_dir(pack, clean_goal)
    errors: list[str] = []
    board = _read_json(bdir / "board.json", "board.json")

    if board.get("goal_id") != clean_goal:
        errors.append(f"board.json: goal_id {board.get('goal_id')!r} != {clean_goal!r}")
    if board.get("mode") not in VALID_MODES:
        errors.append(f"board.json: invalid mode {board.get('mode')!r}")
    if board.get("status") not in VALID_BOARD_STATUSES:
        errors.append(f"board.json: invalid status {board.get('status')!r}")
    if not isinstance(board.get("project", ""), str):
        errors.append("board.json: 'project' must be a string")
    if not (bdir / "PLAN.md").is_file():
        errors.append("missing PLAN.md")

    tasks_dir = bdir / "tasks"
    tasks: dict[str, dict] = {}
    if tasks_dir.is_dir():
        for path in sorted(tasks_dir.glob("*.json")):
            try:
                data = _read_json(path, f"task {path.stem}")
            except BoardError as error:
                errors.append(str(error))
                continue
            errors.extend(_validate_task_record(path, data))
            tasks[path.stem] = data

    for tid, task in sorted(tasks.items()):
        deps = task.get("depends_on")
        if isinstance(deps, list):
            for dep in deps:
                if dep == tid:
                    errors.append(f"{tid}: self-dependency on {dep!r}")
                elif dep not in tasks:
                    errors.append(f"{tid}: unknown dependency {dep!r}")

    for cycle in _detect_cycles(tasks):
        errors.append(f"DAG cycle detected: {' -> '.join(cycle)}")

    summary = {
        "goal_id": clean_goal,
        "valid": not errors,
        "task_count": len(tasks),
        "errors": errors,
    }
    return errors, summary


def next_tasks(pack: Path, goal_id: str) -> dict:
    """Compute the next non-overlapping parallel wave of ready tasks."""
    errors, _ = validate_board(pack, goal_id)
    if errors:
        raise BoardError("board validation failed:\n  " + "\n  ".join(errors))
    bdir = board_dir(pack, goal_id)
    tasks = _load_tasks(bdir)

    active = [
        tasks[tid] for tid in sorted(tasks) if tasks[tid]["status"] == "in_progress"
    ]
    done_ids = {tid for tid, t in tasks.items() if t["status"] == "done"}
    ready_candidates = [
        tasks[tid]
        for tid in sorted(tasks)
        if tasks[tid]["status"] == "queued"
        and all(dep in done_ids for dep in tasks[tid]["depends_on"])
    ]

    wave: list[dict] = []
    held_back: list[dict] = []
    for candidate in ready_candidates:
        active_hits = [
            act["id"]
            for act in active
            if scopes_overlap(candidate["write_scope"], act["write_scope"])
        ]
        if active_hits:
            held_back.append(
                {
                    "id": candidate["id"],
                    "reason": "overlaps in_progress",
                    "conflicts_with": active_hits,
                }
            )
            continue
        other_hits = [
            f"{other_goal}/{other_task['id']}"
            for other_goal, other_task in _other_boards_active_tasks(
                pack, str(candidate.get("project") or ""), goal_id
            )
            if scopes_overlap(candidate["write_scope"], other_task.get("write_scope") or [])
        ]
        if other_hits:
            held_back.append(
                {
                    "id": candidate["id"],
                    "reason": "overlaps other board",
                    "conflicts_with": other_hits,
                }
            )
            continue
        wave_hits = [
            sel["id"]
            for sel in wave
            if scopes_overlap(candidate["write_scope"], sel["write_scope"])
        ]
        if wave_hits:
            held_back.append(
                {
                    "id": candidate["id"],
                    "reason": "overlaps wave",
                    "conflicts_with": wave_hits,
                }
            )
            continue
        wave.append(candidate)

    return {
        "goal_id": goal_id,
        "ready_ids": [t["id"] for t in wave],
        "wave": wave,
        "held_back": held_back,
        "in_progress_ids": [t["id"] for t in active],
    }


def claim_task(
    pack: Path,
    goal_id: str,
    task_id: str,
    *,
    owner: str = "",
    create_wb: bool = False,
) -> dict:
    """Atomically claim a queued task if dependencies are done and write_scope is free."""
    clean_goal = _validate_id(goal_id, "goal_id")
    clean_task = _validate_id(task_id, "task_id")
    bdir = board_dir(pack, clean_goal)
    pre_task = _read_json(bdir / "tasks" / f"{clean_task}.json", f"task {clean_task}")
    proj_for_lock = str(pre_task.get("project") or "").strip() or "default"

    with _project_lock(pack, proj_for_lock), _board_lock(bdir):
        board = _read_json(bdir / "board.json", "board.json")
        tasks = _load_tasks(bdir)
        if clean_task not in tasks:
            raise BoardError(f"unknown task {clean_task!r} in board {clean_goal!r}")
        task = tasks[clean_task]
        if task["status"] != "queued":
            raise BoardError(
                f"task {clean_task!r} is {task['status']!r}, expected 'queued'"
            )
        missing_deps = [
            dep
            for dep in task["depends_on"]
            if dep not in tasks or tasks[dep]["status"] != "done"
        ]
        if missing_deps:
            raise BoardError(
                f"task {clean_task!r} has unfinished dependencies: {', '.join(missing_deps)}"
            )
        conflicts = [
            other["id"]
            for other in tasks.values()
            if other["id"] != clean_task
            and other["status"] == "in_progress"
            and scopes_overlap(task["write_scope"], other["write_scope"])
        ]
        if conflicts:
            raise BoardError(
                f"write_scope overlap with in_progress task(s): {', '.join(conflicts)}"
            )
        other_conflicts = [
            f"{other_goal}/{other_task['id']}"
            for other_goal, other_task in _other_boards_active_tasks(
                pack, str(task.get("project") or ""), clean_goal
            )
            if scopes_overlap(task["write_scope"], other_task.get("write_scope") or [])
        ]
        if other_conflicts:
            raise BoardError(
                f"write_scope overlap with in_progress task(s) on other board(s): {', '.join(other_conflicts)}"
            )

        wb_id = ""
        if create_wb:
            wb_id = f"{clean_goal}-{clean_task}"
            try:
                tc_arg = task.get("toolchain", "")
                if tc_arg == "python":
                    tc_arg = ""
                workbench.create_workbench(
                    pack, wb_id, project=task["project"], toolchain=tc_arg
                )
            except workbench.WorkbenchError as error:
                raise BoardError(
                    f"failed to create workbench {wb_id!r}: {error}"
                ) from error

        task["status"] = "in_progress"
        task["owner"] = owner.strip() or task.get("owner") or "agent"
        task["claimed_at"] = _utc_now()
        if wb_id:
            task["wb"] = wb_id
        _atomic_write_json(bdir / "tasks" / f"{clean_task}.json", task)
        if board["status"] in {"draft", "approved"}:
            board["status"] = "in_progress"
        board["updated_at"] = _utc_now()
        _atomic_write_json(bdir / "board.json", board)
    _maybe_auto_sync(pack, str(task.get("project") or ""))
    return task


def _resolve_project_root(pack: Path, project_name: str, override: Path | None) -> Path:
    if override is not None:
        return override.expanduser().resolve()
    try:
        config = packconfig.load(pack)
    except packconfig.ConfigError as error:
        raise BoardError(
            f"cannot resolve project_root for {project_name!r}: {error}"
        ) from error
    entry = (config.get("projects") or {}).get(project_name)
    if not isinstance(entry, dict) or not entry.get("project_root"):
        raise BoardError(f"project {project_name!r} has no configured project_root")
    return (pack / str(entry["project_root"])).resolve()


def _git_changed_files(project_root: Path) -> list[str]:
    if not project_root.is_dir():
        raise BoardError(f"project_root not found: {project_root}")
    top_proc = subprocess.run(
        ["git", "-C", str(project_root), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
    )
    if top_proc.returncode != 0:
        raise BoardError(f"{project_root} is not a git repository")
    toplevel = Path(top_proc.stdout.strip()).resolve()
    status_proc = subprocess.run(
        [
            "git",
            "-C",
            str(project_root),
            "status",
            "--porcelain",
            "-z",
            "--untracked-files=all",
            "--",
            ".",
        ],
        capture_output=True,
        check=False,
    )
    if status_proc.returncode != 0:
        err = status_proc.stderr.decode("utf-8", errors="replace").strip()
        raise BoardError(f"git status failed: {err}")
    tokens = status_proc.stdout.decode("utf-8", errors="replace").split("\0")
    changed: list[str] = []
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if not entry or len(entry) < 4:
            continue
        code = entry[:2]
        raw_path = entry[3:]
        paths_to_check = [raw_path]
        if ("R" in code or "C" in code) and idx < len(tokens) and tokens[idx]:
            paths_to_check.append(tokens[idx])
            idx += 1
        for item in paths_to_check:
            resolved = (toplevel / item).resolve()
            try:
                rel = resolved.relative_to(project_root.resolve()).as_posix()
            except ValueError:
                rel = item
            if rel not in changed:
                changed.append(rel)
    return changed


def _resolve_receipts_dir(
    pack: Path, goal_id: str, task: dict, wb_id: str
) -> Path | None:
    candidate = wb_id.strip() or str(task.get("wb") or "").strip()
    if not candidate:
        candidate = os.environ.get("SWARM_WB", "").strip()
    if not candidate:
        auto = f"{goal_id}-{task['id']}"
        if (pack / "tmp" / "wb" / auto).is_dir():
            candidate = auto
    if candidate:
        workbench.validate_wb_id(candidate)
        return (pack / "tmp" / "wb" / candidate / "artifacts" / "receipts").resolve()
    explicit = os.environ.get("SWARM_ARTIFACTS_DIR", "").strip()
    if explicit:
        return (Path(explicit).expanduser().resolve() / "receipts").resolve()
    return None


def verify_task(
    pack: Path,
    goal_id: str,
    task_id: str,
    *,
    changed_files: list[str] | None = None,
    project_root: Path | None = None,
    wb_id: str = "",
    require_reviewer: bool = False,
) -> dict:
    """Verify scope boundaries, workbench gate receipts, and reviewer verdict."""
    clean_goal = _validate_id(goal_id, "goal_id")
    clean_task = _validate_id(task_id, "task_id")
    bdir = board_dir(pack, clean_goal)
    _read_json(bdir / "board.json", "board.json")
    task = _read_json(bdir / "tasks" / f"{clean_task}.json", f"task {clean_task}")

    errors: list[str] = []
    if changed_files is not None:
        raw_changed = list(changed_files)
    else:
        resolved_root = _resolve_project_root(pack, task["project"], project_root)
        raw_changed = _git_changed_files(resolved_root)

    allowed_scope = [*(task.get("write_scope") or []), *(task.get("test_scope") or [])]
    out_of_scope: list[str] = []
    normalized_changed: list[str] = []
    for item in raw_changed:
        try:
            norm = normalize_scope_path(item)
        except BoardError as error:
            out_of_scope.append(item)
            errors.append(f"invalid changed path {item!r}: {error}")
            continue
        normalized_changed.append(norm)
        if not path_within_scope(norm, allowed_scope):
            out_of_scope.append(norm)
    if out_of_scope:
        errors.append(
            f"out-of-scope edits outside write_scope+test_scope: {', '.join(out_of_scope)}"
        )

    receipts_dir = _resolve_receipts_dir(pack, clean_goal, task, wb_id)
    required_gates = list(task.get("gates") or [])
    checked_gates: dict[str, int] = {}
    for gate_name in required_gates:
        if receipts_dir is None:
            errors.append(
                f"missing workbench receipts directory for gate {gate_name!r}"
            )
            continue
        rpath = receipts_dir / f"{gate_name}.json"
        if not rpath.is_file():
            errors.append(f"missing required gate receipt: {rpath}")
            continue
        try:
            rdata = _read_json(rpath, f"gate receipt {gate_name}")
        except BoardError as error:
            errors.append(str(error))
            continue
        code = rdata.get("exit_code")
        checked_gates[gate_name] = code if isinstance(code, int) else -1
        if code != 0:
            errors.append(f"gate {gate_name!r} failed with exit_code={code!r}")

    if not required_gates and receipts_dir is not None and receipts_dir.is_dir():
        for rpath in sorted(receipts_dir.glob("*.json")):
            try:
                rdata = _read_json(rpath, f"gate receipt {rpath.stem}")
            except BoardError as error:
                errors.append(str(error))
                continue
            code = rdata.get("exit_code")
            checked_gates[rpath.stem] = code if isinstance(code, int) else -1
            if code != 0:
                errors.append(f"gate {rpath.stem!r} failed with exit_code={code!r}")

    rev_path = bdir / "receipts" / f"{clean_task}-test-reviewer.json"
    reviewer_verdict = ""
    if rev_path.is_file():
        rev_data = _read_json(rev_path, "reviewer receipt")
        reviewer_verdict = str(rev_data.get("verdict") or "")
        if reviewer_verdict.lower() != "accept":
            errors.append(
                f"reviewer verdict is {reviewer_verdict!r}, expected 'accept'"
            )
    elif require_reviewer:
        errors.append(f"missing required reviewer receipt: {rev_path}")

    return {
        "goal_id": clean_goal,
        "task_id": clean_task,
        "ok": not errors,
        "errors": errors,
        "changed_files": normalized_changed,
        "out_of_scope": out_of_scope,
        "checked_gates": checked_gates,
        "reviewer_verdict": reviewer_verdict,
    }


def complete_task(pack: Path, goal_id: str, task_id: str, *, notes: str = "") -> dict:
    clean_goal = _validate_id(goal_id, "goal_id")
    clean_task = _validate_id(task_id, "task_id")
    bdir = board_dir(pack, clean_goal)
    with _board_lock(bdir):
        board = _read_json(bdir / "board.json", "board.json")
        task_path = bdir / "tasks" / f"{clean_task}.json"
        task = _read_json(task_path, f"task {clean_task}")
        task["status"] = "done"
        if notes.strip():
            task["notes"] = notes.strip()
        _atomic_write_json(task_path, task)

        tasks = _load_tasks(bdir)
        if tasks and all(t["status"] == "done" for t in tasks.values()):
            board["status"] = "done"
        elif board["status"] == "draft":
            board["status"] = "in_progress"
        board["updated_at"] = _utc_now()
        _atomic_write_json(bdir / "board.json", board)
    _maybe_auto_sync(pack, str(task.get("project") or ""))
    return task


def block_task(pack: Path, goal_id: str, task_id: str, *, reason: str) -> dict:
    clean_goal = _validate_id(goal_id, "goal_id")
    clean_task = _validate_id(task_id, "task_id")
    if not reason.strip():
        raise BoardError("--reason must not be empty")
    bdir = board_dir(pack, clean_goal)
    with _board_lock(bdir):
        board = _read_json(bdir / "board.json", "board.json")
        task_path = bdir / "tasks" / f"{clean_task}.json"
        task = _read_json(task_path, f"task {clean_task}")
        task["status"] = "blocked"
        task["notes"] = reason.strip()
        _atomic_write_json(task_path, task)
        board["updated_at"] = _utc_now()
        _atomic_write_json(bdir / "board.json", board)
    _maybe_auto_sync(pack, str(task.get("project") or ""))
    return task


def release_task(
    pack: Path, goal_id: str, task_id: str, *, reason: str = ""
) -> dict:
    """Release an in_progress or blocked task back to queued and clear owner."""
    clean_goal = _validate_id(goal_id, "goal_id")
    clean_task = _validate_id(task_id, "task_id")
    bdir = board_dir(pack, clean_goal)
    with _board_lock(bdir):
        board = _read_json(bdir / "board.json", "board.json")
        task_path = bdir / "tasks" / f"{clean_task}.json"
        task = _read_json(task_path, f"task {clean_task}")
        if task.get("status") not in {"in_progress", "blocked"}:
            raise BoardError(
                f"task {clean_task!r} is {task.get('status')!r}, expected 'in_progress' or 'blocked'"
            )
        task["status"] = "queued"
        task["owner"] = ""
        task.pop("claimed_at", None)
        if reason.strip():
            prev = str(task.get("notes") or "").strip()
            note = f"released: {reason.strip()}"
            task["notes"] = f"{prev}\n{note}".strip() if prev else note
        _atomic_write_json(task_path, task)
        board["updated_at"] = _utc_now()
        _atomic_write_json(bdir / "board.json", board)
    _maybe_auto_sync(pack, str(task.get("project") or ""))
    return task


def render_taskboard(pack: Path, project: str = "") -> str:
    """Render live active claims, queued tasks, and board summaries as Markdown."""
    root = boards_root(pack)
    target_project = project.strip()
    active_rows: list[str] = []
    queued_rows: list[str] = []
    summary_rows: list[str] = []

    if root.is_dir():
        for entry in sorted(root.iterdir()):
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            if not (entry / "board.json").is_file():
                continue
            try:
                board = _read_json(entry / "board.json", "board.json")
                tasks = _load_tasks(entry)
            except BoardError:
                continue
            goal_id = str(board.get("goal_id") or entry.name)
            board_proj = str(board.get("project") or "")
            filtered_tasks = [
                t
                for _, t in sorted(tasks.items())
                if not target_project or str(t.get("project") or board_proj) == target_project
            ]
            if target_project and board_proj != target_project and not filtered_tasks:
                continue
            counts = {s: 0 for s in VALID_TASK_STATUSES}
            for task in filtered_tasks:
                st = str(task.get("status") or "queued")
                counts[st] = counts.get(st, 0) + 1
                scope = ", ".join(task.get("write_scope") or []) or "-"
                if st == "in_progress":
                    wb_label = str(task.get("wb") or "-")
                    claimed = str(task.get("claimed_at") or "-")
                    owner = str(task.get("owner") or "-")
                    active_rows.append(
                        f"| `{goal_id}` | `{task['id']}` | `{owner}` | `{wb_label}` | "
                        f"{claimed} | `{scope}` | {task.get('title', '')} |"
                    )
                elif st == "queued":
                    deps = ", ".join(task.get("depends_on") or []) or "-"
                    queued_rows.append(
                        f"| `{goal_id}` | `{task['id']}` | {deps} | `{scope}` | {task.get('title', '')} |"
                    )
            summary_rows.append(
                f"| `{goal_id}` | `{board_proj or '-'}` | `{board.get('mode', '-')}` | "
                f"`{board.get('status', '-')}` | {counts['queued']} | "
                f"{counts['in_progress']} | {counts['done']} | {counts['blocked']} |"
            )

    lines = [
        f"_Last synced: `{_utc_now()}`"
        + (f" (project: `{target_project}`)" if target_project else "")
        + "_",
        "",
        "### Active Claims & Locked Write Scopes",
        "",
    ]
    if active_rows:
        lines.extend(
            [
                "| Goal | Task | Owner | WB | Claimed At | Write Scope | Title |",
                "|---|---|---|---|---|---|---|",
                *active_rows,
            ]
        )
    else:
        lines.append("_None currently active._")

    lines.extend(["", "### Ready / Queued Tasks", ""])
    if queued_rows:
        lines.extend(
            [
                "| Goal | Task | Depends | Write Scope | Title |",
                "|---|---|---|---|---|",
                *queued_rows,
            ]
        )
    else:
        lines.append("_No queued tasks._")

    lines.extend(["", "### Board Summaries", ""])
    if summary_rows:
        lines.extend(
            [
                "| Goal | Project | Mode | Status | Queued | In Progress | Done | Blocked |",
                "|---|---|---|---|---|---|---|---|",
                *summary_rows,
            ]
        )
    else:
        lines.append("_No active boards._")

    lines.extend(
        [
            "",
            (
                "Coordinate claims with `sf board claim <goal> <task> --owner <agent> --wb`, "
                "`sf board release <goal> <task>`, and `sf board sync`."
            ),
        ]
    )
    return "\n".join(lines) + "\n"


def sync_taskboard(
    pack: Path,
    project: str = "",
    *,
    out_path: Path | None = None,
) -> Path | None:
    """Sync live board claims into ``TASKBOARD.md`` preserving manual notes."""
    target = _resolve_taskboard_path(pack, project, out_path)
    if target is None:
        raise BoardError("cannot resolve TASKBOARD.md path (pass --out or configure project)")
    inner = render_taskboard(pack, project)
    block = f"{TASKBOARD_START}\n{inner.rstrip()}\n{TASKBOARD_END}"

    if target.is_file():
        existing = target.read_text(encoding="utf-8")
        start_idx = existing.find(TASKBOARD_START)
        end_idx = existing.find(TASKBOARD_END)
        if start_idx != -1 and end_idx != -1 and end_idx >= start_idx:
            updated = (
                existing[:start_idx]
                + block
                + existing[end_idx + len(TASKBOARD_END) :]
            )
        else:
            updated = existing.rstrip("\n") + "\n\n" + block + "\n"
    else:
        updated = f"# Taskboard\n\n{block}\n"

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(updated, encoding="utf-8")
    return target


def approve_board(pack: Path, goal_id: str) -> dict:
    clean_goal = _validate_id(goal_id, "goal_id")
    errors, _ = validate_board(pack, clean_goal)
    if errors:
        raise BoardError("cannot approve invalid board:\n  " + "\n  ".join(errors))
    bdir = board_dir(pack, clean_goal)
    with _board_lock(bdir):
        board = _read_json(bdir / "board.json", "board.json")
        board["status"] = "approved"
        board["updated_at"] = _utc_now()
        _atomic_write_json(bdir / "board.json", board)
        return board


def record_receipt(
    pack: Path,
    goal_id: str,
    task_id: str,
    role: str,
    *,
    verdict: str,
    notes: str = "",
) -> dict:
    clean_goal = _validate_id(goal_id, "goal_id")
    clean_task = _validate_id(task_id, "task_id")
    clean_role = _validate_id(role, "role")
    if verdict not in VALID_VERDICTS:
        raise BoardError(f"invalid verdict {verdict!r}; expected {VALID_VERDICTS}")
    bdir = board_dir(pack, clean_goal)
    with _board_lock(bdir):
        board = _read_json(bdir / "board.json", "board.json")
        task_path = bdir / "tasks" / f"{clean_task}.json"
        task = _read_json(task_path, f"task {clean_task}")
        payload = {
            "goal_id": clean_goal,
            "task_id": clean_task,
            "role": clean_role,
            "verdict": verdict,
            "notes": notes.strip(),
            "timestamp": _utc_now(),
        }
        _atomic_write_json(
            bdir / "receipts" / f"{clean_task}-{clean_role}.json", payload
        )
        if verdict == "reject":
            task["rejects"] = int(task.get("rejects", 0)) + 1
            if task["rejects"] >= int(task.get("max_rejects", 2)):
                task["status"] = "blocked"
                task["notes"] = (
                    notes.strip()
                    or f"max_rejects reached ({task['rejects']}/{task['max_rejects']})"
                )
            elif task["status"] == "in_progress":
                task["status"] = "queued"
        board["updated_at"] = _utc_now()
        _atomic_write_json(task_path, task)
        _atomic_write_json(bdir / "board.json", board)
        return payload


def board_status(pack: Path, goal_id: str = "") -> dict | list[dict]:
    if not goal_id:
        root = boards_root(pack)
        if not root.is_dir():
            return []
        rows: list[dict] = []
        for entry in sorted(root.iterdir()):
            if entry.is_dir() and (entry / "board.json").is_file():
                board = _read_json(entry / "board.json", "board.json")
                tasks = _load_tasks(entry)
                rows.append(
                    {
                        "goal_id": board.get("goal_id", entry.name),
                        "project": board.get("project", ""),
                        "mode": board.get("mode", ""),
                        "status": board.get("status", ""),
                        "task_count": len(tasks),
                    }
                )
        return rows

    clean_goal = _validate_id(goal_id, "goal_id")
    bdir = board_dir(pack, clean_goal)
    board = _read_json(bdir / "board.json", "board.json")
    tasks = _load_tasks(bdir)
    receipts_dir = bdir / "receipts"
    receipt_count = (
        len(list(receipts_dir.glob("*.json"))) if receipts_dir.is_dir() else 0
    )
    counts = {status: 0 for status in VALID_TASK_STATUSES}
    for task in tasks.values():
        st = task.get("status", "queued")
        counts[st] = counts.get(st, 0) + 1
    return {
        "board": board,
        "counts": counts,
        "tasks": [tasks[tid] for tid in sorted(tasks)],
        "receipt_count": receipt_count,
    }


def _inspect_board_for_clean(
    bdir: Path, *, force: bool = False
) -> tuple[list[str], list[str]]:
    """Return ``(in_progress_task_ids, workbench_ids)`` for a board folder."""
    tasks_dir = bdir / "tasks"
    if not tasks_dir.is_dir():
        return [], []
    in_progress: list[str] = []
    wb_ids: list[str] = []
    for path in sorted(tasks_dir.glob("*.json")):
        try:
            data = _read_json(path, f"task {path.stem}")
        except BoardError:
            if force:
                continue
            raise
        tid = str(data.get("id") or path.stem)
        if data.get("status") == "in_progress":
            in_progress.append(tid)
        wb_id = str(data.get("wb") or "").strip()
        if wb_id and wb_id not in wb_ids:
            wb_ids.append(wb_id)
    return in_progress, wb_ids


def _clean_board_workbenches(pack: Path, wb_ids: list[str]) -> list[str]:
    removed_wbs: list[str] = []
    for wb_id in wb_ids:
        try:
            removed_wbs.extend(workbench.clean_workbenches(pack, wb_id, force=True))
        except workbench.WorkbenchError:
            continue
    return removed_wbs


def clean_boards(
    pack: Path,
    goal_id: str | None = None,
    *,
    clean_all: bool = False,
    force: bool = False,
    dry_run: bool = False,
) -> dict:
    """Remove a finished hot board and its associated workbenches."""
    target_goal = (goal_id or "").strip()
    if not target_goal and not clean_all:
        raise BoardError("provide <goal-id> or --all")

    if target_goal:
        clean_goal = _validate_id(target_goal, "goal_id")
        bdir = board_dir(pack, clean_goal)
        if not bdir.is_dir():
            raise BoardError(f"board not found: {clean_goal}")
        in_progress, wb_ids = _inspect_board_for_clean(bdir, force=force)
        if in_progress and not force:
            raise BoardError(
                f"board {clean_goal!r} has in_progress task(s): "
                f"{', '.join(in_progress)}; pass --force to remove"
            )
        removed_wbs: list[str] = []
        if not dry_run:
            shutil.rmtree(bdir)
            removed_wbs = _clean_board_workbenches(pack, wb_ids)
            _maybe_auto_sync(pack)
        else:
            wb_root_dir = workbench.wb_root(pack)
            removed_wbs = [wb for wb in wb_ids if (wb_root_dir / wb).is_dir()]
        return {
            "removed": [clean_goal],
            "removed_workbenches": removed_wbs,
            "skipped": [],
            "dry_run": dry_run,
        }

    root = boards_root(pack)
    if not root.is_dir():
        return {
            "removed": [],
            "removed_workbenches": [],
            "skipped": [],
            "dry_run": dry_run,
        }
    removed: list[str] = []
    removed_wbs = []
    skipped: list[str] = []
    wb_root_dir = workbench.wb_root(pack)
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        in_progress, wb_ids = _inspect_board_for_clean(entry, force=force)
        if in_progress and not force:
            skipped.append(entry.name)
            continue
        removed.append(entry.name)
        if not dry_run:
            shutil.rmtree(entry)
            for wb_id in _clean_board_workbenches(pack, wb_ids):
                if wb_id not in removed_wbs:
                    removed_wbs.append(wb_id)
        else:
            for wb in wb_ids:
                if (wb_root_dir / wb).is_dir() and wb not in removed_wbs:
                    removed_wbs.append(wb)
    if not dry_run and removed:
        _maybe_auto_sync(pack)
    return {
        "removed": removed,
        "removed_workbenches": removed_wbs,
        "skipped": skipped,
        "dry_run": dry_run,
    }


def _print_status_markdown(info: dict) -> None:
    board = info["board"]
    counts = info["counts"]
    print(
        f"## Board `{board['goal_id']}` ({board['status']}, "
        f"project=`{board.get('project', '-')}`, mode=`{board['mode']}`)"
    )
    print(
        f"Tasks: queued={counts['queued']} in_progress={counts['in_progress']} "
        f"done={counts['done']} blocked={counts['blocked']} | "
        f"Receipts: {info['receipt_count']}"
    )
    if not info["tasks"]:
        print("\n_No tasks yet._")
        return
    print("\n| ID | Status | Owner | Depends | Write Scope | Rejects | Title |")
    print("|---|---|---|---|---|---|---|")
    for task in info["tasks"]:
        deps = ", ".join(task.get("depends_on") or []) or "-"
        scope = ", ".join(task.get("write_scope") or []) or "-"
        owner = task.get("owner") or "-"
        rej = f"{task.get('rejects', 0)}/{task.get('max_rejects', 2)}"
        print(
            f"| {task['id']} | {task['status']} | {owner} | {deps} | "
            f"{scope} | {rej} | {task['title']} |"
        )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="board.py",
        description="Manage plain-folder task boards under local/boards/<goal-id>/.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="initialize a new goal board")
    p_init.add_argument("goal_id", help="unique board identifier")
    p_init.add_argument("--project", default="", help="project name; default: selected")
    p_init.add_argument(
        "--mode",
        choices=VALID_MODES,
        default="deepseek",
        help="execution mode (default: deepseek)",
    )
    p_init.add_argument("--title", default="", help="human title for PLAN.md")
    p_init.add_argument("--json", action="store_true", help="output JSON")

    p_add = sub.add_parser("add-task", help="add a task JSON spec to a board")
    p_add.add_argument("goal_id", help="board identifier")
    p_add.add_argument("task_id", help="task identifier (e.g. T01)")
    p_add.add_argument("--title", required=True, help="task summary")
    p_add.add_argument(
        "--project", default="", help="project name; default: board project"
    )
    p_add.add_argument(
        "--depends-on",
        action="extend",
        nargs="+",
        default=[],
        help="upstream task id(s)",
    )
    p_add.add_argument(
        "--write-scope",
        action="extend",
        nargs="+",
        default=[],
        help="relative file/dir paths owned by this task",
    )
    p_add.add_argument(
        "--test-scope",
        action="extend",
        nargs="+",
        default=[],
        help="relative test paths owned by this task",
    )
    p_add.add_argument(
        "--scenarios", action="extend", nargs="+", default=[], help="scenario names"
    )
    p_add.add_argument("--toolchain", default="python", help="toolchain label")
    p_add.add_argument(
        "--gates", action="extend", nargs="+", default=[], help="required gate names"
    )
    p_add.add_argument(
        "--max-rejects", type=int, default=2, help="max reviewer rejects"
    )
    p_add.add_argument("--notes", default="", help="optional task notes")
    p_add.add_argument(
        "--research",
        default="",
        help="optional research focus or 'required' (follow protocol/research.md)",
    )
    p_add.add_argument("--json", action="store_true", help="output JSON")

    p_upd = sub.add_parser("update-task", help="update an existing task JSON spec")
    p_upd.add_argument("goal_id", help="board identifier")
    p_upd.add_argument("task_id", help="task identifier (e.g. T01)")
    p_upd.add_argument("--title", default=None, help="new task summary")
    p_upd.add_argument(
        "--depends-on",
        action="extend",
        nargs="+",
        default=None,
        help="replace upstream task id(s)",
    )
    p_upd.add_argument(
        "--clear-depends",
        action="store_true",
        help="clear all upstream dependencies",
    )
    p_upd.add_argument(
        "--write-scope",
        action="extend",
        nargs="+",
        default=None,
        help="replace write_scope paths",
    )
    p_upd.add_argument(
        "--test-scope",
        action="extend",
        nargs="+",
        default=None,
        help="replace test_scope paths",
    )
    p_upd.add_argument(
        "--scenarios",
        action="extend",
        nargs="+",
        default=None,
        help="replace scenario names",
    )
    p_upd.add_argument("--toolchain", default=None, help="replace toolchain label")
    p_upd.add_argument(
        "--gates",
        action="extend",
        nargs="+",
        default=None,
        help="replace required gate names",
    )
    p_upd.add_argument(
        "--max-rejects", type=int, default=None, help="replace max reviewer rejects"
    )
    p_upd.add_argument(
        "--status",
        choices=VALID_TASK_STATUSES,
        default=None,
        help="update task status",
    )
    p_upd.add_argument("--notes", default=None, help="replace task notes")
    p_upd.add_argument(
        "--research",
        default=None,
        help="set research focus (or 'none' to clear)",
    )
    p_upd.add_argument("--json", action="store_true", help="output JSON")

    p_val = sub.add_parser("validate", help="validate schemas, paths, and DAG cycles")
    p_val.add_argument("goal_id", help="board identifier")
    p_val.add_argument("--json", action="store_true", help="output JSON")

    p_next = sub.add_parser(
        "next", help="compute non-overlapping ready tasks for the next wave"
    )
    p_next.add_argument("goal_id", help="board identifier")
    p_next.add_argument("--json", action="store_true", help="output JSON")

    p_claim = sub.add_parser("claim", help="atomically claim a ready task")
    p_claim.add_argument("goal_id", help="board identifier")
    p_claim.add_argument("task_id", help="task identifier")
    p_claim.add_argument("--owner", default="", help="agent/owner label")
    p_claim.add_argument(
        "--wb",
        action="store_true",
        help="also create workbench <goal-id>-<task-id>",
    )
    p_claim.add_argument("--json", action="store_true", help="output JSON")

    p_verify = sub.add_parser(
        "verify", help="verify changed files, gate receipts, and reviewer verdict"
    )
    p_verify.add_argument("goal_id", help="board identifier")
    p_verify.add_argument("task_id", help="task identifier")
    p_verify.add_argument(
        "--changed-file",
        action="extend",
        nargs="+",
        default=None,
        help="explicit changed file list (otherwise inspects git status)",
    )
    p_verify.add_argument("--wb", default="", help="workbench id override")
    p_verify.add_argument(
        "--project-root", default="", help="project root override for git status"
    )
    p_verify.add_argument(
        "--require-reviewer",
        action="store_true",
        help="fail if <task>-test-reviewer.json receipt is missing",
    )
    p_verify.add_argument("--json", action="store_true", help="output JSON")

    p_done = sub.add_parser("complete", help="mark a task done")
    p_done.add_argument("goal_id", help="board identifier")
    p_done.add_argument("task_id", help="task identifier")
    p_done.add_argument("--notes", default="", help="completion note")
    p_done.add_argument("--json", action="store_true", help="output JSON")

    p_block = sub.add_parser("block", help="mark a task blocked with a reason")
    p_block.add_argument("goal_id", help="board identifier")
    p_block.add_argument("task_id", help="task identifier")
    p_block.add_argument("--reason", required=True, help="blocking reason")
    p_block.add_argument("--json", action="store_true", help="output JSON")

    p_release = sub.add_parser(
        "release", help="release an in_progress or blocked task back to queued"
    )
    p_release.add_argument("goal_id", help="board identifier")
    p_release.add_argument("task_id", help="task identifier")
    p_release.add_argument("--reason", default="", help="optional release reason")
    p_release.add_argument("--json", action="store_true", help="output JSON")

    p_sync = sub.add_parser(
        "sync", help="sync active claims and queued tasks into project TASKBOARD.md"
    )
    p_sync.add_argument("--project", default="", help="filter/target project name")
    p_sync.add_argument("--out", default="", help="explicit output TASKBOARD.md path")
    p_sync.add_argument("--json", action="store_true", help="output JSON")

    p_approve = sub.add_parser("approve", help="validate and approve a draft board")
    p_approve.add_argument("goal_id", help="board identifier")
    p_approve.add_argument("--json", action="store_true", help="output JSON")

    p_status = sub.add_parser("status", help="show board summary or list boards")
    p_status.add_argument("goal_id", nargs="?", default="", help="board identifier")
    p_status.add_argument("--json", action="store_true", help="output JSON")

    p_receipt = sub.add_parser(
        "receipt", help="record a role receipt (<task-id>-<role>.json)"
    )
    p_receipt.add_argument("goal_id", help="board identifier")
    p_receipt.add_argument("task_id", help="task identifier")
    p_receipt.add_argument("role", help="role name (e.g. test-reviewer)")
    p_receipt.add_argument("--verdict", required=True, choices=VALID_VERDICTS)
    p_receipt.add_argument("--notes", default="", help="optional findings or summary")
    p_receipt.add_argument("--json", action="store_true", help="output JSON")

    p_clean = sub.add_parser(
        "clean", help="remove a finished hot board and its workbenches"
    )
    p_clean.add_argument("goal_id", nargs="?", default="", help="board identifier")
    p_clean.add_argument(
        "--all",
        action="store_true",
        help="remove all inactive boards and their workbenches",
    )
    p_clean.add_argument(
        "--force",
        action="store_true",
        help="also remove boards with in_progress tasks",
    )
    p_clean.add_argument(
        "--dry-run", action="store_true", help="preview removals without deleting"
    )
    p_clean.add_argument("--json", action="store_true", help="output JSON")

    return parser


def _handle_validate(args: argparse.Namespace) -> int:
    errors, summary = validate_board(PACK, args.goal_id)
    if args.json:
        print(json.dumps(summary, indent=2))
        return 0 if summary["valid"] else 1
    if errors:
        for err in errors:
            print(f"board validate: {err}", file=sys.stderr)
        return 1
    print(f"board {args.goal_id}: valid ({summary['task_count']} task(s))")
    return 0


def _handle_next(args: argparse.Namespace) -> int:
    result = next_tasks(PACK, args.goal_id)
    if args.json:
        print(json.dumps(result, indent=2))
        return 0
    if not result["wave"]:
        print("No ready non-overlapping tasks.")
    else:
        print("| Task | Title | Write Scope |")
        print("|---|---|---|")
        for task in result["wave"]:
            scope = ", ".join(task.get("write_scope") or []) or "-"
            print(f"| {task['id']} | {task['title']} | {scope} |")
    for item in result["held_back"]:
        print(
            f"held_back: {item['id']} ({item['reason']}: {', '.join(item['conflicts_with'])})"
        )
    return 0


def _handle_verify(args: argparse.Namespace) -> int:
    changed = (
        _split_list_args(args.changed_file) if args.changed_file is not None else None
    )
    proj_root = Path(args.project_root) if args.project_root else None
    result = verify_task(
        PACK,
        args.goal_id,
        args.task_id,
        changed_files=changed,
        project_root=proj_root,
        wb_id=args.wb,
        require_reviewer=args.require_reviewer,
    )
    if args.json:
        print(json.dumps(result, indent=2))
    elif result["ok"]:
        print(
            f"verified {args.goal_id}/{args.task_id}: "
            f"{len(result['changed_files'])} changed file(s), "
            f"{len(result['checked_gates'])} gate receipt(s)"
        )
    else:
        for err in result["errors"]:
            print(f"verify: {err}", file=sys.stderr)
    return 0 if result["ok"] else 1


def _handle_status(args: argparse.Namespace) -> int:
    info = board_status(PACK, args.goal_id)
    if args.json:
        print(json.dumps(info, indent=2))
        return 0
    if isinstance(info, list):
        if not info:
            print("No boards.")
            return 0
        print("| Goal ID | Project | Mode | Status | Tasks |")
        print("|---|---|---|---|---|")
        for row in info:
            print(
                f"| {row['goal_id']} | {row['project'] or '-'} | {row['mode']} | "
                f"{row['status']} | {row['task_count']} |"
            )
        return 0
    _print_status_markdown(info)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            result = init_board(
                PACK,
                args.goal_id,
                project=args.project,
                mode=args.mode,
                title=args.title,
            )
            if args.json:
                print(json.dumps(result, indent=2))
            else:
                print(f"board initialized: {result['path']} (mode={result['mode']})")
            return 0
        if args.command == "add-task":
            task = add_task(
                PACK,
                args.goal_id,
                args.task_id,
                title=args.title,
                project=args.project,
                depends_on=_split_list_args(args.depends_on),
                write_scope=_split_list_args(args.write_scope),
                test_scope=_split_list_args(args.test_scope),
                scenarios=_split_list_args(args.scenarios),
                toolchain=args.toolchain,
                gates=_split_list_args(args.gates),
                max_rejects=args.max_rejects,
                notes=args.notes,
                research=args.research,
            )
            if args.json:
                print(json.dumps(task, indent=2))
            else:
                print(f"added task {task['id']} to board {args.goal_id}")
            return 0
        if args.command == "update-task":
            task = update_task(
                PACK,
                args.goal_id,
                args.task_id,
                title=args.title,
                depends_on=(
                    _split_list_args(args.depends_on)
                    if args.depends_on is not None
                    else None
                ),
                clear_depends=args.clear_depends,
                write_scope=(
                    _split_list_args(args.write_scope)
                    if args.write_scope is not None
                    else None
                ),
                test_scope=(
                    _split_list_args(args.test_scope)
                    if args.test_scope is not None
                    else None
                ),
                scenarios=(
                    _split_list_args(args.scenarios)
                    if args.scenarios is not None
                    else None
                ),
                gates=(
                    _split_list_args(args.gates) if args.gates is not None else None
                ),
                toolchain=args.toolchain,
                max_rejects=args.max_rejects,
                status=args.status,
                notes=args.notes,
                research=args.research,
            )
            if args.json:
                print(json.dumps(task, indent=2))
            else:
                print(f"updated task {task['id']} on board {args.goal_id}")
            return 0
        if args.command == "validate":
            return _handle_validate(args)
        if args.command == "next":
            return _handle_next(args)
        if args.command == "claim":
            task = claim_task(
                PACK,
                args.goal_id,
                args.task_id,
                owner=args.owner,
                create_wb=args.wb,
            )
            if args.json:
                print(json.dumps(task, indent=2))
            else:
                wb_note = f" wb={task['wb']}" if task.get("wb") else ""
                print(
                    f"claimed {args.goal_id}/{task['id']} (owner={task['owner']}{wb_note})"
                )
            return 0
        if args.command == "verify":
            return _handle_verify(args)
        if args.command == "complete":
            task = complete_task(PACK, args.goal_id, args.task_id, notes=args.notes)
            if args.json:
                print(json.dumps(task, indent=2))
            else:
                print(f"completed {args.goal_id}/{task['id']}")
            return 0
        if args.command == "block":
            task = block_task(PACK, args.goal_id, args.task_id, reason=args.reason)
            if args.json:
                print(json.dumps(task, indent=2))
            else:
                print(f"blocked {args.goal_id}/{task['id']}: {task['notes']}")
            return 0
        if args.command == "release":
            task = release_task(PACK, args.goal_id, args.task_id, reason=args.reason)
            if args.json:
                print(json.dumps(task, indent=2))
            else:
                print(f"released {args.goal_id}/{task['id']} back to queued")
            return 0
        if args.command == "sync":
            out_path = Path(args.out) if args.out else None
            target = sync_taskboard(PACK, project=args.project, out_path=out_path)
            if args.json:
                print(
                    json.dumps(
                        {"synced": str(target) if target else "", "project": args.project},
                        indent=2,
                    )
                )
            else:
                print(f"synced taskboard: {target}")
            return 0
        if args.command == "approve":
            board = approve_board(PACK, args.goal_id)
            if args.json:
                print(json.dumps(board, indent=2))
            else:
                print(f"approved board {args.goal_id}")
            return 0
        if args.command == "status":
            return _handle_status(args)
        if args.command == "receipt":
            receipt = record_receipt(
                PACK,
                args.goal_id,
                args.task_id,
                args.role,
                verdict=args.verdict,
                notes=args.notes,
            )
            if args.json:
                print(json.dumps(receipt, indent=2))
            else:
                print(
                    f"recorded {args.task_id}-{args.role}.json (verdict={receipt['verdict']})"
                )
            return 0
        if args.command == "clean":
            result = clean_boards(
                PACK,
                args.goal_id or None,
                clean_all=args.all,
                force=args.force,
                dry_run=args.dry_run,
            )
            if args.json:
                print(json.dumps(result, indent=2))
                return 0
            verb = "would remove" if result["dry_run"] else "removed"
            if (
                not result["removed"]
                and not result["removed_workbenches"]
                and not result["skipped"]
            ):
                print("clean: nothing to remove")
                return 0
            if result["removed"]:
                print(f"{verb} board(s): {', '.join(result['removed'])}")
            if result["removed_workbenches"]:
                print(
                    f"{verb} workbench(es): {', '.join(result['removed_workbenches'])}"
                )
            if result["skipped"]:
                print(f"skipped active board(s): {', '.join(result['skipped'])}")
            return 0
    except BoardError as error:
        print(f"board: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
