"""Headless `dsh --json` turn runner, telemetry tracker, and detached worker loop."""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import select
import shutil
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
# JSON mode emits only committed events; a long reasoning/model step can be
# silent for minutes. No-output idle killing is therefore disabled by default
# and, when explicitly configured, floored above dsh's own 300s stream-idle
# watchdog so the runner does not kill a healthy dsh stream first.
DEFAULT_IDLE_TIMEOUT_S = 0.0
MIN_JSON_IDLE_TIMEOUT_S = 360.0
DEFAULT_KILL_GRACE_S = 6.0  # dsh graceful dispose bound is 5s
DEFAULT_MAX_RETRIES = 3
DEFAULT_RETRY_BASE_DELAY_S = 0.5
DEFAULT_RETRY_MAX_DELAY_S = 30.0
DEFAULT_RETRY_JITTER_RATIO = 0.1
MAX_PROTOCOL_ERRORS = 20
PROGRESS_THROTTLE_S = 1.5
DEFAULT_RUNNER_BACKEND = "dsh"
VALID_RUNNER_BACKENDS = ("dsh", "native")
DEFAULT_NATIVE_NODE = "/home/vttin1/.nvm/versions/node/v26.13.1/bin/node"
DEFAULT_NATIVE_CLI = "/home/vttin1/repos/dsh-lite/dist/runner/cli.js"
RUNNER_BACKEND_CONFIG_FILENAME = "runner_backend.json"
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
        "contextTokens": None,
        "ttftMs": None,
        "tokPerSec": None,
        "dshStats": None,
        "events": [],
        "activeTools": {},
        "stderr": "",
        # Hardened outcome/protocol fields (additive; old consumers ignore them).
        "finalSeen": False,
        "error": None,
        "failure": None,
        "retries": [],
        "attempts": 0,
        "protocolErrors": [],
        "stdinError": None,
        "signal": None,
        "stderrDsh": [],
    }


def _parse_error_text(text: Any) -> tuple[str | None, str]:
    """Split a dsh error string like 'PI_AI_ERROR: 404 page not found'."""
    raw = str(text or "").strip()
    match = re.match(r"^([A-Z][A-Z0-9_]{1,40})\s*:\s*(.*)$", raw, re.DOTALL)
    if match:
        return match.group(1), match.group(2).strip()
    return None, raw


def _structured_error_from_reason(reason: Any) -> dict[str, Any] | None:
    if not isinstance(reason, dict):
        return None
    if reason.get("kind") != "error":
        return None
    err = reason.get("error")
    if isinstance(err, dict):
        out = dict(err)
    else:
        out = {"message": str(err or "turn ended with error")}
    out.setdefault("message", "turn ended with error")
    out["kind"] = "error"
    return out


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
    if event.get("truncated"):
        record["truncated"] = True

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
            prompt = 0
            for camel, snake in (
                ("inputTokens", "input_tokens"),
                ("cacheReadTokens", "cache_read_tokens"),
                ("cacheWriteTokens", "cache_write_tokens"),
            ):
                v = usage.get(camel, usage.get(snake))
                if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
                    prompt += int(v)
            telemetry["contextTokens"] = prompt
        record["phase"] = phase
        if event.get("reason"):
            record["reason"] = event["reason"]
            if isinstance(event["reason"], dict):
                reason = event["reason"]
                if reason.get("kind") == "error" and telemetry.get("error") is None:
                    err = _structured_error_from_reason(reason)
                    if err is not None:
                        telemetry["error"] = err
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
        if event.get("error") is not None:
            record["error"] = event.get("error")
        if event.get("result"):
            record["preview"] = str(event.get("result"))[:160]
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
        telemetry["finalSeen"] = True
        if event.get("sessionId"):
            telemetry["sessionId"] = str(event["sessionId"])
        text = event.get("text")
        telemetry["finalText"] = text if isinstance(text, str) else ""
        telemetry["finalReason"] = event.get("reason")
        telemetry["activeTools"] = {}
        record["reason"] = event.get("reason")
        record["preview"] = telemetry["finalText"][:160]
        if isinstance(event.get("reason"), dict):
            err = _structured_error_from_reason(event["reason"])
            if err is not None:
                if event.get("reason", {}).get("error") is not None:
                    record["error"] = event["reason"].get("error")
                telemetry["error"] = err
    elif ev_type in {"assistant_delta", "reasoning_delta"}:
        # Live-streaming chunks are logged to the worker JSONL for the UI, but
        # are not part of dsh telemetry/outcome accounting (bounded log only).
        return
    elif ev_type == "error":
        msg = event.get("message")
        if msg is None:
            msg = event.get("error")
        if msg is None:
            msg = "dsh error event"
        msg_text = str(msg)
        telemetry["error"] = {"kind": "error_event", "message": msg_text}
        record["message"] = msg_text
        if event.get("error") is not None:
            record["error"] = event.get("error")

    events: list[dict[str, Any]] = telemetry.setdefault("events", [])
    events.append(record)
    if len(events) > MAX_EVENT_LOG:
        del events[:-MAX_EVENT_LOG]


def runner_backend_config_path(
    board_home: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path | None:
    """Resolve the per-board runner backend config path (if a board home is known)."""
    source = env if env is not None else os.environ
    raw = str(board_home or source.get("SWARM_BOARD_HOME") or "").strip()
    if not raw:
        return None
    return Path(raw).expanduser() / RUNNER_BACKEND_CONFIG_FILENAME


def _normalize_backend(value: Any, *, source: str) -> str:
    backend = str(value or "").strip().lower()
    if backend not in VALID_RUNNER_BACKENDS:
        raise ValueError(
            f"invalid runner backend {value!r} from {source}; expected one of: "
            + ", ".join(VALID_RUNNER_BACKENDS)
        )
    return backend


def resolve_runner_backend(
    worker: str | None = None,
    *,
    board_home: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Select the runner backend for one turn.

    Precedence: env SWARM_RUNNER_BACKEND > env SWARM_RUNNER >
    $SWARM_BOARD_HOME/runner_backend.json (workers[worker] then default) >
    default "dsh".  The config file is optional and absent by default, so
    behavior is unchanged unless explicitly configured.
    """
    source = env if env is not None else os.environ
    for key in ("SWARM_RUNNER_BACKEND", "SWARM_RUNNER"):
        raw = str(source.get(key) or "").strip()
        if raw:
            return _normalize_backend(raw, source=f"env {key}")
    path = runner_backend_config_path(board_home, source)
    if path is not None:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = None
        except (OSError, json.JSONDecodeError):
            # Missing or malformed config is treated as absent: never crash or
            # silently mis-route turns because of a bad operator config file.
            data = None
        if isinstance(data, dict):
            workers = data.get("workers")
            if worker is not None and isinstance(workers, dict) and worker in workers:
                return _normalize_backend(
                    workers[worker], source=f"{path} workers[{worker!r}]"
                )
            if data.get("default") is not None:
                return _normalize_backend(data.get("default"), source=f"{path} default")
    return DEFAULT_RUNNER_BACKEND


def build_runner_command(
    backend: str,
    *,
    dsh_bin: str | None = None,
    node: str | None = None,
    cli: str | None = None,
    profile: str = "headless",
    patch_path: str | None = None,
    session_id: str | None = None,
    permission_mode: str = "danger-full-access",
    add_dirs: Iterable[str] = (),
    env: Mapping[str, str] | None = None,
) -> list[str]:
    """Build the exact child argv for dsh or the native TS/Node runner.

    Native keeps the identical headless CLI flag contract
    (--profile/--patch/--json/--session-id/--permission-mode/
    --approval-policy/--add-dir/... -) so stdin/JSON/session/resume logic is
    shared, and runs as [node, cli.js, *flags].
    """
    args = build_dsh_args(
        profile=profile,
        patch_path=patch_path,
        session_id=session_id,
        permission_mode=permission_mode,
        add_dirs=add_dirs,
    )
    source = env if env is not None else os.environ
    normalized = _normalize_backend(backend, source="runner command")
    if normalized == "native":
        node_bin = str(
            node or source.get("SWARM_NATIVE_NODE") or DEFAULT_NATIVE_NODE
        ).strip()
        cli_path = str(
            cli or source.get("SWARM_NATIVE_CLI") or DEFAULT_NATIVE_CLI
        ).strip()
        return [node_bin, cli_path, *args]
    binary = dsh_bin or source.get("DSH_BIN") or "dsh"
    return [str(binary), *args]


def _native_command_missing(command: list[str]) -> list[str]:
    """Return human-actionable missing pieces for a native runner command."""
    missing: list[str] = []
    node = command[0] if command else ""
    cli = command[1] if len(command) > 1 else ""
    if not node:
        missing.append("node executable is empty (set SWARM_NATIVE_NODE)")
    elif os.sep in node or (os.altsep and os.altsep in node):
        if not (os.path.isfile(node) and os.access(node, os.X_OK)):
            missing.append(f"node executable not found/executable: {node} (set SWARM_NATIVE_NODE)")
    elif shutil.which(node) is None:
        missing.append(f"node executable not found on PATH: {node} (set SWARM_NATIVE_NODE)")
    if not cli:
        missing.append("native runner CLI path is empty (set SWARM_NATIVE_CLI)")
    elif not os.path.isfile(cli):
        missing.append(f"native runner CLI not found: {cli} (set SWARM_NATIVE_CLI)")
    return missing


def _iter_fd_lines(fd: int, stop_event: threading.Event) -> Iterable[str]:
    """Read newline-delimited text from a raw fd without blocking close().

    A descendant that inherited stdout/stderr can keep the pipe open long after
    the direct dsh child exits. Reading with select/os.read and a stop event
    lets the runner abandon the pipe immediately on child exit instead of
    blocking in a buffered Python file iterator (or in TextIOWrapper.close()).
    """
    buffer = b""
    while not stop_event.is_set():
        try:
            readable, _, _ = select.select([fd], [], [], 0.1)
        except (OSError, ValueError):
            break
        if not readable:
            continue
        try:
            chunk = os.read(fd, 65536)
        except (BlockingIOError, InterruptedError):
            continue
        except OSError:
            break
        if not chunk:
            break
        buffer += chunk
        while b"\n" in buffer:
            line_bytes, buffer = buffer.split(b"\n", 1)
            yield line_bytes.decode("utf-8", errors="replace")
    # Child exited / stop requested: drain any already-buffered readable data
    # (e.g. a fast final line still in the pipe) without blocking on descendants
    # that inherited the write end.
    if stop_event.is_set():
        drained = 0
        while drained < 1_048_576:
            try:
                readable, _, _ = select.select([fd], [], [], 0)
            except (OSError, ValueError):
                break
            if not readable:
                break
            try:
                chunk = os.read(fd, 65536)
            except (BlockingIOError, InterruptedError):
                break
            except OSError:
                break
            if not chunk:
                break
            drained += len(chunk)
            buffer += chunk
            while b"\n" in buffer:
                line_bytes, buffer = buffer.split(b"\n", 1)
                yield line_bytes.decode("utf-8", errors="replace")
    if buffer:
        yield buffer.decode("utf-8", errors="replace")


def _close_pipe(pipe: Any) -> None:
    if pipe is None:
        return
    try:
        pipe.close()
    except Exception:  # noqa: BLE001
        pass


def _kill_process_tree(proc: subprocess.Popen[Any] | None, grace_s: float = DEFAULT_KILL_GRACE_S) -> None:
    """Terminate a dsh process group gracefully, then reap it.

    dsh's launcher treats SIGTERM as a graceful stop and bounds tree disposal
    at 5s, so the default grace is >=6s before SIGKILL. Always poll before
    killpg to avoid signalling a recycled pid, and reap after SIGKILL.
    """
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            try:
                proc.wait(timeout=0.2)
            except Exception:  # noqa: BLE001
                pass
            return
    except Exception:  # noqa: BLE001
        pass
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass
    deadline = time.monotonic() + max(0.0, float(grace_s))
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
    try:
        proc.wait(timeout=5.0)
    except Exception:  # noqa: BLE001
        pass


_RETRYABLE_CODES = frozenset({"RATE_LIMIT", "SERVER", "TIMEOUT", "TRANSPORT", "EMPTY_RESPONSE", "INVALID_TOOL_ARGUMENTS"})
_NON_RETRYABLE_CODES = frozenset({
    "AUTH", "QUOTA", "INVALID_REQUEST", "CONTEXT_WINDOW_EXCEEDED",
    "MODEL_SWITCH_COMPACTION_FAILED", "MANUALCOMPACTIONERROR",
})


def _parse_leading_code(text: str) -> tuple[str | None, str]:
    raw = str(text or "").strip()
    match = re.match(r"^([A-Z][A-Z0-9_]{1,40})\s*:\s*(.*)$", raw, re.DOTALL)
    if match:
        return match.group(1), match.group(2).strip()
    return None, raw


def _extract_retry_after_ms(failure: dict[str, Any], message: str) -> int | None:
    for key in ("providerRetryAfterMs", "retryAfterMs", "retry_after_ms", "retry-after-ms"):
        value = failure.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
            return int(value)
    # JSON body embedded in provider messages, e.g. RATE_LIMIT: 429: {...}
    brace = message.find("{")
    if brace >= 0:
        try:
            body = json.loads(message[brace:])
        except (ValueError, TypeError):
            body = None
        if isinstance(body, dict):
            for key in ("providerRetryAfterMs", "retryAfterMs", "retry_after_ms", "retry-after-ms"):
                value = body.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
                    return int(value)
            for key in ("retry-after", "retryAfter"):
                value = body.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
                    return int(float(value) * 1000)
    match = re.search(r"retry[-_ ]?after(?:\s*ms)?\s*[:=]\s*([0-9.]+)", message, re.IGNORECASE)
    if match:
        try:
            value = float(match.group(1))
        except ValueError:
            return None
        return int(value if value >= 100 else value * 1000)
    return None


def _classify_failure(
    telemetry: dict[str, Any],
    exit_code: int,
    *,
    timeout_reason: str = "",
    signal_num: int | None = None,
) -> dict[str, Any]:
    """Build a structured failure verdict from telemetry/protocol signals."""
    failure: dict[str, Any] = {
        "kind": "unknown",
        "code": None,
        "status": None,
        "message": "",
        "requestId": None,
        "traceId": None,
        "retryAfterMs": None,
        "retryable": False,
        "category": "unknown",
        "exitCode": exit_code,
        "reasonKind": None,
        "stderrDsh": [],
    }
    reason = telemetry.get("finalReason")
    reason_kind = reason.get("kind") if isinstance(reason, dict) else None
    failure["reasonKind"] = reason_kind if isinstance(reason_kind, str) else None

    if signal_num is not None:
        failure["kind"] = "signal"
        failure["message"] = f"runner received signal {signal_num}"
        failure["category"] = "signal"
        return failure
    if timeout_reason:
        failure["kind"] = "timeout"
        failure["message"] = timeout_reason
        if str(timeout_reason).startswith("turn timeout"):
            failure["category"] = "turn_timeout"
            failure["retryable"] = False
        else:
            failure["category"] = "idle_timeout"
            failure["retryable"] = False
        return failure

    err_obj: dict[str, Any] | None = None
    if isinstance(reason, dict) and reason_kind == "error" and isinstance(reason.get("error"), dict):
        err_obj = reason["error"]
        failure["kind"] = "final_reason_error"
    if err_obj is None and isinstance(telemetry.get("error"), dict):
        err_obj = telemetry["error"]
        failure["kind"] = str(err_obj.get("kind") or "error_event")
    if err_obj is not None:
        for key in ("code", "status", "message", "requestId", "traceId", "providerRetryAfterMs"):
            if err_obj.get(key) is not None:
                failure[key] = err_obj.get(key)
        if not failure["message"]:
            failure["message"] = str(err_obj.get("message") or "")
        if not failure.get("code"):
            parsed_code, parsed_msg = _parse_leading_code(str(failure["message"]))
            if parsed_code:
                failure["code"] = parsed_code
                failure["message"] = parsed_msg

    stderr_text = str(telemetry.get("stderr") or "")
    dsh_lines: list[str] = []
    for line in stderr_text.splitlines():
        match = re.match(r"^\s*dsh:\s*(.+)$", line)
        if not match:
            continue
        body = match.group(1).strip()
        if not body or _is_steer_shutdown_artifact_text(body):
            continue
        dsh_lines.append(body)
    failure["stderrDsh"] = dsh_lines[-5:]
    if not failure["message"] and dsh_lines:
        code, msg = _parse_leading_code(dsh_lines[0])
        failure["code"] = failure["code"] or code
        failure["message"] = msg or dsh_lines[0]
        failure["kind"] = "stderr" if failure["kind"] == "unknown" else failure["kind"]

    if not failure["message"]:
        if telemetry.get("protocolErrors"):
            failure["kind"] = "protocol"
            failure["message"] = str(telemetry["protocolErrors"][0])
        elif reason_kind and reason_kind != "completed":
            failure["kind"] = "final_reason"
            failure["message"] = str(reason_kind)
        elif exit_code != 0:
            failure["message"] = f"exit code {exit_code}"
        elif not telemetry.get("finalSeen"):
            failure["kind"] = "protocol"
            failure["message"] = "no final event received"
        else:
            failure["message"] = "unknown failure"

    code = str(failure.get("code") or "")
    if code:
        failure["code"] = code.upper()
    message = str(failure.get("message") or "")
    # Enrich from JSON body when provider embeds one in the message.
    brace = message.find("{")
    if brace >= 0:
        try:
            body = json.loads(message[brace:])
        except (ValueError, TypeError):
            body = None
        if isinstance(body, dict):
            for src_key, dst_key in (("code", "code"), ("status", "status"), ("message", "message"),
                                     ("requestId", "requestId"), ("traceId", "traceId")):
                if failure.get(dst_key) is None and body.get(src_key) is not None:
                    failure[dst_key] = body.get(src_key)
            for key in ("providerRetryAfterMs", "retryAfterMs", "retry-after-ms", "retry-after", "retryAfter"):
                if body.get(key) is not None:
                    failure[key] = body.get(key)
                    break
    failure["retryAfterMs"] = _extract_retry_after_ms(failure, message)
    status = failure.get("status")
    if not isinstance(status, int) or isinstance(status, bool):
        status_int = None
        match = re.search(r"(?<!\d)([45]\d\d)(?!\d)", f"{failure.get('code') or ''} {message}")
        if match:
            status_int = int(match.group(1))
        status = status_int
        failure["status"] = status_int
    text = f"{failure.get('code') or ''} {message}".lower()
    code_upper = str(failure.get("code") or "").upper()

    # Steer shutdown artifacts alone are not real errors.
    if (not message or _is_steer_shutdown_artifact_text(text)) and not dsh_lines and code_upper not in _RETRYABLE_CODES:
        if _is_steer_shutdown_artifact_text(str(telemetry.get("stderr") or "")):
            failure["category"] = "steered"
            failure["kind"] = "steered"
            failure["message"] = "steer interrupted turn"
            return failure

    if reason_kind in {"aborted", "blocked", "max-tokens", "interrupted", "forked"}:
        failure["category"] = reason_kind
        failure["retryable"] = False
        return failure
    if telemetry.get("protocolErrors"):
        failure["category"] = "protocol"
        if not message or failure["kind"] == "unknown":
            failure["message"] = str(telemetry["protocolErrors"][0])
        failure["retryable"] = False
        return failure
    if not telemetry.get("finalSeen") and exit_code == 0 and failure["kind"] in {"unknown", "protocol"}:
        failure["category"] = "no_final"
        failure["kind"] = "protocol"
        failure["message"] = "dsh exited 0 without a final event"
        failure["retryable"] = False
        return failure
    if code_upper in ("AUTH",) or status in (401, 403):
        failure["category"] = "auth"
    elif code_upper == "CONTEXT_WINDOW_EXCEEDED" or "context window" in text or "context length" in text or "context overflow" in text or "too many tokens" in text:
        failure["category"] = "context_overflow"
    elif code_upper == "QUOTA" or "quota" in text:
        failure["category"] = "quota"
    elif status == 429 or code_upper == "RATE_LIMIT" or any(
        phrase in text
        for phrase in (
            "rate limit", "rate_limit", "too many requests", "seat limit", "seat_limit",
            "seat rate", "overloaded", "capacity exceeded", "concurrent limit",
        )
    ):
        failure["category"] = "rate_limit"
        failure["retryable"] = True
    elif status in (400, 413) or code_upper == "INVALID_REQUEST":
        failure["category"] = "invalid_request"
    elif (isinstance(status, int) and 500 <= status < 600) or code_upper == "SERVER":
        failure["category"] = "server_5xx"
        failure["retryable"] = True
    elif status == 404:
        if "page not found" in text or "gateway" in text or "upstream" in text or code_upper in {"PI_AI_ERROR", "TRANSPORT", "SERVER"}:
            failure["category"] = "gateway_404"
            failure["retryable"] = True
        else:
            failure["category"] = "not_found"
    elif code_upper == "TIMEOUT" or "timed out" in text or "timeout" in text or "stream idle" in text:
        failure["category"] = "timeout"
        failure["retryable"] = True
    elif code_upper == "TRANSPORT" or any(
        phrase in text
        for phrase in (
            "stream was interrupted", "response stream was interrupted", "upstream response stream",
            "premature close", "econnreset", "econnrefused", "socket hang up", "fetch failed",
            "network error", "connection reset", "connection closed", "terminated",
        )
    ):
        failure["category"] = "transport"
        failure["retryable"] = True
    elif code_upper in {"EMPTY_RESPONSE", "INVALID_TOOL_ARGUMENTS"} or "empty response" in text or "invalid tool" in text:
        failure["category"] = "empty_or_invalid_args"
        failure["retryable"] = True
    elif code_upper in _NON_RETRYABLE_CODES:
        failure["category"] = code_upper.lower()
    elif code_upper == "PI_AI_ERROR" and ("upstream" in text or "stream" in text):
        failure["category"] = "transport"
        failure["retryable"] = True
    elif reason_kind and reason_kind != "completed":
        failure["category"] = str(reason_kind)
    else:
        failure["category"] = "unknown"
    return failure


def _format_failure_error(failure: dict[str, Any], exit_code: int | None) -> str:
    category = failure.get("category")
    code = failure.get("code")
    message = str(failure.get("message") or "").strip()
    reason_kind = failure.get("reasonKind")
    if category == "no_final":
        return f"dsh exited with code {exit_code} without a final event"
    if category == "protocol":
        return f"invalid dsh stdout protocol: {message}"
    if category == "signal":
        return message or "runner interrupted by signal"
    if failure.get("kind") == "timeout":
        return message or "timeout"
    if category in {"steered"}:
        return message or "steer interrupted turn"
    if category in {"aborted", "blocked", "max-tokens", "interrupted", "forked"}:
        detail = str(reason_kind or category)
        return f"dsh exited with code {exit_code}: {detail}"
    if code and message:
        return f"dsh exited with code {exit_code}: {code}: {message}"
    if code:
        return f"dsh exited with code {exit_code}: {code}"
    if message:
        return f"dsh exited with code {exit_code}: {message}"
    return f"dsh exited with code {exit_code}"


def _compute_retry_delay(
    attempt_index: int,
    failure: dict[str, Any],
    *,
    base_delay_s: float,
    max_delay_s: float,
    jitter_ratio: float,
) -> float:
    retry_after = failure.get("retryAfterMs")
    if isinstance(retry_after, (int, float)) and not isinstance(retry_after, bool) and retry_after >= 0:
        return max(0.0, min(max_delay_s, float(retry_after) / 1000.0))
    raw = min(max_delay_s, max(0.0, base_delay_s) * (2 ** attempt_index))
    jitter = max(0.0, min(1.0, jitter_ratio))
    if jitter > 0:
        raw *= 1.0 + random.uniform(-jitter, jitter)
    return max(0.0, min(max_delay_s, raw))


def _is_steer_shutdown_artifact_text(text: str) -> bool:
    lowered = str(text or "").lower()
    return "on a closed handle" in lowered or "sessionhandleclosederror" in lowered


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
    max_retries: int | None = None,
    retry_base_delay_s: float = DEFAULT_RETRY_BASE_DELAY_S,
    retry_max_delay_s: float = DEFAULT_RETRY_MAX_DELAY_S,
    retry_jitter_ratio: float = DEFAULT_RETRY_JITTER_RATIO,
    kill_grace_s: float = DEFAULT_KILL_GRACE_S,
    worker: str | None = None,
    board_home: str | Path | None = None,
    backend: str | None = None,
    attachments: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run one ``dsh --profile headless --json ... -`` turn synchronously.

    Strict outcome: success requires exit code 0 AND a final JSON event whose
    ``reason.kind == 'completed'``. Transient provider/transport failures are
    retried with bounded exponential backoff + jitter (same session-id/add-dir
    arguments). Signals/timeouts terminate the dsh process group gracefully
    (>=6s before SIGKILL) and always reap it.
    """
    # Resolve backend before spawning. Invalid selector/config is an actionable
    # fail-fast error (no retry); absent config/env keeps default "dsh".
    try:
        selected_backend = (
            _normalize_backend(backend, source="explicit backend")
            if backend is not None
            else resolve_runner_backend(worker, board_home=board_home)
        )
    except ValueError as exc:
        err_msg = str(exc)
        telemetry = create_dsh_telemetry({"sessionId": session_id})
        failure = {
            "kind": "backend", "code": "INVALID_RUNNER_BACKEND", "status": None,
            "message": err_msg, "requestId": None, "traceId": None,
            "retryAfterMs": None, "retryable": False, "category": "backend",
            "exitCode": None, "reasonKind": None, "stderrDsh": [],
        }
        telemetry["failure"] = failure
        telemetry["error"] = failure
        telemetry["attempts"] = 0
        telemetry["backend"] = str(backend or "").strip().lower() or DEFAULT_RUNNER_BACKEND
        return {
            "ok": False, "aborted": False, "timedOut": False,
            "exitCode": None, "error": err_msg, "failure": failure,
            "attempts": 0, "retries": [],
            "backend": str(backend).strip().lower() if isinstance(backend, str) and backend.strip() else DEFAULT_RUNNER_BACKEND,
            "telemetry": telemetry,
        }
    initial_session_id = session_id
    resume_session_id = session_id
    last_discovered_session_id: str | None = session_id
    if max_retries is None:
        try:
            max_retries = int(os.environ.get("SWARM_RUNNER_MAX_RETRIES", str(DEFAULT_MAX_RETRIES)))
        except ValueError:
            max_retries = DEFAULT_MAX_RETRIES
    max_retries = max(0, int(max_retries))

    log_fh = None
    pid_file = None
    if log_path is not None:
        lpath = Path(log_path)
        lpath.parent.mkdir(parents=True, exist_ok=True)
        log_fh = open(lpath, "a", encoding="utf-8")
        pid_file = lpath.with_suffix(".dsh.pid")
    state_lock = threading.Lock()
    log_closed = threading.Event()

    def _emit_log(obj: dict[str, Any]) -> None:
        if log_fh is None or log_closed.is_set():
            return
        with state_lock:
            if log_closed.is_set():
                return
            try:
                payload = dict(obj)
                payload.setdefault("ts", now_iso())
                log_fh.write(json.dumps(payload) + "\n")
                log_fh.flush()
            except (OSError, ValueError, TypeError):
                pass

    signal_state: dict[str, Any] = {"signal": None}
    proc_box: list[subprocess.Popen[Any] | None] = [None]
    stop_event = threading.Event()

    def _on_signal(signum: int, _frame: Any) -> None:
        if signal_state["signal"] is None:
            signal_state["signal"] = int(signum)
            signal_state["at"] = time.monotonic()
        stop_event.set()
        proc = proc_box[0]
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                try:
                    proc.terminate()
                except OSError:
                    pass

    prev_handlers: dict[int, Any] = {}
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            prev_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, _on_signal)
        except (ValueError, OSError):
            pass

    combined_usage: dict[str, int] | None = None
    retries_out: list[dict[str, Any]] = []
    attempts = 0
    final_telemetry: dict[str, Any] = create_dsh_telemetry({"sessionId": session_id})
    final_result: dict[str, Any] = {
        "ok": False, "aborted": False, "timedOut": False, "exitCode": None,
        "error": "turn did not run", "telemetry": final_telemetry,
    }

    try:
        for attempt_index in range(max_retries + 1):
            attempts = attempt_index + 1
            attempt_session_id = initial_session_id or last_discovered_session_id
            args = build_dsh_args(
                profile=profile,
                patch_path=patch_path,
                session_id=attempt_session_id,
                permission_mode=permission_mode,
                add_dirs=add_dirs,
            )
            launch_cmd = build_runner_command(
                selected_backend,
                dsh_bin=dsh_bin,
                profile=profile,
                patch_path=patch_path,
                session_id=attempt_session_id,
                permission_mode=permission_mode,
                add_dirs=add_dirs,
            )
            telemetry = create_dsh_telemetry({"sessionId": attempt_session_id})
            attempt_active = threading.Event()
            attempt_active.set()
            timeout_reason: list[str] = []
            last_activity = [time.monotonic()]
            started_at = last_activity[0]
            attempt_stop = threading.Event()
            progress_event = threading.Event()
            progress_stop = threading.Event()
            progress_lock = threading.Lock()
            latest_progress: list[dict[str, Any] | None] = [None]
            progress_force = [False]
            proc: subprocess.Popen[Any] | None = None

            def _snapshot_for_progress() -> dict[str, Any]:
                with state_lock:
                    snapshot = dict(telemetry)
                    snapshot["events"] = list(telemetry.get("events", []))
                    snapshot["retries"] = list(retries_out)
                    snapshot["attempts"] = attempts
                return snapshot

            def _maybe_progress(force: bool = False) -> None:
                # Reader threads only coalesce a snapshot + wake the dedicated
                # progress worker. Slow on_progress work (dshstats/zstd scan,
                # store lock, save_swarm) must never delay reading final/tail
                # events from dsh stdout.
                if on_progress is None or not attempt_active.is_set():
                    return
                with progress_lock:
                    latest_progress[0] = _snapshot_for_progress()
                    if force:
                        progress_force[0] = True
                progress_event.set()

            def _progress_worker() -> None:
                last_sent = 0.0
                while not progress_stop.is_set():
                    progress_event.wait(0.05)
                    progress_event.clear()
                    with progress_lock:
                        snap = latest_progress[0]
                        force = progress_force[0]
                        progress_force[0] = False
                    if snap is None:
                        continue
                    now_m = time.monotonic()
                    wait_for = 0.0 if force else max(0.0, PROGRESS_THROTTLE_S - (now_m - last_sent))
                    if wait_for > 0 and progress_stop.wait(wait_for):
                        break
                    with progress_lock:
                        snap = latest_progress[0]
                        force = progress_force[0]
                        progress_force[0] = False
                    if snap is None or not attempt_active.is_set():
                        continue
                    last_sent = time.monotonic()
                    if not attempt_active.is_set():
                        break
                    try:
                        on_progress(snap)
                    except Exception:  # noqa: BLE001
                        pass

            try:
                if selected_backend == "native":
                    missing_parts = _native_command_missing(launch_cmd)
                    if missing_parts:
                        err_msg = "native runner backend unavailable: " + "; ".join(missing_parts)
                        failure = {
                            "kind": "backend", "code": "NATIVE_RUNNER_MISSING", "status": None,
                            "message": err_msg, "requestId": None, "traceId": None,
                            "retryAfterMs": None, "retryable": False, "category": "native_missing",
                            "exitCode": None, "reasonKind": None, "stderrDsh": [],
                        }
                        telemetry["failure"] = failure
                        telemetry["error"] = failure
                        telemetry["attempts"] = attempts
                        telemetry["backend"] = selected_backend
                        _emit_log({"type": "error", "error": err_msg})
                        return {
                            "ok": False, "aborted": False, "timedOut": False,
                            "exitCode": None, "error": err_msg, "failure": failure,
                            "attempts": attempts, "retries": list(retries_out),
                            "backend": selected_backend, "telemetry": telemetry,
                        }
                try:
                    proc_env = os.environ.copy()
                    if selected_backend == "native":
                        proc_env.setdefault("DSH_RUNNER_STREAM_DELTAS", "1")
                    if isinstance(extra_env, dict):
                        for k, v in extra_env.items():
                            if v is not None:
                                proc_env[str(k)] = str(v)
                    proc_env.pop("DSH_RUNNER_ATTACHMENTS", None)
                    if selected_backend == "native" and attachments:
                        proc_env["DSH_RUNNER_ATTACHMENTS"] = json.dumps(
                            [
                                {
                                    "id": str(a.get("id") or ""),
                                    "filename": str(a.get("filename") or ""),
                                    "mediaType": str(a.get("mediaType") or ""),
                                    "path": str(a.get("path") or ""),
                                }
                                for a in attachments
                                if isinstance(a, dict)
                            ],
                            separators=(",", ":"),
                        )
                    clean_paths = [str(p) for p in extra_paths if p]
                    if clean_paths:
                        existing_path = proc_env.get("PATH", "")
                        proc_env["PATH"] = os.pathsep.join(
                            [*clean_paths, *([existing_path] if existing_path else [])]
                        )
                    proc = subprocess.Popen(
                        launch_cmd,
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
                    if selected_backend == "native":
                        err_msg = (
                            f"Failed to spawn native runner ({launch_cmd[0]} {launch_cmd[1]}): {exc}"
                        )
                        failure_code = "NATIVE_SPAWN_FAILED"
                        failure_category = "native_spawn"
                    else:
                        err_msg = f"Failed to spawn {launch_cmd[0]}: {exc}"
                        failure_code = "SPAWN_FAILED"
                        failure_category = "spawn"
                    telemetry["stderr"] = err_msg
                    failure = {
                        "kind": "spawn", "code": failure_code, "status": None,
                        "message": str(exc), "requestId": None, "traceId": None,
                        "retryAfterMs": None, "retryable": False, "category": failure_category,
                        "exitCode": None, "reasonKind": None, "stderrDsh": [],
                    }
                    telemetry["failure"] = failure
                    telemetry["error"] = failure
                    telemetry["attempts"] = attempts
                    telemetry["backend"] = selected_backend
                    _emit_log({"type": "error", "error": err_msg})
                    return {
                        "ok": False, "aborted": False, "timedOut": False,
                        "exitCode": None, "error": err_msg, "failure": failure,
                        "attempts": attempts, "retries": list(retries_out),
                        "backend": selected_backend, "telemetry": telemetry,
                    }

                proc_box[0] = proc
                if pid_file is not None:
                    try:
                        pid_file.write_text(str(proc.pid), encoding="utf-8")
                    except OSError:
                        pass

                def _watchdog() -> None:
                    while not attempt_stop.wait(0.05):
                        if proc.poll() is not None:
                            return
                        now_m = time.monotonic()
                        if turn_timeout_s > 0 and (now_m - started_at) >= turn_timeout_s:
                            timeout_reason.append(f"turn timeout after {turn_timeout_s:.1f}s")
                            _kill_process_tree(proc, grace_s=kill_grace_s)
                            return
                        # JSON mode prints only committed events; a healthy long
                        # model step can be silent. Never kill for silence alone
                        # unless the caller explicitly configured a timeout above
                        # dsh's own 300s stream-idle watchdog + margin.
                        effective_idle = (
                            max(float(idle_timeout_s), MIN_JSON_IDLE_TIMEOUT_S)
                            if idle_timeout_s and idle_timeout_s > 0
                            else 0.0
                        )
                        if effective_idle > 0 and (now_m - last_activity[0]) >= effective_idle:
                            timeout_reason.append(
                                f"idle timeout after {effective_idle:.1f}s with no output"
                            )
                            _kill_process_tree(proc, grace_s=kill_grace_s)
                            return

                def _read_stdout() -> None:
                    assert proc is not None and proc.stdout is not None
                    try:
                        fd = proc.stdout.fileno()
                        for raw in _iter_fd_lines(fd, attempt_stop):
                            last_activity[0] = time.monotonic()
                            line = raw.strip()
                            if not line:
                                continue
                            try:
                                event = json.loads(line)
                            except json.JSONDecodeError:
                                if _is_steer_shutdown_artifact_text(line):
                                    continue
                                msg = f"[non-json stdout] {line[:500]}"
                                with state_lock:
                                    errs = telemetry.setdefault("protocolErrors", [])
                                    if isinstance(errs, list) and len(errs) < MAX_PROTOCOL_ERRORS:
                                        errs.append(msg)
                                    telemetry["stderr"] = (telemetry["stderr"] + "\n" + msg)[-MAX_STDERR_BYTES:]
                                if attempt_active.is_set():
                                    _emit_log({"type": "error", "error": msg})
                                continue
                            if not isinstance(event, dict):
                                msg = f"[invalid-json stdout] non-object event: {str(event)[:200]}"
                                with state_lock:
                                    errs = telemetry.setdefault("protocolErrors", [])
                                    if isinstance(errs, list) and len(errs) < MAX_PROTOCOL_ERRORS:
                                        errs.append(msg)
                                if attempt_active.is_set():
                                    _emit_log({"type": "error", "error": msg})
                                continue
                            if event.get("type") == "error" and _is_steer_shutdown_artifact_text(
                                str(event.get("message") or event.get("error") or "")
                            ):
                                continue
                            with state_lock:
                                apply_json_event(telemetry, event)
                            if attempt_active.is_set():
                                _emit_log(event)
                            _maybe_progress(force=event.get("type") in {"tool_call", "tool_result"})
                    except (OSError, ValueError):
                        pass

                def _read_stderr() -> None:
                    assert proc is not None and proc.stderr is not None
                    try:
                        fd = proc.stderr.fileno()
                        for raw_line in _iter_fd_lines(fd, attempt_stop):
                            last_activity[0] = time.monotonic()
                            raw = raw_line + "\n"
                            text = raw.strip()
                            if text and _is_steer_shutdown_artifact_text(text):
                                continue
                            with state_lock:
                                telemetry["stderr"] = (telemetry["stderr"] + raw)[-MAX_STDERR_BYTES:]
                            if text and attempt_active.is_set():
                                _emit_log({"type": "error", "error": text})
                    except (OSError, ValueError):
                        pass

                def _write_stdin() -> None:
                    assert proc is not None and proc.stdin is not None
                    try:
                        proc.stdin.write(prompt)
                        proc.stdin.close()
                    except (OSError, ValueError) as exc:
                        msg = str(exc)
                        with state_lock:
                            telemetry["stdinError"] = msg
                        if (
                            attempt_active.is_set()
                            and not isinstance(exc, BrokenPipeError)
                            and not _is_steer_shutdown_artifact_text(msg)
                        ):
                            _emit_log({"type": "error", "error": f"stdin write failed: {msg}"})

                watcher = threading.Thread(target=_watchdog, daemon=True)
                out_t = threading.Thread(target=_read_stdout, daemon=True)
                err_t = threading.Thread(target=_read_stderr, daemon=True)
                in_t = threading.Thread(target=_write_stdin, daemon=True)
                prog_t = threading.Thread(target=_progress_worker, daemon=True)
                watcher.start()
                out_t.start()
                err_t.start()
                in_t.start()
                prog_t.start()

                exit_code: int | None = None
                while exit_code is None:
                    try:
                        exit_code = proc.wait(timeout=0.05)
                        break
                    except subprocess.TimeoutExpired:
                        if proc.poll() is not None:
                            exit_code = proc.poll()
                            break
                        sig_num = signal_state["signal"]
                        if sig_num is not None:
                            sig_at = float(signal_state.get("at") or 0.0)
                            if sig_at > 0 and (time.monotonic() - sig_at) >= max(0.0, float(kill_grace_s)):
                                # Hostile/ignoring child: escalate after grace and reap.
                                _kill_process_tree(proc, grace_s=0.0)
                                exit_code = proc.poll()
                attempt_stop.set()
                out_t.join(timeout=3.0)
                err_t.join(timeout=3.0)
                watcher.join(timeout=1.0)
                in_t.join(timeout=1.0)
                _maybe_progress(force=True)
                progress_stop.set()
                progress_event.set()
                prog_t.join(timeout=0.5)
                attempt_active.clear()
                _close_pipe(proc.stdin)
                _close_pipe(proc.stdout)
                _close_pipe(proc.stderr)

                telemetry["attempts"] = attempts
                telemetry["signal"] = signal_state["signal"]
                timed_out = bool(timeout_reason)
                signal_num = signal_state["signal"]
                if telemetry.get("sessionId"):
                    last_discovered_session_id = str(telemetry["sessionId"])
                if timed_out:
                    failure = _classify_failure(
                        telemetry, exit_code, timeout_reason=timeout_reason[0]
                    )
                    err_msg = failure["message"]
                    _emit_log({"type": "error", "error": err_msg})
                    result = {
                        "ok": False, "aborted": False, "timedOut": True,
                        "exitCode": exit_code, "error": err_msg, "failure": failure,
                        "attempts": attempts, "telemetry": telemetry,
                    }
                elif signal_num is not None:
                    failure = _classify_failure(telemetry, exit_code, signal_num=signal_num)
                    err_msg = _format_failure_error(failure, exit_code)
                    telemetry["failure"] = failure
                    telemetry["error"] = failure
                    result = {
                        "ok": False, "aborted": True, "timedOut": False,
                        "exitCode": exit_code, "error": err_msg, "failure": failure,
                        "attempts": attempts, "telemetry": telemetry,
                    }
                else:
                    failure = _classify_failure(telemetry, exit_code, signal_num=None)
                    reason = telemetry.get("finalReason")
                    reason_kind = reason.get("kind") if isinstance(reason, dict) else None
                    ok = (
                        exit_code == 0
                        and bool(telemetry.get("finalSeen"))
                        and reason_kind == "completed"
                        and not telemetry.get("protocolErrors")
                        and signal_num is None
                    )
                    err_msg = None if ok else _format_failure_error(failure, exit_code)
                    if ok:
                        failure = None
                        telemetry["error"] = None
                        telemetry["failure"] = None
                    else:
                        telemetry["failure"] = failure
                        telemetry["error"] = failure
                    result = {
                        "ok": ok,
                        "aborted": bool(isinstance(reason, dict) and reason_kind == "aborted"),
                        "timedOut": False,
                        "exitCode": exit_code,
                        "error": err_msg,
                        "failure": failure,
                        "attempts": attempts,
                        "telemetry": telemetry,
                    }
            finally:
                attempt_stop.set()
                try:
                    progress_stop.set()
                    progress_event.set()
                    prog_t.join(timeout=0.3)
                except (NameError, UnboundLocalError):
                    pass
                try:
                    attempt_active.clear()
                except NameError:
                    pass
                if proc is not None and proc.poll() is None:
                    _kill_process_tree(proc, grace_s=kill_grace_s)
                    try:
                        proc.wait(timeout=2.0)
                    except Exception:  # noqa: BLE001
                        pass
                if proc is not None:
                    _close_pipe(proc.stdin)
                    _close_pipe(proc.stdout)
                    _close_pipe(proc.stderr)
                if pid_file is not None:
                    try:
                        pid_file.unlink()
                    except OSError:
                        pass
                proc_box[0] = None

            # Aggregate telemetry across attempts (keep last attempt's stream
            # content, accumulate usage, carry retry history).
            attempt_usage = telemetry.get("usage")
            if isinstance(attempt_usage, dict):
                combined_usage = add_usage_totals(combined_usage, attempt_usage)
            if telemetry.get("sessionId"):
                last_discovered_session_id = str(telemetry["sessionId"])
            final_telemetry = telemetry
            final_result = result

            if result.get("ok"):
                break
            failure = result.get("failure") or {}
            if (
                attempt_index >= max_retries
                or signal_state["signal"] is not None
                or not failure.get("retryable")
            ):
                break
            delay_s = _compute_retry_delay(
                attempt_index,
                failure,
                base_delay_s=retry_base_delay_s,
                max_delay_s=retry_max_delay_s,
                jitter_ratio=retry_jitter_ratio,
            )
            retry_event = {
                "type": "retry",
                "attempt": attempt_index + 1,
                "maxAttempts": max_retries + 1,
                "delayMs": int(round(delay_s * 1000)),
                "category": failure.get("category"),
                "code": failure.get("code"),
                "status": failure.get("status"),
                "message": str(failure.get("message") or "")[:500],
                "retryAfterMs": failure.get("retryAfterMs"),
                "exitCode": result.get("exitCode"),
            }
            retries_out.append(retry_event)
            _emit_log(retry_event)
            print(
                f"[runner] {now_iso()} retry attempt={attempt_index + 1}/"
                f"{max_retries + 1} delayMs={retry_event['delayMs']} "
                f"category={failure.get('category')} code={failure.get('code')} "
                f"error={str(result.get('error') or '')[:300]}",
                flush=True,
            )
            if stop_event.wait(delay_s):
                break

        final_telemetry["retries"] = list(retries_out)
        final_telemetry["attempts"] = attempts
        if not initial_session_id and last_discovered_session_id and not final_telemetry.get("sessionId"):
            final_telemetry["sessionId"] = last_discovered_session_id
        if combined_usage is not None:
            final_telemetry["usage"] = combined_usage
        final_result["telemetry"] = final_telemetry
        final_result["attempts"] = attempts
        final_result["retries"] = list(retries_out)
        final_result["backend"] = selected_backend
        final_telemetry["backend"] = selected_backend
        if final_result.get("failure") is not None:
            final_result["failure"]["attempts"] = attempts
        return final_result
    finally:
        for sig, prev in prev_handlers.items():
            try:
                signal.signal(sig, prev)
            except (ValueError, OSError):
                pass
        if proc_box[0] is not None and proc_box[0].poll() is None:
            _kill_process_tree(proc_box[0], grace_s=kill_grace_s)
        if pid_file is not None:
            try:
                pid_file.unlink()
            except OSError:
                pass
        log_closed.set()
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


def _reset_worker_after_runner_crash(store: SwarmStore, swarm_id: str, worker_name: str, error: str) -> None:
    """Best-effort reset of worker state when the runner exits unexpectedly."""
    try:
        with store.locked():
            swarm = store.load_swarm(swarm_id, normalize=False)
            if not swarm:
                return
            worker = swarm.get("workers", {}).get(worker_name)
            if not worker:
                return
            if worker.get("runnerPid") in (None, os.getpid()):
                if worker.get("state") != "killed":
                    worker["state"] = "stopped"
                worker["runnerPid"] = None
                worker["currentRunStartedAt"] = None
                worker["lastError"] = error
                store.save_swarm(swarm)
    except Exception:  # noqa: BLE001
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
            # Keep the payload until this turn finishes (or a crash keeps it for
            # retry/recovery); only remove it on a clean completion/early exit.
            if not payload:
                print(f"[runner] {now_iso()} no payload for run={current_run_id}", flush=True)
                _reset_worker_after_runner_crash(
                    store, args.swarm, args.worker, f"missing run payload {current_run_id}"
                )
                return 1

            prompt = str(payload.get("prompt") or "")
            incoming_hop = int(payload.get("incomingHop") or 0)
            dsh_bin = payload.get("dshBin")
            turn_timeout_s = float(payload.get("turnTimeoutS") or DEFAULT_TURN_TIMEOUT_S)
            idle_timeout_s = float(payload.get("idleTimeoutS") or DEFAULT_IDLE_TIMEOUT_S)
            max_retries = payload.get("maxRetries")
            if max_retries is not None:
                try:
                    max_retries = int(max_retries)
                except (TypeError, ValueError):
                    max_retries = None
            retry_base_delay_s = float(payload.get("retryBaseDelayS") or DEFAULT_RETRY_BASE_DELAY_S)
            retry_max_delay_s = float(payload.get("retryMaxDelayS") or DEFAULT_RETRY_MAX_DELAY_S)
            kill_grace_s = float(payload.get("killGraceS") or DEFAULT_KILL_GRACE_S)
            post_channel = payload.get("postChannel")
            extra_env = payload.get("extraEnv") if isinstance(payload.get("extraEnv"), dict) else None
            extra_paths = payload.get("extraPaths") if isinstance(payload.get("extraPaths"), list) else ()
            payload_attachments = (
                [a for a in payload.get("attachments", []) if isinstance(a, dict)]
                if isinstance(payload.get("attachments"), list)
                else None
            )
            _append_prompt_log(store, args.swarm, args.worker, current_run_id, payload)
            try:
                start_backend = resolve_runner_backend(args.worker, board_home=store.home_dir)
            except ValueError as exc:
                start_backend = f"invalid({exc})"
            print(
                f"[runner] {now_iso()} start worker={args.worker} run={current_run_id} "
                f"backend={start_backend} hop={incoming_hop} prompt_chars={len(prompt)}",
                flush=True,
            )

            with store.locked():
                swarm = store.load_swarm(args.swarm, normalize=False)
                if not swarm:
                    print(f"[runner] {now_iso()} swarm {args.swarm} missing", flush=True)
                    store.remove_run_payload(current_run_id)
                    return 1
                worker = swarm.get("workers", {}).get(args.worker)
                if not worker or worker.get("state") == "killed":
                    print(f"[runner] {now_iso()} worker {args.worker} killed/missing", flush=True)
                    store.remove_run_payload(current_run_id)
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

            def _on_progress(snapshot: dict[str, Any], _run_id: str = current_run_id) -> None:
                _attach_dsh_stats(snapshot)
                # Progress callbacks run on a daemon worker thread and can
                # finish after this turn (or a fast selfNext turn) has already
                # settled. Only record while this exact runner/run still owns
                # the worker in the working state.
                try:
                    with store.locked():
                        current_swarm = store.load_swarm(args.swarm, normalize=False)
                        current_worker = (current_swarm or {}).get("workers", {}).get(args.worker)
                        if (
                            not current_worker
                            or current_worker.get("state") != "working"
                            or current_worker.get("runnerPid") != os.getpid()
                        ):
                            return
                        active_run = current_worker.get("currentRunId")
                        if active_run is not None and active_run != _run_id:
                            return
                except Exception:  # noqa: BLE001
                    return
                progress_payload = dict(snapshot)
                progress_payload["runId"] = _run_id
                mgr.record_worker_progress(
                    swarm_id=args.swarm,
                    worker_name=args.worker,
                    telemetry=progress_payload,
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
                max_retries=max_retries,
                retry_base_delay_s=retry_base_delay_s,
                retry_max_delay_s=retry_max_delay_s,
                kill_grace_s=kill_grace_s,
                worker=args.worker,
                board_home=store.home_dir,
                attachments=payload_attachments,
            )

            _attach_dsh_stats(result.get("telemetry"))
            outcome = mgr.finish_worker_turn(
                swarm_id=args.swarm,
                worker_name=args.worker,
                result=result,
                incoming_hop=incoming_hop,
                post_channel=post_channel,
            )
            tel = result.get("telemetry") or {}
            print(
                f"[runner] {now_iso()} end worker={args.worker} run={current_run_id} "
                f"backend={result.get('backend', 'dsh')} ok={outcome.get('ok')} exit={result.get('exitCode')} "
                f"timedOut={result.get('timedOut')} aborted={result.get('aborted')} "
                f"attempts={result.get('attempts', 1)} retries={len(result.get('retries') or [])} "
                f"reason={((tel.get('finalReason') or {}).get('kind') if isinstance(tel.get('finalReason'), dict) else tel.get('finalReason'))} "
                f"error={str(result.get('error') or '')[:500]} "
                f"selfNext={bool(outcome.get('selfNextRunId'))}",
                flush=True,
            )
            store.remove_run_payload(current_run_id)
            current_run_id = outcome.get("selfNextRunId")
        return 0
    except Exception as exc:  # noqa: BLE001 - last-resort crash capture
        traceback.print_exc()
        error_text = f"{type(exc).__name__}: {exc}"
        _reset_worker_after_runner_crash(store, args.swarm, args.worker, error_text)
        try:
            record_failure(
                store,
                args.swarm,
                worker=args.worker,
                kind="runner_crash",
                error=error_text,
                extra={"traceback": traceback.format_exc()[-4000:]},
            )
        except Exception:  # noqa: BLE001
            pass
        return 1


if __name__ == "__main__":
    raise SystemExit(_run_detached_main())
