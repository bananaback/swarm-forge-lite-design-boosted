"""Wave 16 backend selector tests: per-worker native canary plumbing (default dsh)."""
from __future__ import annotations

import json
import os
import stat
import sys
import textwrap
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[1]
TOOLS = PACK / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from swarm.runner import (
    DEFAULT_NATIVE_CLI,
    DEFAULT_NATIVE_NODE,
    build_runner_command,
    resolve_runner_backend,
    run_dsh_turn,
)


def _exe(tmp_path: Path, name: str, body: str) -> Path:
    path = tmp_path / name
    path.write_text("#!/usr/bin/env python3\n" + textwrap.dedent(body), encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def test_backend_precedence_config_and_env(tmp_path: Path, monkeypatch) -> None:
    board_home = tmp_path / "board"
    board_home.mkdir()
    for key in ("SWARM_RUNNER_BACKEND", "SWARM_RUNNER"):
        monkeypatch.delenv(key, raising=False)

    # default dsh when no env/config
    assert resolve_runner_backend("bundle", board_home=board_home) == "dsh"
    assert resolve_runner_backend("bundle", board_home=None, env={}) == "dsh"

    cfg = board_home / "runner_backend.json"
    cfg.write_text(json.dumps({"default": "dsh", "workers": {"bundle": "native"}}), encoding="utf-8")
    assert resolve_runner_backend("bundle", board_home=board_home) == "native"
    assert resolve_runner_backend("other", board_home=board_home) == "dsh"

    cfg.write_text(json.dumps({"default": "native", "workers": {"legacy": "dsh"}}), encoding="utf-8")
    assert resolve_runner_backend("other", board_home=board_home) == "native"
    assert resolve_runner_backend("legacy", board_home=board_home) == "dsh"

    # env overrides config (per-worker and default), BACKEND beats RUNNER
    assert resolve_runner_backend("legacy", board_home=board_home, env={"SWARM_RUNNER_BACKEND": "native"}) == "native"
    assert resolve_runner_backend("bundle", board_home=board_home, env={"SWARM_RUNNER": "dsh"}) == "dsh"
    assert resolve_runner_backend(
        "legacy", board_home=board_home,
        env={"SWARM_RUNNER_BACKEND": "dsh", "SWARM_RUNNER": "native"},
    ) == "dsh"

    with pytest.raises(ValueError, match="invalid runner backend"):
        resolve_runner_backend("bundle", board_home=board_home, env={"SWARM_RUNNER_BACKEND": "bogus"})
    cfg.write_text("{broken json", encoding="utf-8")
    # Malformed/missing config falls back to default dsh without crashing.
    assert resolve_runner_backend("bundle", board_home=board_home, env={}) == "dsh"
    cfg.write_text(json.dumps({"default": "bogus"}), encoding="utf-8")
    with pytest.raises(ValueError, match="invalid runner backend"):
        resolve_runner_backend("bundle", board_home=board_home, env={})


def test_build_runner_command_native_and_dsh() -> None:
    common = dict(
        profile="headless", patch_path="/tmp/p.patch.yml", session_id="ses-1",
        permission_mode="danger-full-access", add_dirs=["/tmp/a", "/tmp/b"],
    )
    native = build_runner_command("native", env={}, **common)
    assert native[:2] == [DEFAULT_NATIVE_NODE, DEFAULT_NATIVE_CLI]
    assert native[2:] == [
        "--profile", "headless", "--patch", "/tmp/p.patch.yml", "--json",
        "--session-id", "ses-1", "--permission-mode", "danger-full-access",
        "--approval-policy", "never", "--add-dir", "/tmp/a", "--add-dir", "/tmp/b", "-",
    ]
    native_env = build_runner_command(
        "native", env={"SWARM_NATIVE_NODE": "/x/node", "SWARM_NATIVE_CLI": "/x/cli.js"}, **common
    )
    assert native_env[:2] == ["/x/node", "/x/cli.js"]

    dsh = build_runner_command("dsh", dsh_bin="/x/dsh", env={}, **common)
    assert dsh[0] == "/x/dsh" and dsh[1:] == native[2:]
    # default binary for dsh when unset
    assert build_runner_command("dsh", env={}, **common)[0] == "dsh"


def test_native_worker_selection_and_command_execution(tmp_path: Path, monkeypatch) -> None:
    board_home = tmp_path / "board"
    board_home.mkdir()
    (board_home / "runner_backend.json").write_text(
        json.dumps({"default": "dsh", "workers": {"bundle": "native"}}), encoding="utf-8"
    )
    for key in ("SWARM_RUNNER_BACKEND", "SWARM_RUNNER"):
        monkeypatch.delenv(key, raising=False)
    argv_log = tmp_path / "argv.json"
    monkeypatch.setenv("ARGV_LOG", str(argv_log))
    fake_node = _exe(tmp_path, "fake-node.py", """
        import json, os, sys
        argv = sys.argv[1:]
        with open(os.environ["ARGV_LOG"], "w") as fh:
            json.dump({"argv": argv, "stream": os.environ.get("DSH_RUNNER_STREAM_DELTAS")}, fh)
        prompt = sys.stdin.read()
        print(json.dumps({"type": "session", "sessionId": "ses-native"}), flush=True)
        print(json.dumps({"type": "assistant_delta", "turn": 1, "step": 1, "text": "nat"}), flush=True)
        print(json.dumps({"type": "assistant_delta", "turn": 1, "step": 1, "text": "ive"}), flush=True)
        print(json.dumps({"type": "text", "turn": 1, "step": 1, "text": "native:" + prompt.strip()}), flush=True)
        print(json.dumps({"type": "final", "sessionId": "ses-native",
                          "reason": {"kind": "completed"}, "text": "native:" + prompt.strip()}), flush=True)
    """)
    fake_cli = tmp_path / "cli.js"
    fake_cli.write_text("// stub\n", encoding="utf-8")
    monkeypatch.setenv("SWARM_NATIVE_NODE", str(fake_node))
    monkeypatch.setenv("SWARM_NATIVE_CLI", str(fake_cli))

    native_log = tmp_path / "native_events.jsonl"
    res = run_dsh_turn(
        cwd=tmp_path, prompt="hi", worker="bundle", board_home=board_home,
        session_id="ses-native", max_retries=0, turn_timeout_s=5.0,
        log_path=native_log,
    )
    assert res["ok"] is True and res["backend"] == "native"
    assert res["telemetry"].get("backend") == "native"
    assert res["telemetry"]["finalText"] == "native:hi"
    logged = [json.loads(line) for line in native_log.read_text().splitlines()]
    assert [e["type"] for e in logged].count("assistant_delta") == 2
    assert not any(str(e.get("type", "")).endswith("_delta") for e in res["telemetry"]["events"])
    meta = json.loads(argv_log.read_text())
    assert meta["stream"] == "1"
    argv = meta["argv"]
    assert argv[0] == str(fake_cli)
    assert argv[1:] == [
        "--profile", "headless", "--json", "--session-id", "ses-native",
        "--permission-mode", "danger-full-access", "--approval-policy", "never", "-",
    ]

    # Another worker without mapping still uses the default dsh backend.
    fake_dsh = _exe(tmp_path, "fake-dsh.py", """
        import json, sys
        sys.stdin.read()
        print(json.dumps({"type": "final", "sessionId": "ses-dsh",
                          "reason": {"kind": "completed"}, "text": "dsh-ok"}), flush=True)
    """)
    res = run_dsh_turn(
        dsh_bin=str(fake_dsh), cwd=tmp_path, prompt="hi", worker="other",
        board_home=board_home, max_retries=0, turn_timeout_s=5.0,
    )
    assert res["ok"] is True and res["backend"] == "dsh"
    assert res["telemetry"]["finalText"] == "dsh-ok"

    # Global env override beats the per-worker native mapping.
    monkeypatch.setenv("SWARM_RUNNER_BACKEND", "dsh")
    res = run_dsh_turn(
        dsh_bin=str(fake_dsh), cwd=tmp_path, prompt="hi", worker="bundle",
        board_home=board_home, max_retries=0, turn_timeout_s=5.0,
    )
    assert res["ok"] is True and res["backend"] == "dsh"
    assert res["telemetry"]["finalText"] == "dsh-ok"


def test_native_missing_binary_fails_fast_without_retry(tmp_path: Path, monkeypatch) -> None:
    board_home = tmp_path / "board"
    board_home.mkdir()
    (board_home / "runner_backend.json").write_text(json.dumps({"default": "native"}), encoding="utf-8")
    for key in ("SWARM_RUNNER_BACKEND", "SWARM_RUNNER", "SWARM_NATIVE_NODE", "SWARM_NATIVE_CLI"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SWARM_NATIVE_NODE", str(tmp_path / "no-such-node"))
    monkeypatch.setenv("SWARM_NATIVE_CLI", str(tmp_path / "no-such-cli.js"))
    res = run_dsh_turn(
        cwd=tmp_path, prompt="hi", worker="bundle", board_home=board_home,
        max_retries=3, retry_base_delay_s=0.01, turn_timeout_s=5.0,
    )
    assert res["ok"] is False and res["attempts"] == 1 and not res["retries"]
    assert res["failure"]["category"] == "native_missing"
    assert res["failure"]["code"] == "NATIVE_RUNNER_MISSING"
    assert res["failure"]["retryable"] is False
    assert "SWARM_NATIVE_NODE" in (res["error"] or "")
    assert "SWARM_NATIVE_CLI" in (res["error"] or "")


def test_invalid_backend_env_fails_fast_actionable(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SWARM_RUNNER_BACKEND", "bogus-backend")
    res = run_dsh_turn(cwd=tmp_path, prompt="hi", max_retries=0)
    assert res["ok"] is False and res["attempts"] == 0 and not res["retries"]
    assert res["failure"]["category"] == "backend"
    assert res["failure"]["code"] == "INVALID_RUNNER_BACKEND"
    assert "invalid runner backend" in (res["error"] or "")


def test_default_dsh_backend_behavior_unchanged(tmp_path: Path, monkeypatch) -> None:
    for key in ("SWARM_RUNNER_BACKEND", "SWARM_RUNNER"):
        monkeypatch.delenv(key, raising=False)
    fake_dsh = _exe(tmp_path, "dsh.py", """
        import json, sys
        sys.stdin.read()
        print(json.dumps({"type": "final", "sessionId": "s",
                          "reason": {"kind": "completed"}, "text": "default-ok"}), flush=True)
    """)
    res = run_dsh_turn(
        dsh_bin=str(fake_dsh), cwd=tmp_path, prompt="hi",
        max_retries=0, turn_timeout_s=5.0,
    )
    assert res["ok"] is True and res["backend"] == "dsh"
    assert res["telemetry"]["finalText"] == "default-ok"


def test_cross_layer_runner_manager_backend_parity(tmp_path: Path) -> None:
    """Runner and manager resolvers must agree on effective backend / invalid indicator."""
    from swarm.manager import (
        resolve_runner_backend as manager_resolve_runner_backend,
    )

    home = tmp_path / "board"
    home.mkdir()
    cfg = home / "runner_backend.json"

    def check(worker: str | None, env: dict[str, str], expected: str, *, valid: bool = True) -> None:
        runner_backend = resolve_runner_backend(worker, board_home=home, env=env)
        mgr = manager_resolve_runner_backend(home, worker, env=env)
        assert runner_backend == expected, (worker, env, runner_backend, expected)
        assert mgr["backend"] == expected, (worker, env, mgr)
        assert bool(mgr["valid"]) is valid, (worker, env, mgr)

    check("w1", {}, "dsh")  # no file
    cfg.write_text(json.dumps({"default": "dsh", "workers": {"bundle": "native"}}), encoding="utf-8")
    check("bundle", {}, "native")
    check("other", {}, "dsh")
    check("Bundle", {}, "dsh")  # both exact-match worker keys
    check("bundle", {"SWARM_RUNNER_BACKEND": "dsh"}, "dsh")
    check("bundle", {"SWARM_RUNNER": "native"}, "native")
    cfg.write_text(json.dumps({"default": "native"}), encoding="utf-8")
    check("other", {}, "native")
    check("other", {"SWARM_RUNNER": "dsh"}, "dsh")

    # Malformed/missing config: both fall back to dsh (runner silently, manager valid with reason).
    cfg.write_text("{broken json", encoding="utf-8")
    check("w1", {}, "dsh")

    # Invalid env value: runner fails fast; manager reports same invalid condition (valid=False)
    # while keeping its display fallback label dsh.
    with pytest.raises(ValueError, match="invalid runner backend"):
        resolve_runner_backend("w1", board_home=home, env={"SWARM_RUNNER_BACKEND": "bogus"})
    mgr = manager_resolve_runner_backend(home, "w1", env={"SWARM_RUNNER_BACKEND": "bogus"})
    assert mgr["valid"] is False and mgr["source"] == "env-invalid" and mgr["backend"] == "dsh"

    # Invalid config worker/default value: runner fails fast; manager flags valid=False.
    cfg.write_text(json.dumps({"default": "nope", "workers": {"w1": "gpu"}}), encoding="utf-8")
    with pytest.raises(ValueError, match="invalid runner backend"):
        resolve_runner_backend("w1", board_home=home, env={})
    mgr = manager_resolve_runner_backend(home, "w1", env={})
    assert mgr["valid"] is False and mgr["source"] == "config-worker-invalid"
    cfg.write_text(json.dumps({"default": "nope"}), encoding="utf-8")
    with pytest.raises(ValueError, match="invalid runner backend"):
        resolve_runner_backend("w1", board_home=home, env={})
    mgr = manager_resolve_runner_backend(home, "w1", env={})
    assert mgr["valid"] is False and mgr["source"] == "config-default-invalid"
