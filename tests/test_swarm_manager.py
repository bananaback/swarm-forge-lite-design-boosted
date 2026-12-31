"""Tests for SwarmStore, SwarmManager lifecycle, telemetry, and detached runner chaining."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]
TOOLS = PACK / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from swarm.manager import SwarmManager
from swarm.runner import apply_json_event, build_worker_add_dirs, create_dsh_telemetry, run_dsh_turn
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
            "dead": {"name": "dead", "state": "working", "runnerPid": 99999999, "currentRunStartedAt": "t", "gpuAutoHeld": True},
            "nopid": {"name": "nopid", "state": "working", "runnerPid": None, "currentRunStartedAt": "t"},
            "alive": {"name": "alive", "state": "working", "runnerPid": os.getpid(), "currentRunStartedAt": "t"},
        },
        "resources": {
            "slots": {
                "gpu": {
                    "id": "gpu", "kind": "gpu", "label": "GPU",
                    "holder": "dead", "task": "bench", "acquiredAt": "t", "etaSec": None,
                    "autoHeld": True, "queue": [],
                }
            },
            "activity": [
                {"worker": "dead", "kind": "gpu", "task": "bench", "since": "t", "callId": "c1"}
            ],
        },
    }
    store.save_swarm(swarm)
    loaded = store.load_swarm("sw-stale")
    assert loaded is not None
    assert loaded["workers"]["dead"]["state"] == "stopped"
    assert loaded["workers"]["dead"]["runnerPid"] is None
    assert loaded["workers"]["nopid"]["state"] == "stopped"
    assert loaded["workers"]["alive"]["state"] == "working"
    # A killed runner's activity and auto-held GPU slot must not outlive the turn.
    assert loaded["resources"]["activity"] == []
    gpu = loaded["resources"]["slots"]["gpu"]
    assert gpu["holder"] is None and gpu["autoHeld"] is False
    assert not normalize_stale_workers(loaded)


def test_timeout_env_override(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("SWARM_TURN_TIMEOUT_S", "42")
    monkeypatch.setenv("SWARM_IDLE_TIMEOUT_S", "7")
    mgr = SwarmManager(
        SwarmStore(tmp_path / "swarm"),
        dsh_home=tmp_path,
        launcher=lambda *args: 0,
    )
    assert mgr.turn_timeout_s == 42.0
    assert mgr.idle_timeout_s == 7.0


def test_pending_wake_delivered_after_failed_turn(tmp_path: Path):
    store = SwarmStore(tmp_path / "swarm")
    launched: list[tuple[str, str, str, dict]] = []

    def fake_launcher(swarm_id: str, worker_name: str, prompt: str, payload: dict) -> int:
        launched.append((swarm_id, worker_name, prompt, payload))
        return os.getpid()

    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=fake_launcher)
    sid = mgr.active_swarm_id
    mgr.add(name="w1", brief="Own A")
    mgr.add(name="w2", brief="Own B")

    # A mention that lands while w2 is working is queued, not dropped.
    queued = mgr.post_message(text="@w2 queued ping", from_name="coordinator")
    assert queued["queued"] == ["w2"]

    # w2's in-flight turn now fails (e.g. turn timeout): the queued mention must
    # still be delivered so the worker does not stay silent forever.
    launched.clear()
    out = mgr.finish_worker_turn(
        swarm_id=sid,
        worker_name="w2",
        result={"ok": False, "error": "turn timeout", "timedOut": True, "telemetry": {}},
        incoming_hop=1,
    )
    assert out["ok"] is False
    assert [(name, "queued ping" in prompt) for _, name, prompt, _ in launched] == [("w2", True)]
    swarm = store.load_swarm(sid, normalize=False)
    assert swarm is not None
    worker = swarm["workers"]["w2"]
    assert worker["state"] == "working"
    assert worker["pendingWake"] is None


def test_wake_clears_stale_worker_metrics(tmp_path: Path):
    store = SwarmStore(tmp_path / "swarm")
    launched: list[str] = []

    def fake_launcher(swarm_id: str, worker_name: str, prompt: str, payload: dict) -> int:
        launched.append(worker_name)
        return os.getpid()

    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=fake_launcher)
    sid = mgr.active_swarm_id
    mgr.add(name="w1", brief="work")
    mgr.record_worker_progress(
        swarm_id=sid,
        worker_name="w1",
        telemetry={
            "activeTools": {"c1": {"tool": "bash", "task": "bench", "gpu": True, "startedAt": "2026-12-30T10:00:00.000Z"}},
            "ttftMs": 500,
            "tokPerSec": 999.0,
            "dshStats": {"source": "dsh-session", "tokPerSec": 999.0},
        },
    )
    mgr.finish_worker_turn(
        swarm_id=sid,
        worker_name="w1",
        result={"ok": True, "telemetry": {"sessionId": "s1", "finalText": "done"}},
        incoming_hop=0,
    )
    st = mgr.status()
    assert st["activity"] == []
    # Idle workers expose no throughput/TTFT; the last-turn figures stay internal.
    assert {m["name"]: m for m in st["members"]}["w1"]["tokPerSec"] is None
    internal = store.load_swarm(sid, normalize=False)
    assert internal is not None
    assert internal["workers"]["w1"]["tokPerSec"] == 999.0
    # A new wake clears the previous turn's DSH metrics before the first sample.
    mgr.post_message(text="@w1 resume", from_name="coordinator")
    w = {m["name"]: m for m in mgr.status()["members"]}["w1"]
    assert w["state"] == "working"
    assert w["ttftMs"] is None and w["tokPerSec"] is None and w["dshStats"] is None
    internal = store.load_swarm(sid, normalize=False)
    assert internal is not None
    assert internal["workers"]["w1"]["ttftMs"] is None
    assert internal["workers"]["w1"]["tokPerSec"] is None
    assert internal["workers"]["w1"]["dshStats"] is None


def test_wake_in_timer_is_visible_and_fires(tmp_path: Path):
    store = SwarmStore(tmp_path / "swarm")
    launched: list[str] = []

    def fake_launcher(swarm_id: str, worker_name: str, prompt: str, payload: dict) -> int:
        launched.append(worker_name)
        return os.getpid()

    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=fake_launcher)
    sid = mgr.active_swarm_id
    mgr.add(name="knox", brief="GPU lane")
    timer = mgr.schedule_wake("knox", 60, message="collect matrix results", channel="main")
    assert timer["id"].startswith("tm-")
    st = mgr.status()
    assert len(st["timers"]) == 1
    assert st["timers"][0]["worker"] == "knox" and st["timers"][0]["remainingSec"] > 0
    knox = next(m for m in st["members"] if m["name"] == "knox")
    assert knox["nextTimerAt"] == timer["dueAt"] and knox["nextTimerSec"] is not None
    assert mgr.timers()["timers"][0]["id"] == timer["id"]

    assert mgr.dispatch_timers()["fired"] == []  # not due yet
    due = datetime.fromisoformat(timer["dueAt"].replace("Z", "+00:00"))
    fired = mgr.dispatch_timers(now=due + timedelta(seconds=1))
    assert len(fired["fired"]) == 1
    assert fired["results"][0]["worker"] == "knox" and fired["results"][0]["queued"] == ["knox"]
    posts = mgr.read_board(since=0, channel="*")["posts"]
    assert any(p["text"].startswith("@knox [timer] collect matrix results") for p in posts)
    assert mgr.status()["timers"] == []
    with pytest.raises(ValueError):
        mgr.schedule_wake("knox", 0)
    with pytest.raises(ValueError):
        mgr.schedule_wake("nobody", 5)


def test_sticky_gpu_hold_survives_turn_end_until_release(tmp_path: Path):
    store = SwarmStore(tmp_path / "swarm")
    launched: list[str] = []

    def fake_launcher(swarm_id: str, worker_name: str, prompt: str, payload: dict) -> int:
        launched.append(worker_name)
        return os.getpid()

    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=fake_launcher)
    sid = mgr.active_swarm_id
    mgr.add(name="knox", brief="GPU lane")
    mgr.record_worker_progress(
        swarm_id=sid,
        worker_name="knox",
        telemetry={
            "activeTools": {
                "c1": {
                    "tool": "bash",
                    "task": "Run remote matrix",
                    "command": "bash remote_runner.sh matrix_mtp_hostmap.txt",
                    "gpu": True,
                    "sticky": True,
                    "startedAt": "2026-12-30T10:00:00.000Z",
                }
            }
        },
    )
    gpu = next(r for r in mgr.status()["resources"] if r["id"] == "gpu")
    assert gpu["holder"] == "knox" and gpu["autoHeld"] is True

    # Turn ends while the remote job keeps running: the sticky hold stays.
    mgr.finish_worker_turn(
        swarm_id=sid,
        worker_name="knox",
        result={"ok": True, "telemetry": {"sessionId": "s1", "finalText": "started remote job"}},
        incoming_hop=0,
    )
    gpu = next(r for r in mgr.status()["resources"] if r["id"] == "gpu")
    assert gpu["holder"] == "knox" and gpu["autoHeld"] is True

    # Waking the worker (e.g. timer) must not drop the sticky hold.
    mgr.post_message(text="@knox timer fired", from_name="coordinator")
    gpu = next(r for r in mgr.status()["resources"] if r["id"] == "gpu")
    assert gpu["holder"] == "knox" and gpu["autoHeld"] is True

    # Explicit release ends the sticky hold; the next turn end cleans the flags.
    mgr.resource("release", slot="gpu", name="knox")
    mgr.finish_worker_turn(
        swarm_id=sid,
        worker_name="knox",
        result={"ok": True, "telemetry": {"sessionId": "s1", "finalText": "done"}},
        incoming_hop=0,
    )
    gpu = next(r for r in mgr.status()["resources"] if r["id"] == "gpu")
    assert gpu["holder"] is None and gpu["autoHeld"] is False
    internal = store.load_swarm(sid, normalize=False)
    assert internal is not None
    assert internal["workers"]["knox"]["gpuSticky"] is False


def test_steer_interrupts_working_worker_and_delivers_message(tmp_path: Path):
    store = SwarmStore(tmp_path / "swarm")
    launched: list[tuple[str, str]] = []

    def fake_launcher(swarm_id: str, worker_name: str, prompt: str, payload: dict) -> int:
        launched.append((worker_name, prompt))
        return os.getpid()

    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=fake_launcher)
    sid = mgr.active_swarm_id
    mgr.add(name="knox", brief="GPU lane")
    # Simulate the worker's in-flight dsh process (separate process group).
    dummy = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True
    )
    (store.logs_dir / sid).mkdir(parents=True, exist_ok=True)
    (store.logs_dir / sid / "knox.dsh.pid").write_text(str(dummy.pid), encoding="utf-8")
    launched.clear()
    try:
        res = mgr.steer(
            "knox",
            message="@knox [steer] stop sleeping; read the tutor",
            channel="main",
            wait_s=0.5,
        )
        assert res["interrupted"] is True
        assert res["queued"] == ["knox"]
        dummy.wait(timeout=5)
        pending = {m["name"]: m for m in mgr.status()["members"]}["knox"]["pendingWake"]
        assert pending is not None and pending.get("reason")

        # The runner finishes the steered turn: the queued message is injected
        # immediately, the worker is not marked failed and no failure is logged.
        launched.clear()
        out = mgr.finish_worker_turn(
            swarm_id=sid,
            worker_name="knox",
            result={"ok": False, "error": "dsh exited with code -15", "telemetry": {}},
            incoming_hop=0,
        )
        assert out["ok"] is False
        assert len(launched) == 1 and launched[0][0] == "knox"
        assert "stop sleeping; read the tutor" in launched[0][1]
        internal = store.load_swarm(sid, normalize=False)
        assert internal is not None
        w = internal["workers"]["knox"]
        assert w["lastError"] is None and w["state"] == "working"
        assert w["steerRequested"] is None if "steerRequested" in w else True
        assert not (store.logs_dir / sid / "failures.jsonl").exists()
        assert any(
            p["from"] == "knox" and "(steered:" in p["text"]
            for p in mgr.read_board(since=0, channel="*")["posts"]
        )

        # Steer on an idle worker is just a normal wake (no interruption).
        mgr.finish_worker_turn(
            swarm_id=sid,
            worker_name="knox",
            result={"ok": True, "telemetry": {"sessionId": "s1", "finalText": "done"}},
            incoming_hop=0,
        )
        launched.clear()
        idle = mgr.steer("knox", message="@knox hello", channel="main")
        assert idle["interrupted"] is False and idle["woken"] == ["knox"]
        assert len(launched) == 1
    finally:
        if dummy.poll() is None:
            dummy.kill()


def test_steer_cooldown_skips_second_interrupt(tmp_path: Path):
    store = SwarmStore(tmp_path / "swarm")
    launched: list[str] = []

    def fake_launcher(swarm_id: str, worker_name: str, prompt: str, payload: dict) -> int:
        launched.append(worker_name)
        return os.getpid()

    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=fake_launcher)
    sid = mgr.active_swarm_id
    mgr.add(name="knox", brief="GPU lane")
    (store.logs_dir / sid).mkdir(parents=True, exist_ok=True)
    d1 = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
    d2 = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
    pid_file = store.logs_dir / sid / "knox.dsh.pid"
    try:
        pid_file.write_text(str(d1.pid), encoding="utf-8")
        first = mgr.steer("knox", message="@knox first steer", channel="main", wait_s=0.3)
        assert first["interrupted"] is True and first["skipped"] is False
        # Second steer within the cooldown must not kill the new turn again.
        pid_file.write_text(str(d2.pid), encoding="utf-8")
        second = mgr.steer("knox", message="@knox second steer", channel="main", wait_s=0.3)
        assert second["interrupted"] is False and second["skipped"] is True
        assert second["reason"] == "recent-steer"
        time.sleep(0.2)
        assert d2.poll() is None  # not killed
        d1.wait(timeout=5)
        # First steer finishes as a normal (steered) boundary.
        launched.clear()
        out = mgr.finish_worker_turn(
            swarm_id=sid,
            worker_name="knox",
            result={"ok": False, "error": "dsh exited with code -15", "telemetry": {}},
            incoming_hop=0,
        )
        assert out["ok"] is False and launched and launched[0] == "knox"
    finally:
        for d in (d1, d2):
            if d.poll() is None:
                d.kill()


def test_steered_dsh_shutdown_artifact_is_filtered(tmp_path: Path):
    fake = tmp_path / "fake_shutdown_dsh.py"
    fake.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "sys.stderr.write('dsh: session \"ses-x\": flush on a closed handle\\n')\n"
        "sys.stderr.flush()\n"
        "print(json.dumps({'type': 'error', 'message': 'session \"ses-x\": flush on a closed handle'}))\n"
        "print(json.dumps({'type': 'final', 'sessionId': 'ses-x', 'reason': {'kind': 'completed'}, 'text': 'ok'}))\n",
        encoding="utf-8",
    )
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    log_path = tmp_path / "ev.jsonl"
    res = run_dsh_turn(
        dsh_bin=str(fake),
        cwd=tmp_path,
        prompt="hi",
        log_path=log_path,
        turn_timeout_s=5.0,
        idle_timeout_s=2.0,
    )
    assert res["ok"] is True
    assert "closed handle" not in log_path.read_text(encoding="utf-8")
    assert "closed handle" not in (res["telemetry"].get("stderr") or "")


def test_tick_wakes_watcher_and_skips_busy(tmp_path: Path):
    store = SwarmStore(tmp_path / "swarm")
    launched: list[str] = []

    def fake_launcher(swarm_id: str, worker_name: str, prompt: str, payload: dict) -> int:
        launched.append(worker_name)
        return os.getpid()

    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=fake_launcher)
    sid = mgr.active_swarm_id
    mgr.add(name="sentinel", brief="watch the room", role="Watcher")
    before = len(launched)
    busy = mgr.tick("sentinel", channel="main")
    assert busy["skipped"] is True and busy["woken"] == [] and len(launched) == before

    mgr.finish_worker_turn(
        swarm_id=sid,
        worker_name="sentinel",
        result={"ok": True, "telemetry": {"sessionId": "s1", "finalText": "no issues"}},
        incoming_hop=0,
    )
    launched.clear()
    woke = mgr.tick("sentinel", channel="main")
    assert woke["skipped"] is False and woke["woken"] == ["sentinel"] and launched == ["sentinel"]
    posts = mgr.read_board(since=0, channel="*")["posts"]
    assert any(
        p["from"] == "coordinator" and p["text"].startswith("@sentinel [tick]")
        for p in posts
    )
    with pytest.raises(ValueError):
        mgr.tick("nobody")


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
    tel = create_dsh_telemetry({})
    apply_json_event(tel, {"type": "status", "phase": "turn_start", "turn": 1}, now_ms=1000)
    apply_json_event(tel, {"type": "thinking", "text": "reasoning"}, now_ms=1400)
    # No invented timing: without DSH session stats, TTFT/tok/s stay unset.
    assert tel["ttftMs"] is None and tel["tokPerSec"] is None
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
    assert tel["tokPerSec"] is None
    assert tel["usage"]["cacheReadTokens"] == 80

    sleeper = tmp_path / "fake_sleep_dsh.py"
    sleeper.write_text("#!/usr/bin/env python3\nimport time\ntime.sleep(10)\n", encoding="utf-8")
    sleeper.chmod(sleeper.stat().st_mode | stat.S_IEXEC)

    res = run_dsh_turn(
        dsh_bin=str(sleeper),
        cwd=tmp_path,
        prompt="hi",
        log_path=tmp_path / "sleep.jsonl",
        turn_timeout_s=1.0,
        idle_timeout_s=0.35,
    )
    assert res["ok"] is False
    assert res["timedOut"] is True
    # JSON mode ignores no-output idle kills; the turn timeout remains bounded.
    assert "turn timeout" in (res["error"] or "")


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

        # A fake dsh writes no DSH session log; the board must not invent metrics.
        members = {m["name"]: m for m in mgr.status()["members"]}
        assert members["alpha"]["ttftMs"] is None
        assert members["alpha"]["tokPerSec"] is None
        assert members["beta"]["turnCount"] >= 2

        # Runner stdout/stderr and every prompt must be retained for later diagnosis.
        beta_logs = mgr.logs("beta")
        assert Path(beta_logs["runnerLogPath"]).is_file()
        assert Path(beta_logs["promptsLogPath"]).is_file()
        assert Path(beta_logs["logPath"]).is_file()
        prompts = Path(beta_logs["promptsLogPath"]).read_text(encoding="utf-8")
        assert "Stand ready for alpha" in prompts
    finally:
        mgr.kill("all")
        time.sleep(0.05)


def _launcher_recording(launched: list[str]):
    def fake_launcher(swarm_id: str, worker_name: str, prompt: str, payload: dict) -> int:
        launched.append(worker_name)
        return os.getpid()

    return fake_launcher


def test_standby_is_out_of_band_and_wakes_nobody(tmp_path: Path):
    store = SwarmStore(tmp_path / "swarm")
    launched: list[str] = []
    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=_launcher_recording(launched))
    sid = mgr.active_swarm_id
    mgr.add(name="knox", brief="Own A")
    mgr.add(name="sentinel", brief="Watch")
    # Finish both initial turns with explicit standby notes.
    launched.clear()
    out = mgr.finish_worker_turn(
        swarm_id=sid,
        worker_name="knox",
        result={"ok": True, "telemetry": {"sessionId": "s1", "finalText": "[STANDBY] waiting for @sentinel receipts"}},
        incoming_hop=0,
    )
    out2 = mgr.finish_worker_turn(
        swarm_id=sid,
        worker_name="sentinel",
        result={"ok": True, "telemetry": {"sessionId": "s2", "finalText": "[STANDBY] all healthy"}},
        incoming_hop=0,
    )
    # No board posts and no peer wakes from standby: sentinel's @mention was not resolved.
    assert out["post"] is None and out2["post"] is None
    assert out["woken"] == [] and out2["woken"] == []
    assert launched == []
    swarm = store.load_swarm(sid, normalize=False)
    assert swarm is not None
    assert swarm["workers"]["knox"]["standby"]["note"] == "waiting for @sentinel receipts"
    assert swarm["workers"]["sentinel"]["standby"]["note"] == "all healthy"
    assert swarm["workers"]["sentinel"].get("pendingWake") is None
    assert not any(p["text"].startswith("[STANDBY]") for p in swarm["board"]["posts"])
    status = mgr.status()
    by_name = {m["name"]: m for m in status["members"]}
    assert by_name["knox"]["standby"]["note"] == "waiting for @sentinel receipts"

    # A worker CLI-style standby post is also out-of-band (no post, no mention wake).
    head_before = swarm["board"]["headSeq"]
    res = mgr.post_message(text="Standing by for @knox receipt", from_name="sentinel", channel="main")
    assert res["post"] is None and res["standby"] is True and res["woken"] == []
    swarm = store.load_swarm(sid, normalize=False)
    assert swarm["board"]["headSeq"] == head_before
    assert swarm["workers"]["knox"].get("pendingWake") is None

    # A real wake clears the standby note and launches the worker.
    launched.clear()
    woke = mgr.post_message(text="@knox new work", from_name="coordinator", channel="main")
    assert woke["woken"] == ["knox"] and launched == ["knox"]
    assert mgr.status()["members"][0]["name"]  # status still renders
    swarm = store.load_swarm(sid, normalize=False)
    assert swarm["workers"]["knox"]["standby"] is None


def test_info_only_receipt_does_not_wake_mentions(tmp_path: Path):
    store = SwarmStore(tmp_path / "swarm")
    launched: list[str] = []
    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=_launcher_recording(launched))
    sid = mgr.active_swarm_id
    mgr.add(name="knox", brief="Own A")
    mgr.add(name="sentinel", brief="Watch")
    for name in ("knox", "sentinel"):
        mgr.finish_worker_turn(
            swarm_id=sid,
            worker_name=name,
            result={"ok": True, "telemetry": {"sessionId": f"s-{name}", "finalText": "done"}},
            incoming_hop=0,
        )
    launched.clear()
    # Informational receipt with an @mention: posted, but does NOT wake knox.
    res = mgr.post_message(
        text="Steered @knox with a bounded check.",
        from_name="sentinel",
        channel="main",
    )
    assert res["post"] is not None
    assert res["woken"] == [] and res["queued"] == []
    assert launched == []
    assert store.load_swarm(sid, normalize=False)["workers"]["knox"].get("pendingWake") is None

    # ...but a status that actually asks for action still wakes (directive guard).
    res2 = mgr.post_message(
        text="Status: @knox please re-run row 3.",
        from_name="sentinel",
        channel="main",
    )
    assert res2["woken"] == ["knox"] and launched == ["knox"]
    mgr.finish_worker_turn(
        swarm_id=sid,
        worker_name="knox",
        result={"ok": True, "telemetry": {"sessionId": "s-knox", "finalText": "done"}},
        incoming_hop=0,
    )
    launched.clear()

    # A real tutor post with @mention still wakes the worker.
    res3 = mgr.post_message(
        text="@knox [sentinel][tutor] Row 3 is stale, re-run it.",
        from_name="sentinel",
        channel="main",
    )
    assert res3["woken"] == ["knox"] and launched == ["knox"]


def test_ticker_is_change_gated(tmp_path: Path):
    store = SwarmStore(tmp_path / "swarm")
    launched: list[str] = []
    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=_launcher_recording(launched))
    sid = mgr.active_swarm_id
    mgr.add(name="knox", brief="Own A")
    mgr.add(name="sentinel", brief="Watch")
    mgr.finish_worker_turn(
        swarm_id=sid,
        worker_name="knox",
        result={"ok": True, "telemetry": {"sessionId": "s1", "finalText": "done"}},
        incoming_hop=0,
    )
    mgr.finish_worker_turn(
        swarm_id=sid,
        worker_name="sentinel",
        result={"ok": True, "telemetry": {"sessionId": "s2", "finalText": "[STANDBY] healthy"}},
        incoming_hop=0,
    )
    launched.clear()
    first = mgr.tick("sentinel", channel="main")
    assert first["skipped"] is False and launched == ["sentinel"]
    mgr.finish_worker_turn(
        swarm_id=sid,
        worker_name="sentinel",
        result={"ok": True, "telemetry": {"sessionId": "s2", "finalText": "[STANDBY] healthy"}},
        incoming_hop=0,
    )
    launched.clear()
    # Nothing changed, and the watcher's own standby/tick posts are excluded: no DSH turn.
    second = mgr.tick("sentinel", channel="main")
    assert second["skipped"] is True and second["reason"] == "unchanged"
    assert launched == []

    # A real room change wakes the watcher again.
    mgr.post_message(text="knox [progress] row 2 rc=0", from_name="knox", channel="main")
    launched.clear()
    third = mgr.tick("sentinel", channel="main")
    assert third["skipped"] is False and launched == ["sentinel"]
    mgr.finish_worker_turn(
        swarm_id=sid,
        worker_name="sentinel",
        result={"ok": True, "telemetry": {"sessionId": "s2", "finalText": "[STANDBY] healthy"}},
        incoming_hop=0,
    )
    launched.clear()
    # --always opts out of gating.
    forced = mgr.tick("sentinel", channel="main", only_on_change=False)
    assert forced["skipped"] is False and launched == ["sentinel"]


def test_rotate_session_detaches_session_and_resets_context(tmp_path: Path):
    store = SwarmStore(tmp_path / "swarm")
    launched: list[tuple[str, str]] = []

    def fake_launcher(swarm_id: str, worker_name: str, prompt: str, payload: dict) -> int:
        launched.append((worker_name, prompt))
        return os.getpid()

    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=fake_launcher)
    sid = mgr.active_swarm_id
    mgr.add(name="sentinel", brief="Watch the room", role="Watcher")
    mgr.finish_worker_turn(
        swarm_id=sid,
        worker_name="sentinel",
        result={"ok": True, "telemetry": {"sessionId": "old-session", "finalText": "[STANDBY] healthy", "step": 5}},
        incoming_hop=0,
    )
    rotated = mgr.rotate_session("sentinel")
    assert rotated["previousSessionId"] == "old-session"
    swarm = store.load_swarm(sid, normalize=False)
    worker = swarm["workers"]["sentinel"]
    assert worker["sessionId"] is None and worker["initialized"] is False
    assert worker["stepCount"] == 0 and worker["standby"] is None
    # Next wake uses the initial brief prompt and launches a fresh session.
    launched.clear()
    res = mgr.post_message(text="@sentinel [tick] check", from_name="coordinator", channel="main")
    assert res["woken"] == ["sentinel"]
    assert [name for name, _ in launched] == ["sentinel"]
    # Fresh session => full initial prompt (role/brief), not a bare wake prompt.
    assert "<swarm_wake>" not in launched[0][1]
    assert "Watch the room" in launched[0][1]
    # Rotating a working worker is refused.
    mgr.add(name="knox", brief="Own A")
    with pytest.raises(ValueError):
        mgr.rotate_session("knox")


def test_wake_digest_includes_ambient_room_posts_once(tmp_path: Path):
    store = SwarmStore(tmp_path / "swarm")
    launched: list[tuple[str, str]] = []

    def fake_launcher(swarm_id: str, worker_name: str, prompt: str, payload: dict) -> int:
        launched.append((worker_name, prompt))
        return os.getpid()

    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=fake_launcher)
    sid = mgr.active_swarm_id
    mgr.add(name="w1", brief="Own A")
    mgr.add(name="w2", brief="Own B")
    for name in ("w1", "w2"):
        mgr.finish_worker_turn(
            swarm_id=sid,
            worker_name=name,
            result={"ok": True, "telemetry": {"sessionId": f"s-{name}", "finalText": "done"}},
            incoming_hop=0,
        )
    launched.clear()

    # Untagged post: nobody is woken, but it is on the board for the next digest.
    r = mgr.post_message(text="ambient note from w1 about the break", from_name="w1", channel="main")
    assert r["woken"] == [] and r["queued"] == []
    assert launched == []

    # A directed mention wakes w2 only; its prompt carries the ambient post.
    r2 = mgr.post_message(text="@w2 please review the untagged note", from_name="coordinator", channel="main")
    assert r2["woken"] == ["w2"]
    w2_prompt = launched[-1][1]
    directed_part, _, ambient_part = w2_prompt.partition("[Ambient room posts")
    assert "please review the untagged note" in directed_part
    assert "ambient note from w1 about the break" in ambient_part
    # Untagged ambient for w1 did not wake w1; w2's own posts never appear ambient.
    assert launched[-1][0] == "w2" and len(launched) == 1
    assert "done" not in ambient_part.split("#")[-1][:80]

    # While w2 is working, w1 posts another untagged note. A normal finish must
    # NOT mark it seen: it stays unread and appears as ambient on w2's next wake.
    mgr.post_message(text="second ambient note while w2 works", from_name="w1", channel="main")
    mgr.finish_worker_turn(
        swarm_id=sid,
        worker_name="w2",
        result={"ok": True, "telemetry": {"sessionId": "s-w2", "finalText": "done w2"}},
        incoming_hop=0,
    )
    swarm = store.load_swarm(sid, normalize=False)
    w2 = swarm["workers"]["w2"]
    amb2 = next(p for p in swarm["board"]["posts"] if "second ambient note while w2 works" in p["text"])
    assert int(w2["lastSeenSeq"]) < amb2["seq"]

    launched.clear()
    r3 = mgr.post_message(text="@w2 follow-up", from_name="coordinator", channel="main")
    assert r3["woken"] == ["w2"]
    w2_prompt2 = launched[-1][1]
    directed2, _, ambient2 = w2_prompt2.partition("[Ambient room posts")
    assert "follow-up" in directed2
    assert "second ambient note while w2 works" in ambient2
    assert "ambient note from w1 about the break" not in ambient2
    mgr.finish_worker_turn(
        swarm_id=sid,
        worker_name="w2",
        result={"ok": True, "telemetry": {"sessionId": "s-w2", "finalText": "done follow-up"}},
        incoming_hop=0,
    )

    # Coordinator tick/timer control posts are excluded from ambient digests.
    mgr.add(name="sentinel", brief="Watch the room")
    mgr.finish_worker_turn(
        swarm_id=sid,
        worker_name="sentinel",
        result={"ok": True, "telemetry": {"sessionId": "s-sentinel", "finalText": "watcher ready"}},
        incoming_hop=0,
    )
    launched.clear()
    first_tick = mgr.tick("sentinel", channel="main")
    assert first_tick["skipped"] is False
    tick_prompt = launched[-1][1]
    assert "@sentinel [tick]" in tick_prompt
    # A worker wake does not inherit the watcher's tick control post as ambient.
    mgr.finish_worker_turn(
        swarm_id=sid,
        worker_name="w1",
        result={"ok": True, "telemetry": {"sessionId": "s-w1", "finalText": "done w1 again"}},
        incoming_hop=0,
    )
    launched.clear()
    mgr.post_message(text="@w2 after tick", from_name="coordinator", channel="main")
    after_tick = launched[-1][1]
    assert "[tick]" not in after_tick.partition("[Ambient room posts")[2]


def test_self_scheduled_wake_in_wakes_the_idle_worker(tmp_path: Path):
    """Regression: a worker scheduling its own wake-in must actually be woken.

    Timer fire posts used to be authored with the timer's createdBy (the worker
    itself), and post_message excludes the author from mention targets, so idle
    self-scheduled timers fired with woken=[]/queued=[] and started no turn.
    """
    store = SwarmStore(tmp_path / "swarm")
    launched: list[tuple[str, str]] = []

    def fake_launcher(swarm_id: str, worker_name: str, prompt: str, payload: dict) -> int:
        launched.append((worker_name, prompt))
        return os.getpid()

    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=fake_launcher)
    sid = mgr.active_swarm_id
    mgr.add(name="knox", brief="GPU lane")
    # Finish the initial turn so knox is idle (waiting), like the live failure.
    mgr.finish_worker_turn(
        swarm_id=sid,
        worker_name="knox",
        result={"ok": True, "telemetry": {"sessionId": "s-knox", "finalText": "done"}},
        incoming_hop=0,
    )
    launched.clear()
    timer = mgr.schedule_wake("knox", 30, message="check queue progress", channel="main", from_name="knox")
    due = datetime.fromisoformat(timer["dueAt"].replace("Z", "+00:00"))
    fired = mgr.dispatch_timers(now=due + timedelta(seconds=1))
    res = fired["results"][0]
    assert res["woken"] == ["knox"] and res["queued"] == []
    assert [name for name, _ in launched] == ["knox"]
    assert "check queue progress" in launched[0][1]
    assert "@knox [timer] check queue progress" in launched[0][1]
    posts = mgr.read_board(since=0, channel="*")["posts"]
    timer_post = next(p for p in posts if p["text"].startswith("@knox [timer] check queue progress"))
    assert timer_post["from"] == "coordinator"


def test_timer_fire_does_not_cross_wake_other_mentions(tmp_path: Path):
    """Watchdog timer text like 'ping @knox if needed' must not wake knox."""
    store = SwarmStore(tmp_path / "swarm")
    launched: list[str] = []

    def fake_launcher(swarm_id: str, worker_name: str, prompt: str, payload: dict) -> int:
        launched.append(worker_name)
        return os.getpid()

    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=fake_launcher)
    sid = mgr.active_swarm_id
    mgr.add(name="knox", brief="GPU lane")
    mgr.add(name="sentinel", brief="Watcher")
    for name in ("knox", "sentinel"):
        mgr.finish_worker_turn(
            swarm_id=sid,
            worker_name=name,
            result={"ok": True, "telemetry": {"sessionId": f"s-{name}", "finalText": "done"}},
            incoming_hop=0,
        )
    launched.clear()
    timer = mgr.schedule_wake(
        "sentinel",
        30,
        message="verify timer for @knox; ping @knox if needed; @all",
        channel="main",
        from_name="sentinel",
    )
    due = datetime.fromisoformat(timer["dueAt"].replace("Z", "+00:00"))
    fired = mgr.dispatch_timers(now=due + timedelta(seconds=1))
    res = fired["results"][0]
    assert res["woken"] == ["sentinel"] and res["queued"] == []
    assert launched == ["sentinel"]
    posts = mgr.read_board(since=0, channel="*")["posts"]
    timer_post = next(p for p in posts if "[timer]" in p["text"] and "verify timer" in p["text"])
    assert timer_post["mentions"]["users"] == ["sentinel"]
    assert timer_post["mentions"]["all"] is False
    assert "@knox" not in timer_post["text"] and "@all" not in timer_post["text"]
    assert "knox" in timer_post["text"]
    assert store.load_swarm(sid, normalize=False)["workers"]["knox"].get("pendingWake") is None


def test_worker_turn_wake_defers_to_launch_queue_and_ticker_drains(tmp_path: Path, monkeypatch):
    """A peer wake posted from inside a worker turn must not spawn in that scope.

    The runner is queued in swarm['launchQueue'] and spawned by the ticker's
    dispatch_pending_launches() outside the triggering DSH sandbox.
    """
    store = SwarmStore(tmp_path / "swarm")
    launched: list[tuple[str, str]] = []

    def fake_launcher(swarm_id: str, worker_name: str, prompt: str, payload: dict) -> int:
        launched.append((worker_name, prompt))
        return os.getpid()

    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=fake_launcher)
    sid = mgr.active_swarm_id
    mgr.add(name="w1", brief="Own A")
    mgr.add(name="w2", brief="Own B")
    for name in ("w1", "w2"):
        mgr.finish_worker_turn(
            swarm_id=sid,
            worker_name=name,
            result={"ok": True, "telemetry": {"sessionId": f"s-{name}", "finalText": "done"}},
            incoming_hop=0,
        )
    launched.clear()

    # Ticker drain spawns a detached runner; stub that spawn for the test.
    import swarm.manager as manager_mod

    def fake_detached_spawn(home_dir, swarm_id, worker_name, run_id):
        launched.append((worker_name, run_id))
        return os.getpid()

    monkeypatch.setattr(manager_mod, "spawn_detached_runner", fake_detached_spawn)
    monkeypatch.setenv("SWARM_IN_WORKER_TURN", "1")
    mgr.post_message(text="@w2 wake from a mid-turn post", from_name="w1", channel="main")
    # No runner spawned inside the worker turn; queued for the ticker instead.
    assert launched == []
    swarm = store.load_swarm(sid, normalize=False)
    q = swarm["launchQueue"]
    assert len(q) == 1 and q[0]["worker"] == "w2"
    w2 = swarm["workers"]["w2"]
    assert w2["state"] == "working" and w2["runnerPid"] is None and w2["launchQueuedAt"]
    assert store.read_run_payload(q[0]["runId"]) is not None

    # A status/watch read must not normalize the queued worker to stopped.
    probe = store.load_swarm(sid, normalize=False)
    normalize_stale_workers(probe)
    assert probe["workers"]["w2"]["state"] == "working"

    # A worker-turn caller cannot drain its own queue.
    assert mgr.dispatch_pending_launches().get("deferred") is True
    assert launched == []

    # Ticker context (no marker) drains it and spawns the runner.
    monkeypatch.delenv("SWARM_IN_WORKER_TURN")
    out = mgr.dispatch_pending_launches()
    assert out["launched"] == [{"worker": "w2", "runId": q[0]["runId"], "pid": os.getpid()}]
    assert launched == [("w2", q[0]["runId"])]
    swarm = store.load_swarm(sid, normalize=False)
    w2 = swarm["workers"]["w2"]
    assert w2["runnerPid"] == os.getpid() and w2["launchQueuedAt"] is None
    assert swarm.get("launchQueue") == []


def test_add_posts_short_welcome_and_keeps_initial_prompt_operator_only(tmp_path: Path):
    """Adding an agent must not publish its full initial prompt to the board.

    The room gets a short system welcome post; the full prompt is stored
    operator-side and never enters board posts or peers' wake packets.
    """
    store = SwarmStore(tmp_path / "swarm")
    launched: list[tuple[str, str]] = []

    def fake_launcher(swarm_id: str, worker_name: str, prompt: str, payload: dict) -> int:
        launched.append((worker_name, prompt))
        return os.getpid()

    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=fake_launcher)
    sid = mgr.active_swarm_id
    mgr.add(name="w1", brief="existing lane", role="Existing")
    mgr.finish_worker_turn(
        swarm_id=sid,
        worker_name="w1",
        result={"ok": True, "telemetry": {"sessionId": "s-w1", "finalText": "done"}},
        incoming_hop=0,
    )
    launched.clear()

    added = mgr.add(
        name="guest",
        brief="TOP-SECRET BRIEF: implement the flux capacitor",
        role="Dirty Guest",
        model="tarka/deepseek-v4.1-flash:low",
    )
    # Only the new guest is launched; the welcome post wakes nobody.
    assert [name for name, _ in launched] == ["guest"]
    sent_prompt = launched[-1][1]
    assert "TOP-SECRET BRIEF" in sent_prompt and "<swarm_worker_protocol>" in sent_prompt

    posts = mgr.read_board(since=0, channel="*")["posts"]
    welcomes = [p for p in posts if p.get("kind") == "welcome" and p.get("welcome", {}).get("worker") == "guest"]
    assert len(welcomes) == 1
    welcome = welcomes[0]
    assert welcome["from"] == "system"
    assert welcome["text"].startswith("Welcome **guest**") and "Dirty Guest" in welcome["text"]
    assert welcome["welcome"]["role"] == "Dirty Guest"
    assert welcome["welcome"]["promptStored"] is True
    # The brief / initial prompt is nowhere in the board feed.
    assert "TOP-SECRET" not in welcome["text"]
    assert "TOP-SECRET" not in str(posts)
    assert "<swarm_worker_protocol>" not in str(posts)

    # Operator-side prompt file holds the exact prompt sent to the worker.
    prompt_file = store.initial_prompt_path(sid, "guest")
    assert prompt_file.is_file()
    stored = prompt_file.read_text(encoding="utf-8")
    assert stored == sent_prompt and "TOP-SECRET BRIEF" in stored
    assert added["added"][0]["welcomeSeq"] == welcome["seq"]
    assert added["added"][0]["initialPromptStored"] is True

    # A peer's next wake sees the public welcome as ambient, never the prompt.
    launched.clear()
    mgr.post_message(text="@w1 say hi to the guest", from_name="coordinator", channel="main")
    assert launched and launched[-1][0] == "w1"
    peer_prompt = launched[-1][1]
    assert "Welcome **guest**" in peer_prompt
    assert "TOP-SECRET" not in peer_prompt
    assert "<swarm_worker_protocol>" not in peer_prompt


def test_new_worker_gets_full_room_history_once_then_only_deltas(tmp_path: Path):
    """New agents get the full prior history once; later wakes are incremental only."""
    store = SwarmStore(tmp_path / "swarm")
    launched: list[tuple[str, str]] = []

    def fake_launcher(swarm_id: str, worker_name: str, prompt: str, payload: dict) -> int:
        launched.append((worker_name, prompt))
        return os.getpid()

    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=fake_launcher)
    sid = mgr.active_swarm_id
    mgr.add(name="w1", brief="Existing lane")
    mgr.finish_worker_turn(
        swarm_id=sid,
        worker_name="w1",
        result={"ok": True, "telemetry": {"sessionId": "s-w1", "finalText": "done start"}},
        incoming_hop=0,
    )
    # Old milestone + old long detail + chatter + recent long post.
    # Every post stays represented: recent/milestones full, older ones indexed.
    mgr.post_message(text="HISTORY-MILESTONE: @coordinator [done] old receipt", from_name="w1", channel="main")
    old_detail = "OLDDETAIL-" + ("y" * 500) + "-OLDEND"
    mgr.post_message(text=old_detail, from_name="w1", channel="main")
    for i in range(12):
        mgr.post_message(text=f"CHAT-{i:02d}", from_name="w1", channel="main")
    long_detail = "RECENTDETAIL-" + ("x" * 700) + "-RECENTEND"
    mgr.post_message(text=long_detail, from_name="w1", channel="main")

    launched.clear()
    mgr.add(name="w2", brief="New lane")
    # The welcome post does not wake w1.
    assert [name for name, _ in launched] == ["w2"]
    initial = launched[-1][1]
    assert "<room_history>" in initial and "One-time onboarding map" in initial
    assert "[Recent posts" in initial and "[Key milestone" in initial and "[Complete post index" in initial
    assert "HISTORY-MILESTONE" in initial  # old milestone kept in full
    assert "CHAT-00" in initial and "CHAT-11" in initial  # older chatter in index, recent chatter full
    assert long_detail in initial and "RECENTEND" in initial  # recent long post kept in full
    assert "OLDDETAIL" in initial and "OLDEND" not in initial  # old long post represented by headline only
    assert "swarm read --since" in initial and "do not re-read the whole board" in initial
    assert "ASSIGNMENT:" in initial and "New lane" in initial

    # After onboarding, the next wake carries only new posts — no digest re-dump.
    mgr.finish_worker_turn(
        swarm_id=sid,
        worker_name="w2",
        result={"ok": True, "telemetry": {"sessionId": "s-w2", "finalText": "done w2"}},
        incoming_hop=0,
    )
    launched.clear()
    mgr.post_message(text="@w2 first real task", from_name="coordinator", channel="main")
    wake = launched[-1][1]
    assert "<room_history>" not in wake and "One-time onboarding digest" not in wake
    assert "first real task" in wake
    assert "CHAT-11" not in wake


def test_worker_dispatch_grants_writable_live_pack(tmp_path: Path):
    """Default room agents dispatch with full access and can write the live pack.

    Default permission mode is now DSH danger-full-access (operator #1046);
    the add-dir helper still grants the live pack root for explicit
    workspace-write workers so a room-update owner can apply + reload itself.
    """
    add_dirs = build_worker_add_dirs(
        worker={"managedWorktree": False},
        board_home=tmp_path / "swarm",
        dsh_home=tmp_path / "dsh",
    )
    assert str(PACK.resolve()) in add_dirs
    assert str((tmp_path / "swarm").resolve()) in add_dirs

    mgr = SwarmManager(SwarmStore(tmp_path / "swarm2"), dsh_home=tmp_path / "no-dsh")
    mgr.add(name="roomlead", brief="room lead")
    internal = SwarmStore(tmp_path / "swarm2").load_swarm(mgr.active_swarm_id, normalize=False)
    assert internal["workers"]["roomlead"]["permissionMode"] == "danger-full-access"
