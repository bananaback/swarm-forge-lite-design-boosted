"""Board attachment -> runner payload -> native env transport (vision MVP)."""

from __future__ import annotations

import json
import os
import sys
import textwrap
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[1]
TOOLS = PACK / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from swarm.manager import SwarmManager
from swarm.runner import run_dsh_turn
from swarm.store import SwarmStore
from swarm.watch import _store_attachment

PNG = (
    b"\x89PNG\r\n\x1a\n"
    + b"\x00\x00\x00\rIHDR"
    + b"\x00\x00\x00\x01\x00\x00\x00\x01"
    + b"\x00" * 16
)


def _launcher_capture(tmp_path: Path):
    captured: list[dict] = []

    def launch(swarm_id: str, worker: str, prompt: str, payload: dict) -> int:
        captured.append(payload)
        return os.getpid()

    return launch, captured


def _mark_waiting(store: SwarmStore, mgr: SwarmManager) -> None:
    with store.locked():
        swarm = store.load_swarm(mgr.active_swarm_id, normalize=False)
        swarm["workers"]["w1"]["state"] = "waiting"
        swarm["workers"]["w1"]["initialized"] = True
        store.save_swarm(swarm)


def test_manager_attaches_board_image_paths_to_wake_payload(tmp_path: Path) -> None:
    store = SwarmStore(tmp_path / "board")
    launch, captured = _launcher_capture(tmp_path)
    mgr = SwarmManager(store, dsh_home=tmp_path / "dsh", launcher=launch)
    mgr.reset(title="Vision", cwd=str(tmp_path))
    mgr.add(name="w1", brief="worker one")
    _mark_waiting(store, mgr)
    att = _store_attachment(store, PNG, "image/png", "shot.png")
    res = mgr.post_message(
        text="@w1 what is in this picture?",
        from_name="operator",
        attachments=[att],
    )
    assert res["post"]["attachments"][0]["id"] == att["id"]
    payload = captured[-1]
    assert payload is not None
    assert payload["attachments"] == [
        {
            "id": att["id"],
            "filename": "shot.png",
            "mediaType": "image/png",
            "path": str((store.home_dir / "attachments" / att["id"]).resolve()),
        }
    ]
    assert f"[attachments: {att['id']}" in payload["prompt"]


def test_manager_text_only_payload_has_no_attachments_key(tmp_path: Path) -> None:
    store = SwarmStore(tmp_path / "board")
    launch, captured = _launcher_capture(tmp_path)
    mgr = SwarmManager(store, dsh_home=tmp_path / "dsh", launcher=launch)
    mgr.reset(title="Text", cwd=str(tmp_path))
    mgr.add(name="w1", brief="worker one")
    _mark_waiting(store, mgr)
    mgr.post_message(text="@w1 plain text only", from_name="operator")
    payload = captured[-1]
    assert payload is not None
    assert "attachments" not in payload


def _fake_native_cli(tmp_path: Path) -> Path:
    script = tmp_path / "native_cli.py"
    script.write_text(
        "#!/usr/bin/env python3\n"
        + textwrap.dedent(
            """
            import json, os, sys
            sys.stdin.read()
            cap = os.environ.get("CAPTURE_PATH")
            if cap:
                with open(cap, "w", encoding="utf-8") as fh:
                    json.dump({"attachments_env": os.environ.get("DSH_RUNNER_ATTACHMENTS")}, fh)
            print(json.dumps({"type": "session", "sessionId": "s1"}), flush=True)
            print(json.dumps({"type": "final", "sessionId": "s1",
                              "reason": {"kind": "completed"}, "text": "ok"}), flush=True)
            """
        ),
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def test_runner_passes_attachment_env_to_native_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DSH_RUNNER_ATTACHMENTS", raising=False)
    cli = _fake_native_cli(tmp_path)
    monkeypatch.setenv("SWARM_NATIVE_NODE", sys.executable)
    monkeypatch.setenv("SWARM_NATIVE_CLI", str(cli))
    img = tmp_path / "shot.png"
    img.write_bytes(PNG)
    att = {
        "id": "a" * 32,
        "filename": "shot.png",
        "mediaType": "image/png",
        "path": str(img),
    }
    cap = tmp_path / "cap.json"
    res = run_dsh_turn(
        cwd=tmp_path,
        prompt="look",
        backend="native",
        max_retries=0,
        attachments=[att],
        extra_env={
            "CAPTURE_PATH": str(cap),
        },
    )
    assert res["ok"] is True
    got = json.loads(cap.read_text(encoding="utf-8"))["attachments_env"]
    assert json.loads(got) == [
        {"id": att["id"], "filename": "shot.png", "mediaType": "image/png", "path": str(img)}
    ]

    # Text-only native turn clears the env var (no leak from parent env).
    monkeypatch.setenv("DSH_RUNNER_ATTACHMENTS", "stale")
    cap2 = tmp_path / "cap2.json"
    res2 = run_dsh_turn(
        cwd=tmp_path,
        prompt="plain text",
        backend="native",
        max_retries=0,
        extra_env={
            "CAPTURE_PATH": str(cap2),
        },
    )
    assert res2["ok"] is True
    assert json.loads(cap2.read_text(encoding="utf-8"))["attachments_env"] is None

    # The legacy dsh backend never receives the native attachment env.
    cap3 = tmp_path / "cap3.json"
    res3 = run_dsh_turn(
        cwd=tmp_path,
        prompt="legacy",
        backend="dsh",
        dsh_bin=str(cli),
        max_retries=0,
        attachments=[att],
        extra_env={"CAPTURE_PATH": str(cap3)},
    )
    assert res3["ok"] is True
    assert json.loads(cap3.read_text(encoding="utf-8"))["attachments_env"] is None


def test_manager_attachment_caps_keep_newest_suffix_in_order(tmp_path: Path) -> None:
    store = SwarmStore(tmp_path / "board")
    mgr = SwarmManager(store, dsh_home=tmp_path / "dsh", launcher=_launcher_capture(tmp_path)[0])
    ids = [
        _store_attachment(store, PNG, "image/png", "shot.png")["id"] for _ in range(9)
    ]
    posts = [
        {"attachments": [{"id": att_id, "filename": f"img-{i}.png", "mediaType": "image/png"}]}
        for i, att_id in enumerate(ids)
    ]
    got = mgr._resolve_post_attachments(posts)
    assert got is not None
    assert [a["id"] for a in got] == ids[1:]
    # Total-byte cap keeps the newest image and drops older ones.
    old_cap = mgr._ATTACHMENT_MAX_TOTAL_BYTES
    try:
        mgr._ATTACHMENT_MAX_TOTAL_BYTES = len(PNG)
        got = mgr._resolve_post_attachments(posts)
    finally:
        mgr._ATTACHMENT_MAX_TOTAL_BYTES = old_cap
    assert got is not None
    assert [a["id"] for a in got] == [ids[-1]]
