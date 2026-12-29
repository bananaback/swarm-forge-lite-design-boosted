"""Tests for SwarmStore, SwarmManager lifecycle, telemetry, and detached runner chaining."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import time
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]
TOOLS = PACK / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from swarm.manager import SwarmManager
from swarm.runner import apply_json_event, create_dsh_telemetry, run_dsh_turn
from swarm.store import SwarmStore, normalize_stale_workers


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
    (repo / "README.md").write_text("demo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=tester",
            "-c",
            "user.email=tester@example.com",
            "commit",
            "-q",
            "-m",
            "init",
        ],
        check=True,
    )


def test_store_normalizes_dead_pid_working_workers(tmp_path: Path):
    store = SwarmStore(tmp_path / "swarm")
    swarm = {
        "id": "sw-stale",
        "title": "stale",
        "board": {"headSeq": 0, "posts": [], "channels": {}},
        "workers": {
            "dead": {"name": "dead", "state": "working", "runnerPid": 99999999, "currentRunStartedAt": "t"},
            "nopid": {"name": "nopid", "state": "working", "runnerPid": None, "currentRunStartedAt": "t"},
            "alive": {"name": "alive", "state": "working", "runnerPid": os.getpid(), "currentRunStartedAt": "t"},
        },
    }
    store.save_swarm(swarm)
    loaded = store.load_swarm("sw-stale")
    assert loaded is not None
    assert loaded["workers"]["dead"]["state"] == "stopped"
    assert loaded["workers"]["dead"]["runnerPid"] is None
    assert loaded["workers"]["nopid"]["state"] == "stopped"
    assert loaded["workers"]["alive"]["state"] == "working"
    assert not normalize_stale_workers(loaded)


def test_manager_lifecycle_hop_limit_pending_wake_and_switch_model(tmp_path: Path):
    store = SwarmStore(tmp_path / "swarm")
    launched: list[tuple[str, str, str, dict]] = []

    def fake_launcher(swarm_id: str, worker_name: str, prompt: str, payload: dict) -> int:
        launched.append((swarm_id, worker_name, prompt, payload))
        return os.getpid()  # alive PID so normalize_stale_workers leaves it working

    mgr = SwarmManager(
        store,
        dsh_home=tmp_path / "no-dsh",
        max_hops=2,
        launcher=fake_launcher,
    )
    mgr.set_title("Test Swarm")
    assert mgr.status()["title"] == "Test Swarm"

    mgr.channel("create", channel="eng", topic="Engineering")
    added = mgr.add(
        name="dev",
        brief="Implement slice",
        tasks=["slice A", "slice B"],
        channels=["eng"],
    )
    assert [a["name"] for a in added["added"]] == ["dev-1", "dev-2"]
    assert len(launched) == 2
    assert "slice A" in launched[0][2]
    assert "slice B" in launched[1][2]

    # Finish dev-1 turn 1 with progress step first -> verify NO double counting of stepCount
    mgr.record_worker_progress(
        swarm_id=mgr.active_swarm_id,
        worker_name="dev-1",
        telemetry={"sessionId": "ses-1", "step": 2, "lastTool": "bash", "ttftMs": 120, "tokPerSec": 55.5},
    )
    tel_ok = create_dsh_telemetry()
    tel_ok["sessionId"] = "ses-1"
    tel_ok["step"] = 3
    tel_ok["finalText"] = "@dev-2 check this diff"
    out = mgr.finish_worker_turn(
        swarm_id=mgr.active_swarm_id,
        worker_name="dev-1",
        result={"ok": True, "error": None, "telemetry": tel_ok},
        incoming_hop=0,
        post_channel="eng",
    )
    # dev-2 is still working -> queued as pendingWake, not immediately relaunched
    assert out["woken"] == []
    st = {m["name"]: m for m in mgr.status()["members"]}
    assert st["dev-1"]["stepCount"] == 3
    assert st["dev-1"]["state"] == "waiting"

    # @coordinator-only post at hop == max_hops must NOT trigger hop-limit!
    coord_post = mgr.post_message(from_name="dev-1", text="@coordinator [done] all good", hop=2)
    assert "hopLimitReached" not in coord_post
    assert coord_post["woken"] == []

    # Peer-targeting post at hop == max_hops MUST trigger hop-limit.
    hop_post = mgr.post_message(from_name="dev-2", text="@dev-1 ping again", hop=2)
    assert hop_post.get("hopLimitReached") is True

    # Simulate Turn-1 failure on dev-2 (never initialized) -> switch_model(resume=True) replays initial brief!
    mgr.finish_worker_turn(
        swarm_id=mgr.active_swarm_id,
        worker_name="dev-2",
        result={"ok": False, "error": "RATE_LIMIT: 429", "telemetry": create_dsh_telemetry()},
        incoming_hop=0,
        post_channel="eng",
    )
    sw1 = mgr.switch_model(name="dev-2", model="marin/deepseek-v4.1-flash-1214:low", resume=True)
    assert sw1["resumed"] == ["dev-2"]
    assert "slice B" in launched[-1][2]

    # Finish dev-2 successfully (initialized=True), then switch model with 0 unread -> synthesizes resume prompt
    tel2 = create_dsh_telemetry()
    tel2["sessionId"] = "ses-2"
    tel2["finalText"] = "@coordinator [done] recovered"
    mgr.finish_worker_turn(
        swarm_id=mgr.active_swarm_id,
        worker_name="dev-2",
        result={"ok": True, "error": None, "telemetry": tel2},
        incoming_hop=0,
        post_channel="eng",
    )
    sw2 = mgr.switch_model(name="dev-2", model="marin/deepseek-v4.1-flash-1214:high", resume=True)
    assert sw2["resumed"] == ["dev-2"]
    assert "Model switched to marin/deepseek-v4.1-flash-1214:high" in launched[-1][2]

    # Reset creates a fresh swarm while keeping previous history file
    old_id = mgr.active_swarm_id
    reset_info = mgr.reset(title="Second")
    assert reset_info["swarmId"] != old_id
    assert old_id in store.list_swarms()


def test_add_and_kill_cleans_git_worktree(tmp_path: Path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    store = SwarmStore(tmp_path / "swarm")
    mgr = SwarmManager(
        store,
        dsh_home=tmp_path / "no-dsh",
        launcher=lambda sid, w, p, pay: None,
    )
    res = mgr.add(name="wt", brief="edit in worktree", workspace="share", cwd=str(repo))
    wt_path = Path(res["added"][0]["workspacePath"])
    assert wt_path.is_dir()
    assert res["added"][0]["branch"].startswith("dsh-swarm/")

    killed = mgr.kill("wt")
    assert killed["killed"][0]["worktreeRemoved"] is True
    assert not wt_path.exists()


def test_telemetry_and_idle_timeout(tmp_path: Path):
    tel = create_dsh_telemetry({"turnStartedAtMs": 1000})
    apply_json_event(tel, {"type": "status", "phase": "turn_start", "turn": 1}, now_ms=1000)
    apply_json_event(tel, {"type": "thinking", "text": "reasoning"}, now_ms=1400)
    assert tel["ttftMs"] == 400
    apply_json_event(
        tel,
        {
            "type": "status",
            "phase": "step_end",
            "turn": 1,
            "step": 1,
            "usage": {"inputTokens": 100, "outputTokens": 250, "totalTokens": 350, "cacheReadTokens": 80},
        },
        now_ms=3400,
    )
    assert tel["tokPerSec"] == 125.0
    assert tel["usage"]["cacheReadTokens"] == 80

    sleeper = tmp_path / "fake_sleep_dsh.py"
    sleeper.write_text("#!/usr/bin/env python3\nimport time\ntime.sleep(10)\n", encoding="utf-8")
    sleeper.chmod(sleeper.stat().st_mode | stat.S_IEXEC)

    res = run_dsh_turn(
        dsh_bin=str(sleeper),
        cwd=tmp_path,
        prompt="hi",
        log_path=tmp_path / "sleep.jsonl",
        turn_timeout_s=5.0,
        idle_timeout_s=0.35,
    )
    assert res["ok"] is False
    assert res["timedOut"] is True
    assert "idle timeout" in (res["error"] or "")


def test_end_to_end_detached_runner_peer_handoff(tmp_path: Path, monkeypatch):
    """Spawn a real detached runner with a fake DSH_BIN; alpha @mentions beta, beta finishes."""
    fake_dsh = tmp_path / "fake_dsh.py"
    fake_dsh.write_text(
        """#!/usr/bin/env python3
import json, sys, time
prompt = sys.stdin.read()
print(json.dumps({"type": "session", "sessionId": "ses-fake-1"}), flush=True)
print(json.dumps({"type": "status", "phase": "turn_start", "turn": 1}), flush=True)
print(json.dumps({"type": "thinking", "text": "analyzing task"}), flush=True)
time.sleep(0.05)
print(json.dumps({
    "type": "status",
    "phase": "step_end",
    "turn": 1,
    "step": 1,
    "usage": {"inputTokens": 120, "outputTokens": 40, "totalTokens": 160, "cacheReadTokens": 100},
}), flush=True)
if "Name: alpha" in prompt:
    text = "@beta please confirm handoff"
elif "Name: beta" in prompt and "new board messages arrived" not in prompt:
    text = "Initial beta note (no mention)."
elif "new board messages arrived" in prompt:
    text = "@coordinator [done] beta confirmed handoff from alpha"
else:
    text = "@coordinator [done] generic"
print(json.dumps({"type": "final", "sessionId": "ses-fake-1", "reason": "completed", "text": text}), flush=True)
""",
        encoding="utf-8",
    )
    fake_dsh.chmod(fake_dsh.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("DSH_BIN", str(fake_dsh))

    store = SwarmStore(tmp_path / "swarm")
    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", max_hops=4)
    try:
        mgr.add(name="beta", brief="Stand ready for alpha", cwd=str(tmp_path))
        # Wait for beta's initial turn to finish before alpha pings it
        w1 = mgr.wait(since=0, timeout_s=10.0, until_idle=True, poll_interval_s=0.05)
        assert w1["reason"] == "idle"

        mgr.add(name="alpha", brief="Hand off to beta", cwd=str(tmp_path))
        w2 = mgr.wait(since=0, timeout_s=10.0, until_idle=True, poll_interval_s=0.05)
        assert w2["reason"] == "idle"
        texts = [p["text"] for p in mgr.read_board(since=0, channel="*")["posts"]]
        assert any("@beta please confirm handoff" in t for t in texts)
        assert any("beta confirmed handoff from alpha" in t for t in texts)

        # Ensure live metrics were recorded from JSONL
        members = {m["name"]: m for m in mgr.status()["members"]}
        assert members["alpha"]["ttftMs"] is not None
        assert members["beta"]["turnCount"] >= 2
    finally:
        mgr.kill("all")
        time.sleep(0.05)
