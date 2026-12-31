"""Server-side bounded worker metric history + read-only /api/metrics."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]
TOOLS = PACK / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from swarm.manager import (
    METRICS_HISTORY_MAX,
    SwarmManager,
    metrics_cache_hit_pct,
    record_worker_metrics_sample,
    seed_worker_metrics_history,
)
from swarm.runner import apply_json_event, create_dsh_telemetry
from swarm.store import SwarmStore
from swarm.watch import create_watch_server


def _get(port: int, path: str) -> tuple[int, dict]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def test_metrics_cache_hit_pct_matches_ui_derivation() -> None:
    assert metrics_cache_hit_pct({"inputTokens": 100, "cacheReadTokens": 300}) == 75.0
    assert metrics_cache_hit_pct({"inputTokens": 100, "cacheReadTokens": 100, "cacheWriteTokens": 100}) == 33.33
    # Retried steps zero/omit cache buckets while totalTokens still includes cached tokens.
    assert metrics_cache_hit_pct(
        {"inputTokens": 4452, "outputTokens": 1383, "totalTokens": 397643, "cacheReadTokens": 0, "cacheWriteTokens": 0}
    ) == 98.88
    assert metrics_cache_hit_pct({"inputTokens": 100, "cacheReadTokens": 0, "outputTokens": 20, "totalTokens": 120}) == 0.0
    assert metrics_cache_hit_pct({"inputTokens": 100}) is None
    assert metrics_cache_hit_pct(None) is None


def test_seed_history_from_step_metrics_and_append_bounded() -> None:
    worker = {
        "tokPerSec": 400.0,
        "ttftMs": 1200.0,
        "turnCount": 7,
        "usage": {"inputTokens": 100, "cacheReadTokens": 900},
        "dshStats": {
            "turn": 7,
            "writtenAt": "2026-12-31T02:00:00.250Z",
            "stepMetrics": [
                {"turn": 7, "tokPerSec": 300.0, "ttftMs": 1000.0,
                 "usage": {"inputTokens": 100, "cacheReadTokens": 300}},
                {"turn": 7, "tokPerSec": 500.0, "ttftMs": 2000.0,
                 "usage": {"inputTokens": 100, "cacheReadTokens": 100, "cacheWriteTokens": 100}},
            ],
        },
    }
    hist = seed_worker_metrics_history(worker)
    assert len(hist) == 3  # two steps + latest aggregate (distinct)
    assert hist[0][2:] == [300.0, 1000.0, 75.0]
    assert hist[1][2:] == [500.0, 2000.0, 33.33]
    assert hist[2][2:] == [400.0, 1200.0, 90.0]
    assert hist[0][0] == hist[1][0] > 0  # writtenAt kept internal
    for i in range(METRICS_HISTORY_MAX + 10):
        worker["tokPerSec"] = float(i)
        record_worker_metrics_sample(worker, turn=8)
    assert len(worker["metricsHistory"]) == METRICS_HISTORY_MAX
    assert worker["metricsHistory"][-1][2] == float(METRICS_HISTORY_MAX + 9)


def test_manager_progress_records_history_and_metrics_endpoint(tmp_path: Path) -> None:
    store = SwarmStore(tmp_path / "board")
    mgr = SwarmManager(store, dsh_home=tmp_path / "dsh", launcher=lambda *a: os.getpid())
    mgr.reset(title="Metrics Test", cwd=str(tmp_path))
    mgr.add(name="w1", brief="worker one")
    with store.locked():
        swarm = store.load_swarm(mgr.active_swarm_id, normalize=False)
        swarm["workers"]["w1"].update({
            "state": "working",
            "initialized": True,
            "currentRunId": "run-1",
        })
        store.save_swarm(swarm)
    mgr.record_worker_progress(
        swarm_id=mgr.active_swarm_id,
        worker_name="w1",
        telemetry={
            "runId": "run-1",
            "turn": 3,
            "tokPerSec": 250.0,
            "ttftMs": 800.0,
            "usage": {"inputTokens": 100, "cacheReadTokens": 300},
            "contextTokens": 400,
        },
    )
    with store.locked():
        worker = store.load_swarm(mgr.active_swarm_id, normalize=False)["workers"]["w1"]
    assert worker["metricsHistory"][-1][2:] == [250.0, 800.0, 75.0]

    server = create_watch_server(store, host="127.0.0.1", port=0, manager=mgr)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        status, data = _get(port, "/api/metrics")
        assert status == 200 and data["ok"] is True
        assert data["swarmId"] == mgr.active_swarm_id
        samples = data["workers"]["w1"]
        assert len(samples) == 2 and all(x[1:] == [250.0, 800.0, 75.0] for x in samples)
        assert all(isinstance(x[0], int) and x[0] > 0 for x in samples)
        summary = data["summary"]["w1"]
        assert summary["totalTokens"] == 400
        assert summary["outputTokens"] == 0
        assert summary["cacheReadTokens"] == 300
        assert summary["turnInputTokens"] == 400
        assert summary["contextTokens"] == 400
        status, _bad = _get(port, "/api/metrics?swarm=missing")
        assert status == 404
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_live_context_tokens_from_step_end_usage() -> None:
    telemetry = create_dsh_telemetry()
    apply_json_event(
        telemetry,
        {
            "type": "status",
            "phase": "step_end",
            "turn": 4,
            "step": 2,
            "usage": {
                "inputTokens": 100,
                "cacheReadTokens": 900,
                "cacheWriteTokens": 5,
                "outputTokens": 20,
            },
        },
    )
    assert telemetry["contextTokens"] == 1005


def test_metrics_summary_uses_turn_usage_and_latest_step_context(tmp_path: Path) -> None:
    store = SwarmStore(tmp_path / "board")
    mgr = SwarmManager(store, dsh_home=tmp_path / "dsh", launcher=lambda *a: os.getpid())
    mgr.reset(title="Metrics Summary", cwd=str(tmp_path))
    mgr.add(name="live", brief="live worker")
    mgr.add(name="idle", brief="idle worker")
    with store.locked():
        swarm = store.load_swarm(mgr.active_swarm_id, normalize=False)
        swarm["workers"]["live"].update({
            "state": "working",
            "usage": {
                "inputTokens": 200,
                "cacheReadTokens": 500,
                "outputTokens": 70,
                "totalTokens": 770,
            },
            "contextTokens": 175,
            "dshStats": {
                "turn": 7,
                "turnUsage": {
                    "inputTokens": 100,
                    "cacheReadTokens": 300,
                    "cacheWriteTokens": 100,
                    "outputTokens": 50,
                    "totalTokens": 550,
                },
                "stepMetrics": [
                    {"usage": {"inputTokens": 10, "cacheReadTokens": 20, "cacheWriteTokens": 5}},
                    {"usage": {"inputTokens": 40, "cacheReadTokens": 80, "cacheWriteTokens": 10}},
                ],
            },
        })
        swarm["workers"]["idle"].update({
            "state": "waiting",
            "dshStats": {
                "turn": 2,
                "turnUsage": {"inputTokens": 10, "cacheReadTokens": 20, "outputTokens": 5, "totalTokens": 35},
                "stepMetrics": [],
            },
        })
        store.save_swarm(swarm)
    server = create_watch_server(store, host="127.0.0.1", port=0, manager=mgr)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        status, data = _get(port, "/api/metrics")
        assert status == 200
        live = data["summary"]["live"]
        assert live == {
            "turn": 7,
            "totalTokens": 770,
            "outputTokens": 70,
            "cacheReadTokens": 500,
            "turnInputTokens": 700,
            "contextTokens": 175,
        }
        idle = data["summary"]["idle"]
        assert idle["contextTokens"] == 30
        assert idle["totalTokens"] == 35
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def test_metrics_summary_uses_cached_lifetime_usage(tmp_path: Path, monkeypatch) -> None:
    dsh_home = tmp_path / "dsh"
    db_dir = dsh_home / "native-runner"
    db_dir.mkdir(parents=True)
    db = db_dir / "sessions.sqlite"
    con = sqlite3.connect(db)
    con.execute("create table events (session_id text, seq integer, ts text, type text, data text)")
    con.execute(
        "create unique index events_pk on events (session_id, seq)"
    )
    for seq, usage in enumerate(
        (
            {"input_tokens": 100, "cache_read_tokens": 300, "output_tokens": 50},
            {"inputTokens": 20, "cacheReadTokens": 40, "cacheWriteTokens": 5, "outputTokens": 10},
        ),
        start=1,
    ):
        con.execute(
            "insert into events values (?,?,?,?,?)",
            ("ses-lifetime", seq, "2026-12-31T00:00:00Z", "assistant_message", json.dumps({"usage": usage})),
        )
    con.commit()
    con.close()
    monkeypatch.setenv("DSH_HOME", str(dsh_home))

    store = SwarmStore(tmp_path / "board")
    mgr = SwarmManager(store, dsh_home=dsh_home, launcher=lambda *a: os.getpid())
    mgr.reset(title="Lifetime Test", cwd=str(tmp_path))
    mgr.add(name="w1", brief="worker one")
    with store.locked():
        swarm = store.load_swarm(mgr.active_swarm_id, normalize=False)
        swarm["workers"]["w1"].update({
            "state": "waiting",
            "sessionId": "ses-lifetime",
            "contextTokens": 75,
            "usage": {"inputTokens": 20, "cacheReadTokens": 40, "cacheWriteTokens": 5, "outputTokens": 10, "totalTokens": 75},
        })
        store.save_swarm(swarm)
    server = create_watch_server(store, host="127.0.0.1", port=0, manager=mgr)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        status, data = _get(port, "/api/metrics")
        assert status == 200
        assert data["summary"]["w1"] == {
            "turn": 0,
            "totalTokens": 525,
            "outputTokens": 60,
            "cacheReadTokens": 340,
            "turnInputTokens": 65,
            "contextTokens": 75,
        }
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)
