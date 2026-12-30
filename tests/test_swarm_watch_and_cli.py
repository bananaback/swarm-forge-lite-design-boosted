"""Tests for the SSE Task Board Web UI (watch.py), sf.py delegation, and swarm_cli.py."""

from __future__ import annotations

import importlib.util
import json
import os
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

    r_roster = run_cli("roster", "--json")
    assert r_roster.returncode == 0, r_roster.stderr
    roster_data = json.loads(r_roster.stdout)
    assert roster_data["roster"] == []
    assert roster_data["swarmId"]


def test_worker_cli_post_defaults_from_swarm_worker(tmp_path: Path):
    home = tmp_path / "swarm-home"
    env = {
        **__import__("os").environ,
        "SWARM_BOARD_HOME": str(home),
        "SWARM_WORKER": "vera",
        "SWARM_HOP": "3",
    }
    res = subprocess.run(
        [sys.executable, str(TOOLS / "sf.py"), "swarm", "post", "hello from vera", "--json"],
        cwd=PACK,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    post = json.loads(res.stdout)["post"]
    assert post["from"] == "vera"
    assert post["hop"] == 3


def test_watch_http_endpoints_derived_metrics_and_sse_live_push(tmp_path: Path):
    store = SwarmStore(tmp_path / "swarm")
    mgr = SwarmManager(
        store,
        dsh_home=tmp_path / "no-dsh",
        launcher=lambda sid, w, p, pay: os.getpid(),  # alive PID: worker stays working
    )
    mgr.set_title("Live Watch Board")
    mgr.add(name="w1", brief="initial task", model="marin/deepseek-v4.1-flash-1214:low")
    # An in-flight GPU command must show up as activity + an auto-held GPU slot.
    mgr.record_worker_progress(
        swarm_id=mgr.active_swarm_id,
        worker_name="w1",
        telemetry={
            "activeTools": {
                "c1": {
                    "tool": "bash",
                    "task": "Run baseline",
                    "command": "bash run_baseline.sh --all",
                    "gpu": True,
                    "startedAt": now_iso(),
                }
            }
        },
    )

    # JSONL stream log (for the raw stream view; it must NOT be used to invent tok/s).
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

    alerts_file = store.logs_dir / mgr.active_swarm_id / "alerts.jsonl"
    alerts_file.write_text(
        json.dumps(
            {
                "ts": now_iso(),
                "kind": "polling_loop",
                "severity": "warn",
                "worker": "w1",
                "summary": "3 similar kaggle-poll commands in 600s",
                "tutorSent": True,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    runner_log = store.logs_dir / mgr.active_swarm_id / "w1.runner.log"
    runner_log.write_text("[runner] start worker=w1\nTraceback (most recent call last):\n", encoding="utf-8")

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
            # Four-column layout: dedicated Workers column + narrower taskboard.
            assert "workers-pane" in html
            assert "grid-template-columns: 250px 252px" in html
            assert "max-width: 820px" in html
            assert "alertList" in html and "Sentinel" in html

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
            # JSONL alone must not fabricate telemetry: no DSH stats yet -> None.
            assert w1["ttftMs"] is None
            assert w1["tokPerSec"] is None
            act = next(a for a in snap["activity"] if a["worker"] == "w1")
            assert act["task"] == "Run baseline"
            assert act["command"] == "bash run_baseline.sh --all"
            assert snap["alerts"] and snap["alerts"][-1]["kind"] == "polling_loop"
            gpu = next(r for r in snap["resources"] if r["id"] == "gpu")
            assert gpu["holder"] == "w1" and gpu["autoHeld"] is True

        # Now record DSH session-stats figures; they must surface verbatim.
        dsh_stats = {
            "source": "dsh-session",
            "turn": 2,
            "steps": 1,
            "llmMs": 1200,
            "toolMs": 300,
            "ttftMs": 450,
            "ttftSumMs": 450,
            "ttftSteps": 1,
            "decodeMs": 750,
            "decodeTokens": 240,
            "tokPerSec": 320.0,
        }
        mgr.record_worker_progress(
            swarm_id=mgr.active_swarm_id,
            worker_name="w1",
            telemetry={"dshStats": dsh_stats, "ttftMs": 450, "tokPerSec": 320.0},
        )
        with urllib.request.urlopen(f"{base}/api/swarm", timeout=5) as resp:
            snap = json.loads(resp.read())
            w1 = snap["workers"][0]
            assert w1["ttftMs"] == 450
            assert w1["tokPerSec"] == 320.0
            assert w1["dshStats"]["decodeTokens"] == 240

        with urllib.request.urlopen(
            f"{base}/api/worker-log?swarm={mgr.active_swarm_id}&worker=w1", timeout=5
        ) as resp:
            log_data = json.loads(resp.read())
            assert len(log_data["events"]) == 4

        with urllib.request.urlopen(
            f"{base}/api/runner-log?swarm={mgr.active_swarm_id}&worker=w1", timeout=5
        ) as resp:
            runner_data = json.loads(resp.read())
            assert "Traceback" in runner_data["text"]

        with urllib.request.urlopen(
            f"{base}/api/alerts?swarm={mgr.active_swarm_id}", timeout=5
        ) as resp:
            alerts_data = json.loads(resp.read())
            assert alerts_data["alerts"][-1]["kind"] == "polling_loop"

        with urllib.request.urlopen(
            f"{base}/api/diagnose?swarm={mgr.active_swarm_id}", timeout=5
        ) as resp:
            diag = json.loads(resp.read())
            assert diag["swarmId"] == mgr.active_swarm_id
            assert isinstance(diag["issues"], list)
            assert "w1" in diag["workers"]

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
