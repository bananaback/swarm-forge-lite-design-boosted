"""Recovery/cleanup tests for SwarmManager orphan run payloads (Team R)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]
TOOLS = PACK / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from swarm.manager import SwarmManager
from swarm.store import SwarmStore


def _dead_pid() -> int:
    return 99999999


def test_recover_orphaned_run_once_then_abandon_records_failure(tmp_path: Path) -> None:
    store = SwarmStore(tmp_path / "swarm")
    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=lambda *a: _dead_pid())
    sid = mgr.active_swarm_id
    mgr.add(name="w1", brief="own")
    swarm = mgr._load_locked()
    worker = swarm["workers"]["w1"]
    worker.update({
        "state": "working",
        "runnerPid": _dead_pid(),
        "currentRunId": "run-orphan",
    })
    # Clear the initial wake queue so only the orphan recovery is under test.
    swarm["launchQueue"] = []
    store.save_swarm(swarm)
    store.write_run_payload("run-orphan", {"prompt": "p", "incomingHop": 2, "postChannel": "main"})

    first = mgr.recover_orphaned_runs()
    assert first == {"recovered": [{"worker": "w1", "runId": "run-orphan"}], "abandoned": []}
    swarm = mgr._load_locked()
    worker = swarm["workers"]["w1"]
    assert worker["state"] == "working"
    assert worker["currentRunId"] == "run-orphan"
    assert worker["launchQueuedAt"]
    assert any(
        isinstance(q, dict) and q.get("runId") == "run-orphan" and q.get("recovered") is True
        for q in swarm["launchQueue"]
    )
    payload = store.read_run_payload("run-orphan")
    assert payload is not None and payload.get("_recoveryCount") == 1
    assert payload.get("incomingHop") == 2

    # A queued run is not requeued again while it is already in the queue.
    assert mgr.recover_orphaned_runs() == {"recovered": [], "abandoned": []}

    # Simulate the recovered attempt crashing too: runner dead, queue drained.
    swarm = mgr._load_locked()
    worker = swarm["workers"]["w1"]
    worker["state"] = "working"
    worker["runnerPid"] = _dead_pid()
    swarm["launchQueue"] = []
    store.save_swarm(swarm)
    second = mgr.recover_orphaned_runs()
    assert second == {"recovered": [], "abandoned": ["w1"]}
    swarm = mgr._load_locked()
    worker = swarm["workers"]["w1"]
    assert worker["state"] == "stopped"
    assert worker["runnerPid"] is None
    assert worker["currentRunId"] is None
    assert "recovery limit reached" in str(worker["lastError"])
    assert store.read_run_payload("run-orphan") is None
    failures = store.logs_dir / sid / "failures.jsonl"
    rows = [json.loads(line) for line in failures.read_text().splitlines() if line.strip()]
    assert len(rows) == 1
    row = rows[0]
    assert row["kind"] == "runner_crash"
    assert row["worker"] == "w1"
    assert row["runId"] == "run-orphan"
    assert row["recoveryCount"] == 1
    assert row["category"] == "recovery_limit"
    assert row["incomingHop"] == 2


def test_finish_worker_turn_removes_previous_payload(tmp_path: Path) -> None:
    store = SwarmStore(tmp_path / "swarm")
    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=lambda *a: _dead_pid())
    sid = mgr.active_swarm_id
    mgr.add(name="w1", brief="own")
    swarm = mgr._load_locked()
    worker = swarm["workers"]["w1"]
    worker.update({"state": "working", "runnerPid": _dead_pid(), "currentRunId": "run-prev"})
    swarm["launchQueue"] = []
    store.save_swarm(swarm)
    store.write_run_payload("run-prev", {"prompt": "p", "incomingHop": 0, "postChannel": "main"})
    assert store.read_run_payload("run-prev") is not None

    result = {
        "ok": True,
        "timedOut": False,
        "aborted": False,
        "exitCode": 0,
        "error": None,
        "attempts": 1,
        "retries": [],
        "telemetry": {"sessionId": "s1", "finalText": "done", "finalReason": {"kind": "completed"}},
    }
    out = mgr.finish_worker_turn(swarm_id=sid, worker_name="w1", result=result)
    assert out["ok"] is True
    assert store.read_run_payload("run-prev") is None
    swarm = mgr._load_locked()
    worker = swarm["workers"]["w1"]
    assert worker["state"] == "waiting"
    assert worker["currentRunId"] is None
    assert worker["runnerPid"] is None
    assert worker["lastFailure"] is None


def test_record_worker_progress_ignores_settled_or_stale_run(tmp_path: Path) -> None:
    store = SwarmStore(tmp_path / "swarm")
    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=lambda *a: _dead_pid())
    sid = mgr.active_swarm_id
    mgr.add(name="w1", brief="own")
    swarm = mgr._load_locked()
    worker = swarm["workers"]["w1"]
    worker.update({
        "state": "waiting",
        "runnerPid": None,
        "currentRunId": None,
        "stepCount": 7,
        "lastTool": "read",
        "lastActivityAt": "2026-01-01T00:00:00Z",
    })
    swarm["launchQueue"] = []
    store.save_swarm(swarm)

    # Late progress after the turn settled (waiting/stopped/killed) is ignored.
    mgr.record_worker_progress(
        swarm_id=sid,
        worker_name="w1",
        telemetry={"sessionId": "late-session", "step": 99, "lastTool": "bash",
                   "usage": {"totalTokens": 999}, "events": [{"type": "thinking"}]},
    )
    worker = mgr._load_locked()["workers"]["w1"]
    assert worker["stepCount"] == 7
    assert worker["lastTool"] == "read"
    assert worker["lastActivityAt"] == "2026-01-01T00:00:00Z"
    assert worker.get("usage") is None

    # Progress carrying a different runId than the worker's active run is ignored.
    swarm = mgr._load_locked()
    worker = swarm["workers"]["w1"]
    worker.update({"state": "working", "runnerPid": os.getpid(), "currentRunId": "run-new",
                   "stepCount": 7, "lastTool": "read"})
    store.save_swarm(swarm)
    mgr.record_worker_progress(
        swarm_id=sid,
        worker_name="w1",
        telemetry={"runId": "run-old", "step": 42, "lastTool": "bash"},
    )
    worker = mgr._load_locked()["workers"]["w1"]
    assert worker["stepCount"] == 7 and worker["lastTool"] == "read"

    # Matching runId (or no runId) on a working worker still records progress.
    mgr.record_worker_progress(
        swarm_id=sid,
        worker_name="w1",
        telemetry={"runId": "run-new", "step": 12, "lastTool": "bash"},
    )
    worker = mgr._load_locked()["workers"]["w1"]
    assert worker["stepCount"] == 12 and worker["lastTool"] == "bash"
