"""Tests for strict @tag targeted delivery, brainstorming prompts, and Compute Board."""

from __future__ import annotations

import json
import os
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
from swarm.runner import apply_json_event, create_dsh_telemetry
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


def test_apply_json_event_tracks_active_commands_and_gpu() -> None:
    tel = create_dsh_telemetry()
    apply_json_event(
        tel,
        {
            "type": "tool_call",
            "tool": "bash",
            "callId": "c1",
            "input": {
                "description": "Run baseline",
                "command": "KJ=...; python3 kaggle_jup.py sh 'nvidia-smi'",
            },
        },
    )
    assert tel["activeTools"]["c1"]["gpu"] is True
    assert tel["activeTools"]["c1"]["task"] == "Run baseline"
    assert "nvidia-smi" in tel["activeTools"]["c1"]["command"]
    apply_json_event(
        tel,
        {
            "type": "tool_call",
            "tool": "bash",
            "callId": "c2",
            "input": {"description": "Grep kernels", "command": "grep -rn Q4_ src | head"},
        },
    )
    assert tel["activeTools"]["c2"]["gpu"] is False
    apply_json_event(tel, {"type": "tool_call", "tool": "read", "callId": "c3", "input": {"file_path": "x"}})
    assert "c3" not in tel["activeTools"]
    # Local builds/compiles are CPU work; only Kaggle/GPU ops are GPU-kind.
    apply_json_event(
        tel,
        {
            "type": "tool_call",
            "tool": "bash",
            "callId": "c4",
            "input": {"description": "Build bench", "command": "bash optimization/wave15/tests/build_wave15.sh"},
        },
    )
    assert tel["activeTools"]["c4"]["gpu"] is False
    apply_json_event(
        tel,
        {
            "type": "tool_call",
            "tool": "bash",
            "callId": "c5",
            "input": {"description": "Build on Kaggle", "command": "KJ='python3 kaggle_jup.py'; $KJ bg build_oracle 'make -j4'"},
        },
    )
    assert tel["activeTools"]["c5"]["gpu"] is True
    apply_json_event(
        tel,
        {
            "type": "tool_call",
            "tool": "bash",
            "callId": "c6",
            "input": {
                "description": "Run remote matrix",
                "command": "bash optimization/wave15/tests/remote_runner.sh matrix_mtp_hostmap.txt",
            },
        },
    )
    assert tel["activeTools"]["c6"]["sticky"] is True
    apply_json_event(
        tel,
        {
            "type": "tool_call",
            "tool": "bash",
            "callId": "c7",
            "input": {"description": "Wait a bit", "command": "sleep 30; echo done"},
        },
    )
    assert tel["activeTools"]["c7"]["sticky"] is False
    apply_json_event(tel, {"type": "tool_result", "callId": "c1", "status": "completed"})
    assert "c1" not in tel["activeTools"] and "c2" in tel["activeTools"]
    apply_json_event(tel, {"type": "final", "text": "done"})
    assert tel["activeTools"] == {}


def test_activity_tracking_auto_gpu_hold_and_roster(tmp_path: Path) -> None:
    store = SwarmStore(tmp_path / "swarm")
    launched: list[tuple[str, str]] = []

    def fake_launcher(swarm_id: str, worker_name: str, prompt: str, payload: dict) -> int:
        launched.append((worker_name, prompt))
        return os.getpid()

    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=fake_launcher)
    sid = mgr.active_swarm_id
    mgr.add(name="knox", brief="GPU lane", role="GPU Ops")
    mgr.add(name="vera", brief="Verify lane", role="Verify")

    def prog(worker: str, active: dict) -> None:
        mgr.record_worker_progress(
            swarm_id=sid, worker_name=worker, telemetry={"activeTools": active}
        )

    prog(
        "knox",
        {"c1": {"tool": "bash", "task": "Run baseline", "command": "python3 kaggle_jup.py sh 'nvidia-smi'", "gpu": True, "startedAt": "2026-12-30T10:00:00.000Z"}},
    )
    st = mgr.status()
    gpu = next(r for r in st["resources"] if r["id"] == "gpu")
    assert gpu["holder"] == "knox" and gpu["autoHeld"] is True
    assert gpu["task"] == "Run baseline"
    # Auto-hold age tracks the current GPU command, not the whole turn.
    assert gpu["acquiredAt"] == "2026-12-30T10:00:00.000Z"
    knox_act = next(a for a in st["activity"] if a["worker"] == "knox" and a["kind"] == "gpu")
    assert "nvidia-smi" in knox_act["command"]

    prog(
        "vera",
        {"c2": {"tool": "bash", "task": "Grep kernels", "gpu": False, "startedAt": "2026-12-30T10:00:01.000Z"}},
    )
    st = mgr.status()
    assert {a["worker"] for a in st["activity"]} == {"knox", "vera"}
    snap = store.load_swarm(sid, normalize=False)
    assert snap is not None
    board_txt = format_resource_board(snap["resources"])
    assert "running:" in board_txt
    assert "Grep kernels" in board_txt and "HELD by @knox" in board_txt
    # The running lines expose the actual command so peers see what is executing.
    assert "$ python3 kaggle_jup.py sh 'nvidia-smi'" in board_txt
    # CPU board counts CPU-kind commands only; knox's GPU command is on the GPU card.
    assert "BUSY (1 running: @vera)" in board_txt

    roster = mgr.roster()["roster"]
    assert {r["name"] for r in roster} == {"knox", "vera"}
    knox_entry = next(r for r in roster if r["name"] == "knox")
    assert knox_entry["activity"][0]["task"] == "Run baseline"

    # Finishing knox's turn clears activity and releases the auto-held slot.
    out = mgr.finish_worker_turn(
        swarm_id=sid,
        worker_name="knox",
        result={"ok": True, "telemetry": {"sessionId": "s1", "finalText": "done"}},
        incoming_hop=0,
    )
    assert out["ok"] is True
    st = mgr.status()
    gpu = next(r for r in st["resources"] if r["id"] == "gpu")
    assert gpu["holder"] is None and gpu["autoHeld"] is False
    assert all(a["worker"] != "knox" for a in st["activity"])
    assert any(a["worker"] == "vera" for a in st["activity"])

    # An explicit hold is never stolen or auto-released by another worker's run.
    mgr.resource("grant", slot="gpu", name="vera", task="manual bench")
    prog(
        "knox",
        {"c3": {"tool": "bash", "task": "Run oracle", "gpu": True, "startedAt": "2026-12-30T10:00:05.000Z"}},
    )
    gpu = next(r for r in mgr.status()["resources"] if r["id"] == "gpu")
    assert gpu["holder"] == "vera" and gpu["autoHeld"] is False
    mgr.finish_worker_turn(
        swarm_id=sid,
        worker_name="knox",
        result={"ok": True, "telemetry": {"sessionId": "s1", "finalText": "done2"}},
        incoming_hop=0,
    )
    gpu = next(r for r in mgr.status()["resources"] if r["id"] == "gpu")
    assert gpu["holder"] == "vera"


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
    assert "WHO IS IN THE ROOM" in STATIC_WORKER_PROTOCOL
    p_busy = build_worker_initial_prompt(
        worker_name="alpha",
        brief="Do A",
        workspace_path="/repo",
        workspace_mode="inherit",
        roster=[
            {
                "name": "beta",
                "role": "Verifier",
                "state": "working",
                "channels": ["main"],
                "activity": [{"kind": "gpu", "task": "run baseline"}],
            }
        ],
    )
    assert "running: GPU: run baseline" in p_busy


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

    # Coordinator pings w3 -> only w3 is WOKEN. w1's earlier @w2-only post did
    # not wake w3, but it is included in w3's wake packet as ambient room context
    # (so workers are aware of board chatter without a manual `swarm read`).
    launched.clear()
    mgr.post_message(text="@w3 report status", from_name="coordinator")
    assert len(launched) == 1 and launched[0][0] == "w3"
    w3_prompt = launched[0][1]
    directed_part, _, ambient_part = w3_prompt.partition("[Ambient room posts")
    assert "report status" in directed_part
    assert "should we fuse rmsnorm" in ambient_part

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


def test_native_workbench_fusion_builder_verifier_and_kill_preserves_wb(tmp_path: Path) -> None:
    import workbench as wb_tool

    # Minimal isolated fake pack + git project
    pack_dir = tmp_path / "pack"
    (pack_dir / "config").mkdir(parents=True)
    proj_dir = tmp_path / "demo"
    proj_dir.mkdir(parents=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=proj_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=proj_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=proj_dir, check=True)
    (proj_dir / "README.md").write_text("demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=proj_dir, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=proj_dir, check=True, capture_output=True)

    (pack_dir / "config" / "pack.json").write_text(
        json.dumps(
            {
                "default_project": "demo",
                "projects": {
                    "demo": {
                        "project_root": str(proj_dir),
                        "source_roots": ["."],
                        "gates": {},
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    wb_tool.create_workbench(pack_dir, "wb-01", project="demo", worktree=True, base_ref="HEAD")
    wb_meta = wb_tool.load_meta(pack_dir, "wb-01")
    wb_env, _ = wb_tool.resolve_env_map(pack_dir, wb_meta)
    expected_workdir = wb_env["SWARM_WORKDIR"]
    assert Path(expected_workdir).is_dir()

    store = SwarmStore(tmp_path / "swarm")
    captured: list[tuple[str, str, dict]] = []

    def fake_launcher(swarm_id: str, worker_name: str, prompt: str, payload: dict) -> int:
        captured.append((worker_name, prompt, payload))
        return 0

    mgr = SwarmManager(store, dsh_home=tmp_path, launcher=fake_launcher)
    b_res = mgr.add(
        name="b1",
        role="builder",
        wb_id="wb-01",
        project="demo",
        pack_root=pack_dir,
        brief="Implement feature X with TDD",
    )
    v_res = mgr.add(
        name="v1",
        role="verifier",
        wb_id="wb-01",
        project="demo",
        pack_root=pack_dir,
        brief="Audit wb-01 read-only",
    )

    b_info = b_res["added"][0]
    v_info = v_res["added"][0]
    assert b_info["workspace"] == "workbench"
    assert b_info["workspacePath"] == expected_workdir
    assert b_info["wbId"] == "wb-01"
    assert b_info["project"] == "demo"
    assert b_info["permissionMode"] == "danger-full-access"
    # Verifier is auto-enforced read-only on the exact same MVCC worktree
    assert v_info["workspace"] == "workbench"
    assert v_info["workspacePath"] == expected_workdir
    assert v_info["permissionMode"] == "read-only"

    b_name, b_prompt, b_payload = captured[0]
    assert b_name == "b1"
    assert b_prompt.startswith(STATIC_WORKER_PROTOCOL)
    assert "<role_packet>" in b_prompt and "# Brief: builder (project=demo, wb=wb-01)" in b_prompt
    assert "<resource_board>" in b_prompt
    assert b_payload["extraEnv"]["SWARM_WB"] == "wb-01"
    assert b_payload["extraEnv"]["SWARM_WORKDIR"] == expected_workdir
    assert b_payload["extraEnv"]["SWARM_SWARM_MODE"] == "1"

    v_name, v_prompt, _ = captured[1]
    assert v_name == "v1"
    assert "<role_packet>" in v_prompt and "# Brief: verifier (project=demo, wb=wb-01)" in v_prompt
    assert "<swarm_roster>" in v_prompt and "@b1" in v_prompt

    # Grant gpu to b1, then kill b1 -> gpu released, MVCC workbench NOT deleted!
    mgr.resource("grant", slot="gpu", name="b1", task="gate verify-task")
    killed = mgr.kill("b1")
    assert killed["killed"][0]["releasedSlots"] == ["gpu"]
    assert killed["killed"][0]["worktreeRemoved"] is False
    assert Path(expected_workdir).is_dir()
    assert (wb_tool.wb_dir(pack_dir, "wb-01") / "meta.json").is_file()

    # WatchState exposes wbId and role
    ws = _WatchState(store)
    snap = ws.get_swarm(mgr.active_swarm_id)
    assert snap is not None
    v_card = next(w for w in snap["workers"] if w["name"] == "v1")
    assert v_card["wbId"] == "wb-01"
    assert v_card["role"] == "verifier"


def test_auto_callsigns_and_high_entropy_voice_protocol(tmp_path: Path) -> None:
    store = SwarmStore(tmp_path / "swarm-callsigns")

    def fake_launcher(swarm_id: str, worker_name: str, prompt: str, payload: dict) -> int:
        return 0

    mgr = SwarmManager(store, dsh_home=tmp_path, launcher=fake_launcher)
    one = mgr.add(name="auto", brief="check cache")
    two = mgr.add(brief="run bench", n=2)
    assert [w["name"] for w in one["added"]] == ["knox"]
    assert [w["name"] for w in two["added"]] == ["vera", "dante"]

    assert "VOICE & HIGH-ENTROPY BANTER (TASK BOARD ONLY)" in STATIC_WORKER_PROTOCOL
    assert "NO HR/corporate robot voice" in STATIC_WORKER_PROTOCOL
    assert "profanity-free" in STATIC_WORKER_PROTOCOL
