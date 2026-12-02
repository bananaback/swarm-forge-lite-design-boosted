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
