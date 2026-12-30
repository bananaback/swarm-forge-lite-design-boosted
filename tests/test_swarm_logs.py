"""Tests for swarm logging, failure ledger, diagnostics, and archive."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]
TOOLS = PACK / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from swarm.archive import archive_swarm
from swarm.diagnostics import diagnose_swarm, format_diagnosis_text
from swarm.manager import SwarmManager
from swarm.store import SwarmStore


def _mgr(tmp_path: Path):
    store = SwarmStore(tmp_path / "swarm")
    launched: list[tuple[str, str]] = []

    def fake_launcher(swarm_id: str, worker_name: str, prompt: str, payload: dict) -> int:
        launched.append((worker_name, prompt))
        return os.getpid()

    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=fake_launcher)
    return store, mgr


def test_diagnose_finds_errors_and_archive_bundles_everything(tmp_path: Path) -> None:
    store, mgr = _mgr(tmp_path)
    sid = mgr.active_swarm_id
    mgr.add(name="knox", brief="GPU lane", role="GPU Ops")

    # Worker event stream with a tool call and an error event.
    events_path = store.worker_log_path(sid, "knox")
    events_path.write_text(
        "\n".join(
            json.dumps(e)
            for e in [
                {"type": "session", "sessionId": "ses-k", "ts": "2026-12-30T10:00:00.000Z"},
                {"type": "status", "phase": "turn_start", "turn": 1, "ts": "2026-12-30T10:00:00.100Z"},
                {
                    "type": "tool_call",
                    "tool": "bash",
                    "callId": "c1",
                    "input": {"description": "Build", "command": "make -j4"},
                    "ts": "2026-12-30T10:00:01.000Z",
                },
                {
                    "type": "error",
                    "error": "dsh exited with code 1: EACCES cordis.yml",
                    "ts": "2026-12-30T10:00:02.000Z",
                },
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    # Runner log with a traceback (this used to be lost to /dev/null).
    (store.logs_dir / sid / "knox.runner.log").write_text(
        "Traceback (most recent call last):\n"
        '  File "runner.py", line 1\n'
        "PermissionError: [Errno 13] Permission denied: 'cordis.yml'\n",
        encoding="utf-8",
    )
    (store.logs_dir / sid / "knox.prompts.jsonl").write_text(
        json.dumps({"runId": "r1", "prompt": "hello knox"}) + "\n", encoding="utf-8"
    )

    # A failed turn must land in the failure ledger.
    mgr.finish_worker_turn(
        swarm_id=sid,
        worker_name="knox",
        result={"ok": False, "error": "turn timeout after 600.0s", "timedOut": True, "telemetry": {}},
        incoming_hop=0,
    )
    failures = (store.logs_dir / sid / "failures.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert failures and json.loads(failures[-1])["kind"] == "turn_timeout"

    report = diagnose_swarm(store, sid)
    assert report["ok"] is False
    kinds = {i["kind"] for i in report["issues"]}
    assert "runner_crash" in kinds
    assert "event_error" in kinds
    assert any(k.startswith("failure_ledger:") for k in kinds)
    assert report["workers"]["knox"]["files"]["runner"].endswith("knox.runner.log")
    text = format_diagnosis_text(report)
    assert "knox" in text and "runner_crash" in text and "knox.runner.log" in text

    bundle = archive_swarm(store, sid, out_dir=tmp_path / "bundle", dsh_home=tmp_path / "no-dsh")
    dest = Path(bundle["archivePath"])
    assert dest == tmp_path / "bundle" / sid
    for rel in (
        "swarm.json",
        "board.md",
        "diagnostics.json",
        "failures.jsonl",
        "manifest.json",
        "workers/knox.jsonl",
        "workers/knox.runner.log",
        "workers/knox.prompts.jsonl",
    ):
        assert (dest / rel).is_file(), rel
    manifest = json.loads((dest / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["swarmId"] == sid and manifest["workers"] == ["knox"]
    assert manifest["diagnosisOk"] is False and manifest["issueCount"] >= 1
    assert "PermissionError" in (dest / "workers/knox.runner.log").read_text(encoding="utf-8")
    assert "#2" in (dest / "board.md").read_text(encoding="utf-8") or "knox" in (dest / "board.md").read_text(encoding="utf-8")


def test_reset_auto_archives_previous_swarm(tmp_path: Path) -> None:
    store, mgr = _mgr(tmp_path)
    old = mgr.active_swarm_id
    mgr.add(name="w1", brief="work")
    mgr.post_message(text="hello board")
    new_res = mgr.reset(title="Second")
    assert new_res["swarmId"] != old

    arch = store.home_dir / "archive" / old
    assert (arch / "swarm.json").is_file()
    assert (arch / "board.md").is_file()
    assert (arch / "manifest.json").is_file()

    listing = mgr.list_swarms()
    ids = {s["id"] for s in listing["swarms"]}
    assert {old, new_res["swarmId"]} <= ids
    old_entry = next(s for s in listing["swarms"] if s["id"] == old)
    assert old_entry["active"] is False and old_entry["archivePath"] == str(arch)
    new_entry = next(s for s in listing["swarms"] if s["id"] == new_res["swarmId"])
    assert new_entry["active"] is True


def test_cli_swarms_diagnose_export_and_swarm_selector(tmp_path: Path) -> None:
    home = tmp_path / "home"
    env = {**os.environ, "SWARM_BOARD_HOME": str(home), "DSH_HOME": str(tmp_path / "no-dsh")}

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(TOOLS / "sf.py"), "swarm", *args],
            cwd=PACK,
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )

    assert run("reset", "--title", "CLI logs test", "--json").returncode == 0

    r_swarms = run("swarms", "--json")
    assert r_swarms.returncode == 0, r_swarms.stderr
    data = json.loads(r_swarms.stdout)
    assert len(data["swarms"]) == 1 and data["swarms"][0]["active"] is True
    sid = data["swarms"][0]["id"]

    r_diag = run("diagnose", "--json")
    assert r_diag.returncode == 0, r_diag.stderr
    diag = json.loads(r_diag.stdout)
    assert diag["swarmId"] == sid and diag["ok"] is True and diag["issues"] == []

    out = tmp_path / "exported"
    r_export = run("export", "--out", str(out), "--no-session", "--json")
    assert r_export.returncode == 0, r_export.stderr
    exported = json.loads(r_export.stdout)
    dest = Path(exported["archivePath"])
    assert (dest / "swarm.json").is_file()
    assert (dest / "manifest.json").is_file()
    assert (dest / "diagnostics.json").is_file()

    # Global --swarm selects a specific swarm even if it is not the active one.
    r_old = run("--swarm", sid, "status", "--json")
    assert r_old.returncode == 0, r_old.stderr
    assert json.loads(r_old.stdout)["swarmId"] == sid

    # Timers: list on an idle swarm; unknown worker fails with guidance.
    r_timers = run("timers", "--json")
    assert r_timers.returncode == 0, r_timers.stderr
    assert json.loads(r_timers.stdout)["timers"] == []
    r_wake = run("wake-in", "nobody", "5", "--json")
    assert r_wake.returncode == 2

    # Steering an unknown worker fails with actionable guidance.
    r_steer = run("steer", "nobody", "--json")
    assert r_steer.returncode == 2
    assert "ERROR [swarm]:" in r_steer.stderr
