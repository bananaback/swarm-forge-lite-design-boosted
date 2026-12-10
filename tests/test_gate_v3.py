"""T02 — tiered gates, admission slots, xdist, timeouts, hashed receipts.

Every behaviour the upgrade plan promised for `tools/gate.py` is pinned here
against real subprocesses, real git repositories and real `fcntl` slot
contention. Nothing is mocked that can be exercised for real; the two
deliberate exceptions are the `xdist` probe (the plugin may legitimately be
absent, so the probe is monkeypatched to prove both branches) and the slot
timeout (the pool is genuinely exhausted by a nested acquisition).
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACK / "tools"))

import slots

GATE = PACK / "tools" / "gate.py"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _gate_module():
    """Load `tools/gate.py` the same way the contract suite does."""
    spec = importlib.util.spec_from_file_location("gate_v3", GATE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(name="gate")
def gate_fixture():
    module = _gate_module()
    module._reset_xdist_probe()
    yield module
    module._reset_xdist_probe()


@pytest.fixture(autouse=True)
def _isolate_workbench_env(monkeypatch):
    """A developer's workbench env must never decide what a test asserts."""
    for key in ("SWARM_WB", "SWARM_ARTIFACTS_DIR", "SWARM_WORKERS", "PACK_PROJECT"):
        monkeypatch.delenv(key, raising=False)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=False,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.com",
        },
    )


def _init_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    assert _git(root, "init", "-q").returncode == 0
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    return root


def _commit_all(root: Path, message: str = "c") -> None:
    assert _git(root, "add", "-A").returncode == 0
    assert _git(root, "commit", "-q", "-m", message).returncode == 0


class Pack:
    """A throwaway pack + project pair with a real `pack.json`."""

    def __init__(self, tmp_path: Path, gates: dict[str, list[str]], **entry_extra):
        self.root = tmp_path / "pack"
        self.project = tmp_path / "proj"
        self.project.mkdir(parents=True, exist_ok=True)
        (self.root / "config").mkdir(parents=True, exist_ok=True)
        self.entry: dict = {
            "project_root": str(self.project),
            "source_roots": ["app"],
            "unit_paths": "tests/unit",
            "lint_paths": ".",
            "artifacts_root": "<PACK>/tmp/artifacts",
            "gates": gates,
        }
        self.entry.update(entry_extra)
        self.config = {
            "selector_env": "PACK_PROJECT",
            "default_project": "demo",
            "projects": {"demo": self.entry},
        }
        self.write()

    def write(self) -> None:
        (self.root / "config" / "pack.json").write_text(
            json.dumps(self.config), encoding="utf-8"
        )

    def gates(self):
        module = _gate_module()
        module.PACK = self.root
        return module.resolve(
            self.project,
            self.entry,
            config=self.config,
            artifacts=self.root / "tmp" / "artifacts",
        )

    def context(self, module, **kwargs):
        return module.make_context(
            self.root,
            "demo",
            self.entry,
            self.config,
            project=self.project,
            artifacts=self.root / "tmp" / "artifacts",
            **kwargs,
        )

    def run(self, module, argv, env=None):
        """Run `gate.main` in process against this pack.

        A developer's `SWARM_WB`/`SWARM_ARTIFACTS_DIR` must never leak into a
        test, so both are cleared unless *env* sets them explicitly.
        """
        module.PACK = self.root
        saved = {
            key: os.environ.get(key)
            for key in ("PACK_PROJECT", "SWARM_WB", "SWARM_ARTIFACTS_DIR")
        }
        os.environ["PACK_PROJECT"] = "demo"
        os.environ.pop("SWARM_WB", None)
        os.environ.pop("SWARM_ARTIFACTS_DIR", None)
        for key, value in (env or {}).items():
            os.environ[key] = value
        try:
            return module.main(list(argv))
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    @property
    def receipts(self) -> Path:
        return self.root / "tmp" / "artifacts" / "receipts"


def _receipt(pack: Pack, gate_name: str) -> dict:
    path = pack.receipts / f"{gate_name}.json"
    assert path.is_file(), f"missing receipt {path}"
    return json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 1. worktree cwd resolution
# ---------------------------------------------------------------------------


def test_gates_run_inside_the_active_worktree(tmp_path, monkeypatch):
    pack = Pack(tmp_path, {"probe": [sys.executable, "-c", "print('ran')"]})
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / "app").mkdir()
    wb_dir = pack.root / "tmp" / "wb" / "g1-T02"
    wb_dir.mkdir(parents=True)
    (wb_dir / "meta.json").write_text(
        json.dumps({"wb_id": "g1-T02", "worktree_path": str(worktree)}),
        encoding="utf-8",
    )
    module = _gate_module()
    monkeypatch.setenv("SWARM_WB", "g1-T02")
    monkeypatch.setenv("PACK_PROJECT", "demo")

    ctx = pack.context(module)

    assert ctx.workdir == worktree.resolve()
    assert ctx.project == worktree.resolve()
    assert ctx.checkout == pack.project.resolve()


def test_without_a_worktree_nothing_changes(tmp_path, monkeypatch):
    pack = Pack(tmp_path, {"probe": [sys.executable, "-c", "print('ran')"]})
    module = _gate_module()
    monkeypatch.setenv("SWARM_WB", "g1-none")
    monkeypatch.setenv("PACK_PROJECT", "demo")

    ctx = pack.context(module)

    assert ctx.workdir == pack.project.resolve()
    assert ctx.project == pack.project.resolve()


def test_a_worktree_path_that_vanished_falls_back_to_the_checkout(
    tmp_path, monkeypatch
):
    pack = Pack(tmp_path, {"probe": [sys.executable, "-c", "print('ran')"]})
    wb_dir = pack.root / "tmp" / "wb" / "g1-dead"
    wb_dir.mkdir(parents=True)
    (wb_dir / "meta.json").write_text(
        json.dumps({"worktree_path": str(tmp_path / "gone")}), encoding="utf-8"
    )
    module = _gate_module()
    monkeypatch.setenv("SWARM_WB", "g1-dead")
    monkeypatch.setenv("PACK_PROJECT", "demo")

    ctx = pack.context(module)

    assert ctx.workdir == pack.project.resolve()


def test_gates_cwd_is_appended_inside_the_worktree(tmp_path, monkeypatch):
    pack = Pack(
        tmp_path,
        {"probe": [sys.executable, "-c", "print('ran')"]},
        gates_cwd="svc",
    )
    worktree = tmp_path / "wt"
    (worktree / "svc").mkdir(parents=True)
    wb_dir = pack.root / "tmp" / "wb" / "g1-T02"
    wb_dir.mkdir(parents=True)
    (wb_dir / "meta.json").write_text(
        json.dumps({"worktree_path": str(worktree)}), encoding="utf-8"
    )
    module = _gate_module()
    monkeypatch.setenv("SWARM_WB", "g1-T02")
    monkeypatch.setenv("PACK_PROJECT", "demo")

    ctx = pack.context(module)

    assert ctx.workdir == (worktree.resolve() / "svc").resolve()


# ---------------------------------------------------------------------------
# 2. admission slot tiers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "tier"),
    [
        ("lint", "fast"),
        ("format_check", "fast"),
        ("unit", "fast"),
        ("fast", "fast"),
        ("dry", "fast"),
        ("crap", "fast"),
        ("coverage", "heavy"),
        ("lcov", "heavy"),
        ("acceptance", "heavy"),
        ("full", "heavy"),
        ("property", "heavy"),
        ("native_build", "heavy"),
        ("totally_unknown", "heavy"),
    ],
)
def test_gate_tier_classification(gate, name, tier):
    assert gate.gate_tier(name) == tier


def test_dry_run_acquires_no_slot(tmp_path, monkeypatch, capsys):
    pack = Pack(tmp_path, {"probe": [sys.executable, "-c", "print('ran')"]})
    module = _gate_module()
    module.PACK = pack.root
    monkeypatch.setenv("PACK_PROJECT", "demo")

    calls: list[str] = []
    real_acquire = module.slots.acquire_slot

    def spy(pack_path, tier, **kwargs):
        calls.append(tier)
        return real_acquire(pack_path, tier, **kwargs)

    monkeypatch.setattr(module.slots, "acquire_slot", spy)

    assert module.main(["probe", "--dry-run"]) == 0

    capsys.readouterr()
    assert calls == []


def test_each_gate_acquires_a_slot_of_its_own_tier(tmp_path, monkeypatch, capsys):
    pack = Pack(
        tmp_path,
        {
            "lint": [sys.executable, "-c", "print('ran')"],
            "coverage": [sys.executable, "-c", "print('heavy')"],
        },
    )
    pack.config["admission"] = {"max_fast_gates": 4, "max_heavy_gates": 1}
    pack.write()
    module = _gate_module()
    module.PACK = pack.root
    monkeypatch.setenv("PACK_PROJECT", "demo")

    seen: list[tuple[str, int]] = []
    real_acquire = module.slots.acquire_slot

    def spy(pack_path, tier, **kwargs):
        seen.append((tier, kwargs["max_slots"]))
        return real_acquire(pack_path, tier, **kwargs)

    monkeypatch.setattr(module.slots, "acquire_slot", spy)

    assert module.main(["lint", "coverage"]) == 0

    capsys.readouterr()
    assert seen == [("fast", 4), ("heavy", 1)]


def test_an_exhausted_pool_returns_75_and_writes_no_receipt(
    tmp_path, monkeypatch, capsys
):
    pack = Pack(tmp_path, {"unit": [sys.executable, "-c", "print('ran')"]})
    pack.config["admission"] = {"max_fast_gates": 1, "slot_wait_seconds": 1}
    pack.write()
    module = _gate_module()
    module.PACK = pack.root
    monkeypatch.setenv("PACK_PROJECT", "demo")

    with slots.acquire_slot(
        pack.root, "fast", max_slots=1, wait_seconds=1, gate="lint", wb_id="other"
    ):
        code = module.main(["unit", "--receipt"])

    captured = capsys.readouterr()
    assert code == 75
    assert "no free fast gate slot" in captured.err
    assert not (pack.receipts / "unit.json").exists()


def test_the_slot_names_the_gate_and_workbench_it_serves(tmp_path, monkeypatch):
    pack = Pack(tmp_path, {"lint": [sys.executable, "-c", "print('ran')"]})
    module = _gate_module()
    monkeypatch.setenv("PACK_PROJECT", "demo")
    # A receipt-writing run also proves the slot dir landed under the pack.
    pack.run(module, ["lint", "--receipt"], env={"SWARM_WB": "g9-T02"})

    records = list((pack.root / "tmp" / ".slots").glob("fast-*.lock"))
    assert records, "the admission pool never created a lock file"
    payload = json.loads(records[0].read_text(encoding="utf-8"))
    assert payload["gate"] == "lint"
    assert payload["wb_id"] == "g9-T02"


# ---------------------------------------------------------------------------
# 3. pytest -n injection and parallel coverage safety
# ---------------------------------------------------------------------------


def test_xdist_probe_is_cached_and_monkeypatchable(gate, monkeypatch):
    calls: list[str] = []

    def fake_find_spec(name, *args, **kwargs):
        calls.append(name)
        return object() if name == "xdist" else None

    monkeypatch.setattr(gate.importlib.util, "find_spec", fake_find_spec)

    assert gate._xdist_available() is True
    assert gate._xdist_available() is True
    assert calls == ["xdist"], "the probe must be cached after the first call"


def test_pytest_workers_injected_when_xdist_is_importable(gate, monkeypatch):
    monkeypatch.setattr(
        gate.importlib.util, "find_spec", lambda name, *a, **k: object()
    )
    gate._reset_xdist_probe()

    command = gate.inject_pytest_workers(
        [sys.executable, "-m", "pytest", "-q", "tests/unit"],
        workers=3,
        xdist_available=True,
    )

    assert command == [
        sys.executable,
        "-m",
        "pytest",
        "-n",
        "3",
        "-q",
        "tests/unit",
    ]


def test_no_workers_injected_when_xdist_is_missing(gate):
    command = [sys.executable, "-m", "pytest", "-q", "tests/unit"]

    result = gate.inject_pytest_workers(command, workers=4, xdist_available=False)

    assert result == command


def test_a_user_supplied_n_is_never_duplicated(gate):
    for preset in (["-n", "2"], ["-n2"]):
        command = [sys.executable, "-m", "pytest", *preset, "tests/unit"]

        result = gate.inject_pytest_workers(command, workers=4, xdist_available=True)

        assert result == command


def test_a_single_worker_means_no_injection(gate):
    command = [sys.executable, "-m", "pytest", "-q", "tests/unit"]

    assert (
        gate.inject_pytest_workers(command, workers=1, xdist_available=True) == command
    )


def test_non_pytest_commands_are_untouched(gate):
    command = [sys.executable, "-m", "metrics.crap", "--threshold", "10"]

    assert (
        gate.inject_pytest_workers(command, workers=8, xdist_available=True) == command
    )


def test_workers_come_from_concurrency_config(gate):
    assert gate._pytest_workers({"concurrency": {"pytest_workers_per_agent": 4}}) == 4
    assert gate._pytest_workers({}) == 1
    assert gate._pytest_workers({"concurrency": {"pytest_workers_per_agent": 0}}) == 1
    assert gate._pytest_workers({"concurrency": {"pytest_workers_per_agent": "x"}}) == 1


def test_the_workbench_worker_budget_wins_over_the_config(gate, monkeypatch):
    """`workbench.py` exports SWARM_WORKERS per workbench; honour it."""
    monkeypatch.setenv("SWARM_WORKERS", "5")
    assert gate._pytest_workers({"concurrency": {"pytest_workers_per_agent": 2}}) == 5

    monkeypatch.setenv("SWARM_WORKERS", "")
    assert gate._pytest_workers({"concurrency": {"pytest_workers_per_agent": 2}}) == 2


def test_parallel_coverage_is_detected_and_made_safe(gate):
    command = [
        sys.executable,
        "-m",
        "coverage",
        "run",
        "--branch",
        "--data-file",
        "/art/.coverage",
        "-m",
        "pytest",
        "-n",
        "2",
        "-q",
        "tests/unit",
    ]

    assert gate.is_parallel_coverage(command) is True
    safe = gate.add_coverage_parallel_mode(command)
    assert "--parallel-mode" in safe
    # --parallel-mode must be a `coverage run` option, before `-m pytest`.
    assert safe.index("--parallel-mode") < safe.index("pytest")
    assert gate.coverage_data_file(safe, Path("/art")) == Path("/art/.coverage")
    assert gate.coverage_combine_command(safe, Path("/art/.coverage")) == [
        sys.executable,
        "-m",
        "coverage",
        "combine",
        "--data-file",
        "/art/.coverage",
    ]


def test_serial_coverage_keeps_the_data_file_alone(gate):
    command = [
        sys.executable,
        "-m",
        "coverage",
        "run",
        "--data-file",
        "/art/.coverage",
        "-m",
        "pytest",
        "-q",
        "tests/unit",
    ]

    assert gate.is_parallel_coverage(command) is False
    assert "--parallel-mode" not in gate.add_coverage_parallel_mode(command)


def test_the_full_composite_combines_coverage_before_lcov(gate, tmp_path, monkeypatch):
    """A parallel coverage pass must be combined before `coverage lcov` reads it."""
    pack = Pack(tmp_path, {}, source_roots=["app"])
    pack.config["concurrency"] = {"pytest_workers_per_agent": 2}
    pack.write()
    monkeypatch.setenv("PACK_PROJECT", "demo")
    monkeypatch.setattr(gate, "_xdist_available", lambda: True)

    ctx = pack.context(gate)
    steps = gate.plan_gate(ctx, "full")
    coverage_steps = [step for step in steps if step.gate == "coverage"]

    assert [step.auxiliary for step in coverage_steps] == [False, True]
    assert "--parallel-mode" in coverage_steps[0].command
    assert coverage_steps[1].command[-3:] == [
        "combine",
        "--data-file",
        str(pack.root / "tmp" / "artifacts" / ".coverage"),
    ]


def test_parallel_coverage_combine_really_works_on_disk(tmp_path, gate):
    """Exercise `coverage run --parallel-mode` + `coverage combine` for real."""
    workdir = tmp_path / "proj"
    workdir.mkdir()
    (workdir / "app").mkdir()
    (workdir / "app" / "mod.py").write_text(
        "def f():\n    return 1\n", encoding="utf-8"
    )
    (workdir / "drive.py").write_text("import app.mod\n", encoding="utf-8")
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    data_file = artifacts / ".coverage"

    run_command = [
        sys.executable,
        "-m",
        "coverage",
        "run",
        "--branch",
        f"--source={workdir / 'app'}",
        "--data-file",
        str(data_file),
        "drive.py",
    ]
    parallel = gate.add_coverage_parallel_mode(
        [*run_command[:4], "--parallel-mode", *run_command[4:]]
    )
    code, timed_out, _stdout, err = gate.run_command(
        parallel, workdir, dict(os.environ), 120
    )
    assert (code, timed_out) == (0, False), err
    assert list(artifacts.glob(".coverage.*")), "parallel mode wrote no shard files"

    combine = gate.coverage_combine_command(run_command, data_file)
    code, timed_out, _out, err = gate.run_command(
        combine, workdir, dict(os.environ), 120
    )

    assert (code, timed_out) == (0, False), err
    assert data_file.is_file(), "coverage combine produced no data file"
    assert not list(artifacts.glob(".coverage.*")), "shards survived the combine"


# ---------------------------------------------------------------------------
# 4. composite gates fast / full
# ---------------------------------------------------------------------------


def _echo(name: str) -> list[str]:
    return [sys.executable, "-c", f"print('step {name}')"]


def _fake_pytest(tmp_path: Path, name: str, unit_root: str = "tests/unit") -> list[str]:
    """A real subprocess that *is* named pytest and prints the args it received.

    The gate recognises pytest by its program name, so the fake must actually be
    called that; everything else about it is a real executable on disk.
    """
    binary = tmp_path / "bin" / "pytest"
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_text(
        f"import sys\nprint('step {name}', *sys.argv[1:])\n",
        encoding="utf-8",
    )
    binary.chmod(0o755)
    return [sys.executable, str(binary), "-q", unit_root]


def test_fast_expands_in_the_documented_order(gate, tmp_path, monkeypatch):
    pack = Pack(
        tmp_path,
        {
            "lint": _echo("lint"),
            "format_check": _echo("format_check"),
            "unit": _echo("unit"),
            "crap": _echo("crap"),
            "dry": _echo("dry"),
        },
    )
    monkeypatch.setenv("PACK_PROJECT", "demo")

    ctx = pack.context(gate, gates=pack.gates())
    steps = gate.plan_gate(ctx, "fast")

    assert [step.gate for step in steps] == [
        "lint",
        "format_check",
        "unit",
        "crap",
        "dry",
    ]
    assert "--changed" in steps[3].command  # crap --changed
    assert "--changed" in steps[4].command  # dry --changed


def test_full_expands_in_the_documented_order(gate, tmp_path, monkeypatch):
    pack = Pack(
        tmp_path,
        {
            "lint": _echo("lint"),
            "format_check": _echo("format_check"),
            "coverage": _fake_pytest(tmp_path, "coverage"),
            "lcov": _echo("lcov"),
            "crap": _echo("crap"),
            "dry": _echo("dry"),
            "acceptance": _echo("acceptance"),
            "property": _echo("property"),
        },
    )
    monkeypatch.setenv("PACK_PROJECT", "demo")

    ctx = pack.context(gate, gates=pack.gates())
    steps = gate.plan_gate(ctx, "full")

    assert [step.gate for step in steps] == [
        "lint",
        "format_check",
        "coverage",
        "lcov",
        "crap",
        "dry",
        "acceptance",
        "property",
    ]
    assert "--strict-changed" in steps[4].command


def test_full_omits_property_when_it_is_not_configured(gate, tmp_path, monkeypatch):
    pack = Pack(
        tmp_path,
        {
            "lint": _echo("lint"),
            "format_check": _echo("format_check"),
        },
        source_roots=[],
    )
    monkeypatch.setenv("PACK_PROJECT", "demo")

    ctx = pack.context(gate, gates=pack.gates())

    assert [step.gate for step in gate.plan_gate(ctx, "full")] == [
        "lint",
        "format_check",
    ]


def test_a_composite_stops_at_the_first_failure(tmp_path, monkeypatch, capsys):
    pack = Pack(
        tmp_path,
        {
            "lint": _echo("lint"),
            "format_check": [sys.executable, "-c", "import sys; sys.exit(9)"],
            "unit": _echo("unit"),
            "crap": _echo("crap"),
            "dry": _echo("dry"),
        },
    )
    module = _gate_module()

    assert pack.run(module, ["fast"]) == 9

    captured = capsys.readouterr()
    assert "step lint" in captured.out
    assert "step unit" not in captured.out
    assert "step crap" not in captured.out


def test_full_writes_the_unit_alias_from_one_pytest_pass(tmp_path, monkeypatch, capsys):
    """`unit` must be satisfied by coverage's pytest run, not a second one."""
    pack = Pack(
        tmp_path,
        {
            "lint": _echo("lint"),
            "format_check": _echo("format_check"),
            "coverage": _fake_pytest(tmp_path, "coverage"),
            "lcov": _echo("lcov"),
            "crap": _echo("crap"),
            "dry": _echo("dry"),
            "acceptance": _echo("acceptance"),
        },
    )
    module = _gate_module()

    assert pack.run(module, ["full", "--receipt"]) == 0

    captured = capsys.readouterr()
    assert captured.out.count("step coverage") == 1
    coverage = _receipt(pack, "coverage")
    unit = _receipt(pack, "unit")
    assert coverage["exit_code"] == 0
    assert unit["exit_code"] == 0
    assert unit["command"] == coverage["command"]
    assert unit["alias_of"] == "coverage"
    assert unit["tree_hash"] == coverage["tree_hash"]
    assert unit["narrowed"] is False
    assert _receipt(pack, "full")["exit_code"] == 0


def test_a_narrower_coverage_pass_never_earns_the_unit_alias(
    tmp_path, monkeypatch, capsys
):
    """Coverage that tests something else must not satisfy the `unit` gate."""
    pack = Pack(
        tmp_path,
        {
            "lint": _echo("lint"),
            "format_check": _echo("format_check"),
            "coverage": [sys.executable, "-c", "print('cov')", "tests/acceptance"],
            "lcov": _echo("lcov"),
            "crap": _echo("crap"),
            "dry": _echo("dry"),
            "acceptance": _echo("acceptance"),
        },
    )
    module = _gate_module()

    assert pack.run(module, ["full", "--receipt"]) == 0

    capsys.readouterr()
    assert (pack.receipts / "coverage.json").is_file()
    assert not (pack.receipts / "unit.json").exists()


def test_a_failed_coverage_pass_writes_no_unit_alias(tmp_path, monkeypatch, capsys):
    pack = Pack(
        tmp_path,
        {
            "lint": _echo("lint"),
            "format_check": _echo("format_check"),
            "coverage": [
                sys.executable,
                "-c",
                "import sys; print('E   assert 1 == 2'); sys.exit(1)",
                "tests/unit",
            ],
            "lcov": _echo("lcov"),
            "crap": _echo("crap"),
            "dry": _echo("dry"),
            "acceptance": _echo("acceptance"),
        },
    )
    module = _gate_module()

    assert pack.run(module, ["full", "--receipt"]) == 1

    capsys.readouterr()
    assert _receipt(pack, "coverage")["exit_code"] == 1
    assert not (pack.receipts / "unit.json").exists(), (
        "a failed coverage run must not satisfy `unit`"
    )


def test_coverage_covers_unit_classifies_the_suite_it_tests(gate):
    root = "tests/unit"

    assert gate.coverage_covers_unit(["pytest", "tests/unit"], root) is True
    assert gate.coverage_covers_unit(["pytest", "./tests/unit/"], root) is True
    assert gate.coverage_covers_unit(["pytest", "pkg/tests/unit"], root) is True
    assert gate.coverage_covers_unit(["pytest", "tests/acceptance"], root) is False
    assert gate.coverage_covers_unit(["pytest", "tests/unit_x"], root) is False


def test_default_crap_and_dry_use_the_metrics_modules(gate, tmp_path):
    """The legacy crapper/dryer shims must be gone from the defaults."""
    entry = {
        "project_root": "proj",
        "source_roots": ["app"],
        "unit_paths": "tests/unit",
        "lint_paths": ".",
        "artifacts_root": "tmp",
    }

    gates = gate.resolve(tmp_path / "proj", entry, config={})

    assert gates["crap"][0][1:3] == ["-m", "metrics.crap"]
    assert gates["dry"][0][1:3] == ["-m", "metrics.dry"]
    assert "crapper" not in gates["crap"][0]
    assert "dryer" not in gates["dry"][0]


def test_composite_names_are_listed_and_resolvable(gate, tmp_path):
    entry = {"project_root": "proj", "source_roots": ["app"]}

    names = gate.gate_names(gate.resolve(tmp_path / "proj", entry))

    assert "fast" in names
    assert "full" in names
    assert names == sorted(names)


# ---------------------------------------------------------------------------
# 5. smart test selection
# ---------------------------------------------------------------------------


UNIT_FILES = [
    "tests/unit/mqtt/test_client.py",
    "tests/unit/mqtt/test_reconnect.py",
    "tests/unit/audio/test_output.py",
    "tests/unit/test_helpers.py",
]


@pytest.mark.parametrize(
    ("changed", "expected"),
    [
        # a changed test file selects itself
        (
            ["tests/unit/mqtt/test_client.py"],
            ["tests/unit/mqtt/test_client.py"],
        ),
        # app/<subpkg>/foo.py -> every test under that subpackage
        (["app/mqtt/client.py"], ["tests/unit/mqtt"]),
        # the same subpackage reached from a different source root
        (["lib/mqtt/client.py"], ["tests/unit/mqtt"]),
        # nested chain still resolves to the package subtree
        (["app/audio/output/speaker.py"], ["tests/unit/audio"]),
        # no package match: fall back to a test_*<stem>*.py scan
        (["app/helpers.py"], ["tests/unit/test_helpers.py"]),
        # a change nothing plausibly covers -> caller runs the full unit gate
        (["docs/readme.md"], []),
        (["app/unrelated/thing.py"], []),
        # several sources union their targets
        (
            ["app/mqtt/client.py", "app/audio/output/speaker.py"],
            ["tests/unit/audio", "tests/unit/mqtt"],
        ),
    ],
)
def test_select_unit_targets_mapping(gate, changed, expected):
    assert (
        gate.select_unit_targets(
            changed, unit_root="tests/unit", known_test_files=UNIT_FILES
        )
        == expected
    )


def test_a_changed_conftest_falls_back_to_the_full_unit_gate(gate):
    assert (
        gate.select_unit_targets(
            ["tests/unit/conftest.py"],
            unit_root="tests/unit",
            known_test_files=UNIT_FILES,
        )
        == []
    )


def test_selection_ignores_files_outside_the_unit_root(gate):
    assert (
        gate.select_unit_targets(
            ["tests/acceptance/test_flow.py"],
            unit_root="tests/unit",
            known_test_files=UNIT_FILES,
        )
        == []
    )


def test_no_known_tests_means_no_narrowing(gate):
    assert (
        gate.select_unit_targets(
            ["app/mqtt/client.py"], unit_root="tests/unit", known_test_files=[]
        )
        == []
    )


def test_narrow_unit_command_replaces_the_root_argument(gate):
    command = [sys.executable, "-m", "pytest", "-q", "tests/unit"]

    narrowed = gate.narrow_unit_command(
        command, "tests/unit", ["tests/unit/mqtt", "tests/unit/audio"]
    )

    assert narrowed == [
        sys.executable,
        "-m",
        "pytest",
        "-q",
        "tests/unit/mqtt",
        "tests/unit/audio",
    ]


def test_a_gates_cwd_project_narrows_and_aliases_the_right_unit_root(
    tmp_path, monkeypatch, capsys
):
    """`unit_paths` is project-root relative; the command is gates_cwd relative."""
    pack = Pack(
        tmp_path,
        {
            "lint": _echo("lint"),
            "format_check": _echo("format_check"),
            "coverage": [
                sys.executable,
                "-c",
                "print('step coverage')",
                "tests/unit",
            ],
            "lcov": _echo("lcov"),
            "crap": _echo("crap"),
            "dry": _echo("dry"),
            "acceptance": _echo("acceptance"),
        },
        unit_paths="pkg/tests/unit",
        gates_cwd="pkg",
    )
    workdir = pack.project / "pkg"
    (workdir / "app" / "mqtt").mkdir(parents=True)
    (workdir / "app" / "mqtt" / "client.py").write_text("x = 1\n", encoding="utf-8")
    (workdir / "tests" / "unit" / "mqtt").mkdir(parents=True)
    (workdir / "tests" / "unit" / "mqtt" / "test_client.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )
    _init_repo(pack.project)
    _commit_all(pack.project)
    (workdir / "app" / "mqtt" / "client.py").write_text("x = 2\n", encoding="utf-8")
    module = _gate_module()

    # `fast` narrows `tests/unit` (not `pkg/tests/unit`) to the changed package.
    assert pack.run(module, ["fast", "--receipt"]) == 0
    capsys.readouterr()
    narrowed_unit = _receipt(pack, "unit")
    assert narrowed_unit["narrowed"] is True
    assert narrowed_unit["command"][-1] == "tests/unit/mqtt"

    # `full` runs coverage over the whole unit root and aliases `unit` from it.
    assert pack.run(module, ["full", "--receipt"]) == 0
    capsys.readouterr()
    unit = _receipt(pack, "unit")
    assert unit["alias_of"] == "coverage"
    assert unit["command"][-1] == "tests/unit"
    assert (pack.receipts / "coverage.json").is_file()


def test_fast_narrows_unit_to_the_changed_package(tmp_path, monkeypatch, capsys):
    """`fast` in a real repo runs only the tests that touch the change."""
    pack = Pack(
        tmp_path,
        {
            "lint": _echo("lint"),
            "format_check": _echo("format_check"),
            "unit": _fake_pytest(tmp_path, "unit"),
            "crap": _echo("crap"),
            "dry": _echo("dry"),
        },
    )
    (pack.project / "app" / "mqtt").mkdir(parents=True)
    (pack.project / "app" / "mqtt" / "client.py").write_text(
        "x = 1\n", encoding="utf-8"
    )
    (pack.project / "tests" / "unit" / "mqtt").mkdir(parents=True)
    (pack.project / "tests" / "unit" / "mqtt" / "test_client.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )
    (pack.project / "tests" / "unit" / "audio").mkdir(parents=True)
    (pack.project / "tests" / "unit" / "audio" / "test_output.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )
    _init_repo(pack.project)
    _commit_all(pack.project)
    (pack.project / "app" / "mqtt" / "client.py").write_text(
        "x = 2\n", encoding="utf-8"
    )
    module = _gate_module()

    assert pack.run(module, ["fast", "--receipt"]) == 0

    unit = _receipt(pack, "unit")
    assert unit["narrowed"] is True
    assert unit["command"][-1] == "tests/unit/mqtt"
    assert unit["tree_hash"]


def test_fast_falls_back_to_the_full_unit_gate_when_nothing_matches(
    tmp_path, monkeypatch, capsys
):
    pack = Pack(
        tmp_path,
        {
            "lint": _echo("lint"),
            "format_check": _echo("format_check"),
            "unit": _fake_pytest(tmp_path, "unit"),
            "crap": _echo("crap"),
            "dry": _echo("dry"),
        },
    )
    (pack.project / "app").mkdir(parents=True)
    (pack.project / "app" / "lonely.py").write_text("x = 1\n", encoding="utf-8")
    (pack.project / "tests" / "unit").mkdir(parents=True)
    (pack.project / "tests" / "unit" / "test_other.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )
    _init_repo(pack.project)
    _commit_all(pack.project)
    (pack.project / "app" / "lonely.py").write_text("x = 2\n", encoding="utf-8")
    module = _gate_module()

    assert pack.run(module, ["fast", "--receipt"]) == 0

    unit = _receipt(pack, "unit")
    assert unit["narrowed"] is False
    assert unit["command"][-1] == "tests/unit"


def test_narrow_targets_come_from_real_git_changes(gate, tmp_path):
    repo = _init_repo(tmp_path / "repo")
    (repo / "app" / "mqtt").mkdir(parents=True)
    (repo / "app" / "mqtt" / "client.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "tests" / "unit" / "mqtt").mkdir(parents=True)
    (repo / "tests" / "unit" / "mqtt" / "test_client.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )
    _commit_all(repo)
    (repo / "app" / "mqtt" / "client.py").write_text("x = 2\n", encoding="utf-8")
    (repo / "app" / "mqtt" / "new.py").write_text("y = 1\n", encoding="utf-8")

    changes = gate.changed_paths(repo)

    assert changes.outside == 0
    assert "app/mqtt/client.py" in changes.paths
    assert "app/mqtt/new.py" in changes.paths


# ---------------------------------------------------------------------------
# 6. content-addressed receipts
# ---------------------------------------------------------------------------


def test_tree_hash_changes_when_a_file_changes(gate, tmp_path):
    repo = _init_repo(tmp_path / "repo")
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    _commit_all(repo)

    before = gate.compute_tree_hash(repo)
    (repo / "a.py").write_text("x = 2\n", encoding="utf-8")
    after = gate.compute_tree_hash(repo)

    assert re.fullmatch(r"[0-9a-f]{64}", before)
    assert before != after


def test_tree_hash_catches_untracked_files_and_staging(gate, tmp_path):
    repo = _init_repo(tmp_path / "repo")
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    _commit_all(repo)
    clean = gate.compute_tree_hash(repo)

    (repo / "new.py").write_text("y = 1\n", encoding="utf-8")
    untracked = gate.compute_tree_hash(repo)
    assert untracked != clean

    (repo / "new.py").write_text("y = 2\n", encoding="utf-8")
    edited = gate.compute_tree_hash(repo)
    assert edited != untracked

    assert _git(repo, "add", "new.py").returncode == 0
    staged = gate.compute_tree_hash(repo)
    assert staged not in {clean, untracked, edited}


def test_tree_hash_is_repository_rooted_not_cwd_rooted(gate, tmp_path):
    """A gate run in `<wt>/svc` and one in `<wt>` must agree, or receipts cannot match."""
    repo = _init_repo(tmp_path / "repo")
    (repo / "svc" / "pkg").mkdir(parents=True)
    (repo / "svc" / "pkg" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "other.py").write_text("y = 1\n", encoding="utf-8")
    _commit_all(repo)
    (repo / "svc" / "pkg" / "a.py").write_text("x = 2\n", encoding="utf-8")

    assert gate.compute_tree_hash(repo / "svc") == gate.compute_tree_hash(repo)


def test_tree_hash_is_stable_for_unchanged_content(gate, tmp_path):
    repo = _init_repo(tmp_path / "repo")
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    _commit_all(repo)

    assert gate.compute_tree_hash(repo) == gate.compute_tree_hash(repo)


def test_tree_hash_degrades_gracefully_outside_git(gate, tmp_path):
    plain = tmp_path / "plain"
    (plain / "pkg").mkdir(parents=True)
    (plain / "pkg" / "a.py").write_text("x = 1\n", encoding="utf-8")

    first = gate.compute_tree_hash(plain)
    (plain / "pkg" / "a.py").write_text("x = 2\n", encoding="utf-8")
    second = gate.compute_tree_hash(plain)

    assert re.fullmatch(r"[0-9a-f]{64}", first)
    assert first != second
    assert gate.compute_tree_hash(tmp_path / "does-not-exist")


def test_compute_tree_hash_has_both_spellings(gate):
    assert gate._compute_tree_hash is gate.compute_tree_hash


def test_narrowed_is_flagged_in_the_receipt(tmp_path, monkeypatch, capsys):
    pack = Pack(tmp_path, {"unit": _echo("unit")})
    module = _gate_module()

    assert pack.run(module, ["unit", "--receipt"]) == 0
    assert _receipt(pack, "unit")["narrowed"] is False

    assert pack.run(module, ["unit", "--receipt", "--", "-k", "mqtt"]) == 0
    narrowed = _receipt(pack, "unit")
    assert narrowed["narrowed"] is True
    assert "-k" in narrowed["command"]


def test_a_narrowed_receipt_is_announced_on_stderr(tmp_path, monkeypatch, capsys):
    pack = Pack(tmp_path, {"unit": _echo("unit")})
    module = _gate_module()

    assert pack.run(module, ["unit", "--receipt", "--", "-k", "mqtt"]) == 0

    err = capsys.readouterr().err
    assert "is narrowed" in err
    assert "refuse it" in err


@pytest.mark.parametrize("gate_name", ["unit", "coverage", "acceptance"])
def test_narrowed_runs_are_visible_to_a_receipt_reader(
    gate_name, tmp_path, monkeypatch
):
    pack = Pack(tmp_path, {gate_name: _echo(gate_name)})
    module = _gate_module()

    assert pack.run(module, [gate_name, "--receipt", "--", "-k", "one"]) == 0

    assert _receipt(pack, gate_name)["narrowed"] is True


def test_receipt_keeps_the_legacy_keys_and_adds_the_new_ones(tmp_path, monkeypatch):
    pack = Pack(tmp_path, {"probe": _echo("probe")})
    module = _gate_module()

    assert pack.run(module, ["probe", "--receipt"]) == 0

    payload = _receipt(pack, "probe")
    assert {
        "gate",
        "project",
        "command",
        "exit_code",
        "duration_seconds",
        "timestamp",
    } <= set(payload)
    assert set(payload) >= {"tree_hash", "narrowed", "timed_out", "workdir"}
    assert payload["gate"] == "probe"
    assert payload["project"] == "demo"
    assert payload["exit_code"] == 0
    assert payload["timed_out"] is False
    assert payload["workdir"] == str(pack.project)
    assert re.fullmatch(r"[0-9a-f]{64}", payload["tree_hash"])


def test_receipt_tree_hash_follows_a_later_edit(tmp_path, monkeypatch):
    pack = Pack(tmp_path, {"probe": _echo("probe")})
    module = _gate_module()

    assert pack.run(module, ["probe", "--receipt"]) == 0
    first = _receipt(pack, "probe")["tree_hash"]

    (pack.project / "app").mkdir(exist_ok=True)
    (pack.project / "app" / "later.py").write_text("x = 3\n", encoding="utf-8")
    assert pack.run(module, ["probe", "--receipt"]) == 0

    assert _receipt(pack, "probe")["tree_hash"] != first


# ---------------------------------------------------------------------------
# 7. subprocess timeouts
# ---------------------------------------------------------------------------


def _sleep_gate(seconds: float = 30) -> list[str]:
    return [sys.executable, "-c", f"import time; time.sleep({seconds})"]


def test_a_timeout_returns_124_and_marks_the_receipt(tmp_path, monkeypatch, capsys):
    pack = Pack(tmp_path, {"slow": _sleep_gate()})
    pack.config["gate_timeouts"] = {"fast": 1, "heavy": 1}
    pack.write()
    module = _gate_module()

    started = time.monotonic()
    code = pack.run(module, ["slow", "--receipt"])
    elapsed = time.monotonic() - started

    captured = capsys.readouterr()
    assert code == 124
    assert elapsed < 25, f"the timeout did not fire promptly ({elapsed:.1f}s)"
    payload = _receipt(pack, "slow")
    assert payload["timed_out"] is True
    assert payload["exit_code"] == 124
    assert "timed out" in captured.err


def test_timeout_limits_come_from_the_config_and_its_defaults(gate):
    assert gate.gate_timeouts({}) == {"fast": 120, "heavy": 600}
    assert gate.gate_timeouts({"gate_timeouts": {"fast": 5}}) == {
        "fast": 5,
        "heavy": 600,
    }
    # Nonsense values fall back instead of wedging every gate.
    assert gate.gate_timeouts({"gate_timeouts": {"fast": 0, "heavy": "soon"}}) == {
        "fast": 120,
        "heavy": 600,
    }


def test_a_fast_gate_is_bounded_by_the_fast_timeout(tmp_path, monkeypatch, capsys):
    pack = Pack(tmp_path, {"unit": _sleep_gate()})
    pack.config["gate_timeouts"] = {"fast": 1, "heavy": 600}
    pack.write()
    module = _gate_module()

    started = time.monotonic()
    assert pack.run(module, ["unit"]) == 124

    assert time.monotonic() - started < 25
    capsys.readouterr()


# ---------------------------------------------------------------------------
# 8. the crisp three-line failure header
# ---------------------------------------------------------------------------


HEADER_RE = re.compile(
    r"^ERROR \[gate=(?P<gate>[^\]]+)\] exit=(?P<code>-?\d+) "
    r"duration=(?P<duration>\d+(?:\.\d+)?)s workdir=(?P<workdir>.+)$"
)


def test_the_failure_header_is_three_actionable_lines(tmp_path, monkeypatch, capsys):
    pack = Pack(
        tmp_path,
        {
            "boom": [
                sys.executable,
                "-c",
                "import sys; print('AssertionError: boom', file=sys.stderr); sys.exit(3)",
            ]
        },
    )
    module = _gate_module()

    assert pack.run(module, ["boom"]) == 3

    err = capsys.readouterr().err
    lines = [line for line in err.splitlines() if line.strip()]
    header = [line for line in lines if line.startswith("ERROR [gate=boom]")]
    assert header, err
    match = HEADER_RE.match(header[0])
    assert match is not None, header[0]
    assert match.group("gate") == "boom"
    assert match.group("code") == "3"
    assert match.group("workdir") == str(pack.project)

    causes = [line for line in lines if line.startswith("CAUSE: ")]
    nexts = [line for line in lines if line.startswith("NEXT: ")]
    assert len(causes) == 1, err
    assert "boom" in causes[0].lower() or "assert" in causes[0].lower()
    assert len(nexts) == 1, err
    assert len(causes[0]) > len("CAUSE: ")
    assert len(nexts[0]) > len("NEXT: ")


def test_the_header_for_a_timeout_says_timed_out(tmp_path, monkeypatch, capsys):
    pack = Pack(tmp_path, {"slow": _sleep_gate()})
    pack.config["gate_timeouts"] = {"fast": 1, "heavy": 1}
    pack.write()
    module = _gate_module()

    assert pack.run(module, ["slow"]) == 124

    err = capsys.readouterr().err
    assert re.search(r"ERROR \[gate=slow\] exit=124 ", err)
    assert "CAUSE: timed out" in err


def test_a_composite_failure_names_the_failing_step(tmp_path, monkeypatch, capsys):
    pack = Pack(
        tmp_path,
        {
            "lint": _echo("lint"),
            "format_check": [
                sys.executable,
                "-c",
                "import sys; print('ruff: format drift', file=sys.stderr); sys.exit(1)",
            ],
            "unit": _echo("unit"),
            "crap": _echo("crap"),
            "dry": _echo("dry"),
        },
    )
    module = _gate_module()

    assert pack.run(module, ["fast"]) == 1

    err = capsys.readouterr().err
    assert re.search(r"ERROR \[gate=fast\] exit=1 ", err)
    assert "CAUSE: " in err
    assert "format_check" in err


def test_the_header_stays_out_of_the_way_on_success(tmp_path, monkeypatch, capsys):
    pack = Pack(tmp_path, {"probe": _echo("probe")})
    module = _gate_module()

    assert pack.run(module, ["probe"]) == 0

    assert "ERROR [gate=" not in capsys.readouterr().err


# ---------------------------------------------------------------------------
# 9. preserved CLI behaviour
# ---------------------------------------------------------------------------


def test_help_and_list_exit_zero_from_the_real_cli():
    for argv in (["--help"], ["--list"]):
        result = subprocess.run(
            [sys.executable, str(GATE), *argv],
            capture_output=True,
            text=True,
            check=False,
            cwd=PACK,
        )
        assert result.returncode == 0, result.stderr


def test_multiple_gates_and_capability_refusal_still_work(
    tmp_path, monkeypatch, capsys
):
    pack = Pack(
        tmp_path,
        {
            "ok1": _echo("ok1"),
            "ok2": _echo("ok2"),
            "dry": _echo("dry"),
        },
        capabilities={"duplication": False},
    )
    module = _gate_module()

    assert pack.run(module, ["ok1", "ok2"]) == 0
    out = capsys.readouterr().out
    assert "step ok1" in out and "step ok2" in out

    assert pack.run(module, ["dry"]) == 1
    assert "disabled" in capsys.readouterr().err


def test_a_composite_skips_a_capability_disabled_step_loudly(
    tmp_path, monkeypatch, capsys
):
    """A project without duplication support still gets a usable `fast`."""
    pack = Pack(
        tmp_path,
        {
            "lint": _echo("lint"),
            "format_check": _echo("format_check"),
            "unit": _echo("unit"),
            "crap": _echo("crap"),
            "dry": _echo("dry"),
        },
        capabilities={"duplication": False},
    )
    module = _gate_module()

    assert pack.run(module, ["fast", "--receipt"]) == 0

    captured = capsys.readouterr()
    assert "skipping 'dry'" in captured.err
    assert "step dry" not in captured.out
    assert not (pack.receipts / "dry.json").exists()
    assert (pack.receipts / "fast.json").is_file()


def test_an_explicitly_requested_disabled_gate_still_refuses(
    tmp_path, monkeypatch, capsys
):
    pack = Pack(
        tmp_path,
        {"dry": _echo("dry")},
        capabilities={"duplication": False},
    )
    module = _gate_module()

    assert pack.run(module, ["dry"]) == 1

    assert "disabled" in capsys.readouterr().err


def test_a_receipt_file_lands_exactly_where_asked(tmp_path, monkeypatch, capsys):
    pack = Pack(tmp_path, {"probe": _echo("probe")})
    target = tmp_path / "custom" / "probe.json"
    module = _gate_module()

    assert pack.run(module, ["probe", "--receipt-file", str(target)]) == 0

    capsys.readouterr()
    assert json.loads(target.read_text(encoding="utf-8"))["gate"] == "probe"


def test_a_composite_receipt_records_its_steps(tmp_path, monkeypatch, capsys):
    pack = Pack(
        tmp_path,
        {
            "lint": _echo("lint"),
            "format_check": _echo("format_check"),
            "unit": _echo("unit"),
            "crap": _echo("crap"),
            "dry": _echo("dry"),
        },
    )
    module = _gate_module()

    assert pack.run(module, ["fast", "--receipt"]) == 0

    capsys.readouterr()
    payload = _receipt(pack, "fast")
    assert payload["exit_code"] == 0
    assert [step["gate"] for step in payload["steps"]] == [
        "lint",
        "format_check",
        "unit",
        "crap",
        "dry",
    ]
    assert all(step["exit_code"] == 0 for step in payload["steps"])


def test_a_second_run_rewrites_the_receipt_with_a_fresh_timestamp(
    tmp_path, monkeypatch, capsys
):
    pack = Pack(tmp_path, {"ok": _echo("ok")})
    module = _gate_module()

    assert pack.run(module, ["ok", "--receipt"]) == 0
    first = _receipt(pack, "ok")["timestamp"]

    time.sleep(0.01)
    assert pack.run(module, ["ok", "--receipt"]) == 0
    second = _receipt(pack, "ok")["timestamp"]

    capsys.readouterr()
    assert first != second
