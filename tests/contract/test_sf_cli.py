"""Contract tests for the unified `sf.py` CLI entry point."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[2]


def _load_sf():
    spec = importlib.util.spec_from_file_location("sf", PACK / "tools" / "sf.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _write(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _make_pack(
    tmp_path: Path, *, features_rel: str = "features", with_aps: bool = True
) -> tuple[Path, Path]:
    pack = tmp_path / "pack"
    project = tmp_path / "proj"
    _write(
        pack / "config" / "pack.schema.json",
        (PACK / "config" / "pack.schema.json").read_text(encoding="utf-8"),
    )
    _write(pack / "tools" / "design" / "arch.py", "# stub\n")
    if with_aps:
        _write(pack / "tools" / "aps" / "__main__.py", "# stub\n")
    config = {
        "default_project": "demo",
        "projects": {
            "demo": {
                "project_root": str(project),
                "source_roots": ["src"],
                "class_root": "src",
                "docs_root": "docs",
                "design_root": "design",
                "artifacts_root": "<PACK>/tmp/demo",
                "features": features_rel,
            }
        },
    }
    _write(pack / "config" / "pack.json", json.dumps(config))
    return pack, project


def test_sf_help_and_no_args_and_unknown_flags(monkeypatch, capsys):
    sf = _load_sf()
    monkeypatch.delenv("PACK_PROJECT", raising=False)

    assert sf.main([]) == 0
    assert "SwarmForge Lite unified CLI." in capsys.readouterr().out

    assert sf.main(["--help"]) == 0
    assert "commands:" in capsys.readouterr().out

    assert sf.main(["--bogus"]) == 2
    assert "unknown option '--bogus'" in capsys.readouterr().err

    assert sf.main(["nonexistent"]) == 2
    assert "unknown command 'nonexistent'" in capsys.readouterr().err


def test_sf_project_flag_forms_and_delegation(tmp_path, monkeypatch):
    sf = _load_sf()
    seen: list[tuple[list[str], dict[str, str]]] = []

    def fake_call(cmd, env=None):
        seen.append((list(cmd), dict(env or {})))
        return 0

    monkeypatch.setattr(subprocess, "call", fake_call)
    monkeypatch.setenv("PACK_PROJECT", "initial")
    monkeypatch.delenv("PACK_PROJECT", raising=False)

    assert sf.main(["--project", "alpha", "doctor", "--json"]) == 0
    assert os.environ["PACK_PROJECT"] == "alpha"
    assert Path(seen[-1][0][1]).name == "doctor.py"
    assert seen[-1][0][2:] == ["--json"]
    assert seen[-1][1]["PACK_PROJECT"] == "alpha"

    assert sf.main(["--project=beta", "gate", "lint", "--", "-q"]) == 0
    assert os.environ["PACK_PROJECT"] == "beta"
    assert Path(seen[-1][0][1]).name == "gate.py"
    assert seen[-1][0][2:] == ["lint", "--", "-q"]

    expected_targets = {
        "arch": "arch.py",
        "uml": "umlview",
        "board": "board.py",
        "wb": "workbench.py",
        "brief": "brief.py",
        "native": "native",
        "remote": "remote.py",
        "install": "install.py",
        "init-docs": "init_docs.py",
        "update": "update.py",
        "selftest": "selftest.py",
    }
    for cmd, target_name in expected_targets.items():
        assert sf.main([cmd, "--help"]) == 0
        assert Path(seen[-1][0][1]) == sf.DELEGATED[cmd][0]
        assert Path(seen[-1][0][1]).name == target_name
        assert seen[-1][0][2:] == ["--help"]


def test_sf_delegate_missing_target_help_and_error(tmp_path, monkeypatch, capsys):
    sf = _load_sf()
    fake_pack = tmp_path / "pack"
    fake_pack.mkdir()
    monkeypatch.setattr(sf, "PACK", fake_pack)
    monkeypatch.setattr(
        sf,
        "DELEGATED",
        {"doctor": (fake_pack / "tools" / "doctor.py", "Check install health")},
    )

    assert sf.main(["doctor", "--help"]) == 0
    assert "not installed yet" in capsys.readouterr().out

    assert sf.main(["doctor"]) == 1
    assert "not available yet" in capsys.readouterr().err


def test_sf_spec_check_runs_docs_and_aps(tmp_path, monkeypatch, capsys):
    sf = _load_sf()
    pack, project = _make_pack(tmp_path)
    _write(project / "features" / "sub" / "sample.feature", "Feature: sample\n")
    monkeypatch.setattr(sf, "PACK", pack)
    monkeypatch.setenv("PACK_PROJECT", "demo")

    calls: list[list[str]] = []

    def fake_call(cmd, env=None):
        calls.append(list(cmd))
        return 0

    def fake_run(cmd, env=None, capture_output=False, text=False, check=False):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "call", fake_call)
    monkeypatch.setattr(subprocess, "run", fake_run)

    assert sf.main(["spec", "check", "--project", "demo"]) == 0
    out = capsys.readouterr().out
    assert "1 feature file(s) parsed and IR-DRY checked" in out
    assert calls[0] == [
        sys.executable,
        str(pack / "tools" / "design" / "arch.py"),
        "docs",
        "validate",
    ]
    feature = project / "features" / "sub" / "sample.feature"
    ir_path = pack / "tmp" / "demo" / "aps" / "sub_sample.ir.json"
    dry_path = pack / "tmp" / "demo" / "aps" / "sub_sample.dry.json"
    assert calls[1] == [
        sys.executable,
        "-m",
        "aps",
        "parse",
        str(feature),
        str(ir_path),
    ]
    assert calls[2] == [
        sys.executable,
        "-m",
        "aps",
        "dry",
        str(ir_path),
        str(dry_path),
    ]


def test_sf_spec_check_handles_config_and_step_failures(tmp_path, monkeypatch, capsys):
    sf = _load_sf()
    pack, project = _make_pack(tmp_path)
    _write(project / "features" / "a.feature", "Feature: a\n")
    monkeypatch.setattr(sf, "PACK", pack)
    monkeypatch.setenv("PACK_PROJECT", "demo")

    # Unknown project -> ConfigError
    assert sf.main(["spec", "check", "--project", "missing"]) == 1
    assert "spec:" in capsys.readouterr().err

    # Docs validate failure aborts before APS
    monkeypatch.setattr(subprocess, "call", lambda cmd, env=None: 3)
    assert sf.main(["spec", "check", "--project", "demo"]) == 3

    # APS failure propagates stdout/stderr and exit code
    monkeypatch.setattr(subprocess, "call", lambda cmd, env=None: 0)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, env=None, capture_output=False, text=False, check=False: (
            subprocess.CompletedProcess(cmd, 4, stdout="bad out\n", stderr="bad err\n")
        ),
    )
    assert sf.main(["spec", "check", "--project", "demo"]) == 4
    captured = capsys.readouterr()
    assert "bad out" in captured.out
    assert "bad err" in captured.err


def test_sf_spec_aps_fallback_and_empty_features(tmp_path, monkeypatch, capsys):
    sf = _load_sf()
    pack, project = _make_pack(tmp_path, with_aps=False)
    monkeypatch.setattr(sf, "PACK", pack)
    monkeypatch.setenv("PACK_PROJECT", "demo")
    monkeypatch.setattr(subprocess, "call", lambda cmd, env=None: 0)

    # No features dir yet -> succeeds with 0
    assert sf.main(["spec", "check", "--project", "demo"]) == 0

    # Empty features dir -> prints no .feature files
    (project / "features").mkdir(parents=True)
    assert sf.main(["spec", "check", "--project", "demo"]) == 0
    assert "no .feature files" in capsys.readouterr().out

    # Valid feature without tools/aps installed
    _write(project / "features" / "ok.feature", "Feature: ok\n")
    assert sf.main(["spec", "check", "--project", "demo"]) == 0
    assert "tools/aps not installed" in capsys.readouterr().out

    # Invalid feature missing Feature:
    _write(project / "features" / "bad.feature", "Scenario: oops\n")
    assert sf.main(["spec", "check", "--project", "demo"]) == 1
    assert "missing Feature:" in capsys.readouterr().err


def test_sf_clean_dry_run_targeted_and_all(tmp_path, monkeypatch, capsys):
    sf = _load_sf()
    pack = tmp_path / "pack"
    monkeypatch.setattr(sf, "PACK", pack)
    monkeypatch.setenv("PACK_PROJECT", "demo")

    # No tmp directory yet
    assert sf.main(["clean"]) == 0
    assert "clean: nothing to remove" in capsys.readouterr().out

    # Populate tmp/demo, tmp/other, tmp/wb, tmp/uvcache
    _write(pack / "tmp" / "demo" / "mutant" / "m.py", "x = 1\n")
    _write(pack / "tmp" / "demo" / "a.dry.json", "{}")
    _write(pack / "tmp" / "demo" / "keep.txt", "keep")
    _write(pack / "tmp" / "other" / "probe" / "p.txt", "p")
    _write(pack / "tmp" / "wb" / "state.json", "{}")
    _write(pack / "tmp" / "uvcache" / "cached", "c")

    # Dry-run on demo only
    assert sf.main(["clean", "--project", "demo", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "would remove:" in out
    assert (pack / "tmp" / "demo" / "mutant").exists()

    # Clean demo only: removes demo stale files, keeps keep.txt, other, wb, uvcache
    assert sf.main(["clean", "--project", "demo"]) == 0
    assert not (pack / "tmp" / "demo" / "mutant").exists()
    assert not (pack / "tmp" / "demo" / "a.dry.json").exists()
    assert (pack / "tmp" / "demo" / "keep.txt").is_file()
    assert (pack / "tmp" / "other" / "probe").exists()
    assert (pack / "tmp" / "wb").exists()

    # Unknown --project has nothing to remove
    assert sf.main(["clean", "--project", "unknown"]) == 0
    assert "clean: nothing to remove" in capsys.readouterr().out

    # Clean all without --project: removes other/probe and tmp/wb, leaves uvcache
    _write(pack / "local" / "boards" / "g1" / "board.json", "{}")
    _write(pack / "local" / "keep.md", "# keep\n")
    assert sf.main(["clean", "--boards", "--dry-run"]) == 0
    assert "would remove:" in capsys.readouterr().out
    assert (pack / "local" / "boards" / "g1").exists()

    assert sf.main(["clean", "--boards"]) == 0
    assert not (pack / "local" / "boards").exists()
    assert (pack / "local" / "keep.md").is_file()

    _write(pack / "local" / "boards" / "g2" / "board.json", "{}")
    assert sf.main(["clean", "--all"]) == 0
    assert not (pack / "tmp" / "other" / "probe").exists()
    assert not (pack / "tmp" / "wb").exists()
    assert not (pack / "local" / "boards").exists()
    assert (pack / "local" / "keep.md").is_file()
    assert (pack / "tmp" / "uvcache" / "cached").is_file()

    # Unfinished tasks under local/boards/ warn on --dry-run, refuse without --force, remove with --force
    _write(pack / "local" / "boards" / "g3" / "board.json", "{}")
    _write(
        pack / "local" / "boards" / "g3" / "tasks" / "T01.json",
        '{"status": "in_progress"}',
    )
    assert sf.main(["clean", "--boards", "--dry-run"]) == 0
    assert "1 unfinished" in capsys.readouterr().err
    assert sf.main(["clean", "--boards"]) == 1
    assert "pass --force" in capsys.readouterr().err
    assert (pack / "local" / "boards" / "g3").is_dir()
    assert sf.main(["clean", "--boards", "--force"]) == 0
    assert not (pack / "local" / "boards").exists()


@pytest.mark.parametrize("bad_args", [["spec"], ["spec", "unknown"]])
def test_sf_spec_argparse_errors(bad_args):
    sf = _load_sf()
    with pytest.raises(SystemExit) as exc:
        sf.main(bad_args)
    assert exc.value.code == 2


def test_sf_trailing_project_flag_forwarded_via_env_before_double_dash(
    monkeypatch, capsys
):
    sf = _load_sf()
    seen: list[tuple[list[str], dict[str, str]]] = []

    def fake_call(cmd, env=None):
        seen.append((list(cmd), dict(env or {})))
        return 0

    monkeypatch.setattr(subprocess, "call", fake_call)
    monkeypatch.delenv("PACK_PROJECT", raising=False)

    assert sf.main(["uml", "validate", "--strict", "--project", "alpha"]) == 0
    assert seen[-1][0][2:] == ["validate", "--strict"]
    assert seen[-1][1]["PACK_PROJECT"] == "alpha"

    assert (
        sf.main(
            [
                "gate",
                "unit",
                "--project=beta",
                "--",
                "--project",
                "kept-literal",
            ]
        )
        == 0
    )
    assert seen[-1][0][2:] == ["unit", "--", "--project", "kept-literal"]
    assert seen[-1][1]["PACK_PROJECT"] == "beta"

    assert sf.main(["uml", "validate", "--project"]) == 2
    assert "--project requires a value" in capsys.readouterr().err


def _init_git_repo(project: Path) -> None:
    for args in (
        ["git", "init", "-q"],
        ["git", "config", "user.email", "t@e.com"],
        ["git", "config", "user.name", "Test"],
        ["git", "add", "."],
        ["git", "commit", "-q", "-m", "init"],
    ):
        subprocess.run(args, cwd=project, check=True)


def _git_out(project: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(project), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def _load_workbench():
    spec = importlib.util.spec_from_file_location(
        "workbench", PACK / "tools" / "workbench.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_sf_init_docs_help_delegates_to_init_docs(run_tool):
    result = run_tool("tools/sf.py", "init-docs", "--help")
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert result.stdout.startswith("usage: init_docs.py")
    assert "Bootstrap tracked per-repo project docs" in result.stdout


def test_sf_clean_all_removes_and_prunes_active_worktree(
    tmp_path, monkeypatch, capsys
):
    sf = _load_sf()
    pack, project = _make_pack(tmp_path)
    _write(project / "app" / "calc.py", "VALUE = 1\n")
    _init_git_repo(project)
    cfg_path = pack / "config" / "pack.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["projects"]["demo"]["isolation_mode"] = "worktree"
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    monkeypatch.setattr(sf, "PACK", pack)

    wb = _load_workbench()
    created = wb.create_workbench(pack, "wt-sf", project="demo")
    assert created["isolation_mode"] == "worktree"
    wt_repo = Path(created["worktree_path"]).resolve()
    assert wt_repo.is_dir()
    branch = created["worktree_branch"]
    assert branch == "swarm/wt-sf"

    # Commit in the worktree and fast-forward the base branch, making the
    # swarm branch merged; the worktree is still registered and active.
    (wt_repo / "app" / "merged.py").write_text("MERGED = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(wt_repo), "add", "app/merged.py"], check=True)
    subprocess.run(
        ["git", "-C", str(wt_repo), "commit", "-q", "-m", "merged"], check=True
    )
    subprocess.run(
        ["git", "-C", str(project), "merge", "--ff-only", branch], check=True
    )
    assert wt_repo in {
        Path(line.removeprefix("worktree ")).resolve()
        for line in _git_out(project, "worktree", "list", "--porcelain").splitlines()
        if line.startswith("worktree ")
    }
    assert branch in _git_out(project, "branch", "--format=%(refname:short)").split("\n")
    capsys.readouterr()

    assert sf.main(["clean", "--all"]) == 0
    out = capsys.readouterr().out
    assert f"removed: {pack / 'tmp' / 'wb'}" in out
    assert not (pack / "tmp" / "wb").exists()
    assert not wt_repo.exists()
    listed = {
        Path(line.removeprefix("worktree ")).resolve()
        for line in _git_out(project, "worktree", "list", "--porcelain").splitlines()
        if line.startswith("worktree ")
    }
    assert wt_repo not in listed
    assert listed == {project.resolve()}
    branches = _git_out(project, "branch", "--format=%(refname:short)").splitlines()
    assert branch not in branches
