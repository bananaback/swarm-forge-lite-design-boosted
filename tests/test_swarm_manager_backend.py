"""Runner backend selection helper + native-shaped child kill/steer tests (Team R)."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]
TOOLS = PACK / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from swarm.manager import SwarmManager, resolve_runner_backend
from swarm.store import SwarmStore


def _write_config(home: Path, data) -> Path:
    home.mkdir(parents=True, exist_ok=True)
    path = home / "runner_backend.json"
    if isinstance(data, str):
        path.write_text(data, encoding="utf-8")
    else:
        path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_backend_resolution_precedence_and_fallbacks(tmp_path: Path) -> None:
    home = tmp_path / "board"
    # No config, no env -> default dsh.
    r = resolve_runner_backend(home, "w1", env={})
    assert r["backend"] == "dsh" and r["source"] == "default"
    # Config default + exact per-worker override (matches runner.py exact match).
    _write_config(home, {"default": "dsh", "workers": {"bundle": "native", "w2": "dsh"}})
    assert resolve_runner_backend(home, "bundle", env={})["backend"] == "native"
    assert resolve_runner_backend(home, "bundle", env={})["source"] == "config-worker"
    assert resolve_runner_backend(home, "Bundle", env={})["backend"] == "dsh"  # exact match only
    assert resolve_runner_backend(home, "w2", env={})["backend"] == "dsh"
    assert resolve_runner_backend(home, "other", env={})["backend"] == "dsh"
    _write_config(home, {"default": "native", "workers": {"w2": "dsh"}})
    assert resolve_runner_backend(home, "w1", env={})["backend"] == "native"
    assert resolve_runner_backend(home, "w1", env={})["source"] == "config-default"
    # Env beats config; SWARM_RUNNER_BACKEND wins over SWARM_RUNNER.
    assert resolve_runner_backend(home, "w2", env={"SWARM_RUNNER": "native"})["backend"] == "native"
    assert resolve_runner_backend(
        home, "w2", env={"SWARM_RUNNER": "native", "SWARM_RUNNER_BACKEND": "dsh"}
    )["backend"] == "dsh"
    assert resolve_runner_backend(
        home, "w2", env={"SWARM_RUNNER_BACKEND": " NATIVE "}
    )["backend"] == "native"
    # Unknown env value falls back to dsh with a reason.
    r = resolve_runner_backend(home, "w2", env={"SWARM_RUNNER_BACKEND": "typo"})
    assert r["backend"] == "dsh" and r["source"] == "env-invalid" and r["valid"] is False
    assert "typo" in r["reason"]
    # Malformed config does not crash and falls back to dsh.
    _write_config(home, "{not valid json")
    r = resolve_runner_backend(home, "w1", env={})
    assert r["backend"] == "dsh" and r["source"] == "config-invalid" and r["reason"]
    # Invalid config values fall back to dsh with reason.
    _write_config(home, {"default": "nope", "workers": {"w1": "gpu"}})
    r = resolve_runner_backend(home, "w1", env={})
    assert r["backend"] == "dsh" and r["source"] == "config-worker-invalid" and r["valid"] is False
    assert "gpu" in r["reason"]
    _write_config(home, {"default": "nope"})
    r = resolve_runner_backend(home, "w1", env={})
    assert r["backend"] == "dsh" and r["source"] == "config-default-invalid" and r["valid"] is False
    # SWARM_BOARD_HOME env overrides the store home path for config lookup.
    alt = tmp_path / "alt"
    _write_config(alt, {"default": "native"})
    assert resolve_runner_backend(home, "w1", env={"SWARM_BOARD_HOME": str(alt)})["backend"] == "native"


def test_status_exposes_backend_and_native_node_child_kill(tmp_path: Path) -> None:
    home = tmp_path / "swarm"
    _write_config(home, {"default": "dsh", "workers": {"w1": "native"}})
    store = SwarmStore(home)
    mgr = SwarmManager(store, dsh_home=tmp_path / "no-dsh", launcher=lambda *a: 999999)
    sid = mgr.active_swarm_id
    mgr.add(name="w1", brief="own")
    mgr.add(name="w2", brief="own")
    st = mgr.status()
    by_name = {m["name"]: m for m in st["members"]}
    assert by_name["w1"]["backend"] == "native"
    assert by_name["w2"]["backend"] == "dsh"
    assert st["runnerBackend"]["backend"] == "dsh"
    assert st["runnerBackend"]["valid"] is True
    # Invalid config value surfaces as backend "invalid" in status while the
    # helper still returns the runner's fallback label + valid=False.
    _write_config(home, {"default": "dsh", "workers": {"w1": "bogus"}})
    st2 = mgr.status()
    assert {m["name"]: m for m in st2["members"]}["w1"]["backend"] == "invalid"
    assert mgr.runner_backend("w1")["valid"] is False
    # Top-level invalid env also surfaces as "invalid" in status.
    import os as _os
    old_env = _os.environ.get("SWARM_RUNNER_BACKEND")
    _os.environ["SWARM_RUNNER_BACKEND"] = "typo"
    try:
        st3 = mgr.status()
        assert st3["runnerBackend"]["backend"] == "invalid"
        assert st3["runnerBackend"]["valid"] is False
        assert st3["runnerBackend"]["source"] == "env-invalid"
    finally:
        if old_env is None:
            _os.environ.pop("SWARM_RUNNER_BACKEND", None)
        else:
            _os.environ["SWARM_RUNNER_BACKEND"] = old_env
    _write_config(home, {"default": "dsh", "workers": {"w1": "native"}})

    # Native-shaped child: executable basename is `node`, separate session/pgid,
    # pidfile points at it; manager.kill must terminate it and clean the pidfile.
    node_bin = tmp_path / "node"
    try:
        os.symlink(sys.executable, node_bin)
    except OSError:
        node_bin = Path(sys.executable)
    child = None
    try:
        child = __import__("subprocess").Popen(
            [str(node_bin), "-c", "import time; time.sleep(30)"],
            start_new_session=True,
        )
        pidfile = home / "logs" / sid / "w1.dsh.pid"
        pidfile.parent.mkdir(parents=True, exist_ok=True)
        pidfile.write_text(str(child.pid), encoding="utf-8")
        swarm = mgr._load_locked()
        worker = swarm["workers"]["w1"]
        worker.update({"state": "working", "runnerPid": None, "currentRunId": "run-native"})
        store.save_swarm(swarm)
        store.write_run_payload("run-native", {"prompt": "p", "incomingHop": 0, "postChannel": "main"})

        out = mgr.kill("w1")
        assert out["killed"] and out["killed"][0]["name"] == "w1"
        time.sleep(0.3)
        # Reap the child if it exited; alive check via /proc state (zombie counts dead).
        try:
            raw = Path(f"/proc/{child.pid}/stat").read_text()
            state = raw.rsplit(")", 1)[1].split()[0]
            alive = state != "Z"
        except OSError:
            alive = False
        assert alive is False, "native node child survived manager.kill"
        assert not pidfile.exists()
        assert store.read_run_payload("run-native") is None
        worker = mgr._load_locked()["workers"]["w1"]
        assert worker["state"] == "killed" and worker["runnerPid"] is None
    finally:
        if child is not None:
            try:
                child.kill()
                child.wait(timeout=2)
            except Exception:
                pass


def test_runner_manager_backend_resolver_parity(tmp_path: Path) -> None:
    """Cross-layer parity: runner.resolve_runner_backend vs manager resolver."""
    import pytest
    from swarm.runner import resolve_runner_backend as runner_resolve

    home = tmp_path / "board"
    home.mkdir()

    def both(worker, env):
        r = runner_resolve(worker, board_home=home, env=env)
        m = resolve_runner_backend(home, worker, env=env)
        return r, m

    # No config, no env -> both dsh.
    r, m = both("w1", {})
    assert r == "dsh" and m["backend"] == "dsh" and m["valid"] is True

    # Worker override + default override.
    _write_config(home, {"default": "dsh", "workers": {"bundle": "native"}})
    assert both("bundle", {})[0] == both("bundle", {})[1]["backend"] == "native"
    assert both("w2", {})[0] == both("w2", {})[1]["backend"] == "dsh"
    _write_config(home, {"default": "native", "workers": {"w2": "dsh"}})
    assert both("w1", {})[0] == both("w1", {})[1]["backend"] == "native"
    assert both("w2", {})[0] == both("w2", {})[1]["backend"] == "dsh"

    # Env precedence matches (SWARM_RUNNER_BACKEND > SWARM_RUNNER > config).
    for env, expected in (
        ({"SWARM_RUNNER": "dsh"}, "dsh"),
        ({"SWARM_RUNNER_BACKEND": "dsh", "SWARM_RUNNER": "native"}, "dsh"),
        ({"SWARM_RUNNER_BACKEND": " NATIVE "}, "native"),
    ):
        r, m = both("w2", env)
        assert r == m["backend"] == expected

    # Mixed-case worker key: both exact-match only -> config default applies.
    _write_config(home, {"default": "dsh", "workers": {"Bundle": "native"}})
    r, m = both("bundle", {})
    assert r == m["backend"] == "dsh"

    # Malformed JSON: both fall back to dsh.
    _write_config(home, "{broken")
    r, m = both("bundle", {})
    assert r == m["backend"] == "dsh"

    # Invalid explicit env value: runner raises; manager flags invalid/would-fail.
    with pytest.raises(ValueError):
        runner_resolve("w1", board_home=home, env={"SWARM_RUNNER_BACKEND": "typo"})
    m = resolve_runner_backend(home, "w1", env={"SWARM_RUNNER_BACKEND": "typo"})
    assert m["backend"] == "dsh" and m["valid"] is False and "typo" in m["reason"]

    # Invalid config worker/default value: runner raises; manager flags invalid.
    _write_config(home, {"default": "nope", "workers": {"w1": "gpu"}})
    with pytest.raises(ValueError):
        runner_resolve("w1", board_home=home, env={})
    m = resolve_runner_backend(home, "w1", env={})
    assert m["valid"] is False and m["source"] == "config-worker-invalid"
    with pytest.raises(ValueError):
        runner_resolve("w2", board_home=home, env={})
    m = resolve_runner_backend(home, "w2", env={})
    assert m["valid"] is False and m["source"] == "config-default-invalid"
