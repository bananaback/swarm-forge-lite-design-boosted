"""Contract tests for the unified `sf.py` CLI entry point."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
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


def test_sf_project_flag_forms_and_delegation(tmp_path, monkeypatch, capsys):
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

    for cmd in (
        "arch",
        "preflight",
        "export-contract",
        "wb",
        "brief",
        "native",
        "remote",
        "install",
        "selftest",
    ):
        assert sf.main([cmd, "--help"]) == 0
        target_name = Path(seen[-1][0][1]).name
        assert target_name in {
            "arch.py",
            "preflight.py",
            "export_contract.py",
            "workbench.py",
            "brief.py",
            "native",
            "remote.py",
            "install.py",
            "selftest.py",
        }

    # The retired commands are gone from the surface, not merely hidden.
    for gone in ("uml", "update"):
        assert sf.main([gone, "--help"]) == 2
        assert f"unknown command '{gone}'" in capsys.readouterr().err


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
    assert (
        calls[0][-2:]
        == [
            "validate",
        ]
        or "arch.py" in calls[0][1]
    )
    assert "parse" in calls[1]
    assert "dry" in calls[2]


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
    _write(pack / "tmp" / "other" / "keep.txt", "other")
    _write(pack / "tmp" / "wb" / "state.json", "{}")
    _write(pack / "tmp" / "uvcache" / "cached", "c")

    # --project removes the WHOLE tmp/<project>/ directory, so the dry run
    # names the directory (and warns about anything not tool-owned inside it).
    assert sf.main(["clean", "--project", "demo", "--dry-run"]) == 0
    captured = capsys.readouterr()
    assert f"would remove: {pack / 'tmp' / 'demo'}" in captured.out
    assert f"stray entry {pack / 'tmp' / 'demo' / 'keep.txt'}" in captured.err
    # --project scopes the warning scan: another project's scratch is not ours.
    assert f"stray entry {pack / 'tmp' / 'other' / 'keep.txt'}" not in captured.err
    assert (pack / "tmp" / "demo" / "keep.txt").is_file()

    # Clean demo only: the whole directory goes; other, wb, uvcache stay.
    assert sf.main(["clean", "--project", "demo"]) == 0
    assert not (pack / "tmp" / "demo").exists()
    assert (pack / "tmp" / "other" / "probe").exists()
    assert (pack / "tmp" / "wb").exists()
    assert (pack / "tmp" / "uvcache" / "cached").is_file()

    # Unknown --project has nothing to remove
    assert sf.main(["clean", "--project", "unknown"]) == 0
    assert "clean: nothing to remove" in capsys.readouterr().out

    # Clean all without --project: removes other/probe, tmp/wb, tmp/wt,
    # tmp/.slots and tmp/latest, keeps unrelated local state and the uv cache.
    _write(pack / "local" / "keep.md", "# keep\n")
    _write(pack / "tmp" / "wt" / "wt-1" / "file.txt", "x")
    _write(pack / "tmp" / ".slots" / "fast-0.lock", "")
    (pack / "tmp" / "latest").mkdir(parents=True, exist_ok=True)
    (pack / "tmp" / "latest" / "demo").symlink_to(Path("..") / "wb" / "gone")
    assert sf.main(["clean", "--all", "--dry-run"]) == 0
    assert "would remove:" in capsys.readouterr().out
    assert (pack / "tmp" / "wt" / "wt-1").exists()
    assert (pack / "tmp" / "latest" / "demo").is_symlink()

    assert sf.main(["clean", "--all"]) == 0
    assert not (pack / "tmp" / "other" / "probe").exists()
    assert not (pack / "tmp" / "wb").exists()
    assert not (pack / "tmp" / "wt").exists()
    assert not (pack / "tmp" / ".slots").exists()
    assert not (pack / "tmp" / "latest").exists()
    assert (pack / "local" / "keep.md").is_file()
    assert (pack / "tmp" / "uvcache" / "cached").is_file()


def test_sf_clean_project_removes_that_projects_workbenches_and_latest_link(
    tmp_path, monkeypatch, capsys
):
    sf = _load_sf()
    pack = tmp_path / "pack"
    monkeypatch.setattr(sf, "PACK", pack)
    monkeypatch.delenv("PACK_PROJECT", raising=False)
    _write(
        pack / "config" / "pack.json",
        json.dumps(
            {
                "default_project": "demo",
                "projects": {
                    "demo": {
                        "project_root": str(tmp_path / "proj"),
                        "artifacts_root": "<PACK>/tmp/demo",
                    },
                    "other": {
                        "project_root": str(tmp_path / "other"),
                        "artifacts_root": "<PACK>/tmp/other",
                    },
                },
            }
        ),
    )
    demo_wb = pack / "tmp" / "wb" / "demo-wb"
    _write(demo_wb / "meta.json", json.dumps({"wb_id": "demo-wb", "project": "demo"}))
    other_wb = pack / "tmp" / "wb" / "other-wb"
    _write(other_wb / "meta.json", json.dumps({"wb_id": "other-wb", "project": "other"}))
    _write(pack / "tmp" / "demo" / "receipts" / "unit.json", "{}")
    linked = pack / "tmp" / "demo-wb.bin"
    linked.write_text("x", encoding="utf-8")
    latest = pack / "tmp" / "latest"
    latest.mkdir(parents=True, exist_ok=True)
    (latest / "demo").symlink_to(Path("..") / "wb" / "demo-wb")

    assert sf.main(["clean", "--project", "demo", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert f"would remove: {demo_wb}" in out
    assert demo_wb.is_dir()

    assert sf.main(["clean", "--project", "demo"]) == 0
    assert not demo_wb.exists()
    assert not (pack / "tmp" / "demo").exists()
    assert other_wb.is_dir()
    assert not (latest / "demo").is_symlink()


def test_sf_clean_project_skips_a_workbench_that_holds_a_gate_slot(
    tmp_path, monkeypatch, capsys
):
    sf = _load_sf()
    pack = tmp_path / "pack"
    monkeypatch.setattr(sf, "PACK", pack)
    monkeypatch.delenv("PACK_PROJECT", raising=False)
    _write(
        pack / "config" / "pack.json",
        json.dumps(
            {
                "default_project": "demo",
                "projects": {
                    "demo": {
                        "project_root": str(tmp_path / "proj"),
                        "artifacts_root": "<PACK>/tmp/demo",
                    }
                },
            }
        ),
    )
    wdir = pack / "tmp" / "wb" / "busy-wb"
    _write(wdir / "meta.json", json.dumps({"wb_id": "busy-wb", "project": "demo"}))
    _write(pack / "tmp" / "demo" / "receipts" / "unit.json", "{}")

    slots = sf.workbench_tool.slots_tool
    with slots.acquire_slot(
        pack, "fast", max_slots=1, wait_seconds=1, gate="unit", wb_id="busy-wb"
    ):
        assert sf.main(["clean", "--project", "demo"]) == 0
        captured = capsys.readouterr()
        assert "active:" in captured.err
        assert "busy-wb" in captured.err
        assert "admission slot" in captured.err
        assert wdir.is_dir()
        assert not (pack / "tmp" / "demo").exists()

    assert sf.main(["clean", "--project", "demo", "--force"]) == 0
    assert not wdir.exists()


def test_sf_clean_rejects_a_project_name_that_would_escape_tmp(
    tmp_path, monkeypatch, capsys
):
    sf = _load_sf()
    pack = tmp_path / "pack"
    monkeypatch.setattr(sf, "PACK", pack)
    _write(pack / "tmp" / "demo" / "keep.txt", "keep")

    for bad in ("../escape", "a/b", ".hidden", "."):
        assert sf.main(["clean", "--project", bad]) == 2
        assert "invalid --project" in capsys.readouterr().err
    assert (pack / "tmp" / "demo" / "keep.txt").is_file()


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

    assert sf.main(["arch", "check", "--strict", "--project", "alpha"]) == 0
    assert seen[-1][0][2:] == ["check", "--strict"]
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

    assert sf.main(["arch", "check", "--project"]) == 2
    assert "--project requires a value" in capsys.readouterr().err
