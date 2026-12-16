"""Integration tests for ``tools/supervisor.py``.

Each test builds a real temporary git repository, a minimal pack config, and
small Python worker scripts, then drives the full dispatch/commit/merge-train
loop against real git.
"""

from __future__ import annotations

import importlib.util
import json
import shlex
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[1]


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(name="supervisor")
def supervisor_fixture():
    return _load_module("supervisor", PACK / "tools" / "supervisor.py")


@pytest.fixture(name="task_queue")
def task_queue_fixture():
    return _load_module("task_queue", PACK / "tools" / "task_queue.py")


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


def _make_fixture(tmp_path: Path) -> tuple[Path, Path, str]:
    repo = tmp_path / "proj"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "app").mkdir()
    (repo / "app" / "__init__.py").write_text("", encoding="utf-8")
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
    # Minimal pack-local gate so the default (gate_runner=None) merge-train
    # path can execute end-to-end.
    (pack / "tools").mkdir(parents=True)
    (pack / "tools" / "gate.py").write_text(
        "import sys\nsys.exit(0)\n", encoding="utf-8"
    )
    return pack, repo, base_sha


def _write_script(tmp_path: Path, name: str, body: str) -> Path:
    script = tmp_path / name
    script.write_text(textwrap.dedent(body).lstrip(), encoding="utf-8")
    return script


def _seed_tasks(
    pack: Path,
    task_queue_module,
    goal_id: str,
    tasks: list[dict],
) -> None:
    task_queue_module.init_queue(
        pack,
        goal_id,
        project="demo",
        base_ref="HEAD",
        branch=f"swarm/{goal_id}",
    )
    task_queue_module.load_dag(pack, goal_id, tasks)


def test_workers_auto_queries_capacity_and_dispatches_within_limit(
    tmp_path, supervisor, task_queue, monkeypatch
):
    pack, repo, base_sha = _make_fixture(tmp_path)
    events = tmp_path / "events.log"
    script = _write_script(
        tmp_path,
        "worker_auto.py",
        """
        import json
        import sys
        import time
        from pathlib import Path

        task = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
        events = Path(sys.argv[2])
        task_id = task["task_id"]
        with events.open("a", encoding="utf-8") as handle:
            handle.write(f"start {task_id} {time.monotonic()}\\n")
        time.sleep(0.3)
        (Path("app") / f"task_{task_id}.py").write_text(
            f"TASK = {task_id!r}\\n", encoding="utf-8"
        )
        with events.open("a", encoding="utf-8") as handle:
            handle.write(f"end {task_id} {time.monotonic()}\\n")
        """,
    )
    tasks = [
        {"task_id": f"T{i}", "title": f"task {i}"} for i in range(1, 5)
    ]
    _seed_tasks(pack, task_queue, "auto-goal", tasks)

    calls: list[tuple[Path, str]] = []

    def fake_recommend(pack_arg, *, project="", **_kwargs):
        calls.append((Path(pack_arg), project))
        return {"max_agents": 2, "available_slots": 2}

    monkeypatch.setattr(supervisor.capacity, "recommend_capacity", fake_recommend)

    result = supervisor.run_supervisor(
        pack,
        "auto-goal",
        worker_cmd=[sys.executable, str(script), "{task_file}", str(events)],
        workers="auto",
        project="demo",
        poll_interval=0.05,
    )

    assert calls == [(pack, "demo")]
    assert result["ok"] is True
    assert result["max_workers"] == 2
    assert sorted(result["landed"]) == ["T1", "T2", "T3", "T4"]

    # No more than max_workers=2 python processes ran concurrently, and the
    # pool actually used both available slots.
    events_list = []
    for line in events.read_text(encoding="utf-8").splitlines():
        kind, task_id, stamp = line.split()
        events_list.append((float(stamp), 1 if kind == "start" else -1))
    events_list.sort(key=lambda item: (item[0], item[1]))
    active = 0
    peak = 0
    for _stamp, delta in events_list:
        active += delta
        peak = max(peak, active)
    assert peak == 2
    assert _git(repo, "rev-parse", "main") == base_sha


def test_six_task_dag_lands_all_tasks_and_leaves_main_untouched(
    tmp_path, supervisor, task_queue
):
    pack, repo, base_sha = _make_fixture(tmp_path)
    script = _write_script(
        tmp_path,
        "worker_dag.py",
        """
        import json
        import sys
        from pathlib import Path

        task = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
        task_id = task["task_id"]
        (Path("app") / f"task_{task_id}.py").write_text(
            f"TASK = {task_id!r}\\n", encoding="utf-8"
        )
        """,
    )
    tasks = [
        {"task_id": "T1", "title": "first"},
        {"task_id": "T2", "title": "second"},
        {"task_id": "T3", "title": "third"},
        {"task_id": "T4", "title": "fourth", "depends_on": ["T1", "T2"]},
        {"task_id": "T5", "title": "fifth", "depends_on": ["T3"]},
        {"task_id": "T6", "title": "sixth", "depends_on": ["T4", "T5"]},
    ]
    _seed_tasks(pack, task_queue, "dag-goal", tasks)

    result = supervisor.run_supervisor(
        pack,
        "dag-goal",
        worker_cmd=[sys.executable, str(script), "{task_file}"],
        workers=2,
        project="demo",
        batch_size=2,
        poll_interval=0.05,
    )

    assert result["ok"] is True
    assert result["goal_id"] == "dag-goal"
    assert result["branch"] == "swarm/dag-goal"
    assert result["max_workers"] == 2
    assert result["landed"] == ["T1", "T2", "T3", "T4", "T5", "T6"]
    assert result["failed"] == []
    assert result["pending"] == []
    assert result["batches"] >= 1

    landed_records = task_queue.list_state(pack, "dag-goal", "landed")
    assert len(landed_records) == 6
    assert all(record["attempts"] == 1 for record in landed_records)
    assert all(record["commit_sha"] for record in landed_records)
    assert all(record["landed_sha"] for record in landed_records)

    # Everything landed on swarm/dag-goal and nowhere else.
    branch_sha = _git(repo, "rev-parse", "refs/heads/swarm/dag-goal")
    assert branch_sha == result["head_sha"]
    assert _git(repo, "rev-parse", "main") == base_sha
    assert _git(repo, "rev-parse", "HEAD") == base_sha
    assert _git(repo, "branch", "--show-current") == "main"
    assert _git(repo, "status", "--porcelain") == ""
    for i in range(1, 7):
        content = _git(repo, "show", f"swarm/dag-goal:app/task_T{i}.py")
        assert f"T{i}" in content


def test_write_skew_recovery_bisects_t2_and_lands_fixed_retry(
    tmp_path, supervisor, task_queue
):
    pack, repo, base_sha = _make_fixture(tmp_path)
    script = _write_script(
        tmp_path,
        "worker_skew.py",
        """
        import json
        import sys
        from pathlib import Path

        task = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
        task_id = task["task_id"]
        attempts = task["attempts"]
        (Path("app") / f"task_{task_id}.py").write_text(
            f"TASK = {task_id!r}\\n", encoding="utf-8"
        )
        if task_id == "T2":
            if attempts == 1:
                (Path("app") / "shared.py").write_text(
                    "BROKEN = True\\n", encoding="utf-8"
                )
            else:
                (Path("app") / "shared.py").write_text(
                    "VALUE = 2\\n", encoding="utf-8"
                )
        """,
    )
    tasks = [
        {"task_id": "T1", "title": "one"},
        {"task_id": "T2", "title": "two"},
        {"task_id": "T3", "title": "three"},
    ]
    _seed_tasks(pack, task_queue, "skew-goal", tasks)

    gate_calls: list[Path] = []

    def gate_runner(path: Path) -> tuple[int, str]:
        gate_calls.append(path)
        shared = path / "app" / "shared.py"
        if shared.is_file() and "BROKEN" in shared.read_text(encoding="utf-8"):
            return 1, "semantic regression: BROKEN marker found"
        return 0, "ok"

    result = supervisor.run_supervisor(
        pack,
        "skew-goal",
        worker_cmd=[sys.executable, str(script), "{task_file}"],
        workers=3,
        project="demo",
        batch_size=3,
        gate_name="full",
        gate_runner=gate_runner,
        poll_interval=0.05,
    )

    assert result["ok"] is True
    assert result["landed"] == ["T1", "T2", "T3"]
    assert result["failed"] == []
    assert result["pending"] == []
    assert result["batches"] >= 2
    assert len(gate_calls) >= 2

    landed = {
        record["task_id"]: record
        for record in task_queue.list_state(pack, "skew-goal", "landed")
    }
    assert landed["T1"]["attempts"] == 1
    assert landed["T3"]["attempts"] == 1
    assert landed["T2"]["attempts"] == 2

    shared = _git(repo, "show", "swarm/skew-goal:app/shared.py")
    assert "VALUE = 2" in shared
    assert "BROKEN" not in shared
    assert _git(repo, "rev-parse", "main") == base_sha
    assert _git(repo, "status", "--porcelain") == ""


def test_hung_worker_is_terminated_and_succeeds_on_retry(
    tmp_path, supervisor, task_queue
):
    pack, repo, base_sha = _make_fixture(tmp_path)
    script = _write_script(
        tmp_path,
        "worker_hang.py",
        """
        import json
        import sys
        import time
        from pathlib import Path

        task = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
        task_id = task["task_id"]
        if task["attempts"] == 1:
            time.sleep(30)
        (Path("app") / f"task_{task_id}.py").write_text(
            "DONE = True\\n", encoding="utf-8"
        )
        """,
    )
    _seed_tasks(pack, task_queue, "hang-goal", [{"task_id": "T1", "title": "slow"}])

    result = supervisor.run_supervisor(
        pack,
        "hang-goal",
        worker_cmd=[sys.executable, str(script), "{task_file}"],
        workers=1,
        project="demo",
        task_timeout=0.4,
        poll_interval=0.05,
    )

    assert result["ok"] is True
    assert result["landed"] == ["T1"]
    assert result["failed"] == []
    assert result["pending"] == []
    landed = task_queue.list_state(pack, "hang-goal", "landed")
    assert len(landed) == 1
    assert landed[0]["attempts"] == 2
    assert "timeout" in landed[0].get("last_error", "")
    assert _git(repo, "show", "swarm/hang-goal:app/task_T1.py").strip() == "DONE = True"
    assert _git(repo, "rev-parse", "main") == base_sha
    assert not (pack / "tmp" / "wb" / "hang-goal-T1").exists()


def test_cli_help_and_json_summary(tmp_path, supervisor, task_queue, monkeypatch, capsys):
    # --help exits 0 (both through main() and as a standalone script).
    with pytest.raises(SystemExit) as exc_info:
        supervisor.main(["--help"])
    assert exc_info.value.code == 0

    help_run = subprocess.run(
        [sys.executable, str(PACK / "tools" / "supervisor.py"), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert help_run.returncode == 0
    assert "worker-cmd" in help_run.stdout
    capsys.readouterr()  # drop the --help text captured above

    pack, repo, base_sha = _make_fixture(tmp_path)
    script = _write_script(
        tmp_path,
        "worker_cli.py",
        """
        import json
        import sys
        from pathlib import Path

        task = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
        task_id = task["task_id"]
        (Path("app") / f"task_{task_id}.py").write_text(
            f"TASK = {task_id!r}\\n", encoding="utf-8"
        )
        """,
    )
    _seed_tasks(
        pack,
        task_queue,
        "cli-goal",
        [{"task_id": "T1", "title": "one"}, {"task_id": "T2", "title": "two"}],
    )
    monkeypatch.setattr(supervisor, "PACK", pack)
    monkeypatch.delenv("PACK_PROJECT", raising=False)

    worker_cmd = shlex.join([sys.executable, str(script), "{task_file}"])
    code = supervisor.main(
        [
            "cli-goal",
            "--worker-cmd",
            worker_cmd,
            "--project",
            "demo",
            "--workers",
            "2",
            "--batch-size",
            "2",
            "--task-timeout",
            "30",
            "--gate",
            "full",
            "--base-ref",
            "HEAD",
            "--json",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["goal_id"] == "cli-goal"
    assert payload["branch"] == "swarm/cli-goal"
    assert payload["max_workers"] == 2
    assert payload["landed"] == ["T1", "T2"]
    assert payload["failed"] == []
    assert payload["pending"] == []
    assert payload["batches"] >= 1
    assert payload["head_sha"]
    assert _git(repo, "rev-parse", "main") == base_sha
