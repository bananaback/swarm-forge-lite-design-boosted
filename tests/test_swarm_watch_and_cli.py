"""Tests for the SSE Task Board Web UI (watch.py), sf.py delegation, and swarm_cli.py."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]
TOOLS = PACK / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from swarm.manager import SwarmManager
from swarm.store import SwarmStore, now_iso
from swarm.watch import create_watch_server


def _load_sf():
    spec = importlib.util.spec_from_file_location("sf_swarm_test", TOOLS / "sf.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_sf_delegates_swarm_command():
    sf = _load_sf()
    assert "swarm" in sf.DELEGATED
    assert sf.DELEGATED["swarm"][0] == TOOLS / "swarm_cli.py"
    assert "swarm" in sf.TOOL_TMP_ENTRIES
    assert "swarm" in sf.VALID_COMMANDS
    assert "swarm" in sf.TOP_HELP


def test_swarm_cli_end_to_end_and_error_guidance(tmp_path: Path):
    home = tmp_path / "swarm-home"
    dsh_home = tmp_path / "no-dsh"
    env = {"SWARM_BOARD_HOME": str(home), "DSH_HOME": str(dsh_home)}

    def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(TOOLS / "sf.py"), "swarm", *args],
            cwd=PACK,
            capture_output=True,
            text=True,
            env={**__import__("os").environ, **env},
            check=False,
        )

    bad = run_cli("boguscmd")
    assert bad.returncode == 2
    assert "ERROR [swarm]:" in bad.stderr
    assert "EXPECTED:" in bad.stderr
    assert "NEXT:" in bad.stderr

    r_reset = run_cli("reset", "--title", "CLI Test", "--json")
    assert r_reset.returncode == 0, r_reset.stderr
    assert json.loads(r_reset.stdout)["title"] == "CLI Test"

    r_ch = run_cli("channel", "create", "ops", "--topic", "Ops work", "--json")
    assert r_ch.returncode == 0, r_ch.stderr

    r_post = run_cli("post", "Hello board from CLI", "--channel", "ops", "--json")
    assert r_post.returncode == 0, r_post.stderr
    seq = json.loads(r_post.stdout)["post"]["seq"]
    assert seq == 1

    r_read = run_cli("read", "--since", "0", "--channel", "*", "--json")
    assert r_read.returncode == 0, r_read.stderr
    posts = json.loads(r_read.stdout)["posts"]
    assert len(posts) == 1
    assert posts[0]["text"] == "Hello board from CLI"

    r_status = run_cli("status", "--json")
    assert r_status.returncode == 0, r_status.stderr
    assert json.loads(r_status.stdout)["title"] == "CLI Test"


def test_watch_http_endpoints_derived_metrics_and_sse_live_push(tmp_path: Path):
    store = SwarmStore(tmp_path / "swarm")
    mgr = SwarmManager(
        store,
        dsh_home=tmp_path / "no-dsh",
        launcher=lambda sid, w, p, pay: None,
    )
    mgr.set_title("Live Watch Board")
    mgr.add(name="w1", brief="initial task", model="marin/deepseek-v4.1-flash-1214:low")

    # Write a JSONL log with timestamps so watch derives ttftMs and tokPerSec fallback.
    log_file = store.worker_log_path(mgr.active_swarm_id, "w1")
    events = [
        {"type": "status", "phase": "turn_start", "ts": "2026-12-29T10:00:00.000Z"},
        {"type": "thinking", "text": "thinking now", "ts": "2026-12-29T10:00:00.500Z"},
        {
            "type": "status",
            "phase": "step_end",
            "ts": "2026-12-29T10:00:02.500Z",
            "usage": {"inputTokens": 100, "outputTokens": 200, "totalTokens": 300, "cacheReadTokens": 80},
        },
        {"type": "final", "text": "done", "ts": now_iso()},
    ]
    log_file.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

    server = create_watch_server(store, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
            assert resp.status == 200
            html = resp.read().decode("utf-8")
            assert "Taskboard" in html
            assert "EventSource" in html
            assert "↓ Latest" in html

        with urllib.request.urlopen(f"{base}/api/health", timeout=5) as resp:
            assert resp.status == 200
            assert json.loads(resp.read())["ok"] is True

        with urllib.request.urlopen(f"{base}/api/swarms", timeout=5) as resp:
            data = json.loads(resp.read())
            assert data["activeSwarmId"] == mgr.active_swarm_id
            assert len(data["swarms"]) == 1

        with urllib.request.urlopen(f"{base}/api/swarm", timeout=5) as resp:
            snap = json.loads(resp.read())
            w1 = snap["workers"][0]
            assert w1["model"] == "marin/deepseek-v4.1-flash-1214:low"
            assert w1["ttftMs"] == 500
            assert w1["tokPerSec"] == 100.0

        with urllib.request.urlopen(
            f"{base}/api/worker-log?swarm={mgr.active_swarm_id}&worker=w1", timeout=5
        ) as resp:
            log_data = json.loads(resp.read())
            assert len(log_data["events"]) == 4

        # Open SSE stream, verify initial snapshot, then post a new message and verify live push!
        with urllib.request.urlopen(
            f"{base}/api/stream?swarm={mgr.active_swarm_id}&worker=w1", timeout=5
        ) as sse:
            assert sse.status == 200
            assert "text/event-stream" in sse.headers.get("Content-Type", "")
            first_ev = sse.readline().decode("utf-8").strip()
            first_data = sse.readline().decode("utf-8").strip()
            _ = sse.readline()  # blank line
            assert first_ev == "event: snapshot"
            assert "Live Watch Board" in first_data

            # Read worker_init
            wi_ev = sse.readline().decode("utf-8").strip()
            _ = sse.readline()
            _ = sse.readline()
            assert wi_ev == "event: worker_init"

            # Push a brand new board post and confirm SSE delivers `event: posts`
            mgr.post_message(text="Live SSE update check")
            saw_posts = False
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                line = sse.readline().decode("utf-8").strip()
                if line == "event: posts":
                    payload = sse.readline().decode("utf-8").strip()
                    assert "Live SSE update check" in payload
                    saw_posts = True
                    break
            assert saw_posts is True
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)
