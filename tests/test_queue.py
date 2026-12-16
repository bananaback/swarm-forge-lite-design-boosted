"""POSIX atomic work-stealing DAG queue contract.

Covers cycle detection, critical-path claiming, continuous unlocking, the
concurrent claim race, requeue attempt accounting, stale-task detection, queue
hygiene and the CLI surface.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[1]


def _load_queue_module():
    """Load tools/queue.py without clashing with the stdlib ``queue`` module."""
    path = PACK / "tools" / "queue.py"
    spec = importlib.util.spec_from_file_location("sf_queue_under_test", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


queue = _load_queue_module()


@pytest.fixture(name="pack")
def pack_fixture(tmp_path: Path) -> Path:
    root = tmp_path / "pack"
    (root / "tmp").mkdir(parents=True)
    return root


def _state_names(pack: Path, goal: str, state: str) -> list[str]:
    return [task["task_id"] for task in queue.list_state(pack, goal, state)]


# --- identifiers and layout ------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    ["", "   ", "a b", " a", "a ", "a/b", "a\\b", "..", "a..b", ".hidden", "x\ty"],
)
def test_validate_id_rejects_path_and_whitespace_hazards(bad):
    with pytest.raises(queue.QueueError):
        queue.validate_id(bad, "task_id")


def test_validate_id_accepts_reasonable_ids():
    assert queue.validate_id("goal-1", "goal_id") == "goal-1"
    assert queue.validate_id("task_2.a", "task_id") == "task_2.a"


def test_init_queue_creates_dirs_and_is_idempotent(pack):
    first = queue.init_queue(
        pack, "goal-1", project="demo", base_ref="main", branch="feat/x"
    )
    qdir = queue.queue_dir(pack, "goal-1")
    assert qdir == pack / "tmp" / "queue" / "goal-1"
    for state in queue.STATES:
        assert (qdir / state).is_dir()
    assert (qdir / "goal.json").is_file()
    assert first["goal_id"] == "goal-1"
    assert first["project"] == "demo"
    assert first["base_ref"] == "main"
    assert first["branch"] == "feat/x"
    assert first["created_at"]

    second = queue.init_queue(pack, "goal-1", project="other")
    assert second["project"] == "demo"
    assert second["created_at"] == first["created_at"]


def test_queue_dir_rejects_bad_goal_ids(pack):
    for bad in ("", "../escape", ".hidden", "a/b"):
        with pytest.raises(queue.QueueError):
            queue.queue_dir(pack, bad)


def test_atomic_write_leaves_no_temp_files(pack):
    queue.init_queue(pack, "g")
    queue.add_task(pack, "g", {"task_id": "t1"})
    qdir = queue.queue_dir(pack, "g")
    leftovers = [
        path
        for path in qdir.rglob("*")
        if path.is_file() and path.name.startswith(".") and path.name.endswith(".tmp")
    ]
    assert leftovers == []
    assert json.loads((qdir / "ready" / "t1.json").read_text())["task_id"] == "t1"


# --- critical-depth computation and cycles ---------------------------------


def test_compute_critical_depths_chain_and_branching():
    tasks = {
        "root": {"task_id": "root", "depends_on": []},
        "mid": {"task_id": "mid", "depends_on": ["root"]},
        "leaf": {"task_id": "leaf", "depends_on": ["mid"]},
        "side": {"task_id": "side", "depends_on": ["root"]},
        "short": {"task_id": "short", "depends_on": ["side"]},
    }
    depths = queue.compute_critical_depths(tasks)
    assert depths["leaf"] == 1
    assert depths["short"] == 1
    assert depths["mid"] == 2
    assert depths["side"] == 2
    assert depths["root"] == 3


def test_compute_critical_depths_ignores_unloaded_dependencies():
    tasks = {"a": {"task_id": "a", "depends_on": ["not-loaded-yet"]}}
    assert queue.compute_critical_depths(tasks) == {"a": 1}


@pytest.mark.parametrize(
    "tasks",
    [
        {
            "a": {"task_id": "a", "depends_on": ["b"]},
            "b": {"task_id": "b", "depends_on": ["a"]},
        },
        {"a": {"task_id": "a", "depends_on": ["a"]}},
        {
            "a": {"task_id": "a", "depends_on": ["c"]},
            "b": {"task_id": "b", "depends_on": ["a"]},
            "c": {"task_id": "c", "depends_on": ["b"]},
        },
    ],
)
def test_compute_critical_depths_raises_on_cycles(tasks):
    with pytest.raises(queue.QueueError):
        queue.compute_critical_depths(tasks)


def test_add_task_normalizes_defaults_and_places_ready_or_pending(pack):
    queue.init_queue(pack, "g")
    added = queue.add_task(pack, "g", {"task_id": "t1"})
    assert added["status"] == "ready"
    assert added["title"] == ""
    assert added["description"] == ""
    assert added["depends_on"] == []
    assert added["priority"] == 0
    assert added["write_scope"] == []
    assert added["test_scope"] == []
    assert added["tag"] == ""
    assert added["attempts"] == 0
    assert added["max_attempts"] == 3
    assert added["worker"] == ""
    assert added["claimed_at"] == ""
    assert added["commit_sha"] == ""
    assert added["landed_sha"] == ""
    assert added["last_error"] == ""
    assert added["created_at"]
    assert _state_names(pack, "g", "ready") == ["t1"]

    dependent = queue.add_task(
        pack,
        "g",
        {
            "task_id": "t2",
            "title": "second",
            "depends_on": ["t1"],
            "priority": 5,
            "write_scope": ["tools/x.py"],
            "test_scope": ["tests/test_x.py"],
            "tag": "impl",
            "max_attempts": 2,
        },
    )
    assert dependent["status"] == "pending"
    assert dependent["depends_on"] == ["t1"]
    assert dependent["priority"] == 5
    assert dependent["write_scope"] == ["tools/x.py"]
    assert dependent["test_scope"] == ["tests/test_x.py"]
    assert dependent["tag"] == "impl"
    assert dependent["max_attempts"] == 2
    assert _state_names(pack, "g", "pending") == ["t2"]


def test_add_task_rejects_duplicates_across_states(pack):
    queue.init_queue(pack, "g")
    queue.add_task(pack, "g", {"task_id": "t1"})
    queue.add_task(pack, "g", {"task_id": "t2", "depends_on": ["t1"]})
    with pytest.raises(queue.QueueError):
        queue.add_task(pack, "g", {"task_id": "t1"})
    with pytest.raises(queue.QueueError):
        queue.add_task(pack, "g", {"task_id": "t2"})
    # The failed additions did not write anything into another state.
    assert _state_names(pack, "g", "ready") == ["t1"]
    assert _state_names(pack, "g", "pending") == ["t2"]


def test_add_task_rejects_cycle_without_writing(pack):
    queue.init_queue(pack, "g")
    queue.add_task(pack, "g", {"task_id": "a", "depends_on": ["b"]})
    with pytest.raises(queue.QueueError):
        queue.add_task(pack, "g", {"task_id": "b", "depends_on": ["a"]})
    assert _state_names(pack, "g", "pending") == ["a"]
    assert _state_names(pack, "g", "ready") == []
    for state in queue.STATES:
        assert "b" not in _state_names(pack, "g", state)


def test_load_dag_rejects_batch_cycle_and_duplicate_before_writing(pack):
    queue.init_queue(pack, "g")
    cyclic = [
        {"task_id": "a", "depends_on": ["b"]},
        {"task_id": "b", "depends_on": ["a"]},
    ]
    with pytest.raises(queue.QueueError):
        queue.load_dag(pack, "g", cyclic)
    for state in queue.STATES:
        assert queue.list_state(pack, "g", state) == []

    duplicate = [{"task_id": "a"}, {"task_id": "a"}]
    with pytest.raises(queue.QueueError):
        queue.load_dag(pack, "g", duplicate)
    for state in queue.STATES:
        assert queue.list_state(pack, "g", state) == []


def test_load_dag_adds_batch_and_reports_ready_and_pending(pack):
    queue.init_queue(pack, "g")
    result = queue.load_dag(
        pack,
        "g",
        [
            {"task_id": "base", "priority": 1},
            {"task_id": "child", "depends_on": ["base"]},
            {"task_id": "independent"},
        ],
    )
    assert result["goal_id"] == "g"
    assert result["loaded"] == 3
    assert result["ready"] == ["base", "independent"]
    assert result["pending"] == ["child"]
    assert _state_names(pack, "g", "ready") == ["base", "independent"]
    assert _state_names(pack, "g", "pending") == ["child"]


def test_load_dag_places_task_ready_when_dependency_already_landed(pack):
    queue.init_queue(pack, "g")
    queue.load_dag(pack, "g", [{"task_id": "base"}])
    assert queue.claim_next(pack, "g")["task_id"] == "base"
    queue.complete_task(pack, "g", "base", commit_sha="abc123")
    queue.land_task(pack, "g", "base")

    result = queue.load_dag(
        pack,
        "g",
        [{"task_id": "follow", "depends_on": ["base"]}],
    )
    assert result["ready"] == ["follow"]
    assert result["pending"] == []
    assert _state_names(pack, "g", "ready") == ["follow"]


# --- claiming, ordering and continuous unlocking ---------------------------


def test_claim_next_prefers_deeper_critical_path_over_leaf(pack):
    queue.init_queue(pack, "g")
    # root is ready and unlocks child (pending), so root has depth 2.
    # leaf has no dependents, so its depth is 1.
    queue.load_dag(
        pack,
        "g",
        [
            {"task_id": "root", "priority": 0},
            {"task_id": "child", "depends_on": ["root"], "priority": 100},
            {"task_id": "leaf", "priority": 0},
        ],
    )
    first = queue.claim_next(pack, "g", worker="w1")
    assert first is not None
    assert first["task_id"] == "root"
    assert first["status"] == "active"
    assert first["worker"] == "w1"
    assert first["attempts"] == 1
    assert first["claimed_at"]

    second = queue.claim_next(pack, "g", worker="w2")
    assert second is not None
    assert second["task_id"] == "leaf"
    assert queue.claim_next(pack, "g") is None


def test_claim_next_uses_priority_then_task_id_tiebreak(pack):
    queue.init_queue(pack, "g")
    queue.load_dag(
        pack,
        "g",
        [
            {"task_id": "a", "priority": 1},
            {"task_id": "b", "priority": 9},
            {"task_id": "c", "priority": 9},
        ],
    )
    first = queue.claim_next(pack, "g")
    second = queue.claim_next(pack, "g")
    third = queue.claim_next(pack, "g")
    assert [first["task_id"], second["task_id"], third["task_id"]] == ["b", "c", "a"]


def test_land_task_continuously_unlocks_pending_dependent(pack):
    queue.init_queue(pack, "g")
    queue.load_dag(
        pack,
        "g",
        [
            {"task_id": "base"},
            {"task_id": "dependent", "depends_on": ["base"]},
        ],
    )
    claimed = queue.claim_next(pack, "g")
    assert claimed["task_id"] == "base"
    completed = queue.complete_task(
        pack,
        "g",
        "base",
        commit_sha="deadbeef",
        wb_id="wb-1",
        report_path="reports/r1.md",
    )
    assert completed["status"] == "merge_queue"
    assert completed["commit_sha"] == "deadbeef"
    assert completed["wb_id"] == "wb-1"
    assert completed["report_path"] == "reports/r1.md"
    assert completed["completed_at"]
    assert _state_names(pack, "g", "active") == []
    assert _state_names(pack, "g", "merge_queue") == ["base"]

    landed = queue.land_task(pack, "g", "base")
    assert landed["task"]["status"] == "landed"
    assert landed["task"]["landed_sha"] == "deadbeef"
    assert landed["task"]["landed_at"]
    assert landed["promoted"] == ["dependent"]
    assert _state_names(pack, "g", "landed") == ["base"]
    assert _state_names(pack, "g", "ready") == ["dependent"]
    assert queue.list_state(pack, "g", "ready")[0]["status"] == "ready"

    next_task = queue.claim_next(pack, "g")
    assert next_task["task_id"] == "dependent"


def test_land_task_uses_explicit_landed_sha_when_given(pack):
    queue.init_queue(pack, "g")
    queue.add_task(pack, "g", {"task_id": "t"})
    queue.claim_next(pack, "g")
    queue.complete_task(pack, "g", "t", commit_sha="commit1")
    landed = queue.land_task(pack, "g", "t", landed_sha="merge1")
    assert landed["task"]["landed_sha"] == "merge1"


def test_complete_and_land_raise_when_task_not_in_expected_state(pack):
    queue.init_queue(pack, "g")
    queue.add_task(pack, "g", {"task_id": "t"})
    with pytest.raises(queue.QueueError):
        queue.complete_task(pack, "g", "t", commit_sha="abc")
    with pytest.raises(queue.QueueError):
        queue.land_task(pack, "g", "t")
    queue.claim_next(pack, "g")
    with pytest.raises(queue.QueueError):
        queue.land_task(pack, "g", "t")
    with pytest.raises(queue.QueueError):
        queue.complete_task(pack, "g", "missing", commit_sha="abc")


def test_concurrent_claim_next_race_across_eight_threads(pack):
    goal = "race"
    queue.init_queue(pack, goal)
    task_count = 20
    queue.load_dag(
        pack,
        goal,
        [{"task_id": f"task-{index:02d}"} for index in range(task_count)],
    )

    barrier = threading.Barrier(8)
    claimed_lock = threading.Lock()
    claimed: list[str] = []

    def worker_loop(worker_id: int) -> None:
        barrier.wait()
        while True:
            task = queue.claim_next(pack, goal, worker=f"w{worker_id}")
            if task is None:
                return
            with claimed_lock:
                claimed.append(task["task_id"])

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(worker_loop, index) for index in range(8)]
        # Any exception in a thread is re-raised here.
        for future in futures:
            future.result()

    assert len(claimed) == task_count
    assert len(set(claimed)) == task_count
    assert sorted(claimed) == [f"task-{index:02d}" for index in range(task_count)]
    assert _state_names(pack, goal, "ready") == []
    assert len(queue.list_state(pack, goal, "active")) == task_count
    active = queue.list_state(pack, goal, "active")
    assert all(task["status"] == "active" for task in active)
    assert all(task["attempts"] == 1 for task in active)


# --- requeue, fail, stragglers, status, clean ------------------------------


def test_requeue_bounces_to_ready_until_attempts_exhausted_then_failed(pack):
    queue.init_queue(pack, "g")
    queue.add_task(pack, "g", {"task_id": "t", "max_attempts": 3})

    for attempt in (1, 2):
        claimed = queue.claim_next(pack, "g")
        assert claimed is not None
        assert claimed["attempts"] == attempt
        requeued = queue.requeue_task(pack, "g", "t", reason=f"boom-{attempt}")
        assert requeued["status"] == "ready"
        assert requeued["attempts"] == attempt
        assert requeued["last_error"] == f"boom-{attempt}"
        assert _state_names(pack, "g", "ready") == ["t"]
        assert _state_names(pack, "g", "active") == []
        assert _state_names(pack, "g", "failed") == []

    claimed = queue.claim_next(pack, "g")
    assert claimed is not None
    assert claimed["attempts"] == 3
    failed = queue.requeue_task(pack, "g", "t", reason="boom-3")
    assert failed["status"] == "failed"
    assert failed["last_error"] == "boom-3"
    assert failed["attempts"] == 3
    assert failed["error_history"] == ["boom-1", "boom-2", "boom-3"]
    assert _state_names(pack, "g", "failed") == ["t"]
    assert _state_names(pack, "g", "ready") == []
    assert _state_names(pack, "g", "active") == []
    assert queue.claim_next(pack, "g") is None


def test_requeue_from_merge_queue_and_from_state_override(pack):
    queue.init_queue(pack, "g")
    queue.add_task(pack, "g", {"task_id": "t", "max_attempts": 2})
    queue.claim_next(pack, "g")
    queue.complete_task(pack, "g", "t", commit_sha="abc")
    requeued = queue.requeue_task(pack, "g", "t", reason="merge conflict")
    assert requeued["status"] == "ready"
    assert _state_names(pack, "g", "merge_queue") == []
    assert _state_names(pack, "g", "ready") == ["t"]

    # Attempts is now 1; consume it and fail explicitly via from_state.
    queue.claim_next(pack, "g")
    failed = queue.requeue_task(
        pack, "g", "t", reason="second failure", from_state="active"
    )
    assert failed["status"] == "failed"
    assert _state_names(pack, "g", "failed") == ["t"]

    with pytest.raises(queue.QueueError):
        queue.requeue_task(pack, "g", "missing", reason="x")


def test_fail_task_moves_from_live_states(pack):
    queue.init_queue(pack, "g")
    queue.load_dag(
        pack,
        "g",
        [
            {"task_id": "ready-task"},
            {"task_id": "pending-task", "depends_on": ["ready-task"]},
        ],
    )
    failed_pending = queue.fail_task(pack, "g", "pending-task", reason="dropped")
    assert failed_pending["status"] == "failed"
    assert failed_pending["last_error"] == "dropped"
    assert _state_names(pack, "g", "pending") == []
    assert _state_names(pack, "g", "failed") == ["pending-task"]

    queue.claim_next(pack, "g", worker="w")
    failed_active = queue.fail_task(pack, "g", "ready-task", reason="crash")
    assert failed_active["status"] == "failed"
    assert _state_names(pack, "g", "active") == []
    assert set(_state_names(pack, "g", "failed")) == {"pending-task", "ready-task"}

    with pytest.raises(queue.QueueError):
        queue.fail_task(pack, "g", "missing", reason="x")


def test_find_stragglers_detects_backdated_claimed_at(pack):
    queue.init_queue(pack, "g")
    queue.load_dag(
        pack,
        "g",
        [{"task_id": "stale"}, {"task_id": "fresh"}],
    )
    # Claim both (each claim returns one; order is by task_id, stale first).
    first = queue.claim_next(pack, "g")
    second = queue.claim_next(pack, "g")
    assert {first["task_id"], second["task_id"]} == {"stale", "fresh"}

    stale_path = queue.queue_dir(pack, "g") / "active" / "stale.json"
    record = json.loads(stale_path.read_text(encoding="utf-8"))
    record["claimed_at"] = (
        datetime.now(timezone.utc) - timedelta(seconds=1200)
    ).isoformat()
    queue.write_json_atomic(stale_path, record)

    stragglers = queue.find_stragglers(pack, "g", stale_seconds=600.0)
    assert [task["task_id"] for task in stragglers] == ["stale"]
    assert queue.find_stragglers(pack, "g", stale_seconds=5000.0) == []


def test_queue_status_reports_goal_counts_tasks_and_stragglers(pack):
    queue.init_queue(pack, "g", project="demo", base_ref="main", branch="b")
    queue.load_dag(
        pack,
        "g",
        [
            {"task_id": "t1"},
            {"task_id": "t2", "depends_on": ["t1"]},
            {"task_id": "t3"},
        ],
    )
    queue.claim_next(pack, "g", worker="w1")
    queue.claim_next(pack, "g", worker="w2")
    # Claimed t1 (depth 2) and t3 (depth 1, priority tie, id order).
    stale_path = queue.queue_dir(pack, "g") / "active" / "t1.json"
    record = json.loads(stale_path.read_text(encoding="utf-8"))
    record["claimed_at"] = (
        datetime.now(timezone.utc) - timedelta(seconds=900)
    ).isoformat()
    queue.write_json_atomic(stale_path, record)

    status = queue.queue_status(pack, "g", stale_seconds=600.0)
    assert status["goal_id"] == "g"
    assert status["goal"]["project"] == "demo"
    assert status["goal"]["base_ref"] == "main"
    assert status["counts"] == {
        "pending": 1,
        "ready": 0,
        "active": 2,
        "merge_queue": 0,
        "landed": 0,
        "failed": 0,
    }
    assert set(status["tasks"]) == set(queue.STATES)
    assert [task["task_id"] for task in status["tasks"]["pending"]] == ["t2"]
    assert [task["task_id"] for task in status["tasks"]["active"]] == ["t1", "t3"]
    assert [task["task_id"] for task in status["stragglers"]] == ["t1"]


def test_list_state_ignores_dotfiles_and_sorts_by_task_id(pack):
    queue.init_queue(pack, "g")
    ready_dir = queue.queue_dir(pack, "g") / "ready"
    (ready_dir / ".hidden.json").write_text(
        json.dumps({"task_id": "hidden"}), encoding="utf-8"
    )
    (ready_dir / ".t.json.1.abcd.tmp").write_text("{", encoding="utf-8")
    queue.add_task(pack, "g", {"task_id": "zeta"})
    queue.add_task(pack, "g", {"task_id": "alpha"})
    queue.add_task(pack, "g", {"task_id": "mid"})
    assert _state_names(pack, "g", "ready") == ["alpha", "mid", "zeta"]
    with pytest.raises(queue.QueueError):
        queue.list_state(pack, "g", "bogus")


def test_clean_queue_refuses_busy_and_force_removes(pack):
    queue.init_queue(pack, "g")
    queue.add_task(pack, "g", {"task_id": "t1"})
    queue.claim_next(pack, "g")
    assert queue.clean_queue(pack, "g") is False
    assert queue.queue_dir(pack, "g").is_dir()

    assert queue.clean_queue(pack, "g", force=True) is True
    assert not queue.queue_dir(pack, "g").exists()
    assert queue.clean_queue(pack, "g") is False

    # merge_queue also blocks a non-forced clean.
    queue.init_queue(pack, "g2")
    queue.add_task(pack, "g2", {"task_id": "t1"})
    queue.claim_next(pack, "g2")
    queue.complete_task(pack, "g2", "t1", commit_sha="abc")
    assert queue.clean_queue(pack, "g2") is False
    queue.land_task(pack, "g2", "t1")
    assert queue.clean_queue(pack, "g2") is True
    assert not queue.queue_dir(pack, "g2").exists()


# --- CLI -------------------------------------------------------------------


def test_cli_init_load_claim_complete_land_status_clean(pack, capsys):
    goal = "cli-goal"
    tasks_file = pack / "tasks.json"
    tasks_file.write_text(
        json.dumps(
            [
                {"task_id": "base", "title": "base", "priority": 1},
                {"task_id": "follow", "depends_on": ["base"]},
            ]
        ),
        encoding="utf-8",
    )

    assert (
        queue.main(
            [
                "init",
                goal,
                "--pack",
                str(pack),
                "--project",
                "demo",
                "--base-ref",
                "main",
                "--json",
            ]
        )
        == 0
    )
    init_out = json.loads(capsys.readouterr().out)
    assert init_out["goal_id"] == goal
    assert init_out["project"] == "demo"

    assert (
        queue.main(["load", goal, str(tasks_file), "--pack", str(pack), "--json"]) == 0
    )
    load_out = json.loads(capsys.readouterr().out)
    assert load_out["loaded"] == 2
    assert load_out["ready"] == ["base"]
    assert load_out["pending"] == ["follow"]

    assert (
        queue.main(
            ["claim", goal, "--worker", "w1", "--pack", str(pack), "--json"]
        )
        == 0
    )
    claim_out = json.loads(capsys.readouterr().out)
    assert claim_out["task_id"] == "base"
    assert claim_out["status"] == "active"
    assert claim_out["worker"] == "w1"

    assert (
        queue.main(
            [
                "complete",
                goal,
                "base",
                "--commit-sha",
                "abc123",
                "--wb-id",
                "wb-1",
                "--pack",
                str(pack),
                "--json",
            ]
        )
        == 0
    )
    complete_out = json.loads(capsys.readouterr().out)
    assert complete_out["status"] == "merge_queue"
    assert complete_out["commit_sha"] == "abc123"

    assert (
        queue.main(
            ["land", goal, "base", "--landed-sha", "abc123", "--pack", str(pack), "--json"]
        )
        == 0
    )
    land_out = json.loads(capsys.readouterr().out)
    assert land_out["task"]["status"] == "landed"
    assert land_out["promoted"] == ["follow"]

    assert queue.main(["status", goal, "--pack", str(pack), "--json"]) == 0
    status_out = json.loads(capsys.readouterr().out)
    assert status_out["goal_id"] == goal
    assert status_out["counts"]["landed"] == 1
    assert status_out["counts"]["ready"] == 1
    assert status_out["counts"]["pending"] == 0
    assert [task["task_id"] for task in status_out["tasks"]["ready"]] == ["follow"]

    assert queue.main(["clean", goal, "--pack", str(pack), "--json"]) == 0
    clean_out = json.loads(capsys.readouterr().out)
    assert clean_out == {"goal_id": goal, "cleaned": True}
    assert not queue.queue_dir(pack, goal).exists()


def test_cli_load_from_stdin_and_add_and_fail(pack, capsys, monkeypatch):
    goal = "stdin-goal"
    assert queue.main(["init", goal, "--pack", str(pack)]) == 0
    capsys.readouterr()

    monkeypatch.setattr(
        sys,
        "stdin",
        __import__("io").StringIO(json.dumps({"tasks": [{"task_id": "a"}]})),
    )
    assert queue.main(["load", goal, "-", "--pack", str(pack), "--json"]) == 0
    load_out = json.loads(capsys.readouterr().out)
    assert load_out["loaded"] == 1
    assert load_out["ready"] == ["a"]

    assert (
        queue.main(
            [
                "add",
                goal,
                "--task-id",
                "b",
                "--depends-on",
                "a",
                "--pack",
                str(pack),
                "--json",
            ]
        )
        == 0
    )
    added = json.loads(capsys.readouterr().out)
    assert added["task_id"] == "b"
    assert added["status"] == "pending"

    assert (
        queue.main(["fail", goal, "b", "--reason", "nope", "--pack", str(pack), "--json"])
        == 0
    )
    failed = json.loads(capsys.readouterr().out)
    assert failed["status"] == "failed"
    assert failed["last_error"] == "nope"

    # Cycle via CLI add is rejected with a clean nonzero exit.
    assert (
        queue.main(
            [
                "add",
                goal,
                "--task-id",
                "c",
                "--depends-on",
                "d",
                "--pack",
                str(pack),
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert (
        queue.main(
            [
                "add",
                goal,
                "--task-id",
                "d",
                "--depends-on",
                "c",
                "--pack",
                str(pack),
            ]
        )
        == 1
    )
    assert "cycle" in capsys.readouterr().err


def test_cli_claim_empty_reports_null_with_json(pack, capsys):
    goal = "empty"
    assert queue.main(["init", goal, "--pack", str(pack)]) == 0
    capsys.readouterr()
    assert queue.main(["claim", goal, "--pack", str(pack), "--json"]) == 0
    out = capsys.readouterr().out.strip()
    assert out == "null"
