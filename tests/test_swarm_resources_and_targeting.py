"""Tests for strict @tag targeted delivery, brainstorming prompts, and Compute Board."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parent.parent
TOOLS = PACK / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from swarm.board import (
    append_post,
    create_board_state,
    create_channel,
    is_post_targeted_to_worker,
    parse_resource_directives,
    read_worker_inbox,
)
from swarm.manager import SwarmManager
from swarm.prompts import STATIC_WORKER_PROTOCOL, build_worker_initial_prompt
from swarm.resources import (
    cancel_request,
    create_resource_state,
    define_slot,
    format_resource_board,
    grant_slot,
    list_resources,
    release_all_for_worker,
    release_slot,
    remove_slot,
    request_slot,
)
from swarm.store import SwarmStore
from swarm.watch import _WatchState


def test_strict_targeted_inbox() -> None:
    board = create_board_state()
    create_channel(board, name="kernels", topic="CUDA kernels")
    workers = ["alpha", "beta", "gamma", "shard-1", "shard-2"]

    p1 = append_post(board, from_name="alpha", channel="main", text="@beta check tile?", worker_names=workers)
    p2 = append_post(board, from_name="alpha", channel="main", text="untagged status note", worker_names=workers)
    p3 = append_post(board, from_name="alpha", channel="kernels", text="@#kernels compare #1", worker_names=workers)
    p4 = append_post(board, from_name="alpha", channel="main", text="@shard sync", worker_names=workers)
    p5 = append_post(board, from_name="alpha", channel="main", text="@all freeze", worker_names=workers)

    assert is_post_targeted_to_worker(p1, "beta", []) is True
    assert is_post_targeted_to_worker(p1, "gamma", []) is False
    assert is_post_targeted_to_worker(p1, "alpha", []) is False
    assert is_post_targeted_to_worker(p2, "beta", []) is False
    assert is_post_targeted_to_worker(p3, "gamma", ["kernels"]) is True
    assert is_post_targeted_to_worker(p3, "beta", []) is False
    assert is_post_targeted_to_worker(p4, "shard-1", []) is True
    assert is_post_targeted_to_worker(p4, "shard-2", []) is True
    assert is_post_targeted_to_worker(p4, "gamma", []) is False
    assert is_post_targeted_to_worker(p5, "gamma", []) is True

    beta_inbox = read_worker_inbox(board, since=0, worker_name="beta", worker_channels=[])
    assert [p["seq"] for p in beta_inbox["posts"]] == [p1["seq"], p5["seq"]]

    gamma_inbox = read_worker_inbox(board, since=0, worker_name="gamma", worker_channels=["kernels"])
    assert [p["seq"] for p in gamma_inbox["posts"]] == [p3["seq"], p5["seq"]]


def test_parse_resource_directives() -> None:
    text = "\n".join(
        [
            "[REQ:gpu] (high) run nsys trace",
            "[REQ:cpu] compile wheel",
            "[RELEASE:gpu-0]",
            "[CANCEL:cpu]",
        ]
    )
    assert parse_resource_directives(text) == [
        {"op": "request", "slot": "gpu", "priority": "high", "task": "run nsys trace"},
        {"op": "request", "slot": "cpu", "priority": "normal", "task": "compile wheel"},
        {"op": "release", "slot": "gpu-0"},
        {"op": "cancel", "slot": "cpu"},
    ]


def test_resource_lifecycle() -> None:
    res = create_resource_state()
    define_slot(res, slot="gpu-0", kind="gpu", label="T4 #0")

    r1 = request_slot(res, slot="gpu-0", worker="w1", task="low job", priority="low")
    r2 = request_slot(res, slot="gpu-0", worker="w2", task="normal job", priority="normal")
    r3 = request_slot(res, slot="gpu-0", worker="w3", task="urgent", priority="high", eta_sec=120)
    assert r1["status"] == "queued"
    assert r2["status"] == "queued"
    assert r3["position"] == 1
    assert [q["worker"] for q in res["slots"]["gpu-0"]["queue"]] == ["w3", "w2", "w1"]

    g = grant_slot(res, slot="gpu-0", worker="w3")
    assert g["granted"] is True
    assert g["slot"]["holder"] == "w3"
    assert g["slot"]["task"] == "urgent"
    with pytest.raises(ValueError, match="currently held by"):
        grant_slot(res, slot="gpu-0", worker="w2")

    with pytest.raises(ValueError, match="held by"):
        release_slot(res, slot="gpu-0", worker="w2")
    rel = release_slot(res, slot="gpu-0", worker="w3", handoff=True)
    assert rel["released"] is True
    assert rel["nextGranted"] == "w2"
    assert res["slots"]["gpu-0"]["holder"] == "w2"

    with pytest.raises(ValueError, match="currently held by"):
        remove_slot(res, slot="gpu-0")
    cancel_request(res, slot="gpu-0", worker="w1")
    assert res["slots"]["gpu-0"]["queue"] == []

    rel_all = release_all_for_worker(res, "w2")
    assert rel_all["releasedSlots"] == ["gpu-0"]
    assert remove_slot(res, slot="gpu-0") == {"removed": "gpu-0"}
    assert "gpu [GPU]: FREE" in format_resource_board(res)
    assert len(list_resources(res)) == 2


def test_prompts_keep_static_prefix_and_inject_roster_and_resources() -> None:
    p1 = build_worker_initial_prompt(
        worker_name="alpha",
        role="Author",
        brief="Build A",
        workspace_path="/repo",
        workspace_mode="inherit",
        roster=[{"name": "beta", "role": "Verifier", "state": "waiting", "channels": ["main"]}],
        resource_summary="- gpu [GPU]: HELD by @beta (10s) — nsys",
    )
    p2 = build_worker_initial_prompt(
        worker_name="beta",
        role="Verifier",
        brief="Verify A",
        workspace_path="/repo",
        workspace_mode="inherit",
        roster=[{"name": "alpha", "role": "Author", "state": "working", "channels": ["main"]}],
        resource_summary="- gpu [GPU]: HELD by @beta (10s) — nsys",
    )
    assert p1.startswith(STATIC_WORKER_PROTOCOL)
    assert p2.startswith(STATIC_WORKER_PROTOCOL)
    assert "<swarm_roster>" in p1 and "@beta [waiting] — Verifier" in p1
    assert "<resource_board>" in p1 and "HELD by @beta" in p1


def test_manager_targeted_delivery_auto_tags_handoff_and_kill_release(tmp_path: Path) -> None:
    store = SwarmStore(tmp_path / "swarm")
    launched: list[tuple[str, str]] = []

    def fake_launcher(swarm_id: str, worker_name: str, prompt: str, payload: dict) -> int:
        launched.append((worker_name, prompt))
        return 0

    mgr = SwarmManager(store, dsh_home=tmp_path, launcher=fake_launcher)
    sid = mgr.active_swarm_id
    assert sid is not None
    mgr.add(name="w1", brief="Own A", role="Author")
    mgr.add(name="w2", brief="Own B", role="Reviewer")
    mgr.add(name="w3", brief="Own C", role="Observer")

    # Finish turn 1 for w1 -> @w2 only + [REQ:gpu] (high)
    r1 = mgr.finish_worker_turn(
        swarm_id=sid,
        worker_name="w1",
        result={
            "ok": True,
            "telemetry": {
                "sessionId": "ses-1",
                "finalText": "@w2 should we fuse rmsnorm? [REQ:gpu] (high) run nsys",
            },
        },
        incoming_hop=0,
    )
    assert r1["woken"] == ["w2"]

    # Mark w2 and w3 initialized & waiting
    mgr.finish_worker_turn(
        swarm_id=sid,
        worker_name="w2",
        result={"ok": True, "telemetry": {"sessionId": "ses-2", "finalText": "no tags"}},
        incoming_hop=1,
    )
    mgr.finish_worker_turn(
        swarm_id=sid,
        worker_name="w3",
        result={"ok": True, "telemetry": {"sessionId": "ses-3", "finalText": "no tags"}},
        incoming_hop=0,
    )

    # w1's [REQ:gpu] auto-queued w1 with high priority
    gpu = next(r for r in mgr.resource("list")["resources"] if r["id"] == "gpu")
    assert gpu["queue"][0]["worker"] == "w1"
    assert gpu["queue"][0]["priority"] == "high"

    # Coordinator pings w3 -> w3 must NOT see w1's earlier @w2-only post
    launched.clear()
    mgr.post_message(text="@w3 report status", from_name="coordinator")
    assert len(launched) == 1 and launched[0][0] == "w3"
    assert "should we fuse rmsnorm" not in launched[0][1]
    assert "report status" in launched[0][1]

    # Coordinator still sees ALL posts
    all_posts = mgr.read_board(since=0, channel="*")["posts"]
    assert any("should we fuse rmsnorm" in p["text"] for p in all_posts)

    # Grant gpu to w1, queue w2, release with handoff -> w2 granted & woken
    mgr.resource("grant", slot="gpu", name="w1", task="bench")
    mgr.resource("request", slot="gpu", name="w2", task="verify")
    launched.clear()
    rel = mgr.resource("release", slot="gpu", name="w1", handoff=True)
    assert rel["nextGranted"] == "w2"
    assert rel["woken"] == ["w2"]
    assert launched[0][0] == "w2"
    assert "[resource-granted] gpu" in launched[0][1]

    # Killing w2 auto-releases gpu
    killed = mgr.kill("w2")
    assert killed["killed"][0]["releasedSlots"] == ["gpu"]
    gpu_after = next(r for r in mgr.resource("list")["resources"] if r["id"] == "gpu")
    assert gpu_after["holder"] is None

    # WatchState exposes resources in /api/swarm snapshot
    ws = _WatchState(store)
    snap = ws.get_swarm(sid)
    assert snap is not None
    assert any(r["id"] == "gpu" for r in snap["resources"])


def test_cli_resource_smoke(tmp_path: Path) -> None:
    home = tmp_path / "cli-swarm"
    env = None
    res = subprocess.run(
        [sys.executable, str(PACK / "tools" / "sf.py"), "swarm", "--home", str(home), "resource", "list", "--json"],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    data = json.loads(res.stdout)
    ids = {r["id"] for r in data["resources"]}
    assert {"gpu", "cpu"}.issubset(ids)

    res_def = subprocess.run(
        [
            sys.executable,
            str(PACK / "tools" / "sf.py"),
            "swarm",
            "--home",
            str(home),
            "resource",
            "define",
            "gpu-0",
            "--kind",
            "gpu",
            "--label",
            "T4 #0",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(res_def.stdout)["slot"]["id"] == "gpu-0"
