"""Server-side bounded worker metric history + read-only /api/metrics."""

from __future__ import annotations

import json
import os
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
        status, _bad = _get(port, "/api/metrics?swarm=missing")
        assert status == 404
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)
