"""Headless `dsh --json` turn runner, telemetry tracker, and detached worker loop."""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import time
import traceback
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

_TOOLS_DIR = Path(__file__).resolve().parents[1]
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from swarm.diagnostics import prompt_log_path, record_failure
from swarm.dshstats import load_session_stats
from swarm.store import SwarmStore, now_iso

MAX_EVENT_LOG = 50
MAX_STDERR_BYTES = 8 * 1024
DEFAULT_TURN_TIMEOUT_S = 600.0
DEFAULT_IDLE_TIMEOUT_S = 180.0
PROGRESS_THROTTLE_S = 1.5
COMMAND_TOOLS = frozenset({"bash", "exec", "sh", "shell"})
# Strong signals that a command is doing GPU / Kaggle-bench work rather than
# local source reading. Kept narrow to avoid grepping `Q4_...` names by mistake.
GPU_TASK_HINTS = (
    "kaggle_jup.py",
    "nvidia-smi",
    "bench_e2e",
    "bench_prefill",
    "bench_wave15",
    "bench_oracle",
    "/tmp/bench",
    "q4_server",
    "run_ple_residency",
    "matrix_mtp",
    "matrix_stage2",
    "remote_runner",
    "cuda_visible_devices",
    "kaggle",
)


def summarize_command(
    tool: Any, tool_input: Any, started_at: str | None = None
) -> dict[str, Any] | None:
    """Return activity metadata for an in-flight command tool call, else None."""
    if str(tool or "") not in COMMAND_TOOLS or not isinstance(tool_input, dict):
        return None
    command = str(tool_input.get("command") or "").strip()
    if not command:
        return None
    description = str(tool_input.get("description") or "").strip()
    task = description or command.splitlines()[0]
    haystack = f"{description} {command}".lower()
    sticky = bool(tool_input.get("run_in_background")) or any(
        hint in haystack
        for hint in (
            "remote_runner",
            "kaggle_jup.py bg",
            "$kj bg",
            "chain_repeat",
            "nohup ",
            "setsid ",
        )
    )
    return {
        "tool": str(tool),
        "task": task[:120],
        "command": command[:400],
        "gpu": any(hint in haystack for hint in GPU_TASK_HINTS),
        "sticky": sticky,
        "startedAt": started_at or now_iso(),
    }


def build_dsh_args(
    *,
    profile: str = "headless",
    patch_path: str | None = None,
    session_id: str | None = None,
    permission_mode: str = "danger-full-access",
    add_dirs: Iterable[str] = (),
) -> list[str]:
    args = ["--profile", profile]
    if patch_path:
        args.extend(["--patch", patch_path])
    args.append("--json")
    if session_id:
        args.extend(["--session-id", session_id])
    if permission_mode:
        args.extend(["--permission-mode", permission_mode])
    args.extend(["--approval-policy", "never"])
    for directory in add_dirs:
        if directory:
            args.extend(["--add-dir", str(directory)])
    args.append("-")
    return args


def build_worker_add_dirs(
    *,
    worker: Mapping[str, Any],
    board_home: str | Path,
    dsh_home: str | Path,
) -> list[str]:
    """Extra writable roots granted to a worker's DSH turn.

    DSH's sandbox only writes the workspace/cwd plus explicit ``--add-dir``
    roots. The live room pack lives outside a worker's workspace, so without
    this grant the owner of a ``[room-update]`` can test a patch but cannot
    apply it or reload the room — the old hand-off to ``@coordinator`` (which
    is not a wakeable worker) stalled at the last step. Granting the pack root
    here lets the owner finish the update itself. Kept even though the default
    dispatch mode is now ``danger-full-access``, so explicit
    ``--permission-mode workspace-write`` workers stay fully functional.
    """
    add_dirs: list[str] = []
    if worker.get("managedWorktree") and worker.get("gitCommonDir"):
        add_dirs.append(str(worker["gitCommonDir"]))
    add_dirs.append(str(Path(board_home).resolve()))
    dsh_home_resolved = Path(dsh_home).resolve()
    if dsh_home_resolved.is_dir():
        add_dirs.append(str(dsh_home_resolved))
    add_dirs.append(str(_TOOLS_DIR.parent.resolve()))
    return add_dirs


def add_usage_totals(
    prev: dict[str, int] | None, nxt: dict[str, Any] | None
) -> dict[str, int] | None:
    if not isinstance(nxt, dict):
        return prev
    base = prev or {
        "inputTokens": 0,
        "outputTokens": 0,
        "totalTokens": 0,
        "cacheReadTokens": 0,
        "cacheWriteTokens": 0,
        "reasoningTokens": 0,
    }
    in_tok = int(nxt.get("inputTokens") or 0)
    out_tok = int(nxt.get("outputTokens") or 0)
    tot_tok = int(nxt.get("totalTokens") or (in_tok + out_tok))
    return {
        "inputTokens": base["inputTokens"] + in_tok,
        "outputTokens": base["outputTokens"] + out_tok,
        "totalTokens": base["totalTokens"] + tot_tok,
        "cacheReadTokens": base["cacheReadTokens"] + int(nxt.get("cacheReadTokens") or 0),
        "cacheWriteTokens": base["cacheWriteTokens"] + int(nxt.get("cacheWriteTokens") or 0),
        "reasoningTokens": base["reasoningTokens"] + int(nxt.get("reasoningTokens") or 0),
    }


def create_dsh_telemetry(initial: dict[str, Any] | None = None) -> dict[str, Any]:
    init = initial or {}
    now_ms = int(time.time() * 1000)
    return {
        "sessionId": init.get("sessionId"),
        "phase": None,
        "turn": 0,
        "step": 0,
        "lastTool": None,
        "lastText": "",
        "finalText": None,
        "finalReason": None,
        "usage": dict(init["usage"]) if isinstance(init.get("usage"), dict) else None,
        "ttftMs": None,
        "tokPerSec": None,
        "dshStats": None,
        "events": [],
        "activeTools": {},
        "stderr": "",
    }


def apply_json_event(
    telemetry: dict[str, Any],
    event: dict[str, Any],
    now_ms: int | None = None,
) -> None:
    if not isinstance(event, dict):
        return
    ts_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    ev_type = event.get("type")
    record: dict[str, Any] = {"ts": now_iso(), "type": ev_type}

    if ev_type == "session":
        if event.get("sessionId"):
            telemetry["sessionId"] = str(event["sessionId"])
        record["sessionId"] = event.get("sessionId")
    elif ev_type == "status":
        phase = event.get("phase")
        if phase:
            telemetry["phase"] = phase
        if isinstance(event.get("turn"), (int, float)) and not isinstance(event.get("turn"), bool):
            telemetry["turn"] = int(event["turn"])
        if isinstance(event.get("step"), (int, float)) and not isinstance(event.get("step"), bool):
            telemetry["step"] = int(event["step"])
        usage = event.get("usage")
        if isinstance(usage, dict):
            telemetry["usage"] = add_usage_totals(telemetry.get("usage"), usage)
        record["phase"] = phase
        if event.get("reason"):
            record["reason"] = event["reason"]
    elif ev_type == "tool_call":
        if event.get("tool"):
            telemetry["lastTool"] = str(event["tool"])
        record["tool"] = event.get("tool")
        record["callId"] = event.get("callId")
        info = summarize_command(event.get("tool"), event.get("input"))
        if info is not None:
            active = telemetry.setdefault("activeTools", {})
            if not isinstance(active, dict):
                active = {}
                telemetry["activeTools"] = active
            call_id = str(event.get("callId") or f"anon-{len(active)}")
            active[call_id] = info
            if len(active) > 16:
                for stale in list(active)[:-16]:
                    active.pop(stale, None)
            record["task"] = info["task"]
            record["gpu"] = info["gpu"]
    elif ev_type == "tool_result":
        record["callId"] = event.get("callId")
        record["status"] = event.get("status")
        active = telemetry.get("activeTools")
        if isinstance(active, dict):
            active.pop(str(event.get("callId") or ""), None)
    elif ev_type == "text":
        text = event.get("text")
        if isinstance(text, str):
            telemetry["lastText"] = text[-500:]
            record["preview"] = text[:160]
    elif ev_type == "thinking":
        text = event.get("text")
        record["preview"] = text[:120] if isinstance(text, str) else ""
    elif ev_type == "final":
        if event.get("sessionId"):
            telemetry["sessionId"] = str(event["sessionId"])
        text = event.get("text")
        telemetry["finalText"] = text if isinstance(text, str) else ""
        telemetry["finalReason"] = event.get("reason")
        telemetry["activeTools"] = {}
        record["reason"] = event.get("reason")
        record["preview"] = telemetry["finalText"][:160]

    events: list[dict[str, Any]] = telemetry.setdefault("events", [])
    events.append(record)
    if len(events) > MAX_EVENT_LOG:
        del events[:-MAX_EVENT_LOG]


def _kill_process_tree(proc: subprocess.Popen[Any]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        try:
            proc.terminate()
        except OSError:
            return
    deadline = time.monotonic() + 2.0
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass


def run_dsh_turn(
    *,
    dsh_bin: str | None = None,
    cwd: str | Path,
    prompt: str,
    profile: str = "headless",
    patch_path: str | None = None,
    session_id: str | None = None,
    permission_mode: str = "danger-full-access",
    add_dirs: Iterable[str] = (),
    extra_env: dict[str, str] | None = None,
    extra_paths: Iterable[str] = (),
    log_path: str | Path | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    turn_timeout_s: float = DEFAULT_TURN_TIMEOUT_S,
    idle_timeout_s: float = DEFAULT_IDLE_TIMEOUT_S,
) -> dict[str, Any]:
    """Run one ``dsh --profile headless --json ... -`` turn synchronously."""
    binary = dsh_bin or os.environ.get("DSH_BIN") or "dsh"
    args = build_dsh_args(
        profile=profile,
        patch_path=patch_path,
        session_id=session_id,
        permission_mode=permission_mode,
        add_dirs=add_dirs,
    )
    telemetry = create_dsh_telemetry({"sessionId": session_id})
    timeout_reason: list[str] = []
    last_activity = [time.monotonic()]
    started_at = last_activity[0]
    last_progress_at = [0.0]
    stop_watch = threading.Event()
    state_lock = threading.Lock()

    log_fh = None
    pid_file = None
    if log_path is not None:
        lpath = Path(log_path)
        lpath.parent.mkdir(parents=True, exist_ok=True)
        log_fh = open(lpath, "a", encoding="utf-8")
        pid_file = lpath.with_suffix(".dsh.pid")

    def _emit_log(obj: dict[str, Any]) -> None:
        if log_fh is None:
            return
        with state_lock:
            try:
                payload = dict(obj)
                payload.setdefault("ts", now_iso())
                log_fh.write(json.dumps(payload) + "\n")
                log_fh.flush()
            except OSError:
                pass

    def _maybe_progress(force: bool = False) -> None:
        if on_progress is None:
            return
        now_m = time.monotonic()
        if not force and (now_m - last_progress_at[0]) < PROGRESS_THROTTLE_S:
            return
        last_progress_at[0] = now_m
        try:
            with state_lock:
                snapshot = dict(telemetry)
                snapshot["events"] = list(telemetry.get("events", []))
            on_progress(snapshot)
        except Exception:  # noqa: BLE001
            pass

    try:
        try:
            proc_env = os.environ.copy()
            if isinstance(extra_env, dict):
                for k, v in extra_env.items():
                    if v is not None:
                        proc_env[str(k)] = str(v)
            clean_paths = [str(p) for p in extra_paths if p]
            if clean_paths:
                existing_path = proc_env.get("PATH", "")
                proc_env["PATH"] = os.pathsep.join(
                    [*clean_paths, *([existing_path] if existing_path else [])]
                )
            proc = subprocess.Popen(
                [binary, *args],
                cwd=str(cwd),
                env=proc_env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                start_new_session=True,
            )
        except OSError as exc:
            err_msg = f"Failed to spawn {binary}: {exc}"
            telemetry["stderr"] = err_msg
            _emit_log({"type": "error", "error": err_msg})
            return {
                "ok": False,
                "aborted": False,
                "timedOut": False,
                "exitCode": None,
                "error": err_msg,
                "telemetry": telemetry,
            }

        if pid_file is not None:
            try:
                pid_file.write_text(str(proc.pid), encoding="utf-8")
            except OSError:
                pass

        def _watchdog() -> None:
            while not stop_watch.wait(0.05):
                if proc.poll() is not None:
                    return
                now_m = time.monotonic()
                if turn_timeout_s > 0 and (now_m - started_at) >= turn_timeout_s:
                    timeout_reason.append(f"turn timeout after {turn_timeout_s:.1f}s")
                    _kill_process_tree(proc)
                    return
                if idle_timeout_s > 0 and (now_m - last_activity[0]) >= idle_timeout_s:
                    timeout_reason.append(f"idle timeout after {idle_timeout_s:.1f}s with no output")
                    _kill_process_tree(proc)
                    return

        def _read_stdout() -> None:
            assert proc.stdout is not None
            for raw in proc.stdout:
                last_activity[0] = time.monotonic()
                line = raw.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    if _is_steer_shutdown_artifact(line):
                        continue
                    msg = f"[non-json stdout] {line}"
                    with state_lock:
                        telemetry["stderr"] = (telemetry["stderr"] + "\n" + msg)[-MAX_STDERR_BYTES:]
                    _emit_log({"type": "error", "error": msg})
                    continue
                if isinstance(event, dict):
                    if event.get("type") == "error" and _is_steer_shutdown_artifact(
                        str(event.get("message") or event.get("error") or "")
                    ):
                        continue
                    with state_lock:
                        apply_json_event(telemetry, event)
                    _emit_log(event)
                    # Tool start/end must reach the board promptly; otherwise a
                    # long command is invisible while it runs.
                    _maybe_progress(force=event.get("type") in {"tool_call", "tool_result"})

        def _is_steer_shutdown_artifact(text: str) -> bool:
            # Killing a dsh turn on purpose (steer) can race its session-handle
            # teardown; this DSH shutdown error is not a worker failure.
            lowered = text.lower()
            return "on a closed handle" in lowered or "sessionhandleclosederror" in lowered

        def _read_stderr() -> None:
            assert proc.stderr is not None
            for raw in proc.stderr:
                last_activity[0] = time.monotonic()
                text = raw.strip()
                if text and _is_steer_shutdown_artifact(text):
                    continue
                with state_lock:
                    telemetry["stderr"] = (telemetry["stderr"] + raw)[-MAX_STDERR_BYTES:]
                if text:
                    _emit_log({"type": "error", "error": text})

        watcher = threading.Thread(target=_watchdog, daemon=True)
        out_t = threading.Thread(target=_read_stdout, daemon=True)
        err_t = threading.Thread(target=_read_stderr, daemon=True)
        watcher.start()
        out_t.start()
        err_t.start()

        try:
            assert proc.stdin is not None
            proc.stdin.write(prompt)
            proc.stdin.close()
        except OSError:
            pass

        exit_code = proc.wait()
        stop_watch.set()
        out_t.join(timeout=2.0)
        err_t.join(timeout=2.0)
        watcher.join(timeout=1.0)
        _maybe_progress(force=True)

        if timeout_reason:
            err_msg = timeout_reason[0]
            _emit_log({"type": "error", "error": err_msg})
            return {
                "ok": False,
                "aborted": False,
                "timedOut": True,
                "exitCode": exit_code,
                "error": err_msg,
                "telemetry": telemetry,
            }

        ok = exit_code == 0 and telemetry.get("finalText") is not None
        if exit_code == 0 and telemetry.get("finalText") is None:
            ok = True
        error = None
        if exit_code != 0:
            stderr_tail = (telemetry.get("stderr") or "").strip().splitlines()
            detail = stderr_tail[-1] if stderr_tail else f"exit code {exit_code}"
            error = f"dsh exited with code {exit_code}: {detail}"
        return {
            "ok": ok,
            "aborted": False,
            "timedOut": False,
            "exitCode": exit_code,
            "error": error,
            "telemetry": telemetry,
        }
    finally:
        stop_watch.set()
        if pid_file is not None:
            try:
                pid_file.unlink()
            except OSError:
                pass
        if log_fh is not None:
            try:
                log_fh.close()
            except OSError:
                pass


def spawn_detached_runner(
    home_dir: str | Path,
    swarm_id: str,
    worker_name: str,
    run_id: str,
) -> int:
    """Spawn a detached Python process executing one worker turn (and any wake chain).

    Runner stdout/stderr (including Python tracebacks) are appended to
    ``<home>/logs/<swarm>/<worker>.runner.log`` so later diagnosis can see why a
    launch or turn failed instead of losing it to /dev/null.
    """
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--home",
        str(home_dir),
        "--swarm",
        str(swarm_id),
        "--worker",
        str(worker_name),
        "--run-id",
        str(run_id),
    ]
    log_dir = Path(home_dir) / "logs" / str(swarm_id)
    log_fh = None
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        log_fh = open(log_dir / f"{worker_name}.runner.log", "a", encoding="utf-8")
    except OSError:
        log_fh = None
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(_TOOLS_DIR.parent),
            stdin=subprocess.DEVNULL,
            stdout=log_fh if log_fh is not None else subprocess.DEVNULL,
            stderr=subprocess.STDOUT if log_fh is not None else subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
            env=os.environ.copy(),
        )
    finally:
        if log_fh is not None:
            log_fh.close()
    return int(proc.pid)


def _append_prompt_log(store: SwarmStore, swarm_id: str, worker_name: str, run_id: str, payload: dict[str, Any]) -> None:
    path = prompt_log_path(store, swarm_id, worker_name)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "ts": now_iso(),
            "runId": run_id,
            "incomingHop": payload.get("incomingHop"),
            "postChannel": payload.get("postChannel"),
            "prompt": str(payload.get("prompt") or ""),
        }
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
            fh.flush()
    except OSError:
        pass


def _run_detached_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Detached SwarmForge dsh worker runner")
    parser.add_argument("--home", required=True)
    parser.add_argument("--swarm", required=True)
    parser.add_argument("--worker", required=True)
    parser.add_argument("--run-id", required=True)
    args = parser.parse_args(argv)

    from swarm.manager import SwarmManager

    store = SwarmStore(args.home)
    mgr = SwarmManager(store, swarm_id=args.swarm)
    current_run_id: str | None = args.run_id
    dsh_home_env = os.environ.get("DSH_HOME")
    dsh_home = Path(dsh_home_env).expanduser() if dsh_home_env else (Path.home() / ".dsh")

    def _attach_dsh_stats(telemetry: Any) -> None:
        """Fill TTFT/tok/s from DSH's own session stats (no invented timers)."""
        if not isinstance(telemetry, dict):
            return
        session_id = telemetry.get("sessionId")
        stats = load_session_stats(dsh_home, str(session_id)) if session_id else None
        telemetry["dshStats"] = stats
        telemetry["ttftMs"] = stats.get("ttftMs") if stats else None
        telemetry["tokPerSec"] = stats.get("tokPerSec") if stats else None

    try:
        while current_run_id:
            payload = store.read_run_payload(current_run_id)
            store.remove_run_payload(current_run_id)
            if not payload:
                print(f"[runner] {now_iso()} no payload for run={current_run_id}", flush=True)
                return 1

            prompt = str(payload.get("prompt") or "")
            incoming_hop = int(payload.get("incomingHop") or 0)
            dsh_bin = payload.get("dshBin")
            turn_timeout_s = float(payload.get("turnTimeoutS") or DEFAULT_TURN_TIMEOUT_S)
            idle_timeout_s = float(payload.get("idleTimeoutS") or DEFAULT_IDLE_TIMEOUT_S)
            post_channel = payload.get("postChannel")
            extra_env = payload.get("extraEnv") if isinstance(payload.get("extraEnv"), dict) else None
            extra_paths = payload.get("extraPaths") if isinstance(payload.get("extraPaths"), list) else ()
            _append_prompt_log(store, args.swarm, args.worker, current_run_id, payload)
            print(
                f"[runner] {now_iso()} start worker={args.worker} run={current_run_id} "
                f"hop={incoming_hop} prompt_chars={len(prompt)}",
                flush=True,
            )

            with store.locked():
                swarm = store.load_swarm(args.swarm, normalize=False)
                if not swarm:
                    print(f"[runner] {now_iso()} swarm {args.swarm} missing", flush=True)
                    return 1
                worker = swarm.get("workers", {}).get(args.worker)
                if not worker or worker.get("state") == "killed":
                    print(f"[runner] {now_iso()} worker {args.worker} killed/missing", flush=True)
                    return 0
                worker["state"] = "working"
                worker["runnerPid"] = os.getpid()
                worker["currentRunStartedAt"] = now_iso()
                worker["lastActivityAt"] = worker["currentRunStartedAt"]
                worker_cwd = worker.get("workspacePath") or swarm.get("cwd") or os.getcwd()
                profile = worker.get("profile") or "headless"
                patch_path = worker.get("patchPath")
                session_id = worker.get("sessionId")
                permission_mode = worker.get("permissionMode") or "danger-full-access"
                if extra_env is None and isinstance(worker.get("extraEnv"), dict):
                    extra_env = worker["extraEnv"]
                if not extra_paths and isinstance(worker.get("extraPaths"), list):
                    extra_paths = worker["extraPaths"]
                # Identify the worker to its own tool calls so mid-turn `sf swarm post`
                # attributes the message to this callsign instead of "coordinator".
                merged_env = dict(extra_env) if isinstance(extra_env, dict) else {}
                merged_env.setdefault("SWARM_WORKER", args.worker)
                merged_env.setdefault("SWARM_BOARD_HOME", str(store.home_dir.resolve()))
                merged_env.setdefault("SWARM_SWARM_ID", args.swarm)
                # Mid-turn CLI posts must continue the current peer chain instead of
                # resetting `--hop 0`, or the 12-hop auto-wake guard is bypassed.
                merged_env.setdefault("SWARM_HOP", str(incoming_hop))
                # Convenience handles so workers can call the board CLI from any cwd.
                merged_env.setdefault("SWARM_PACK", str(_TOOLS_DIR.parent))
                merged_env.setdefault("SWARM_CLI", f"python3 {_TOOLS_DIR / 'sf.py'}")
                # Wave-15 safe spawn: anything executed inside a worker's DSH
                # turn (including mid-turn `sf swarm post`) must not spawn peer
                # runners from this process tree; wakes are queued for the
                # ticker to launch outside the triggering DSH/sandbox cgroup.
                merged_env.setdefault("SWARM_IN_WORKER_TURN", "1")
                extra_env = merged_env
                # Board home, DSH home and the live room pack are all outside the
                # worker's cwd; grant them so mid-turn CLI posts work and the
                # owner can apply + reload a tested room-update itself.
                add_dirs = build_worker_add_dirs(
                    worker=worker,
                    board_home=store.home_dir,
                    dsh_home=dsh_home,
                )
                store.save_swarm(swarm)

            log_path = store.worker_log_path(args.swarm, args.worker)

            def _on_progress(snapshot: dict[str, Any]) -> None:
                _attach_dsh_stats(snapshot)
                mgr.record_worker_progress(
                    swarm_id=args.swarm,
                    worker_name=args.worker,
                    telemetry=snapshot,
                )

            result = run_dsh_turn(
                dsh_bin=dsh_bin,
                cwd=worker_cwd,
                prompt=prompt,
                profile=profile,
                patch_path=patch_path,
                session_id=session_id,
                permission_mode=permission_mode,
                add_dirs=add_dirs,
                extra_env=extra_env,
                extra_paths=extra_paths,
                log_path=log_path,
                on_progress=_on_progress,
                turn_timeout_s=turn_timeout_s,
                idle_timeout_s=idle_timeout_s,
            )

            _attach_dsh_stats(result.get("telemetry"))
            outcome = mgr.finish_worker_turn(
                swarm_id=args.swarm,
                worker_name=args.worker,
                result=result,
                incoming_hop=incoming_hop,
                post_channel=post_channel,
            )
            print(
                f"[runner] {now_iso()} end worker={args.worker} run={current_run_id} "
                f"ok={outcome.get('ok')} selfNext={bool(outcome.get('selfNextRunId'))}",
                flush=True,
            )
            current_run_id = outcome.get("selfNextRunId")
        return 0
    except Exception as exc:  # noqa: BLE001 - last-resort crash capture
        traceback.print_exc()
        try:
            record_failure(
                store,
                args.swarm,
                worker=args.worker,
                kind="runner_crash",
                error=f"{type(exc).__name__}: {exc}",
                extra={"traceback": traceback.format_exc()[-4000:]},
            )
        except Exception:  # noqa: BLE001
            pass
        return 1


if __name__ == "__main__":
    raise SystemExit(_run_detached_main())
