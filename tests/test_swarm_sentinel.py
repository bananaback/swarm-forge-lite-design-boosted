"""Tests for the stealth sentinel watcher (detectors, tutoring, alerts)."""

from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]
TOOLS = PACK / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from swarm.manager import SwarmManager
from swarm.sentinel import Sentinel, alerts_path
from swarm.store import SwarmStore


def _iso(ts: float) -> str:
    return (
        datetime.fromtimestamp(ts, tz=timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _mgr(tmp_path: Path):
    store = SwarmStore(tmp_path / "swarm")
    launched: list[str] = []

    def fake_launcher(swarm_id: str, worker_name: str, prompt: str, payload: dict) -> int:
        launched.append(worker_name)
        return os.getpid()

    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=fake_launcher)
    return store, mgr, launched


def _sentinel(store, mgr, sid, clock, **overrides):
    options = dict(
        manager=mgr,
        channel="wave15",
        now_fn=lambda: clock[0],
        post_alerts=True,
        cooldown_seconds=60,
        tutor_cooldown_seconds=60,
    )
    options.update(overrides)
    return Sentinel(store, sid, **options)


def _sentinel_posts(mgr):
    return [
        p
        for p in mgr.read_board(since=0, channel="*")["posts"]
        if p.get("from") == "sentinel"
    ]


def test_sentinel_detects_polling_loop_and_tutors_worker(tmp_path: Path) -> None:
    store, mgr, _ = _mgr(tmp_path)
    sid = mgr.active_swarm_id
    mgr.add(name="knox", brief="GPU lane", role="GPU Ops")
    clock = [time.time()]
    sn = _sentinel(
        store,
        mgr,
        sid,
        clock,
        poll_repeat=3,
        poll_window_seconds=600,
        long_command_seconds=1000,
        stall_seconds=1000,
        silence_seconds=1000,
        long_turn_seconds=10000,
        pending_wake_seconds=1000,
        hold_grace_seconds=1000,
    )
    cmd = "sleep 30; KJ='python3 kaggle_jup.py'; $KJ sh 'date -u; ls /tmp/wave15/logs'"
    emitted: list[dict] = []
    for i in range(3):
        mgr.record_worker_progress(
            swarm_id=sid,
            worker_name="knox",
            telemetry={
                "activeTools": {
                    f"c{i}": {
                        "tool": "bash",
                        "task": f"Poll logs {i}",
                        "command": cmd,
                        "gpu": True,
                        "startedAt": _iso(clock[0] - 5),
                    }
                }
            },
        )
        clock[0] += 1
        emitted += sn.step()

    polls = [a for a in emitted if a["kind"] == "polling_loop"]
    assert len(polls) == 1 and polls[0]["tutorSent"] is True
    posts = _sentinel_posts(mgr)
    assert any(
        "[sentinel][warn] polling_loop" in p["text"]
        and "@knox [sentinel][tutor]" in p["text"]
        and "Stop polling" in p["text"]
        for p in posts
    )
    records = [
        json.loads(line)
        for line in alerts_path(store, sid).read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert any(r["kind"] == "polling_loop" and r["tutorSent"] is True for r in records)

    # Cooldown: an immediate re-scan must not duplicate the alert post.
    mgr.record_worker_progress(
        swarm_id=sid,
        worker_name="knox",
        telemetry={
            "activeTools": {
                "c9": {
                    "tool": "bash",
                    "task": "Poll logs",
                    "command": cmd,
                    "gpu": True,
                    "startedAt": _iso(clock[0] - 5),
                }
            }
        },
    )
    clock[0] += 1
    sn.step()
    assert len(_sentinel_posts(mgr)) == len(posts)


def test_sentinel_detects_silent_long_turn_and_stale_gpu_hold(tmp_path: Path) -> None:
    store, mgr, _ = _mgr(tmp_path)
    sid = mgr.active_swarm_id
    mgr.add(name="vera", brief="verify", role="Verify")
    clock = [time.time()]
    sn = _sentinel(
        store,
        mgr,
        sid,
        clock,
        stall_seconds=60,
        silence_seconds=60,
        long_turn_seconds=60,
        long_command_seconds=1000,
        poll_repeat=99,
        hold_grace_seconds=10,
        pending_wake_seconds=1000,
        cooldown_seconds=1,
        tutor_cooldown_seconds=1,
    )
    # Auto-hold GPU, then clear the active command (as if the command ended).
    mgr.record_worker_progress(
        swarm_id=sid,
        worker_name="vera",
        telemetry={
            "activeTools": {
                "c1": {
                    "tool": "bash",
                    "task": "bench",
                    "command": "python3 kaggle_jup.py run",
                    "gpu": True,
                    "startedAt": _iso(clock[0]),
                }
            }
        },
    )
    mgr.record_worker_progress(swarm_id=sid, worker_name="vera", telemetry={"activeTools": {}})
    sn.step()  # prime watchers at t0
    clock[0] += 120
    emitted = sn.step()
    kinds = {a["kind"] for a in emitted}
    assert {"stalled", "silent_worker", "long_turn", "stale_gpu_hold"} <= kinds
    gpu = next(r for r in mgr.resource("list")["resources"] if r["id"] == "gpu")
    assert gpu["holder"] is None and gpu["autoHeld"] is False
    text = " ".join(p["text"] for p in _sentinel_posts(mgr))
    assert "stale_gpu_hold" in text and "auto-released" in text


def test_sentinel_detects_pending_wake_and_worker_down(tmp_path: Path) -> None:
    store, mgr, _ = _mgr(tmp_path)
    sid = mgr.active_swarm_id
    mgr.add(name="dante", brief="draft", role="Draft")
    clock = [time.time()]
    sn = _sentinel(
        store,
        mgr,
        sid,
        clock,
        pending_wake_seconds=60,
        down_grace_seconds=0,
        stall_seconds=10000,
        silence_seconds=10000,
        long_turn_seconds=10000,
        long_command_seconds=10000,
        poll_repeat=99,
        hold_grace_seconds=10000,
        cooldown_seconds=1,
        tutor_cooldown_seconds=1,
    )
    queued = mgr.post_message(text="@dante check this", from_name="coordinator")
    assert queued["queued"] == ["dante"]
    clock[0] += 90
    emitted = sn.step()
    assert any(a["kind"] == "pending_wake" for a in emitted)

    # Failed (rate-limit) turn: worker stops with lastError; on its next scan the
    # sentinel raises an error alert and @-wakes it with the tutor message.
    mgr.finish_worker_turn(
        swarm_id=sid,
        worker_name="dante",
        result={"ok": False, "error": "RATE_LIMIT: 429", "telemetry": {}},
        incoming_hop=0,
    )
    clock[0] += 5
    emitted = sn.step()
    down = [a for a in emitted if a["kind"] == "worker_down"]
    assert down and down[0]["severity"] == "error" and down[0]["tutorSent"] is True
    assert any("[sentinel][alert] worker_down" in p["text"] for p in _sentinel_posts(mgr))


def test_sentinel_detects_gpu_queue_starvation_and_auto_grant(tmp_path: Path) -> None:
    store, mgr, _ = _mgr(tmp_path)
    sid = mgr.active_swarm_id
    mgr.add(name="knox", brief="GPU lane", role="GPU Ops")
    clock = [time.time()]
    sn = _sentinel(
        store,
        mgr,
        sid,
        clock,
        queue_grace_seconds=10,
        auto_grant=True,
        stall_seconds=10000,
        silence_seconds=10000,
        long_turn_seconds=10000,
        long_command_seconds=10000,
        poll_repeat=99,
        hold_grace_seconds=10000,
        cooldown_seconds=1,
        tutor_cooldown_seconds=1,
    )
    mgr.resource("request", slot="gpu", name="knox", task="bench", priority="high")
    sn.step()  # prime queue timer
    clock[0] += 20
    emitted = sn.step()
    assert any(a["kind"] == "gpu_queue_starvation" for a in emitted)
    gpu = next(r for r in mgr.resource("list")["resources"] if r["id"] == "gpu")
    assert gpu["holder"] == "knox" and gpu["autoHeld"] is False
