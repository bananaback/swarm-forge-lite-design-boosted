"""Contract tests for `tools/remote.py` (all mocked; zero network calls)."""

from __future__ import annotations

import importlib.util
import json
import shlex
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

PACK = Path(__file__).resolve().parents[2]


def _remote_mod():
    spec = importlib.util.spec_from_file_location(
        "remote", PACK / "tools" / "remote.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_pack(
    tmp_path: Path,
    *,
    remotes: dict | None = None,
    projects: dict | None = None,
    default_project: str = "demo",
) -> Path:
    pack = tmp_path / "pack"
    project_dir = tmp_path / "proj"
    project_dir.mkdir(parents=True, exist_ok=True)
    (pack / "config").mkdir(parents=True, exist_ok=True)
    config: dict = {
        "selector_env": "PACK_PROJECT",
        "default_project": default_project,
        "projects": projects
        if projects is not None
        else {
            "demo": {
                "project_root": str(project_dir),
                "source_roots": ["app"],
                "remote": "jetson-dev",
            }
        },
    }
    if remotes is not None:
        config["remotes"] = remotes
    (pack / "config" / "pack.json").write_text(json.dumps(config), encoding="utf-8")
    return pack


def _default_remotes() -> dict:
    return {
        "jetson-dev": {
            "host": "10.0.0.50",
            "user": "nvidia",
            "port": 2222,
            "identity_file": "~/.ssh/id_jetson",
            "remote_root": "/workspace",
            "container": "ds-dev",
            "control_persist": "120s",
            "timeout_seconds": 30,
            "protected": False,
            "env": {"CUDA_VISIBLE_DEVICES": "0", "MODE": "dev"},
        },
        "jetson-live": {
            "host": "10.0.0.99",
            "user": "nvidia",
            "remote_root": "/opt/ds91",
            "protected": True,
        },
    }


def test_load_remote_explicit_project_and_single_fallback(tmp_path, monkeypatch):
    remote = _remote_mod()
    pack = _write_pack(tmp_path, remotes=_default_remotes())
    monkeypatch.delenv("PACK_PROJECT", raising=False)

    rname, cfg = remote.load_remote(pack, "jetson-live")
    assert rname == "jetson-live"
    assert cfg["host"] == "10.0.0.99"

    rname, cfg = remote.load_remote(pack, project="demo")
    assert rname == "jetson-dev"
    assert cfg["container"] == "ds-dev"

    # Single-remote fallback when project has no `remote`
    single_pack = _write_pack(
        tmp_path / "single",
        remotes={"only-one": {"host": "192.168.1.10"}},
        projects={
            "bare": {
                "project_root": str(tmp_path / "proj"),
                "source_roots": ["app"],
            }
        },
        default_project="bare",
    )
    rname, cfg = remote.load_remote(single_pack)
    assert rname == "only-one"
    assert cfg["host"] == "192.168.1.10"


def test_load_remote_errors_are_helpful(tmp_path, monkeypatch):
    remote = _remote_mod()
    monkeypatch.delenv("PACK_PROJECT", raising=False)

    # Missing config -> RemoteError
    with pytest.raises(remote.RemoteError, match="no pack config"):
        remote.load_remote(tmp_path / "missing_pack")

    # No remotes configured
    no_rem = _write_pack(tmp_path / "norem", remotes={})
    with pytest.raises(remote.RemoteError, match="no remotes configured"):
        remote.load_remote(no_rem)

    # Multiple remotes and project has no `remote`
    multi = _write_pack(
        tmp_path / "multi",
        remotes=_default_remotes(),
        projects={
            "bare": {
                "project_root": str(tmp_path / "proj"),
                "source_roots": ["app"],
            }
        },
        default_project="bare",
    )
    with pytest.raises(remote.RemoteError, match="jetson-dev"):
        remote.load_remote(multi)

    # Unknown remote / unknown project / missing host
    pack = _write_pack(
        tmp_path / "bad",
        remotes={"broken": {"host": ""}},
    )
    with pytest.raises(remote.RemoteError, match="unknown remote"):
        remote.load_remote(pack, "nope")
    with pytest.raises(remote.RemoteError, match="unknown project"):
        remote.load_remote(pack, project="nope")
    with pytest.raises(remote.RemoteError, match="host"):
        remote.load_remote(pack, "broken")


def test_build_ssh_command_container_and_host_only(tmp_path):
    remote = _remote_mod()
    cfg = _default_remotes()["jetson-dev"]
    ctrl = tmp_path / "ssh"

    cmd = remote.build_ssh_command(
        cfg,
        ["pytest", "-q", "tests/unit"],
        cwd="deepstream",
        extra_env={"MODE": "test", "NEW_VAR": "a b"},
        control_dir=ctrl,
    )
    assert cmd[:6] == [
        "ssh",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        "BatchMode=yes",
        "-o",
    ]
    assert "ControlMaster=auto" in cmd
    assert "ControlPersist=120s" in cmd
    assert f"ControlPath={ctrl / 'cm-%C'}" in cmd
    assert "-p" in cmd and cmd[cmd.index("-p") + 1] == "2222"
    assert "-i" in cmd and "~" not in cmd[cmd.index("-i") + 1]
    assert cmd[-2] == "nvidia@10.0.0.50"

    inner_argv = shlex.split(cmd[-1])
    assert inner_argv[:3] == ["docker", "exec", "-i"]
    assert inner_argv[inner_argv.index("-w") + 1] == "/workspace/deepstream"
    env_pairs = [inner_argv[i + 1] for i, tok in enumerate(inner_argv) if tok == "-e"]
    assert "CUDA_VISIBLE_DEVICES=0" in env_pairs
    assert "MODE=test" in env_pairs
    assert "NEW_VAR=a b" in env_pairs
    assert inner_argv[-4:] == ["ds-dev", "sh", "-lc", "pytest -q tests/unit"]

    # host_only=True bypasses docker exec and uses absolute cwd override
    host_cmd = remote.build_ssh_command(
        cfg,
        "uname -a",
        host_only=True,
        cwd="/opt/custom dir",
        extra_env={"MODE": "host"},
        control_dir=ctrl,
        batch_mode=False,
    )
    assert "BatchMode=yes" not in host_cmd
    assert "docker" not in host_cmd[-1]
    assert host_cmd[-1].startswith("cd '/opt/custom dir' && export ")
    assert "MODE=host" in host_cmd[-1]
    assert host_cmd[-1].endswith("&& uname -a")


def test_probe_remote_allows_protected_and_parses_tools(tmp_path):
    remote = _remote_mod()
    pack = _write_pack(tmp_path, remotes=_default_remotes())
    seen_cmds: list[list[str]] = []

    seen_timeouts: list[int | None] = []

    def fake_runner(cmd, **kwargs):
        seen_cmds.append(cmd)
        seen_timeouts.append(kwargs["timeout"])
        assert kwargs["capture_output"] is True
        assert kwargs["text"] is True
        lines = ["OS=Linux aarch64"]
        for idx, tool in enumerate(remote.PROBE_TOOLS):
            lines.append(
                f"TOOL:{tool}={f'/usr/bin/{tool}' if idx % 2 == 0 else 'missing'}"
            )
        return SimpleNamespace(returncode=0, stdout="\n".join(lines), stderr="")

    # Protected target MUST be allowed by probe
    report = remote.probe_remote(pack, "jetson-live", timeout=12, runner=fake_runner)
    assert seen_timeouts[-1] == 12
    assert report["name"] == "jetson-live"
    assert report["host"] == "10.0.0.99"
    assert report["container"] == ""
    assert report["reachable"] is True
    assert report["os"] == "Linux aarch64"
    assert report["exit_code"] == 0
    assert report["tools"]["gcc"] == "/usr/bin/gcc"
    assert report["tools"]["g++"] == ""
    assert "gcc" in report["available"]
    assert "g++" in report["missing"]
    assert len(report["available"]) + len(report["missing"]) == len(remote.PROBE_TOOLS)
    assert "docker" not in seen_cmds[0][-1]

    # Container target vs host_only=True
    c_report = remote.probe_remote(pack, "jetson-dev", runner=fake_runner)
    assert c_report["container"] == "ds-dev"
    assert "docker exec" in seen_cmds[1][-1]

    h_report = remote.probe_remote(
        pack, "jetson-dev", host_only=True, runner=fake_runner
    )
    assert h_report["host_only"] is True
    assert h_report["container"] == ""
    assert "docker exec" not in seen_cmds[2][-1]


def test_probe_remote_unreachable_and_timeout(tmp_path):
    remote = _remote_mod()
    pack = _write_pack(tmp_path, remotes=_default_remotes())

    def fail_runner(cmd, **kwargs):
        return SimpleNamespace(returncode=255, stdout="", stderr="Connection refused")

    res = remote.probe_remote(pack, "jetson-dev", runner=fail_runner)
    assert res["reachable"] is False
    assert res["exit_code"] == 255
    assert "Connection refused" in res["stderr"]
    assert res["available"] == []
    assert res["missing"] == list(remote.PROBE_TOOLS)

    def timeout_runner(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=5)

    t_res = remote.probe_remote(pack, "jetson-dev", timeout=5, runner=timeout_runner)
    assert t_res["reachable"] is False
    assert t_res["exit_code"] == 124
    assert "timeout" in t_res["stderr"].lower()


def test_exec_remote_protected_dry_run_and_receipt(tmp_path, monkeypatch):
    remote = _remote_mod()
    pack = _write_pack(tmp_path, remotes=_default_remotes())

    # Protected target blocked even on dry_run unless allow_protected=True
    with pytest.raises(remote.RemoteError, match="--allow-protected"):
        remote.exec_remote(pack, ["ls"], name="jetson-live")
    with pytest.raises(remote.RemoteError, match="--allow-protected"):
        remote.exec_remote(pack, ["ls"], name="jetson-live", dry_run=True)

    # dry_run does not call runner
    called = False

    def boom_runner(*args, **kwargs):
        nonlocal called
        called = True
        return SimpleNamespace(returncode=0)

    dry = remote.exec_remote(
        pack, ["echo", "hi"], name="jetson-dev", dry_run=True, runner=boom_runner
    )
    assert called is False
    assert dry["ok"] is True
    assert dry["dry_run"] is True
    assert dry["exit_code"] == 0
    assert dry["container"] == "ds-dev"
    assert isinstance(dry["ssh_command"], list)

    # Real exec with SWARM_WB writes receipt under pack/tmp/wb/<wb>/artifacts/receipts/
    monkeypatch.setenv("SWARM_WB", "wb-remote-1")
    monkeypatch.delenv("SWARM_ARTIFACTS_DIR", raising=False)

    seen_timeouts: list[int | None] = []

    def ok_runner(cmd, **kwargs):
        seen_timeouts.append(kwargs["timeout"])
        return SimpleNamespace(returncode=0, stdout="built\n", stderr="")

    res = remote.exec_remote(
        pack,
        ["cmake", "--build", "build"],
        name="jetson-dev",
        cwd="sub",
        extra_env={"NINJA_STATUS": "[%f/%t] "},
        receipt_name="remote-build",
        capture=True,
        runner=ok_runner,
    )
    assert seen_timeouts[-1] == 30
    assert res["ok"] is True
    assert res["stdout"] == "built\n"
    receipt_file = (
        pack
        / "tmp"
        / "wb"
        / "wb-remote-1"
        / "artifacts"
        / "receipts"
        / "remote-build.json"
    )
    assert receipt_file.is_file()
    payload = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert payload["remote"] == "jetson-dev"
    assert payload["host"] == "10.0.0.50"
    assert payload["container"] == "ds-dev"
    assert payload["host_only"] is False
    assert payload["command"] == ["cmake", "--build", "build"]
    assert payload["exit_code"] == 0
    assert "duration_seconds" in payload
    assert "timestamp" in payload

    # Without SWARM_WB or SWARM_ARTIFACTS_DIR, no receipt is written
    monkeypatch.delenv("SWARM_WB", raising=False)
    res_no_wb = remote.exec_remote(
        pack,
        ["true"],
        name="jetson-live",
        allow_protected=True,
        receipt_name="ignored",
        runner=ok_runner,
    )
    assert res_no_wb["ok"] is True
    assert "receipt_path" not in res_no_wb


def test_cli_list_probe_exec_and_error_cases(tmp_path, monkeypatch, capsys):
    remote = _remote_mod()
    pack = _write_pack(tmp_path, remotes=_default_remotes())
    monkeypatch.setattr(remote, "PACK", pack)
    monkeypatch.delenv("PACK_PROJECT", raising=False)

    # --help exits 0
    with pytest.raises(SystemExit) as help_exc:
        remote.main(["--help"])
    assert help_exc.value.code == 0
    capsys.readouterr()

    # list --json
    assert remote.main(["list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert set(listed) == {"jetson-dev", "jetson-live"}

    # probe --json (reachable vs unreachable)
    monkeypatch.setattr(
        remote.subprocess,
        "run",
        lambda cmd, **kw: SimpleNamespace(
            returncode=0, stdout="OS=Linux aarch64\nTOOL:gcc=/usr/bin/gcc\n", stderr=""
        ),
    )
    assert remote.main(["probe", "jetson-dev", "--json"]) == 0
    probed = json.loads(capsys.readouterr().out)
    assert probed["reachable"] is True
    assert probed["tools"]["gcc"] == "/usr/bin/gcc"

    monkeypatch.setattr(
        remote.subprocess,
        "run",
        lambda cmd, **kw: SimpleNamespace(
            returncode=255, stdout="", stderr="ssh: connect failed"
        ),
    )
    assert remote.main(["probe", "jetson-dev"]) == 1
    capsys.readouterr()

    # exec missing `-- <cmd...>` -> 1
    assert remote.main(["exec", "jetson-dev"]) == 1
    assert "requires `-- <cmd...>`" in capsys.readouterr().err

    # exec unknown remote -> 1
    assert remote.main(["exec", "unknown-box", "--", "ls"]) == 1
    assert "unknown remote" in capsys.readouterr().err

    # exec protected blocked -> 1
    assert remote.main(["exec", "jetson-live", "--", "ls"]) == 1
    assert "--allow-protected" in capsys.readouterr().err

    # exec `--` preserves flags in remote command and propagates exact exit code
    seen: list[list[str]] = []

    def fake_exec(cmd, **kw):
        seen.append(cmd)
        return SimpleNamespace(returncode=42, stdout="out", stderr="err")

    monkeypatch.setattr(remote.subprocess, "run", fake_exec)
    monkeypatch.setenv("SWARM_WB", "wb-cli")
    code = remote.main(
        [
            "exec",
            "jetson-live",
            "--allow-protected",
            "--cwd",
            "/tmp",
            "--receipt",
            "cli-run",
            "--json",
            "--",
            "ls",
            "-la",
            "--color=never",
        ]
    )
    assert code == 42
    exec_out = json.loads(capsys.readouterr().out)
    assert exec_out["exit_code"] == 42
    assert "ls -la --color=never" in seen[0][-1]
    assert (
        pack / "tmp" / "wb" / "wb-cli" / "artifacts" / "receipts" / "cli-run.json"
    ).is_file()


def test_exec_artifacts_dir_and_timeout_and_cli_text_outputs(
    tmp_path, monkeypatch, capsys
):
    remote = _remote_mod()
    pack = _write_pack(tmp_path, remotes=_default_remotes())
    monkeypatch.setattr(remote, "PACK", pack)
    monkeypatch.delenv("SWARM_WB", raising=False)
    monkeypatch.delenv("PACK_PROJECT", raising=False)

    # SWARM_ARTIFACTS_DIR overrides receipt location
    art_dir = tmp_path / "custom_art"
    monkeypatch.setenv("SWARM_ARTIFACTS_DIR", str(art_dir))
    res = remote.exec_remote(
        pack,
        "echo ok",
        name="jetson-dev",
        receipt_name="custom",
        runner=lambda cmd, **kw: SimpleNamespace(returncode=0),
    )
    assert res["receipt_path"] == str(art_dir / "receipts" / "custom.json")
    assert (art_dir / "receipts" / "custom.json").is_file()

    # TimeoutExpired raises RemoteError
    def timeout_exec(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=4)

    with pytest.raises(remote.RemoteError, match="timed out"):
        remote.exec_remote(
            pack, ["sleep", "10"], name="jetson-dev", timeout=4, runner=timeout_exec
        )

    # Text `list`, subcommand `--help`, and `--dry-run`
    assert remote.main(["list"]) == 0
    list_out = capsys.readouterr().out
    assert "jetson-dev" in list_out
    assert "protected" in list_out

    for sub in ("list", "probe", "exec"):
        with pytest.raises(SystemExit) as sub_help:
            remote.main([sub, "--help"])
        assert sub_help.value.code == 0
        capsys.readouterr()

    assert remote.main(["exec", "jetson-dev", "--dry-run", "--", "uname", "-a"]) == 0
    dry_out = capsys.readouterr().out
    assert "docker exec -i" in dry_out


def test_long_pack_path_uses_short_control_socket_dir(tmp_path):
    remote = _remote_mod()
    deep_pack = tmp_path / ("very_long_directory_segment_" * 3) / "pack"
    cdir = remote._short_control_dir(deep_pack)
    assert len(str(cdir / "cm-")) + 58 <= 104


def test_container_root_overrides_host_remote_root_only_inside_container():
    remote = _remote_mod()
    cfg = {
        "host": "jetson.local",
        "user": "dev",
        "remote_root": "/host/checkout",
        "container": "app-dev",
        "container_root": "/workspace",
    }
    in_c = remote.build_ssh_command(cfg, ["ls"], cwd="custom-lib")
    assert "-w /workspace/custom-lib" in in_c[-1]
    on_h = remote.build_ssh_command(cfg, ["ls"], cwd="custom-lib", host_only=True)
    assert "cd /host/checkout/custom-lib" in on_h[-1]
