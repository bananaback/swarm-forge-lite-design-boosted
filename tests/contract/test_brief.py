"""Contract tests for ``tools/brief.py``."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[2]


def _brief_module():
    spec = importlib.util.spec_from_file_location("brief", PACK / "tools" / "brief.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _board_module():
    spec = importlib.util.spec_from_file_location("board", PACK / "tools" / "board.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _setup_pack_with_task(tmp_path: Path) -> tuple[Path, Path]:
    pack = tmp_path / "pack"
    proj = tmp_path / "proj"
    (proj / "app" / "core").mkdir(parents=True, exist_ok=True)
    (proj / "docs" / "specs").mkdir(parents=True, exist_ok=True)
    (proj / "tests" / "features").mkdir(parents=True, exist_ok=True)
    cfg_path = pack / "config" / "pack.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(
        json.dumps(
            {
                "selector_env": "PACK_PROJECT",
                "default_project": "demo",
                "projects": {
                    "demo": {
                        "project_root": str(proj),
                        "source_roots": ["app"],
                        "docs_root": "docs",
                        "features": "tests/features",
                        "unit_paths": "tests/unit",
                        "artifacts_root": "<PACK>/tmp/demo",
                    }
                },
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return pack, proj


def test_help_exits_zero(run_tool):
    result = run_tool("tools/brief.py", "--help")
    assert result.returncode == 0, result.stderr
    for role in (
        "planner-lead",
        "consultant",
        "coder",
        "test-reviewer",
        "refactorer",
        "architect",
    ):
        assert role in result.stdout


@pytest.mark.parametrize(
    "role",
    [
        "planner-lead",
        "consultant",
        "coder",
        "test-reviewer",
        "refactorer",
        "architect",
    ],
)
def test_compact_brief_contains_paths_scope_and_commands_for_all_roles(
    tmp_path, monkeypatch, capsys, role
):
    pack, proj = _setup_pack_with_task(tmp_path)
    board = _board_module()
    brief = _brief_module()
    monkeypatch.setattr(board, "PACK", pack)
    monkeypatch.setattr(brief, "PACK", pack)
    monkeypatch.setattr(brief, "board_tool", board)

    board.init_board(pack, "g1", project="demo", mode="frontier-consultant")
    board.add_task(
        pack,
        "g1",
        "T01",
        title="Implement rule check",
        project="demo",
        write_scope=["app/core/rules.py"],
        test_scope=["tests/unit/test_rules.py"],
        scenarios=["Rule triggers alert"],
        toolchain="python",
        gates=["lint", "unit"],
    )

    assert brief.main([role, "--board", "g1", "--task", "T01", "--wb", "g1-T01"]) == 0
    text = capsys.readouterr().out

    assert len(text) < 2500
    assert len(text.split()) < 2500
    assert str(proj.resolve()) in text
    assert str((proj / "app").resolve()) in text
    assert str((proj / "docs" / "specs").resolve()) in text
    assert str((proj / "tests" / "features").resolve()) in text
    assert str((pack / "tmp" / "wb" / "g1-T01" / "artifacts").resolve()) in text
    assert "Implement rule check" in text
    assert "app/core/rules.py" in text
    assert "tests/unit/test_rules.py" in text
    assert "Rule triggers alert" in text
    assert "python3 tools/sf.py" in text
    if role in {"consultant", "coder", "test-reviewer", "refactorer", "architect"}:
        assert "SWARM_WB=g1-T01" in text


def test_brief_json_and_task_without_board_error(tmp_path, monkeypatch, capsys):
    pack, _ = _setup_pack_with_task(tmp_path)
    brief = _brief_module()
    monkeypatch.setattr(brief, "PACK", pack)

    assert brief.main(["coder", "--task", "T01"]) == 1
    assert "--board" in capsys.readouterr().err

    assert brief.main(["coder", "--project", "demo", "--wb", "wb-9", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["role"] == "coder"
    assert payload["wb"] == "wb-9"
    assert payload["wb_exists"] is False
    assert payload["char_count"] < 2500


def test_brief_reports_wb_existence_and_includes_configured_property_gate(
    tmp_path, monkeypatch, capsys
):
    pack, _proj = _setup_pack_with_task(tmp_path)
    cfg_path = pack / "config" / "pack.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["projects"]["demo"]["gates"] = {"property": ["python3", "-m", "pytest", "p"]}
    cfg["projects"]["demo"]["acceptance_command"] = "python3 run_acc.py"
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    brief = _brief_module()
    monkeypatch.setattr(brief, "PACK", pack)

    # Before wb exists, brief warns loudly and lists property in available_gates & test-reviewer
    assert brief.main(["test-reviewer", "--project", "demo", "--wb", "wb-x"]) == 0
    missing_text = capsys.readouterr().out
    assert "wb_status: NOT CREATED" in missing_text
    assert "property" in missing_text
    assert "unit property acceptance" in missing_text
    assert len(missing_text) < 2500

    # Once meta.json exists, wb_status switches to ready and architect sees property gate too
    meta_path = pack / "tmp" / "wb" / "wb-x" / "meta.json"
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    meta_path.write_text(json.dumps({"wb_id": "wb-x"}), encoding="utf-8")
    assert brief.main(["architect", "--project", "demo", "--wb", "wb-x"]) == 0
    ready_text = capsys.readouterr().out
    assert "wb_status: ready" in ready_text
    assert "property" in ready_text
    assert "native_mode" not in ready_text
    assert len(ready_text) < 2500


def test_brief_activates_native_mode_only_for_cpp_or_cuda_scopes(
    tmp_path, monkeypatch, capsys
):
    pack, _proj = _setup_pack_with_task(tmp_path)
    cfg_path = pack / "config" / "pack.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["projects"]["demo"]["remote"] = "gpu-dev"
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    board = _board_module()
    brief = _brief_module()
    monkeypatch.setattr(board, "PACK", pack)
    monkeypatch.setattr(brief, "PACK", pack)
    monkeypatch.setattr(brief, "board_tool", board)

    board.init_board(pack, "gn", project="demo")
    board.add_task(
        pack,
        "gn",
        "T01",
        title="Audit native plugin",
        project="demo",
        write_scope=["custom/plugin.cpp"],
        test_scope=["tests/test_plugin.cpp"],
        gates=["unit"],
    )
    assert (
        brief.main(["coder", "--board", "gn", "--task", "T01", "--wb", "gn-T01"]) == 0
    )
    native_text = capsys.readouterr().out
    assert "native_mode: enabled" in native_text
    assert "protocol/native-plugin.md" in native_text
    assert "sf.py native audit" in native_text
    assert "sf.py remote probe gpu-dev" in native_text
    assert len(native_text) < 2500

    assert brief.main(["architect", "--board", "gn", "--task", "T01", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["native_mode"] is True
    assert payload["remote"] == "gpu-dev"
    assert any("native audit" in c for c in payload["commands"])
    assert payload["char_count"] < 2500


def test_brief_errors_and_default_project_selection(tmp_path, monkeypatch, capsys):
    pack, _ = _setup_pack_with_task(tmp_path)
    brief = _brief_module()
    monkeypatch.setattr(brief, "PACK", pack)
    monkeypatch.delenv("PACK_PROJECT", raising=False)
    monkeypatch.delenv("SWARM_WB", raising=False)

    with pytest.raises(brief.BriefError):
        brief.build_brief(pack, "not-a-role")

    assert brief.main(["coder", "--project", "unknown"]) == 1
    assert "unknown project" in capsys.readouterr().err

    assert brief.main(["coder", "--board", "missing-board"]) == 1
    assert "brief:" in capsys.readouterr().err

    # Default project selected when --project omitted and no board/task
    assert brief.main(["coder"]) == 0
    text = capsys.readouterr().out
    assert "project=demo, wb=<wb-id>" in text


def test_brief_research_optional_zero_noise_and_propagation(
    tmp_path, monkeypatch, capsys
):
    pack, _ = _setup_pack_with_task(tmp_path)
    board = _board_module()
    brief = _brief_module()
    monkeypatch.setattr(board, "PACK", pack)
    monkeypatch.setattr(brief, "PACK", pack)
    monkeypatch.setattr(brief, "board_tool", board)

    board.init_board(pack, "gres", project="demo")
    board.add_task(
        pack,
        "gres",
        "T01",
        title="Plain task",
        write_scope=["app/a.py"],
        gates=["unit"],
    )
    assert brief.main(["coder", "--board", "gres", "--task", "T01", "--json"]) == 0
    plain = json.loads(capsys.readouterr().out)
    assert plain["research"] == ""
    assert plain["research_brief"] == ""
    assert "research_brief:" not in plain["prompt"]
    assert "- research:" not in plain["prompt"]

    board.add_task(
        pack,
        "gres",
        "T02",
        title="Adopt new SDK version",
        write_scope=["app/b.py"],
        gates=["unit"],
        research="verify v3 API & migration pitfalls",
    )
    board.add_task(
        pack,
        "gres",
        "T03",
        title="Investigate runtime issue",
        write_scope=["app/b.py"],
        gates=["unit"],
        research=True,
    )
    research_path = pack / "local" / "boards" / "gres" / "RESEARCH.md"
    research_path.write_text("# Research\n- verified\n", encoding="utf-8")

    assert brief.main(["coder", "--board", "gres", "--task", "T02", "--json"]) == 0
    active = json.loads(capsys.readouterr().out)
    assert active["research"] == "verify v3 API & migration pitfalls"
    assert active["research_brief"] == str(research_path.resolve())
    assert f"- research_brief: `{research_path.resolve()}`" in active["prompt"]
    assert (
        "- research: verify v3 API & migration pitfalls (follow protocol/research.md)"
        in active["prompt"]
    )
    assert active["char_count"] < 2500

    assert brief.main(["coder", "--board", "gres", "--task", "T03", "--json"]) == 0
    bool_active = json.loads(capsys.readouterr().out)
    assert bool_active["research"] == "required"
    assert "- research: required (follow protocol/research.md)" in bool_active["prompt"]


def test_brief_worktree_mode_routes_paths_and_board_verify_project_root(
    tmp_path, monkeypatch, capsys
):
    pack, proj = _setup_pack_with_task(tmp_path)
    cfg_path = pack / "config" / "pack.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["projects"]["demo"]["isolation_mode"] = "worktree"
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    worktree = tmp_path / "worktrees" / "gwt-T01"
    (worktree / "app" / "core").mkdir(parents=True)
    (worktree / "app" / "core" / "rules.py").write_text(
        "VALUE = 1\n", encoding="utf-8"
    )
    meta_path = pack / "tmp" / "wb" / "gwt-T01" / "meta.json"
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    meta_path.write_text(
        json.dumps(
            {
                "wb_id": "gwt-T01",
                "isolation_mode": "worktree",
                "worktree_path": str(worktree),
            }
        ),
        encoding="utf-8",
    )

    board = _board_module()
    brief = _brief_module()
    monkeypatch.setattr(board, "PACK", pack)
    monkeypatch.setattr(brief, "PACK", pack)
    monkeypatch.setattr(brief, "board_tool", board)
    board.init_board(pack, "gwt", project="demo")
    board.add_task(
        pack,
        "gwt",
        "T01",
        title="Worktree routed task",
        project="demo",
        write_scope=["app/core/rules.py"],
        test_scope=["tests/unit/test_rules.py"],
        gates=["unit"],
    )

    coder = brief.build_brief(pack, "coder", board_id="gwt", task_id="T01")
    assert coder["paths"]["project_root"] == str(worktree.resolve())
    assert coder["paths"]["project_root"] != str(proj.resolve())
    assert coder["paths"]["source_roots"] == [str((worktree / "app").resolve())]
    assert coder["paths"]["specs_dir"] == str((worktree / "docs" / "specs").resolve())
    assert coder["paths"]["features_dir"] == str(
        (worktree / "tests" / "features").resolve()
    )
    assert coder["paths"]["artifacts_dir"] == str(
        (pack / "tmp" / "wb" / "gwt-T01" / "artifacts").resolve()
    )

    architect = brief.build_brief(pack, "architect", board_id="gwt", task_id="T01")
    verify_cmd = next(
        cmd for cmd in architect["commands"] if "board verify gwt T01" in cmd
    )
    assert verify_cmd == (
        f"python3 tools/sf.py board verify gwt T01 --project-root {worktree.resolve()}"
    )
    assert (
        f"- project_root: `{worktree.resolve()}`" in architect["prompt"]
    )

    # Shared (non-worktree) mode keeps the project root and omits the override
    cfg["projects"]["demo"]["isolation_mode"] = "shared"
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    meta_path.unlink()
    shared = brief.build_brief(pack, "architect", board_id="gwt", task_id="T01")
    assert shared["paths"]["project_root"] == str(proj.resolve())
    assert "--project-root" not in "\n".join(shared["commands"])


def test_brief_error_guards_are_exact_and_non_mutating(
    tmp_path, monkeypatch, capsys
):
    pack, _ = _setup_pack_with_task(tmp_path)
    brief = _brief_module()
    monkeypatch.setattr(brief, "PACK", pack)

    # --task without --board names the missing flag
    assert brief.main(["coder", "--task", "T01"]) == 1
    err = capsys.readouterr().err
    assert err.strip() == "brief: --task requires --board <goal-id>"
    with pytest.raises(brief.BriefError, match=r"--task requires --board <goal-id>"):
        brief.build_brief(pack, "coder", task_id="T01")

    # unknown role lists every supported role and fails via the API and CLI parser
    with pytest.raises(brief.BriefError, match="unknown role 'wizard'"):
        brief.build_brief(pack, "wizard")
    with pytest.raises(SystemExit) as excinfo:
        brief.main(["wizard"])
    assert excinfo.value.code == 2
    cli_err = capsys.readouterr().err
    for role in (
        "planner-lead",
        "consultant",
        "coder",
        "test-reviewer",
        "refactorer",
        "architect",
    ):
        assert role in cli_err

    # unknown project names the offending project plus the configured set
    assert brief.main(["coder", "--project", "ghost"]) == 1
    project_err = capsys.readouterr().err
    assert project_err.strip() == (
        "brief: unknown project 'ghost'; known: demo"
    )
    with pytest.raises(brief.BriefError, match="unknown project 'ghost'"):
        brief.build_brief(pack, "coder", project="ghost")

    # unknown board is reported, not silently downgraded
    assert brief.main(["coder", "--board", "missing-board"]) == 1
    assert "missing board.json" in capsys.readouterr().err
    with pytest.raises(brief.BriefError, match="missing board.json"):
        brief.build_brief(pack, "coder", board_id="missing-board")
