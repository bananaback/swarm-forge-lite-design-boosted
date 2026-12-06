"""Contract tests for ``tools/board.py``."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[2]


def _board_module():
    spec = importlib.util.spec_from_file_location("board", PACK / "tools" / "board.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_pack(tmp_path: Path, *, git_proj: bool = False) -> tuple[Path, Path]:
    pack = tmp_path / "pack"
    proj = tmp_path / "proj"
    (proj / "app").mkdir(parents=True, exist_ok=True)
    (proj / "tests" / "unit").mkdir(parents=True, exist_ok=True)
    (proj / "app" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (proj / "app" / "b.py").write_text("y = 2\n", encoding="utf-8")
    (proj / "tests" / "unit" / "test_a.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )
    if git_proj:
        subprocess.run(["git", "init"], cwd=proj, check=True, capture_output=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"],
            cwd=proj,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "Test"],
            cwd=proj,
            check=True,
            capture_output=True,
        )
        subprocess.run(["git", "add", "."], cwd=proj, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "init"],
            cwd=proj,
            check=True,
            capture_output=True,
        )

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
                        "unit_paths": "tests/unit",
                        "artifacts_root": "<PACK>/tmp/demo",
                    }
                },
                "concurrency": {"max_agents": 3, "pytest_workers_per_agent": 2},
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return pack, proj


def test_help_exits_zero(run_tool):
    result = run_tool("tools/board.py", "--help")
    assert result.returncode == 0, result.stderr
    for cmd in ("init", "add-task", "validate", "next", "claim", "verify", "status"):
        assert cmd in result.stdout


def test_init_add_task_validate_cycle_and_path_checks(tmp_path, monkeypatch, capsys):
    pack, _ = _make_pack(tmp_path)
    board = _board_module()
    monkeypatch.setattr(board, "PACK", pack)

    assert board.main(["init", "g1", "--project", "demo", "--mode", "deepseek"]) == 0
    capsys.readouterr()
    bdir = pack / "local" / "boards" / "g1"
    assert (bdir / "board.json").is_file()
    assert (bdir / "PLAN.md").is_file()

    assert (
        board.main(
            [
                "add-task",
                "g1",
                "T01",
                "--title",
                "Task one",
                "--project",
                "demo",
                "--depends-on",
                "T02",
                "--write-scope",
                "app/a.py",
            ]
        )
        == 0
    )
    assert (
        board.main(
            [
                "add-task",
                "g1",
                "T02",
                "--title",
                "Task two",
                "--project",
                "demo",
                "--depends-on",
                "T01",
                "--write-scope",
                "app/b.py",
            ]
        )
        == 0
    )
    capsys.readouterr()

    assert board.main(["validate", "g1", "--json"]) == 1
    cycle_report = json.loads(capsys.readouterr().out)
    assert any("DAG cycle detected" in err for err in cycle_report["errors"])

    assert (
        board.main(
            [
                "add-task",
                "g1",
                "T03",
                "--title",
                "Bad path",
                "--project",
                "demo",
                "--write-scope",
                "../escape.py",
            ]
        )
        == 1
    )
    capsys.readouterr()

    t03_path = bdir / "tasks" / "T03.json"
    t03_path.write_text(
        json.dumps(
            {
                "id": "T03",
                "title": "Hand edited escape",
                "project": "demo",
                "depends_on": [],
                "write_scope": ["app/../../secret.py"],
                "test_scope": [],
                "scenarios": [],
                "toolchain": "python",
                "gates": [],
                "status": "queued",
                "owner": "",
                "rejects": 0,
                "max_rejects": 2,
                "notes": "",
            }
        ),
        encoding="utf-8",
    )
    assert board.main(["validate", "g1", "--json"]) == 1
    path_report = json.loads(capsys.readouterr().out)
    assert any("escape" in err for err in path_report["errors"])


def test_disjoint_write_scope_scheduling_and_claim_overlap_refusal(
    tmp_path, monkeypatch, capsys
):
    pack, _ = _make_pack(tmp_path)
    board = _board_module()
    monkeypatch.setattr(board, "PACK", pack)

    assert board.main(["init", "g2", "--project", "demo"]) == 0
    assert (
        board.main(
            [
                "add-task",
                "g2",
                "T01",
                "--title",
                "Edit a",
                "--project",
                "demo",
                "--write-scope",
                "app/a.py",
                "--test-scope",
                "tests/unit/test_a.py",
            ]
        )
        == 0
    )
    assert (
        board.main(
            [
                "add-task",
                "g2",
                "T02",
                "--title",
                "Edit b",
                "--project",
                "demo",
                "--write-scope",
                "app/b.py",
                "--test-scope",
                "tests/unit/test_b.py",
            ]
        )
        == 0
    )
    assert (
        board.main(
            [
                "add-task",
                "g2",
                "T03",
                "--title",
                "Overlaps T01 via dir",
                "--project",
                "demo",
                "--write-scope",
                "app/a.py",
            ]
        )
        == 0
    )
    assert (
        board.main(
            [
                "add-task",
                "g2",
                "T04",
                "--title",
                "Depends on T01",
                "--project",
                "demo",
                "--depends-on",
                "T01",
                "--write-scope",
                "app/c.py",
            ]
        )
        == 0
    )
    capsys.readouterr()

    assert board.main(["approve", "g2"]) == 0
    capsys.readouterr()

    assert board.main(["next", "g2", "--json"]) == 0
    wave1 = json.loads(capsys.readouterr().out)
    assert wave1["ready_ids"] == ["T01", "T02"]
    assert [h["id"] for h in wave1["held_back"]] == ["T03"]

    assert board.main(["claim", "g2", "T01", "--owner", "coder-1", "--wb"]) == 0
    capsys.readouterr()
    assert (pack / "tmp" / "wb" / "g2-T01").is_dir()

    assert board.main(["claim", "g2", "T03", "--owner", "coder-2"]) == 1
    assert "overlap" in capsys.readouterr().err

    assert board.main(["next", "g2", "--json"]) == 0
    wave_mid = json.loads(capsys.readouterr().out)
    assert wave_mid["ready_ids"] == ["T02"]
    assert [h["id"] for h in wave_mid["held_back"]] == ["T03"]

    assert board.main(["complete", "g2", "T01"]) == 0
    capsys.readouterr()

    assert board.main(["next", "g2", "--json"]) == 0
    wave2 = json.loads(capsys.readouterr().out)
    assert wave2["ready_ids"] == ["T02", "T03", "T04"]


def test_atomic_concurrent_claim_allows_only_one_overlapping_owner(
    tmp_path, monkeypatch
):
    pack, _ = _make_pack(tmp_path)
    board = _board_module()
    monkeypatch.setattr(board, "PACK", pack)

    board.init_board(pack, "g-race", project="demo")
    board.add_task(
        pack, "g-race", "T01", title="One", project="demo", write_scope=["app/shared"]
    )
    board.add_task(
        pack,
        "g-race",
        "T02",
        title="Two",
        project="demo",
        write_scope=["app/shared/sub.py"],
    )

    def try_claim(tid: str) -> bool:
        try:
            board.claim_task(pack, "g-race", tid, owner=f"agent-{tid}")
            return True
        except board.BoardError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(try_claim, ("T01", "T02")))

    assert outcomes.count(True) == 1
    assert outcomes.count(False) == 1
    status = board.board_status(pack, "g-race")
    by_status = {task["id"]: task["status"] for task in status["tasks"]}
    assert sorted(by_status.values()) == ["in_progress", "queued"]
    winner = next(t for t in status["tasks"] if t["status"] == "in_progress")
    loser = next(t for t in status["tasks"] if t["status"] == "queued")
    assert winner["owner"] == f"agent-{winner['id']}"
    assert winner["claimed_at"]
    assert loser["owner"] == ""
    assert "claimed_at" not in loser


def test_cross_board_concurrent_claim_race_admits_exactly_one_owner(
    tmp_path, monkeypatch
):
    pack, _ = _make_pack(tmp_path)
    board = _board_module()
    monkeypatch.setattr(board, "PACK", pack)

    for goal in ("g-race-alpha", "g-race-beta"):
        board.init_board(pack, goal, project="demo")
        board.add_task(
            pack,
            goal,
            "T01",
            title=f"Shared scope on {goal}",
            project="demo",
            write_scope=["app/shared"],
        )

    def try_claim(goal: str) -> tuple[bool, str]:
        try:
            board.claim_task(pack, goal, "T01", owner=f"agent-{goal}")
            return True, ""
        except board.BoardError as error:
            return False, str(error)

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(
            pool.map(try_claim, ("g-race-alpha", "g-race-beta"))
        )

    goals = ("g-race-alpha", "g-race-beta")
    successes = [goal for goal, (ok, _msg) in zip(goals, outcomes) if ok]
    failures = [msg for ok, msg in outcomes if not ok]
    assert len(successes) == 1, outcomes
    assert len(failures) == 1, outcomes
    assert "other board" in failures[0]

    states = {goal: board.board_status(pack, goal)["tasks"][0] for goal in goals}
    winner_goal = successes[0]
    loser_goal = next(g for g in states if g != winner_goal)
    assert states[winner_goal]["status"] == "in_progress"
    assert states[winner_goal]["owner"] == f"agent-{winner_goal}"
    assert states[loser_goal]["status"] == "queued"
    assert states[loser_goal]["owner"] == ""
    assert "claimed_at" not in states[loser_goal]
    assert board.board_status(pack, winner_goal)["board"]["status"] == "in_progress"
    assert board.board_status(pack, loser_goal)["board"]["status"] == "draft"


def test_verify_catches_out_of_scope_failing_receipts_and_rejects(
    tmp_path, monkeypatch, capsys
):
    pack, proj = _make_pack(tmp_path, git_proj=True)
    board = _board_module()
    monkeypatch.setattr(board, "PACK", pack)

    assert board.main(["init", "g3", "--project", "demo"]) == 0
    assert (
        board.main(
            [
                "add-task",
                "g3",
                "T01",
                "--title",
                "Verified task",
                "--project",
                "demo",
                "--write-scope",
                "app/a.py",
                "--test-scope",
                "tests/unit/test_a.py",
                "--gates",
                "lint",
                "unit",
            ]
        )
        == 0
    )
    assert board.main(["claim", "g3", "T01", "--owner", "coder", "--wb"]) == 0
    capsys.readouterr()

    receipts_dir = pack / "tmp" / "wb" / "g3-T01" / "artifacts" / "receipts"
    (receipts_dir / "lint.json").write_text('{"exit_code": 0}\n', encoding="utf-8")
    (receipts_dir / "unit.json").write_text('{"exit_code": 1}\n', encoding="utf-8")

    assert (
        board.main(
            [
                "verify",
                "g3",
                "T01",
                "--changed-file",
                "app/a.py",
                "app/b.py",
                "--json",
            ]
        )
        == 1
    )
    fail_res = json.loads(capsys.readouterr().out)
    assert fail_res["out_of_scope"] == ["app/b.py"]
    assert fail_res["checked_gates"]["unit"] == 1

    (receipts_dir / "unit.json").write_text('{"exit_code": 0}\n', encoding="utf-8")
    assert (
        board.main(
            [
                "receipt",
                "g3",
                "T01",
                "test-reviewer",
                "--verdict",
                "reject",
                "--notes",
                "weak oracle",
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert (
        board.main(["verify", "g3", "T01", "--changed-file", "app/a.py", "--json"]) == 1
    )
    rej_res = json.loads(capsys.readouterr().out)
    assert rej_res["reviewer_verdict"] == "reject"

    assert (
        board.main(["receipt", "g3", "T01", "test-reviewer", "--verdict", "accept"])
        == 0
    )
    capsys.readouterr()

    (proj / "app" / "a.py").write_text("x = 2\n", encoding="utf-8")
    assert board.main(["verify", "g3", "T01", "--require-reviewer", "--json"]) == 0
    ok_res = json.loads(capsys.readouterr().out)
    assert ok_res["ok"] is True
    assert ok_res["changed_files"] == ["app/a.py"]

    (proj / "app" / "b.py").write_text("y = 99\n", encoding="utf-8")
    assert board.main(["verify", "g3", "T01", "--json"]) == 1
    git_oob = json.loads(capsys.readouterr().out)
    assert git_oob["out_of_scope"] == ["app/b.py"]


def test_block_status_and_max_rejects_auto_block(tmp_path, monkeypatch, capsys):
    pack, _ = _make_pack(tmp_path)
    board = _board_module()
    monkeypatch.setattr(board, "PACK", pack)

    assert board.main(["init", "g4", "--project", "demo"]) == 0
    assert (
        board.main(
            [
                "add-task",
                "g4",
                "T01",
                "--title",
                "Flaky",
                "--project",
                "demo",
                "--write-scope",
                "app/a.py",
                "--max-rejects",
                "2",
            ]
        )
        == 0
    )
    assert (
        board.main(
            [
                "add-task",
                "g4",
                "T02",
                "--title",
                "Blocked manually",
                "--project",
                "demo",
                "--write-scope",
                "app/b.py",
            ]
        )
        == 0
    )
    assert board.main(["block", "g4", "T02", "--reason", "waiting on hardware"]) == 0
    assert (
        board.main(["receipt", "g4", "T01", "test-reviewer", "--verdict", "reject"])
        == 0
    )
    assert (
        board.main(["receipt", "g4", "T01", "test-reviewer", "--verdict", "reject"])
        == 0
    )
    capsys.readouterr()

    assert board.main(["status", "g4"]) == 0
    md = capsys.readouterr().out
    assert "blocked=2" in md
    assert "T01" in md
    assert "T02" in md


def test_board_cli_text_json_and_error_paths(tmp_path, monkeypatch, capsys):
    import pytest

    pack, _proj = _make_pack(tmp_path, git_proj=True)
    board = _board_module()
    monkeypatch.setattr(board, "PACK", pack)

    # status with no boards yet
    assert board.main(["status"]) == 0
    assert "No boards." in capsys.readouterr().out
    assert board.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []

    # Invalid IDs and path normalization guards
    with pytest.raises(board.BoardError):
        board.normalize_scope_path(123)  # type: ignore[arg-type]
    for bad_scope in ("", "a\\b", "/abs/path"):
        with pytest.raises(board.BoardError):
            board.normalize_scope_path(bad_scope)
    assert board.normalize_scope_path(".") == "."
    assert board.paths_overlap(".", "app/a.py") is True
    assert board.path_within_scope("app/a.py", ["."]) is True
    assert board.path_within_scope("app/a.py", []) is False

    # init --json, duplicate init error, empty board status
    assert board.main(["init", "g5", "--project", "demo", "--json"]) == 0
    init_data = json.loads(capsys.readouterr().out)
    assert init_data["goal_id"] == "g5"
    assert board.main(["init", "g5", "--project", "demo"]) == 1
    assert "already exists" in capsys.readouterr().err

    assert board.main(["status", "g5"]) == 0
    assert "_No tasks yet._" in capsys.readouterr().out
    assert board.main(["status"]) == 0
    assert "| g5 |" in capsys.readouterr().out

    # add-task error cases & --json
    assert (
        board.main(["add-task", "g5", "T01", "--title", "", "--project", "demo"]) == 1
    )
    capsys.readouterr()
    assert (
        board.main(
            [
                "add-task",
                "g5",
                "T01",
                "--title",
                "Self dep",
                "--project",
                "demo",
                "--depends-on",
                "T01",
            ]
        )
        == 1
    )
    capsys.readouterr()
    assert (
        board.main(
            [
                "add-task",
                "g5",
                "T01",
                "--title",
                "Bad rejects",
                "--project",
                "demo",
                "--max-rejects",
                "0",
            ]
        )
        == 1
    )
    capsys.readouterr()
    assert (
        board.main(
            [
                "add-task",
                "g5",
                "T01",
                "--title",
                "First",
                "--project",
                "demo",
                "--write-scope",
                "app/a.py",
                "--json",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["id"] == "T01"
    assert (
        board.main(["add-task", "g5", "T01", "--title", "Dup", "--project", "demo"])
        == 1
    )
    capsys.readouterr()

    # Non-json validate, approve, next, claim, verify, block, complete, receipt
    assert board.main(["validate", "g5"]) == 0
    assert "valid (1 task(s))" in capsys.readouterr().out
    assert board.main(["approve", "g5", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "approved"
    assert board.main(["next", "g5"]) == 0
    assert "| T01 |" in capsys.readouterr().out

    assert board.main(["claim", "g5", "T01", "--owner", "dev", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "in_progress"
    assert board.main(["claim", "g5", "T01", "--owner", "dev2"]) == 1
    assert "expected 'queued'" in capsys.readouterr().err
    assert board.main(["claim", "g5", "NOPE"]) == 1
    capsys.readouterr()

    # next with no ready tasks (T01 is in_progress)
    assert board.main(["next", "g5"]) == 0
    assert "No ready non-overlapping tasks." in capsys.readouterr().out

    # verify non-json ok with SWARM_ARTIFACTS_DIR fallback & all-receipts scan
    art_dir = tmp_path / "ext_art"
    (art_dir / "receipts").mkdir(parents=True)
    (art_dir / "receipts" / "unit.json").write_text(
        '{"exit_code": 0}\n', encoding="utf-8"
    )
    monkeypatch.setenv("SWARM_ARTIFACTS_DIR", str(art_dir))
    monkeypatch.delenv("SWARM_WB", raising=False)
    assert board.main(["verify", "g5", "T01", "--changed-file", "app/a.py"]) == 0
    assert "verified g5/T01" in capsys.readouterr().out

    # Invalid receipt JSON & --require-reviewer missing
    (art_dir / "receipts" / "broken.json").write_text("{bad", encoding="utf-8")
    assert (
        board.main(
            [
                "verify",
                "g5",
                "T01",
                "--changed-file",
                "../bad.py",
                "--require-reviewer",
            ]
        )
        == 1
    )
    err = capsys.readouterr().err
    assert "verify:" in err

    # block error & --json, complete --json, receipt --json
    assert board.main(["block", "g5", "T01", "--reason", "  "]) == 1
    capsys.readouterr()
    assert board.main(["block", "g5", "T01", "--reason", "blocked", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "blocked"
    assert board.main(["complete", "g5", "T01", "--notes", "finished", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "done"
    assert board.main(["status", "g5", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["board"]["status"] == "done"
    assert (
        board.main(["receipt", "g5", "T01", "coder", "--verdict", "accept", "--json"])
        == 0
    )
    assert json.loads(capsys.readouterr().out)["verdict"] == "accept"
    with pytest.raises(board.BoardError):
        board.record_receipt(pack, "g5", "T01", "coder", verdict="maybe")


def test_board_validation_catches_corrupt_files_and_bad_schemas(
    tmp_path, monkeypatch, capsys
):
    pack, _ = _make_pack(tmp_path)
    board = _board_module()
    monkeypatch.setattr(board, "PACK", pack)

    board.init_board(pack, "g6", project="demo")
    bdir = pack / "local" / "boards" / "g6"
    (bdir / "PLAN.md").unlink()
    (bdir / "board.json").write_text(
        json.dumps(
            {"goal_id": "wrong", "mode": "bad", "status": "bad", "project": 123}
        ),
        encoding="utf-8",
    )
    (bdir / "tasks" / "T01.json").write_text("{corrupt", encoding="utf-8")
    (bdir / "tasks" / "T02.json").write_text(
        json.dumps(
            {
                "id": "WRONG",
                "status": "invalid",
                "depends_on": ["T02", "MISSING"],
                "write_scope": "not-a-list",
                "test_scope": [],
                "scenarios": [],
                "gates": [],
                "rejects": True,
                "max_rejects": 0,
            }
        ),
        encoding="utf-8",
    )
    assert board.main(["validate", "g6"]) == 1
    err = capsys.readouterr().err
    assert "missing PLAN.md" in err
    assert "cannot read" in err
    assert board.main(["approve", "g6"]) == 1
    assert "cannot approve invalid board" in capsys.readouterr().err


def test_board_clean_single_all_dry_run_and_active_guard(tmp_path, monkeypatch, capsys):
    pack, _ = _make_pack(tmp_path)
    board = _board_module()
    monkeypatch.setattr(board, "PACK", pack)

    assert board.main(["clean"]) == 1
    assert "provide <goal-id> or --all" in capsys.readouterr().err
    assert board.main(["clean", "missing-goal"]) == 1
    assert "board not found" in capsys.readouterr().err

    assert board.main(["init", "g-done", "--project", "demo"]) == 0
    assert (
        board.main(
            [
                "add-task",
                "g-done",
                "T01",
                "--title",
                "Finished task",
                "--project",
                "demo",
                "--write-scope",
                "app/a.py",
            ]
        )
        == 0
    )
    assert board.main(["claim", "g-done", "T01", "--owner", "coder", "--wb"]) == 0
    assert board.main(["complete", "g-done", "T01"]) == 0

    assert board.main(["init", "g-active", "--project", "demo"]) == 0
    assert (
        board.main(
            [
                "add-task",
                "g-active",
                "T01",
                "--title",
                "Working task",
                "--project",
                "demo",
                "--write-scope",
                "app/b.py",
            ]
        )
        == 0
    )
    assert board.main(["claim", "g-active", "T01", "--owner", "coder", "--wb"]) == 0
    capsys.readouterr()

    # Refuses removing an in_progress board without --force
    assert board.main(["clean", "g-active"]) == 1
    assert "in_progress task" in capsys.readouterr().err

    # --dry-run previews removal without deleting files
    assert board.main(["clean", "g-done", "--dry-run"]) == 0
    dry_out = capsys.readouterr().out
    assert "would remove board(s): g-done" in dry_out
    assert "would remove workbench(es): g-done-T01" in dry_out
    assert (pack / "local" / "boards" / "g-done").is_dir()
    assert (pack / "tmp" / "wb" / "g-done-T01").is_dir()

    # clean --all removes inactive board + workbench and skips in_progress board
    assert board.main(["clean", "--all", "--json"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["removed"] == ["g-done"]
    assert summary["removed_workbenches"] == ["g-done-T01"]
    assert summary["skipped"] == ["g-active"]
    assert not (pack / "local" / "boards" / "g-done").exists()
    assert not (pack / "tmp" / "wb" / "g-done-T01").exists()
    assert (pack / "local" / "boards" / "g-active").is_dir()
    assert (pack / "tmp" / "wb" / "g-active-T01").is_dir()

    # --force removes active board + its workbench cleanly
    assert board.main(["clean", "g-active", "--force"]) == 0
    out = capsys.readouterr().out
    assert "removed board(s): g-active" in out
    assert "removed workbench(es): g-active-T01" in out
    assert not (pack / "local" / "boards" / "g-active").exists()
    assert not (pack / "tmp" / "wb" / "g-active-T01").exists()

    # clean --all when no boards exist prints nothing to remove
    assert board.main(["clean", "--all"]) == 0
    assert "clean: nothing to remove" in capsys.readouterr().out


def test_board_update_task_reparents_deps_scopes_and_rejects_bad_inputs(
    tmp_path, monkeypatch, capsys
):
    pack, _ = _make_pack(tmp_path)
    board = _board_module()
    monkeypatch.setattr(board, "PACK", pack)

    assert board.main(["init", "g-upd", "--project", "demo"]) == 0
    assert (
        board.main(
            [
                "add-task",
                "g-upd",
                "T01",
                "--title",
                "Runner",
                "--project",
                "demo",
                "--write-scope",
                "app/runner.py",
            ]
        )
        == 0
    )
    assert (
        board.main(
            [
                "add-task",
                "g-upd",
                "T02",
                "--title",
                "Double",
                "--project",
                "demo",
                "--write-scope",
                "app/double.py",
                "--gates",
                "unit",
            ]
        )
        == 0
    )
    capsys.readouterr()

    # Reparent T02 after T01, update title, scopes, gates, toolchain, status, notes
    assert (
        board.main(
            [
                "update-task",
                "g-upd",
                "T02",
                "--title",
                "Double W2",
                "--depends-on",
                "T01",
                "--write-scope",
                "app/double_v2.py",
                "--test-scope",
                "tests/test_double.py",
                "--scenarios",
                "S1",
                "--gates",
                "unit",
                "acceptance",
                "--toolchain",
                "local",
                "--max-rejects",
                "4",
                "--notes",
                "moved to wave 2",
                "--json",
            ]
        )
        == 0
    )
    updated = json.loads(capsys.readouterr().out)
    assert updated["title"] == "Double W2"
    assert updated["depends_on"] == ["T01"]
    assert updated["write_scope"] == ["app/double_v2.py"]
    assert updated["test_scope"] == ["tests/test_double.py"]
    assert updated["scenarios"] == ["S1"]
    assert updated["gates"] == ["unit", "acceptance"]
    assert updated["toolchain"] == "local"
    assert updated["max_rejects"] == 4
    assert updated["notes"] == "moved to wave 2"

    # --clear-depends wipes dependencies cleanly
    assert board.main(["update-task", "g-upd", "T02", "--clear-depends"]) == 0
    assert "updated task T02" in capsys.readouterr().out
    assert board.board_status(pack, "g-upd")["tasks"][1]["depends_on"] == []

    # Cycle detection still catches mutual dependencies after update-task
    assert board.main(["update-task", "g-upd", "T01", "--depends-on", "T02"]) == 0
    assert board.main(["update-task", "g-upd", "T02", "--depends-on", "T01"]) == 0
    capsys.readouterr()
    assert board.main(["validate", "g-upd"]) == 1
    assert "cycle" in capsys.readouterr().err

    # Invalid inputs rejected safely without mutating
    for bad_argv in (
        ["update-task", "g-upd", "T99", "--title", "Missing"],
        ["update-task", "g-upd", "T01", "--title", "   "],
        ["update-task", "g-upd", "T01", "--depends-on", "T01"],
        ["update-task", "g-upd", "T01", "--depends-on", "T02", "--clear-depends"],
        ["update-task", "g-upd", "T01", "--write-scope", "/abs.py"],
        ["update-task", "g-upd", "T01", "--max-rejects", "0"],
        ["update-task", "g-upd", "T01", "--toolchain", "   "],
    ):
        assert board.main(bad_argv) == 1
        assert "board:" in capsys.readouterr().err


def test_task_research_focus_add_update_clear_and_validate(
    tmp_path, monkeypatch, capsys
):
    pack, _ = _make_pack(tmp_path)
    board = _board_module()
    monkeypatch.setattr(board, "PACK", pack)

    assert board.main(["init", "g-res", "--project", "demo"]) == 0
    assert (
        board.main(
            [
                "add-task",
                "g-res",
                "T01",
                "--title",
                "Add feature via external SDK",
                "--write-scope",
                "app/a.py",
                "--research",
                "verify v3 streaming API & breaking changes",
                "--json",
            ]
        )
        == 0
    )
    capsys.readouterr()
    t1 = board.add_task(
        pack,
        "g-res",
        "T02",
        title="Plain refactor",
        write_scope=["app/b.py"],
    )
    assert "research" not in t1

    assert (
        board.main(
            [
                "update-task",
                "g-res",
                "T01",
                "--research",
                "check upstream deadlock issues",
                "--json",
            ]
        )
        == 0
    )
    upd = json.loads(capsys.readouterr().out)
    assert upd["research"] == "check upstream deadlock issues"
    assert board.main(["validate", "g-res"]) == 0
    capsys.readouterr()

    assert board.main(["update-task", "g-res", "T01", "--research", "none"]) == 0
    capsys.readouterr()
    status = board.board_status(pack, "g-res")
    t01_disk = next(t for t in status["tasks"] if t["id"] == "T01")
    assert "research" not in t01_disk

    t01_path = pack / "local" / "boards" / "g-res" / "tasks" / "T01.json"
    raw = json.loads(t01_path.read_text(encoding="utf-8"))
    raw["research"] = True
    t01_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")
    assert board.main(["validate", "g-res"]) == 0
    capsys.readouterr()

    for bad_val in (123, "   "):
        raw["research"] = bad_val
        t01_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")
        assert board.main(["validate", "g-res"]) == 1
        assert "non-empty string or boolean" in capsys.readouterr().err


def test_cross_board_scope_locking_release_and_taskboard_sync(
    tmp_path, monkeypatch, capsys
):
    pack, proj = _make_pack(tmp_path)
    board = _board_module()
    monkeypatch.setattr(board, "PACK", pack)

    # Pre-seed TASKBOARD.md with custom operator notes outside markers
    tb_path = proj / "TASKBOARD.md"
    tb_path.write_text(
        "# Taskboard\n\n"
        "<!-- SWARMFORGE:TASKBOARD:START -->\n"
        "stale\n"
        "<!-- SWARMFORGE:TASKBOARD:END -->\n\n"
        "## Custom Notes\n\nKeep this manual note.\n",
        encoding="utf-8",
    )

    board.init_board(pack, "g-alpha", project="demo")
    board.add_task(pack, "g-alpha", "T01", title="Edit A", write_scope=["app/a.py"])
    board.init_board(pack, "g-beta", project="demo")
    board.add_task(pack, "g-beta", "T01", title="Conflict A", write_scope=["app/a.py"])
    board.add_task(pack, "g-beta", "T02", title="Safe B", write_scope=["app/b.py"])

    claimed = board.claim_task(pack, "g-alpha", "T01", owner="frontier-1")
    assert claimed["status"] == "in_progress"
    assert "claimed_at" in claimed

    # Auto-sync updated TASKBOARD.md while preserving custom notes
    tb_text = tb_path.read_text(encoding="utf-8")
    assert "frontier-1" in tb_text
    assert "`app/a.py`" in tb_text
    assert "Keep this manual note." in tb_text

    # next_tasks on g-beta holds back T01 due to cross-board conflict, keeps T02 ready
    nxt = board.next_tasks(pack, "g-beta")
    assert nxt["ready_ids"] == ["T02"]
    assert nxt["held_back"] == [
        {
            "id": "T01",
            "reason": "overlaps other board",
            "conflicts_with": ["g-alpha/T01"],
        }
    ]

    # claim_task on g-beta/T01 fails loudly due to cross-board conflict
    assert board.main(["claim", "g-beta", "T01", "--owner", "frontier-2"]) == 1
    assert "other board" in capsys.readouterr().err

    # Release g-alpha/T01 -> g-beta/T01 becomes claimable
    assert (
        board.main(["release", "g-alpha", "T01", "--reason", "handoff", "--json"]) == 0
    )
    released = json.loads(capsys.readouterr().out)
    assert released["status"] == "queued"
    assert released["owner"] == ""
    assert "released: handoff" in released["notes"]

    assert board.main(["claim", "g-beta", "T01", "--owner", "frontier-2", "--json"]) == 0
    claimed_beta = json.loads(capsys.readouterr().out)
    assert claimed_beta["status"] == "in_progress"

    # Explicit sync CLI
    assert board.main(["sync", "--project", "demo", "--json"]) == 0
    sync_out = json.loads(capsys.readouterr().out)
    assert Path(sync_out["synced"]) == tb_path.resolve()
    assert "frontier-2" in tb_path.read_text(encoding="utf-8")


def test_release_task_rejects_queued_and_done_and_releases_blocked(
    tmp_path, monkeypatch, capsys
):
    pack, _ = _make_pack(tmp_path)
    board = _board_module()
    monkeypatch.setattr(board, "PACK", pack)

    board.init_board(pack, "g-rel", project="demo")
    board.add_task(
        pack,
        "g-rel",
        "T01",
        title="Releasable",
        project="demo",
        write_scope=["app/a.py"],
        notes="pre-existing context",
    )

    # queued task cannot be released (API raises, CLI reports and exits 1)
    with pytest.raises(board.BoardError, match="expected 'in_progress' or 'blocked'"):
        board.release_task(pack, "g-rel", "T01")
    assert board.main(["release", "g-rel", "T01"]) == 1
    assert "expected 'in_progress' or 'blocked'" in capsys.readouterr().err
    on_disk = json.loads(
        (pack / "local" / "boards" / "g-rel" / "tasks" / "T01.json").read_text(
            encoding="utf-8"
        )
    )
    assert on_disk["status"] == "queued"
    assert on_disk["owner"] == ""
    assert on_disk["notes"] == "pre-existing context"

    # claimed task carries owner/claimed_at, then blocks and releases with a note
    claimed = board.claim_task(pack, "g-rel", "T01", owner="coder-1")
    assert claimed["owner"] == "coder-1"
    assert claimed["claimed_at"]
    board.block_task(pack, "g-rel", "T01", reason="waiting on upstream API")
    blocked_on_disk = json.loads(
        (pack / "local" / "boards" / "g-rel" / "tasks" / "T01.json").read_text(
            encoding="utf-8"
        )
    )
    assert blocked_on_disk["status"] == "blocked"
    assert blocked_on_disk["notes"] == "waiting on upstream API"
    assert blocked_on_disk["owner"] == "coder-1"

    assert (
        board.main(
            ["release", "g-rel", "T01", "--reason", "upstream fixed", "--json"]
        )
        == 0
    )
    released = json.loads(capsys.readouterr().out)
    assert released["status"] == "queued"
    assert released["owner"] == ""
    assert "claimed_at" not in released
    assert released["notes"].splitlines() == [
        "waiting on upstream API",
        "released: upstream fixed",
    ]

    # released task is claimable again by a different owner
    reclaimed = board.claim_task(pack, "g-rel", "T01", owner="coder-2")
    assert reclaimed["status"] == "in_progress"
    assert reclaimed["owner"] == "coder-2"

    # done task cannot be released and stays done
    board.complete_task(pack, "g-rel", "T01")
    with pytest.raises(board.BoardError, match="expected 'in_progress' or 'blocked'"):
        board.release_task(pack, "g-rel", "T01", reason="nope")
    assert board.main(["release", "g-rel", "T01", "--reason", "nope"]) == 1
    assert "is 'done'" in capsys.readouterr().err
    done_on_disk = json.loads(
        (pack / "local" / "boards" / "g-rel" / "tasks" / "T01.json").read_text(
            encoding="utf-8"
        )
    )
    assert done_on_disk["status"] == "done"


def test_release_in_progress_without_reason_preserves_existing_notes(
    tmp_path, monkeypatch
):
    pack, _ = _make_pack(tmp_path)
    board = _board_module()
    monkeypatch.setattr(board, "PACK", pack)

    board.init_board(pack, "g-rel2", project="demo")
    board.add_task(
        pack,
        "g-rel2",
        "T01",
        title="No note release",
        project="demo",
        write_scope=["app/a.py"],
        notes="keep me",
    )
    board.claim_task(pack, "g-rel2", "T01", owner="coder-1")

    released = board.release_task(pack, "g-rel2", "T01")
    assert released["status"] == "queued"
    assert released["owner"] == ""
    assert "claimed_at" not in released
    assert released["notes"] == "keep me"

    board.claim_task(pack, "g-rel2", "T01", owner="coder-2")
    released_again = board.release_task(pack, "g-rel2", "T01", reason="  ")
    assert released_again["notes"] == "keep me"


def test_sync_taskboard_out_creates_new_file_and_appends_without_markers(
    tmp_path, monkeypatch, capsys
):
    pack, proj = _make_pack(tmp_path)
    board = _board_module()
    monkeypatch.setattr(board, "PACK", pack)

    board.init_board(pack, "g-sync", project="demo")
    board.add_task(
        pack,
        "g-sync",
        "T01",
        title="Synced task",
        project="demo",
        write_scope=["app/a.py"],
    )
    board.claim_task(pack, "g-sync", "T01", owner="agent-sync")

    # explicit --out creates a brand-new TASKBOARD.md with markers
    new_out = proj / "docs" / "TASKBOARD.md"
    assert new_out.exists() is False
    assert board.main(["sync", "--out", str(new_out), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert Path(payload["synced"]) == new_out.resolve()
    created = new_out.read_text(encoding="utf-8")
    assert created.startswith("# Taskboard\n\n")
    assert created.count("<!-- SWARMFORGE:TASKBOARD:START -->") == 1
    assert created.count("<!-- SWARMFORGE:TASKBOARD:END -->") == 1
    assert "agent-sync" in created
    assert created.index("<!-- SWARMFORGE:TASKBOARD:START -->") < created.index(
        "<!-- SWARMFORGE:TASKBOARD:END -->"
    )

    # existing file without markers is appended to, preserving manual content
    manual = proj / "MANUAL.md"
    manual.write_text(
        "# Hand-maintained board\n\nOperator notes stay put.\n", encoding="utf-8"
    )
    assert board.main(["sync", "--out", str(manual)]) == 0
    assert "synced taskboard:" in capsys.readouterr().out
    appended = manual.read_text(encoding="utf-8")
    assert appended.startswith(
        "# Hand-maintained board\n\nOperator notes stay put.\n"
    )
    assert "<!-- SWARMFORGE:TASKBOARD:START -->" in appended
    assert "agent-sync" in appended

    # re-sync replaces only the marker block and adds no second block
    board.complete_task(pack, "g-sync", "T01")
    assert board.main(["sync", "--out", str(manual)]) == 0
    capsys.readouterr()
    resynced = manual.read_text(encoding="utf-8")
    assert resynced.startswith(
        "# Hand-maintained board\n\nOperator notes stay put.\n"
    )
    assert resynced.count("<!-- SWARMFORGE:TASKBOARD:START -->") == 1
    assert resynced.count("<!-- SWARMFORGE:TASKBOARD:END -->") == 1
    assert "agent-sync" not in resynced


def test_sync_taskboard_without_out_or_project_config_fails_loudly(
    tmp_path, monkeypatch, capsys
):
    pack = tmp_path / "bare-pack"
    pack.mkdir()
    board = _board_module()
    monkeypatch.setattr(board, "PACK", pack)

    with pytest.raises(
        board.BoardError, match="cannot resolve TASKBOARD.md path"
    ):
        board.sync_taskboard(pack)
    with pytest.raises(
        board.BoardError, match="cannot resolve TASKBOARD.md path"
    ):
        board.sync_taskboard(pack, project="ghost")
    assert board.main(["sync"]) == 1
    assert "cannot resolve TASKBOARD.md path" in capsys.readouterr().err
    assert board.main(["sync", "--project", "ghost", "--json"]) == 1
    assert "cannot resolve TASKBOARD.md path" in capsys.readouterr().err
    assert not list(pack.rglob("TASKBOARD.md"))


def test_board_clean_autosyncs_existing_taskboard(tmp_path, monkeypatch, capsys):
    pack, proj = _make_pack(tmp_path)
    board = _board_module()
    monkeypatch.setattr(board, "PACK", pack)

    tb_path = proj / "TASKBOARD.md"
    tb_path.write_text(
        "# Taskboard\n\n<!-- SWARMFORGE:TASKBOARD:START -->\nstale\n"
        "<!-- SWARMFORGE:TASKBOARD:END -->\n\n<!-- keep -->\n",
        encoding="utf-8",
    )

    board.init_board(pack, "g-clean-sync", project="demo")
    board.add_task(
        pack,
        "g-clean-sync",
        "T01",
        title="Board to clean",
        project="demo",
        write_scope=["app/a.py"],
    )
    board.claim_task(pack, "g-clean-sync", "T01", owner="agent-clean")
    assert "g-clean-sync" in tb_path.read_text(encoding="utf-8")

    assert board.main(["complete", "g-clean-sync", "T01"]) == 0
    assert "g-clean-sync" in tb_path.read_text(encoding="utf-8")
    capsys.readouterr()

    assert board.main(["clean", "g-clean-sync"]) == 0
    assert "removed board(s): g-clean-sync" in capsys.readouterr().out
    assert not (pack / "local" / "boards" / "g-clean-sync").exists()

    synced = tb_path.read_text(encoding="utf-8")
    assert "g-clean-sync" not in synced
    assert "<!-- keep -->" in synced
    assert "_No active boards._" in synced
    assert "_None currently active._" in synced


def test_verify_and_update_task_missing_path_and_research_normalization(
    tmp_path, monkeypatch, capsys
):
    pack, _ = _make_pack(tmp_path)
    board = _board_module()
    monkeypatch.setattr(board, "PACK", pack)

    # verify resolves a missing board/task path into a loud diagnostic
    with pytest.raises(board.BoardError, match="missing board.json"):
        board.verify_task(pack, "no-such-goal", "T01", changed_files=["app/a.py"])
    assert board.main(["verify", "no-such-goal", "T01", "--changed-file", "app/a.py"]) == 1
    assert "missing board.json" in capsys.readouterr().err

    assert board.main(["init", "g-edge", "--project", "demo"]) == 0
    assert (
        board.main(
            [
                "add-task",
                "g-edge",
                "T01",
                "--title",
                "Edge task",
                "--project",
                "demo",
                "--write-scope",
                "app/a.py",
                "--gates",
                "unit",
            ]
        )
        == 0
    )
    capsys.readouterr()

    with pytest.raises(board.BoardError, match="missing task T99"):
        board.verify_task(pack, "g-edge", "T99", changed_files=["app/a.py"])
    assert board.main(["verify", "g-edge", "T99", "--changed-file", "app/a.py"]) == 1
    assert "missing task T99" in capsys.readouterr().err
    assert board.main(["verify", "g-edge", "T01", "--changed-file", "app/a.py"]) == 1
    assert "missing workbench receipts directory" in capsys.readouterr().err

    # verify with an out-of-scope-only list reports the exact scope diagnostic
    scoped = board.verify_task(pack, "g-edge", "T01", changed_files=["app/a.py"])
    assert scoped["ok"] is False
    assert scoped["changed_files"] == ["app/a.py"]
    assert scoped["out_of_scope"] == []
    assert scoped["errors"] == [
        "missing workbench receipts directory for gate 'unit'"
    ]

    # research normalization: booleans, "none"/blank, whitespace, and rejection
    assert board._normalize_research_focus(True) == "required"
    assert board._normalize_research_focus(False) == ""
    assert board._normalize_research_focus("  None ") == ""
    assert board._normalize_research_focus("  ") == ""
    assert board._normalize_research_focus("  deep dive  ") == "deep dive"
    with pytest.raises(board.BoardError, match="non-empty string or boolean"):
        board._normalize_research_focus(42)  # type: ignore[arg-type]

    added_bool = board.add_task(
        pack,
        "g-edge",
        "T02",
        title="Required research",
        project="demo",
        write_scope=["app/b.py"],
        research=True,
    )
    assert added_bool["research"] == "required"
    added_none = board.add_task(
        pack,
        "g-edge",
        "T03",
        title="No research",
        project="demo",
        write_scope=["app/b.py"],
        research="none",
    )
    assert "research" not in added_none

    # update-task normalizes "false" to removal and rejects non-string/bool input
    board.update_task(pack, "g-edge", "T02", research="  focus area  ")
    assert board.board_status(pack, "g-edge")["tasks"][1]["research"] == "focus area"
    board.update_task(pack, "g-edge", "T02", research=False)
    assert "research" not in board.board_status(pack, "g-edge")["tasks"][1]
    with pytest.raises(board.BoardError, match="non-empty string or boolean"):
        board.update_task(pack, "g-edge", "T02", research=123)  # type: ignore[arg-type]

    # update-task on a missing task path is loud and does not create a file
    missing_path = pack / "local" / "boards" / "g-edge" / "tasks" / "T99.json"
    with pytest.raises(board.BoardError, match="missing task T99"):
        board.update_task(pack, "g-edge", "T99", title="ghost")
    assert not missing_path.exists()
    with pytest.raises(board.BoardError, match="missing board.json"):
        board.update_task(pack, "g-missing", "T01", title="ghost")
