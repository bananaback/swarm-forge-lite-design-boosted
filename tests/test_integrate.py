"""Integration tests for ``tools/integrate.py``.

Every test builds a real temporary git repository and a minimal pack config, so
staging branches, worktrees, cherry-picks, conflict isolation, and the
binary-search delta-debugging pass are exercised against real git rather than
mocks.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[1]


def _integrate_module():
    spec = importlib.util.spec_from_file_location(
        "integrate", PACK / "tools" / "integrate.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(name="integrate")
def integrate_fixture():
    return _integrate_module()


def _run_git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(
        ["git", "-C", str(repo), *map(str, args)],
        capture_output=True,
        text=True,
        check=False,
    )
    if check:
        assert result.returncode == 0, (
            f"git {' '.join(map(str, args))} failed in {repo}: {result.stderr}"
        )
    return result


def _git(repo: Path, *args: str) -> str:
    return _run_git(repo, *args).stdout.strip()


def _commit_file(repo: Path, rel_path: str, content: str, message: str) -> str:
    target = repo / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(
        repo,
        "-c",
        "user.name=fixture",
        "-c",
        "user.email=fixture@example.com",
        "commit",
        "-q",
        "-m",
        message,
    )
    return _git(repo, "rev-parse", "HEAD")


def _commit_on_branch(
    repo: Path,
    branch: str,
    start_ref: str,
    rel_path: str,
    content: str,
    message: str,
) -> str:
    _git(repo, "checkout", "-q", "-B", branch, start_ref)
    return _commit_file(repo, rel_path, content, message)


def _make_fixture(tmp_path: Path) -> tuple[Path, Path, str]:
    repo = tmp_path / "proj"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "app").mkdir()
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "app" / "calc.py").write_text(
        "def add(left, right):\n    return left + right\n", encoding="utf-8"
    )
    (repo / "design").mkdir()
    (repo / "design" / "overlay.json").write_text(
        '{"nodes": [], "edges": [], "annotations": {}}\n', encoding="utf-8"
    )
    (repo / "docs" / "specs").mkdir(parents=True)
    (repo / "docs" / "specs" / "spec.md").write_text("# spec\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(
        repo,
        "-c",
        "user.name=fixture",
        "-c",
        "user.email=fixture@example.com",
        "commit",
        "-q",
        "-m",
        "base",
    )
    base_sha = _git(repo, "rev-parse", "HEAD")

    pack = tmp_path / "pack"
    (pack / "config").mkdir(parents=True)
    config = {
        "selector_env": "PACK_PROJECT",
        "default_project": "demo",
        "projects": {
            "demo": {
                "project_root": str(repo),
                "source_roots": ["app"],
                "unit_paths": "tests/unit",
                "lint_paths": ".",
                "artifacts_root": "<PACK>/tmp/demo",
            }
        },
    }
    (pack / "config" / "pack.json").write_text(
        json.dumps(config, indent=2) + "\n", encoding="utf-8"
    )
    return pack, repo, base_sha


def test_init_staging_creates_branch_and_worktree_leaving_main_untouched(
    tmp_path, integrate
):
    pack, repo, base_sha = _make_fixture(tmp_path)

    result = integrate.init_staging(pack, "goal-1", project="demo")

    wt = Path(result["worktree_path"])
    assert result["goal_id"] == "goal-1"
    assert result["branch"] == "swarm/goal-1"
    assert result["base_sha"] == base_sha
    assert result["head_sha"] == base_sha
    assert result["project"] == "demo"
    assert wt == integrate.integration_wt_dir(pack, "goal-1")
    assert wt.is_dir()
    assert _git(wt, "rev-parse", "--abbrev-ref", "HEAD") == "swarm/goal-1"
    assert _git(wt, "rev-parse", "HEAD") == base_sha

    # The staging branch exists in the repository, while main and the main
    # checkout are completely untouched.
    assert _git(repo, "rev-parse", "--verify", "refs/heads/swarm/goal-1") == base_sha
    assert _git(repo, "rev-parse", "main") == base_sha
    assert _git(repo, "rev-parse", "HEAD") == base_sha
    assert _git(repo, "branch", "--show-current") == "main"
    assert _git(repo, "status", "--porcelain") == ""


def test_commit_workbench_commits_protected_paths_and_receipts(tmp_path, integrate):
    pack, repo, base_sha = _make_fixture(tmp_path)
    workbench_info = integrate.workbench.create_workbench(
        pack, "wb1", project="demo", worktree=True
    )
    wt = Path(workbench_info["worktree_path"])
    assert wt.is_dir()

    # An isolated change commits cleanly and leaves main alone.
    (wt / "app" / "feature.py").write_text("VALUE = 1\n", encoding="utf-8")
    first = integrate.commit_workbench(pack, "wb1", message="add feature")
    assert first["committed"] is True
    assert first["changed_files"] == ["app/feature.py"]
    assert first["commit_sha"] != base_sha
    assert _git(wt, "rev-parse", "HEAD") == first["commit_sha"]
    assert _git(wt, "status", "--porcelain") == ""
    assert _git(repo, "rev-parse", "main") == base_sha

    # Editing a protected path is refused, naming the file.
    (wt / "design" / "overlay.json").write_text(
        '{"nodes": [1], "edges": [], "annotations": {}}\n', encoding="utf-8"
    )
    with pytest.raises(integrate.IntegrateError) as protected_error:
        integrate.commit_workbench(pack, "wb1")
    assert "design/overlay.json" in str(protected_error.value)
    assert _git(wt, "rev-parse", "HEAD") == first["commit_sha"]
    _git(wt, "checkout", "--", "design/overlay.json")

    receipts = pack / "tmp" / "wb" / "wb1" / "gates" / "receipts"
    receipts.mkdir(parents=True, exist_ok=True)
    (wt / "app" / "feature.py").write_text("VALUE = 2\n", encoding="utf-8")

    # Missing receipt.
    with pytest.raises(integrate.IntegrateError):
        integrate.commit_workbench(pack, "wb1", require_receipt="full")

    # Stale receipt: recorded tree hash predates the latest edit.
    (wt / "app" / "feature.py").write_text("VALUE = 3\n", encoding="utf-8")
    old_hash = integrate.gate.compute_tree_hash(wt)
    (receipts / "full.json").write_text(
        json.dumps({"passed": True, "tree_hash": old_hash}), encoding="utf-8"
    )
    (wt / "app" / "feature.py").write_text("VALUE = 4\n", encoding="utf-8")
    with pytest.raises(integrate.IntegrateError) as stale_error:
        integrate.commit_workbench(pack, "wb1", require_receipt="full")
    assert "stale" in str(stale_error.value).lower()

    # Failed receipt with a matching tree hash is still refused.
    current_hash = integrate.gate.compute_tree_hash(wt)
    (receipts / "full.json").write_text(
        json.dumps({"passed": False, "tree_hash": current_hash}), encoding="utf-8"
    )
    with pytest.raises(integrate.IntegrateError):
        integrate.commit_workbench(pack, "wb1", require_receipt="full")

    # Passing receipt with the matching tree hash commits.
    (receipts / "full.json").write_text(
        json.dumps({"passed": True, "tree_hash": current_hash}), encoding="utf-8"
    )
    second = integrate.commit_workbench(
        pack, "wb1", message="feature v4", require_receipt="full"
    )
    assert second["committed"] is True
    assert second["commit_sha"] != first["commit_sha"]
    assert _git(wt, "status", "--porcelain") == ""

    # Nothing left to commit returns the existing HEAD with committed=False.
    third = integrate.commit_workbench(pack, "wb1")
    assert third["committed"] is False
    assert third["changed_files"] == []
    assert third["commit_sha"] == second["commit_sha"]


def test_merge_train_batch_happy_path_single_gate_run(tmp_path, integrate):
    pack, repo, base_sha = _make_fixture(tmp_path)
    _git(repo, "checkout", "-q", "-b", "work")
    commits = [
        _commit_file(repo, f"app/mod{i}.py", f"VALUE = {i}\n", f"mod {i}")
        for i in range(1, 6)
    ]
    _git(repo, "checkout", "-q", "main")
    items = [
        {"task_id": f"T{i}", "commit_sha": sha}
        for i, sha in enumerate(commits, start=1)
    ]

    gate_paths: list[Path] = []
    landed_calls: list[tuple[str, str]] = []
    requeue_calls: list[tuple[dict, str]] = []

    def gate_runner(path: Path) -> tuple[int, str]:
        gate_paths.append(path)
        return 0, "ok"

    result = integrate.run_merge_train(
        pack,
        "happy",
        project="demo",
        items=items,
        gate_runner=gate_runner,
        on_land=lambda item, sha: landed_calls.append((item["task_id"], sha)),
        on_requeue=lambda item, reason: requeue_calls.append((item, reason)),
    )

    assert result["gate_runs"] == 1
    assert len(gate_paths) == 1
    assert result["conflicts"] == []
    assert result["rejected"] == []
    assert [entry["task_id"] for entry in result["landed"]] == [
        "T1",
        "T2",
        "T3",
        "T4",
        "T5",
    ]
    assert [task for task, _ in landed_calls] == ["T1", "T2", "T3", "T4", "T5"]
    assert all(sha == entry["landed_sha"] for (_, sha), entry in zip(landed_calls, result["landed"]))
    assert requeue_calls == []

    wt = integrate.integration_wt_dir(pack, "happy")
    assert _git(wt, "rev-parse", "--abbrev-ref", "HEAD") == "swarm/happy"
    assert _git(wt, "rev-parse", "HEAD") == result["head_sha"]
    assert _git(wt, "rev-list", "--count", f"{base_sha}..HEAD") == "5"
    for i in range(1, 6):
        assert (wt / "app" / f"mod{i}.py").is_file()
    assert _git(repo, "rev-parse", "main") == base_sha

    status = integrate.staging_status(
        pack, "happy", project="demo", base_ref="main"
    )
    assert status["exists"] is True
    assert status["head_sha"] == result["head_sha"]
    assert status["commits_ahead"] == 5
    assert status["worktree_path"] == str(wt)


def test_merge_train_isolates_syntactic_conflict(tmp_path, integrate):
    pack, repo, base_sha = _make_fixture(tmp_path)
    sha1 = _commit_on_branch(
        repo,
        "work1",
        base_sha,
        "app/calc.py",
        "def add(left, right):\n    return left + right + 1\n",
        "add one",
    )
    sha2 = _commit_on_branch(
        repo,
        "work2",
        base_sha,
        "app/calc.py",
        "def add(left, right):\n    return left + right + 2\n",
        "add two",
    )
    sha3 = _commit_on_branch(
        repo, "work3", base_sha, "app/other.py", "OTHER = 1\n", "add other"
    )
    _git(repo, "checkout", "-q", "main")
    items = [
        {"task_id": "A", "commit_sha": sha1},
        {"task_id": "B", "commit_sha": sha2},
        {"task_id": "C", "commit_sha": sha3},
    ]
    requeued: list[tuple[str, str]] = []

    result = integrate.run_merge_train(
        pack,
        "conflict",
        project="demo",
        items=items,
        gate_runner=lambda path: (0, "ok"),
        on_requeue=lambda item, reason: requeued.append((item["task_id"], reason)),
    )

    assert result["gate_runs"] == 1
    assert [entry["task_id"] for entry in result["landed"]] == ["A", "C"]
    assert len(result["conflicts"]) == 1
    conflict = result["conflicts"][0]
    assert conflict["task_id"] == "B"
    assert conflict["status"] == "conflict"
    assert "app/calc.py" in conflict["conflicted_files"]
    assert conflict["reason"]
    assert [task for task, _ in requeued] == ["B"]

    wt = integrate.integration_wt_dir(pack, "conflict")
    assert "return left + right + 1" in (wt / "app" / "calc.py").read_text(
        encoding="utf-8"
    )
    assert (wt / "app" / "other.py").is_file()
    assert _git(wt, "rev-list", "--count", f"{base_sha}..HEAD") == "2"
    assert _git(repo, "rev-parse", "main") == base_sha


def test_merge_train_write_skew_delta_debugging(tmp_path, integrate):
    pack, repo, base_sha = _make_fixture(tmp_path)
    _git(repo, "checkout", "-q", "-b", "work")
    commits = []
    for i in range(1, 9):
        content = f"VALUE = {i}\n"
        if i == 5:
            content += "BROKEN = True\n"
        commits.append(
            _commit_file(repo, f"app/feature_{i}.py", content, f"feature {i}")
        )
    _git(repo, "checkout", "-q", "main")
    items = [
        {"task_id": f"T{i}", "commit_sha": sha}
        for i, sha in enumerate(commits, start=1)
    ]

    def gate_runner(path: Path) -> tuple[int, str]:
        broken = any(
            "BROKEN" in candidate.read_text(encoding="utf-8")
            for candidate in (path / "app").glob("*.py")
        )
        if broken:
            return 1, "semantic regression: BROKEN marker found"
        return 0, "ok"

    landed_calls: list[tuple[str, str]] = []
    requeued: list[tuple[str, str]] = []
    result = integrate.run_merge_train(
        pack,
        "skew",
        project="demo",
        items=items,
        gate_runner=gate_runner,
        on_land=lambda item, sha: landed_calls.append((item["task_id"], sha)),
        on_requeue=lambda item, reason: requeued.append((item["task_id"], reason)),
    )

    # Binary search: 1 whole-batch run + O(log 8) probes + 1 final verify.
    assert result["gate_runs"] <= 6
    assert result["gate_runs"] >= 1
    assert result["conflicts"] == []
    assert len(result["rejected"]) == 1
    rejected = result["rejected"][0]
    assert rejected["task_id"] == "T5"
    assert rejected["status"] == "rejected"
    assert "semantic regression" in rejected["reason"]
    assert [entry["task_id"] for entry in result["landed"]] == [
        "T1",
        "T2",
        "T3",
        "T4",
        "T6",
        "T7",
        "T8",
    ]
    assert [task for task, _ in landed_calls] == [
        "T1",
        "T2",
        "T3",
        "T4",
        "T6",
        "T7",
        "T8",
    ]
    assert [task for task, _ in requeued] == ["T5"]

    wt = integrate.integration_wt_dir(pack, "skew")
    assert _git(wt, "rev-parse", "--abbrev-ref", "HEAD") == "swarm/skew"
    assert _git(wt, "rev-parse", "HEAD") == result["head_sha"]
    assert _git(wt, "rev-list", "--count", f"{base_sha}..HEAD") == "7"
    for i in (1, 2, 3, 4, 6, 7, 8):
        assert (wt / "app" / f"feature_{i}.py").is_file()
    assert not (wt / "app" / "feature_5.py").exists()
    assert gate_runner(wt)[0] == 0
    assert _git(repo, "rev-parse", "main") == base_sha


def test_merge_train_dry_run_does_not_advance_branch(tmp_path, integrate):
    pack, repo, base_sha = _make_fixture(tmp_path)
    sha = _commit_on_branch(
        repo, "work", base_sha, "app/dry.py", "DRY = True\n", "dry change"
    )
    _git(repo, "checkout", "-q", "main")
    items = [{"task_id": "D1", "commit_sha": sha}]

    preview = integrate.run_merge_train(
        pack,
        "dry",
        project="demo",
        items=items,
        gate_runner=lambda path: (0, "ok"),
        dry_run=True,
    )
    assert preview["gate_runs"] == 0
    assert preview["landed"] == []
    assert preview["head_sha"] == base_sha
    wt = integrate.integration_wt_dir(pack, "dry")
    assert _git(wt, "rev-parse", "HEAD") == base_sha
    assert not (wt / "app" / "dry.py").exists()

    result = integrate.run_merge_train(
        pack,
        "dry",
        project="demo",
        items=items,
        gate_runner=lambda path: (0, "ok"),
    )
    assert result["gate_runs"] == 1
    assert [entry["task_id"] for entry in result["landed"]] == ["D1"]
    assert _git(wt, "rev-parse", "HEAD") == result["head_sha"]


def test_clean_staging_removes_worktree_and_optional_branch(tmp_path, integrate):
    pack, repo, base_sha = _make_fixture(tmp_path)
    info = integrate.init_staging(pack, "cleanme", project="demo")
    wt = Path(info["worktree_path"])
    assert wt.is_dir()

    (wt / "app" / "extra.py").write_text("EXTRA = 1\n", encoding="utf-8")
    _git(wt, "add", "-A")
    _git(
        wt,
        "-c",
        "user.name=fixture",
        "-c",
        "user.email=fixture@example.com",
        "commit",
        "-q",
        "-m",
        "extra",
    )
    moved = _git(wt, "rev-parse", "HEAD")

    cleaned = integrate.clean_staging(
        pack, "cleanme", project="demo", delete_branch=False
    )
    assert cleaned["worktree_removed"] is True
    assert cleaned["branch_deleted"] is False
    assert not wt.exists()
    assert _git(repo, "rev-parse", "--verify", "refs/heads/swarm/cleanme") == moved

    # Re-initialising keeps the existing branch's current commit.
    again = integrate.init_staging(pack, "cleanme", project="demo")
    assert again["head_sha"] == moved
    assert again["base_sha"] == base_sha
    assert Path(again["worktree_path"]).is_dir()
    assert _git(Path(again["worktree_path"]), "rev-parse", "HEAD") == moved

    cleaned_branch = integrate.clean_staging(
        pack, "cleanme", project="demo", delete_branch=True
    )
    assert cleaned_branch["worktree_removed"] is True
    assert cleaned_branch["branch_deleted"] is True
    assert not Path(cleaned_branch["worktree_path"]).exists()
    gone = _run_git(
        repo,
        "rev-parse",
        "--verify",
        "refs/heads/swarm/cleanme",
        check=False,
    )
    assert gone.returncode != 0
    assert _git(repo, "rev-parse", "main") == base_sha


def test_cli_init_status_clean_json(tmp_path, integrate, monkeypatch, capsys):
    pack, repo, base_sha = _make_fixture(tmp_path)
    monkeypatch.setattr(integrate, "PACK", pack)
    monkeypatch.delenv("PACK_PROJECT", raising=False)

    assert integrate.main(["init", "cli-goal", "--project", "demo", "--json"]) == 0
    init_data = json.loads(capsys.readouterr().out)
    assert init_data["branch"] == "swarm/cli-goal"
    assert init_data["head_sha"] == base_sha

    assert integrate.main(["status", "cli-goal", "--project", "demo", "--json"]) == 0
    status_data = json.loads(capsys.readouterr().out)
    assert status_data["exists"] is True
    assert status_data["commits_ahead"] == 0

    assert (
        integrate.main(
            ["clean", "cli-goal", "--project", "demo", "--delete-branch", "--json"]
        )
        == 0
    )
    clean_data = json.loads(capsys.readouterr().out)
    assert clean_data["branch_deleted"] is True
    assert _git(repo, "rev-parse", "main") == base_sha
