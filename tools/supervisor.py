#!/usr/bin/env python3
"""Deterministic control-plane supervisor for a swarm goal.

The supervisor drives one goal from its task queue to a landed staging branch:

* dispatch ready tasks to worker processes in isolated git workbenches that
  branch from the staging branch's current ``HEAD``;
* reap finished workers, commit their workbench changes, and move tasks to the
  merge queue (or requeue failures/timeouts back to ``ready/``);
* drain the merge queue through :func:`integrate.run_merge_train`, which lands
  green batches and delta-debugs write-skew culprits back to ``ready/``;
* repeat until no live work remains.

Workers never touch the main checkout: every attempt runs in its own worktree
and every landing happens on ``swarm/<goal_id>``.

    python3 tools/supervisor.py <goal_id> --worker-cmd <cmd> [--json]
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_TOOLS = Path(__file__).resolve().parent
PACK = _TOOLS.parent
for _candidate in (_TOOLS / "shared", _TOOLS):
    if str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

import capacity
import integrate
import packconfig
import task_queue
import workbench

TERMINATE_GRACE_SECONDS = 2.0


class SupervisorError(RuntimeError):
    """Raised when the supervisor cannot satisfy its preconditions."""


@dataclass
class _RunningWorker:
    """Bookkeeping for one live worker process."""

    task: dict
    wb_id: str
    workdir: Path
    proc: subprocess.Popen
    started_at: float
    task_file: Path
    log_path: Path
    log_handle: Any = field(default=None, repr=False)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _load_config(pack: Path) -> dict:
    try:
        config = packconfig.load(pack)
    except (packconfig.ConfigError, OSError, ValueError):
        return {}
    return config if isinstance(config, dict) else {}


def _split_command(value: Any, label: str) -> list[str]:
    if isinstance(value, str):
        try:
            argv = shlex.split(value)
        except ValueError as error:
            raise SupervisorError(f"cannot parse {label}: {error}") from error
        return [str(token) for token in argv]
    if isinstance(value, (list, tuple)):
        return [str(token) for token in value]
    raise SupervisorError(f"{label} must be a string or a sequence of strings")


def _resolve_worker_cmd(
    worker_cmd: str | Sequence[str], config: dict
) -> list[str]:
    raw: Any = worker_cmd
    if isinstance(raw, str):
        raw = raw.strip()
    elif isinstance(raw, (list, tuple)):
        raw = list(raw) if len(raw) else ""
    if not raw:
        supervisor_cfg = config.get("supervisor")
        if isinstance(supervisor_cfg, dict):
            raw = supervisor_cfg.get("worker_command") or ""
    if isinstance(raw, str) and not raw.strip():
        raw = ""
    if not raw:
        raise SupervisorError(
            "no worker command configured; pass --worker-cmd or set "
            "supervisor.worker_command in pack.json"
        )
    argv = _split_command(raw, "worker command")
    if not argv:
        raise SupervisorError("worker command is empty")
    return argv


def _resolve_reconciler_cmd(
    reconciler_cmd: str | Sequence[str], config: dict
) -> list[str]:
    raw: Any = reconciler_cmd
    if isinstance(raw, str):
        raw = raw.strip()
    elif isinstance(raw, (list, tuple)):
        raw = list(raw) if len(raw) else ""
    if not raw:
        supervisor_cfg = config.get("supervisor")
        if isinstance(supervisor_cfg, dict):
            raw = supervisor_cfg.get("reconciler_command") or ""
    if isinstance(raw, str) and not raw.strip():
        return []
    if not raw:
        return []
    return _split_command(raw, "reconciler command")


def _resolve_max_workers(
    pack: Path, workers: int | str | None, project: str
) -> int:
    auto = (
        workers is None
        or workers == ""
        or (isinstance(workers, str) and workers.strip().lower() == "auto")
    )
    if auto:
        recommendation = capacity.recommend_capacity(pack, project=project)
        try:
            return max(1, int(recommendation["max_agents"]))
        except (KeyError, TypeError, ValueError) as error:
            raise SupervisorError(
                f"capacity recommendation has no usable max_agents: {recommendation!r}"
            ) from error
    try:
        return max(1, int(workers))
    except (TypeError, ValueError) as error:
        raise SupervisorError(f"invalid workers value {workers!r}") from error


def _expand_command(template: Sequence[str], values: dict[str, str]) -> list[str]:
    expanded: list[str] = []
    for token in template:
        text = str(token)
        for key, value in values.items():
            text = text.replace("{" + key + "}", value)
        expanded.append(text)
    return expanded


def _close_log(worker: _RunningWorker) -> None:
    handle = worker.log_handle
    if handle is not None:
        try:
            handle.close()
        except OSError:
            pass
        worker.log_handle = None


def _clean_workbench(pack: Path, wb_id: str) -> None:
    """Remove a workbench (and its worktree) without ever raising."""
    try:
        workbench.clean_workbenches(pack, wb_id, force=True)
    except Exception:  # noqa: BLE001 - cleanup is strictly best-effort
        pass


def _run_reconciler(
    pack: Path,
    template: Sequence[str],
    conflicts: Sequence[dict],
    *,
    goal_id: str,
    branch: str,
    workdir: Path,
    project: str,
    timeout: float,
) -> None:
    if not template:
        return
    env = os.environ.copy()
    if project:
        env["PACK_PROJECT"] = project
    env["SWARM_SWARM_MODE"] = "1"
    env["SWARM_GOAL_ID"] = goal_id
    for entry in conflicts:
        task_id = str(entry.get("task_id") or "")
        wb_id = str(entry.get("wb_id") or (f"{goal_id}-{task_id}" if task_id else ""))
        task_file = (
            workbench.scratch_dir(pack, wb_id) / "task.json" if wb_id else Path("")
        )
        cmd = _expand_command(
            template,
            {
                "goal_id": goal_id,
                "branch": branch,
                "task_id": task_id,
                "wb_id": wb_id,
                "workdir": str(workdir),
                "task_file": str(task_file) if wb_id else "",
            },
        )
        if not cmd:
            continue
        try:
            subprocess.run(
                cmd,
                cwd=str(workdir) if workdir.is_dir() else None,
                env=env,
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout,
            )
        except (OSError, subprocess.SubprocessError):
            pass


def _reap_worker(
    pack: Path,
    goal_id: str,
    branch: str,
    worker: _RunningWorker,
    *,
    task_timeout: float,
    project: str,
    reconciler_template: Sequence[str],
) -> None:
    """Handle one finished or timed-out worker (requeue or complete it)."""
    task = worker.task
    task_id = str(task["task_id"])
    wb_id = worker.wb_id
    title = str(task.get("title") or task_id)
    proc = worker.proc

    if proc.poll() is None:
        if time.monotonic() - worker.started_at < task_timeout:
            return
        try:
            proc.terminate()
        except ProcessLookupError:
            pass
        except OSError:
            pass
        try:
            proc.wait(timeout=TERMINATE_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except (ProcessLookupError, OSError):
                pass
            try:
                proc.wait()
            except OSError:
                pass
        _close_log(worker)
        _clean_workbench(pack, wb_id)
        task_queue.requeue_task(
            pack,
            goal_id,
            task_id,
            reason=f"timeout after {task_timeout}s",
            from_state="active",
        )
        return

    _close_log(worker)
    if proc.returncode == 0:
        try:
            commit_res = integrate.commit_workbench(
                pack,
                wb_id,
                message=f"task({task_id}): {title}",
                clean_wb=True,
            )
        except (integrate.IntegrateError, workbench.WorkbenchError) as error:
            _clean_workbench(pack, wb_id)
            task_queue.requeue_task(
                pack,
                goal_id,
                task_id,
                reason=str(error),
                from_state="active",
            )
            return
        task_queue.complete_task(
            pack,
            goal_id,
            task_id,
            commit_sha=str(commit_res.get("commit_sha") or ""),
            wb_id=wb_id,
        )
        return

    _clean_workbench(pack, wb_id)
    task_queue.requeue_task(
        pack,
        goal_id,
        task_id,
        reason=f"worker exited {proc.returncode}",
        from_state="active",
    )


def _dispatch_task(
    pack: Path,
    goal_id: str,
    branch: str,
    task: dict,
    *,
    project: str,
    worker_template: Sequence[str],
    running: dict[str, _RunningWorker],
) -> None:
    """Create a workbench and spawn one worker for *task*."""
    task_id = str(task["task_id"])
    wb_id = f"{goal_id}-{task_id}"
    try:
        if workbench.wb_dir(pack, wb_id).exists():
            workbench.clean_workbenches(pack, wb_id, force=True)
    except (workbench.WorkbenchError, OSError):
        pass

    try:
        created = workbench.create_workbench(
            pack,
            wb_id,
            project=project,
            worktree=True,
            base_ref=branch,
            force=True,
        )
    except (workbench.WorkbenchError, integrate.IntegrateError) as error:
        task_queue.requeue_task(
            pack,
            goal_id,
            task_id,
            reason=f"workbench create failed: {error}",
            from_state="active",
        )
        return

    wb_path = Path(created["path"])
    workdir = Path(created["worktree_path"])
    task_file = wb_path / "scratch" / "task.json"
    try:
        task_queue.write_json_atomic(task_file, task)
    except OSError as error:
        _clean_workbench(pack, wb_id)
        task_queue.requeue_task(
            pack,
            goal_id,
            task_id,
            reason=f"cannot write task file: {error}",
            from_state="active",
        )
        return

    env = os.environ.copy()
    env.update({str(key): str(value) for key, value in created["env"].items()})
    env["SWARM_SWARM_MODE"] = "1"
    env["SWARM_GOAL_ID"] = goal_id
    env["SWARM_TASK_ID"] = task_id
    env["SWARM_TASK_FILE"] = str(task_file)

    cmd = _expand_command(
        worker_template,
        {
            "task_file": str(task_file),
            "wb_id": wb_id,
            "workdir": str(workdir),
            "goal_id": goal_id,
            "task_id": task_id,
            "branch": branch,
        },
    )

    log_path = wb_path / "logs" / f"worker-attempt-{task.get('attempts', 0)}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        log_handle = log_path.open("w", encoding="utf-8")
    except OSError as error:
        _clean_workbench(pack, wb_id)
        task_queue.requeue_task(
            pack,
            goal_id,
            task_id,
            reason=f"cannot open worker log: {error}",
            from_state="active",
        )
        return

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(workdir),
            env=env,
            stdout=log_handle,
            stderr=subprocess.STDOUT,
            text=True,
        )
    except OSError as error:
        try:
            log_handle.close()
        except OSError:
            pass
        _clean_workbench(pack, wb_id)
        task_queue.requeue_task(
            pack,
            goal_id,
            task_id,
            reason=f"cannot spawn worker: {error}",
            from_state="active",
        )
        return

    running[task_id] = _RunningWorker(
        task=task,
        wb_id=wb_id,
        workdir=workdir,
        proc=proc,
        started_at=time.monotonic(),
        task_file=task_file,
        log_path=log_path,
        log_handle=log_handle,
    )


# ---------------------------------------------------------------------------
# public entry point
# ---------------------------------------------------------------------------


def run_supervisor(
    pack: Path,
    goal_id: str,
    *,
    worker_cmd: str | Sequence[str],
    workers: int | str = "auto",
    reconciler_cmd: str | Sequence[str] = "",
    project: str = "",
    base_ref: str = "HEAD",
    batch_size: int = 5,
    task_timeout: float = 600.0,
    gate_name: str = "full",
    poll_interval: float = 0.1,
    gate_runner: Callable[[Path], tuple[int, str]] | None = None,
) -> dict:
    """Run the control-plane loop until the goal is landed or blocked."""
    pack = Path(pack)
    goal_id = task_queue.validate_id(goal_id, "goal_id")
    config = _load_config(pack)
    worker_template = _resolve_worker_cmd(worker_cmd, config)
    reconciler_template = _resolve_reconciler_cmd(reconciler_cmd, config)
    max_workers = _resolve_max_workers(pack, workers, project)

    branch = integrate.staging_branch_name(goal_id)
    goal_path = task_queue.queue_dir(pack, goal_id) / "goal.json"
    if not goal_path.is_file():
        task_queue.init_queue(
            pack,
            goal_id,
            project=project,
            base_ref=base_ref,
            branch=branch,
        )

    staging = integrate.init_staging(
        pack, goal_id, project=project, base_ref=base_ref
    )
    branch = str(staging.get("branch") or branch)

    running: dict[str, _RunningWorker] = {}
    batches = 0

    while True:
        # (a) Poll and reap finished or timed-out workers.
        for task_id in list(running):
            worker = running.get(task_id)
            if worker is None:
                continue
            if worker.proc.poll() is None:
                if time.monotonic() - worker.started_at < task_timeout:
                    continue
            _reap_worker(
                pack,
                goal_id,
                branch,
                worker,
                task_timeout=task_timeout,
                project=project,
                reconciler_template=reconciler_template,
            )
            running.pop(task_id, None)

        # (b) Drain the merge queue via the speculative batched merge train.
        merge_items = task_queue.list_state(pack, goal_id, "merge_queue")
        if len(merge_items) >= batch_size or (not running and len(merge_items) > 0):
            train_res = integrate.run_merge_train(
                pack,
                goal_id,
                batch_size=batch_size,
                gate_name=gate_name,
                project=project,
                gate_runner=gate_runner,
            )
            batches += 1
            if reconciler_template and train_res.get("conflicts"):
                _run_reconciler(
                    pack,
                    reconciler_template,
                    train_res["conflicts"],
                    goal_id=goal_id,
                    branch=branch,
                    workdir=integrate.integration_wt_dir(pack, goal_id),
                    project=project,
                    timeout=max(30.0, float(task_timeout)),
                )

        # (c) Dispatch ready tasks up to max_workers.
        while len(running) < max_workers:
            task = task_queue.claim_next(
                pack, goal_id, worker=f"sup-{os.getpid()}"
            )
            if task is None:
                break
            _dispatch_task(
                pack,
                goal_id,
                branch,
                task,
                project=project,
                worker_template=worker_template,
                running=running,
            )

        # (d) Termination check: no live work remains.
        pending_tasks = task_queue.list_state(pack, goal_id, "pending")
        ready_tasks = task_queue.list_state(pack, goal_id, "ready")
        active_tasks = task_queue.list_state(pack, goal_id, "active")
        merge_left = task_queue.list_state(pack, goal_id, "merge_queue")
        if not running and not ready_tasks and not active_tasks and not merge_left:
            break

        time.sleep(poll_interval)

    landed_tasks = task_queue.list_state(pack, goal_id, "landed")
    failed_tasks = task_queue.list_state(pack, goal_id, "failed")
    pending_tasks = task_queue.list_state(pack, goal_id, "pending")

    try:
        status = integrate.staging_status(
            pack, goal_id, project=project, base_ref=base_ref
        )
        final_head_sha = str(status.get("head_sha") or "")
    except (integrate.IntegrateError, workbench.WorkbenchError, OSError, ValueError):
        final_head_sha = str(staging.get("head_sha") or "")
    if not final_head_sha:
        final_head_sha = str(staging.get("head_sha") or "")

    return {
        "ok": len(failed_tasks) == 0 and len(pending_tasks) == 0,
        "goal_id": goal_id,
        "branch": branch,
        "max_workers": max_workers,
        "landed": [str(t["task_id"]) for t in landed_tasks],
        "failed": [str(t["task_id"]) for t in failed_tasks],
        "pending": [str(t["task_id"]) for t in pending_tasks],
        "batches": batches,
        "head_sha": final_head_sha,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="supervisor.py",
        description=(
            "Deterministic control-plane supervisor: dispatch, reap, land, and "
            "delta-debug a goal's DAG on a staging branch."
        ),
    )
    parser.add_argument("goal_id", help="goal identifier")
    parser.add_argument(
        "--worker-cmd",
        default="",
        help="worker command template (string or sequence with {placeholders})",
    )
    parser.add_argument("--project", default="", help="project name; default: selected")
    parser.add_argument(
        "--workers", default="auto", help="'auto' or positive worker count (default: auto)"
    )
    parser.add_argument(
        "--reconciler-cmd",
        default="",
        help="optional reconciler command template for merge conflicts",
    )
    parser.add_argument(
        "--batch-size", type=int, default=5, help="max commits per merge train (default: 5)"
    )
    parser.add_argument(
        "--task-timeout",
        type=float,
        default=600.0,
        help="seconds before a worker is terminated (default: 600)",
    )
    parser.add_argument(
        "--gate", dest="gate_name", default="full", help="gate name (default: full)"
    )
    parser.add_argument(
        "--base-ref", default="HEAD", help="base commit-ish (default: HEAD)"
    )
    parser.add_argument("--pack", default="", help="pack directory (default: this pack)")
    parser.add_argument("--json", action="store_true", help="output JSON summary")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    pack = Path(args.pack) if args.pack else PACK
    try:
        result = run_supervisor(
            pack,
            args.goal_id,
            worker_cmd=args.worker_cmd,
            workers=args.workers,
            reconciler_cmd=args.reconciler_cmd,
            project=args.project,
            base_ref=args.base_ref,
            batch_size=args.batch_size,
            task_timeout=args.task_timeout,
            gate_name=args.gate_name,
        )
    except (
        SupervisorError,
        task_queue.QueueError,
        integrate.IntegrateError,
        workbench.WorkbenchError,
        OSError,
        ValueError,
    ) as error:
        print(f"supervisor: {error}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(
            f"goal {result['goal_id']}: ok={result['ok']} "
            f"landed={len(result['landed'])} failed={len(result['failed'])} "
            f"pending={len(result['pending'])} batches={result['batches']} "
            f"head={result['head_sha'][:12]}"
        )
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
