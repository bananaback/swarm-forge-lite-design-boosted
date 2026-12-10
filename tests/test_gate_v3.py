"""T02 — tiered gates, admission slots, xdist, timeouts, hashed receipts.

Every behaviour the upgrade plan promised for `tools/gate.py` is pinned here
against real subprocesses, real git repositories and real `fcntl` slot
contention. Nothing is mocked that can be exercised for real: the `xdist`
probe runs a temporary fake interpreter that really does (or does not) provide
a fake `xdist` module, so neither branch depends on the host toolchain; the
slot timeout is genuine too (the pool is exhausted by a nested acquisition).
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
import time
from collections.abc import Sequence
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
    for key in (
        "SWARM_WB",
        "SWARM_ARTIFACTS_DIR",
        "SWARM_WORKERS",
        "PACK_PROJECT",
        "COVERAGE_FILE",
    ):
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
        ("timing", "heavy"),
        ("unit_timing", "heavy"),
        ("acceptance_timing", "heavy"),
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


def _fake_python(tmp_path: Path, *, has_xdist: bool, log: Path | None = None) -> Path:
    """An executable stand-in for a Python interpreter, with or without `xdist`.

    It really runs an interpreter, but with ``-S`` (no site-packages) and a
    synthetic ``PYTHONPATH`` that either holds a fake ``xdist`` module or does
    not. ``import xdist`` is therefore decided by this throwaway tree, never by
    the host venv — neither branch can pass by accident on the dev machine.
    """
    site = tmp_path / ("site-xdist" if has_xdist else "site-plain")
    site.mkdir(parents=True, exist_ok=True)
    if has_xdist:
        (site / "xdist.py").write_text("__version__ = '0.0-fake'\n", encoding="utf-8")
    # Named `python3` on purpose: the gate recognises an interpreter by name, so
    # the fake must look like one for the injection path to probe it at all.
    script = tmp_path / ("bin-xdist" if has_xdist else "bin-plain") / "python3"
    script.parent.mkdir(parents=True, exist_ok=True)
    log_line = f"echo probe >> {shlex.quote(str(log))}\n" if log is not None else ""
    script.write_text(
        "#!/bin/sh\n"
        f"{log_line}"
        f"PYTHONPATH={shlex.quote(str(site))} "
        f'exec {shlex.quote(sys.executable)} -S "$@"\n',
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def _pack_with_toolchain_python(
    tmp_path: Path,
    gates: dict[str, list[str]],
    python: Path,
    *,
    workers: int = 4,
    **entry_extra,
) -> Pack:
    """A throwaway pack whose configured toolchain python is *python*."""
    pack = Pack(tmp_path, gates, toolchain="local", **entry_extra)
    pack.config["toolchains"] = {"local": {"python": str(python)}}
    pack.config["concurrency"] = {"pytest_workers_per_agent": workers}
    pack.write()
    return pack


def _cache_dir_arg(command: Sequence[str]) -> str:
    """The `cache_dir=` a command spells, or ``''`` when it spells none."""
    for index, part in enumerate(command):
        if part == "-o" and index + 1 < len(command):
            value = str(command[index + 1])
            if value.startswith("cache_dir="):
                return value.split("=", 1)[1]
        if str(part).startswith("--override-ini=cache_dir="):
            return str(part).split("=", 1)[1]
    return ""



def test_the_xdist_probe_asks_the_interpreter_it_is_given(tmp_path, gate):
    with_plugin = _fake_python(tmp_path, has_xdist=True)
    without_plugin = _fake_python(tmp_path, has_xdist=False)

    assert gate._xdist_available(str(with_plugin)) is True
    assert gate._xdist_available(str(without_plugin)) is False


def test_the_xdist_probe_is_cached_per_interpreter_and_resettable(tmp_path, gate):
    log = tmp_path / "probe.log"
    fake = _fake_python(tmp_path, has_xdist=True, log=log)

    assert gate._xdist_available(str(fake)) is True
    assert gate._xdist_available(str(fake)) is True
    probes = log.read_text(encoding="utf-8").count("probe")
    assert probes == 1, "the probe must be cached after the first call"

    gate._reset_xdist_probe()
    assert gate._xdist_available(str(fake)) is True
    assert log.read_text(encoding="utf-8").count("probe") == 2


def test_a_missing_interpreter_degrades_to_serial(tmp_path, gate):
    missing = tmp_path / "gone" / "python3"
    command = [str(missing), "-m", "pytest", "-q", "tests/unit"]

    assert gate._xdist_available(str(missing)) is False
    assert gate.inject_pytest_workers(command, workers=4) == command


def test_pytest_workers_are_injected_for_the_commands_own_interpreter(tmp_path, gate):
    fake = _fake_python(tmp_path, has_xdist=True)
    command = [str(fake), "-m", "pytest", "-q", "tests/unit"]

    assert gate.inject_pytest_workers(command, workers=3) == [
        str(fake),
        "-m",
        "pytest",
        "-n",
        "3",
        "-q",
        "tests/unit",
    ]


def test_an_interpreter_without_xdist_stays_serial(tmp_path, gate):
    fake = _fake_python(tmp_path, has_xdist=False)
    command = [str(fake), "-m", "pytest", "-q", "tests/unit"]

    assert gate.inject_pytest_workers(command, workers=4) == command


def test_a_wrapper_command_gets_no_workers(tmp_path, gate):
    """`uv run pytest` names no interpreter, so there is nothing honest to probe.

    The wrapper may run a venv without the plugin; injecting `-n` there would
    turn a passing gate into `unrecognized arguments`. Serial is the only safe
    default — the project must name the interpreter if it wants workers.
    """
    _fake_python(tmp_path, has_xdist=True)  # toolchain has the plugin...
    for command in (
        ["uv", "run", "pytest", "-q", "tests/unit"],
        [".venv/bin/pytest", "-q", "tests/unit"],
    ):
        # ...but a wrapper command must not borrow that answer.
        assert gate.inject_pytest_workers(command, workers=4) == command

    assert gate._XDIST_CACHE == {}, "a wrapper command must not even probe"


def test_an_explicit_interpreter_still_gets_workers(tmp_path, gate):
    fake = _fake_python(tmp_path, has_xdist=True)
    command = [str(fake), "-m", "pytest", "-q", "tests/unit"]

    assert gate.inject_pytest_workers(command, workers=2) == [
        str(fake),
        "-m",
        "pytest",
        "-n",
        "2",
        "-q",
        "tests/unit",
    ]


def test_pytest_workers_injected_when_xdist_is_importable(gate):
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
    for preset in (
        ["-n", "2"],
        ["-n2"],
        ["--numprocesses", "2"],
        ["--numprocesses=2"],
    ):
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


def _marked(python: Path, marker: str, path: str) -> list[str]:
    return [str(python), "-m", "pytest", "-q", "-m", marker, path]


@pytest.mark.parametrize("name", ["unit", "coverage", "property", "unit_timing"])
def test_every_pytest_gate_gets_the_worker_budget(tmp_path, gate, name):
    """The four pytest gates must each end up with exactly one `-n 4`."""
    fake = _fake_python(tmp_path, has_xdist=True)
    commands = {
        "unit": _marked(fake, "not real_timer and not soak", "tests/unit"),
        "coverage": [
            str(fake),
            "-m",
            "coverage",
            "run",
            "--branch",
            "--data-file",
            str(tmp_path / "art" / ".coverage"),
            "-m",
            "pytest",
            "-q",
            "-m",
            "not real_timer and not soak",
            "tests/unit",
        ],
        "property": [str(fake), "-m", "pytest", "-q", "tests/property"],
        "unit_timing": _marked(fake, "real_timer or soak", "tests/unit"),
    }
    pack = _pack_with_toolchain_python(tmp_path, {name: commands[name]}, fake)

    command = gate.plan_gate(pack.context(gate), name)[0].command

    assert command.count("-n") == 1
    assert command[command.index("-n") + 1] == "4"


def test_marker_filters_stay_before_the_test_path(tmp_path, gate):
    fake = _fake_python(tmp_path, has_xdist=True)
    pack = _pack_with_toolchain_python(
        tmp_path,
        {"unit": _marked(fake, "not real_timer and not soak", "tests/unit")},
        fake,
    )

    command = gate.plan_gate(pack.context(gate), "unit")[0].command

    assert command.index("not real_timer and not soak") < command.index("tests/unit")


def test_a_missing_toolchain_python_degrades_instead_of_crashing(tmp_path, gate):
    missing = tmp_path / "gone" / "python3"
    pack = _pack_with_toolchain_python(tmp_path, {}, missing)

    command = gate.plan_gate(pack.context(gate), "unit")[0].command

    assert "-n" not in command, "no plugin means serial, never a failing gate"


def test_a_user_supplied_n_is_never_duplicated_in_a_planned_gate(tmp_path, gate):
    fake = _fake_python(tmp_path, has_xdist=True)
    pack = _pack_with_toolchain_python(
        tmp_path,
        {"unit": [str(fake), "-m", "pytest", "-n2", "-q", "tests/unit"]},
        fake,
    )

    command = gate.plan_gate(pack.context(gate), "unit")[0].command

    assert command.count("-n2") == 1
    assert "-n" not in command


def test_the_worker_budget_is_exported_to_gate_subprocesses(tmp_path, gate):
    fake = _fake_python(tmp_path, has_xdist=True)
    pack = _pack_with_toolchain_python(tmp_path, {}, fake, workers=4)

    ctx = pack.context(gate)

    assert ctx.env["SWARM_WORKERS"] == "4"


def test_a_workbench_worker_budget_is_never_overwritten(tmp_path, gate, monkeypatch):
    monkeypatch.setenv("SWARM_WORKERS", "5")
    fake = _fake_python(tmp_path, has_xdist=True)
    pack = _pack_with_toolchain_python(
        tmp_path,
        {"unit": [str(fake), "-m", "pytest", "-q", "tests/unit"]},
        fake,
        workers=4,
    )

    ctx = pack.context(gate)
    command = gate.plan_gate(ctx, "unit")[0].command

    assert ctx.env["SWARM_WORKERS"] == "5"
    assert command[command.index("-n") + 1] == "5"


def test_an_unusable_worker_budget_is_replaced_by_the_effective_one(
    tmp_path, gate, monkeypatch
):
    monkeypatch.setenv("SWARM_WORKERS", "lots")
    fake = _fake_python(tmp_path, has_xdist=True)
    pack = _pack_with_toolchain_python(
        tmp_path,
        {"unit": [str(fake), "-m", "pytest", "-q", "tests/unit"]},
        fake,
        workers=4,
    )

    ctx = pack.context(gate)
    command = gate.plan_gate(ctx, "unit")[0].command

    assert ctx.env["SWARM_WORKERS"] == "4"
    assert command[command.index("-n") + 1] == "4"


def test_the_acceptance_gate_delegates_workers_through_the_environment(tmp_path, gate):
    """Acceptance is not pytest: the runner forwards `-n` from SWARM_WORKERS."""
    fake = _fake_python(tmp_path, has_xdist=True)
    pack = _pack_with_toolchain_python(
        tmp_path,
        {
            "acceptance": [
                str(fake),
                "deepstream/tests/acceptance/run_acceptance.py",
                "-m",
                "not real_timer and not soak",
            ]
        },
        fake,
        workers=4,
    )

    ctx = pack.context(gate)
    command = gate.plan_gate(ctx, "acceptance")[0].command

    assert "-n" not in command
    assert ctx.env["SWARM_WORKERS"] == "4"
    assert command[-2:] == ["-m", "not real_timer and not soak"]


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


def test_parallel_coverage_is_combined_before_lcov(tmp_path, gate):
    """A parallel coverage pass must be combined before `coverage lcov` reads it."""
    fake = _fake_python(tmp_path, has_xdist=True)
    pack = _pack_with_toolchain_python(tmp_path, {}, fake, workers=2)

    steps = gate.plan_gate(pack.context(gate), "full")
    coverage_steps = [step for step in steps if step.gate == "coverage"]

    assert [step.auxiliary for step in coverage_steps] == [False, True]
    run_command = coverage_steps[0].command
    assert run_command.count("-n") == 1
    assert run_command[run_command.index("-n") + 1] == "2"
    assert "--parallel-mode" in run_command
    # --parallel-mode is a `coverage run` option, so it precedes `-m pytest`.
    assert run_command.index("--parallel-mode") < run_command.index("pytest")
    assert coverage_steps[1].command[-3:] == [
        "combine",
        "--data-file",
        str(pack.root / "tmp" / "artifacts" / ".coverage"),
    ]
    # The combine owns the very next step, and lcov comes after both.
    order = [step.gate for step in steps]
    coverage_at = order.index("coverage")
    assert order[coverage_at + 1] == "coverage"
    assert order.index("lcov") > coverage_at + 1


def test_serial_coverage_gets_no_parallel_mode_or_combine(tmp_path, gate):
    fake = _fake_python(tmp_path, has_xdist=True)
    pack = _pack_with_toolchain_python(tmp_path, {}, fake, workers=1)

    steps = gate.plan_gate(pack.context(gate), "coverage")

    assert len(steps) == 1
    assert "--parallel-mode" not in steps[0].command


def _cov_plugin_command(python: Path, *, unit_root: str = "tests/unit") -> list[str]:
    """A `--cov` plugin coverage command: the runner measures its own workers."""
    return [
        str(python),
        "-m",
        "pytest",
        "-q",
        "-m",
        "not real_timer and not soak",
        "--cov=app",
        "--cov-branch",
        "--cov-report=",
        unit_root,
    ]


def test_a_cov_plugin_command_is_recognised_and_never_made_parallel(gate):
    for flag in ("--cov=app", "--cov"):
        command = [sys.executable, "-m", "pytest", "-n", "4", flag, "tests/unit"]
        assert gate.is_pytest_cov(command) is True
        assert gate.is_parallel_coverage(command) is False


def test_a_cov_plugin_coverage_gets_workers_but_no_parallel_mode(tmp_path, gate):
    """The plugin starts coverage in every worker; the gate must not fork it."""
    fake = _fake_python(tmp_path, has_xdist=True)
    pack = _pack_with_toolchain_python(
        tmp_path, {"coverage": _cov_plugin_command(fake)}, fake
    )

    steps = gate.plan_gate(pack.context(gate), "coverage")

    assert len(steps) == 1, "a --cov command needs no `coverage combine` step"
    command = steps[0].command
    assert command.count("-n") == 1
    assert command[command.index("-n") + 1] == "4"
    assert "--parallel-mode" not in command
    assert "combine" not in command


_ALIGNED_MARKER = "not real_timer and not soak"


def _native_coverage_command(
    python: Path, *, marker: str | None, unit_root: str = "tests/unit"
) -> list[str]:
    command = [
        str(python),
        "-m",
        "coverage",
        "run",
        "--branch",
        "--data-file",
        "art/.coverage",
        "-m",
        "pytest",
        "-q",
    ]
    if marker is not None:
        command += ["-m", marker]
    return [*command, unit_root]


def _cov_plugin_coverage_command(
    python: Path, *, marker: str | None, unit_root: str = "tests/unit"
) -> list[str]:
    command = [str(python), "-m", "pytest", "-q"]
    if marker is not None:
        command += ["-m", marker]
    return [*command, "--cov=app", "--cov-branch", "--cov-report=", unit_root]


def test_a_cov_plugin_coverage_still_earns_the_unit_alias(tmp_path, gate):
    fake = _fake_python(tmp_path, has_xdist=True)
    pack = _pack_with_toolchain_python(
        tmp_path,
        {
            "unit": _marked(fake, _ALIGNED_MARKER, "tests/unit"),
            "coverage": _cov_plugin_command(fake),
        },
        fake,
    )

    steps = gate.plan_gate(pack.context(gate), "full")
    coverage_steps = [step for step in steps if step.gate == "coverage"]

    assert len(coverage_steps) == 1
    assert coverage_steps[0].receipt_names == (("coverage", ""), ("unit", "coverage"))


@pytest.mark.parametrize("shape", ["native", "cov-plugin"])
def test_a_stricter_coverage_filter_never_earns_the_unit_alias(tmp_path, gate, shape):
    """A narrower coverage pass must not certify a broader unit run."""
    fake = _fake_python(tmp_path, has_xdist=True)
    build = (
        _native_coverage_command if shape == "native" else _cov_plugin_coverage_command
    )
    pack = _pack_with_toolchain_python(
        tmp_path,
        {
            "unit": _marked(fake, _ALIGNED_MARKER, "tests/unit"),
            "coverage": build(fake, marker="not soak"),
        },
        fake,
    )

    steps = gate.plan_gate(pack.context(gate), "full")
    coverage_steps = [step for step in steps if step.gate == "coverage"]

    assert coverage_steps[0].receipt_names == (("coverage", ""),)


@pytest.mark.parametrize("shape", ["native", "cov-plugin"])
def test_a_coverage_pass_without_a_filter_still_earns_the_unit_alias(
    tmp_path, gate, shape
):
    """An unfiltered coverage pass ran every test the unit gate would."""
    fake = _fake_python(tmp_path, has_xdist=True)
    build = (
        _native_coverage_command if shape == "native" else _cov_plugin_coverage_command
    )
    pack = _pack_with_toolchain_python(
        tmp_path,
        {
            "unit": _marked(fake, _ALIGNED_MARKER, "tests/unit"),
            "coverage": build(fake, marker=None),
        },
        fake,
    )

    steps = gate.plan_gate(pack.context(gate), "full")
    coverage_steps = [step for step in steps if step.gate == "coverage"]

    assert coverage_steps[0].receipt_names == (("coverage", ""), ("unit", "coverage"))


def test_gate_env_expands_the_artifacts_token(tmp_path, gate):
    """`COVERAGE_FILE` must point where the LCOV gate reads the data file."""
    pack = Pack(tmp_path, {}, gate_env={"COVERAGE_FILE": "<ARTIFACTS>/.coverage"})

    ctx = pack.context(gate)

    assert ctx.env["COVERAGE_FILE"] == str(
        pack.root / "tmp" / "artifacts" / ".coverage"
    )
    assert ctx.env["SWARM_WORKERS"] == "1"


def test_a_cov_plugin_coverage_pins_the_data_file_for_lcov(tmp_path, gate):
    """Without this the plugin's data file would land in the gate workdir."""
    fake = _fake_python(tmp_path, has_xdist=True)
    pack = _pack_with_toolchain_python(
        tmp_path, {"coverage": _cov_plugin_command(fake)}, fake
    )

    ctx = pack.context(gate)

    assert ctx.env["COVERAGE_FILE"] == str(
        pack.root / "tmp" / "artifacts" / ".coverage"
    )


def test_a_project_coverage_file_is_respected(tmp_path, gate):
    fake = _fake_python(tmp_path, has_xdist=True)
    pack = _pack_with_toolchain_python(
        tmp_path,
        {"coverage": _cov_plugin_command(fake)},
        fake,
        gate_env={"COVERAGE_FILE": "<ARTIFACTS>/custom.coverage"},
    )

    ctx = pack.context(gate)

    assert ctx.env["COVERAGE_FILE"] == str(
        pack.root / "tmp" / "artifacts" / "custom.coverage"
    )


def test_a_native_coverage_gate_does_not_pin_coverage_file(tmp_path, gate):
    """Native `coverage run` carries `--data-file`; no env override is added."""
    fake = _fake_python(tmp_path, has_xdist=True)
    pack = _pack_with_toolchain_python(tmp_path, {}, fake, workers=1)

    ctx = pack.context(gate)

    assert "COVERAGE_FILE" not in ctx.env


def test_a_wrapper_gate_stays_serial(tmp_path, gate):
    """A control-server-style `uv run` gate must never get `-n` (its venv may
    lack the plugin, and `-n` there is a hard pytest usage error)."""
    fake = _fake_python(tmp_path, has_xdist=True)
    pack = _pack_with_toolchain_python(
        tmp_path,
        {"unit": ["uv", "run", "pytest", "-q", "tests/unit"]},
        fake,
        workers=4,
    )

    command = gate.plan_gate(pack.context(gate), "unit")[0].command

    assert command == [
        "uv",
        "run",
        "pytest",
        "-o",
        f"cache_dir={gate.pytest_cache_dir(pack.root)}",
        "-q",
        "tests/unit",
    ]
    assert gate._XDIST_CACHE == {}, "a wrapper gate must not probe anything"


def test_a_planned_pytest_gate_keeps_its_cache_in_the_pack(tmp_path, gate, monkeypatch):
    """A pytest gate must never leave `.pytest_cache` in the project tree."""
    monkeypatch.setattr(gate, "PACK", tmp_path / "pack")
    fake = _fake_python(tmp_path, has_xdist=False)
    pack = _pack_with_toolchain_python(
        tmp_path,
        {"unit": [str(fake), "-m", "pytest", "-q", "tests/unit"]},
        fake,
    )

    command = gate.plan_gate(pack.context(gate), "unit")[0].command

    cache = Path(_cache_dir_arg(command))
    assert cache == (pack.root / "tmp" / ".cache" / "pytest" / "main").resolve()
    assert cache.is_relative_to(pack.root)
    assert cache.parent.name == "pytest"


def test_a_workbench_gate_caches_pytest_under_its_own_bucket(
    tmp_path, gate, monkeypatch
):
    monkeypatch.setattr(gate, "PACK", tmp_path / "pack")
    monkeypatch.setenv("SWARM_WB", "wb-cache")
    fake = _fake_python(tmp_path, has_xdist=False)
    pack = _pack_with_toolchain_python(
        tmp_path,
        {"unit": ["uv", "run", "pytest", "-q", "tests/unit"]},
        fake,
    )

    command = gate.plan_gate(pack.context(gate), "unit")[0].command

    assert (
        Path(_cache_dir_arg(command))
        == (pack.root / "tmp" / ".cache" / "pytest" / "wb-cache").resolve()
    )


@pytest.mark.parametrize(
    "preset",
    [
        ["-o", "cache_dir=/tmp/custom-pytest-cache"],
        ["--override-ini=cache_dir=/tmp/custom-pytest-cache"],
        ["-p", "no:cacheprovider"],
        ["-pno:cacheprovider"],
    ],
)
def test_an_explicit_pytest_cache_choice_is_never_overridden(gate, preset):
    """The user's cache_dir (or `-p no:cacheprovider`) is final."""
    command = [sys.executable, "-m", "pytest", *preset, "-q", "tests/unit"]

    assert gate._inject_pack_pytest_cache(command) == command


def test_a_non_pytest_command_never_gets_a_pytest_cache(gate):
    command = [sys.executable, "-m", "metrics.crap", "--threshold", "10"]

    assert gate._inject_pack_pytest_cache(command) == command


def test_fallback_caches_default_under_the_pack_cache_root(tmp_path, gate, monkeypatch):
    """uv, ruff and ccache all fall back into `<PACK>/tmp/.cache`."""
    monkeypatch.setattr(gate, "PACK", tmp_path / "pack")
    for key in ("UV_CACHE_DIR", "RUFF_CACHE_DIR", "CCACHE_DIR"):
        monkeypatch.delenv(key, raising=False)
    fake = _fake_python(tmp_path, has_xdist=False)
    pack = _pack_with_toolchain_python(tmp_path, {}, fake)

    ctx = pack.context(gate)

    cache_root = (pack.root / "tmp" / ".cache").resolve()
    assert Path(ctx.env["UV_CACHE_DIR"]) == cache_root / "uv"
    assert Path(ctx.env["RUFF_CACHE_DIR"]) == cache_root / "ruff"
    assert Path(ctx.env["CCACHE_DIR"]) == cache_root / "ccache"


def test_explicit_cache_config_still_beats_the_pack_defaults(
    tmp_path, gate, monkeypatch
):
    monkeypatch.setattr(gate, "PACK", tmp_path / "pack")
    for key in ("UV_CACHE_DIR", "RUFF_CACHE_DIR", "CCACHE_DIR"):
        monkeypatch.delenv(key, raising=False)
    fake = _fake_python(tmp_path, has_xdist=False)
    pack = _pack_with_toolchain_python(
        tmp_path,
        {},
        fake,
        gate_env={
            "RUFF_CACHE_DIR": "<PROJECT>/my-ruff",
            "CCACHE_DIR": "<PACK>/my-ccache",
        },
    )
    pack.config["toolchains"] = {
        "local": {"python": str(fake), "uv_cache": "<PACK>/my-uv"}
    }
    pack.write()

    ctx = pack.context(gate)

    assert Path(ctx.env["UV_CACHE_DIR"]) == (pack.root / "my-uv").resolve()
    assert Path(ctx.env["RUFF_CACHE_DIR"]) == (pack.project / "my-ruff").resolve()
    assert Path(ctx.env["CCACHE_DIR"]) == (pack.root / "my-ccache").resolve()


def test_a_fixture_pack_never_plans_a_cache_inside_the_real_pack(tmp_path, gate):
    """A gate planned for a throwaway pack must not point at the live pack.

    Resolving the cache against the module-level ``PACK`` made every fixture
    gate drop `tmp/.cache/pytest/...` into the real checkout instead of its own
    pack; the context pack must win.
    """
    real_pack = gate.PACK
    fake = _fake_python(tmp_path, has_xdist=False)
    pack = _pack_with_toolchain_python(
        tmp_path,
        {"unit": [str(fake), "-m", "pytest", "-q", "tests/unit"]},
        fake,
    )

    command = gate.plan_gate(pack.context(gate), "unit")[0].command

    cache = Path(_cache_dir_arg(command))
    assert cache.is_relative_to(pack.root)
    assert not cache.is_relative_to(real_pack)


def test_default_gates_resolve_the_cache_against_the_given_pack(tmp_path, gate):
    other_pack = tmp_path / "other-pack"

    gates = gate.resolve(
        tmp_path / "proj", {"source_roots": ["app"]}, pack=other_pack
    )

    expected = (other_pack / "tmp" / ".cache" / "pytest" / "main").resolve()
    assert Path(_cache_dir_arg(gates["unit"][0])) == expected
    assert Path(_cache_dir_arg(gates["coverage"][0])) == expected


def test_environment_cache_defaults_follow_the_given_pack(
    tmp_path, gate, monkeypatch
):
    for key in ("UV_CACHE_DIR", "RUFF_CACHE_DIR", "CCACHE_DIR"):
        monkeypatch.delenv(key, raising=False)
    other_pack = tmp_path / "other-pack"

    env = gate._environment(
        "demo",
        {},
        tmp_path / "proj",
        artifacts=tmp_path / "art",
        pack=other_pack,
    )

    cache_root = (other_pack / "tmp" / ".cache").resolve()
    assert Path(env["UV_CACHE_DIR"]) == cache_root / "uv"
    assert Path(env["RUFF_CACHE_DIR"]) == cache_root / "ruff"
    assert Path(env["CCACHE_DIR"]) == cache_root / "ccache"


def test_a_planned_gate_honours_the_long_worker_flag(tmp_path, gate):
    fake = _fake_python(tmp_path, has_xdist=True)
    pack = _pack_with_toolchain_python(
        tmp_path,
        {"unit": [str(fake), "-m", "pytest", "--numprocesses=2", "-q", "tests/unit"]},
        fake,
    )

    command = gate.plan_gate(pack.context(gate), "unit")[0].command

    assert command.count("--numprocesses=2") == 1
    assert "-n" not in command


def test_a_zero_worker_budget_asks_for_serial(tmp_path, gate, monkeypatch):
    """`SWARM_WORKERS=0` is an explicit serial request, not "use the config"."""
    monkeypatch.setenv("SWARM_WORKERS", "0")
    fake = _fake_python(tmp_path, has_xdist=True)
    pack = _pack_with_toolchain_python(
        tmp_path,
        {"unit": [str(fake), "-m", "pytest", "-q", "tests/unit"]},
        fake,
        workers=4,
    )

    ctx = pack.context(gate)
    command = gate.plan_gate(ctx, "unit")[0].command

    assert gate._pytest_workers({"concurrency": {"pytest_workers_per_agent": 4}}) == 1
    assert "-n" not in command
    assert ctx.env["SWARM_WORKERS"] == "1"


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


def test_a_real_pytest_gate_creates_the_pack_cache_bucket(
    tmp_path, gate, monkeypatch, capsys
):
    """Running a pytest gate leaves its cache under `<PACK>/tmp/.cache`, never in
    the project tree."""
    pack = Pack(
        tmp_path,
        {
            "lint": _echo("lint"),
            "unit": _fake_pytest(tmp_path, "unit"),
        },
    )
    (pack.project / "tests" / "unit").mkdir(parents=True, exist_ok=True)
    module = _gate_module()

    assert pack.run(module, ["unit", "--receipt"]) == 0
    capsys.readouterr()

    bucket = (pack.root / "tmp" / ".cache" / "pytest" / "demo").resolve()
    assert bucket.is_dir(), "the gate must create its pytest cache bucket"
    command = _receipt(pack, "unit")["command"]
    assert _cache_dir_arg(command) == str(bucket)
    assert not (pack.project / ".pytest_cache").exists()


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


# ---------------------------------------------------------------------------
# 10. the timing tier
# ---------------------------------------------------------------------------


def _fake_pytest_with_marker(
    tmp_path: Path, name: str, marker: str, unit_root: str = "tests/unit"
) -> list[str]:
    """A fake pytest command whose marker filter sits *before* the test path."""
    base = _fake_pytest(tmp_path, name, unit_root)
    return [*base[:-1], "-m", marker, base[-1]]


def _full_gates(tmp_path: Path) -> dict[str, list[str]]:
    """Every release step, with a fake pytest standing in for coverage."""
    return {
        "lint": _echo("lint"),
        "format_check": _echo("format_check"),
        "coverage": _fake_pytest(tmp_path, "coverage"),
        "lcov": _echo("lcov"),
        "crap": _echo("crap"),
        "dry": _echo("dry"),
        "acceptance": _echo("acceptance"),
    }


def _ready_repo(pack: Pack, files: dict[str, str]) -> None:
    """Commit a baseline tree so later writes show up as git-changed paths."""
    for rel, text in files.items():
        path = pack.project / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _init_repo(pack.project)
    _commit_all(pack.project)


def test_timing_expands_in_the_documented_order(gate, tmp_path, monkeypatch):
    pack = Pack(
        tmp_path,
        {
            "unit_timing": _echo("unit_timing"),
            "acceptance_timing": _echo("acceptance_timing"),
        },
    )
    monkeypatch.setenv("PACK_PROJECT", "demo")

    ctx = pack.context(gate, gates=pack.gates())
    steps = gate.plan_gate(ctx, "timing")

    assert [step.gate for step in steps] == ["unit_timing", "acceptance_timing"]
    assert [step.tier for step in steps] == ["heavy", "heavy"]


def test_timing_runs_only_the_leaves_the_project_defines(gate, tmp_path, monkeypatch):
    pack = Pack(tmp_path, {"unit_timing": _echo("unit_timing")})
    monkeypatch.setenv("PACK_PROJECT", "demo")

    ctx = pack.context(gate, gates=pack.gates())

    assert [step.gate for step in gate.plan_gate(ctx, "timing")] == ["unit_timing"]


def test_a_timing_run_with_no_leaf_gate_fails_crisply(tmp_path, capsys):
    pack = Pack(tmp_path, {"probe": _echo("probe")})
    module = _gate_module()

    assert pack.run(module, ["timing"]) == 1
    err = capsys.readouterr().err
    assert re.search(r"^ERROR \[gate=timing\] exit=1 ", err, re.MULTILINE), err
    causes = [line for line in err.splitlines() if line.startswith("CAUSE: ")]
    nexts = [line for line in err.splitlines() if line.startswith("NEXT: ")]
    assert len(causes) == 1 and "the timing gate has no runnable leaf" in causes[0]
    assert len(nexts) == 1 and "unit_timing" in nexts[0]


def test_a_timing_dry_run_with_no_leaf_gate_also_fails(tmp_path, capsys):
    """A plan that would run nothing must not exit 0 just because it is a plan."""
    pack = Pack(tmp_path, {"probe": _echo("probe")})
    module = _gate_module()

    assert pack.run(module, ["timing", "--dry-run"]) == 1
    assert "ERROR [gate=timing] exit=1" in capsys.readouterr().err


def test_a_standalone_timing_run_writes_timing_json(tmp_path, capsys):
    pack = Pack(
        tmp_path,
        {
            "unit_timing": _echo("unit_timing"),
            "acceptance_timing": _echo("acceptance_timing"),
        },
    )
    module = _gate_module()

    assert pack.run(module, ["timing", "--receipt"]) == 0

    out = capsys.readouterr().out
    assert "step unit_timing" in out and "step acceptance_timing" in out
    payload = _receipt(pack, "timing")
    assert payload["exit_code"] == 0
    assert [step["gate"] for step in payload["steps"]] == [
        "unit_timing",
        "acceptance_timing",
    ]
    assert "timing_required" not in payload
    assert payload["timing_ran"] is True
    assert _receipt(pack, "unit_timing")["exit_code"] == 0
    assert _receipt(pack, "acceptance_timing")["exit_code"] == 0


def test_timing_trigger_matches_files_and_directory_prefixes(gate):
    triggers = ["app/main.py", "app/pipeline/audio/playback"]

    changed = [
        "app/main.py",
        "app/main.pyc",
        "app/pipeline/audio/playback/worker.py",
        "app/pipeline/audio/playback/deep/nested.py",
        "app/pipeline/audio/playback2/worker.py",
        "app/other.py",
    ]

    assert gate.timing_trigger_matches(changed, triggers) == [
        "app/main.py",
        "app/pipeline/audio/playback/deep/nested.py",
        "app/pipeline/audio/playback/worker.py",
    ]


def test_timing_trigger_paths_are_normalised_and_tolerant(gate):
    entry = {
        "timing_trigger_paths": [
            "./app/main.py/",
            " app/pipeline/ ",
            "app//audio",
        ]
    }
    assert gate.timing_trigger_paths(entry) == [
        "app/main.py",
        "app/pipeline",
        "app/audio",
    ]
    assert gate.timing_trigger_paths({"timing_trigger_paths": "app/main.py"}) == [
        "app/main.py"
    ]
    assert gate.timing_trigger_paths({"timing_trigger_paths": 5}) == []
    assert gate.timing_trigger_matches(["app/main.py"], []) == []


def test_full_keeps_its_order_and_appends_timing_last(gate, tmp_path, monkeypatch):
    pack = Pack(
        tmp_path,
        {**_full_gates(tmp_path), "unit_timing": _echo("unit_timing")},
        timing_trigger_paths=["app/main.py"],
    )
    _ready_repo(pack, {"app/main.py": "x = 1\n", "app/other.py": "y = 1\n"})
    (pack.project / "app" / "main.py").write_text("x = 2\n", encoding="utf-8")
    monkeypatch.setenv("PACK_PROJECT", "demo")

    ctx = pack.context(gate, gates=pack.gates())

    assert [step.gate for step in gate.plan_gate(ctx, "full")] == [
        "lint",
        "format_check",
        "coverage",
        "lcov",
        "crap",
        "dry",
        "acceptance",
        "unit_timing",
    ]
    assert ctx.timing_required is True
    assert ctx.timing_matches == ["app/main.py"]


def test_a_trigger_match_appends_the_timing_tier_and_receipts_it(
    tmp_path, monkeypatch, capsys
):
    pack = Pack(
        tmp_path,
        {**_full_gates(tmp_path), "unit_timing": _echo("unit_timing")},
        timing_trigger_paths=["app/main.py"],
    )
    _ready_repo(pack, {"app/main.py": "x = 1\n", "app/other.py": "y = 1\n"})
    (pack.project / "app" / "main.py").write_text("x = 2\n", encoding="utf-8")
    module = _gate_module()

    assert pack.run(module, ["full", "--receipt"]) == 0

    captured = capsys.readouterr()
    assert "step unit_timing" in captured.out
    assert "timing=required" in captured.err
    payload = _receipt(pack, "full")
    assert payload["timing_required"] is True
    assert payload["timing_ran"] is True
    assert [step["gate"] for step in payload["steps"]][-1] == "unit_timing"
    assert _receipt(pack, "unit_timing")["exit_code"] == 0
    assert _receipt(pack, "unit_timing")["tree_hash"] == payload["tree_hash"]


def test_a_full_run_without_a_trigger_match_does_not_append_timing(
    tmp_path, monkeypatch, capsys
):
    pack = Pack(
        tmp_path,
        {**_full_gates(tmp_path), "unit_timing": _echo("unit_timing")},
        timing_trigger_paths=["app/main.py"],
    )
    _ready_repo(pack, {"app/main.py": "x = 1\n", "app/other.py": "y = 1\n"})
    (pack.project / "app" / "other.py").write_text("y = 2\n", encoding="utf-8")
    module = _gate_module()

    assert pack.run(module, ["full", "--receipt"]) == 0

    captured = capsys.readouterr()
    assert "step unit_timing" not in captured.out
    assert "timing=required" not in captured.err
    payload = _receipt(pack, "full")
    assert payload["timing_required"] is False
    assert payload["timing_ran"] is False
    assert "unit_timing" not in [step["gate"] for step in payload["steps"]]
    assert not (pack.receipts / "unit_timing.json").exists()


def test_a_directory_trigger_match_appends_timing(tmp_path, monkeypatch, capsys):
    pack = Pack(
        tmp_path,
        {**_full_gates(tmp_path), "unit_timing": _echo("unit_timing")},
        timing_trigger_paths=["app/pipeline/audio/playback"],
    )
    _ready_repo(
        pack,
        {
            "app/pipeline/audio/playback/worker.py": "x = 1\n",
            "app/pipeline/audio/playback2/worker.py": "y = 1\n",
        },
    )
    (pack.project / "app" / "pipeline" / "audio" / "playback" / "worker.py").write_text(
        "x = 2\n", encoding="utf-8"
    )
    module = _gate_module()

    assert pack.run(module, ["full", "--receipt"]) == 0

    captured = capsys.readouterr()
    assert "step unit_timing" in captured.out
    payload = _receipt(pack, "full")
    assert payload["timing_required"] is True
    assert payload["timing_ran"] is True


def test_full_dry_run_prints_the_appended_timing_step(tmp_path, monkeypatch, capsys):
    pack = Pack(
        tmp_path,
        {**_full_gates(tmp_path), "unit_timing": _echo("unit_timing")},
        timing_trigger_paths=["app/main.py"],
    )
    _ready_repo(pack, {"app/main.py": "x = 1\n"})
    (pack.project / "app" / "main.py").write_text("x = 2\n", encoding="utf-8")
    module = _gate_module()

    assert pack.run(module, ["full", "--dry-run"]) == 0

    err = capsys.readouterr().err
    assert "gate=full timing=required" in err
    assert "step=unit_timing tier=heavy" in err
    assert "command: " in err
    assert not (pack.receipts / "full.json").exists()


def test_with_timing_forces_the_tier_without_a_trigger_match(
    tmp_path, monkeypatch, capsys
):
    pack = Pack(
        tmp_path,
        {**_full_gates(tmp_path), "unit_timing": _echo("unit_timing")},
    )
    _ready_repo(pack, {"app/other.py": "y = 1\n"})
    module = _gate_module()

    assert pack.run(module, ["full", "--with-timing", "--receipt"]) == 0

    captured = capsys.readouterr()
    assert "step unit_timing" in captured.out
    assert "timing=required (--with-timing)" in captured.err
    payload = _receipt(pack, "full")
    assert payload["timing_required"] is True
    assert payload["timing_ran"] is True


def test_a_matched_trigger_without_a_timing_gate_fails_before_running(
    tmp_path, monkeypatch, capsys
):
    pack = Pack(
        tmp_path,
        _full_gates(tmp_path),
        timing_trigger_paths=["app/main.py"],
    )
    _ready_repo(pack, {"app/main.py": "x = 1\n"})
    (pack.project / "app" / "main.py").write_text("x = 2\n", encoding="utf-8")
    module = _gate_module()

    assert pack.run(module, ["full", "--receipt"]) == 1

    captured = capsys.readouterr()
    err = captured.err
    assert re.search(r"^ERROR \[gate=full\] exit=1 ", err, re.MULTILINE), err
    causes = [line for line in err.splitlines() if line.startswith("CAUSE: ")]
    nexts = [line for line in err.splitlines() if line.startswith("NEXT: ")]
    assert len(causes) == 1
    assert "timing_trigger_paths matched app/main.py" in causes[0]
    assert len(nexts) == 1 and "unit_timing" in nexts[0]
    assert "step=" not in err, "nothing may run before the timing refusal"
    assert captured.out == ""
    assert not (pack.receipts / "full.json").exists()
    assert not (pack.receipts / "lint.json").exists()


def test_with_timing_without_a_timing_gate_fails_before_running(
    tmp_path, monkeypatch, capsys
):
    pack = Pack(tmp_path, _full_gates(tmp_path))
    module = _gate_module()

    assert pack.run(module, ["full", "--with-timing", "--receipt"]) == 1

    captured = capsys.readouterr()
    assert re.search(r"^ERROR \[gate=full\] exit=1 ", captured.err, re.MULTILINE)
    assert "`--with-timing` was requested" in captured.err
    assert captured.out == ""
    assert not (pack.receipts / "full.json").exists()


def test_with_timing_is_rejected_outside_the_full_gate(tmp_path, capsys):
    pack = Pack(tmp_path, {"unit": _echo("unit")})
    module = _gate_module()

    assert pack.run(module, ["unit", "--with-timing"]) == 1

    assert "--with-timing only applies to the 'full'" in capsys.readouterr().err


def test_a_marker_filtered_unit_gate_still_narrows_to_the_changed_package(
    tmp_path, monkeypatch, capsys
):
    pack = Pack(
        tmp_path,
        {
            "lint": _echo("lint"),
            "format_check": _echo("format_check"),
            "unit": _fake_pytest_with_marker(
                tmp_path, "unit", "not real_timer and not soak"
            ),
            "crap": _echo("crap"),
            "dry": _echo("dry"),
        },
    )
    _ready_repo(
        pack,
        {
            "app/mqtt/client.py": "x = 1\n",
            "tests/unit/mqtt/test_client.py": "def test_ok():\n    assert True\n",
            "tests/unit/audio/test_output.py": "def test_ok():\n    assert True\n",
        },
    )
    (pack.project / "app" / "mqtt" / "client.py").write_text(
        "x = 2\n", encoding="utf-8"
    )
    module = _gate_module()

    assert pack.run(module, ["fast", "--receipt"]) == 0

    capsys.readouterr()
    unit = _receipt(pack, "unit")
    command = unit["command"]
    assert unit["narrowed"] is True
    assert command[-1] == "tests/unit/mqtt"
    marker_at = command.index("-m")
    assert command[marker_at + 1] == "not real_timer and not soak"
    assert marker_at < command.index("tests/unit/mqtt")


def test_a_marker_filtered_coverage_still_earns_the_unit_alias(gate, tmp_path):
    pack = Pack(
        tmp_path,
        {
            "lint": _echo("lint"),
            "format_check": _echo("format_check"),
            "coverage": [
                sys.executable,
                "-m",
                "coverage",
                "run",
                "--branch",
                "--source=app",
                "--data-file",
                "<ARTIFACTS>/.coverage",
                "-m",
                "pytest",
                "-q",
                "-m",
                "not real_timer and not soak",
                "tests/unit",
            ],
            "lcov": _echo("lcov"),
            "crap": _echo("crap"),
            "dry": _echo("dry"),
            "acceptance": _echo("acceptance"),
            # The unit gate must carry the same filter for the alias to be
            # sound: a filtered coverage pass cannot certify some other run.
            "unit": [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "-m",
                "not real_timer and not soak",
                "tests/unit",
            ],
        },
    )

    ctx = pack.context(gate, gates=pack.gates())
    steps = gate.plan_gate(ctx, "full")
    coverage = next(step for step in steps if step.gate == "coverage")

    assert coverage.command[-1] == "tests/unit"
    pytest_at = coverage.command.index("pytest")
    marker_at = coverage.command.index("-m", pytest_at)
    assert coverage.command[marker_at + 1] == "not real_timer and not soak"
    assert coverage.receipt_names == (("coverage", ""), ("unit", "coverage"))


def test_the_schema_accepts_the_timing_trigger_paths_field():
    sys.path.insert(0, str(PACK / "tools" / "shared"))
    import packschema

    schema = packschema.load(PACK)
    config = {
        "default_project": "demo",
        "projects": {
            "demo": {
                "project_root": "../proj",
                "source_roots": ["app"],
                "timing_trigger_paths": [
                    "app/main.py",
                    "app/pipeline/audio/playback",
                ],
            }
        },
    }

    errors, warnings = packschema.validate(config, schema)
    assert errors == []
    assert warnings == []

    config["projects"]["demo"]["timing_trigger_paths"] = "app/main.py"
    errors, _ = packschema.validate(config, schema)
    assert any("timing_trigger_paths" in problem for problem in errors), errors


@pytest.mark.parametrize(
    "argv",
    [
        ["full", "timing"],
        ["timing", "full"],
        ["full", "timing", "--with-timing"],
    ],
)
def test_full_and_timing_together_run_the_tier_once(
    argv, tmp_path, monkeypatch, capsys
):
    """`full timing` must schedule the wall-clock tier once, not twice."""
    pack = Pack(
        tmp_path,
        {**_full_gates(tmp_path), "unit_timing": _echo("unit_timing")},
        timing_trigger_paths=["app/main.py"],
    )
    _ready_repo(pack, {"app/main.py": "x = 1\n"})
    (pack.project / "app" / "main.py").write_text("x = 2\n", encoding="utf-8")
    module = _gate_module()

    assert pack.run(module, [*argv, "--receipt"]) == 0

    captured = capsys.readouterr()
    assert captured.out.count("step unit_timing") == 1
    assert "timing=deferred" in captured.err
    full = _receipt(pack, "full")
    assert "unit_timing" not in [step["gate"] for step in full["steps"]]
    assert full["timing_required"] is True
    assert full["timing_ran"] is False
    timing = _receipt(pack, "timing")
    assert [step["gate"] for step in timing["steps"]] == ["unit_timing"]
    assert timing["timing_ran"] is True
    assert _receipt(pack, "unit_timing")["exit_code"] == 0


@pytest.mark.parametrize("argv", [["full", "timing"], ["timing", "full"]])
def test_full_and_timing_dry_run_lists_the_tier_once(argv, tmp_path, capsys):
    pack = Pack(
        tmp_path,
        {**_full_gates(tmp_path), "unit_timing": _echo("unit_timing")},
        timing_trigger_paths=["app/main.py"],
    )
    _ready_repo(pack, {"app/main.py": "x = 1\n"})
    (pack.project / "app" / "main.py").write_text("x = 2\n", encoding="utf-8")
    module = _gate_module()

    assert pack.run(module, [*argv, "--dry-run"]) == 0

    err = capsys.readouterr().err
    assert err.count("step=unit_timing") == 1
    assert "timing=deferred" in err
    assert not (pack.receipts / "full.json").exists()


# ---------------------------------------------------------------------------
# 5b. smart selection must never invent a target outside the unit root
# ---------------------------------------------------------------------------


DEEPSTREAM_UNIT_FILES = [
    "deepstream/tests/unit/app/pipeline/integration/test_command_worker.py",
    "deepstream/tests/unit/app/pipeline/integration/test_session_queue.py",
    "deepstream/tests/unit/app/pipeline/audio/playback/test_playback_worker.py",
    "deepstream/tests/unit/app/test_the_pipeline_runtime_retires_a_build.py",
    "deepstream/tests/unit/tools/test_latency_dashboard.py",
]


def test_changed_acceptance_and_feature_paths_never_invent_a_unit_target(gate):
    """`deepstream/tests` is a prefix of every unit entry; it is not a target."""
    assert (
        gate.select_unit_targets(
            [
                "deepstream/tests/acceptance/generator.py",
                "deepstream/tests/features/app_integration.feature",
            ],
            unit_root="deepstream/tests/unit",
            known_test_files=DEEPSTREAM_UNIT_FILES,
        )
        == []
    )


def test_a_chain_matches_only_the_part_of_an_entry_below_the_unit_root(gate):
    assert gate.select_unit_targets(
        ["deepstream/app/pipeline/integration/core/command_worker.py"],
        unit_root="deepstream/tests/unit",
        known_test_files=DEEPSTREAM_UNIT_FILES,
    ) == ["deepstream/tests/unit/app/pipeline/integration"]


def test_an_invented_target_is_dropped_instead_of_returned(gate):
    """A chain that names no real subtree would collect nothing; drop it."""
    assert (
        gate.select_unit_targets(
            ["lib/mqtt/client.py"],
            unit_root="tests/unit",
            known_test_files=["tests/unit/app/mqtt/test_client.py"],
        )
        == []
    )


@pytest.mark.parametrize(
    "changed",
    [
        ["app/mqtt/client.py"],
        ["app/audio/output/speaker.py"],
        ["app/helpers.py"],
        ["lib/mqtt/client.py"],
        ["tests/acceptance/generator.py"],
        ["tests/features/app_integration.feature"],
        ["docs/readme.md"],
        ["tests/unit/mqtt/test_client.py"],
        ["app/mqtt/client.py", "docs/readme.md", "tests/acceptance/generator.py"],
    ],
)
def test_every_selected_target_exists_in_the_known_test_index(gate, changed):
    targets = gate.select_unit_targets(
        changed, unit_root="tests/unit", known_test_files=UNIT_FILES
    )

    for target in targets:
        assert target in UNIT_FILES or any(
            item.startswith(f"{target}/") for item in UNIT_FILES
        ), f"{target} is neither a known test file nor a directory prefix of one"


def test_fast_falls_back_to_the_full_unit_gate_when_only_outside_paths_changed(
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
    _ready_repo(
        pack,
        {
            "app/main.py": "x = 1\n",
            "tests/unit/app/test_ok.py": "def test_ok():\n    assert True\n",
            "tests/acceptance/generator.py": "def generate():\n    return 1\n",
            "tests/features/app_integration.feature": "Feature: x\n",
        },
    )
    (pack.project / "tests" / "acceptance" / "generator.py").write_text(
        "def generate():\n    return 2\n", encoding="utf-8"
    )
    (pack.project / "tests" / "features" / "app_integration.feature").write_text(
        "Feature: y\n", encoding="utf-8"
    )
    module = _gate_module()

    assert pack.run(module, ["fast", "--receipt"]) == 0

    capsys.readouterr()
    unit = _receipt(pack, "unit")
    assert unit["narrowed"] is False
    assert unit["command"][-1] == "tests/unit"


# ---------------------------------------------------------------------------
# 10b. timing trigger base: project-root-relative, gates_cwd aware
# ---------------------------------------------------------------------------


def test_project_relative_changed_paths_adds_the_gates_cwd_offset(gate, tmp_path):
    repo = _init_repo(tmp_path / "repo")
    (repo / "svc" / "app").mkdir(parents=True)
    (repo / "svc" / "app" / "main.py").write_text("x = 1\n", encoding="utf-8")
    _commit_all(repo)
    (repo / "svc" / "app" / "main.py").write_text("x = 2\n", encoding="utf-8")

    assert gate.project_relative_changed_paths(repo / "svc", repo / "svc") == [
        "app/main.py"
    ]
    assert gate.project_relative_changed_paths(repo, repo / "svc") == [
        "svc/app/main.py"
    ]
    assert gate.project_relative_changed_paths(repo, repo) == ["svc/app/main.py"]


def test_a_project_relative_trigger_matches_in_a_gates_cwd_project(
    gate, tmp_path, monkeypatch, capsys
):
    pack = Pack(
        tmp_path,
        {**_full_gates(tmp_path), "unit_timing": _echo("unit_timing")},
        gates_cwd="svc",
        timing_trigger_paths=["svc/app/main.py"],
    )
    _ready_repo(pack, {"svc/app/main.py": "x = 1\n", "svc/app/other.py": "y = 1\n"})
    (pack.project / "svc" / "app" / "main.py").write_text("x = 2\n", encoding="utf-8")
    monkeypatch.setenv("PACK_PROJECT", "demo")

    ctx = pack.context(gate, gates=pack.gates())

    assert ctx.workdir == (pack.project / "svc").resolve()
    assert ctx.timing_matches == ["svc/app/main.py"]
    assert gate.plan_gate(ctx, "full")[-1].gate == "unit_timing"

    module = _gate_module()
    assert pack.run(module, ["full", "--receipt"]) == 0
    capsys.readouterr()
    full = _receipt(pack, "full")
    assert full["timing_required"] is True
    assert full["timing_ran"] is True
    assert _receipt(pack, "unit_timing")["exit_code"] == 0


def test_a_trigger_without_the_gates_cwd_prefix_does_not_match(
    gate, tmp_path, monkeypatch, capsys
):
    """The workdir spelling of a project-root trigger is only an ordinary name."""
    pack = Pack(
        tmp_path,
        {**_full_gates(tmp_path), "unit_timing": _echo("unit_timing")},
        gates_cwd="svc",
        timing_trigger_paths=["app/main.py"],
    )
    _ready_repo(pack, {"svc/app/main.py": "x = 1\n"})
    (pack.project / "svc" / "app" / "main.py").write_text("x = 2\n", encoding="utf-8")
    monkeypatch.setenv("PACK_PROJECT", "demo")

    ctx = pack.context(gate, gates=pack.gates())

    assert ctx.timing_matches == []
    assert ctx.timing_required is False
    assert "unit_timing" not in [step.gate for step in gate.plan_gate(ctx, "full")]

    module = _gate_module()
    assert pack.run(module, ["full", "--receipt"]) == 0
    capsys.readouterr()
    full = _receipt(pack, "full")
    assert full["timing_required"] is False
    assert full["timing_ran"] is False
    assert not (pack.receipts / "unit_timing.json").exists()


def test_without_gates_cwd_the_trigger_base_stays_project_relative(
    gate, tmp_path, monkeypatch
):
    pack = Pack(
        tmp_path,
        {**_full_gates(tmp_path), "unit_timing": _echo("unit_timing")},
        timing_trigger_paths=["app/main.py"],
    )
    _ready_repo(pack, {"app/main.py": "x = 1\n"})
    (pack.project / "app" / "main.py").write_text("x = 2\n", encoding="utf-8")
    monkeypatch.setenv("PACK_PROJECT", "demo")

    ctx = pack.context(gate, gates=pack.gates())

    assert ctx.workdir == pack.project.resolve()
    assert ctx.timing_matches == ["app/main.py"]
    assert gate.plan_gate(ctx, "full")[-1].gate == "unit_timing"


# ---------------------------------------------------------------------------
# 10c. capability-disabled timing leaves are not runnable proof
# ---------------------------------------------------------------------------


def test_a_timing_leaf_disabled_by_capability_is_not_runnable(tmp_path, capsys):
    pack = Pack(
        tmp_path,
        {"acceptance_timing": _echo("acceptance_timing")},
        capabilities={"gherkin": False},
    )
    module = _gate_module()

    assert pack.run(module, ["timing"]) == 1

    err = capsys.readouterr().err
    assert re.search(r"^ERROR \[gate=timing\] exit=1 ", err, re.MULTILINE), err
    causes = [line for line in err.splitlines() if line.startswith("CAUSE: ")]
    nexts = [line for line in err.splitlines() if line.startswith("NEXT: ")]
    assert len(causes) == 1
    assert "no runnable leaf" in causes[0]
    assert "'acceptance_timing'" in causes[0]
    assert "'gherkin'" in causes[0]
    assert len(nexts) == 1 and "enable the disabled capability" in nexts[0]


def test_full_fails_when_every_timing_leaf_is_capability_disabled(tmp_path, capsys):
    pack = Pack(
        tmp_path,
        {**_full_gates(tmp_path), "acceptance_timing": _echo("acceptance_timing")},
        timing_trigger_paths=["app/main.py"],
        capabilities={"gherkin": False},
    )
    _ready_repo(pack, {"app/main.py": "x = 1\n"})
    (pack.project / "app" / "main.py").write_text("x = 2\n", encoding="utf-8")
    module = _gate_module()

    assert pack.run(module, ["full", "--receipt"]) == 1

    captured = capsys.readouterr()
    assert re.search(r"^ERROR \[gate=full\] exit=1 ", captured.err, re.MULTILINE)
    assert "no configured timing leaf is runnable" in captured.err
    assert "'acceptance_timing'" in captured.err
    assert captured.out == ""
    assert not (pack.receipts / "full.json").exists()


def test_full_runs_the_runnable_timing_leaf_and_skips_the_disabled_one(
    tmp_path, capsys
):
    pack = Pack(
        tmp_path,
        {
            **_full_gates(tmp_path),
            "unit_timing": _echo("unit_timing"),
            "acceptance_timing": _echo("acceptance_timing"),
        },
        timing_trigger_paths=["app/main.py"],
        capabilities={"gherkin": False},
    )
    _ready_repo(pack, {"app/main.py": "x = 1\n"})
    (pack.project / "app" / "main.py").write_text("x = 2\n", encoding="utf-8")
    module = _gate_module()

    assert pack.run(module, ["full", "--receipt"]) == 0

    captured = capsys.readouterr()
    assert "skipping 'acceptance_timing'" in captured.err
    assert "step unit_timing" in captured.out
    full = _receipt(pack, "full")
    assert full["timing_required"] is True
    assert full["timing_ran"] is True
    assert "acceptance_timing" not in [step["gate"] for step in full["steps"]]
    assert _receipt(pack, "unit_timing")["exit_code"] == 0


# ---------------------------------------------------------------------------
# 10d. verifier-requested receipt shapes
# ---------------------------------------------------------------------------


def test_timing_composite_runs_an_acceptance_timing_leaf_only(
    gate, tmp_path, monkeypatch, capsys
):
    pack = Pack(tmp_path, {"acceptance_timing": _echo("acceptance_timing")})
    monkeypatch.setenv("PACK_PROJECT", "demo")

    ctx = pack.context(gate, gates=pack.gates())
    assert [step.gate for step in gate.plan_gate(ctx, "timing")] == [
        "acceptance_timing"
    ]

    module = _gate_module()
    assert pack.run(module, ["timing", "--receipt"]) == 0

    out = capsys.readouterr().out
    assert "step acceptance_timing" in out
    payload = _receipt(pack, "timing")
    assert [step["gate"] for step in payload["steps"]] == ["acceptance_timing"]
    assert payload["timing_ran"] is True
    assert _receipt(pack, "acceptance_timing")["exit_code"] == 0


def test_full_receipt_says_required_but_not_ran_when_an_earlier_step_fails(
    tmp_path, capsys
):
    pack = Pack(
        tmp_path,
        {
            **_full_gates(tmp_path),
            "unit_timing": _echo("unit_timing"),
            "lint": [
                sys.executable,
                "-c",
                "import sys; print('ruff: boom', file=sys.stderr); sys.exit(9)",
            ],
        },
        timing_trigger_paths=["app/main.py"],
    )
    _ready_repo(pack, {"app/main.py": "x = 1\n"})
    (pack.project / "app" / "main.py").write_text("x = 2\n", encoding="utf-8")
    module = _gate_module()

    assert pack.run(module, ["full", "--receipt"]) == 9

    captured = capsys.readouterr()
    assert re.search(r"^ERROR \[gate=full\] exit=9 ", captured.err, re.MULTILINE)
    full = _receipt(pack, "full")
    assert full["timing_required"] is True
    assert full["timing_ran"] is False
    assert [step["gate"] for step in full["steps"]] == ["lint"]
    assert not (pack.receipts / "unit_timing.json").exists()
