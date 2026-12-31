"""Swarm manager coordinating board posts, @mention wakes, worktrees, and models."""

from __future__ import annotations

import json
import os
import re
import signal
import time
import uuid
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from swarm.archive import archive_swarm, default_archive_home
from swarm.board import (
    DEFAULT_CHANNEL,
    append_post,
    archive_channel,
    create_board_state,
    create_channel,
    is_post_targeted_to_worker,
    list_channels,
    parse_resource_directives,
    read_board,
    read_worker_inbox,
    resolve_mention_targets,
    subscribe_channel,
    unsubscribe_channel,
)
from swarm.diagnostics import diagnose_swarm, record_failure
from swarm.models import (
    default_dsh_home,
    discover_models,
    parse_model_spec,
    public_models_view,
    write_model_patch,
)
from swarm.prompts import build_worker_initial_prompt, build_worker_wake_prompt
from swarm.resources import (
    auto_hold_slot,
    cancel_request,
    clear_worker_activity,
    create_resource_state,
    define_slot,
    ensure_resource_state,
    format_resource_board,
    grant_slot,
    list_activity,
    list_resources,
    release_auto_slot,
    release_all_for_worker,
    release_slot,
    remove_slot,
    request_slot,
    set_worker_activity,
)
from swarm.standby import is_info_only_text, is_standby_text, standby_note
from swarm.runner import (
    DEFAULT_IDLE_TIMEOUT_S,
    DEFAULT_TURN_TIMEOUT_S,
    spawn_detached_runner,
)
from swarm.store import SwarmStore, is_pid_alive, normalize_stale_workers, now_iso
from swarm.workspace import cleanup_workspace, prepare_workspace

WORKER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")
RESERVED_NAMES = frozenset({"all", "coordinator", "system"})
DEFAULT_MAX_HOPS = 50


def _default_max_hops() -> int:
    """Hop-limit safety cap; override with SWARM_MAX_HOPS (>= 1)."""
    raw = os.environ.get("SWARM_MAX_HOPS", "").strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    return DEFAULT_MAX_HOPS
RUNNER_BACKENDS = ("dsh", "native")
DEFAULT_RUNNER_BACKEND = "dsh"
RUNNER_BACKEND_CONFIG_NAME = "runner_backend.json"


def _normalize_runner_backend(value: Any) -> str | None:
    text = str(value or "").strip().lower()
    return text if text in RUNNER_BACKENDS else None


def resolve_runner_backend(
    store_home: str | Path,
    worker_name: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Resolve the per-worker runner backend without mutating any state.

    Precedence (matches runner.py):
      1. env ``SWARM_RUNNER_BACKEND`` (wins if both are set), then ``SWARM_RUNNER``
      2. ``$SWARM_BOARD_HOME/runner_backend.json`` -> ``workers[<name>]``
         (exact match only, matching runner.py) -> ``default``
      3. built-in default ``"dsh"``
    Only ``"dsh"`` / ``"native"`` are accepted (case-insensitive). Missing or
    malformed config, or an unknown value, falls back to ``"dsh"`` with a
    human-readable ``reason`` (never crashes a status/turn path).
    """
    env_map: Mapping[str, str] = os.environ if env is None else env
    if env is None:
        board_home = Path(store_home).expanduser()
    else:
        board_home = Path(str(env_map.get("SWARM_BOARD_HOME") or store_home)).expanduser()
    for key in ("SWARM_RUNNER_BACKEND", "SWARM_RUNNER"):
        raw = str(env_map.get(key) or "").strip()
        if raw:
            backend = _normalize_runner_backend(raw)
            if backend:
                return {"backend": backend, "source": "env", "key": key, "valid": True, "configPath": None, "reason": None}
            return {
                "backend": DEFAULT_RUNNER_BACKEND,
                "source": "env-invalid",
                "key": key,
                "valid": False,
                "configPath": None,
                "reason": f"invalid runner backend {raw!r} from env {key}; expected one of: dsh, native",
            }
    config_path = board_home / RUNNER_BACKEND_CONFIG_NAME
    data: Any = None
    try:
        if config_path.is_file():
            data = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        return {
            "backend": DEFAULT_RUNNER_BACKEND,
            "source": "config-invalid",
            "valid": True,
            "configPath": str(config_path),
            "reason": f"cannot read {RUNNER_BACKEND_CONFIG_NAME} ({type(exc).__name__}: {exc}); using default dsh",
        }
    if isinstance(data, dict):
        workers = data.get("workers") if isinstance(data.get("workers"), dict) else {}
        matched_key: str | None = None
        worker_value: Any = None
        if worker_name is not None and worker_name in workers:
            matched_key = worker_name
            worker_value = workers[worker_name]
        if matched_key is not None:
            backend = _normalize_runner_backend(worker_value)
            if backend:
                return {
                    "backend": backend,
                    "source": "config-worker",
                    "valid": True,
                    "worker": matched_key,
                    "configPath": str(config_path),
                    "reason": None,
                }
            return {
                "backend": DEFAULT_RUNNER_BACKEND,
                "source": "config-worker-invalid",
                "valid": False,
                "worker": matched_key,
                "configPath": str(config_path),
                "reason": f"invalid runner backend {worker_value!r} from {config_path} workers[{matched_key!r}]; expected one of: dsh, native",
            }
        if data.get("default") is not None:
            backend = _normalize_runner_backend(data.get("default"))
            if backend:
                return {
                    "backend": backend,
                    "source": "config-default",
                    "valid": True,
                    "configPath": str(config_path),
                    "reason": None,
                }
            return {
                "backend": DEFAULT_RUNNER_BACKEND,
                "source": "config-default-invalid",
                "valid": False,
                "configPath": str(config_path),
                "reason": f"invalid runner backend {data.get('default')!r} from {config_path} default; expected one of: dsh, native",
            }
    return {
        "backend": DEFAULT_RUNNER_BACKEND,
        "source": "default",
        "valid": True,
        "configPath": str(config_path),
        "reason": None,
    }


def _status_backend_view(resolved: Mapping[str, Any]) -> dict[str, Any]:
    """Copy a resolver result for status output, mapping invalid to "invalid"."""
    view = dict(resolved)
    if not view.get("valid", True):
        view["backend"] = "invalid"
    return view


METRICS_HISTORY_MAX = 120


def _finite_metric(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return float(value)


def metrics_cache_hit_pct(usage: Any) -> float | None:
    """Cache-read share of prompt input, matching dsh/ui (incl. cacheWrite + retry derivation)."""
    if not isinstance(usage, Mapping):
        return None
    def _n(key: str) -> float | None:
        v = _finite_metric(usage.get(key))
        return None if v is None else max(0.0, v)
    inp = _n("inputTokens") or 0.0
    write = _n("cacheWriteTokens") or 0.0
    read = _n("cacheReadTokens")
    total = _n("totalTokens")
    out = _n("outputTokens") or 0.0
    if total is not None and total > 0:
        derived = total - inp - out - write
        if derived >= 0 and (read is None or derived > read):
            read = derived
    if read is None:
        return None
    denom = inp + read + write
    return round(read / denom * 100.0, 2) if denom > 0 else None


def _metric_sample(worker: dict[str, Any], *, turn: Any = None, ts_ms: int | None = None) -> list[Any]:
    t = turn if isinstance(turn, int) and not isinstance(turn, bool) else worker.get("turnCount")
    turn_val = int(t) if isinstance(t, (int, float)) and not isinstance(t, bool) else 0
    return [
        int(ts_ms if ts_ms is not None else time.time() * 1000),
        turn_val,
        _finite_metric(worker.get("tokPerSec")),
        _finite_metric(worker.get("ttftMs")),
        metrics_cache_hit_pct(worker.get("usage")),
    ]


def _iso_ms(value: Any) -> int | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000)
    except (ValueError, TypeError):
        return None


def seed_worker_metrics_history(worker: dict[str, Any], *, include_current: bool = True) -> list[list[Any]]:
    """Seed a bounded history ring from latest turn stepMetrics (+ current metrics once)."""
    if not isinstance(worker, dict):
        return []
    existing = worker.get("metricsHistory")
    if isinstance(existing, list) and existing:
        return existing
    hist: list[list[Any]] = []
    stats = worker.get("dshStats") if isinstance(worker.get("dshStats"), Mapping) else {}
    written = _iso_ms(stats.get("writtenAt")) or int(time.time() * 1000)
    steps = stats.get("stepMetrics") if isinstance(stats.get("stepMetrics"), list) else []
    for m in steps:
        if not isinstance(m, Mapping):
            continue
        t = _finite_metric(m.get("tokPerSec"))
        ttft = _finite_metric(m.get("ttftMs"))
        cache = metrics_cache_hit_pct(m.get("usage"))
        if t is None and ttft is None and cache is None:
            continue
        turn = m.get("turn") if isinstance(m.get("turn"), (int, float)) and not isinstance(m.get("turn"), bool) else stats.get("turn")
        hist.append([written, int(turn or 0), t, ttft, cache])
    if include_current:
        cur = _metric_sample(worker, turn=stats.get("turn"))
        if any(v is not None for v in cur[2:]):
            if not hist or hist[-1][2:] != cur[2:]:
                hist.append(cur)
        if len(hist) == 1:
            hist.append(list(hist[0]))
    hist = hist[-METRICS_HISTORY_MAX:]
    if hist:
        worker["metricsHistory"] = hist
    return hist


def record_worker_metrics_sample(worker: dict[str, Any], *, turn: Any = None) -> list[list[Any]]:
    """Append one bounded sample when telemetry updated or a turn finished."""
    if not isinstance(worker, dict):
        return []
    hist = worker.get("metricsHistory")
    if not isinstance(hist, list) or not hist:
        hist = seed_worker_metrics_history(worker, include_current=False)
    if not isinstance(hist, list):
        hist = []
    sample = _metric_sample(worker, turn=turn)
    if any(v is not None for v in sample[2:]):
        if not hist:
            hist.append(list(sample))
        hist.append(sample)
        if len(hist) > METRICS_HISTORY_MAX:
            del hist[:-METRICS_HISTORY_MAX]
        worker["metricsHistory"] = hist
    return hist


AGENT_CALLSIGNS = (
    "knox",
    "vera",
    "dante",
    "milo",
    "zara",
    "rex",
    "niko",
    "juno",
    "cleo",
    "otto",
    "soren",
    "axel",
    "tara",
    "maya",
    "finn",
    "iris",
)


def _pick_callsign(used: set[str]) -> str:
    for name in AGENT_CALLSIGNS:
        if name not in used:
            used.add(name)
            return name
    suffix = 2
    while True:
        for name in AGENT_CALLSIGNS:
            candidate = f"{name}-{suffix}"
            if candidate not in used:
                used.add(candidate)
                return candidate
        suffix += 1


LauncherFn = Callable[[str, str, str, dict[str, Any]], int | None]


def _wakes_deferred() -> bool:
    """True when the caller runs inside a worker's DSH turn/tool sandbox.

    Peer runners spawned from inside a DSH tool call die when that tool call's
    sandbox/cgroup is torn down, so wakes from a worker turn are queued for the
    out-of-tree ticker (dispatch_pending_launches) instead of spawned directly.
    """
    return os.environ.get("SWARM_IN_WORKER_TURN") == "1"


def _default_launcher(
    store: SwarmStore, swarm_id: str, worker_name: str, payload: dict[str, Any]
) -> int:
    run_id = f"run-{uuid.uuid4().hex[:12]}"
    if isinstance(payload, dict):
        payload["_runId"] = run_id
    store.write_run_payload(run_id, payload)
    return spawn_detached_runner(store.home_dir, swarm_id, worker_name, run_id)


def _terminate_pid(pid: int | None, *, grace_s: float = 1.5) -> None:
    """Terminate a process group (SIGTERM, bounded grace, then SIGKILL).

    Guards against signalling this process or an obviously invalid pid; a
    caller that targets dsh should pass a grace >= dsh's 5s graceful-dispose
    bound (see runner.DEFAULT_KILL_GRACE_S) so session flushes can finish.
    """
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return
    if pid == os.getpid():
        return
    if not is_pid_alive(pid):
        return
    try:
        os.killpg(pid, signal.SIGTERM)
    except OSError:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            return
    deadline = time.monotonic() + max(0.0, float(grace_s))
    while is_pid_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.05)
    if is_pid_alive(pid):
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        # Reap/settle briefly so callers observe a dead pid promptly.
        settle = time.monotonic() + 0.5
        while is_pid_alive(pid) and time.monotonic() < settle:
            time.sleep(0.02)


def _compact_failure(failure: Any) -> dict[str, Any] | None:
    """Keep a bounded, JSON-safe structured failure for worker/failure ledger."""
    if not isinstance(failure, dict):
        return None
    out: dict[str, Any] = {}
    for key in (
        "kind", "category", "code", "status", "message", "requestId", "traceId",
        "retryable", "retryAfterMs", "reasonKind", "attempts", "exitCode", "signal",
    ):
        value = failure.get(key)
        if value is None:
            continue
        if key in {"message"}:
            value = str(value)[:800]
        out[key] = value
    return out or None


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return float(default)
    try:
        return float(raw)
    except ValueError:
        return float(default)


def _pid_started_epoch(pid: int) -> float | None:
    """Best-effort process start time (epoch seconds) from /proc/<pid>/stat."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="ignore")
        fields = raw.rsplit(")", 1)[1].split()
        start_ticks = int(fields[19])  # field 22 starttime (field 3 = state)
        clk = float(os.sysconf("SC_CLK_TCK"))
        btime = None
        for line in Path("/proc/stat").read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("btime "):
                btime = int(line.split()[1])
                break
        if btime is None:
            return None
        return float(btime) + start_ticks / clk
    except (OSError, ValueError, IndexError):
        return None


def _pidfile_matches_pid(pid: int, pid_file: Path) -> bool:
    """Reject a stale pidfile whose PID was recycled by a newer process."""
    try:
        mtime = pid_file.stat().st_mtime
    except OSError:
        return False
    started = _pid_started_epoch(pid)
    if started is None:
        return True  # cannot verify (non-Linux / restricted proc): trust alive pid
    # The process must have existed when the pidfile was written (allow small
    # clock/rounding tolerance). A process started well after the pidfile was
    # written is a recycled PID, not the dsh we recorded.
    return started <= mtime + 2.0


def _compact_retries(retries: Any, limit: int = 10) -> list[dict[str, Any]]:
    if not isinstance(retries, list):
        return []
    out: list[dict[str, Any]] = []
    for item in retries[-max(1, int(limit)):]:
        if not isinstance(item, dict):
            continue
        row: dict[str, Any] = {}
        for key in ("type", "attempt", "maxAttempts", "delayMs", "category", "code", "status", "retryAfterMs", "exitCode"):
            if item.get(key) is not None:
                row[key] = item.get(key)
        if item.get("message") is not None:
            row["message"] = str(item.get("message"))[:300]
        if row:
            out.append(row)
    return out


def _proc_children(ppid: int) -> list[int]:
    """Best-effort Linux child-PID lookup for steering a worker's dsh process."""
    children: list[int] = []
    if not isinstance(ppid, int) or ppid <= 0:
        return children
    try:
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                raw = (entry / "stat").read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            close = raw.rfind(")")
            if close < 0:
                continue
            fields = raw[close + 2 :].split()
            if len(fields) >= 2 and fields[1].isdigit() and int(fields[1]) == ppid:
                children.append(int(entry.name))
    except OSError:
        pass
    return children


def _parse_iso_dt(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


class SwarmManager:
    """High-level coordinator over a :class:`SwarmStore`."""

    def __init__(
        self,
        store: SwarmStore,
        *,
        swarm_id: str | None = None,
        dsh_home: str | Path | None = None,
        max_hops: int | None = None,
        launcher: LauncherFn | None = None,
        turn_timeout_s: float | None = None,
        idle_timeout_s: float | None = None,
        create_if_missing: bool = True,
        runner_max_retries: int | None = None,
        retry_base_delay_s: float | None = None,
        retry_max_delay_s: float | None = None,
        kill_grace_s: float | None = None,
    ) -> None:
        self.store = store
        self.dsh_home = Path(dsh_home) if dsh_home is not None else default_dsh_home()
        self.max_hops = int(max_hops) if max_hops is not None else _default_max_hops()
        self.create_if_missing = bool(create_if_missing)
        if turn_timeout_s is None:
            turn_timeout_s = float(os.environ.get("SWARM_TURN_TIMEOUT_S", DEFAULT_TURN_TIMEOUT_S))
        if idle_timeout_s is None:
            idle_timeout_s = float(os.environ.get("SWARM_IDLE_TIMEOUT_S", DEFAULT_IDLE_TIMEOUT_S))
        self.turn_timeout_s = float(turn_timeout_s)
        self.idle_timeout_s = float(idle_timeout_s)
        if runner_max_retries is None:
            raw_retries = os.environ.get("SWARM_RUNNER_MAX_RETRIES", "").strip()
            try:
                runner_max_retries = int(raw_retries) if raw_retries else 3
            except ValueError:
                runner_max_retries = 3
        self.runner_max_retries = max(0, int(runner_max_retries))
        self.retry_base_delay_s = (
            float(retry_base_delay_s)
            if retry_base_delay_s is not None
            else _env_float("SWARM_RUNNER_RETRY_BASE_DELAY_S", 0.5)
        )
        self.retry_max_delay_s = (
            float(retry_max_delay_s)
            if retry_max_delay_s is not None
            else _env_float("SWARM_RUNNER_RETRY_MAX_DELAY_S", 30.0)
        )
        self.kill_grace_s = (
            float(kill_grace_s)
            if kill_grace_s is not None
            else _env_float("SWARM_RUNNER_KILL_GRACE_S", 6.0)
        )
        self._custom_launcher = launcher
        self.active_swarm_id: str | None = None
        self._init(swarm_id=swarm_id)

    def _init(self, *, swarm_id: str | None = None) -> None:
        with self.store.locked():
            if swarm_id:
                loaded = self.store.load_swarm(swarm_id, normalize=False)
                if loaded is None:
                    raise ValueError(f'Unknown swarm "{swarm_id}"')
                if normalize_stale_workers(loaded):
                    self.store.save_swarm(loaded)
                self.active_swarm_id = swarm_id
                return
            state = self.store.read_state()
            active = state.get("activeSwarmId")
            if isinstance(active, str) and active:
                loaded = self.store.load_swarm(active, normalize=False)
                if loaded is not None:
                    if normalize_stale_workers(loaded):
                        self.store.save_swarm(loaded)
                    self.active_swarm_id = active
                    return
            if self.create_if_missing:
                self._create_swarm_locked(title="", cwd=str(Path.cwd()))
            else:
                self.active_swarm_id = None

    def _create_swarm_locked(self, *, title: str = "", cwd: str | None = None) -> dict[str, Any]:
        sid = f"sw-{uuid.uuid4().hex[:8]}"
        swarm: dict[str, Any] = {
            "id": sid,
            "title": str(title or "").strip(),
            "cwd": str(cwd or Path.cwd()),
            "createdAt": now_iso(),
            "updatedAt": now_iso(),
            "board": create_board_state(),
            "resources": create_resource_state(),
            "workers": {},
        }
        self.store.save_swarm(swarm)
        self.store.write_state({"activeSwarmId": sid})
        self.active_swarm_id = sid
        return swarm

    def _load_locked(self, swarm_id: str | None = None) -> dict[str, Any]:
        sid = swarm_id or self.active_swarm_id
        if not sid:
            return self._create_swarm_locked()
        swarm = self.store.load_swarm(sid, normalize=False)
        if swarm is None:
            return self._create_swarm_locked()
        if normalize_stale_workers(swarm):
            self.store.save_swarm(swarm)
        ensure_resource_state(swarm)
        return swarm

    def _launch(self, swarm_id: str, worker_name: str, payload: dict[str, Any]) -> int | None:
        if self._custom_launcher is not None:
            return self._custom_launcher(swarm_id, worker_name, str(payload.get("prompt") or ""), payload)
        return _default_launcher(self.store, swarm_id, worker_name, payload)

    def _validate_worker_name(self, name: str) -> str:
        n = str(name or "").strip().lower()
        if not WORKER_NAME_RE.match(n) or n in RESERVED_NAMES or n.startswith("coordinator-"):
            raise ValueError(
                f'Invalid worker name "{name}". Use lowercase a-z, 0-9, -, _ (1-24 chars), '
                'starting with a-z/0-9; not "all", "coordinator", or "coordinator-*".'
            )
        return n

    def _resolve_selector(self, swarm: dict[str, Any], name: str) -> list[dict[str, Any]]:
        workers = swarm.get("workers", {})
        if not name or name == "all":
            return [w for w in workers.values() if w.get("state") != "killed"]
        if name in workers:
            return [workers[name]]
        prefix = f"{name}-"
        group = [
            w
            for w in workers.values()
            if str(w["name"]).startswith(prefix) and str(w["name"])[len(prefix) :].isdigit()
        ]
        if group:
            return group
        raise ValueError(f'Unknown worker or group "{name}"')

    def _worker_channels(self, swarm: dict[str, Any], worker_name: str) -> list[str]:
        chs = [DEFAULT_CHANNEL]
        for ch_name, meta in swarm.get("board", {}).get("channels", {}).items():
            if ch_name != DEFAULT_CHANNEL and worker_name in (meta.get("subscribers") or []):
                chs.append(ch_name)
        return chs

    def _build_fork_context(self, swarm: dict[str, Any], source_name: str) -> str | None:
        posts = swarm.get("board", {}).get("posts", [])
        authored = [p for p in posts if p.get("from") == source_name]
        relevant = authored[-5:] if authored else posts[-5:]
        if not relevant:
            return None
        lines = [f'Forked from "{source_name}". Recent board context:']
        for p in relevant:
            lines.append(f"#{p['seq']} [{p['channel']}] {p['from']}: {str(p['text'])[:1000]}")
        return "\n".join(lines)

    def _active_roster(
        self, swarm: dict[str, Any], exclude_name: str | None = None
    ) -> list[dict[str, Any]]:
        running_by_worker: dict[str, list[dict[str, str]]] = {}
        for item in list_activity(ensure_resource_state(swarm)):
            wname = str(item.get("worker") or "")
            if wname:
                running_by_worker.setdefault(wname, []).append(
                    {
                        "kind": str(item.get("kind") or "cpu"),
                        "task": str(item.get("task") or ""),
                    }
                )
        roster: list[dict[str, Any]] = []
        for w in swarm.get("workers", {}).values():
            wname = str(w.get("name") or "")
            if w.get("state") == "killed" or not wname or wname == exclude_name:
                continue
            entry: dict[str, Any] = {
                "name": wname,
                "role": w.get("role") or "",
                "state": w.get("state") or "waiting",
                "channels": self._worker_channels(swarm, wname),
            }
            if running_by_worker.get(wname):
                entry["activity"] = running_by_worker[wname][:2]
            roster.append(entry)
        roster.sort(key=lambda r: r["name"])
        return roster

    def _sync_worker_activity(
        self,
        swarm: dict[str, Any],
        worker: dict[str, Any],
        active_tools: Any,
        *,
        finalize: bool = False,
    ) -> None:
        """Mirror a worker's in-flight commands onto the Compute Board.

        CPU activity lists every running command; GPU-looking commands also
        auto-claim a free GPU slot (never stealing an explicit hold). Auto holds
        are released when the worker's turn ends.
        """
        resources = ensure_resource_state(swarm)
        wname = str(worker.get("name") or "")
        entries: list[dict[str, Any]] = []
        if isinstance(active_tools, dict):
            for call_id, info in active_tools.items():
                if not isinstance(info, dict):
                    continue
                task = str(info.get("task") or "").strip()
                if not task:
                    continue
                entries.append(
                    {
                        "worker": wname,
                        "kind": "gpu" if info.get("gpu") else "cpu",
                        "task": task[:120],
                        "command": str(info.get("command") or "")[:400],
                        "sticky": bool(info.get("sticky")),
                        "since": str(info.get("startedAt") or now_iso()),
                        "callId": str(call_id),
                    }
                )
        set_worker_activity(resources, wname, entries)
        gpu_running = [e for e in entries if e["kind"] == "gpu"]
        if gpu_running:
            worker["gpuAutoHeld"] = auto_hold_slot(
                resources,
                slot="gpu",
                worker=wname,
                task=gpu_running[0]["task"],
                since=gpu_running[0].get("since"),
            )
            if any(e.get("sticky") for e in gpu_running):
                worker["gpuSticky"] = True
        if finalize:
            slot = (resources.get("slots") or {}).get("gpu") or {}
            still_auto = bool(slot.get("autoHeld") and slot.get("holder") == wname)
            if worker.get("gpuSticky") and still_auto:
                # A detached remote job keeps running after the turn; keep the hold.
                worker["gpuAutoHeld"] = True
            else:
                if worker.get("gpuAutoHeld"):
                    release_auto_slot(resources, slot="gpu", worker=wname)
                worker["gpuAutoHeld"] = False
                worker["gpuSticky"] = False

    def _apply_resource_directives(
        self, swarm: dict[str, Any], *, from_name: str, text: str
    ) -> list[dict[str, Any]]:
        if from_name in {"coordinator", "system"}:
            return []
        resources = ensure_resource_state(swarm)
        changes: list[dict[str, Any]] = []
        for d in parse_resource_directives(text):
            try:
                if d["op"] == "request":
                    res = request_slot(
                        resources,
                        slot=d["slot"],
                        worker=from_name,
                        task=d.get("task", ""),
                        priority=d.get("priority", "normal"),
                    )
                    changes.append({**d, **res})
                elif d["op"] == "release":
                    res = release_slot(resources, slot=d["slot"], worker=from_name, force=False)
                    changes.append({**d, **res})
                elif d["op"] == "cancel":
                    res = cancel_request(resources, slot=d["slot"], worker=from_name)
                    changes.append({**d, **res})
            except ValueError:
                pass
        return changes

    def _unread_for_worker(self, swarm: dict[str, Any], worker: dict[str, Any]) -> list[dict[str, Any]]:
        last_seen = int(worker.get("lastSeenSeq") or 0)
        worker_channels = self._worker_channels(swarm, worker["name"])
        return read_worker_inbox(
            swarm["board"],
            since=last_seen,
            worker_name=worker["name"],
            worker_channels=worker_channels,
            limit=50,
        )["posts"]

    _AMBIENT_WAKE_LIMIT = 25
    _ATTACHMENT_ID_RE = re.compile(r"^[0-9a-f]{32}$")
    _ATTACHMENT_MAX_PER_TURN = 8
    _ATTACHMENT_MAX_BYTES = 10 * 1024 * 1024
    _ATTACHMENT_MAX_TOTAL_BYTES = 20 * 1024 * 1024

    def _resolve_post_attachments(self, posts: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
        """Resolve board post attachment refs to absolute files for the native runner.

        Returns None when there are no valid attachments so text-only launches keep
        the exact legacy payload shape. Files are read from the board home
        attachments/ store (never a caller-supplied path).
        """
        seen: set[str] = set()
        out: list[dict[str, Any]] = []
        total = 0
        adir = (self.store.home_dir / "attachments").resolve()
        # Keep the newest suffix when over the per-turn caps (deterministic,
        # matching the wire layer's oldest-first offload) and restore the
        # chronological order before returning.
        for post in reversed(posts):
            raw_atts = post.get("attachments") if isinstance(post, dict) else None
            if not isinstance(raw_atts, list):
                continue
            for att in reversed(raw_atts):
                if not isinstance(att, dict):
                    continue
                att_id = str(att.get("id") or "")
                if not self._ATTACHMENT_ID_RE.match(att_id) or att_id in seen:
                    continue
                try:
                    path = (adir / att_id).resolve()
                    path.relative_to(adir)
                    if path.is_symlink() or not path.is_file():
                        continue
                    size = path.stat().st_size
                except (OSError, ValueError):
                    continue
                if size <= 0 or size > self._ATTACHMENT_MAX_BYTES:
                    continue
                if len(out) >= self._ATTACHMENT_MAX_PER_TURN or total + size > self._ATTACHMENT_MAX_TOTAL_BYTES:
                    out.reverse()
                    return out or None
                seen.add(att_id)
                total += size
                out.append(
                    {
                        "id": att_id,
                        "filename": str(att.get("filename") or f"{att_id}"),
                        "mediaType": str(att.get("mediaType") or ""),
                        "path": str(path),
                    }
                )
        out.reverse()
        return out or None

    @staticmethod
    def _is_wake_control_post(post: dict[str, Any]) -> bool:
        """Ticker/timer/steer control posts are mechanics, not room chatter."""
        if post.get("from") != "coordinator":
            return False
        text = str(post.get("text") or "")
        return any(tag in text for tag in ("[tick]", "[timer]", "[coordinator][steer]", "[steer]"))

    def _wake_prompt_data(
        self,
        swarm: dict[str, Any],
        worker: dict[str, Any],
        trigger_post: dict[str, Any] | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
        """All unread posts for a wake: (directed, ambient, ambient_truncated).

        A wake delivers the whole room since the worker's last *delivered* seq:
        directed posts (@all/@me/timer) are the wake trigger; everything else
        (untagged chat, peer-to-peer messages, operator notes) is ambient
        context so the worker is aware of the board without a separate wake or
        a manual ``swarm read``. Self posts and ticker/timer/steer control posts
        are excluded from ambient. Ambient is capped for context hygiene; the
        full board remains available via ``swarm read``.
        """
        last_seen = int(worker.get("lastSeenSeq") or 0)
        name = worker["name"]
        channels = self._worker_channels(swarm, name)
        directed: list[dict[str, Any]] = []
        ambient: list[dict[str, Any]] = []
        for post in swarm["board"].get("posts", []):
            if int(post.get("seq", 0)) <= last_seen:
                continue
            if post.get("from") == name:
                continue
            if is_post_targeted_to_worker(post, name, channels):
                directed.append(post)
            elif not self._is_wake_control_post(post):
                ambient.append(post)
        if trigger_post is not None and int(trigger_post.get("seq", 0)) > last_seen:
            tseq = trigger_post.get("seq")
            if all(p.get("seq") != tseq for p in directed) and all(p.get("seq") != tseq for p in ambient):
                directed.append(trigger_post)
        truncated = len(ambient) > self._AMBIENT_WAKE_LIMIT
        ambient = ambient[-self._AMBIENT_WAKE_LIMIT :]
        return directed[-50:], ambient, truncated

    _ROOM_RECENT_FULL = 12
    _ROOM_MILESTONE_FULL = 6
    _ROOM_INDEX_CHARS = 100
    _ROOM_MILESTONE_TAGS = (
        "[done]",
        "[blocked]",
        "[VERIFIED]",
        "[sentinel][alert]",
        "[sentinel][warn]",
        "[sentinel][info]",
    )

    @staticmethod
    def _history_line(post: dict[str, Any]) -> str:
        return f"#{post.get('seq')} [{post.get('channel')}] {post.get('from')}: {post.get('text')}"

    def _history_headline(self, post: dict[str, Any]) -> str:
        text = " ".join(str(post.get("text") or "").split())
        if len(text) > self._ROOM_INDEX_CHARS:
            text = text[: self._ROOM_INDEX_CHARS].rstrip() + " …"
        return f"#{post.get('seq')} [{post.get('channel')}] {post.get('from')}: {text}"

    def _room_history(self, swarm: dict[str, Any], *, exclude_name: str | None = None) -> str:
        """Balanced one-time onboarding map for a brand-new worker.

        Not a full raw dump and not a tiny sample: every non-control post is
        represented. Recent posts and the latest key milestones arrive as full
        text; all remaining posts arrive as a complete one-line headline index
        (oldest -> newest) with a one-command pointer to their full text. Later
        wakes carry only new unread posts, so the map is paid once and stays in
        the agent's chat history / KV cache.
        """
        board = swarm.get("board") or {}
        eligible: list[dict[str, Any]] = []
        for post in board.get("posts") or []:
            if not isinstance(post, dict):
                continue
            if exclude_name and post.get("from") == exclude_name:
                continue
            if self._is_wake_control_post(post):
                continue
            if not str(post.get("text") or "").strip():
                continue
            eligible.append(post)
        if not eligible:
            return "No prior board activity yet — you are joining an empty room."

        recent = eligible[-self._ROOM_RECENT_FULL :]
        recent_seqs = {int(p.get("seq") or 0) for p in recent}
        milestones = [
            p
            for p in eligible
            if int(p.get("seq") or 0) not in recent_seqs
            and any(tag in str(p.get("text") or "") for tag in self._ROOM_MILESTONE_TAGS)
        ][-self._ROOM_MILESTONE_FULL :]
        full_seqs = recent_seqs | {int(p.get("seq") or 0) for p in milestones}
        index = [p for p in eligible if int(p.get("seq") or 0) not in full_seqs]

        title = swarm.get("title") or swarm.get("id") or "room"
        head = int(board.get("headSeq", 0))
        out = [
            f'One-time onboarding map — room "{title}", {len(eligible)} posts so far (latest #{head}). '
            "You are joining mid-stream; this is history, not a new request.",
            "How to read this map: recent posts and latest key milestones are full text; every other post is a one-line "
            "headline in the complete index (oldest → newest). Pull any older full text with "
            "`$SWARM_CLI swarm read --since <seq-1> --channel '*' --limit 1`; do not re-read the whole board — "
            "later wakes carry only new posts since your last turn, and this map stays in your chat history/KV cache.",
            "",
            f"[Recent posts — full text, newest last]",
        ]
        out.extend(self._history_line(p) for p in recent)
        if milestones:
            out.extend(["", "[Key milestone receipts/alerts — full text, older, newest last]"])
            out.extend(self._history_line(p) for p in milestones)
        if index:
            out.extend(
                [
                    "",
                    f"[Complete post index — {len(index)} remaining posts, oldest → newest; headline ≤{self._ROOM_INDEX_CHARS} chars]",
                ]
            )
            out.extend(self._history_headline(p) for p in index)
        out.extend(
            [
                "",
                "End of onboarding map. Later wakes carry only new unread posts (directed + capped ambient); "
                "full history stays on disk via `swarm read --since <seq>`.",
            ]
        )
        return "\n".join(out)

    def runner_backend(self, worker_name: str | None = None) -> dict[str, Any]:
        """Resolved runner backend (dsh|native) for a worker, with source/reason."""
        return resolve_runner_backend(self.store.home_dir, worker_name)

    def _build_launch_payload(
        self,
        *,
        prompt: str,
        incoming_hop: int,
        post_channel: str | None = None,
        extra_env: dict[str, str] | None = None,
        extra_paths: list[str] | None = None,
        attachments: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "prompt": prompt,
            "incomingHop": int(incoming_hop),
            "postChannel": post_channel or DEFAULT_CHANNEL,
            "dshBin": os.environ.get("DSH_BIN") or "dsh",
            "turnTimeoutS": self.turn_timeout_s,
            "idleTimeoutS": self.idle_timeout_s,
            "maxRetries": self.runner_max_retries,
            "retryBaseDelayS": self.retry_base_delay_s,
            "retryMaxDelayS": self.retry_max_delay_s,
            "killGraceS": self.kill_grace_s,
        }
        if extra_env:
            payload["extraEnv"] = dict(extra_env)
        if extra_paths:
            payload["extraPaths"] = list(extra_paths)
        if attachments:
            payload["attachments"] = [dict(a) for a in attachments]
        return payload

    def _wake_worker_locked(
        self,
        swarm: dict[str, Any],
        worker: dict[str, Any],
        *,
        prompt: str,
        incoming_hop: int,
        post_channel: str | None = None,
        attachments: list[dict[str, Any]] | None = None,
    ) -> None:
        resources = ensure_resource_state(swarm)
        clear_worker_activity(resources, worker["name"])
        if not worker.get("gpuSticky"):
            release_auto_slot(resources, slot="gpu", worker=worker["name"])
            worker["gpuAutoHeld"] = False
        # Never show the previous turn's numbers while a new turn is booting.
        worker["ttftMs"] = None
        worker["tokPerSec"] = None
        worker["dshStats"] = None
        # A new turn clears the previous turn's transient error; failures stay in
        # logs/failures.jsonl for diagnosis.
        worker["lastError"] = None
        worker["lastStderr"] = ""
        worker["lastFailure"] = None
        worker["lastRetries"] = []
        worker["lastAttempts"] = None
        worker["lastSeenSeq"] = int(swarm["board"].get("headSeq", 0))
        worker["pendingWake"] = None
        worker["standby"] = None
        worker["state"] = "working"
        worker["currentRunStartedAt"] = now_iso()
        worker["lastActivityAt"] = worker["currentRunStartedAt"]
        payload = self._build_launch_payload(
            prompt=prompt,
            incoming_hop=incoming_hop,
            post_channel=post_channel,
            extra_env=worker.get("extraEnv"),
            extra_paths=worker.get("extraPaths"),
            attachments=attachments,
        )
        if _wakes_deferred():
            # Defer the spawn to the ticker process: writing the run payload and
            # queueing the launch keeps the state machine identical (worker is
            # "working" with runnerPid=None until the ticker spawns the runner).
            run_id = f"run-{uuid.uuid4().hex[:12]}"
            self.store.write_run_payload(run_id, payload)
            queue = swarm.setdefault("launchQueue", [])
            queue.append({"worker": worker["name"], "runId": run_id, "enqueuedAt": now_iso()})
            worker["runnerPid"] = None
            worker["launchQueuedAt"] = now_iso()
            worker["currentRunId"] = run_id
            return
        try:
            pid = self._launch(swarm["id"], worker["name"], payload)
            worker["currentRunId"] = payload.get("_runId")
        except Exception as exc:
            try:
                record_failure(
                    self.store,
                    swarm["id"],
                    worker=worker["name"],
                    kind="runner_spawn_failed",
                    error=f"{type(exc).__name__}: {exc}",
                )
            except Exception:  # noqa: BLE001
                pass
            raise
        worker["runnerPid"] = pid

    def recover_orphaned_runs(self) -> dict[str, Any]:
        """Requeue (at most once) run payloads orphaned by a crashed runner.

        The runner keeps its run payload until the turn finishes and clears
        ``worker["currentRunId"]`` in ``finish_worker_turn``. A payload that
        still exists for a non-killed worker whose runner is gone (SIGKILL /
        scope teardown) is an orphaned turn. Requeue it once through the
        ticker's launchQueue with the original prompt/hop (so no board post or
        hop count is duplicated); if a recovered attempt crashes again, stop
        the worker with a recorded failure and remove the payload instead of
        looping forever. Safe to call from the ticker on every tick.
        """
        recovered: list[dict[str, Any]] = []
        abandoned: list[str] = []
        abandoned_records: list[dict[str, Any]] = []
        swarm_id_for_ledger: str | None = None
        with self.store.locked():
            swarm = self._load_locked()
            swarm_id_for_ledger = str(swarm.get("id") or self.active_swarm_id or "")
            queue = swarm.setdefault("launchQueue", [])
            if not isinstance(queue, list):
                queue = []
                swarm["launchQueue"] = queue
            queued_ids = {
                str(item.get("runId"))
                for item in queue
                if isinstance(item, dict) and item.get("runId")
            }
            changed = False
            for worker in swarm.get("workers", {}).values():
                if not isinstance(worker, dict):
                    continue
                if worker.get("state") == "killed":
                    continue
                run_id = worker.get("currentRunId")
                if not run_id or str(run_id) in queued_ids:
                    continue
                runner_pid = worker.get("runnerPid")
                if worker.get("state") == "working" and isinstance(runner_pid, int) and runner_pid > 0 and is_pid_alive(runner_pid):
                    continue
                payload = self.store.read_run_payload(str(run_id))
                if not payload:
                    worker["currentRunId"] = None
                    changed = True
                    continue
                recovery_count = int(payload.get("_recoveryCount") or 0)
                if recovery_count >= 1:
                    wname = str(worker.get("name") or "")
                    err_text = "runner crashed before turn completion; recovery limit reached"
                    worker["currentRunId"] = None
                    worker["runnerPid"] = None
                    worker["currentRunStartedAt"] = None
                    worker["launchQueuedAt"] = None
                    worker["pendingWake"] = None
                    worker["state"] = "stopped"
                    worker["lastError"] = err_text
                    abandoned.append(wname)
                    abandoned_records.append({
                        "worker": wname,
                        "runId": str(run_id),
                        "recoveryCount": recovery_count,
                        "error": err_text,
                        "turn": int(worker.get("turnCount") or 0),
                        "incomingHop": payload.get("incomingHop"),
                    })
                    try:
                        self.store.remove_run_payload(str(run_id))
                    except OSError:
                        pass
                    changed = True
                    continue
                payload["_recoveryCount"] = recovery_count + 1
                try:
                    self.store.write_run_payload(str(run_id), payload)
                except OSError:
                    continue
                worker["runnerPid"] = None
                worker["currentRunStartedAt"] = None
                worker["pendingWake"] = None
                worker["steerRequested"] = False
                worker["state"] = "working"
                worker["launchQueuedAt"] = now_iso()
                queue.append({
                    "worker": worker.get("name"),
                    "runId": str(run_id),
                    "enqueuedAt": now_iso(),
                    "recovered": True,
                })
                queued_ids.add(str(run_id))
                recovered.append({"worker": worker.get("name"), "runId": str(run_id)})
                changed = True
            if changed:
                self.store.save_swarm(swarm)
        # Record an audit row for every abandoned recovered run (outside the
        # board lock so the failures ledger write cannot stall board access).
        if swarm_id_for_ledger:
            for rec in abandoned_records:
                try:
                    record_failure(
                        self.store,
                        swarm_id_for_ledger,
                        worker=rec["worker"],
                        kind="runner_crash",
                        error=rec["error"],
                        turn=rec.get("turn"),
                        incoming_hop=rec.get("incomingHop"),
                        extra={
                            "runId": rec["runId"],
                            "recoveryCount": rec["recoveryCount"],
                            "category": "recovery_limit",
                        },
                    )
                except Exception:  # noqa: BLE001
                    pass
        return {"recovered": recovered, "abandoned": abandoned}

    def dispatch_pending_launches(self) -> dict[str, Any]:
        """Spawn peer wakes deferred by worker-turn callers (run by the ticker).

        The ticker is started by the coordinator/operator outside every worker's
        DSH sandbox, so runners it spawns survive the triggering worker's turn
        teardown.  Returns {"launched": [...], "failures": [...]}.
        """
        if not self.active_swarm_id:
            return {"launched": [], "failures": []}
        if _wakes_deferred():
            return {"launched": [], "failures": [], "deferred": True}
        recovered = self.recover_orphaned_runs().get("recovered") or []
        launched: list[dict[str, Any]] = []
        failures: list[dict[str, Any]] = []
        while True:
            item: dict[str, Any] = {}
            swarm_id = self.active_swarm_id
            worker_name = run_id = ""
            with self.store.locked():
                swarm = self._load_locked()
                queue = swarm.get("launchQueue") or []
                if not queue:
                    return {"launched": launched, "failures": failures, **({"recovered": recovered} if recovered else {})}
                raw = queue.pop(0)
                item = raw if isinstance(raw, dict) else {}
                swarm_id = str(swarm.get("id") or self.active_swarm_id)
                worker_name = str(item.get("worker") or "")
                run_id = str(item.get("runId") or "")
                worker = swarm.get("workers", {}).get(worker_name)
                if not worker or worker.get("state") == "killed" or not run_id:
                    swarm["launchQueue"] = queue
                    self.store.save_swarm(swarm)
                    continue
                worker["launchQueuedAt"] = now_iso()
                swarm["launchQueue"] = queue
                self.store.save_swarm(swarm)
            try:
                pid = spawn_detached_runner(self.store.home_dir, swarm_id, worker_name, run_id)
            except Exception as exc:  # noqa: BLE001
                failures.append({"worker": worker_name, "runId": run_id, "error": str(exc)})
                try:
                    record_failure(
                        self.store, swarm_id, worker=worker_name,
                        kind="runner_spawn_failed", error=f"{type(exc).__name__}: {exc}",
                    )
                except Exception:  # noqa: BLE001
                    pass
                with self.store.locked():
                    swarm = self._load_locked()
                    worker = swarm.get("workers", {}).get(worker_name)
                    if worker:
                        worker["runnerPid"] = None
                        worker["launchQueuedAt"] = None
                        worker["currentRunId"] = None
                        worker["state"] = "waiting"
                        worker["lastError"] = f"runner_spawn_failed: {exc}"
                    self.store.save_swarm(swarm)
                continue
            with self.store.locked():
                swarm = self._load_locked()
                worker = swarm.get("workers", {}).get(worker_name)
                if worker:
                    worker["runnerPid"] = pid
                    worker["launchQueuedAt"] = None
                    worker["currentRunId"] = run_id
                self.store.save_swarm(swarm)
            launched.append({"worker": worker_name, "runId": run_id, "pid": pid})

    def _resolve_workbench_binding(
        self,
        *,
        wb_id: str,
        role: str,
        project: str | None,
        pack_root: Path | None,
    ) -> dict[str, Any]:
        import brief as brief_tool
        import workbench as wb_tool

        pack = Path(pack_root).resolve() if pack_root is not None else Path(__file__).resolve().parents[2]
        meta = wb_tool.load_meta(pack, wb_id)
        env_map, extra_paths = wb_tool.resolve_env_map(pack, meta)
        resolved_project = str(project or meta.get("project") or "")
        extra_env = {**env_map, "SWARM_SWARM_MODE": "1"}
        role_packet: str | None = None
        clean_role = str(role or "").strip()
        if clean_role in brief_tool.ROLES:
            built = brief_tool.build_brief(
                pack,
                clean_role,
                project=resolved_project,
                wb_id=wb_id,
            )
            role_packet = str(built.get("prompt") or "")
        return {
            "wbId": str(meta.get("wb_id") or wb_id),
            "project": resolved_project,
            "workspacePath": str(env_map.get("SWARM_WORKDIR") or ""),
            "extraEnv": extra_env,
            "extraPaths": list(extra_paths),
            "rolePacket": role_packet,
        }

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def reset(self, *, title: str = "", cwd: str | None = None) -> dict[str, Any]:
        with self.store.locked():
            # Keep the previous swarm's logs/board before switching away from it.
            old_id = self.store.read_state().get("activeSwarmId")
            if isinstance(old_id, str) and old_id:
                old = self.store.load_swarm(old_id, normalize=False)
                if old and (
                    old.get("workers") or (old.get("board") or {}).get("posts")
                ):
                    try:
                        archive_swarm(self.store, old_id)
                    except Exception:  # noqa: BLE001 - archiving is best-effort
                        pass
            swarm = self._create_swarm_locked(title=title, cwd=cwd)
            return {"swarmId": swarm["id"], "title": swarm["title"], "cwd": swarm["cwd"]}

    def set_title(self, title: str) -> dict[str, Any]:
        with self.store.locked():
            swarm = self._load_locked()
            swarm["title"] = str(title or "").strip()
            self.store.save_swarm(swarm)
            return {"swarmId": swarm["id"], "title": swarm["title"]}

    def list_models(self, *, all_models: bool = False) -> dict[str, Any]:
        """Return the public provider/model catalog.

        ``all_models`` is accepted only for CLI/back-compat: the catalog always
        contains every discovered model (tagged with ``defaultModel``), so the
        former conditional branch was a no-op.
        """
        return public_models_view(
            discover_models(self.dsh_home, board_home=self.store.home_dir)
        )

    def channel(
        self,
        op: str,
        *,
        channel: str | None = None,
        topic: str = "",
        name: str | None = None,
    ) -> dict[str, Any]:
        with self.store.locked():
            swarm = self._load_locked()
            board = swarm["board"]
            if op == "create":
                if not channel:
                    raise ValueError("channel name is required for create")
                ch = create_channel(board, name=channel, topic=topic, creator="coordinator")
                self.store.save_swarm(swarm)
                return {"op": op, "channel": ch}
            if op == "list":
                return {"op": op, "channels": list_channels(board)}
            if op == "subscribe":
                if not channel or not name:
                    raise ValueError("channel and worker name are required for subscribe")
                targets = [w for w in self._resolve_selector(swarm, name) if w.get("state") != "killed"]
                for w in targets:
                    subscribe_channel(board, channel, w["name"])
                self.store.save_swarm(swarm)
                return {"op": op, "channel": channel, "subscribed": [w["name"] for w in targets]}
            if op == "unsubscribe":
                if not channel or not name:
                    raise ValueError("channel and worker name are required for unsubscribe")
                targets = self._resolve_selector(swarm, name)
                for w in targets:
                    unsubscribe_channel(board, channel, w["name"])
                self.store.save_swarm(swarm)
                return {"op": op, "channel": channel, "unsubscribed": [w["name"] for w in targets]}
            if op == "archive":
                if not channel:
                    raise ValueError("channel name is required for archive")
                ch = archive_channel(board, channel)
                self.store.save_swarm(swarm)
                return {"op": op, "channel": ch}
            raise ValueError(
                f'Unknown channel op "{op}". Expected create, list, subscribe, unsubscribe, or archive.'
            )

    def add(
        self,
        *,
        name: str = "auto",
        brief: str,
        role: str = "",
        model: str | None = None,
        profile: str = "headless",
        workspace: str = "inherit",
        cwd: str | None = None,
        base_ref: str = "HEAD",
        wb_id: str | None = None,
        project: str | None = None,
        pack_root: Path | None = None,
        permission_mode: str = "danger-full-access",
        channels: list[str] | None = None,
        n: int = 1,
        tasks: list[str] | None = None,
        fork: str | None = None,
    ) -> dict[str, Any]:
        raw_name = str(name or "").strip().lower()
        auto_name = not raw_name or raw_name == "auto"
        base_name = None if auto_name else self._validate_worker_name(raw_name)
        clean_brief = (brief or "").strip()
        if not clean_brief:
            raise ValueError("brief is required when adding a worker")

        catalog = discover_models(self.dsh_home, board_home=self.store.home_dir)
        default_model_info = catalog.get("defaultModel") or {}
        default_provider = default_model_info.get("provider") or "opencode-go"
        normalized_model = model.strip() if model else default_model_info.get("spec")
        patch_model_spec = model.strip() if model else None
        if (
            not patch_model_spec
            and default_model_info.get("profile") == "overlay"
            and normalized_model
        ):
            # Overlay defaultModel differs from the dsh profile default, so new
            # workers need a patch to pick it up.
            patch_model_spec = normalized_model

        # Keep placeholder slices when auto_name; actual unique callsigns are picked under store lock.
        specs: list[tuple[str | None, str]] = []
        if tasks:
            for i, slice_text in enumerate(tasks, start=1):
                specs.append(
                    (
                        None if auto_name else self._validate_worker_name(f"{base_name}-{i}"),
                        f"{clean_brief}\n\nYOUR SLICE:\n{str(slice_text).strip()}",
                    )
                )
        elif n and int(n) > 1:
            for i in range(1, int(n) + 1):
                specs.append((None if auto_name else self._validate_worker_name(f"{base_name}-{i}"), clean_brief))
        else:
            specs.append((None if auto_name else base_name, clean_brief))

        target_channels = (
            list(dict.fromkeys(str(c).strip().lower() for c in channels if str(c).strip()))
            if channels
            else [DEFAULT_CHANNEL]
        )

        with self.store.locked():
            swarm = self._load_locked()
            base_cwd = cwd or swarm.get("cwd") or str(Path.cwd())
            if not swarm.get("cwd"):
                swarm["cwd"] = base_cwd

            used_names = set(swarm["workers"].keys())
            resolved_specs: list[tuple[str, str]] = []
            for maybe_name, wbrief in specs:
                wname = _pick_callsign(used_names) if maybe_name is None else maybe_name
                if wname in swarm["workers"]:
                    raise ValueError(
                        f'Worker "{wname}" already exists (killed names cannot be reused).'
                    )
                resolved_specs.append((wname, wbrief))

            for ch in target_channels:
                ch_meta = swarm["board"]["channels"].get(ch)
                if not ch_meta:
                    raise ValueError(f'Unknown channel "{ch}". Create it first with sf swarm channel create.')
                if ch_meta.get("archived"):
                    raise ValueError(f'Channel "{ch}" is archived.')

            post_channel = target_channels[0]
            fork_context = self._build_fork_context(swarm, fork) if fork else None
            added: list[dict[str, Any]] = []

            wb_binding: dict[str, Any] | None = None
            effective_permission = permission_mode
            if wb_id:
                wb_binding = self._resolve_workbench_binding(
                    wb_id=str(wb_id).strip(),
                    role=str(role or "").strip(),
                    project=project,
                    pack_root=pack_root,
                )
                if str(role or "").strip() in {"verifier", "test-reviewer"} and permission_mode in {"workspace-write", "danger-full-access"}:
                    effective_permission = "read-only"

            for wname, wbrief in resolved_specs:
                if wb_binding is not None:
                    ws = {
                        "mode": "workbench",
                        "cwd": wb_binding["workspacePath"] or base_cwd,
                        "repoRoot": None,
                        "gitCommonDir": None,
                        "branch": None,
                        "managedWorktree": False,
                    }
                else:
                    ws = prepare_workspace(
                        mode=workspace,
                        cwd=base_cwd,
                        swarm_id=swarm["id"],
                        worker_name=wname,
                        worktrees_dir=self.store.worktrees_dir,
                        base_ref=base_ref,
                    )
                patch_path = None
                if patch_model_spec:
                    written = write_model_patch(
                        self.store.patches_dir,
                        swarm["id"],
                        wname,
                        patch_model_spec,
                        default_provider=default_provider,
                        dsh_home=self.dsh_home,
                        board_home=self.store.home_dir,
                    )
                    patch_path = written["patchPath"] if written else None

                worker: dict[str, Any] = {
                    "name": wname,
                    "role": str(role or ""),
                    "state": "waiting",
                    "model": normalized_model or "default",
                    "patchPath": patch_path,
                    "profile": profile,
                    "permissionMode": effective_permission,
                    "workspaceMode": ws["mode"],
                    "workspacePath": ws["cwd"],
                    "repoRoot": ws["repoRoot"],
                    "gitCommonDir": ws["gitCommonDir"],
                    "branch": ws["branch"],
                    "managedWorktree": ws["managedWorktree"],
                    "wbId": wb_binding["wbId"] if wb_binding else None,
                    "project": wb_binding["project"] if wb_binding else "",
                    "extraEnv": wb_binding["extraEnv"] if wb_binding else None,
                    "extraPaths": wb_binding["extraPaths"] if wb_binding else [],
                    "rolePacket": wb_binding["rolePacket"] if wb_binding else None,
                    "sessionId": None,
                    "initialized": False,
                    "initialBrief": wbrief,
                    "forkContext": fork_context,
                    "postChannel": post_channel,
                    "turnCount": 0,
                    "stepCount": 0,
                    "baseStepCount": 0,
                    "lastTool": None,
                    "lastError": None,
                    "lastSeenSeq": int(swarm["board"].get("headSeq", 0)),
                    "usage": None,
                    "ttftMs": None,
                    "tokPerSec": None,
                    "dshStats": None,
                    "recentEvents": [],
                    "lastStderr": "",
                    "runnerPid": None,
                    "pendingWake": None,
                    "currentRunStartedAt": None,
                    "lastActivityAt": now_iso(),
                    "createdAt": now_iso(),
                }
                swarm["workers"][wname] = worker
                for ch in target_channels:
                    if ch != DEFAULT_CHANNEL:
                        subscribe_channel(swarm["board"], ch, wname)

                prompt = build_worker_initial_prompt(
                    worker_name=wname,
                    role=worker["role"],
                    brief=wbrief,
                    workspace_path=ws["cwd"],
                    workspace_mode=ws["mode"],
                    branch=ws["branch"],
                    wb_id=worker.get("wbId"),
                    role_packet=worker.get("rolePacket"),
                    channels=self._worker_channels(swarm, wname),
                    fork_context=fork_context,
                    roster=self._active_roster(swarm, exclude_name=wname),
                    resource_summary=format_resource_board(ensure_resource_state(swarm)),
                    room_history=self._room_history(swarm, exclude_name=wname),
                )
                # The full initial prompt is operator-only: store it outside the
                # board/swarm JSON and post only a short Discord-style welcome.
                # Agents see the welcome; the prompt never enters the board feed,
                # wake packets, or the ambient digest. The operator expands it
                # from the welcome post in the dashboard (/api/prompt).
                prompt_stored = False
                try:
                    prompt_file = self.store.initial_prompt_path(swarm["id"], wname)
                    prompt_file.parent.mkdir(parents=True, exist_ok=True)
                    prompt_file.write_text(prompt, encoding="utf-8")
                    try:
                        os.chmod(prompt_file, 0o600)
                    except OSError:
                        pass
                    prompt_stored = True
                except OSError:
                    prompt_stored = False
                role_part = f" — {worker['role']} —" if worker.get("role") else ""
                welcome_text = f"Welcome **{wname}**{role_part} to the room! 👋"
                post = append_post(
                    swarm["board"],
                    from_name="system",
                    channel=post_channel,
                    text=welcome_text,
                    worker_names=list(swarm["workers"].keys()),
                    hop=0,
                )
                post["kind"] = "welcome"
                post["welcome"] = {
                    "worker": wname,
                    "role": worker.get("role") or "",
                    "model": worker.get("model") or "",
                    "promptStored": prompt_stored,
                }
                self._wake_worker_locked(
                    swarm,
                    worker,
                    prompt=prompt,
                    incoming_hop=0,
                    post_channel=post_channel,
                )
                added.append(
                    {
                        "name": wname,
                        "state": worker["state"],
                        "model": worker["model"],
                        "permissionMode": worker["permissionMode"],
                        "workspace": ws["mode"],
                        "workspacePath": ws["cwd"],
                        **({"wbId": worker["wbId"]} if worker.get("wbId") else {}),
                        **({"project": worker["project"]} if worker.get("project") else {}),
                        **({"branch": ws["branch"]} if ws["branch"] else {}),
                        "briefSeq": post["seq"],
                        "welcomeSeq": post["seq"],
                        "initialPromptStored": prompt_stored,
                        "channels": self._worker_channels(swarm, wname),
                    }
                )

            self.store.save_swarm(swarm)
            return {"swarmId": swarm["id"], "added": added}

    def resource(
        self,
        op: str = "list",
        *,
        slot: str | None = None,
        kind: str = "gpu",
        label: str = "",
        name: str | None = None,
        task: str = "",
        priority: str = "normal",
        eta_sec: Any = None,
        force: bool = False,
        handoff: bool = False,
        wake: bool = False,
        channel: str = DEFAULT_CHANNEL,
    ) -> dict[str, Any]:
        with self.store.locked():
            swarm = self._load_locked()
            resources = ensure_resource_state(swarm)
            if op == "list":
                return {
                    "op": op,
                    "resources": list_resources(resources),
                    "activity": list_activity(resources),
                }
            if op == "define":
                if not slot:
                    raise ValueError("slot id is required for define")
                updated = define_slot(resources, slot=slot, kind=kind, label=label)
                self.store.save_swarm(swarm)
                return {"op": op, "slot": updated, "resources": list_resources(resources)}
            if op == "remove":
                if not slot:
                    raise ValueError("slot id is required for remove")
                res = remove_slot(resources, slot=slot, force=force)
                self.store.save_swarm(swarm)
                return {"op": op, **res, "resources": list_resources(resources)}
            if op == "request":
                if not slot or not name:
                    raise ValueError("slot and worker name are required for request")
                res = request_slot(
                    resources,
                    slot=slot,
                    worker=name,
                    task=task,
                    priority=priority,
                    eta_sec=eta_sec,
                )
                self.store.save_swarm(swarm)
                return {"op": op, **res, "resources": list_resources(resources)}
            if op == "grant":
                if not slot or not name:
                    raise ValueError("slot and worker name are required for grant")
                res = grant_slot(
                    resources,
                    slot=slot,
                    worker=name,
                    task=task,
                    eta_sec=eta_sec,
                    force=force,
                )
                self.store.save_swarm(swarm)
                grant_res: dict[str, Any] = {"op": op, **res, "woken": [], "resources": list_resources(resources)}
                wake_target = name if (wake and name in swarm.get("workers", {}) and swarm["workers"][name].get("state") != "killed") else None
            elif op == "release":
                if not slot:
                    raise ValueError("slot id is required for release")
                res = release_slot(
                    resources,
                    slot=slot,
                    worker=name or None,
                    force=force,
                    handoff=handoff,
                )
                self.store.save_swarm(swarm)
                grant_res = {"op": op, **res, "woken": [], "resources": list_resources(resources)}
                nxt = res.get("nextGranted")
                wake_target = nxt if (nxt and nxt in swarm.get("workers", {}) and swarm["workers"][nxt].get("state") != "killed") else None
            elif op == "cancel":
                if not name:
                    raise ValueError("worker name is required for cancel")
                res = cancel_request(resources, slot=slot or "*", worker=name)
                self.store.save_swarm(swarm)
                return {"op": op, **res, "resources": list_resources(resources)}
            else:
                raise ValueError(
                    f'Unknown resource op "{op}". Expected list, define, remove, request, grant, release, or cancel.'
                )

        if wake_target:
            slot_obj = grant_res["slot"]
            if op == "release":
                msg = (
                    f"@{wake_target} [resource-granted] {slot_obj['id']} "
                    f"(handoff from {grant_res.get('previousHolder')})"
                    f"{' — ' + grant_res['nextTask'] if grant_res.get('nextTask') else ''}"
                )
            else:
                msg = (
                    f"@{wake_target} [resource-granted] {slot_obj['id']}"
                    f"{' — ' + slot_obj['task'] if slot_obj.get('task') else ''}"
                )
            posted = self.post_message(text=msg, from_name="coordinator", channel=channel, hop=0)
            grant_res["woken"] = posted.get("woken", [])
        return grant_res

    def post_message(
        self,
        *,
        text: str,
        from_name: str = "coordinator",
        channel: str = DEFAULT_CHANNEL,
        hop: int = 0,
        attachments: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        clean = (text or "").strip()
        if not clean and not attachments:
            raise ValueError("post text is required")
        with self.store.locked():
            swarm = self._load_locked()
            sender = swarm.get("workers", {}).get(from_name)
            # Out-of-band standby: an idle note is worker status, not a board
            # post. Recording it here means no peer is @mentioned, no wake turn
            # is launched, and nothing enters any other DSH session.
            if sender is not None and is_standby_text(clean):
                sender["standby"] = {"note": standby_note(clean), "since": now_iso()}
                self.store.save_swarm(swarm)
                return {
                    "swarmId": swarm["id"],
                    "post": None,
                    "standby": True,
                    "woken": [],
                    "queued": [],
                }
            post = append_post(
                swarm["board"],
                from_name=from_name,
                channel=channel,
                text=clean,
                worker_names=list(swarm["workers"].keys()),
                hop=hop,
                attachments=attachments,
            )
            if sender is not None:
                sender["standby"] = None
            res_changes = self._apply_resource_directives(swarm, from_name=from_name, text=clean)
            targets = [
                t
                for t in resolve_mention_targets(
                    post["mentions"], swarm["workers"], swarm["board"]["channels"]
                )
                if t != from_name
            ]
            # Purely informational receipts (ack, "steered @x", "tutored @x",
            # status) stay on the board but must not wake their mentions: the
            # target already knows (it was steered/tutored directly) and an
            # extra wake would only add a no-op turn to its session.
            if sender is not None and is_info_only_text(clean):
                targets = []
            result: dict[str, Any] = {
                "swarmId": swarm["id"],
                "post": post,
                "woken": [],
                "queued": [],
                **({"resourceChanges": res_changes} if res_changes else {}),
            }
            if targets and int(hop) >= self.max_hops:
                result["hopLimitReached"] = True
                append_post(
                    swarm["board"],
                    from_name="system",
                    channel=post["channel"],
                    text=(
                        f"[hop-limit] Stopped auto-wake after {self.max_hops} hops "
                        f"(targets: {', '.join(targets)}; ref #{post['seq']})."
                    ),
                    worker_names=list(swarm["workers"].keys()),
                    hop=int(hop),
                )
                self.store.save_swarm(swarm)
                return result

            next_hop = int(hop) + 1
            for target_name in targets:
                worker = swarm["workers"].get(target_name)
                if not worker or worker.get("state") == "killed":
                    continue
                if worker.get("state") == "working":
                    worker["pendingWake"] = {
                        "hop": next_hop,
                        "reason": f"#{post['seq']}",
                        "since": now_iso(),
                    }
                    result["queued"].append(target_name)
                    continue
                if not worker.get("initialized"):
                    prompt = build_worker_initial_prompt(
                        worker_name=worker["name"],
                        role=worker.get("role") or "",
                        brief=worker.get("initialBrief") or clean,
                        workspace_path=worker.get("workspacePath") or swarm.get("cwd") or "",
                        workspace_mode=worker.get("workspaceMode") or "inherit",
                        branch=worker.get("branch"),
                        wb_id=worker.get("wbId"),
                        role_packet=worker.get("rolePacket"),
                        channels=self._worker_channels(swarm, worker["name"]),
                        fork_context=worker.get("forkContext"),
                        roster=self._active_roster(swarm, exclude_name=worker["name"]),
                        resource_summary=format_resource_board(ensure_resource_state(swarm)),
                        room_history=self._room_history(swarm, exclude_name=worker["name"]),
                    )
                    attachments = self._resolve_post_attachments([post])
                else:
                    unread, ambient, ambient_truncated = self._wake_prompt_data(
                        swarm, worker, trigger_post=post
                    )
                    prompt = build_worker_wake_prompt(
                        worker_name=worker["name"],
                        unread_posts=unread,
                        ambient_posts=ambient,
                        ambient_truncated=ambient_truncated,
                        roster=self._active_roster(swarm, exclude_name=worker["name"]),
                        resource_summary=format_resource_board(ensure_resource_state(swarm)),
                    )
                    attachments = self._resolve_post_attachments([*unread, *ambient])
                self._wake_worker_locked(
                    swarm,
                    worker,
                    prompt=prompt,
                    incoming_hop=next_hop,
                    post_channel=post["channel"],
                    attachments=attachments,
                )
                result["woken"].append(target_name)

            self.store.save_swarm(swarm)
            return result

    def record_worker_progress(
        self,
        *,
        swarm_id: str,
        worker_name: str,
        telemetry: dict[str, Any],
    ) -> None:
        with self.store.locked():
            swarm = self.store.load_swarm(swarm_id, normalize=False)
            if not swarm:
                return
            worker = swarm.get("workers", {}).get(worker_name)
            # Defense-in-depth against late/stale progress callbacks: a progress
            # snapshot may only update a worker that is still actively working.
            # A callback that lands after finish_worker_turn settled the turn
            # (state waiting/stopped/killed) or after a new run took over the
            # worker (currentRunId mismatch) must never overwrite settled state.
            if not worker or worker.get("state") != "working":
                return
            telemetry_run_id = telemetry.get("runId") if isinstance(telemetry, dict) else None
            active_run_id = worker.get("currentRunId")
            if telemetry_run_id is not None and active_run_id is not None and str(telemetry_run_id) != str(active_run_id):
                return
            if telemetry.get("sessionId"):
                worker["sessionId"] = telemetry["sessionId"]
            if telemetry.get("step"):
                base_steps = int(worker.get("baseStepCount") or 0)
                worker["stepCount"] = max(
                    int(worker.get("stepCount") or 0),
                    base_steps + int(telemetry["step"]),
                )
            if telemetry.get("lastTool"):
                worker["lastTool"] = telemetry["lastTool"]
            if telemetry.get("usage"):
                worker["usage"] = telemetry["usage"]
            if isinstance(telemetry.get("contextTokens"), (int, float)) and not isinstance(
                telemetry.get("contextTokens"), bool
            ):
                worker["contextTokens"] = max(0, int(telemetry["contextTokens"]))
            if "dshStats" in telemetry:
                worker["dshStats"] = telemetry.get("dshStats")
            if "ttftMs" in telemetry:
                worker["ttftMs"] = telemetry.get("ttftMs")
            if "tokPerSec" in telemetry:
                worker["tokPerSec"] = telemetry.get("tokPerSec")
            if telemetry.get("events"):
                worker["recentEvents"] = list(telemetry["events"])[-50:]
            record_worker_metrics_sample(worker, turn=telemetry.get("turn"))
            worker["lastActivityAt"] = now_iso()
            if "activeTools" in telemetry:
                self._sync_worker_activity(swarm, worker, telemetry.get("activeTools"))
            self.store.save_swarm(swarm)

    def finish_worker_turn(
        self,
        *,
        swarm_id: str,
        worker_name: str,
        result: dict[str, Any],
        incoming_hop: int = 0,
        post_channel: str | None = None,
    ) -> dict[str, Any]:
        with self.store.locked():
            swarm = self.store.load_swarm(swarm_id, normalize=False)
            if not swarm:
                return {"ok": False, "selfNextRunId": None}
            worker = swarm.get("workers", {}).get(worker_name)
            if not worker:
                return {"ok": False, "selfNextRunId": None}
            previous_run_id = worker.get("currentRunId")
            steered = bool(worker.pop("steerRequested", False))

            tel = result.get("telemetry") or {}
            raw_failure = result.get("failure")
            if not isinstance(raw_failure, dict):
                raw_failure = tel.get("failure") if isinstance(tel.get("failure"), dict) else None
            failure = _compact_failure(raw_failure)
            raw_retries = result.get("retries")
            if not isinstance(raw_retries, list):
                raw_retries = tel.get("retries") if isinstance(tel.get("retries"), list) else []
            retries = _compact_retries(raw_retries)
            attempts = result.get("attempts")
            if not isinstance(attempts, int) or isinstance(attempts, bool):
                tel_attempts = tel.get("attempts")
                attempts = tel_attempts if isinstance(tel_attempts, int) and not isinstance(tel_attempts, bool) else 1
            if tel.get("sessionId"):
                worker["sessionId"] = tel["sessionId"]
            if result.get("ok") or tel.get("sessionId"):
                worker["initialized"] = True
            worker["turnCount"] = int(worker.get("turnCount") or 0) + 1
            if tel.get("step"):
                base_steps = int(worker.get("baseStepCount") or 0)
                worker["stepCount"] = base_steps + int(tel["step"])
            worker["baseStepCount"] = int(worker.get("stepCount") or 0)
            if tel.get("lastTool"):
                worker["lastTool"] = tel["lastTool"]
            if tel.get("usage"):
                worker["usage"] = tel["usage"]
            if isinstance(tel.get("contextTokens"), (int, float)) and not isinstance(tel.get("contextTokens"), bool):
                worker["contextTokens"] = max(0, int(tel["contextTokens"]))
            if "dshStats" in tel:
                worker["dshStats"] = tel.get("dshStats")
            if "ttftMs" in tel:
                worker["ttftMs"] = tel.get("ttftMs")
            if "tokPerSec" in tel:
                worker["tokPerSec"] = tel.get("tokPerSec")
            if tel.get("events"):
                worker["recentEvents"] = list(tel["events"])[-50:]
            if tel.get("stderr"):
                worker["lastStderr"] = tel["stderr"]
            record_worker_metrics_sample(worker, turn=worker.get("turnCount"))
            succeeded = bool(result.get("ok")) or steered
            worker["lastError"] = None if steered else result.get("error")
            worker["lastAttempts"] = attempts
            worker["lastRetries"] = retries
            worker["lastFailure"] = None if succeeded else failure
            worker["lastActivityAt"] = now_iso()
            self._sync_worker_activity(swarm, worker, {}, finalize=True)
            # Always reset run/launch bookkeeping on every exit path (ok, error,
            # timeout, signal, steered, killed) so a worker cannot stay "working"
            # with a stale runnerPid after the runner has returned.
            worker["runnerPid"] = None
            worker["currentRunStartedAt"] = None
            worker["launchQueuedAt"] = None
            worker["currentRunId"] = None
            worker.pop("steerRequested", None)

            if worker.get("state") == "killed":
                if previous_run_id:
                    try:
                        self.store.remove_run_payload(str(previous_run_id))
                    except OSError:
                        pass
                self.store.save_swarm(swarm)
                return {"ok": False, "killed": True, "selfNextRunId": None}

            if not result.get("ok") and worker.get("state") != "killed" and not steered:
                extra: dict[str, Any] = {
                    "exitCode": result.get("exitCode"),
                    "timedOut": bool(result.get("timedOut")),
                    "aborted": bool(result.get("aborted")),
                    "attempts": attempts,
                    "retries": retries,
                }
                if failure:
                    extra["failure"] = failure
                    for key in ("code", "status", "category", "retryable", "requestId", "retryAfterMs", "signal"):
                        if failure.get(key) is not None:
                            extra[key] = failure.get(key)
                if tel.get("signal") is not None:
                    extra["signal"] = tel.get("signal")
                try:
                    record_failure(
                        self.store,
                        swarm_id,
                        worker=worker_name,
                        kind="turn_timeout" if result.get("timedOut") else "turn_error",
                        error=str(result.get("error") or "turn failed"),
                        turn=int(worker.get("turnCount") or 0),
                        incoming_hop=incoming_hop,
                        extra=extra,
                    )
                except Exception:  # noqa: BLE001
                    pass
            worker["state"] = "waiting" if (result.get("ok") or steered) else "stopped"
            target_ch = post_channel or worker.get("postChannel") or DEFAULT_CHANNEL
            if target_ch not in swarm["board"]["channels"] or swarm["board"]["channels"][target_ch].get("archived"):
                target_ch = DEFAULT_CHANNEL

            final_text = (tel.get("finalText") or "").strip()
            if not final_text:
                if steered:
                    final_text = "(steered: turn interrupted to deliver queued message)"
                elif result.get("ok"):
                    final_text = (tel.get("lastText") or "").strip() or "(completed with no text output)"
                else:
                    err = result.get("error") or "turn failed"
                    final_text = f"@coordinator [error] {err}"

            if is_standby_text(final_text):
                # Standby is out-of-band: record the idle note on the worker
                # (dashboard + `sf swarm status`) instead of posting it. No
                # board post means no @mentions, no peer wakes, and no extra
                # turns in anyone's DSH session.
                worker["standby"] = {"note": standby_note(final_text), "since": now_iso()}
                post = None
                # lastSeenSeq intentionally stays at the value delivered with this
                # turn's prompt: posts that arrived while we were working remain
                # unread and ride along as ambient in the next wake digest.
                targets = []
            else:
                worker["standby"] = None
                post = append_post(
                    swarm["board"],
                    from_name=worker_name,
                    channel=target_ch,
                    text=final_text,
                    worker_names=list(swarm["workers"].keys()),
                    hop=incoming_hop,
                )
                self._apply_resource_directives(swarm, from_name=worker_name, text=final_text)
                # lastSeenSeq intentionally stays at the value delivered with this
                # turn's prompt: posts that arrived while we were working remain
                # unread and ride along as ambient in the next wake digest. (Own
                # posts are excluded from ambient; directed posts during the turn
                # are handled by pendingWake below.)

                targets = [
                    t
                    for t in resolve_mention_targets(
                        post["mentions"], swarm["workers"], swarm["board"]["channels"]
                    )
                    if t != worker_name
                ]
                # Informational receipts never wake their @mentions.
                if is_info_only_text(final_text):
                    targets = []
            woken: list[str] = []
            hop_limit_hit = False
            if targets and int(incoming_hop) >= self.max_hops:
                hop_limit_hit = True
                append_post(
                    swarm["board"],
                    from_name="system",
                    channel=target_ch,
                    text=(
                        f"[hop-limit] Stopped auto-wake after {self.max_hops} hops "
                        f"(targets: {', '.join(targets)}; ref #{post['seq']})."
                    ),
                    worker_names=list(swarm["workers"].keys()),
                    hop=int(incoming_hop),
                )
            elif targets:
                next_hop = int(incoming_hop) + 1
                for tname in targets:
                    peer = swarm["workers"].get(tname)
                    if not peer or peer.get("state") == "killed":
                        continue
                    if peer.get("state") == "working":
                        peer["pendingWake"] = {
                            "hop": next_hop,
                            "reason": f"#{post['seq']}",
                            "since": now_iso(),
                        }
                        continue
                    if not peer.get("initialized"):
                        prompt = build_worker_initial_prompt(
                            worker_name=peer["name"],
                            role=peer.get("role") or "",
                            brief=peer.get("initialBrief") or "",
                            workspace_path=peer.get("workspacePath") or swarm.get("cwd") or "",
                            workspace_mode=peer.get("workspaceMode") or "inherit",
                            branch=peer.get("branch"),
                            wb_id=peer.get("wbId"),
                            role_packet=peer.get("rolePacket"),
                            channels=self._worker_channels(swarm, peer["name"]),
                            fork_context=peer.get("forkContext"),
                            roster=self._active_roster(swarm, exclude_name=peer["name"]),
                            resource_summary=format_resource_board(ensure_resource_state(swarm)),
                            room_history=self._room_history(swarm, exclude_name=peer["name"]),
                        )
                        attachments = self._resolve_post_attachments([post])
                    else:
                        unread, ambient, ambient_truncated = self._wake_prompt_data(
                            swarm, peer, trigger_post=post
                        )
                        prompt = build_worker_wake_prompt(
                            worker_name=peer["name"],
                            unread_posts=unread,
                            ambient_posts=ambient,
                            ambient_truncated=ambient_truncated,
                            roster=self._active_roster(swarm, exclude_name=peer["name"]),
                            resource_summary=format_resource_board(ensure_resource_state(swarm)),
                        )
                        attachments = self._resolve_post_attachments([*unread, *ambient])
                    self._wake_worker_locked(
                        swarm,
                        peer,
                        prompt=prompt,
                        incoming_hop=next_hop,
                        post_channel=post["channel"],
                        attachments=attachments,
                    )
                    woken.append(tname)

            self_next_run_id: str | None = None
            pending = worker.get("pendingWake")
            # Deliver queued mentions for normal completion and turn timeouts: a
            # worker that just hit the turn cap would otherwise swallow the
            # @mention that arrived while it was busy and sit silently stopped.
            # Other failures (e.g. rate limits) stay stopped for switch_model/resume.
            timed_out = bool(result.get("timedOut"))
            if isinstance(pending, dict) and (
                worker.get("state") == "waiting"
                or (worker.get("state") == "stopped" and timed_out)
            ):
                worker["pendingWake"] = None
                unread, ambient, ambient_truncated = self._wake_prompt_data(swarm, worker)
                if unread or ambient:
                    next_prompt = build_worker_wake_prompt(
                        worker_name=worker_name,
                        unread_posts=unread,
                        ambient_posts=ambient,
                        ambient_truncated=ambient_truncated,
                        roster=self._active_roster(swarm, exclude_name=worker_name),
                        resource_summary=format_resource_board(ensure_resource_state(swarm)),
                    )
                    next_attachments = self._resolve_post_attachments([*unread, *ambient])
                    worker["lastSeenSeq"] = int(swarm["board"].get("headSeq", 0))
                    worker["state"] = "working"
                    worker["currentRunStartedAt"] = now_iso()
                    worker["runnerPid"] = os.getpid()
                    if self._custom_launcher is None:
                        self_next_run_id = f"run-{uuid.uuid4().hex[:12]}"
                        next_payload = self._build_launch_payload(
                            prompt=next_prompt,
                            incoming_hop=int(pending.get("hop") or incoming_hop + 1),
                            post_channel=target_ch,
                            extra_env=worker.get("extraEnv"),
                            extra_paths=worker.get("extraPaths"),
                            attachments=next_attachments,
                        )
                        next_payload["_runId"] = self_next_run_id
                        self.store.write_run_payload(self_next_run_id, next_payload)
                        worker["currentRunId"] = self_next_run_id
                    else:
                        next_payload = self._build_launch_payload(
                            prompt=next_prompt,
                            incoming_hop=int(pending.get("hop") or incoming_hop + 1),
                            post_channel=target_ch,
                            extra_env=worker.get("extraEnv"),
                            extra_paths=worker.get("extraPaths"),
                            attachments=next_attachments,
                        )
                        pid = self._launch(swarm["id"], worker_name, next_payload)
                        worker["runnerPid"] = pid
                        worker["currentRunId"] = next_payload.get("_runId")

            # The previous run payload is no longer needed once this turn has
            # produced its outcome (or a selfNext payload has been written).
            # Removing it here closes the crash-window leak where the runner
            # dies between finish_worker_turn and its own payload cleanup.
            if previous_run_id and str(previous_run_id) != str(self_next_run_id or ""):
                try:
                    self.store.remove_run_payload(str(previous_run_id))
                except OSError:
                    pass
            self.store.save_swarm(swarm)
            return {
                "ok": bool(result.get("ok")),
                "post": post,
                "woken": woken,
                "hopLimitReached": hop_limit_hit,
                "selfNextRunId": self_next_run_id,
            }

    def read_board(
        self,
        *,
        since: int = 0,
        channel: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        with self.store.locked():
            swarm = self._load_locked()
            return read_board(swarm["board"], since=since, channel=channel, limit=limit)

    def wait(
        self,
        *,
        since: int = 0,
        timeout_s: float = 110.0,
        until_idle: bool = False,
        channel: str = "*",
        poll_interval_s: float = 0.2,
    ) -> dict[str, Any]:
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        while True:
            with self.store.locked():
                swarm = self._load_locked()
                head = int(swarm["board"].get("headSeq", 0))
                working = [
                    w["name"]
                    for w in swarm.get("workers", {}).values()
                    if w.get("state") == "working"
                ]
                has_new = head > int(since)
                if until_idle and not working:
                    return {
                        "reason": "idle",
                        "headSeq": head,
                        "working": working,
                        "posts": read_board(
                            swarm["board"], since=since, channel=channel
                        )["posts"],
                    }
                if not until_idle and has_new:
                    return {
                        "reason": "new_posts",
                        "headSeq": head,
                        "working": working,
                        "posts": read_board(
                            swarm["board"], since=since, channel=channel
                        )["posts"],
                    }
            if time.monotonic() >= deadline:
                with self.store.locked():
                    swarm = self._load_locked()
                    head = int(swarm["board"].get("headSeq", 0))
                    working = [
                        w["name"]
                        for w in swarm.get("workers", {}).values()
                        if w.get("state") == "working"
                    ]
                    return {
                        "reason": "timeout",
                        "headSeq": head,
                        "working": working,
                        "posts": read_board(
                            swarm["board"], since=since, channel=channel
                        )["posts"],
                    }
            time.sleep(max(0.02, float(poll_interval_s)))

    def status(self) -> dict[str, Any]:
        with self.store.locked():
            swarm = self._load_locked()
            members: list[dict[str, Any]] = []
            for w in swarm.get("workers", {}).values():
                members.append(
                    {
                        "name": w["name"],
                        "role": w.get("role") or "",
                        "state": w.get("state") or "unknown",
                        "model": w.get("model") or "default",
                        "profile": w.get("profile") or "headless",
                        "workspace": w.get("workspaceMode") or "inherit",
                        "workspacePath": w.get("workspacePath") or "",
                        **({"wbId": w["wbId"]} if w.get("wbId") else {}),
                        **({"project": w["project"]} if w.get("project") else {}),
                        **({"branch": w["branch"]} if w.get("branch") else {}),
                        "channels": self._worker_channels(swarm, w["name"]),
                        "sessionId": w.get("sessionId"),
                        "turnCount": int(w.get("turnCount") or 0),
                        "stepCount": int(w.get("stepCount") or 0),
                        "lastTool": w.get("lastTool"),
                        # Throughput/TTFT are only meaningful for an active turn.
                        "ttftMs": w.get("ttftMs") if w.get("state") == "working" else None,
                        "tokPerSec": w.get("tokPerSec") if w.get("state") == "working" else None,
                        "dshStats": w.get("dshStats") if w.get("state") == "working" else None,
                        "usage": w.get("usage"),
                        "lastSeenSeq": int(w.get("lastSeenSeq") or 0),
                        "lastError": w.get("lastError"),
                        "lastFailure": w.get("lastFailure"),
                        "lastRetries": w.get("lastRetries") or [],
                        "lastAttempts": w.get("lastAttempts"),
                        "backend": (
                            self.runner_backend(w.get("name"))["backend"]
                            if self.runner_backend(w.get("name")).get("valid", True)
                            else "invalid"
                        ),
                        "currentRunStartedAt": w.get("currentRunStartedAt"),
                        "lastActivityAt": w.get("lastActivityAt"),
                        "pendingWake": w.get("pendingWake"),
                        "standby": w.get("standby"),
                    }
                )
            timers_view = self._timers_view(swarm)
            next_timer: dict[str, dict[str, Any]] = {}
            for timer in timers_view:
                next_timer.setdefault(str(timer.get("worker") or ""), timer)
            for member in members:
                timer = next_timer.get(member["name"])
                member["nextTimerAt"] = timer.get("dueAt") if timer else None
                member["nextTimerSec"] = timer.get("remainingSec") if timer else None
                member["nextTimerMessage"] = timer.get("message") if timer else None
            return {
                "swarmId": swarm["id"],
                "title": swarm.get("title") or "",
                "cwd": swarm.get("cwd") or "",
                "headSeq": int(swarm["board"].get("headSeq", 0)),
                "homeDir": str(self.store.home_dir),
                "watchCommand": "python3 tools/sf.py swarm watch",
                "channels": list_channels(swarm["board"]),
                "resources": list_resources(ensure_resource_state(swarm)),
                "activity": list_activity(ensure_resource_state(swarm)),
                "timers": timers_view,
                "members": members,
                "runnerBackend": _status_backend_view(self.runner_backend(None)),
            }

    def list_swarms(self) -> dict[str, Any]:
        active = self.store.read_state().get("activeSwarmId")
        items: list[dict[str, Any]] = []
        for sid in self.store.list_swarms():
            swarm = self.store.load_swarm(sid, normalize=False)
            if not swarm:
                continue
            workers = swarm.get("workers") or {}
            archive_dir = default_archive_home(self.store) / sid
            items.append(
                {
                    "id": sid,
                    "title": swarm.get("title") or "",
                    "updatedAt": swarm.get("updatedAt") or swarm.get("createdAt") or "",
                    "headSeq": int((swarm.get("board") or {}).get("headSeq", 0)),
                    "workerCount": len(workers),
                    "workers": {
                        str(name): (w.get("state") or "unknown")
                        for name, w in workers.items()
                        if isinstance(w, dict)
                    },
                    "active": sid == active,
                    "archivePath": str(archive_dir) if archive_dir.is_dir() else None,
                }
            )
        items.sort(key=lambda x: str(x.get("updatedAt") or ""), reverse=True)
        return {"activeSwarmId": active, "swarms": items}

    def diagnose(self, *, worker: str | None = None) -> dict[str, Any]:
        return diagnose_swarm(self.store, self.active_swarm_id, worker=worker)

    def export(self, *, out_dir: str | None = None, include_session: bool = True) -> dict[str, Any]:
        return archive_swarm(
            self.store,
            self.active_swarm_id,
            out_dir=out_dir,
            include_session=include_session,
        )

    def _dsh_pid_for(self, swarm_id: str, worker: dict[str, Any]) -> int | None:
        pid_file = self.store.logs_dir / swarm_id / f"{worker.get('name')}.dsh.pid"
        try:
            if pid_file.is_file():
                pid = int(pid_file.read_text(encoding="utf-8").strip())
                if (
                    pid > 0
                    and pid != os.getpid()
                    and is_pid_alive(pid)
                    and _pidfile_matches_pid(pid, pid_file)
                ):
                    return pid
                # Stale pid file (dead/recycled/invalid): remove it so it cannot
                # misdirect a later kill/steer at an unrelated process.
                try:
                    pid_file.unlink()
                except OSError:
                    pass
        except (OSError, ValueError):
            pass
        runner_pid = worker.get("runnerPid")
        if isinstance(runner_pid, int) and runner_pid > 0:
            for child in _proc_children(runner_pid):
                if child != runner_pid and is_pid_alive(child):
                    return child
        return None

    def _timers_view(self, swarm: dict[str, Any], now: datetime | None = None) -> list[dict[str, Any]]:
        now_dt = now or datetime.now(timezone.utc)
        out: list[dict[str, Any]] = []
        for timer in swarm.get("timers") or []:
            if not isinstance(timer, dict):
                continue
            due = _parse_iso_dt(timer.get("dueAt"))
            remaining = max(0, int((due - now_dt).total_seconds())) if due else 0
            out.append({**timer, "remainingSec": remaining})
        out.sort(key=lambda t: str(t.get("dueAt") or ""))
        return out

    def schedule_wake(
        self,
        worker: str,
        seconds: float,
        *,
        message: str | None = None,
        channel: str = DEFAULT_CHANNEL,
        from_name: str = "coordinator",
    ) -> dict[str, Any]:
        """Schedule a real wake: the ticker dispatches ``@worker [timer]`` when due."""
        if not self.active_swarm_id:
            raise ValueError("No active swarm id")
        try:
            delay = float(seconds)
        except (TypeError, ValueError):
            raise ValueError("seconds must be a number") from None
        if delay <= 0:
            raise ValueError("seconds must be > 0")
        if delay > 86400:
            raise ValueError("seconds must be <= 86400")
        with self.store.locked():
            swarm = self._load_locked()
            target = swarm.get("workers", {}).get(worker)
            if not target or target.get("state") == "killed":
                raise ValueError(f'Unknown worker "{worker}"')
            now_dt = datetime.now(timezone.utc)
            due = (now_dt + timedelta(seconds=delay)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            timer = {
                "id": f"tm-{uuid.uuid4().hex[:8]}",
                "worker": worker,
                "dueAt": due,
                "seconds": delay,
                "message": (message or "Timer fired: check your job and continue.")[:500],
                "channel": channel,
                "createdAt": now_iso(),
                "createdBy": from_name,
            }
            swarm.setdefault("timers", []).append(timer)
            self.store.save_swarm(swarm)
        return {"swarmId": swarm["id"], **timer}

    def dispatch_timers(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Fire due timers by posting ``@worker [timer] ...`` (wakes or queues)."""
        now_dt = now or datetime.now(timezone.utc)
        if not self.active_swarm_id:
            return {"fired": [], "results": []}
        due: list[dict[str, Any]] = []
        with self.store.locked():
            swarm = self._load_locked()
            keep: list[dict[str, Any]] = []
            for timer in swarm.get("timers") or []:
                if not isinstance(timer, dict):
                    continue
                due_dt = _parse_iso_dt(timer.get("dueAt"))
                if due_dt is not None and due_dt <= now_dt:
                    due.append(timer)
                else:
                    keep.append(timer)
            if not due:
                return {"fired": [], "results": []}
            swarm["timers"] = keep
            self.store.save_swarm(swarm)
        results: list[dict[str, Any]] = []
        for timer in due:
            worker = str(timer.get("worker") or "")
            worker_state = (self._load_locked().get("workers", {}).get(worker) or {}).get("state")
            if worker_state in {None, "killed"}:
                results.append({"timerId": timer.get("id"), "worker": worker, "skipped": True, "reason": "worker-gone"})
                continue
            message = str(timer.get("message") or "Timer fired: check your job and continue.")
            # Only the timer's target should be woken: neutralize any other
            # @mentions in the free-text message (e.g. a watchdog note saying
            # "ping @knox" or an @all) so timer fires never cross-wake others.
            message = re.sub(
                r"@([A-Za-z0-9_#-]+)",
                lambda m: m.group(0) if m.group(1).lower() == worker.lower() else m.group(1),
                message,
            )
            text = f"@{worker} [timer] {message}"
            # The fire post is always authored by the dispatcher (coordinator),
            # never by the worker that scheduled the timer. post_message excludes
            # the author from mention targets, so a self-scheduled timer posted as
            # "@self" would fire with woken=[]/queued=[] and never start a turn.
            res = self.post_message(
                text=text,
                from_name="coordinator",
                channel=str(timer.get("channel") or DEFAULT_CHANNEL),
                hop=0,
            )
            results.append(
                {
                    "timerId": timer.get("id"),
                    "worker": worker,
                    "sessionFired": True,
                    "woken": res["woken"],
                    "queued": res["queued"],
                    "seq": res["post"]["seq"],
                }
            )
        return {"fired": due, "results": results}

    def timers(self) -> dict[str, Any]:
        if not self.active_swarm_id:
            return {"swarmId": None, "timers": []}
        with self.store.locked():
            swarm = self._load_locked()
            return {"swarmId": swarm["id"], "timers": self._timers_view(swarm)}

    STEER_COOLDOWN_S = 10.0

    def steer(
        self,
        name: str,
        *,
        message: str | None = None,
        channel: str = DEFAULT_CHANNEL,
        wait_s: float = 3.0,
        from_name: str = "coordinator",
        cooldown_s: float | None = None,
    ) -> dict[str, Any]:
        """Interrupt a working agent's current turn so queued messages are read now.

        The message is posted (queued as pendingWake while the worker is busy),
        then the current dsh turn is terminated.  ``finish_worker_turn`` treats a
        steered turn as a normal boundary, so the queued tutor/steer message is
        injected into the resumed session immediately instead of waiting for the
        600s cap.
        """
        dsh_pid: int | None = None
        interrupted = False
        skipped = False
        cooldown = self.STEER_COOLDOWN_S if cooldown_s is None else float(cooldown_s)
        with self.store.locked():
            swarm = self._load_locked()
            worker = swarm.get("workers", {}).get(name)
            if not worker or worker.get("state") == "killed":
                raise ValueError(f'Unknown worker "{name}"')
            if worker.get("state") == "working":
                last_steer = float(worker.get("lastSteerAt") or 0.0)
                if time.time() - last_steer < cooldown:
                    # A steer just restarted this worker (e.g. sentinel + coordinator
                    # racing); deliver the message without killing the new turn again.
                    skipped = True
                else:
                    dsh_pid = self._dsh_pid_for(swarm["id"], worker)
                    if dsh_pid is not None:
                        worker["steerRequested"] = True
                        worker["lastSteerAt"] = time.time()
                        self.store.save_swarm(swarm)
        text = (
            message
            or f"@{name} [steer] Turn interrupted to deliver queued messages; read them and adjust before continuing."
        ).strip()
        if f"@{name}" not in text:
            text = f"@{name} {text}"
        res = self.post_message(text=text, from_name=from_name, channel=channel, hop=0)
        if dsh_pid is not None:
            # Give dsh its full 5s graceful-dispose window before SIGKILL so a
            # steer does not truncate the session flush.
            _terminate_pid(dsh_pid, grace_s=max(6.0, self.kill_grace_s))
            interrupted = True
            deadline = time.monotonic() + max(0.0, float(wait_s))
            while time.monotonic() < deadline:
                with self.store.locked():
                    current = self._load_locked()
                    target = current.get("workers", {}).get(name)
                    if not target or target.get("state") != "working":
                        break
                time.sleep(0.05)
        return {
            "swarmId": res["swarmId"],
            "worker": name,
            "interrupted": interrupted,
            "skipped": skipped,
            "reason": "recent-steer" if skipped else None,
            "dshPid": dsh_pid,
            "woken": res["woken"],
            "queued": res["queued"],
            "post": res["post"],
        }

    _TICK_EVENT_TAGS = ("[tick]", "[timer]", "[steer]")

    def _ticker_signature(self, swarm: dict[str, Any], watcher: str) -> str:
        """Stable fingerprint of room changes the watcher should react to.

        Excludes the watcher's own posts/state and the wake posts the ticker and
        timer dispatcher generate, so a healthy check (ending in ``[STANDBY]``)
        never triggers another check by itself.
        """
        board = swarm.get("board") or {}
        last_seq = 0
        for post in board.get("posts") or []:
            if not isinstance(post, dict):
                continue
            sender = str(post.get("from") or "")
            text = str(post.get("text") or "")
            if sender == watcher:
                continue
            if sender == "coordinator" and any(tag in text for tag in self._TICK_EVENT_TAGS):
                continue
            last_seq = max(last_seq, int(post.get("seq") or 0))
        worker_state: dict[str, Any] = {}
        for name, w in (swarm.get("workers") or {}).items():
            if name == watcher or not isinstance(w, dict):
                continue
            worker_state[name] = {
                "state": w.get("state"),
                "pendingWake": bool(w.get("pendingWake")),
                "lastSeenSeq": int(w.get("lastSeenSeq") or 0),
                "lastError": w.get("lastError"),
            }
        resources: dict[str, Any] = {}
        raw_res = swarm.get("resources")
        if isinstance(raw_res, dict):
            for slot_id, slot in (raw_res.get("slots") or {}).items():
                if not isinstance(slot, dict):
                    continue
                resources[slot_id] = {
                    "holder": slot.get("holder"),
                    "task": slot.get("task"),
                    "autoHeld": bool(slot.get("autoHeld")),
                    "queue": [
                        (q.get("worker"), q.get("task"))
                        for q in (slot.get("queue") or [])
                        if isinstance(q, dict)
                    ],
                }
        timers = sorted(
            (str(t.get("id")), str(t.get("worker")), str(t.get("dueAt")))
            for t in (swarm.get("timers") or [])
            if isinstance(t, dict)
        )
        return json.dumps(
            {
                "lastSeq": last_seq,
                "workers": worker_state,
                "resources": resources,
                "timers": timers,
            },
            sort_keys=True,
            default=str,
        )

    def tick(
        self,
        worker: str = "sentinel",
        *,
        channel: str = "main",
        message: str | None = None,
        skip_if_working: bool = True,
        only_on_change: bool = True,
    ) -> dict[str, Any]:
        """Wake a watcher worker when room state changed (no-op if busy/unchanged).

        ``only_on_change`` is the context-hygiene default: if nothing in the
        room changed since the watcher's last check, no DSH turn is launched at
        all, so nothing is written to the watcher's session log.
        """
        with self.store.locked():
            swarm = self._load_locked()
            target = swarm.get("workers", {}).get(worker)
            if not target:
                raise ValueError(f'Unknown worker "{worker}"')
            if skip_if_working and target.get("state") == "working":
                return {
                    "swarmId": swarm["id"],
                    "worker": worker,
                    "skipped": True,
                    "reason": "working",
                    "woken": [],
                    "queued": [],
                }
            if only_on_change:
                signature = self._ticker_signature(swarm, worker)
                watcher_state = swarm.get("watcher") if isinstance(swarm.get("watcher"), dict) else {}
                if watcher_state.get("signature") == signature:
                    return {
                        "swarmId": swarm["id"],
                        "worker": worker,
                        "skipped": True,
                        "reason": "unchanged",
                        "woken": [],
                        "queued": [],
                    }
        text = (
            message
            or (
                f"@{worker} [tick] Room state changed since your last check. Review only what "
                "changed (new posts, worker states, GPU/CPU holds, timers, logs for hangs / "
                "poll loops). Act only if needed: tutor/alert with @mentions, or end with "
                "`[STANDBY] <one-line room status>` — that stays on the dashboard and wakes nobody."
            )
        )
        res = self.post_message(text=text, from_name="coordinator", channel=channel, hop=0)
        if only_on_change:
            with self.store.locked():
                swarm = self._load_locked()
                swarm["watcher"] = {
                    "signature": self._ticker_signature(swarm, worker),
                    "at": now_iso(),
                    "lastSeq": int(swarm["board"].get("headSeq", 0)),
                }
                self.store.save_swarm(swarm)
        return {
            "swarmId": res["swarmId"],
            "worker": worker,
            "skipped": False,
            "woken": res["woken"],
            "queued": res["queued"],
            "post": res["post"],
        }

    def rotate_session(self, worker_name: str) -> dict[str, Any]:
        """Detach a worker from its current DSH session so the next wake starts fresh.

        Only swarm state is changed (session binding + prompt mode); DSH is
        untouched and the previous session log stays on disk for forensics.
        The next wake uses the full initial brief prompt, so the worker keeps its
        role/instructions while its context starts empty.
        """
        with self.store.locked():
            swarm = self._load_locked()
            worker = swarm.get("workers", {}).get(worker_name)
            if not worker:
                raise ValueError(f'Unknown worker "{worker_name}"')
            if worker.get("state") == "working":
                raise ValueError(
                    f'Worker "{worker_name}" is working; wait for its turn to end (or steer/stop it) before rotating its session.'
                )
            previous_session = worker.get("sessionId")
            previous_turns = int(worker.get("turnCount") or 0)
            worker["sessionId"] = None
            worker["initialized"] = False
            worker["baseStepCount"] = 0
            worker["stepCount"] = 0
            worker["dshStats"] = None
            worker["ttftMs"] = None
            worker["tokPerSec"] = None
            worker["standby"] = None
            worker["lastError"] = None
            worker["lastStderr"] = ""
            self.store.save_swarm(swarm)
            return {
                "swarmId": swarm["id"],
                "worker": worker_name,
                "previousSessionId": previous_session,
                "previousTurns": previous_turns,
                "nextPrompt": "initial-brief",
                "note": "old session remains on disk; next wake starts a fresh DSH session",
            }

    def roster(self) -> dict[str, Any]:
        with self.store.locked():
            swarm = self._load_locked()
            return {
                "swarmId": swarm["id"],
                "headSeq": int(swarm["board"].get("headSeq", 0)),
                "roster": self._active_roster(swarm),
            }

    def logs(self, worker_name: str, *, tail: int = 50) -> dict[str, Any]:
        with self.store.locked():
            swarm = self._load_locked()
            worker = swarm.get("workers", {}).get(worker_name)
            if not worker:
                raise ValueError(f'Unknown worker "{worker_name}"')
            log_file = self.store.logs_dir / swarm["id"] / f"{worker_name}.jsonl"
            file_events: list[dict[str, Any]] = []
            if log_file.is_file():
                try:
                    lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()
                    for line in lines[-max(1, int(tail)) :]:
                        if not line.strip():
                            continue
                        try:
                            file_events.append(json.loads(line))
                        except json.JSONDecodeError:
                            file_events.append({"type": "raw", "text": line})
                except OSError:
                    pass
            runner_log = self.store.logs_dir / swarm["id"] / f"{worker_name}.runner.log"
            prompt_log = self.store.logs_dir / swarm["id"] / f"{worker_name}.prompts.jsonl"
            errors = [
                ev
                for ev in (file_events if file_events else list(worker.get("recentEvents") or [])[-tail:])
                if ev.get("type") == "error" or "timeout" in str(ev.get("error") or "").lower()
            ]
            return {
                "name": worker["name"],
                "state": worker.get("state"),
                "model": worker.get("model"),
                "sessionId": worker.get("sessionId"),
                "lastTool": worker.get("lastTool"),
                "lastError": worker.get("lastError"),
                "logPath": str(log_file),
                "runnerLogPath": str(runner_log),
                "promptsLogPath": str(prompt_log),
                "events": file_events if file_events else list(worker.get("recentEvents") or [])[-tail:],
                "errorEvents": errors,
                "stderr": worker.get("lastStderr") or "",
            }

    def switch_model(
        self,
        *,
        name: str,
        model: str,
        resume: bool = False,
    ) -> dict[str, Any]:
        clean_model = (model or "").strip()
        parsed = parse_model_spec(clean_model)
        if not parsed:
            raise ValueError("model spec is required (provider/model[:effort])")

        with self.store.locked():
            swarm = self._load_locked()
            targets = [w for w in self._resolve_selector(swarm, name) if w.get("state") != "killed"]
            catalog = discover_models(self.dsh_home, board_home=self.store.home_dir)
            default_provider = (catalog.get("defaultModel") or {}).get("provider") or "opencode-go"

            switched: list[dict[str, Any]] = []
            resumed: list[str] = []
            for worker in targets:
                written = write_model_patch(
                    self.store.patches_dir,
                    swarm["id"],
                    worker["name"],
                    clean_model,
                    default_provider=default_provider,
                    dsh_home=self.dsh_home,
                    board_home=self.store.home_dir,
                )
                worker["model"] = clean_model
                worker["patchPath"] = written["patchPath"] if written else None
                switched.append({"name": worker["name"], "model": clean_model})

                if resume and worker.get("state") != "working":
                    attachments = None
                    if not worker.get("initialized"):
                        prompt = build_worker_initial_prompt(
                            worker_name=worker["name"],
                            role=worker.get("role") or "",
                            brief=worker.get("initialBrief") or "",
                            workspace_path=worker.get("workspacePath") or swarm.get("cwd") or "",
                            workspace_mode=worker.get("workspaceMode") or "inherit",
                            branch=worker.get("branch"),
                            wb_id=worker.get("wbId"),
                            role_packet=worker.get("rolePacket"),
                            channels=self._worker_channels(swarm, worker["name"]),
                            fork_context=worker.get("forkContext"),
                            room_history=self._room_history(swarm, exclude_name=worker["name"]),
                        )
                    else:
                        unread, ambient, ambient_truncated = self._wake_prompt_data(swarm, worker)
                        if unread or ambient:
                            prompt = build_worker_wake_prompt(
                                worker_name=worker["name"],
                                unread_posts=unread,
                                ambient_posts=ambient,
                                ambient_truncated=ambient_truncated,
                            )
                            attachments = self._resolve_post_attachments([*unread, *ambient])
                        else:
                            prompt = (
                                f"Model switched to {clean_model}. Resume any unfinished work "
                                "and post @coordinator [done] <summary> or @coordinator [blocked] <reason>."
                            )
                    self._wake_worker_locked(
                        swarm,
                        worker,
                        prompt=prompt,
                        incoming_hop=0,
                        post_channel=worker.get("postChannel") or DEFAULT_CHANNEL,
                        attachments=attachments,
                    )
                    resumed.append(worker["name"])

            self.store.save_swarm(swarm)
            return {"swarmId": swarm["id"], "switched": switched, "resumed": resumed}

    def kill(self, name: str) -> dict[str, Any]:
        with self.store.locked():
            swarm = self._load_locked()
            targets = self._resolve_selector(swarm, name)
            killed: list[dict[str, Any]] = []
            for worker in targets:
                if worker.get("state") == "killed":
                    continue
                wname = worker.get("name")
                runner_pid = worker.get("runnerPid")
                # dsh runs in its own session/process group (runner spawns it
                # with start_new_session=True), so killing only runnerPid leaves
                # dsh orphaned. Resolve the dsh pid first (pidfile / child of
                # runner), terminate it with dsh's graceful-dispose grace, then
                # terminate the runner itself.
                dsh_pid = self._dsh_pid_for(swarm["id"], worker)
                if dsh_pid is not None and dsh_pid != runner_pid:
                    _terminate_pid(dsh_pid, grace_s=6.0)
                _terminate_pid(runner_pid, grace_s=2.0)
                current_run_id = worker.get("currentRunId")
                if current_run_id:
                    try:
                        self.store.remove_run_payload(str(current_run_id))
                    except OSError:
                        pass
                try:
                    (self.store.logs_dir / swarm["id"] / f"{wname}.dsh.pid").unlink()
                except OSError:
                    pass
                worker["runnerPid"] = None
                worker["currentRunStartedAt"] = None
                worker["currentRunId"] = None
                worker["pendingWake"] = None
                worker["launchQueuedAt"] = None
                worker["steerRequested"] = False
                worker["state"] = "killed"
                # Drop any queued launch for this worker and its run payload so
                # a killed worker cannot be relaunched by the ticker later.
                queue = swarm.get("launchQueue")
                if isinstance(queue, list):
                    kept = []
                    for item in queue:
                        if isinstance(item, dict) and item.get("worker") == wname:
                            rid = item.get("runId")
                            if rid:
                                try:
                                    self.store.remove_run_payload(str(rid))
                                except OSError:
                                    pass
                            continue
                        kept.append(item)
                    swarm["launchQueue"] = kept
                released = release_all_for_worker(ensure_resource_state(swarm), worker["name"])
                clear_worker_activity(ensure_resource_state(swarm), worker["name"])
                cleanup = cleanup_workspace(worker)
                killed.append(
                    {
                        "name": worker["name"],
                        "worktreeRemoved": bool(cleanup.get("removed")),
                        "releasedSlots": released["releasedSlots"],
                        **({"branch": worker["branch"]} if worker.get("branch") else {}),
                    }
                )
            self.store.save_swarm(swarm)
            if name in {"all"}:
                try:
                    archive_swarm(self.store, swarm["id"])
                except Exception:  # noqa: BLE001
                    pass
            return {"swarmId": swarm["id"], "killed": killed}
