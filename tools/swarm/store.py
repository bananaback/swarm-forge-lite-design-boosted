"""Atomic, flock-synchronized JSON store for SwarmForge board state and worker logs."""

from __future__ import annotations

import fcntl
import json
import os
import re
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from swarm.resources import clear_worker_activity, ensure_resource_state, release_auto_slot

SAFE_ID_RE = re.compile(r"^[a-zA-Z0-9._-]+$")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def default_swarm_home(pack: Path | None = None) -> Path:
    env_home = os.environ.get("SWARM_BOARD_HOME")
    if env_home:
        return Path(env_home).expanduser().resolve()
    base = pack if pack is not None else Path(__file__).resolve().parents[2]
    return base / "tmp" / "swarm"


def is_safe_id(value: Any) -> bool:
    return isinstance(value, str) and bool(SAFE_ID_RE.match(value))


def is_pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    # Treat zombie processes on Linux as finished rather than actively working.
    stat_path = Path(f"/proc/{pid}/stat")
    try:
        if stat_path.is_file():
            raw = stat_path.read_text(encoding="utf-8", errors="ignore")
            close_paren = raw.rfind(")")
            if close_paren != -1:
                fields = raw[close_paren + 2 :].split()
                if fields and fields[0] == "Z":
                    return False
    except OSError:
        pass
    return True


def normalize_stale_workers(swarm: dict[str, Any]) -> bool:
    """Reset workers stuck in ``working`` whose detached runner PID is no longer alive.

    Returns True if any worker was normalized.
    """
    changed = False
    stale_names: list[str] = []
    workers = swarm.get("workers")
    if not isinstance(workers, dict):
        return False
    for worker in workers.values():
        if not isinstance(worker, dict):
            continue
        if worker.get("state") == "working":
            # A wake deferred by a worker-turn post is "working" with
            # runnerPid=None until the ticker drains the launch queue; it is not
            # stale. Keep it alive here or any status/watch read would flip it
            # to stopped before the ticker spawns its runner.
            if worker.get("launchQueuedAt"):
                continue
            pid = worker.get("runnerPid")
            if not is_pid_alive(pid):
                worker["state"] = "stopped"
                worker["runnerPid"] = None
                worker["currentRunStartedAt"] = None
                stale_names.append(str(worker.get("name") or ""))
                changed = True
    if changed:
        # A killed runner never reaches finish_worker_turn: drop its in-flight
        # activity and auto-held GPU slot so they do not outlive the turn.
        resources = ensure_resource_state(swarm)
        for name in stale_names:
            if not name:
                continue
            clear_worker_activity(resources, name)
            release_auto_slot(resources, slot="gpu", worker=name)
            if isinstance(workers.get(name), dict):
                workers[name]["gpuAutoHeld"] = False
    return changed


class SwarmStore:
    """File-backed swarm state store safe across CLI processes, runners, and Web UI."""

    def __init__(self, home_dir: str | Path | None = None) -> None:
        self.home_dir = Path(home_dir) if home_dir is not None else default_swarm_home()
        self.swarms_dir = self.home_dir / "swarms"
        self.patches_dir = self.home_dir / "patches"
        self.worktrees_dir = self.home_dir / "worktrees"
        self.logs_dir = self.home_dir / "logs"
        self.runs_dir = self.home_dir / "runs"
        self.prompts_dir = self.home_dir / "prompts"
        self.state_path = self.home_dir / "state.json"
        self.lock_path = self.home_dir / ".lock"
        self._thread_lock = threading.RLock()
        self._tls = threading.local()
        for directory in (
            self.swarms_dir,
            self.patches_dir,
            self.worktrees_dir,
            self.logs_dir,
            self.runs_dir,
            self.prompts_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def locked(self) -> Iterator[None]:
        """Acquire both an in-process RLock and a cross-process POSIX flock."""
        with self._thread_lock:
            depth = getattr(self._tls, "depth", 0)
            if depth > 0:
                self._tls.depth = depth + 1
                try:
                    yield
                finally:
                    self._tls.depth = depth
                return

            self.home_dir.mkdir(parents=True, exist_ok=True)
            handle = open(self.lock_path, "a+", encoding="utf-8")
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                self._tls.depth = 1
                yield
            finally:
                self._tls.depth = 0
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                finally:
                    handle.close()

    def _atomic_write(self, file_path: Path, data: Any) -> None:
        file_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = file_path.parent / f"{file_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        payload = json.dumps(data, indent=2) + "\n"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, file_path)

    def swarm_path(self, swarm_id: str) -> Path:
        return self.swarms_dir / f"{swarm_id}.json"

    def worker_log_path(self, swarm_id: str, worker_name: str) -> Path:
        log_dir = self.logs_dir / swarm_id
        log_dir.mkdir(parents=True, exist_ok=True)
        return log_dir / f"{worker_name}.jsonl"

    def run_payload_path(self, run_id: str) -> Path:
        return self.runs_dir / f"{run_id}.json"

    def initial_prompt_path(self, swarm_id: str, worker_name: str) -> Path:
        """Operator-side storage for a worker's full initial prompt.

        Deliberately outside the board/swarm JSON: the prompt is not a board
        post and never enters wake packets or the ambient digest. The dashboard
        reads it explicitly via /api/prompt when the operator expands a welcome
        post.
        """
        return self.prompts_dir / str(swarm_id) / f"{worker_name}.initial.txt"

    def write_run_payload(self, run_id: str, payload: dict[str, Any]) -> Path:
        path = self.run_payload_path(run_id)
        self._atomic_write(path, payload)
        return path

    def read_run_payload(self, run_id: str) -> dict[str, Any] | None:
        path = self.run_payload_path(run_id)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, json.JSONDecodeError):
            return None

    def remove_run_payload(self, run_id: str) -> None:
        path = self.run_payload_path(run_id)
        try:
            path.unlink()
        except OSError:
            pass

    def read_state(self) -> dict[str, Any]:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {"activeSwarmId": None}
        except (OSError, json.JSONDecodeError):
            return {"activeSwarmId": None}

    def write_state(self, state: dict[str, Any]) -> None:
        self._atomic_write(self.state_path, state)

    def load_swarm(self, swarm_id: str, *, normalize: bool = True) -> dict[str, Any] | None:
        if not is_safe_id(swarm_id):
            return None
        path = self.swarm_path(swarm_id)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        if normalize:
            normalize_stale_workers(data)
        return data

    def save_swarm(self, swarm: dict[str, Any]) -> None:
        swarm["updatedAt"] = now_iso()
        self._atomic_write(self.swarm_path(str(swarm["id"])), swarm)

    def list_swarms(self) -> list[str]:
        try:
            return sorted(
                p.stem for p in self.swarms_dir.glob("*.json") if p.is_file()
            )
        except OSError:
            return []
