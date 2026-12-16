"""CLI guidance contract: every failure teaches ERROR, EXPECTED, and NEXT."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]
ROLES = (
    "planner-lead",
    "builder",
    "verifier",
    "coder",
    "test-reviewer",
    "refactorer",
    "architect",
)


def _run(
    tool: str,
    *args: str,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    environment = dict(os.environ)
    environment.pop("PACK_PROJECT", None)
    environment.update(env or {})
    return subprocess.run(
        [sys.executable, str(PACK / "tools" / tool), *map(str, args)],
        cwd=PACK,
        capture_output=True,
        text=True,
        env=environment,
        check=False,
    )


def _git(repo: Path, *args: str) -> None:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    (repo / "app.py").write_text("def value():\n    return 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(
        repo,
        "-c",
        "user.name=guidance",
        "-c",
        "user.email=guidance@example.com",
        "commit",
        "-q",
        "-m",
        "initial",
    )


def test_sf_unknown_command_lists_valid_commands_with_guidance():
    result = _run("sf.py", "wat")

    assert result.returncode != 0
    err = result.stderr
    assert "ERROR [sf]:" in err
    assert "unknown command 'wat'" in err
    assert "did you mean" in err
    assert "gate" in err and "vault" in err
    assert "EXPECTED: one of:" in err
    assert "queue" in err
    assert "NEXT: python3 tools/sf.py --help" in err

    help_result = _run("sf.py", "--help")
    assert help_result.returncode == 0
    assert "quick order:" in help_result.stdout


def test_workbench_missing_workbench_suggests_create():
    result = _run("workbench.py", "env", "missing-wb-guidance-p1")

    assert result.returncode != 0
    err = result.stderr
    assert "ERROR [workbench]:" in err
    assert "workbench not found" in err
    assert "EXPECTED: existing workbench created via sf wb create" in err
    assert (
        "NEXT: python3 tools/sf.py wb create <wb-id> --project <p> --worktree"
        in err
    )


def test_task_queue_claim_missing_goal_suggests_init(tmp_path):
    queue_pack = tmp_path / "pack"
    queue_pack.mkdir()

    result = _run(
        "task_queue.py", "claim", "missing-goal", "--pack", str(queue_pack)
    )

    assert result.returncode != 0
    err = result.stderr
    assert "ERROR [queue]:" in err
    assert "EXPECTED: initialized queue directory for <goal-id>" in err
    assert (
        "NEXT: python3 tools/sf.py queue init <goal-id> --project <p>" in err
    )


def test_task_queue_invalid_transition_explains_lifecycle(tmp_path):
    queue_pack = tmp_path / "pack"
    queue_pack.mkdir()
    assert (
        _run(
            "task_queue.py", "init", "goal1", "--pack", str(queue_pack)
        ).returncode
        == 0
    )
    tasks = [
        {
            "task_id": "T01",
            "title": "first",
            "write_scope": ["app/x.py"],
            "test_scope": ["tests/test_x.py"],
            "depends_on": [],
        }
    ]
    loaded = _run(
        "task_queue.py",
        "load",
        "goal1",
        json.dumps(tasks),
        "--pack",
        str(queue_pack),
    )
    assert loaded.returncode == 0, loaded.stderr

    result = _run(
        "task_queue.py",
        "complete",
        "goal1",
        "T01",
        "--commit-sha",
        "abc123",
        "--pack",
        str(queue_pack),
    )

    assert result.returncode != 0
    err = result.stderr
    assert "ERROR [queue]:" in err
    assert "EXPECTED:" in err
    assert "ready/ -> claim -> active/ -> complete -> merge_queue/ -> land -> landed/" in err
    assert "current state: ready/" in err
    assert (
        "NEXT: python3 tools/sf.py queue status <goal-id> --project <p>" in err
    )


def test_task_queue_malformed_load_prints_task_schema(tmp_path):
    queue_pack = tmp_path / "pack"
    queue_pack.mkdir()
    assert (
        _run(
            "task_queue.py", "init", "goal1", "--pack", str(queue_pack)
        ).returncode
        == 0
    )

    result = _run(
        "task_queue.py",
        "load",
        "goal1",
        json.dumps([{"title": "missing id"}]),
        "--pack",
        str(queue_pack),
    )

    assert result.returncode != 0
    err = result.stderr
    assert "EXPECTED:" in err
    assert "write_scope" in err
    assert "test_scope" in err
    assert "depends_on" in err
    assert "fix the task list JSON" in err
    assert "queue load <goal-id> <file>" in err


def test_integrate_train_missing_goal_suggests_init(tmp_path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    config = tmp_path / "pack.json"
    config.write_text(
        json.dumps(
            {
                "selector_env": "PACK_PROJECT",
                "default_project": "demo",
                "projects": {
                    "demo": {
                        "project_root": str(repo),
                        "source_roots": ["."],
                        "artifacts_root": "<PACK>/tmp/demo",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    result = _run(
        "integrate.py",
        "train",
        "missing-goal",
        "--project",
        "demo",
        "--json",
        env={"SWARM_CONFIG": str(config)},
    )

    assert result.returncode != 0
    err = result.stderr
    assert "ERROR [integrate]:" in err
    assert "EXPECTED:" in err
    assert "swarm/missing-goal" in err
    assert (
        "NEXT: python3 tools/sf.py integrate init missing-goal --project <p>"
        in err
    )


def test_vault_sync_mark_without_ack_on_drift_has_guidance(tmp_path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    vault = tmp_path / "vault"
    vault.mkdir()
    config = tmp_path / "pack.json"
    config.write_text(
        json.dumps(
            {
                "selector_env": "PACK_PROJECT",
                "default_project": "demo",
                "projects": {
                    "demo": {
                        "project_root": str(repo),
                        "sidecar_root": str(vault),
                        "source_roots": ["."],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    env = {"SWARM_CONFIG": str(config)}
    marked = _run(
        "vault.py",
        "sync",
        "--project",
        "demo",
        "--mark",
        "--json",
        env=env,
    )
    assert marked.returncode == 0, marked.stderr

    (repo / "app.py").write_text("def value():\n    return 2\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(
        repo,
        "-c",
        "user.name=guidance",
        "-c",
        "user.email=guidance@example.com",
        "commit",
        "-q",
        "-m",
        "drift",
    )

    result = _run(
        "vault.py",
        "sync",
        "--project",
        "demo",
        "--mark",
        "--json",
        env=env,
    )

    assert result.returncode != 0
    err = result.stderr
    assert "ERROR [vault]:" in err
    assert "EXPECTED: inspected drift and reconciled vault before marking" in err
    assert "--ack" in err
    assert "NEXT: python3 tools/sf.py vault sync --diff" in err
    assert "vault sync --mark --verify --ack" in err


def test_brief_bad_role_prints_valid_roles_and_help_examples():
    result = _run("brief.py", "bad-role")

    assert result.returncode != 0
    err = result.stderr
    assert "ERROR [brief]:" in err
    for role in ROLES:
        assert role in err
    assert "EXPECTED:" in err
    assert (
        "NEXT: python3 tools/sf.py brief builder --project <p> --wb <wb-id>"
        in err
    )

    help_result = _run("brief.py", "--help")
    assert help_result.returncode == 0
    assert "examples:" in help_result.stdout
    assert "python3 tools/sf.py brief builder" in help_result.stdout
