"""Wave 16 Team R: hardened dsh runner outcome/protocol/timeout/signal/retry tests."""
from __future__ import annotations

import json
import os
import signal
import stat
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[1]
TOOLS = PACK / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from swarm.runner import (
    DEFAULT_KILL_GRACE_S,
    DEFAULT_NATIVE_CLI,
    DEFAULT_NATIVE_NODE,
    DEFAULT_RUNNER_BACKEND,
    _classify_failure,
    _kill_process_tree,
    _reset_worker_after_runner_crash,
    apply_json_event,
    build_dsh_args,
    build_runner_command,
    create_dsh_telemetry,
    resolve_runner_backend,
    run_dsh_turn,
    runner_backend_config_path,
)
from swarm.manager import SwarmManager
from swarm.store import SwarmStore


def _fake_dsh(tmp_path: Path, name: str, body: str) -> Path:
    path = tmp_path / name
    path.write_text("#!/usr/bin/env python3\n" + textwrap.dedent(body), encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def _run(tmp_path: Path, fake: Path, **kwargs):
    kw = dict(
        dsh_bin=str(fake), cwd=tmp_path, prompt="hi",
        log_path=tmp_path / "events.jsonl",
        turn_timeout_s=5.0, max_retries=0,
    )
    kw.update(kwargs)
    return run_dsh_turn(**kw)


def test_strict_outcome_requires_final_completed(tmp_path: Path) -> None:
    exit0_no_final = _fake_dsh(tmp_path, "no_final.py", """
        import json, sys
        sys.stdin.read()
        print(json.dumps({"type": "session", "sessionId": "ses-x"}), flush=True)
    """)
    res = _run(tmp_path, exit0_no_final)
    assert res["ok"] is False
    assert res["failure"]["category"] == "no_final"
    assert "without a final event" in (res["error"] or "")

    completed = _fake_dsh(tmp_path, "completed.py", """
        import json, sys
        sys.stdin.read()
        print(json.dumps({"type": "session", "sessionId": "ses-ok"}), flush=True)
        print(json.dumps({"type": "final", "sessionId": "ses-ok",
                          "reason": {"kind": "completed"}, "text": "done"}), flush=True)
    """)
    res = _run(tmp_path, completed)
    assert res["ok"] is True and res["failure"] is None and res["error"] is None
    assert res["telemetry"]["finalSeen"] is True
    assert res["telemetry"]["finalText"] == "done"

    # exit 1 + completed final still fails
    bad_exit = _fake_dsh(tmp_path, "bad_exit.py", """
        import json, sys
        sys.stdin.read()
        print(json.dumps({"type": "final", "sessionId": "s", "reason": {"kind": "completed"}, "text": "x"}), flush=True)
        sys.exit(1)
    """)
    res = _run(tmp_path, bad_exit)
    assert res["ok"] is False and res["exitCode"] == 1


def test_final_error_reason_is_structured_and_max_tokens_not_opaque(tmp_path: Path) -> None:
    err_fake = _fake_dsh(tmp_path, "final_err.py", """
        import json, sys
        sys.stdin.read()
        print(json.dumps({"type": "final", "sessionId": "ses-e",
            "reason": {"kind": "error", "error": {"message": "404 page not found",
            "code": "PI_AI_ERROR", "status": 404, "requestId": "req-123"}},
            "text": ""}), flush=True)
        sys.exit(1)
    """)
    res = _run(tmp_path, err_fake)
    assert res["ok"] is False
    fail = res["failure"]
    assert fail["code"] == "PI_AI_ERROR" and fail["status"] == 404
    assert fail["requestId"] == "req-123"
    assert fail["category"] == "gateway_404" and fail["retryable"] is True
    assert "PI_AI_ERROR" in (res["error"] or "") and "404" in (res["error"] or "")
    assert res["telemetry"]["error"]["requestId"] == "req-123"

    mt_fake = _fake_dsh(tmp_path, "max_tokens.py", """
        import json, sys
        sys.stdin.read()
        print(json.dumps({"type": "final", "sessionId": "s",
                          "reason": {"kind": "max-tokens"}, "text": "partial"}), flush=True)
        sys.exit(1)
    """)
    res = _run(tmp_path, mt_fake)
    assert res["ok"] is False
    assert "max-tokens" in (res["error"] or "")
    assert "exit code 1" not in (res["error"] or "").lower().replace("exited with code 1", "")


def test_error_event_and_non_json_stdout_parsed(tmp_path: Path) -> None:
    err_event = _fake_dsh(tmp_path, "err_event.py", """
        import json, sys
        sys.stdin.read()
        print(json.dumps({"type": "error", "message": "PI_AI_ERROR: upstream response stream was interrupted"}), flush=True)
        print("dsh: PI_AI_ERROR: upstream response stream was interrupted", file=sys.stderr, flush=True)
        sys.exit(1)
    """)
    res = _run(tmp_path, err_event)
    assert res["ok"] is False
    assert res["failure"]["retryable"] is True
    assert res["failure"]["category"] == "transport"
    assert res["telemetry"]["error"]["kind"] == "error_event"

    noisy = _fake_dsh(tmp_path, "noisy.py", """
        import json, sys
        sys.stdin.read()
        print("stray debug line", flush=True)
        print(json.dumps({"type": "final", "sessionId": "s", "reason": {"kind": "completed"}, "text": "done"}), flush=True)
    """)
    res = _run(tmp_path, noisy)
    assert res["ok"] is False
    assert res["failure"]["category"] == "protocol"
    assert res["telemetry"]["protocolErrors"]

    malformed = _fake_dsh(tmp_path, "malformed.py", """
        import json, sys
        sys.stdin.read()
        print('{"type": "final", broken', flush=True)
        print(json.dumps({"type": "final", "sessionId": "s", "reason": {"kind": "completed", "truncated": True}, "text": "ok"}), flush=True)
    """)
    res = _run(tmp_path, malformed)
    assert res["ok"] is False and res["failure"]["category"] == "protocol"


def test_retry_classification_matrix() -> None:
    def cls(error=None, stderr="", exit_code=1, final_reason=None):
        tel = create_dsh_telemetry({})
        if error is not None:
            apply_json_event(tel, {"type": "error", "message": error})
        if final_reason is not None:
            apply_json_event(tel, {"type": "final", "sessionId": "s", "reason": final_reason, "text": ""})
        if stderr:
            tel["stderr"] = stderr
            tel["finalSeen"] = bool(final_reason)
        return _classify_failure(tel, exit_code) if not (final_reason or error or stderr) else _classify_failure(tel, exit_code)

    retryable_cases = [
        ("PI_AI_ERROR: 404 page not found", True, "gateway_404"),
        ("dsh: RATE_LIMIT: 429: rate limit", True, "rate_limit"),
        ("SERVER: 503 service unavailable", True, "server_5xx"),
        ("PI_AI_ERROR: upstream response stream was interrupted", True, "transport"),
        ("TIMEOUT: request timed out", True, "timeout"),
        ("EMPTY_RESPONSE: empty response", True, "empty_or_invalid_args"),
        ("INVALID_TOOL_ARGUMENTS: bad json", True, "empty_or_invalid_args"),
    ]
    for msg, exp_retry, exp_cat in retryable_cases:
        fail = cls(error=msg)
        assert fail["retryable"] is exp_retry, (msg, fail)
        assert fail["category"] == exp_cat, (msg, fail)

    non_retryable = [
        ("AUTH: 401 unauthorized", "auth"),
        ("INVALID_REQUEST: 400 bad request", "invalid_request"),
        ("INVALID_REQUEST: 413 too large", "invalid_request"),
        ("CONTEXT_WINDOW_EXCEEDED: context window exceeded", "context_overflow"),
        ("QUOTA: quota exceeded", "quota"),
        ("Failed to spawn dsh: [Errno 2] No such file or directory", "unknown"),
    ]
    for msg, exp_cat in non_retryable:
        fail = cls(error=msg, exit_code=1)
        assert fail["retryable"] is False, (msg, fail)
        assert fail["category"] == exp_cat, (msg, fail)

    # status carried by final.reason.error
    tel = create_dsh_telemetry({})
    apply_json_event(tel, {"type": "final", "sessionId": "s", "text": "",
                           "reason": {"kind": "error", "error": {"message": "rate limited", "code": "RATE_LIMIT", "status": 429, "providerRetryAfterMs": 1234}}})
    fail = _classify_failure(tel, 1)
    assert fail["retryable"] is True and fail["retryAfterMs"] == 1234 and fail["status"] == 429

    # abort/max-tokens not retryable
    for kind in ("aborted", "blocked", "max-tokens"):
        tel = create_dsh_telemetry({})
        apply_json_event(tel, {"type": "final", "sessionId": "s", "reason": {"kind": kind}, "text": ""})
        fail = _classify_failure(tel, 1)
        assert fail["retryable"] is False and fail["category"] == kind


def test_transient_retry_then_success_preserves_session_and_logs_retry(tmp_path: Path, monkeypatch) -> None:
    marker = tmp_path / "calls.log"
    fake = _fake_dsh(tmp_path, "flakey.py", f"""
        import json, sys
        argv = sys.argv[1:]
        prompt = sys.stdin.read()
        with open({str(marker)!r}, "a") as fh:
            fh.write(json.dumps(argv) + "\\n")
        count = sum(1 for _ in open({str(marker)!r}))
        if count == 1:
            print(json.dumps({{"type": "final", "sessionId": "ses-retry",
                "reason": {{"kind": "error", "error": {{"message": "404 page not found", "code": "PI_AI_ERROR", "status": 404}}}},
                "text": ""}}), flush=True)
            sys.exit(1)
        print(json.dumps({{"type": "final", "sessionId": "ses-retry",
            "reason": {{"kind": "completed"}}, "text": "recovered"}}), flush=True)
    """)
    res = _run(tmp_path, fake, session_id="ses-retry", max_retries=2,
               retry_base_delay_s=0.01, retry_max_delay_s=0.05)
    assert res["ok"] is True and res["attempts"] == 2 and len(res["retries"]) == 1
    assert res["retries"][0]["category"] == "gateway_404"
    calls = [json.loads(line) for line in marker.read_text().splitlines()]
    assert len(calls) == 2
    assert all("--session-id" in argv for argv in calls)
    assert all(argv[argv.index("--session-id") + 1] == "ses-retry" for argv in calls)
    log_text = (tmp_path / "events.jsonl").read_text()
    assert '"type": "retry"' in log_text and "gateway_404" in log_text
    assert res["telemetry"]["attempts"] == 2 and len(res["telemetry"]["retries"]) == 1


def test_retry_honors_retry_after_and_stops_on_non_retryable(tmp_path: Path) -> None:
    # RATE_LIMIT with retryAfterMs=30 succeeds on second attempt
    fake = _fake_dsh(tmp_path, "rate.py", """
        import json, sys
        sys.stdin.read()
        try:
            open(sys.argv[0] + ".n", "x").write("1")
            first = True
        except FileExistsError:
            first = False
        if first:
            print(json.dumps({"type": "final", "sessionId": "s",
                "reason": {"kind": "error", "error": {"message": "rate limit", "code": "RATE_LIMIT",
                "status": 429, "providerRetryAfterMs": 30}}, "text": ""}), flush=True)
            sys.exit(1)
        print(json.dumps({"type": "final", "sessionId": "s", "reason": {"kind": "completed"}, "text": "ok"}), flush=True)
    """)
    res = _run(tmp_path, fake, max_retries=2, retry_base_delay_s=5.0)
    assert res["ok"] is True and res["attempts"] == 2
    assert res["retries"][0]["delayMs"] == 30

    # AUTH never retried even with high max_retries
    auth = _fake_dsh(tmp_path, "auth.py", """
        import json, sys
        sys.stdin.read()
        print(json.dumps({"type": "final", "sessionId": "s",
            "reason": {"kind": "error", "error": {"message": "401 unauthorized", "code": "AUTH", "status": 401}},
            "text": ""}), flush=True)
        sys.exit(1)
    """)
    res = _run(tmp_path, auth, max_retries=3, retry_base_delay_s=0.01)
    assert res["ok"] is False and res["attempts"] == 1 and not res["retries"]
    assert res["failure"]["category"] == "auth"


def test_large_prompt_async_stdin_not_blocked(tmp_path: Path) -> None:
    fake = _fake_dsh(tmp_path, "echo_len.py", """
        import json, sys
        prompt = sys.stdin.read()
        print(json.dumps({"type": "final", "sessionId": "s", "reason": {"kind": "completed"},
                          "text": str(len(prompt))}), flush=True)
    """)
    prompt = "x" * 200_000
    res = _run(tmp_path, fake, prompt=prompt, turn_timeout_s=10.0)
    assert res["ok"] is True
    assert res["telemetry"]["finalText"] == str(len(prompt))


def test_json_silent_stream_not_killed_by_idle_timeout(tmp_path: Path) -> None:
    fake = _fake_dsh(tmp_path, "silent.py", """
        import json, sys, time
        sys.stdin.read()
        time.sleep(0.4)
        print(json.dumps({"type": "final", "sessionId": "s", "reason": {"kind": "completed"}, "text": "slow ok"}), flush=True)
    """)
    res = _run(tmp_path, fake, idle_timeout_s=0.05, turn_timeout_s=5.0)
    assert res["ok"] is True and res["timedOut"] is False
    assert res["telemetry"]["finalText"] == "slow ok"


def test_signal_forwarding_and_kill_grace(tmp_path: Path) -> None:
    assert DEFAULT_KILL_GRACE_S >= 6.0
    # Child ignores SIGTERM; _kill_process_tree must wait grace then SIGKILL/reap.
    fake = _fake_dsh(tmp_path, "ignore_term.py", """
        import signal, time
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        print("ready", flush=True)
        time.sleep(30)
    """)
    proc = subprocess.Popen([str(fake)], stdout=subprocess.PIPE, text=True, start_new_session=True)
    assert proc.stdout is not None and proc.stdout.readline().strip() == "ready"
    t0 = time.monotonic()
    _kill_process_tree(proc, grace_s=0.2)
    elapsed = time.monotonic() - t0
    assert proc.poll() is not None
    assert 0.15 <= elapsed < 3.0

    # SIGTERM to a runner subprocess forwards to dsh, returns aborted not success.
    child_dsh = _fake_dsh(tmp_path, "slow_child.py", """
        import time
        time.sleep(30)
    """)
    script = textwrap.dedent(f"""
        import json, sys
        sys.path.insert(0, {str(Path(__file__).resolve().parents[1] / 'tools')!r})
        from swarm.runner import run_dsh_turn
        print("READY", flush=True)
        res = run_dsh_turn(dsh_bin={str(child_dsh)!r}, cwd={str(tmp_path)!r}, prompt="hi",
                           max_retries=0, turn_timeout_s=30.0, kill_grace_s=0.5)
        print(json.dumps({{"ok": res["ok"], "aborted": res["aborted"], "error": res["error"],
                           "category": (res.get("failure") or {{}}).get("category")}}))
    """)
    runner = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert runner.stdout is not None
    assert runner.stdout.readline().strip() == "READY"
    time.sleep(0.4)
    runner.send_signal(signal.SIGTERM)
    out_rest, err = runner.communicate(timeout=10)
    assert runner.returncode == 0, err
    data = json.loads(out_rest.strip().splitlines()[-1])
    assert data["ok"] is False and data["aborted"] is True and data["category"] == "signal"


def test_crash_state_reset_and_payload_retention(tmp_path: Path) -> None:
    store = SwarmStore(tmp_path / "swarm")
    store.write_run_payload("run-1", {"prompt": "hello"})
    swarm = {
        "id": "s1", "title": "T", "board": {"channels": {"main": {}}, "posts": [], "headSeq": 0},
        "workers": {"w1": {"name": "w1", "state": "working", "runnerPid": os.getpid(),
                           "currentRunStartedAt": "2026-01-01T00:00:00Z"}},
        "resources": {}, "timers": [],
    }
    store.save_swarm(swarm)
    _reset_worker_after_runner_crash(store, "s1", "w1", "boom")
    loaded = store.load_swarm("s1", normalize=False)
    worker = loaded["workers"]["w1"]
    assert worker["state"] == "stopped" and worker["runnerPid"] is None
    assert worker["currentRunStartedAt"] is None and worker["lastError"] == "boom"
    # runner keeps payload during execution; direct helper leaves it untouched
    assert store.read_run_payload("run-1") == {"prompt": "hello"}


def test_sigterm_ignoring_child_escalates_and_reaps(tmp_path: Path) -> None:
    child = _fake_dsh(tmp_path, "hostile_child.py", """
        import signal, time
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        time.sleep(30)
    """)
    script = textwrap.dedent(f"""
        import json, sys
        sys.path.insert(0, {str(Path(__file__).resolve().parents[1] / 'tools')!r})
        from swarm.runner import run_dsh_turn
        print("READY", flush=True)
        res = run_dsh_turn(dsh_bin={str(child)!r}, cwd={str(tmp_path)!r}, prompt="hi",
                           max_retries=0, turn_timeout_s=0.0, idle_timeout_s=0.0, kill_grace_s=0.5)
        print(json.dumps({{"ok": res["ok"], "aborted": res["aborted"], "error": res["error"],
                           "category": (res.get("failure") or {{}}).get("category")}}))
    """)
    runner = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert runner.stdout is not None
    assert runner.stdout.readline().strip() == "READY"
    time.sleep(0.35)
    t0 = time.monotonic()
    runner.send_signal(signal.SIGTERM)
    out_rest, err = runner.communicate(timeout=5)
    elapsed = time.monotonic() - t0
    assert runner.returncode == 0, err
    assert elapsed < 4.0, elapsed
    data = json.loads(out_rest.strip().splitlines()[-1])
    assert data["ok"] is False and data["aborted"] is True
    assert data["category"] == "signal" and "signal" in (data["error"] or "").lower()


def test_retry_preserves_newly_discovered_session_id(tmp_path: Path) -> None:
    marker = tmp_path / "argv_calls.log"
    fake = _fake_dsh(tmp_path, "discover_session.py", f"""
        import json, sys
        argv = sys.argv[1:]
        sys.stdin.read()
        with open({str(marker)!r}, "a") as fh:
            fh.write(json.dumps(argv) + "\\n")
        count = sum(1 for _ in open({str(marker)!r}))
        print(json.dumps({{"type": "session", "sessionId": "ses-new-42"}}), flush=True)
        if count == 1:
            print(json.dumps({{"type": "final", "sessionId": "ses-new-42",
                "reason": {{"kind": "error", "error": {{"message": "stream interrupted", "code": "TRANSPORT"}}}},
                "text": ""}}), flush=True)
            sys.exit(1)
        print(json.dumps({{"type": "final", "sessionId": "ses-new-42",
                           "reason": {{"kind": "completed"}}, "text": "ok"}}), flush=True)
    """)
    res = _run(tmp_path, fake, session_id=None, max_retries=1,
               retry_base_delay_s=0.01, retry_max_delay_s=0.05)
    assert res["ok"] is True and res["attempts"] == 2
    calls = [json.loads(line) for line in marker.read_text().splitlines()]
    assert len(calls) == 2
    # first attempt generated a fresh id (no --session-id); retry resumes it
    assert "--session-id" not in calls[0]
    assert "--session-id" in calls[1]
    assert calls[1][calls[1].index("--session-id") + 1] == "ses-new-42"
    assert res["telemetry"]["sessionId"] == "ses-new-42"


def test_graceful_sigterm_with_completed_final_is_signal_not_unknown(tmp_path: Path) -> None:
    child = _fake_dsh(tmp_path, "graceful_child.py", """
        import json, signal, sys, time
        def _stop(signum, frame):
            print(json.dumps({"type": "session", "sessionId": "ses-sig"}), flush=True)
            print(json.dumps({"type": "final", "sessionId": "ses-sig",
                              "reason": {"kind": "completed"}, "text": "flushed"}), flush=True)
            sys.exit(0)
        signal.signal(signal.SIGTERM, _stop)
        print("READY", flush=True)
        time.sleep(30)
    """)
    script = textwrap.dedent(f"""
        import json, sys
        sys.path.insert(0, {str(Path(__file__).resolve().parents[1] / 'tools')!r})
        from swarm.runner import run_dsh_turn
        print("RUN", flush=True)
        res = run_dsh_turn(dsh_bin={str(child)!r}, cwd={str(tmp_path)!r}, prompt="hi",
                           max_retries=0, turn_timeout_s=30.0, kill_grace_s=1.0)
        print(json.dumps({{"ok": res["ok"], "aborted": res["aborted"], "error": res["error"],
                           "category": (res.get("failure") or {{}}).get("category")}}))
    """)
    runner = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert runner.stdout is not None
    assert runner.stdout.readline().strip() == "RUN"
    time.sleep(0.4)
    runner.send_signal(signal.SIGTERM)
    out_rest, err = runner.communicate(timeout=8)
    assert runner.returncode == 0, err
    data = json.loads(out_rest.strip().splitlines()[-1])
    assert data["ok"] is False and data["aborted"] is True
    assert data["category"] == "signal"
    assert "unknown failure" not in (data["error"] or "")


def _proc_alive(pid: int) -> bool:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        state = raw[raw.rfind(")") + 2 :].split()[0]
        return state != "Z"
    except OSError:
        return False


def test_pipes_closed_after_reader_join_timeout_no_fd_or_thread_leak(tmp_path: Path) -> None:
    """Detached grandchildren holding stdout/stderr must not leak pipes/threads."""
    child_pid_file = tmp_path / "grandchild.pids"
    fake = _fake_dsh(tmp_path, "pipe_holder.py", f"""
        import json, subprocess, sys, time
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(12)"],
            stdout=sys.stdout, stderr=sys.stderr, start_new_session=True,
        )
        with open({str(child_pid_file)!r}, "a") as fh:
            fh.write(str(child.pid) + "\\n")
        print(json.dumps({{"type": "final", "sessionId": "s",
                           "reason": {{"kind": "completed"}}, "text": "ok"}}), flush=True)
        sys.exit(0)
    """)
    pids: list[int] = []
    fds_before = len(os.listdir("/proc/self/fd"))
    threads_before = threading.active_count()
    try:
        res = _run(tmp_path, fake, turn_timeout_s=5.0)
        assert res["ok"] is True and res["telemetry"]["finalText"] == "ok"
        # Reader threads unblock after pipes are closed; bounded wait.
        deadline = time.monotonic() + 2.0
        while threading.active_count() > threads_before + 1 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert threading.active_count() <= threads_before + 1
        fds_after = len(os.listdir("/proc/self/fd"))
        assert fds_after - fds_before <= 1, f"fd leak: {fds_before} -> {fds_after}"
        assert not (tmp_path / "events.jsonl.dsh.pid").exists()
        pids = [int(x) for x in child_pid_file.read_text().splitlines() if x.strip()]
    finally:
        for pid in pids:
            if _proc_alive(pid):
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass


def test_manager_kill_terminates_dsh_runner_cleans_pidfile_payload_state(tmp_path: Path) -> None:
    store = SwarmStore(tmp_path / "swarm")
    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=lambda sid, w, p, pay: os.getpid())
    mgr.reset(title="Kill Test", cwd=str(tmp_path))
    mgr.add(name="w1", brief="kill test")
    sid = mgr.active_swarm_id
    runner = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
    dsh = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
    try:
        pidfile = store.logs_dir / sid / "w1.dsh.pid"
        pidfile.parent.mkdir(parents=True, exist_ok=True)
        pidfile.write_text(str(dsh.pid), encoding="utf-8")
        run_id = "run-kill-payload"
        store.write_run_payload(run_id, {"prompt": "x"})
        with store.locked():
            swarm = store.load_swarm(sid, normalize=False)
            worker = swarm["workers"]["w1"]
            worker.update({
                "state": "working",
                "runnerPid": runner.pid,
                "currentRunStartedAt": "2026-01-01T00:00:00Z",
                "pendingWake": {"hop": 1, "reason": "#1", "since": "t"},
            })
            swarm.setdefault("launchQueue", []).append({"worker": "w1", "runId": run_id})
            store.save_swarm(swarm)
        res = mgr.kill("w1")
        assert [k["name"] for k in res["killed"]] == ["w1"]
        deadline = time.monotonic() + 3.0
        while (_proc_alive(runner.pid) or _proc_alive(dsh.pid)) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _proc_alive(runner.pid), "runner survived kill"
        assert not _proc_alive(dsh.pid), "dsh survived kill"
        assert not pidfile.exists()
        loaded = store.load_swarm(sid, normalize=False)
        worker = loaded["workers"]["w1"]
        assert worker["state"] == "killed"
        assert worker["runnerPid"] is None and worker["currentRunStartedAt"] is None
        assert worker["pendingWake"] is None and loaded.get("launchQueue") == []
        assert store.read_run_payload(run_id) is None
    finally:
        for proc in (runner, dsh):
            if _proc_alive(proc.pid):
                try:
                    os.kill(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
            try:
                proc.wait(timeout=1)
            except Exception:
                pass


def test_manager_rejects_stale_recycled_pidfile(tmp_path: Path) -> None:
    store = SwarmStore(tmp_path / "swarm")
    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=lambda sid, w, p, pay: os.getpid())
    mgr.reset(title="Stale Pid Test", cwd=str(tmp_path))
    mgr.add(name="w1", brief="stale pid test")
    sid = mgr.active_swarm_id
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
    try:
        pidfile = store.logs_dir / sid / "w1.dsh.pid"
        pidfile.parent.mkdir(parents=True, exist_ok=True)
        pidfile.write_text(str(other.pid), encoding="utf-8")
        old = time.time() - 120
        os.utime(pidfile, (old, old))
        with store.locked():
            swarm = store.load_swarm(sid, normalize=False)
            worker = swarm["workers"]["w1"]
            worker.update({"state": "working", "runnerPid": None})
            store.save_swarm(swarm)
        assert mgr._dsh_pid_for(sid, worker) is None
        assert not pidfile.exists(), "stale pidfile should be removed"
        assert _proc_alive(other.pid), "unrelated process must not be killed"
    finally:
        if _proc_alive(other.pid):
            try:
                os.kill(other.pid, signal.SIGKILL)
            except OSError:
                pass
        try:
            other.wait(timeout=1)
        except Exception:
            pass


def test_manager_steer_waits_dsh_grace_for_session_flush(tmp_path: Path) -> None:
    marker = tmp_path / "flushed.marker"
    ready = tmp_path / "ready.marker"
    dsh_script = tmp_path / "graceful_dsh.py"
    dsh_script.write_text(
        "#!/usr/bin/env python3\n"
        "import os, signal, sys, time\n"
        "def _stop(signum, frame):\n"
        "    time.sleep(2.2)\n"
        f"    open({str(marker)!r}, 'w').write('flushed')\n"
        "    os._exit(0)\n"
        "signal.signal(signal.SIGTERM, _stop)\n"
        f"open({str(ready)!r}, 'w').write('1')\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    dsh_script.chmod(dsh_script.stat().st_mode | stat.S_IEXEC)
    store = SwarmStore(tmp_path / "swarm")
    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=lambda sid, w, p, pay: os.getpid())
    mgr.reset(title="Steer Grace Test", cwd=str(tmp_path))
    mgr.add(name="w1", brief="steer grace test")
    sid = mgr.active_swarm_id
    dsh = subprocess.Popen([str(dsh_script)], start_new_session=True)
    try:
        deadline = time.monotonic() + 3.0
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert ready.exists(), "fake dsh did not become ready"
        pidfile = store.logs_dir / sid / "w1.dsh.pid"
        pidfile.parent.mkdir(parents=True, exist_ok=True)
        pidfile.write_text(str(dsh.pid), encoding="utf-8")
        with store.locked():
            swarm = store.load_swarm(sid, normalize=False)
            worker = swarm["workers"]["w1"]
            worker.update({"state": "working", "runnerPid": os.getpid(), "currentRunStartedAt": "2026-01-01T00:00:00Z"})
            store.save_swarm(swarm)
        t0 = time.monotonic()
        res = mgr.steer("w1", message="@w1 [steer] flush please", wait_s=0.05)
        elapsed = time.monotonic() - t0
        assert res["interrupted"] is True
        assert marker.exists() and marker.read_text() == "flushed", "dsh was SIGKILLed before graceful flush"
        assert elapsed >= 2.0, f"steer returned before dsh graceful flush: {elapsed:.2f}s"
        assert not _proc_alive(dsh.pid)
    finally:
        if _proc_alive(dsh.pid):
            try:
                os.kill(dsh.pid, signal.SIGKILL)
            except OSError:
                pass
        try:
            dsh.wait(timeout=1)
        except Exception:
            pass


def test_manager_payload_carries_retry_knobs_and_env_overrides(tmp_path: Path, monkeypatch) -> None:
    mgr = SwarmManager(
        SwarmStore(tmp_path / "swarm"),
        dsh_home=tmp_path / "no-dsh",
        launcher=lambda sid, w, p, pay: os.getpid(),
        turn_timeout_s=11.0,
        idle_timeout_s=0.0,
        runner_max_retries=2,
        retry_base_delay_s=0.01,
        retry_max_delay_s=0.05,
        kill_grace_s=7.5,
    )
    payload = mgr._build_launch_payload(prompt="p", incoming_hop=0)
    assert payload["maxRetries"] == 2
    assert payload["retryBaseDelayS"] == 0.01
    assert payload["retryMaxDelayS"] == 0.05
    assert payload["killGraceS"] == 7.5
    assert payload["turnTimeoutS"] == 11.0 and payload["idleTimeoutS"] == 0.0

    monkeypatch.setenv("SWARM_RUNNER_MAX_RETRIES", "4")
    monkeypatch.setenv("SWARM_RUNNER_RETRY_BASE_DELAY_S", "0.2")
    monkeypatch.setenv("SWARM_RUNNER_RETRY_MAX_DELAY_S", "3.0")
    monkeypatch.setenv("SWARM_RUNNER_KILL_GRACE_S", "8.0")
    mgr_env = SwarmManager(
        SwarmStore(tmp_path / "swarm-env"),
        dsh_home=tmp_path / "no-dsh",
        launcher=lambda sid, w, p, pay: os.getpid(),
    )
    env_payload = mgr_env._build_launch_payload(prompt="p", incoming_hop=0)
    assert env_payload["maxRetries"] == 4
    assert env_payload["retryBaseDelayS"] == 0.2
    assert env_payload["retryMaxDelayS"] == 3.0
    assert env_payload["killGraceS"] == 8.0


def test_retry_exhaustion_and_steer_artifact_no_retry(tmp_path: Path) -> None:
    fake = _fake_dsh(tmp_path, "always_404.py", """
        import json, sys
        sys.stdin.read()
        print(json.dumps({"type": "final", "sessionId": "s",
            "reason": {"kind": "error", "error": {"message": "404 page not found",
            "code": "PI_AI_ERROR", "status": 404}}, "text": ""}), flush=True)
        sys.exit(1)
    """)
    res = _run(tmp_path, fake, max_retries=2, retry_base_delay_s=0.01, retry_max_delay_s=0.02)
    assert res["ok"] is False and res["attempts"] == 3 and len(res["retries"]) == 2
    assert res["failure"]["category"] == "gateway_404" and res["failure"]["retryable"] is True
    assert res["telemetry"]["attempts"] == 3 and len(res["telemetry"]["retries"]) == 2
    log_text = (tmp_path / "events.jsonl").read_text()
    assert log_text.count('"type": "retry"') == 2

    steer_artifact = _fake_dsh(tmp_path, "steer_artifact.py", """
        import sys
        sys.stdin.read()
        print("Error: cannot write on a closed handle", file=sys.stderr, flush=True)
        sys.exit(1)
    """)
    res2 = _run(tmp_path, steer_artifact, max_retries=3, retry_base_delay_s=0.01)
    assert res2["ok"] is False and res2["attempts"] == 1 and res2["retries"] == []
    assert (res2.get("failure") or {}).get("retryable") is False


def test_manager_finish_turn_surfaces_failure_retries_and_resets_run_state(tmp_path: Path) -> None:
    store = SwarmStore(tmp_path / "swarm")
    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=lambda sid, w, p, pay: os.getpid())
    mgr.reset(title="Failure Ledger Test", cwd=str(tmp_path))
    mgr.add(name="w1", brief="failure ledger test")
    sid = mgr.active_swarm_id
    with store.locked():
        swarm = store.load_swarm(sid, normalize=False)
        worker = swarm["workers"]["w1"]
        worker.update({
            "state": "working",
            "runnerPid": os.getpid(),
            "currentRunStartedAt": "2026-01-01T00:00:00Z",
            "launchQueuedAt": "2026-01-01T00:00:00Z",
            "currentRunId": "run-old",
        })
        store.save_swarm(swarm)
    failure = {
        "kind": "final_reason_error", "code": "PI_AI_ERROR", "status": 404,
        "message": "404 page not found", "requestId": "req-9", "retryAfterMs": 250,
        "retryable": True, "category": "gateway_404", "exitCode": 1,
        "reasonKind": "error", "stderrDsh": ["dsh: PI_AI_ERROR: 404 page not found"],
    }
    retries = [
        {"type": "retry", "attempt": 1, "maxAttempts": 4, "delayMs": 500,
         "category": "gateway_404", "code": "PI_AI_ERROR", "status": 404,
         "message": "404 page not found", "exitCode": 1},
        {"type": "retry", "attempt": 2, "maxAttempts": 4, "delayMs": 1000,
         "category": "gateway_404", "code": "PI_AI_ERROR", "status": 404,
         "message": "404 page not found", "exitCode": 1},
    ]
    result = {
        "ok": False, "exitCode": 1, "timedOut": False, "aborted": False,
        "error": "dsh exited with code 1: PI_AI_ERROR: 404 page not found",
        "failure": failure, "attempts": 3, "retries": retries,
        "telemetry": {
            "sessionId": "ses-retry-fail",
            "stderr": "dsh: PI_AI_ERROR: 404 page not found\n",
            "finalText": "",
        },
    }
    outcome = mgr.finish_worker_turn(
        swarm_id=sid, worker_name="w1", result=result, incoming_hop=0, post_channel="main"
    )
    assert outcome["ok"] is False
    loaded = store.load_swarm(sid, normalize=False)
    worker = loaded["workers"]["w1"]
    assert worker["state"] == "stopped"
    assert worker["runnerPid"] is None and worker["currentRunStartedAt"] is None
    assert worker["launchQueuedAt"] is None and worker["currentRunId"] is None
    assert worker["lastAttempts"] == 3 and len(worker["lastRetries"]) == 2
    assert worker["lastRetries"][0]["category"] == "gateway_404"
    assert worker["lastFailure"]["code"] == "PI_AI_ERROR"
    assert worker["lastFailure"]["status"] == 404
    assert worker["lastFailure"]["requestId"] == "req-9"
    assert worker["lastFailure"]["retryable"] is True
    assert worker["sessionId"] == "ses-retry-fail"
    assert "404 page not found" in (worker["lastError"] or "")
    ledger = store.logs_dir / sid / "failures.jsonl"
    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
    last = rows[-1]
    assert last["worker"] == "w1" and last["kind"] == "turn_error"
    assert last["attempts"] == 3 and len(last["retries"]) == 2
    assert last["failure"]["category"] == "gateway_404"
    assert last["code"] == "PI_AI_ERROR" and last["status"] == 404
    assert last["requestId"] == "req-9"


def test_inherited_pipe_grandchild_does_not_stall_runner(tmp_path: Path) -> None:
    fake = _fake_dsh(tmp_path, "pipe_holder.py", """
        import json, subprocess, sys
        sys.stdin.read()
        # Grandchild inherits our stdout/stderr pipes and outlives us.
        subprocess.Popen(["sleep", "10"])
        print(json.dumps({"type": "final", "sessionId": "s",
                          "reason": {"kind": "completed"}, "text": "done"}), flush=True)
    """)
    t0 = time.monotonic()
    res = _run(tmp_path, fake, turn_timeout_s=5.0)
    elapsed = time.monotonic() - t0
    assert res["ok"] is True
    assert elapsed < 3.0, f"runner stalled on inherited pipe for {elapsed:.2f}s"


def test_fast_exit_final_line_is_not_lost_by_reader_stop(tmp_path: Path) -> None:
    """Fast child writes session+final and exits immediately; drain must not drop final."""
    fake = _fake_dsh(tmp_path, "fast_final.py", """
        import json, sys
        sys.stdin.read()
        print(json.dumps({"type": "session", "sessionId": "ses-fast"}), flush=True)
        print(json.dumps({"type": "final", "sessionId": "ses-fast",
                          "reason": {"kind": "completed"}, "text": "x" * 2000}), flush=True)
        sys.exit(0)
    """)
    for i in range(15):
        res = _run(tmp_path, fake, max_retries=0, turn_timeout_s=5.0)
        assert res["ok"] is True, (i, res.get("error"))
        assert res["telemetry"]["finalSeen"] is True
        assert res["telemetry"]["finalText"] == "x" * 2000
        assert res["exitCode"] == 0


def test_slow_progress_callback_does_not_drop_final_events(tmp_path: Path) -> None:
    fake = _fake_dsh(tmp_path, "slow_progress_dsh.py", """
        import json, sys, time
        sys.stdin.read()
        def emit(obj):
            print(json.dumps(obj), flush=True)
        emit({"type": "session", "sessionId": "ses-slow"})
        emit({"type": "status", "phase": "turn_start", "turn": 1})
        emit({"type": "status", "phase": "step_start", "turn": 1, "step": 1})
        emit({"type": "tool_call", "callId": "c1", "tool": "bash", "input": {"command": "true"}})
        emit({"type": "tool_result", "callId": "c1", "status": "completed", "result": "ok"})
        time.sleep(1.7)
        emit({"type": "thinking", "text": "late reasoning"})
        emit({"type": "status", "phase": "step_end", "turn": 1, "step": 1})
        emit({"type": "text", "text": "slow-progress-done"})
        emit({"type": "status", "phase": "turn_end", "turn": 1, "reason": {"kind": "completed"}})
        emit({"type": "final", "sessionId": "ses-slow", "reason": {"kind": "completed"}, "text": "slow-progress-done"})
    """)
    calls: list[dict] = []

    def slow_progress(snapshot: dict) -> None:
        calls.append(snapshot)
        time.sleep(3.0)

    t0 = time.monotonic()
    res = _run(tmp_path, fake, on_progress=slow_progress, turn_timeout_s=12.0, max_retries=0)
    elapsed = time.monotonic() - t0
    assert res["ok"] is True, res
    assert res["telemetry"]["finalSeen"] is True
    assert res["telemetry"]["finalText"] == "slow-progress-done"
    assert calls, "progress callback should have been scheduled"
    assert elapsed < 4.0, f"runner waited on slow progress callback ({elapsed:.2f}s)"


def test_manager_record_progress_ignores_stale_callbacks(tmp_path: Path) -> None:
    """Late progress snapshots must not overwrite settled/next-run worker state."""
    store = SwarmStore(tmp_path / "swarm")
    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=lambda sid, w, p, pay: os.getpid())
    mgr.reset(title="Stale Progress Test", cwd=str(tmp_path))
    mgr.add(name="w1", brief="stale progress test")
    sid = mgr.active_swarm_id
    with store.locked():
        swarm = store.load_swarm(sid, normalize=False)
        worker = swarm["workers"]["w1"]
        worker.update({
            "state": "working", "runnerPid": os.getpid(), "currentRunId": "run-2",
            "sessionId": "ses-current", "recentEvents": [{"type": "text", "text": "current"}],
            "dshStats": {"ttftMs": 10}, "ttftMs": 10, "tokPerSec": 20,
            "usage": {"inputTokens": 5}, "lastTool": "read",
        })
        store.save_swarm(swarm)

    # Matching run id while working is accepted (positive control).
    mgr.record_worker_progress(
        swarm_id=sid, worker_name="w1",
        telemetry={"runId": "run-2", "sessionId": "ses-current", "events": [{"type": "text", "text": "ok"}],
                   "dshStats": {"ttftMs": 11}, "ttftMs": 11, "tokPerSec": 21,
                   "usage": {"inputTokens": 6}, "lastTool": "edit"},
    )
    worker = store.load_swarm(sid, normalize=False)["workers"]["w1"]
    assert worker["recentEvents"] == [{"type": "text", "text": "ok"}]
    assert worker["ttftMs"] == 11 and worker["tokPerSec"] == 21

    # Stale run id (previous run callback) is ignored while a new run owns the worker.
    mgr.record_worker_progress(
        swarm_id=sid, worker_name="w1",
        telemetry={"runId": "run-1", "sessionId": "ses-stale", "events": [{"type": "final", "text": "stale"}],
                   "dshStats": {"ttftMs": 999}, "ttftMs": 999, "tokPerSec": 777,
                   "usage": {"inputTokens": 999}, "lastTool": "stale-tool"},
    )
    worker = store.load_swarm(sid, normalize=False)["workers"]["w1"]
    assert worker["sessionId"] == "ses-current"
    assert worker["recentEvents"] == [{"type": "text", "text": "ok"}]
    assert worker["dshStats"] == {"ttftMs": 11} and worker["ttftMs"] == 11
    assert worker["tokPerSec"] == 21 and worker["usage"] == {"inputTokens": 6}
    assert worker["lastTool"] == "edit"

    # After finish_worker_turn settles the worker, a late callback (even with the
    # last run id) must not overwrite settled fields.
    mgr.finish_worker_turn(
        swarm_id=sid, worker_name="w1",
        result={"ok": True, "telemetry": {"sessionId": "ses-current", "finalText": "done"}},
        incoming_hop=0, post_channel="main",
    )
    worker = store.load_swarm(sid, normalize=False)["workers"]["w1"]
    assert worker["state"] == "waiting" and worker["runnerPid"] is None
    before = dict(worker)
    mgr.record_worker_progress(
        swarm_id=sid, worker_name="w1",
        telemetry={"runId": "run-2", "sessionId": "ses-late", "events": [{"type": "final", "text": "late"}],
                   "dshStats": {"ttftMs": 888}, "ttftMs": 888, "tokPerSec": 666,
                   "usage": {"inputTokens": 888}, "lastTool": "late-tool"},
    )
    worker = store.load_swarm(sid, normalize=False)["workers"]["w1"]
    assert worker["sessionId"] == before["sessionId"] == "ses-current"
    assert worker["recentEvents"] == before["recentEvents"]
    assert worker["dshStats"] == before["dshStats"]
    assert worker["ttftMs"] == before["ttftMs"] and worker["tokPerSec"] == before["tokPerSec"]
    assert worker["usage"] == before["usage"] and worker["lastTool"] == before["lastTool"]


def test_runner_backend_selector_precedence_and_config(tmp_path: Path) -> None:
    """Selector precedence: env BACKEND > env RUNNER > board config workers/default > dsh."""
    cfg = tmp_path / "runner_backend.json"
    assert runner_backend_config_path(tmp_path) == cfg
    assert runner_backend_config_path(None, {"SWARM_BOARD_HOME": str(tmp_path)}) == cfg
    assert runner_backend_config_path(None, {}) is None
    assert resolve_runner_backend("w1", board_home=tmp_path, env={}) == DEFAULT_RUNNER_BACKEND == "dsh"

    cfg.write_text(json.dumps({"default": "dsh", "workers": {"bundle": "native"}}), encoding="utf-8")
    assert resolve_runner_backend("bundle", board_home=tmp_path, env={}) == "native"
    assert resolve_runner_backend("other", board_home=tmp_path, env={}) == "dsh"
    # SWARM_BOARD_HOME supplies board_home when not passed explicitly.
    assert resolve_runner_backend("bundle", env={"SWARM_BOARD_HOME": str(tmp_path)}) == "native"

    cfg.write_text(json.dumps({"default": "native", "workers": {"bundle": "dsh"}}), encoding="utf-8")
    assert resolve_runner_backend("bundle", board_home=tmp_path, env={}) == "dsh"
    assert resolve_runner_backend("other", board_home=tmp_path, env={}) == "native"

    # Env SWARM_RUNNER overrides config; SWARM_RUNNER_BACKEND outranks SWARM_RUNNER.
    assert resolve_runner_backend("bundle", board_home=tmp_path, env={"SWARM_RUNNER": "native"}) == "native"
    assert resolve_runner_backend("other", board_home=tmp_path, env={"SWARM_RUNNER": "dsh"}) == "dsh"
    assert resolve_runner_backend(
        "bundle", board_home=tmp_path,
        env={"SWARM_RUNNER_BACKEND": " Native ", "SWARM_RUNNER": "dsh"},
    ) == "native"
    assert resolve_runner_backend(
        "other", board_home=tmp_path,
        env={"SWARM_RUNNER_BACKEND": "dsh", "SWARM_RUNNER": "native"},
    ) == "dsh"

    # Invalid values fail fast with actionable source names.
    with pytest.raises(ValueError, match="invalid runner backend.*SWARM_RUNNER_BACKEND"):
        resolve_runner_backend("w1", board_home=tmp_path, env={"SWARM_RUNNER_BACKEND": "bogus"})
    cfg.write_text("{not json", encoding="utf-8")
    # Malformed config is treated as absent -> default dsh (fail-safe).
    assert resolve_runner_backend("w1", board_home=tmp_path, env={}) == "dsh"
    cfg.write_text(json.dumps({"workers": {"w1": "bogus"}}), encoding="utf-8")
    with pytest.raises(ValueError, match=r"invalid runner backend 'bogus'.*workers\['w1'\]"):
        resolve_runner_backend("w1", board_home=tmp_path, env={})
    cfg.write_text(json.dumps({"default": "bogus"}), encoding="utf-8")
    with pytest.raises(ValueError, match=r"invalid runner backend 'bogus'.*default"):
        resolve_runner_backend("w1", board_home=tmp_path, env={})


def test_runner_backend_command_construction(tmp_path: Path) -> None:
    flags = build_dsh_args(
        profile="headless",
        patch_path="/tmp/model.yml",
        session_id="ses-1",
        permission_mode="workspace-write",
        add_dirs=["/extra/a", "/extra/b"],
    )
    assert flags == [
        "--profile", "headless", "--patch", "/tmp/model.yml", "--json",
        "--session-id", "ses-1", "--permission-mode", "workspace-write",
        "--approval-policy", "never", "--add-dir", "/extra/a",
        "--add-dir", "/extra/b", "-",
    ]
    assert build_runner_command(
        "dsh", dsh_bin="/opt/dsh", profile="headless", patch_path="/tmp/model.yml",
        session_id="ses-1", permission_mode="workspace-write", add_dirs=["/extra/a", "/extra/b"],
    ) == ["/opt/dsh", *flags]
    assert build_runner_command(
        "dsh", env={"DSH_BIN": "/env/dsh"}, profile="headless",
        patch_path="/tmp/model.yml", session_id="ses-1",
        permission_mode="workspace-write", add_dirs=["/extra/a", "/extra/b"],
    ) == ["/env/dsh", *flags]
    assert build_runner_command(
        "native", env={}, profile="headless", patch_path="/tmp/model.yml",
        session_id="ses-1", permission_mode="workspace-write", add_dirs=["/extra/a", "/extra/b"],
    ) == [DEFAULT_NATIVE_NODE, DEFAULT_NATIVE_CLI, *flags]
    assert build_runner_command(
        "native",
        env={"SWARM_NATIVE_NODE": "/env/node", "SWARM_NATIVE_CLI": "/env/cli.js"},
        profile="headless", patch_path="/tmp/model.yml", session_id="ses-1",
        permission_mode="workspace-write", add_dirs=["/extra/a", "/extra/b"],
    ) == ["/env/node", "/env/cli.js", *flags]
    assert build_runner_command(
        "native", node="/arg/node", cli="/arg/cli.js",
        env={"SWARM_NATIVE_NODE": "/env/node", "SWARM_NATIVE_CLI": "/env/cli.js"},
        profile="headless", patch_path="/tmp/model.yml", session_id="ses-1",
        permission_mode="workspace-write", add_dirs=["/extra/a", "/extra/b"],
    ) == ["/arg/node", "/arg/cli.js", *flags]
    with pytest.raises(ValueError, match="invalid runner backend"):
        build_runner_command("bogus", profile="headless")


def test_native_backend_runs_fake_node_with_same_flags_and_pidfile(tmp_path: Path, monkeypatch) -> None:
    """Config-file worker selection spawns [node, cli, *flags]; pidfile holds node child pid."""
    board_home = tmp_path / "board"
    board_home.mkdir()
    (board_home / "runner_backend.json").write_text(
        json.dumps({"default": "dsh", "workers": {"bundle": "native"}}), encoding="utf-8"
    )
    fake_cli = tmp_path / "cli.js"
    fake_cli.write_text("// fake native cli\n", encoding="utf-8")
    argv_file = tmp_path / "node.argv.json"
    stdin_file = tmp_path / "node.stdin.txt"
    env_file = tmp_path / "node.env.json"
    pidfile_seen = tmp_path / "node.pidfile.txt"
    log_path = tmp_path / "native.jsonl"
    pidfile = log_path.with_suffix(".dsh.pid")
    fake_node = _fake_dsh(tmp_path, "fake_node.py", f"""
        import json, os, sys, time
        argv = sys.argv[1:]
        stdin = sys.stdin.read()
        time.sleep(0.25)
        pid_seen = ""
        deadline = time.monotonic() + 2.0
        while not os.path.exists({str(pidfile)!r}) and time.monotonic() < deadline:
            time.sleep(0.02)
        if os.path.exists({str(pidfile)!r}):
            pid_seen = open({str(pidfile)!r}).read().strip()
        open({str(argv_file)!r}, "w").write(json.dumps(argv))
        open({str(stdin_file)!r}, "w").write(stdin)
        open({str(env_file)!r}, "w").write(json.dumps({{
            "DSH_HOME": os.environ.get("DSH_HOME"),
            "SWARM_WORKER": os.environ.get("SWARM_WORKER"),
            "cwd": os.getcwd(),
        }}))
        open({str(pidfile_seen)!r}, "w").write(pid_seen)
        print(json.dumps({{"type": "session", "sessionId": "ses-native"}}), flush=True)
        print(json.dumps({{"type": "status", "phase": "turn_start", "turn": 1}}), flush=True)
        print(json.dumps({{"type": "final", "sessionId": "ses-native",
                           "reason": {{"kind": "completed"}}, "text": "native-ok"}}), flush=True)
    """)
    monkeypatch.delenv("SWARM_RUNNER_BACKEND", raising=False)
    monkeypatch.delenv("SWARM_RUNNER", raising=False)
    monkeypatch.setenv("SWARM_NATIVE_NODE", str(fake_node))
    monkeypatch.setenv("SWARM_NATIVE_CLI", str(fake_cli))
    monkeypatch.setenv("DSH_HOME", str(tmp_path / "dsh-home"))
    monkeypatch.setenv("SWARM_BOARD_HOME", str(board_home))

    expected_flags = build_dsh_args(
        profile="headless", patch_path="/tmp/model.yml", session_id="ses-native",
        permission_mode="workspace-write", add_dirs=[str(tmp_path / "extra")],
    )
    res = run_dsh_turn(
        cwd=tmp_path, prompt="hello native", profile="headless",
        patch_path="/tmp/model.yml", session_id="ses-native",
        permission_mode="workspace-write", add_dirs=[str(tmp_path / "extra")],
        log_path=log_path, turn_timeout_s=8.0, max_retries=0,
        worker="bundle", board_home=board_home,
    )
    assert res["ok"] is True and res["backend"] == "native"
    assert res["telemetry"]["finalText"] == "native-ok"
    argv = json.loads(argv_file.read_text())
    assert argv[0] == str(fake_cli)
    assert argv[1:] == expected_flags
    assert stdin_file.read_text() == "hello native"
    seen_env = json.loads(env_file.read_text())
    assert seen_env["DSH_HOME"] == str(tmp_path / "dsh-home")
    assert seen_env["cwd"] == str(tmp_path)
    assert pidfile_seen.read_text().strip() != ""
    assert int(pidfile_seen.read_text().strip()) > 0
    assert not pidfile.exists()

    # Same config selects dsh for a worker not listed in workers{}.
    dsh_marker = tmp_path / "dsh.marker"
    fake_dsh = _fake_dsh(tmp_path, "fallback_dsh.py", f"""
        import json, sys
        sys.stdin.read()
        open({str(dsh_marker)!r}, "w").write("dsh-used")
        print(json.dumps({{"type": "session", "sessionId": "ses-dsh"}}), flush=True)
        print(json.dumps({{"type": "final", "sessionId": "ses-dsh",
                           "reason": {{"kind": "completed"}}, "text": "dsh-ok"}}), flush=True)
    """)
    res_dsh = run_dsh_turn(
        dsh_bin=str(fake_dsh), cwd=tmp_path, prompt="hello dsh", session_id="ses-dsh",
        log_path=tmp_path / "dsh.jsonl", turn_timeout_s=8.0, max_retries=0,
        worker="other", board_home=board_home,
    )
    assert res_dsh["ok"] is True and res_dsh["backend"] == "dsh"
    assert dsh_marker.read_text() == "dsh-used"

    # Env SWARM_RUNNER_BACKEND=dsh overrides the config's native worker selection.
    monkeypatch.setenv("SWARM_RUNNER_BACKEND", "dsh")
    res_env = run_dsh_turn(
        dsh_bin=str(fake_dsh), cwd=tmp_path, prompt="hello dsh env", session_id="ses-dsh-env",
        log_path=tmp_path / "dsh_env.jsonl", turn_timeout_s=8.0, max_retries=0,
        worker="bundle", board_home=board_home,
    )
    assert res_env["ok"] is True and res_env["backend"] == "dsh"
    monkeypatch.delenv("SWARM_RUNNER_BACKEND", raising=False)


def test_native_backend_missing_or_invalid_fails_fast_without_retry(tmp_path: Path, monkeypatch) -> None:
    fake_cli = tmp_path / "cli.js"
    fake_cli.write_text("// cli\n", encoding="utf-8")
    log_path = tmp_path / "native_fail.jsonl"
    monkeypatch.setenv("SWARM_RUNNER_BACKEND", "native")
    monkeypatch.setenv("SWARM_NATIVE_NODE", str(tmp_path / "missing-node"))
    monkeypatch.setenv("SWARM_NATIVE_CLI", str(fake_cli))
    res = run_dsh_turn(
        cwd=tmp_path, prompt="hi", log_path=log_path, turn_timeout_s=5.0,
        max_retries=3, retry_base_delay_s=0.01,
    )
    assert res["ok"] is False and res["attempts"] == 1 and res["retries"] == []
    assert res["backend"] == "native"
    assert res["failure"]["category"] == "native_missing"
    assert res["failure"]["code"] == "NATIVE_RUNNER_MISSING"
    assert res["failure"]["retryable"] is False
    assert "node executable" in res["error"] and "SWARM_NATIVE_NODE" in res["error"]
    assert not log_path.with_suffix(".dsh.pid").exists()

    # Existing node but missing CLI path.
    monkeypatch.setenv("SWARM_NATIVE_NODE", sys.executable)
    monkeypatch.setenv("SWARM_NATIVE_CLI", str(tmp_path / "missing-cli.js"))
    res2 = run_dsh_turn(
        cwd=tmp_path, prompt="hi", log_path=tmp_path / "native_fail2.jsonl",
        turn_timeout_s=5.0, max_retries=2, retry_base_delay_s=0.01,
    )
    assert res2["ok"] is False and res2["attempts"] == 1 and res2["retries"] == []
    assert res2["failure"]["category"] == "native_missing"
    assert "native runner CLI" in res2["error"] and "SWARM_NATIVE_CLI" in res2["error"]

    # Invalid env backend is fail-fast before any spawn/attempt.
    monkeypatch.setenv("SWARM_RUNNER_BACKEND", "bogus")
    res3 = run_dsh_turn(
        cwd=tmp_path, prompt="hi", log_path=tmp_path / "native_fail3.jsonl",
        turn_timeout_s=5.0, max_retries=3,
    )
    assert res3["ok"] is False and res3["attempts"] == 0 and res3["retries"] == []
    assert res3["failure"]["category"] == "backend"
    assert res3["failure"]["code"] == "INVALID_RUNNER_BACKEND"
    assert res3["failure"]["retryable"] is False
    assert "invalid runner backend" in res3["error"]


def test_manager_backend_resolution_and_status_display(tmp_path: Path, monkeypatch) -> None:
    """Manager mirrors backend precedence and surfaces dsh/native/invalid in status."""
    monkeypatch.delenv("SWARM_RUNNER_BACKEND", raising=False)
    monkeypatch.delenv("SWARM_RUNNER", raising=False)
    monkeypatch.delenv("SWARM_BOARD_HOME", raising=False)
    store = SwarmStore(tmp_path / "swarm")
    (store.home_dir / "runner_backend.json").write_text(
        json.dumps({"default": "dsh", "workers": {"bundle": "native", "bad": "bogus"}}),
        encoding="utf-8",
    )
    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=lambda sid, w, p, pay: os.getpid())
    mgr.reset(title="Backend Status Test", cwd=str(tmp_path))
    mgr.add(name="bundle", brief="native worker")
    mgr.add(name="other", brief="dsh worker")
    mgr.add(name="bad", brief="bad config worker")

    assert mgr.runner_backend("bundle")["backend"] == "native"
    assert mgr.runner_backend("bundle")["source"] == "config-worker"
    assert mgr.runner_backend("other")["backend"] == "dsh"
    bad = mgr.runner_backend("bad")
    assert bad["backend"] == "dsh" and bad["valid"] is False
    assert "workers['bad']" in bad["reason"]
    status = mgr.status()
    by_name = {m["name"]: m for m in status["members"]}
    assert by_name["bundle"]["backend"] == "native"
    assert by_name["other"]["backend"] == "dsh"
    assert by_name["bad"]["backend"] == "invalid"
    assert status["runnerBackend"]["backend"] == "dsh"
    assert status["runnerBackend"]["source"] == "config-default"

    monkeypatch.setenv("SWARM_RUNNER_BACKEND", "native")
    assert mgr.runner_backend("other")["backend"] == "native"
    assert mgr.status()["runnerBackend"]["source"] == "env"
    monkeypatch.setenv("SWARM_RUNNER_BACKEND", "bogus")
    assert mgr.runner_backend("other")["valid"] is False
    assert mgr.status()["runnerBackend"]["backend"] == "invalid"
    assert mgr.status()["runnerBackend"]["source"] == "env-invalid"
