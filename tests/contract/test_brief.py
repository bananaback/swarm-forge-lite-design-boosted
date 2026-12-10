"""Contract tests for ``tools/brief.py``.

A brief is a role packet rendered from the pack config: the role's rules, the
resolved project paths, the gates that exist, and the commands to run. It is
independent of any coordination layer — there is no board or task to resolve, so
the surface is `brief <role> [--project <p>] [--wb <id>] [--json]`.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[2]

ROLES = (
    "planner-lead",
    "builder",
    "verifier",
    "coder",
    "test-reviewer",
    "refactorer",
    "architect",
)


def _brief_module():
    spec = importlib.util.spec_from_file_location("brief", PACK / "tools" / "brief.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _setup_pack(tmp_path: Path) -> tuple[Path, Path]:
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


def _use(monkeypatch, pack: Path) -> None:
    brief = _brief_module()
    monkeypatch.setattr(brief, "PACK", pack)
    monkeypatch.delenv("PACK_PROJECT", raising=False)
    monkeypatch.delenv("SWARM_WB", raising=False)
    return brief


def test_help_exits_zero(run_tool):
    result = run_tool("tools/brief.py", "--help")

    assert result.returncode == 0, result.stderr
    for role in ROLES:
        assert role in result.stdout


def test_the_coordination_roles_and_flags_are_gone(run_tool):
    """The pack dropped the board and the consultant: no flags, no role."""
    result = run_tool("tools/brief.py", "--help")

    assert result.returncode == 0
    assert "--board" not in result.stdout
    assert "--task" not in result.stdout
    assert "consultant" not in result.stdout


@pytest.mark.parametrize("role", ROLES)
def test_every_role_renders_paths_gates_and_commands(role, tmp_path, monkeypatch, capsys):
    pack, proj = _setup_pack(tmp_path)
    brief = _use(monkeypatch, pack)

    assert brief.main([role, "--wb", "wb-01"]) == 0
    out = capsys.readouterr().out

    assert f"# Brief: {role}" in out
    assert str(proj) in out
    assert "available_gates:" in out
    assert "## Commands" in out
    assert "wb_status:" in out


def test_the_brief_names_the_workbench_it_will_use(tmp_path, monkeypatch, capsys):
    pack, _ = _setup_pack(tmp_path)
    brief = _use(monkeypatch, pack)

    assert brief.main(["coder", "--wb", "not-created"]) == 0
    out = capsys.readouterr().out
    assert "NOT CREATED" in out
    assert "wb create not-created" in out


def test_an_existing_workbench_reports_ready(tmp_path, monkeypatch, capsys):
    pack, _ = _setup_pack(tmp_path)
    wdir = pack / "tmp" / "wb" / "wb-01"
    wdir.mkdir(parents=True)
    (wdir / "meta.json").write_text('{"wb_id": "wb-01"}', encoding="utf-8")
    brief = _use(monkeypatch, pack)

    assert brief.main(["coder", "--wb", "wb-01"]) == 0

    assert "wb_status: ready" in capsys.readouterr().out


def test_json_payload_carries_the_fields_a_caller_needs(tmp_path, monkeypatch, capsys):
    pack, proj = _setup_pack(tmp_path)
    brief = _use(monkeypatch, pack)

    assert brief.main(["verifier", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)

    assert payload["role"] == "verifier"
    assert payload["project"] == "demo"
    assert payload["paths"]["project_root"] == str(proj)
    assert isinstance(payload["commands"], list) and payload["commands"]
    assert "task" not in payload
    assert "contract" not in payload


def test_the_default_project_is_selected_when_none_is_passed(
    tmp_path, monkeypatch, capsys
):
    pack, _ = _setup_pack(tmp_path)
    brief = _use(monkeypatch, pack)

    assert brief.main(["coder"]) == 0

    assert "project=demo" in capsys.readouterr().out


def test_an_unknown_role_is_a_usage_error(tmp_path, monkeypatch):
    pack, _ = _setup_pack(tmp_path)
    brief = _use(monkeypatch, pack)

    with pytest.raises(SystemExit) as exc:
        brief.main(["not-a-role"])

    assert exc.value.code == 2


def test_a_missing_config_is_reported_not_traced(tmp_path, monkeypatch, capsys):
    pack = tmp_path / "empty-pack"
    pack.mkdir()
    brief = _use(monkeypatch, pack)

    assert brief.main(["coder"]) == 1
    assert "brief:" in capsys.readouterr().err


def test_the_brief_stays_compact_for_every_role(tmp_path, monkeypatch):
    """Briefs are read into a context window, so they stay small on purpose."""
    pack, _ = _setup_pack(tmp_path)
    brief = _use(monkeypatch, pack)

    for role in ROLES:
        result = brief.build_brief(pack, role)
        assert result["char_count"] < 4000, role
        assert result["prompt"].strip(), role
