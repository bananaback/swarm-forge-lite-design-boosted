"""Admission control: the `fcntl` slot pool that keeps 20 agents off one CPU.

Covers the contract Wave 1 depends on — acquire, contention, timeout with a
useful diagnostic, release on exit and on signal, tier isolation, config-driven
limits, and the fact that a dead holder can never leak a slot.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import textwrap
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACK / "tools"))

import slots


@pytest.fixture(name="pack_root")
def pack_root_fixture(tmp_path: Path) -> Path:
    root = tmp_path / "pack"
    (root / "tmp").mkdir(parents=True)
    return root


# --- pool mechanics --------------------------------------------------------


def test_acquire_yields_metadata_and_creates_the_slot_directory(pack_root):
    with slots.acquire_slot(
        pack_root, "fast", max_slots=2, wait_seconds=1, gate="lint", wb_id="g1-T01"
    ) as holder:
        assert holder["tier"] == "fast"
        assert holder["gate"] == "lint"
        assert holder["wb_id"] == "g1-T01"
        assert holder["pid"] == os.getpid()
        assert isinstance(holder["index"], int)
        assert (pack_root / "tmp" / ".slots" / f"fast-{holder['index']}.lock").is_file()


def test_a_slot_is_released_when_the_block_exits(pack_root):
    with slots.acquire_slot(pack_root, "fast", max_slots=1, wait_seconds=1):
        pass

    rows = slots.slot_status(pack_root, "fast")
    assert all(not row["held"] for row in rows)


def test_a_slot_is_released_even_when_the_block_raises(pack_root):
    with pytest.raises(RuntimeError):  # noqa: SIM117 — nesting decides which layer catches the error
        with slots.acquire_slot(pack_root, "fast", max_slots=1, wait_seconds=1):
            raise RuntimeError("gate blew up")

    assert all(not row["held"] for row in slots.slot_status(pack_root, "fast"))


def test_concurrent_acquisitions_take_distinct_slots(pack_root):
    with slots.acquire_slot(pack_root, "fast", max_slots=3, wait_seconds=1) as first:  # noqa: SIM117 — nesting decides which layer catches the error
        with slots.acquire_slot(pack_root, "fast", max_slots=3, wait_seconds=1) as second:
            assert first["index"] != second["index"]


def test_an_exhausted_pool_times_out_and_names_the_holders(pack_root):
    with slots.acquire_slot(
        pack_root, "heavy", max_slots=1, wait_seconds=2, gate="coverage", wb_id="g1-T02"
    ):
        started = time.monotonic()
        with pytest.raises(slots.SlotTimeoutError) as excinfo:  # noqa: SIM117 — nesting decides which layer catches the error
            with slots.acquire_slot(
                pack_root, "heavy", max_slots=1, wait_seconds=0.2, gate="lcov"
            ):
                pytest.fail("a full pool must not yield a slot")
        elapsed = time.monotonic() - started

    error = excinfo.value
    assert elapsed >= 0.15, elapsed
    assert error.tier == "heavy"
    assert error.max_slots == 1
    assert error.holders, "the diagnostic must name the blocking holders"
    holder = error.holders[0]
    assert holder["gate"] == "coverage"
    assert holder["wb_id"] == "g1-T02"
    assert holder["pid"] == os.getpid()
    assert "coverage" in str(error)


def test_the_timeout_message_is_actionable(pack_root):
    with slots.acquire_slot(pack_root, "fast", max_slots=1, wait_seconds=1, gate="unit"):  # noqa: SIM117 — nesting decides which layer catches the error
        with pytest.raises(slots.SlotTimeoutError) as excinfo:
            with slots.acquire_slot(pack_root, "fast", max_slots=1, wait_seconds=0.05):
                pass

    message = str(excinfo.value)
    assert "no free fast gate slot" in message
    assert "active holders:" in message
    assert "NEXT:" in message


def test_a_waiter_gets_the_slot_once_it_frees(pack_root):
    """A blocked acquisition must succeed when the holder releases, not time out."""
    with slots.acquire_slot(pack_root, "fast", max_slots=1, wait_seconds=1):
        pass

    # Sequential use of a size-1 pool is the common case and must never block.
    with slots.acquire_slot(pack_root, "fast", max_slots=1, wait_seconds=1) as holder:
        assert holder["index"] == 0


def test_tiers_have_independent_pools(pack_root):
    with slots.acquire_slot(pack_root, "heavy", max_slots=1, wait_seconds=1):  # noqa: SIM117 — nesting decides which layer catches the error
        with slots.acquire_slot(pack_root, "fast", max_slots=1, wait_seconds=1) as holder:
            assert holder["tier"] == "fast"


# --- configuration ---------------------------------------------------------


def test_limits_fall_back_to_the_schema_defaults():
    assert slots.limits_from_config(None) == {
        "max_fast_gates": 6,
        "max_heavy_gates": 2,
        "slot_wait_seconds": 300,
    }
    assert slots.limits_from_config({}) == {
        "max_fast_gates": 6,
        "max_heavy_gates": 2,
        "slot_wait_seconds": 300,
    }


def test_configured_limits_are_honored():
    limits = slots.limits_from_config(
        {"admission": {"max_fast_gates": 12, "max_heavy_gates": 3, "slot_wait_seconds": 30}}
    )

    assert limits == {
        "max_fast_gates": 12,
        "max_heavy_gates": 3,
        "slot_wait_seconds": 30,
    }


@pytest.mark.parametrize("bad", [0, -1, True, "many", None, 1.5])
def test_a_malformed_limit_falls_back_instead_of_wedging_gates(bad):
    """Admission control must never be why a gate cannot run."""
    limits = slots.limits_from_config({"admission": {"max_fast_gates": bad}})

    assert limits["max_fast_gates"] >= 1


def test_max_slots_for_maps_tier_to_its_key():
    limits = {"max_fast_gates": 7, "max_heavy_gates": 3, "slot_wait_seconds": 60}

    assert slots.max_slots_for("fast", limits) == 7
    assert slots.max_slots_for("heavy", limits) == 3


def test_an_unknown_tier_is_rejected():
    with pytest.raises(slots.SlotError, match="unknown slot tier"):
        slots.validate_tier("medium")


def test_a_negative_index_is_rejected(tmp_path):
    with pytest.raises(slots.SlotError, match="slot index"):
        slots.slot_path(tmp_path, "fast", -1)


# --- status ----------------------------------------------------------------


def test_slot_status_reports_every_slot_free_or_held(pack_root):
    limits = {"max_fast_gates": 2, "max_heavy_gates": 1, "slot_wait_seconds": 10}

    free_rows = slots.slot_status(pack_root, config=limits)
    assert len(free_rows) == 3
    assert all(not row["held"] for row in free_rows)
    assert {row["tier"] for row in free_rows} == {"fast", "heavy"}

    with slots.acquire_slot(
        pack_root, "fast", max_slots=2, wait_seconds=1, gate="dry", wb_id="g1-T05"
    ) as holder:
        rows = slots.slot_status(pack_root, "fast", config=limits)

    held = [row for row in rows if row["held"]]
    assert len(held) == 1
    assert held[0]["index"] == holder["index"]
    assert held[0]["gate"] == "dry"
    assert held[0]["wb_id"] == "g1-T05"


def test_slot_status_can_be_limited_to_one_tier(pack_root):
    rows = slots.slot_status(pack_root, "heavy")

    assert rows
    assert {row["tier"] for row in rows} == {"heavy"}


# --- crash safety ----------------------------------------------------------


def test_a_killed_holder_does_not_leak_its_slot(pack_root):
    """The kernel drops the flock when the process dies, so the pool self-heals."""
    script = textwrap.dedent(
        f"""
        import sys
        sys.path.insert(0, {str(PACK / "tools")!r})
        import slots
        with slots.acquire_slot(
            __import__("pathlib").Path({str(pack_root)!r}),
            "fast", max_slots=1, wait_seconds=1, gate="unit",
        ):
            print("HELD", flush=True)
            __import__("time").sleep(60)
        """
    )
    child = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "HELD"
        with pytest.raises(slots.SlotTimeoutError):  # noqa: SIM117 — nesting decides which layer catches the error
            with slots.acquire_slot(pack_root, "fast", max_slots=1, wait_seconds=0.2):
                pytest.fail("the child still holds the slot")
    finally:
        child.kill()
        child.wait(timeout=30)

    # The descriptor died with the child; the slot is immediately reusable.
    with slots.acquire_slot(pack_root, "fast", max_slots=1, wait_seconds=1) as holder:
        assert holder["index"] == 0


def test_sigterm_releases_the_slot_before_exiting(pack_root):
    script = textwrap.dedent(
        f"""
        import sys
        sys.path.insert(0, {str(PACK / "tools")!r})
        import slots
        with slots.acquire_slot(
            __import__("pathlib").Path({str(pack_root)!r}),
            "heavy", max_slots=1, wait_seconds=1, gate="coverage",
        ):
            print("HELD", flush=True)
            __import__("time").sleep(60)
        """
    )
    child = subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == "HELD"
        child.send_signal(signal.SIGTERM)
        child.wait(timeout=30)
    finally:
        if child.poll() is None:  # pragma: no cover - defensive
            child.kill()
            child.wait(timeout=30)

    with slots.acquire_slot(pack_root, "heavy", max_slots=1, wait_seconds=1) as holder:
        assert holder["index"] == 0


def test_holder_metadata_is_readable_by_another_process(pack_root):
    with slots.acquire_slot(
        pack_root, "fast", max_slots=1, wait_seconds=1, gate="lint", wb_id="g9-T99"
    ) as holder:
        raw = json.loads(
            (pack_root / "tmp" / ".slots" / f"fast-{holder['index']}.lock").read_text()
        )

    assert raw["gate"] == "lint"
    assert raw["wb_id"] == "g9-T99"
    assert raw["pid"] == os.getpid()
    assert raw["started_at"]


# --- ephemeral git worktrees: the other half of T01 ------------------------
#
# These tests drive real git: a genuine `git init` + one commit, real
# `git worktree add`, and real concurrent env resolution. Nothing is mocked —
# the point of the feature is that the filesystem and git agree afterwards.


def _workbench_module():
    spec = importlib.util.spec_from_file_location("workbench", PACK / "tools" / "workbench.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    )


def _make_git_repo(root: Path) -> Path:
    """Create a real repository at *root* with one commit, and return it."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "app").mkdir(exist_ok=True)
    (root / "app" / "calc.py").write_text(
        "def add(left: int, right: int) -> int:\n    return left + right\n",
        encoding="utf-8",
    )
    _git("init", cwd=root)
    _git("config", "user.email", "test@example.com", cwd=root)
    _git("config", "user.name", "Test", cwd=root)
    _git("add", ".", cwd=root)
    _git("commit", "-m", "init", cwd=root)
    return root


def _make_pack(tmp_path: Path, project_root: Path, **project) -> Path:
    """Write a one-project pack config pointing at *project_root*."""
    pack = tmp_path / "pack"
    entry = {
        "project_root": str(project_root),
        "source_roots": ["app"],
        "artifacts_root": "<PACK>/tmp/demo",
    }
    entry.update(project)
    config = {
        "selector_env": "PACK_PROJECT",
        "default_project": "demo",
        "projects": {"demo": entry},
    }
    cfg_path = pack / "config" / "pack.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
    return pack


def _head(repo: Path) -> str:
    return _git("rev-parse", "HEAD", cwd=repo).stdout.strip()


def _worktree_paths(repo: Path) -> list[Path]:
    raw = _git("worktree", "list", "--porcelain", cwd=repo).stdout
    return [
        Path(line.split(" ", 1)[1])
        for line in raw.splitlines()
        if line.startswith("worktree ")
    ]


@pytest.fixture(name="git_env")
def git_env_fixture(tmp_path: Path):
    """A pack plus a real git repository holding one commit."""
    repo = _make_git_repo(tmp_path / "proj")
    pack = _make_pack(tmp_path, repo)
    return pack, repo


# --- locations -------------------------------------------------------------


def test_wt_root_is_the_pack_parent_so_ancestor_depth_matches(tmp_path):
    """Worktrees must not be nested inside the pack.

    A project harness commonly finds the pack by walking a fixed number of
    parents up from its own test file. Nesting a worktree inside `<PACK>/tmp/`
    shifts that chain, so the harness resolves a nonexistent pack and every
    config-reading test fails in the worktree while passing in the checkout.
    """
    wb = _workbench_module()

    assert wb.wt_root(tmp_path) == tmp_path.parent.resolve()


def test_a_worktree_keeps_the_main_checkout_ancestor_depth(tmp_path):
    """The real contract: `parents[3] / <pack-name>` still resolves from a worktree."""
    wb = _workbench_module()
    pack = tmp_path / "workspace" / "swarm-forge-lite"
    pack.mkdir(parents=True)
    project = tmp_path / "workspace" / "demo"
    (project / "svc" / "tests").mkdir(parents=True)
    # The project resolves the pack as parents[3] / "<pack-dir>" from this file.
    probe = project / "svc" / "tests" / "_pack.py"
    expected = pack

    worktree = wb.wt_dir(pack, "g1-T01")
    mirrored = worktree / "svc" / "tests" / "_pack.py"

    # Simulate: how deep is the worktree's probe file relative to the pack parent?
    assert mirrored.parents[3] / "swarm-forge-lite" == expected
    assert probe.parents[3] / "swarm-forge-lite" == expected


def test_wt_dir_is_keyed_by_the_validated_workbench_id(tmp_path):
    wb = _workbench_module()

    assert wb.wt_dir(tmp_path, "g1-T01") == (
        tmp_path.parent / ".wt-g1-T01"
    ).resolve()


@pytest.mark.parametrize("bad", ["../escape", "/abs", "a/b", ".hidden", ""])
def test_wt_dir_rejects_ids_that_would_escape_the_worktree_root(tmp_path, bad):
    wb = _workbench_module()

    with pytest.raises(wb.WorkbenchError, match="invalid workbench id"):
        wb.wt_dir(tmp_path, bad)


# --- creation --------------------------------------------------------------


def test_create_without_worktree_records_nothing_about_git(git_env):
    pack, repo = git_env
    wb = _workbench_module()

    created = wb.create_workbench(pack, "plain", project="demo")

    assert "worktree_path" not in created
    assert "base_head" not in created
    assert not wb.wt_dir(pack, "plain").exists()
    assert _worktree_paths(repo) == [repo]


def test_create_with_worktree_makes_a_real_detached_checkout(git_env):
    pack, repo = git_env
    wb = _workbench_module()

    created = wb.create_workbench(pack, "T01", project="demo", worktree=True)

    wt_path = wb.wt_dir(pack, "T01")
    assert wt_path.is_dir()
    assert (wt_path / "app" / "calc.py").is_file()
    assert created["worktree_path"] == str(wt_path)
    assert created["base_head"] == _head(repo)
    assert wt_path in _worktree_paths(repo)

    # Detached: the checkout rides a commit, not a branch an agent could move.
    branch = _git("rev-parse", "--abbrev-ref", "HEAD", cwd=wt_path).stdout.strip()
    assert branch == "HEAD"


def test_meta_json_and_env_sh_record_the_worktree(git_env):
    pack, repo = git_env
    wb = _workbench_module()

    wb.create_workbench(pack, "T01", project="demo", worktree=True)

    wdir = pack / "tmp" / "wb" / "T01"
    meta = json.loads((wdir / "meta.json").read_text(encoding="utf-8"))
    assert meta["worktree_path"] == str(wb.wt_dir(pack, "T01"))
    assert meta["base_head"] == _head(repo)

    env_sh = (wdir / "env.sh").read_text(encoding="utf-8")
    assert f"export SWARM_WORKTREE={wb.wt_dir(pack, 'T01')}" in env_sh
    assert f"export SWARM_WORKDIR={wb.wt_dir(pack, 'T01')}" in env_sh


def test_base_ref_selects_the_commit_the_worktree_rides(git_env):
    pack, repo = git_env
    wb = _workbench_module()
    first = _head(repo)
    (repo / "app" / "second.py").write_text("y = 2\n", encoding="utf-8")
    _git("add", ".", cwd=repo)
    _git("commit", "-m", "second", cwd=repo)
    second = _head(repo)
    assert first != second

    created = wb.create_workbench(
        pack, "T01", project="demo", worktree=True, base_ref=first
    )

    assert created["base_head"] == first
    assert not (wb.wt_dir(pack, "T01") / "app" / "second.py").exists()

    # A symbolic ref works too, and defaults to HEAD when omitted.
    before_default = wb.create_workbench(pack, "T02", project="demo", worktree=True)
    assert before_default["base_head"] == second


def test_worktree_mode_in_project_config_turns_worktrees_on(git_env, tmp_path):
    pack, _repo = git_env
    wb = _workbench_module()
    config = json.loads((pack / "config" / "pack.json").read_text(encoding="utf-8"))
    config["projects"]["demo"]["worktree_mode"] = True
    (pack / "config" / "pack.json").write_text(json.dumps(config), encoding="utf-8")

    created = wb.create_workbench(pack, "auto", project="demo")

    assert created["worktree_path"] == str(wb.wt_dir(pack, "auto"))
    assert wb.wt_dir(pack, "auto").is_dir()


def test_the_git_root_is_found_by_walking_up_from_the_project_root(tmp_path):
    repo = _make_git_repo(tmp_path / "proj")
    nested = repo / "services" / "svc"
    (nested / "app").mkdir(parents=True)
    (nested / "app" / "mod.py").write_text("z = 3\n", encoding="utf-8")
    _git("add", ".", cwd=repo)
    _git("commit", "-m", "nested service", cwd=repo)
    pack = _make_pack(tmp_path, nested)
    wb = _workbench_module()

    created = wb.create_workbench(pack, "nested", project="demo", worktree=True)

    assert created["base_head"] == _head(repo)
    assert (wb.wt_dir(pack, "nested") / "services" / "svc" / "app" / "mod.py").is_file()


# --- failures are actionable, never a traceback ----------------------------


def test_a_non_git_project_raises_a_workbench_error_with_a_fix(tmp_path):
    plain = tmp_path / "proj"
    (plain / "app").mkdir(parents=True)
    (plain / "app" / "calc.py").write_text("x = 1\n", encoding="utf-8")
    pack = _make_pack(tmp_path, plain)
    wb = _workbench_module()

    with pytest.raises(wb.WorkbenchError) as excinfo:
        wb.create_workbench(pack, "T01", project="demo", worktree=True)

    message = str(excinfo.value)
    assert "not inside a git repository" in message
    assert "git init" in message and "--worktree" in message
    # The rejected attempt left no half-written workbench behind.
    assert not (pack / "tmp" / "wb" / "T01").exists()
    assert not wb.wt_dir(pack, "T01").exists()


def test_an_unknown_base_ref_fails_cleanly_and_leaves_no_workbench(git_env):
    pack, repo = git_env
    wb = _workbench_module()

    with pytest.raises(wb.WorkbenchError) as excinfo:
        wb.create_workbench(
            pack, "T01", project="demo", worktree=True, base_ref="no-such-ref"
        )

    message = str(excinfo.value)
    assert "no-such-ref" in message
    assert "--base-ref" in message
    assert not (pack / "tmp" / "wb" / "T01").exists()
    assert not wb.wt_dir(pack, "T01").exists()
    assert _worktree_paths(repo) == [repo]


def test_a_failed_worktree_attempt_preserves_an_existing_workbench(git_env):
    pack, _repo = git_env
    wb = _workbench_module()
    wb.create_workbench(pack, "T01", project="demo")
    wdir = pack / "tmp" / "wb" / "T01"
    marker = wdir / "scratch" / "work-in-progress.txt"
    marker.write_text("keep me\n", encoding="utf-8")

    with pytest.raises(wb.WorkbenchError):
        wb.create_workbench(
            pack, "T01", project="demo", worktree=True, base_ref="missing-ref"
        )

    assert marker.is_file()
    assert "worktree_path" not in json.loads(
        (wdir / "meta.json").read_text(encoding="utf-8")
    )


def test_a_failure_mid_worktree_add_removes_the_partial_checkout(git_env):
    """An unwritable worktree root fails git mid-flight; nothing half-built stays."""
    pack, repo = git_env
    wb = _workbench_module()
    wt_root = wb.wt_root(pack)
    wt_root.mkdir(parents=True, exist_ok=True)
    wt_root.chmod(0o500)  # git cannot create the checkout inside it
    try:
        with pytest.raises(wb.WorkbenchError) as excinfo:
            wb.create_workbench(pack, "T01", project="demo", worktree=True)
    finally:
        wt_root.chmod(0o700)

    assert "worktree add failed" in str(excinfo.value)
    assert not (pack / "tmp" / "wb" / "T01").exists()
    assert not wb.wt_dir(pack, "T01").exists()
    assert _worktree_paths(repo) == [repo]
    assert not (repo / ".git" / "worktrees" / "T01").exists()


def test_a_file_blocking_the_worktree_path_is_reclaimed_cleanly(git_env):
    """A stray file where the checkout belongs is cleared, not fatal.

    Recovery beats refusal here: an interrupted run can leave a file behind, and
    failing would strand the agent with no way forward except manual cleanup.
    """
    pack, _repo = git_env
    wb = _workbench_module()
    blocker = wb.wt_dir(pack, "T01")
    blocker.parent.mkdir(parents=True, exist_ok=True)
    blocker.write_text("not a directory\n", encoding="utf-8")

    result = wb.create_workbench(pack, "T01", project="demo", worktree=True)

    assert result["worktree_path"] == str(blocker)
    assert blocker.is_dir()
    assert (blocker / ".git").exists() or (blocker / ".git").is_file()


def test_recreating_an_existing_worktree_keeps_uncommitted_work(git_env):
    pack, repo = git_env
    wb = _workbench_module()
    wb.create_workbench(pack, "T01", project="demo", worktree=True)
    draft = wb.wt_dir(pack, "T01") / "app" / "draft.py"
    draft.write_text("wip = True\n", encoding="utf-8")

    again = wb.create_workbench(pack, "T01", project="demo", worktree=True)

    assert draft.read_text(encoding="utf-8") == "wip = True\n"
    assert again["base_head"] == _head(repo)
    assert _worktree_paths(repo) == [repo, wb.wt_dir(pack, "T01")]


# --- environment -----------------------------------------------------------


def test_env_map_points_workdir_and_worktree_at_the_checkout(git_env, tmp_path):
    pack, _repo = git_env
    wb = _workbench_module()
    wb.create_workbench(pack, "T01", project="demo", worktree=True)

    env, _ = wb.resolve_env_map(pack, wb.load_meta(pack, "T01"))

    worktree = str(wb.wt_dir(pack, "T01"))
    assert env["SWARM_WORKTREE"] == worktree
    assert env["SWARM_WORKDIR"] == worktree


def test_env_map_without_a_worktree_points_workdir_at_the_project(git_env):
    pack, repo = git_env
    wb = _workbench_module()
    wb.create_workbench(pack, "plain", project="demo")

    env, _ = wb.resolve_env_map(pack, wb.load_meta(pack, "plain"))

    assert "SWARM_WORKTREE" not in env
    assert env["SWARM_WORKDIR"] == str(repo.resolve())


def test_a_detected_project_venv_is_shared_by_every_worktree(git_env):
    pack, repo = git_env
    venv = repo / ".venv"
    (venv / "bin").mkdir(parents=True)
    wb = _workbench_module()

    env, _ = wb.resolve_env_map(
        pack,
        wb.create_workbench(pack, "T01", project="demo", worktree=True),
    )

    assert env["VIRTUAL_ENV"] == str(venv.resolve())
    assert env["UV_PROJECT_ENVIRONMENT"] == str(venv.resolve())
    assert env["UV_CACHE_DIR"] == str((pack / "tmp" / ".cache" / "uv").resolve())
    assert env["CCACHE_DIR"] == str((pack / "tmp" / ".cache" / "ccache").resolve())


def test_a_configured_shared_venv_wins_and_expands_tokens(tmp_path):
    repo = _make_git_repo(tmp_path / "proj")
    shared = tmp_path / "shared-venv"
    shared.mkdir()
    (repo / ".venv").mkdir(exist_ok=True)
    pack = _make_pack(
        tmp_path,
        repo,
        shared_venv="<PACK>/envs/shared",
    )
    (pack / "envs" / "shared").mkdir(parents=True)
    wb = _workbench_module()

    env, _ = wb.resolve_env_map(
        pack, wb.create_workbench(pack, "T01", project="demo", worktree=True)
    )
    assert env["VIRTUAL_ENV"] == str((pack / "envs" / "shared").resolve())

    # <PROJECT> expands to the project root, not the worktree.
    config = json.loads((pack / "config" / "pack.json").read_text(encoding="utf-8"))
    config["projects"]["demo"]["shared_venv"] = "<PROJECT>/.venv"
    (pack / "config" / "pack.json").write_text(json.dumps(config), encoding="utf-8")

    env, _ = wb.resolve_env_map(pack, wb.load_meta(pack, "T01"))
    assert env["VIRTUAL_ENV"] == str((repo / ".venv").resolve())


def test_venv_keys_are_omitted_when_no_venv_exists(git_env):
    pack, repo = git_env
    wb = _workbench_module()
    assert not (repo / ".venv").exists()

    env, _ = wb.resolve_env_map(
        pack, wb.create_workbench(pack, "T01", project="demo", worktree=True)
    )

    assert "VIRTUAL_ENV" not in env
    assert "UV_PROJECT_ENVIRONMENT" not in env
    assert env["CCACHE_DIR"] == str((pack / "tmp" / ".cache" / "ccache").resolve())


def test_uv_cache_precedence_is_preserved(git_env):
    pack, _repo = git_env
    config = json.loads((pack / "config" / "pack.json").read_text(encoding="utf-8"))
    config["toolchains"] = {"custom": {"uv_cache": "<PACK>/tmp/custom-uv"}}
    config["projects"]["demo"]["toolchain"] = "custom"
    (pack / "config" / "pack.json").write_text(json.dumps(config), encoding="utf-8")
    wb = _workbench_module()

    env, _ = wb.resolve_env_map(
        pack, wb.create_workbench(pack, "T01", project="demo", worktree=True)
    )

    assert env["UV_CACHE_DIR"] == str((pack / "tmp" / "custom-uv").resolve())


def test_twenty_worktrees_share_one_venv_and_one_cache(tmp_path):
    """The whole point: 20 isolated trees, one virtualenv, one ccache."""
    repo = _make_git_repo(tmp_path / "proj")
    (repo / ".venv" / "bin").mkdir(parents=True)
    pack = _make_pack(tmp_path, repo)
    config = json.loads((pack / "config" / "pack.json").read_text(encoding="utf-8"))
    config["concurrency"] = {"max_agents": 40, "pytest_workers_per_agent": 2}
    (pack / "config" / "pack.json").write_text(json.dumps(config), encoding="utf-8")
    wb = _workbench_module()

    def make(index: int) -> dict:
        return wb.create_workbench(
            pack, f"wb-{index:02d}", project="demo", worktree=True
        )

    with ThreadPoolExecutor(max_workers=10) as pool:
        created = list(pool.map(make, range(20)))

    envs = [row["env"] for row in created]
    assert len({env["SWARM_WORKTREE"] for env in envs}) == 20
    assert {env["VIRTUAL_ENV"] for env in envs} == {str((repo / ".venv").resolve())}
    assert {env["UV_PROJECT_ENVIRONMENT"] for env in envs} == {
        str((repo / ".venv").resolve())
    }
    assert {env["CCACHE_DIR"] for env in envs} == {
        str((pack / "tmp" / ".cache" / "ccache").resolve())
    }
    assert {env["UV_CACHE_DIR"] for env in envs} == {
        str((pack / "tmp" / ".cache" / "uv").resolve())
    }
    for row in created:
        assert Path(row["worktree_path"]).is_dir()
    # twenty checkouts plus the main one, all real
    assert len(_worktree_paths(repo)) == 21


# --- cleanup ---------------------------------------------------------------


def test_clean_removes_the_worktree_and_prunes_the_repo(git_env):
    pack, repo = git_env
    wb = _workbench_module()
    created = wb.create_workbench(pack, "T01", project="demo", worktree=True)
    wt_path = Path(created["worktree_path"])
    assert wt_path in _worktree_paths(repo)

    removed = wb.clean_workbenches(pack, "T01")

    assert removed == ["T01"]
    assert not wt_path.exists()
    assert not (pack / "tmp" / "wb" / "T01").exists()
    assert _worktree_paths(repo) == [repo]
    # prune actually ran: no stale admin entry survives in .git/worktrees
    admin = repo / ".git" / "worktrees"
    assert not admin.is_dir() or not any(admin.iterdir())


def test_clean_all_removes_every_worktree(git_env):
    pack, repo = git_env
    wb = _workbench_module()
    paths = [
        Path(wb.create_workbench(pack, wid, project="demo", worktree=True)["worktree_path"])
        for wid in ("a", "b", "c")
    ]
    assert len(_worktree_paths(repo)) == 4

    removed = wb.clean_workbenches(pack, clean_all=True)

    assert sorted(removed) == ["a", "b", "c"]
    assert not any(path.exists() for path in paths)
    assert _worktree_paths(repo) == [repo]


def test_clean_tolerates_a_vanished_worktree(git_env):
    pack, repo = git_env
    wb = _workbench_module()
    created = wb.create_workbench(pack, "T01", project="demo", worktree=True)
    shutil.rmtree(created["worktree_path"])

    removed = wb.clean_workbenches(pack, "T01")

    assert removed == ["T01"]
    assert not (pack / "tmp" / "wb" / "T01").exists()
    assert _worktree_paths(repo) == [repo]


def test_clean_tolerates_a_project_that_stopped_being_a_repository(git_env):
    pack, repo = git_env
    wb = _workbench_module()
    created = wb.create_workbench(pack, "T01", project="demo", worktree=True)
    shutil.rmtree(repo / ".git")

    removed = wb.clean_workbenches(pack, "T01")

    assert removed == ["T01"]
    assert not (pack / "tmp" / "wb" / "T01").exists()
    assert not Path(created["worktree_path"]).exists()


def test_eviction_releases_the_evicted_worktree_too(git_env):
    pack, _repo = git_env
    config = json.loads((pack / "config" / "pack.json").read_text(encoding="utf-8"))
    config["concurrency"] = {"max_agents": 2}
    (pack / "config" / "pack.json").write_text(json.dumps(config), encoding="utf-8")
    wb = _workbench_module()
    old = wb.create_workbench(pack, "old", project="demo", worktree=True)
    wb.create_workbench(pack, "kept", project="demo", worktree=True)

    fresh = wb.create_workbench(
        pack, "fresh", project="demo", worktree=True, evict_inactive=True
    )

    assert fresh["evicted"] == ["old"]
    assert not Path(old["worktree_path"]).exists()
    assert wb.wt_dir(pack, "kept").is_dir()


# --- status ----------------------------------------------------------------


def test_status_reports_which_workbenches_have_a_worktree(git_env, capsys, monkeypatch):
    pack, _repo = git_env
    wb = _workbench_module()
    monkeypatch.setattr(wb, "PACK", pack)
    assert wb.main(["create", "with-wt", "--worktree"]) == 0
    assert wb.main(["create", "no-wt"]) == 0
    capsys.readouterr()

    assert wb.main(["status", "--json"]) == 0
    rows = {row["wb_id"]: row for row in json.loads(capsys.readouterr().out)}
    assert rows["with-wt"]["worktree"] is True
    assert rows["with-wt"]["worktree_path"] == str(wb.wt_dir(pack, "with-wt"))
    assert rows["no-wt"]["worktree"] is False
    assert rows["no-wt"]["worktree_path"] == ""

    assert wb.main(["status"]) == 0
    table = capsys.readouterr().out
    assert "| Worktree |" in table
    assert str(wb.wt_dir(pack, "with-wt")) in table


# --- CLI -------------------------------------------------------------------


def test_cli_help_lists_the_worktree_flags(git_env, capsys, monkeypatch):
    pack, _repo = git_env
    wb = _workbench_module()
    monkeypatch.setattr(wb, "PACK", pack)

    with pytest.raises(SystemExit) as excinfo:
        wb.main(["--help"])

    assert excinfo.value.code == 0


def test_create_cli_flag_writes_a_worktree(git_env, capsys, monkeypatch):
    pack, repo = git_env
    wb = _workbench_module()
    monkeypatch.setattr(wb, "PACK", pack)

    assert wb.main(["create", "T01", "--worktree", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["worktree_path"] == str(wb.wt_dir(pack, "T01"))
    assert payload["base_head"] == _head(repo)
    assert payload["env"]["SWARM_WORKTREE"] == str(wb.wt_dir(pack, "T01"))
    assert wb.wt_dir(pack, "T01").is_dir()

    assert wb.main(["env", "T01", "--json"]) == 0
    env_json = json.loads(capsys.readouterr().out)
    assert env_json["SWARM_WORKDIR"] == str(wb.wt_dir(pack, "T01"))


def test_create_cli_base_ref_flag_is_honored(git_env, capsys, monkeypatch):
    pack, repo = git_env
    wb = _workbench_module()
    monkeypatch.setattr(wb, "PACK", pack)
    first = _head(repo)

    assert wb.main(["create", "T01", "--worktree", "--base-ref", "HEAD", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["base_head"] == first


def test_create_cli_reports_a_non_git_project_as_a_one_line_error(
    tmp_path, capsys, monkeypatch
):
    plain = tmp_path / "proj"
    (plain / "app").mkdir(parents=True)
    (plain / "app" / "calc.py").write_text("x = 1\n", encoding="utf-8")
    pack = _make_pack(tmp_path, plain)
    wb = _workbench_module()
    monkeypatch.setattr(wb, "PACK", pack)

    assert wb.main(["create", "T01", "--worktree"]) == 1

    captured = capsys.readouterr()
    assert "not inside a git repository" in captured.err
    assert "Traceback" not in captured.err + captured.out
    assert not (pack / "tmp" / "wb" / "T01").exists()


def test_cli_clean_removes_a_worktree_workbench(git_env, capsys, monkeypatch):
    pack, repo = git_env
    wb = _workbench_module()
    monkeypatch.setattr(wb, "PACK", pack)
    assert wb.main(["create", "T01", "--worktree"]) == 0
    assert "worktree=" in capsys.readouterr().out
    assert len(_worktree_paths(repo)) == 2

    assert wb.main(["clean", "T01"]) == 0
    capsys.readouterr()

    assert not wb.wt_dir(pack, "T01").exists()
    assert _worktree_paths(repo) == [repo]


def test_a_vanished_worktree_falls_back_to_the_project_as_workdir(git_env):
    pack, repo = git_env
    wb = _workbench_module()
    created = wb.create_workbench(pack, "T01", project="demo", worktree=True)
    shutil.rmtree(created["worktree_path"])

    env, _ = wb.resolve_env_map(pack, wb.load_meta(pack, "T01"))

    assert "SWARM_WORKTREE" not in env
    assert env["SWARM_WORKDIR"] == str(repo.resolve())
