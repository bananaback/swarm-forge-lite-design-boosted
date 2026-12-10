#!/usr/bin/env python3
"""Run one or more named gates from the project config.

The protocol names **gates** — `lint`, `format_check`, `unit`, `acceptance`,
`coverage`, `lcov`, `dry`, `crap` — and the project maps a gate to the command
that implements it. That is what keeps the harness language-neutral: a project
that does not use Python changes its config, not the role prompts.

    python3 tools/gate.py unit
    python3 tools/gate.py lint format_check unit
    python3 tools/gate.py unit -- -k test_mqtt
    python3 tools/gate.py fast            # cheap clear-and-commit gate
    python3 tools/gate.py full            # release gate (all tests once)
    python3 tools/gate.py --receipt fast  # write artifacts/receipts/*.json
    python3 tools/gate.py dry --dry-run
    python3 tools/gate.py --list

Two composite gates exist so an agent never has to guess the order:

- ``fast``  — ``lint`` -> ``format_check`` -> smart-selected ``unit`` ->
  ``crap --changed`` -> ``dry --changed``.  Only the tests that plausibly
  cover the git-changed paths run; when no narrow target matches, the full
  ``unit`` suite runs instead.
- ``full``  — ``lint`` -> ``format_check`` -> ``coverage`` -> ``lcov`` ->
  ``crap --strict-changed`` -> ``dry`` -> ``acceptance`` (-> ``property`` when
  configured).  ``coverage`` runs ``pytest`` **once** and, when that run is not
  narrowed, also writes the ``unit`` receipt: a downstream receipt reader
  sees ``unit`` satisfied by that same single run instead of paying for a
  second full pytest pass.

The gate's exit code is returned unchanged, so a caller can trust it exactly as
it would trust the underlying tool.  Only codes the runner raises on its own are
its own: ``124`` (subprocess timeout, receipt carries ``timed_out: true``),
``75`` (admission-slot timeout — no receipt is written, nothing ran), ``1``
(usage/config error) and ``126``/``127`` (the command could not be executed: not
executable / not found).  A composite gate stops at the first failing step and
returns that step's exit code.

Safety rails, all additive:

- **Worktree cwd** — when ``SWARM_WB`` names a workbench whose ``meta.json``
  records a ``worktree_path``, gates run inside that worktree (plus the
  project's ``gates_cwd``), never in the main checkout.
- **Admission slots** — every subprocess is wrapped in
  ``slots.acquire_slot`` so twenty agents cannot thrash one CPU.  Cheap gates
  take the ``fast`` pool, expensive ones the ``heavy`` pool; ``--dry-run``
  acquires nothing.
- **Parallel safety** — ``pytest -n`` is injected only when the project asks
  for workers *and* ``xdist`` is importable; a parallel run under ``coverage``
  gets ``--parallel-mode`` plus an automatic ``coverage combine`` so 2,000
  tests never corrupt the SQLite data file.
- **Timeouts** — ``gate_timeouts.fast`` / ``gate_timeouts.heavy`` bound every
  subprocess; a hung test can no longer wedge an agent forever.
- **Content-addressed receipts** — each receipt records a ``tree_hash`` of the
  gate's working tree, so a stale receipt from before a later edit is
  detectable, plus ``narrowed``, ``timed_out`` and ``workdir``.  A run narrowed
  with ``--`` (or by smart selection) says ``narrowed: true`` out loud, so a
  ``-k`` subset can never be mistaken for a full pass.
- **Crisp failure header** — a non-zero exit prints three actionable lines to
  stderr (``ERROR`` / ``CAUSE`` / ``NEXT``) instead of leaving the agent to
  scroll a log.

Stdlib only, POSIX only (admission control uses ``fcntl``).
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path

PACK = Path(__file__).resolve().parents[1]
_TOOLS_DIR = Path(__file__).resolve().parent
for _candidate in (_TOOLS_DIR / "shared", _TOOLS_DIR):
    if str(_candidate) not in sys.path:
        sys.path.insert(0, str(_candidate))

import packconfig
import slots

PACK_TOKEN = "<PACK>"
PROJECT_TOKEN = "<PROJECT>"
ARTIFACTS_TOKEN = "<ARTIFACTS>"
DEFAULTS_NOTE = "built from the project config"
GENERATED_NOTE = "generated (parallel coverage)"
DEFAULT_THRESHOLDS = {"crap": 10, "dry": 0.82, "min_lines": 4, "min_nodes": 20}

# A gate that depends on an optional capability refuses to run when the project
# disabled it, so a disabled check can never look like a passing one.
CAPABILITY = {"dry": "duplication", "crap": "crap", "acceptance": "gherkin"}

# Admission tiers. Anything the pack has never heard of — a native build, a
# project-specific soak test — is assumed heavy: the cost of over-throttling is
# a short wait, the cost of under-throttling is a dead box.
FAST_TIER_GATES = frozenset({"lint", "format_check", "unit", "fast", "dry", "crap"})
HEAVY_TIER_GATES = frozenset({"coverage", "lcov", "acceptance", "full", "property"})

# Mirrors the schema defaults in config/pack.schema.json `gate_timeouts`.
DEFAULT_GATE_TIMEOUTS = {"fast": 120, "heavy": 600}

EXIT_USAGE = 1
EXIT_ADMISSION_TIMEOUT = 75
EXIT_TIMEOUT = 124
EXIT_NOT_FOUND = 127
EXIT_NOT_EXECUTABLE = 126

# The composite gate order is data, not control flow, so it can be asserted.
COMPOSITE_STEPS: dict[str, tuple[str, ...]] = {
    "fast": ("lint", "format_check", "unit", "crap", "dry"),
    "full": (
        "lint",
        "format_check",
        "coverage",
        "lcov",
        "crap",
        "dry",
        "acceptance",
        "property",
    ),
}
# Extra argument each composite adds to a step it inherits unchanged.
COMPOSITE_MODIFIERS: dict[str, dict[str, str]] = {
    "fast": {"crap": "--changed", "dry": "--changed"},
    "full": {"crap": "--strict-changed"},
}
# A step that runs a subset of the suite must be visibly narrowed in its receipt.
NARROWABLE_GATES = frozenset({"unit", "coverage", "acceptance"})

OUTPUT_HEAD_CHARS = 1_048_576
OUTPUT_TAIL_CHARS = 1_048_576
TRUNCATION_MARKER = "\n... (gate output truncated) ...\n"

WALK_SKIP_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "node_modules",
        "vendor",
        "target",
        "dist",
        "build",
        "out",
        "coverage",
        ".metrics",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".hypothesis",
        "__pycache__",
    }
)

GIT_TIMEOUT_SECONDS = 60

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_TEST_NAME_RE = re.compile(r"^(test_.*\.py|.*_test\.py|conftest\.py)$")


# ---------------------------------------------------------------------------
# admission tiers and gate names
# ---------------------------------------------------------------------------


def gate_tier(gate_name: str) -> str:
    """Classify a gate into its admission tier.

    Known cheap gates are ``fast``; everything else — known expensive gates and
    any unknown or native gate name — is ``heavy``.
    """
    if gate_name in FAST_TIER_GATES:
        return slots.TIER_FAST
    if gate_name in HEAVY_TIER_GATES:
        return slots.TIER_HEAVY
    return slots.TIER_HEAVY


def gate_names(gates: dict) -> list[str]:
    """Every runnable gate name: resolved leaves plus the composite gates."""
    return sorted({*gates, *COMPOSITE_STEPS})


def is_composite(gate_name: str) -> bool:
    """True when *gate_name* expands into an ordered list of other gates."""
    return gate_name in COMPOSITE_STEPS


# ---------------------------------------------------------------------------
# config plumbing (unchanged behaviour)
# ---------------------------------------------------------------------------


def _wb_id() -> str:
    return os.environ.get("SWARM_WB", "").strip()


def _wb_active() -> bool:
    return bool(_wb_id() or os.environ.get("SWARM_ARTIFACTS_DIR", "").strip())


def _expand_str(text: str, project: Path, artifacts: Path, pack: Path) -> str:
    return (
        text.replace(PACK_TOKEN, str(pack))
        .replace(PROJECT_TOKEN, str(project))
        .replace(ARTIFACTS_TOKEN, str(artifacts))
    )


def _expand(
    command: list[str],
    project: Path,
    *,
    artifacts: Path | None = None,
    pack: Path | None = None,
) -> list[str]:
    resolved_pack = pack or PACK
    resolved_artifacts = artifacts or (project / "tmp").resolve()
    return [
        _expand_str(part, project, resolved_artifacts, resolved_pack)
        for part in command
    ]


def _toolchain(entry: dict, config: dict | None) -> dict:
    tc_name = entry.get("toolchain")
    if not tc_name or not config:
        return {}
    toolchains = config.get("toolchains") or {}
    tc = toolchains.get(tc_name)
    return tc if isinstance(tc, dict) else {}


def _extra_args(raw) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, str):
        return shlex.split(raw)
    return [str(item) for item in raw]


def _default_gates(
    project: Path,
    entry: dict,
    *,
    thresholds: dict | None = None,
    config: dict | None = None,
    artifacts: Path | None = None,
) -> dict[str, list[str]]:
    """The Python reference implementation, derived from the project entry."""
    resolved_artifacts = artifacts or packconfig.artifacts_dir(PACK, entry, project)
    thresh = dict(DEFAULT_THRESHOLDS)
    thresh.update(thresholds or ((config or {}).get("thresholds") or {}))
    tc = _toolchain(entry, config)
    python_exe = (
        _expand_str(str(tc["python"]), project, resolved_artifacts, PACK)
        if tc.get("python")
        else sys.executable
    )
    ruff_exe = (
        _expand_str(str(tc["ruff"]), project, resolved_artifacts, PACK)
        if tc.get("ruff")
        else "ruff"
    )
    lint = entry.get("lint_paths", ".")
    unit = entry.get("unit_paths", "tests/unit")
    pytest_cache_args = (
        ["-o", f"cache_dir={resolved_artifacts / '.pytest_cache'}"]
        if _wb_active()
        else []
    )
    gates = {
        "lint": [ruff_exe, "check", lint],
        "format_check": [ruff_exe, "format", "--check", lint],
        "unit": [python_exe, "-m", "pytest", *pytest_cache_args, "-q", unit],
    }
    sources = entry.get("source_roots") or []
    if sources:
        source_args: list[str] = []
        for src in sources:
            source_args.extend(["--source-root", str((project / src).resolve())])
        first_source = (project / sources[0]).resolve()
        baseline_args: list[str] = []
        baseline_rel = entry.get("baseline_file")
        if baseline_rel:
            baseline_path = (project / str(baseline_rel)).resolve()
            if baseline_path.is_file():
                baseline_args = ["--baseline", str(baseline_path)]
        dry_extra = _extra_args(entry.get("dry_args"))
        crap_extra = _extra_args(entry.get("crap_args"))
        # The metrics package is importable through the tools PYTHONPATH this
        # module already exports, so the legacy dryer/crapper shims are gone.
        gates["dry"] = [
            python_exe,
            "-m",
            "metrics.dry",
            "--root",
            str(resolved_artifacts),
            *source_args,
            "--threshold",
            str(thresh["dry"]),
            "--min-lines",
            str(int(thresh["min_lines"])),
            "--min-nodes",
            str(int(thresh["min_nodes"])),
            *baseline_args,
            *dry_extra,
        ]
        gates["crap"] = [
            python_exe,
            "-m",
            "metrics.crap",
            "--root",
            str(resolved_artifacts),
            "--use-existing-coverage",
            *source_args,
            "--threshold",
            str(thresh["crap"]),
            *baseline_args,
            *crap_extra,
        ]
        gates["coverage"] = [
            python_exe,
            "-m",
            "coverage",
            "run",
            "--branch",
            f"--source={first_source}",
            "--data-file",
            str(resolved_artifacts / ".coverage"),
            "-m",
            "pytest",
            *pytest_cache_args,
            "-q",
            unit,
        ]
        gates["lcov"] = [
            python_exe,
            "-m",
            "coverage",
            "lcov",
            "--data-file",
            str(resolved_artifacts / ".coverage"),
            "-o",
            str(resolved_artifacts / "target" / "coverage" / "python" / "lcov.info"),
        ]
    acceptance = entry.get("acceptance_command")
    if acceptance:
        acc_cmd = shlex.split(acceptance)
        if acc_cmd and acc_cmd[0] == "python3":
            acc_cmd[0] = python_exe
        gates["acceptance"] = acc_cmd
    return gates


def resolve(
    project: Path,
    entry: dict,
    *,
    thresholds: dict | None = None,
    config: dict | None = None,
    artifacts: Path | None = None,
) -> dict[str, tuple[list[str], str]]:
    """Every gate as (command, where it came from). Config overrides defaults.

    Only single-command gates appear here; the composite gates are expansions
    over these names and are produced by :func:`plan_gate`.
    """
    defaults = _default_gates(
        project, entry, thresholds=thresholds, config=config, artifacts=artifacts
    )
    gates = {name: (cmd, DEFAULTS_NOTE) for name, cmd in defaults.items()}
    for name, value in (entry.get("gates") or {}).items():
        command = shlex.split(value) if isinstance(value, str) else list(value)
        gates[name] = (command, "config/pack.gates")
    return gates


# ---------------------------------------------------------------------------
# pytest -n / parallel coverage
# ---------------------------------------------------------------------------

_XDIST_AVAILABLE: bool | None = None


def _xdist_available() -> bool:
    """Is the ``pytest-xdist`` plugin importable? Probed once, then cached."""
    global _XDIST_AVAILABLE
    if _XDIST_AVAILABLE is None:
        try:
            _XDIST_AVAILABLE = importlib.util.find_spec("xdist") is not None
        except (ImportError, ValueError):  # pragma: no cover - broken install
            _XDIST_AVAILABLE = False
    return _XDIST_AVAILABLE


def _reset_xdist_probe() -> None:
    """Forget the cached probe (tests and long-lived processes)."""
    global _XDIST_AVAILABLE
    _XDIST_AVAILABLE = None


def _positive_int(raw) -> int | None:
    """``raw`` as a positive int, or ``None`` when it is not one."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, str):
        text = raw.strip()
        if not text.lstrip("+").isdigit():
            return None
        raw = int(text)
    if not isinstance(raw, (int, float)):
        return None
    return max(1, int(raw)) if raw >= 1 else None


def _pytest_workers(config: dict | None) -> int:
    """How many pytest workers this agent may use.

    ``SWARM_WORKERS`` (exported per workbench by ``workbench.py``) wins, so a
    workbench created under a different concurrency setting keeps its own
    budget; then ``concurrency.pytest_workers_per_agent``; then single-threaded.
    """
    from_env = _positive_int(os.environ.get("SWARM_WORKERS", ""))
    if from_env is not None:
        return from_env
    concurrency = (config or {}).get("concurrency")
    configured = _positive_int((concurrency or {}).get("pytest_workers_per_agent"))
    return configured if configured is not None else 1


def _pytest_index(command: Sequence[str]) -> int | None:
    """Index of the pytest token in *command* (``python -m pytest``, ``pytest``)."""
    for index, part in enumerate(command):
        if part in ("pytest", "py.test") or part.endswith("/pytest"):
            return index
    return None


def _has_pytest_workers_flag(command: Sequence[str]) -> bool:
    """True when the caller already asked for ``-n`` (any spelling pytest takes)."""
    for part in command:
        if part == "-n" or re.fullmatch(r"-n\d+", part):
            return True
    return False


def inject_pytest_workers(
    command: Sequence[str],
    *,
    workers: int,
    xdist_available: bool | None = None,
) -> list[str]:
    """Add ``-n <workers>`` to a pytest command when that is safe and useful.

    Nothing is injected when the caller already passed ``-n``, when the project
    asks for a single worker, when the command is not pytest, or when ``xdist``
    is not importable — an unavailable plugin must degrade to single-threaded,
    never to a failing gate.
    """
    resolved = list(command)
    available = _xdist_available() if xdist_available is None else bool(xdist_available)
    if not available or int(workers) < 2:
        return resolved
    index = _pytest_index(resolved)
    if index is None or _has_pytest_workers_flag(resolved):
        return resolved
    return [*resolved[: index + 1], "-n", str(int(workers)), *resolved[index + 1 :]]


def _coverage_run_index(command: Sequence[str]) -> int | None:
    """Index of the ``coverage`` token when this command is a ``coverage run``."""
    for index, part in enumerate(command):
        if part in ("coverage", "coverage.py") or part.endswith("/coverage"):
            rest = list(command[index + 1 :])
            if "run" in rest:
                return index
    return None


_NARROWING_FLAGS = ("-k", "--deselect", "--lf", "--last-failed", "--failed-first")


def command_is_narrowed(command: Sequence[str]) -> bool:
    """True when *command* runs a subset of the suite rather than all of it."""
    for part in command:
        if part in _NARROWING_FLAGS or re.fullmatch(r"-k.+", part):
            return True
        if "::" in part:  # an explicit pytest node id
            return True
    return False


def is_parallel_coverage(command: Sequence[str]) -> bool:
    """True when *command* runs pytest through coverage with ``-n`` active."""
    return _coverage_run_index(command) is not None and _has_pytest_workers_flag(
        command
    )


def add_coverage_parallel_mode(command: Sequence[str]) -> list[str]:
    """Add ``--parallel-mode`` to a ``coverage run`` that executes pytest workers.

    Only a genuinely parallel run gets the flag: a serial ``coverage run``
    writes one data file directly and must not leave shards behind for a
    ``coverage combine`` nobody will run.
    """
    resolved = list(command)
    index = _coverage_run_index(resolved)
    if index is None or "--parallel-mode" in resolved:
        return resolved
    if not is_parallel_coverage(resolved):
        return resolved
    run_pos = resolved.index("run", index + 1)
    return [*resolved[: run_pos + 1], "--parallel-mode", *resolved[run_pos + 1 :]]


def coverage_data_file(command: Sequence[str], artifacts: Path) -> Path:
    """The ``.coverage`` data file a coverage command writes or reads.

    Accepts both ``--data-file <path>`` and ``--data-file=<path>``; falls back
    to ``<ARTIFACTS>/.coverage``, the layout every default gate uses.
    """
    for index, part in enumerate(command):
        if part == "--data-file" and index + 1 < len(command):
            return Path(command[index + 1])
        if part.startswith("--data-file="):
            return Path(part.split("=", 1)[1])
    return Path(artifacts) / ".coverage"


def coverage_combine_command(command: Sequence[str], data_file: Path) -> list[str]:
    """Build the ``coverage combine`` that must run before ``coverage lcov``."""
    index = _coverage_run_index(command)
    prefix = (
        list(command[: index + 1])
        if index is not None
        else [
            sys.executable,
            "-m",
            "coverage",
        ]
    )
    return [*prefix, "combine", "--data-file", str(data_file)]


def _inject_wb_pytest_cache(command: list[str], artifacts: Path) -> list[str]:
    if not _wb_active():
        return command
    if any("cache_dir=" in part for part in command):
        return command
    if "pytest" not in command:
        return command
    idx = command.index("pytest")
    cache_arg = f"cache_dir={artifacts / '.pytest_cache'}"
    return [*command[: idx + 1], "-o", cache_arg, *command[idx + 1 :]]


# ---------------------------------------------------------------------------
# smart test selection (pure stdlib, no pytest collection)
# ---------------------------------------------------------------------------


def _norm_rel(raw: str) -> str:
    """Normalise a repo-relative path for comparison (posix, no ``./`` prefix)."""
    text = str(raw).strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    text = re.sub(r"/{2,}", "/", text)
    return text.strip("/")


def _is_test_file_name(name: str) -> bool:
    return bool(_TEST_NAME_RE.match(name))


def _stem_matches(stem: str, test_name: str) -> bool:
    """Does *test_name* name the module *stem*? ``test_mqtt_client`` <- ``mqtt``."""
    tokens = {token.lower() for token in re.split(r"[^A-Za-z0-9]+", test_name) if token}
    return stem.lower() in tokens


def select_unit_targets(
    changed_paths: Sequence[str],
    *,
    unit_root: str = "tests/unit",
    known_test_files: Sequence[str] | None = None,
) -> list[str]:
    """Map git-changed paths onto the narrowest useful pytest targets.

    Pure: the filesystem is supplied as *known_test_files* (every ``*.py``
    under :paramref:`unit_root`, relative to the gate working directory), so
    the mapping is deterministic and testable.

    Three rules, in order, for a changed *source* path such as
    ``app/mqtt/client.py``:

    1. a changed test file inside ``unit_root`` selects itself;
    2. the longest trailing directory chain that names a subtree under
       ``unit_root`` selects **all** tests in that subtree
       (``tests/unit/**/mqtt/**``), so ``app/mqtt/`` and
       ``lib/mqtt/`` both land on the mqtt tests;
    3. otherwise a ``test_*<stem>*.py`` whose name contains the module stem
       selects itself.

    Returns an empty list when no narrow target is trustworthy — the caller
    must then run the full ``unit`` gate.  Deliberate fallbacks: any changed
    ``conftest.py`` (it can affect every test), and any change that matches
    none of the three rules.
    """
    root = _norm_rel(unit_root)
    root_prefix = f"{root}/" if root else ""
    index = [_norm_rel(str(item)) for item in (known_test_files or [])]
    index = [item for item in index if item]
    if root_prefix:
        index = [item for item in index if item.startswith(root_prefix)]
    if not index:
        return []

    selected: set[str] = set()
    for raw in changed_paths:
        rel = _norm_rel(str(raw))
        if not rel:
            continue
        name = rel.rsplit("/", 1)[-1]
        if name == "conftest.py":
            # A conftest can change collection or fixtures for the whole suite.
            return []
        if _is_test_file_name(name):
            if not root_prefix or rel.startswith(root_prefix):
                selected.add(rel)
            continue

        directories = rel.split("/")[:-1]
        # Every contiguous slice of the changed path, longest (most specific)
        # first, so `app/audio/output/speaker.py` can reach `tests/unit/audio`
        # even though no `output` directory exists under the unit root.
        chains: list[str] = []
        for size in range(len(directories), 0, -1):
            for start in range(len(directories) - size + 1):
                chain = "/".join(directories[start : start + size])
                if chain not in chains:
                    chains.append(chain)
        matched = ""
        for chain in chains:
            if any(f"/{chain}/" in f"/{item}" for item in index):
                matched = chain
                break
        if matched:
            # All tests in that subtree, as a directory target pytest collects.
            selected.add(f"{root_prefix}{matched}")
            continue

        stem = Path(rel).stem
        if stem:
            selected.update(
                item for item in index if _stem_matches(stem, item.rsplit("/", 1)[-1])
            )

    return sorted(item for item in selected if item)


def narrow_unit_command(
    command: Sequence[str], unit_root: str, targets: Sequence[str]
) -> list[str]:
    """Replace the trailing unit-root argument with the narrow targets."""
    root = _norm_rel(unit_root)
    resolved = list(command)
    while resolved:
        tail = _norm_rel(resolved[-1])
        if tail and (tail == root or tail.endswith(f"/{root}")):
            resolved.pop()
            continue
        break
    return [*resolved, *[str(target) for target in targets]]


def _git(workdir: Path, *args: str) -> bytes | None:
    """Run git in *workdir*; ``None`` when git is unavailable or unhappy."""
    try:
        completed = subprocess.run(
            ["git", "-C", os.fspath(workdir), *args],
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout


def git_toplevel(workdir: Path) -> Path | None:
    """The repository root of *workdir*, or ``None`` when it is not a checkout."""
    raw = _git(workdir, "rev-parse", "--show-toplevel")
    if not raw:
        return None
    text = os.fsdecode(raw).strip()
    return Path(text).resolve() if text else None


class ChangedPaths:
    """Git-changed paths relative to the gate working directory.

    A plain class rather than a dataclass on purpose: contract tests load this
    module with ``spec_from_file_location`` and never register it in
    ``sys.modules``, which defeats ``dataclasses``' annotation resolution.
    """

    __slots__ = ("outside", "paths")

    def __init__(self, paths: Sequence[str] = (), outside: int = 0) -> None:
        self.paths = list(paths)
        #: Changed paths outside the working directory; they force a fallback.
        self.outside = int(outside)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, ChangedPaths):
            return NotImplemented
        return self.paths == other.paths and self.outside == other.outside

    def __repr__(self) -> str:
        return f"ChangedPaths(paths={self.paths!r}, outside={self.outside!r})"


def changed_paths(workdir: Path) -> ChangedPaths:
    """Collect added/modified/untracked paths, relative to *workdir*."""
    workdir = Path(workdir).resolve()
    toplevel = git_toplevel(workdir)
    # `-uall` expands untracked directories, so a new `tests/unit/pkg/` is
    # reported as files instead of one opaque `pkg/` entry.
    raw = _git(workdir, "status", "--porcelain", "-z", "-uall")
    if toplevel is None or raw is None:
        return ChangedPaths()
    try:
        prefix = workdir.relative_to(toplevel).as_posix()
    except ValueError:
        return ChangedPaths()
    prefix = "" if prefix == "." else f"{prefix}/"

    fields = os.fsdecode(raw).split("\0")
    found: set[str] = set()
    outside = 0
    index = 0
    while index < len(fields):
        entry = fields[index]
        index += 1
        if len(entry) < 4:
            continue
        status, path = entry[:2], entry[3:]
        if "R" in status or "C" in status:
            # A rename/copy emits the new path, then the old path as its own
            # NUL-terminated field; skip that field so it is not misread.
            index += 1
        path = _norm_rel(path)
        if not path:
            continue
        if prefix and not path.startswith(prefix):
            outside += 1
            continue
        found.add(path[len(prefix) :] if prefix else path)
    return ChangedPaths(paths=sorted(found), outside=outside)


def git_changed_paths(workdir: Path) -> list[str]:
    """Convenience wrapper: the workdir-relative changed paths only."""
    return changed_paths(workdir).paths


def unit_test_index(workdir: Path, unit_root: str) -> list[str]:
    """Every ``*.py`` under ``workdir/unit_root``, relative to ``workdir``."""
    root = Path(workdir) / _norm_rel(unit_root)
    if not root.is_dir():
        return []
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(name for name in dirnames if name not in WALK_SKIP_DIRS)
        for name in sorted(filenames):
            if name.endswith(".py"):
                found.append((Path(dirpath) / name).relative_to(workdir).as_posix())
    return sorted(found)


# ---------------------------------------------------------------------------
# tree hash (tamper-proof receipts)
# ---------------------------------------------------------------------------


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _untracked_files(root: Path) -> list[str] | None:
    """Untracked, non-ignored paths relative to the repository root."""
    raw = _git(root, "ls-files", "--others", "--exclude-standard", "-z")
    if raw is None:
        return None
    return sorted(
        _norm_rel(entry) for entry in os.fsdecode(raw).split("\0") if entry.strip()
    )


def _hash_file(path: Path) -> str:
    try:
        if not path.is_file():
            return _sha256(b"")
        return _sha256(path.read_bytes())
    except OSError:  # pragma: no cover - racing delete / unreadable
        return _sha256(b"")


def _content_tree_hash(root: Path) -> str:
    """Non-git fallback: hash every relevant file's path and content."""
    lines: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(name for name in dirnames if name not in WALK_SKIP_DIRS)
        for name in sorted(filenames):
            candidate = Path(dirpath) / name
            try:
                rel = candidate.relative_to(root).as_posix()
            except ValueError:  # pragma: no cover - defensive
                rel = candidate.as_posix()
            lines.append(f"{rel}:{_hash_file(candidate)}")
    return _sha256("\n".join(lines).encode())


def compute_tree_hash(tree: Path) -> str:
    """SHA-256 fingerprint of a working tree's *content state*.

    Covers ``git rev-parse HEAD``, the full ``git diff`` and ``git diff
    --cached``, and the sorted hashes of untracked files.  Two receipts with the
    same ``tree_hash`` describe the same code; a later edit invalidates every
    receipt written before it, which is what makes a stale receipt detectable.

    Never raises: a missing directory, a broken git call or a non-git tree all
    degrade to a content hash of the files present, so receipts keep working in
    a plain directory.
    """
    given = Path(tree)
    if not given.is_dir():
        return _sha256(b"missing:" + os.fsencode(os.fspath(given)))

    # Hash the repository root, not the subdirectory: a gate that runs in
    # `<worktree>/control-server` and one that runs in `<worktree>` must produce
    # the same digest, or a reader could never compare two receipts.
    root = git_toplevel(given) or given

    head_raw = _git(root, "rev-parse", "HEAD")
    diff = _git(root, "diff")
    staged = _git(root, "diff", "--cached")
    untracked = _untracked_files(root)
    if head_raw is None and diff is None and staged is None and untracked is None:
        return _content_tree_hash(given)

    head = os.fsdecode(head_raw).strip() if head_raw else "none"
    lines = [
        f"head:{head}",
        f"tracked:{_sha256((diff or b'') + (staged or b''))}",
    ]
    for rel in untracked or []:
        lines.append(f"untracked:{rel}:{_hash_file(root / rel)}")
    return _sha256(("\n".join(lines) + "\n").encode())


#: The plan names this recipe with a leading underscore; keep both spellings.
_compute_tree_hash = compute_tree_hash


# ---------------------------------------------------------------------------
# worktree-aware working directory
# ---------------------------------------------------------------------------


def workbench_meta(pack: Path, wb_id: str) -> dict:
    """Read ``<PACK>/tmp/wb/<id>/meta.json``; ``{}`` when absent or unreadable."""
    if not wb_id or "/" in wb_id or "\\" in wb_id or wb_id in {".", ".."}:
        return {}
    meta_path = Path(pack) / "tmp" / "wb" / wb_id / "meta.json"
    try:
        loaded = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def active_worktree(pack: Path) -> Path | None:
    """``worktree_path`` from the active workbench's metadata, when it exists."""
    raw = str(workbench_meta(pack, _wb_id()).get("worktree_path") or "").strip()
    if not raw:
        return None
    candidate = Path(raw).expanduser()
    return candidate.resolve() if candidate.is_dir() else None


def rebase_project(project: Path, worktree: Path | None) -> Path:
    """Re-root *project* inside *worktree* when a workbench worktree is active.

    ``<PROJECT>`` and ``gates_cwd`` must resolve inside the worktree, never to
    the main checkout, or a worktree gate would lint and test the wrong tree.
    """
    if worktree is None:
        return Path(project)
    return Path(worktree)


def resolve_workdir(pack: Path, project: Path, entry: dict) -> Path:
    """The directory gates run in: the active worktree when there is one.

    ``SWARM_WB`` plus a usable ``worktree_path`` in the workbench metadata wins;
    otherwise the historical ``project / gates_cwd`` is returned unchanged.
    """
    gates_cwd = str(entry.get("gates_cwd") or ".")
    base = rebase_project(Path(project), active_worktree(pack))
    return (base / gates_cwd).resolve()


# ---------------------------------------------------------------------------
# timeouts and diagnostics
# ---------------------------------------------------------------------------


def gate_timeouts(config: dict | None) -> dict[str, int]:
    """``gate_timeouts`` with the schema defaults filled in."""
    resolved = dict(DEFAULT_GATE_TIMEOUTS)
    raw = (config or {}).get("gate_timeouts")
    if isinstance(raw, dict):
        for tier in resolved:
            value = raw.get(tier)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            if value >= 1:
                resolved[tier] = int(value)
    return resolved


def timeout_for(ctx: GateContext, tier: str) -> int:
    """The hard subprocess timeout, in seconds, for a gate tier."""
    return max(1, int(ctx.timeouts.get(tier, DEFAULT_GATE_TIMEOUTS["heavy"])))


def _one_line(text: str, limit: int = 240) -> str:
    collapsed = re.sub(r"\s+", " ", _ANSI_RE.sub("", text)).strip()
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1] + "…"


_ERROR_HINTS = (
    "error",
    "failed",
    "failure",
    "traceback",
    "exception",
    "assert",
    "no such file",
    "command not found",
    "not found",
    "denied",
    "exceeded",
    "violation",
    "cannot",
    "undefined",
    "fatal",
    "missing",
)


def summarize_cause(
    *,
    timed_out: bool = False,
    timeout_seconds: float | None = None,
    exit_code: int = 0,
    stdout_text: str = "",
    stderr_text: str = "",
) -> str:
    """One actionable line naming why a gate failed."""
    if timed_out:
        return f"timed out after {float(timeout_seconds or 0):g}s (killed by the gate runner)"
    if exit_code == EXIT_NOT_FOUND:
        return "the gate command could not be started: executable not found"
    for stream in (stderr_text, stdout_text):
        lines = [_one_line(line) for line in (stream or "").splitlines()]
        lines = [line for line in lines if line]
        for line in reversed(lines):
            lowered = line.lower()
            if any(hint in lowered for hint in _ERROR_HINTS):
                return line
        if lines:
            return lines[-1]
    return f"the gate command exited {exit_code} without printing a cause"


_GATE_NEXT_STEPS = {
    "lint": "fix the reported lint violations (auto-fix many with `ruff check --fix .`)",
    "format_check": "apply the formatter (`ruff format .`), then re-run",
    "unit": "fix the failing test or the code it pins; re-run one test with "
    "`python3 tools/gate.py unit -- <node-id>`",
    "property": "fix the invariant or shrink the failing example, then re-run",
    "coverage": "fix the tests failing under coverage, then re-run",
    "lcov": "make the coverage pass succeed first, then re-run `lcov`",
    "crap": "reduce complexity or raise coverage; ratchet deliberately with "
    "`--write-baseline <path>`",
    "dry": "remove the duplicated block; ratchet deliberately with "
    "`--write-baseline <path>`",
    "acceptance": "fix the acceptance failure, then re-run",
}


def next_action(
    gate_name: str,
    exit_code: int,
    *,
    timed_out: bool = False,
    timeout_seconds: float | None = None,
    tier: str = slots.TIER_FAST,
    step_gate: str = "",
    command: Sequence[str] = (),
    cause: str = "",
) -> str:
    """One actionable next command or fix hint for a failing gate."""
    if timed_out:
        return (
            f"raise gate_timeouts.{tier} in config/pack.local.json "
            f"(currently {float(timeout_seconds or 0):g}s) or narrow the run: "
            f"{_one_line(' '.join(command), 160)}"
        )
    if exit_code == EXIT_NOT_FOUND:
        return (
            "install the missing executable or fix the project toolchain config; "
            "`python3 tools/doctor.py` lists what is unavailable"
        )
    lowered = cause.lower()
    if "coverage" in lowered and "missing" in lowered:
        return (
            "run `python3 tools/gate.py full` first (or `coverage` then `lcov`): "
            "`crap` scores against the LCOV data those gates write"
        )
    target = step_gate or gate_name
    hint = _GATE_NEXT_STEPS.get(target, "fix the cause above")
    if is_composite(gate_name) and step_gate:
        return f"{hint}; re-run the failing step: python3 tools/gate.py {step_gate}"
    return f"{hint}; then re-run: python3 tools/gate.py {target}"


def format_failure_header(
    *,
    gate_name: str,
    exit_code: int,
    duration_seconds: float,
    workdir: Path | str,
    cause: str,
    next_step: str,
) -> str:
    """The three-line agent-first failure header printed to stderr."""
    return (
        f"ERROR [gate={gate_name}] exit={exit_code} "
        f"duration={duration_seconds:.2f}s workdir={workdir}\n"
        f"CAUSE: {_one_line(cause)}\n"
        f"NEXT: {_one_line(next_step)}\n"
    )


# ---------------------------------------------------------------------------
# receipts
# ---------------------------------------------------------------------------


def _write_receipt(
    receipt_path: Path,
    *,
    project_name: str,
    gate_name: str,
    command: list[str],
    exit_code: int,
    duration_seconds: float,
    tree_hash: str = "",
    narrowed: bool = False,
    timed_out: bool = False,
    workdir: str = "",
    steps: list[dict] | None = None,
    alias_of: str = "",
) -> None:
    """Write one content-addressed receipt.

    Keys: ``gate``, ``project``, ``command``, ``exit_code``,
    ``duration_seconds``, ``timestamp`` (all pre-existing) plus ``tree_hash``,
    ``narrowed``, ``timed_out``, ``workdir`` and, for composite runs or aliases,
    ``steps`` and ``alias_of``.
    """
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "gate": gate_name,
        "project": project_name,
        "command": command,
        "exit_code": exit_code,
        "duration_seconds": round(duration_seconds, 4),
        "timestamp": datetime.datetime.now(datetime.UTC).isoformat(),
        "tree_hash": tree_hash,
        "narrowed": bool(narrowed),
        "timed_out": bool(timed_out),
        "workdir": workdir,
    }
    if steps:
        payload["steps"] = steps
    if alias_of:
        payload["alias_of"] = alias_of
    receipt_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# planning
# ---------------------------------------------------------------------------


class PlannedStep:
    """One bound-for-execution subprocess and the receipts it owns.

    A plain class, not a dataclass: see :class:`ChangedPaths` for why.
    """

    __slots__ = (
        "auxiliary",
        "command",
        "gate",
        "narrowed",
        "origin",
        "receipt_names",
        "tier",
    )

    def __init__(
        self,
        gate: str,
        command: Sequence[str],
        tier: str,
        *,
        narrowed: bool = False,
        origin: str = DEFAULTS_NOTE,
        receipt_names: Sequence[tuple[str, str]] = (),
        auxiliary: bool = False,
    ) -> None:
        self.gate = gate
        self.command = list(command)
        self.tier = tier
        self.narrowed = bool(narrowed)
        self.origin = origin
        #: ``(receipt gate name, alias_of)`` pairs written when this step runs.
        self.receipt_names = tuple(tuple(pair) for pair in receipt_names)
        #: Auxiliary steps (e.g. ``coverage combine``) own no receipt of their own.
        self.auxiliary = bool(auxiliary)

    def __repr__(self) -> str:
        return (
            f"PlannedStep(gate={self.gate!r}, tier={self.tier!r}, "
            f"narrowed={self.narrowed!r}, command={self.command!r})"
        )


class GateContext:
    """Everything one ``gate.py`` invocation needs, resolved once."""

    __slots__ = (
        "artifacts",
        "checkout",
        "config",
        "dry_run",
        "entry",
        "env",
        "gates",
        "limits",
        "pack",
        "passthrough",
        "project",
        "project_name",
        "receipt_file",
        "timeouts",
        "want_receipt",
        "workdir",
        "workers",
        "xdist",
    )

    def __init__(
        self,
        *,
        pack: Path,
        project_name: str,
        project: Path,
        checkout: Path | None = None,
        entry: dict,
        config: dict,
        artifacts: Path,
        workdir: Path,
        env: dict,
        gates: dict,
        passthrough: Sequence[str] = (),
        dry_run: bool = False,
        want_receipt: bool = False,
        receipt_file: str = "",
        workers: int = 1,
        xdist: bool = False,
        limits: dict | None = None,
        timeouts: dict | None = None,
    ) -> None:
        self.pack = pack
        self.project_name = project_name
        #: The configured checkout; ``project`` is the worktree when one is active.
        self.checkout = Path(checkout) if checkout is not None else project
        self.project = project
        self.entry = entry
        self.config = config
        self.artifacts = artifacts
        self.workdir = workdir
        self.env = env
        self.gates = gates
        self.passthrough = list(passthrough)
        self.dry_run = dry_run
        self.want_receipt = want_receipt
        self.receipt_file = receipt_file
        self.workers = workers
        self.xdist = xdist
        self.limits = dict(limits or {})
        self.timeouts = dict(timeouts or {})


def _environment(
    name: str,
    entry: dict,
    project: Path,
    *,
    config: dict | None = None,
    artifacts: Path | None = None,
) -> dict[str, str]:
    resolved_artifacts = artifacts or packconfig.artifacts_dir(PACK, entry, project)
    environment = dict(os.environ)
    environment["PACK_PROJECT"] = name
    environment["SWARM_ARTIFACTS_DIR"] = str(resolved_artifacts)
    environment.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    environment.setdefault(
        "RUFF_CACHE_DIR", str((resolved_artifacts / ".ruff_cache").resolve())
    )
    extra_py = [
        str(PACK / "tools"),
        str(PACK / "tools" / "shared"),
        str(PACK / "tools" / "refactorer"),
    ]
    existing_py = environment.get("PYTHONPATH", "")
    environment["PYTHONPATH"] = (
        os.pathsep.join([*extra_py, existing_py])
        if existing_py
        else os.pathsep.join(extra_py)
    )
    tc = _toolchain(entry, config)
    extra_path = tc.get("extra_path")
    if extra_path:
        raw_paths = [extra_path] if isinstance(extra_path, str) else list(extra_path)
        expanded_paths = [
            _expand_str(str(p), project, resolved_artifacts, PACK) for p in raw_paths
        ]
        existing_path = environment.get("PATH", "")
        environment["PATH"] = (
            os.pathsep.join([*expanded_paths, existing_path])
            if existing_path
            else os.pathsep.join(expanded_paths)
        )
    if tc.get("cxx"):
        environment["CXX"] = _expand_str(
            str(tc["cxx"]), project, resolved_artifacts, PACK
        )
    if tc.get("cmake"):
        environment["CMAKE"] = _expand_str(
            str(tc["cmake"]), project, resolved_artifacts, PACK
        )
    if tc.get("uv_cache") and "UV_CACHE_DIR" not in environment:
        environment["UV_CACHE_DIR"] = _expand_str(
            str(tc["uv_cache"]), project, resolved_artifacts, PACK
        )
    for key, value in (entry.get("gate_env") or {}).items():
        environment[key] = _expand_str(str(value), project, resolved_artifacts, PACK)
    if not environment.get("UV_CACHE_DIR") and not _home_cache_writable():
        environment["UV_CACHE_DIR"] = str(PACK / "tmp" / "uvcache")
    return environment


def _home_cache_writable() -> bool:
    uv_cache = Path.home() / ".cache" / "uv"
    probe = uv_cache if uv_cache.exists() else Path.home() / ".cache"
    return probe.exists() and os.access(probe, os.W_OK)


def make_context(
    pack: Path,
    project_name: str,
    entry: dict,
    config: dict,
    *,
    project: Path | None = None,
    artifacts: Path | None = None,
    workdir: Path | None = None,
    env: dict | None = None,
    gates: dict | None = None,
    passthrough: Sequence[str] = (),
    dry_run: bool = False,
    want_receipt: bool = False,
    receipt_file: str = "",
) -> GateContext:
    """Resolve one run into a :class:`GateContext` (no side effects).

    ``project`` is the *configured* checkout.  The worktree rebase is applied
    here, so every caller — CLI and test — gets the same rule: inside a
    workbench worktree the gates run against the worktree, never the checkout.
    """
    resolved_checkout = (
        Path(project)
        if project is not None
        else (Path(pack) / str(entry["project_root"])).resolve()
    )
    # `<PROJECT>` must name the worktree, never the main checkout: a gate that
    # expands to the checkout would lint/test the wrong tree and quietly report
    # on code the agent never touched.
    resolved_project = rebase_project(resolved_checkout, active_worktree(Path(pack)))
    resolved_artifacts = (
        Path(artifacts)
        if artifacts is not None
        else packconfig.artifacts_dir(Path(pack), entry, resolved_project)
    )
    resolved_workdir = (
        Path(workdir)
        if workdir is not None
        else resolve_workdir(
            Path(pack),
            resolved_checkout,
            entry,
        )
    )
    resolved_gates = (
        gates
        if gates is not None
        else resolve(
            resolved_project, entry, config=config, artifacts=resolved_artifacts
        )
    )
    resolved_env = (
        env
        if env is not None
        else _environment(
            project_name,
            entry,
            resolved_project,
            config=config,
            artifacts=resolved_artifacts,
        )
    )
    return GateContext(
        pack=Path(pack),
        project_name=project_name,
        checkout=resolved_checkout,
        project=resolved_project,
        entry=entry,
        config=config,
        artifacts=resolved_artifacts,
        workdir=resolved_workdir,
        env=resolved_env,
        gates=resolved_gates,
        passthrough=list(passthrough),
        dry_run=dry_run,
        want_receipt=want_receipt,
        receipt_file=receipt_file,
        workers=_pytest_workers(config),
        xdist=_xdist_available(),
        limits=slots.limits_from_config(config),
        timeouts=gate_timeouts(config),
    )


def _prepare_command(
    ctx: GateContext,
    command: Sequence[str],
    *,
    passthrough: Sequence[str] = (),
) -> list[str]:
    """Expand tokens and inject the pytest/coverage safety nets."""
    prepared = _expand(
        list(command), ctx.project, artifacts=ctx.artifacts, pack=ctx.pack
    )
    prepared = _inject_wb_pytest_cache(prepared, ctx.artifacts)
    prepared = inject_pytest_workers(
        prepared, workers=ctx.workers, xdist_available=ctx.xdist
    )
    if is_parallel_coverage(prepared):
        prepared = add_coverage_parallel_mode(prepared)
    if passthrough:
        prepared = [*prepared, *passthrough]
    return prepared


def _steps_for_gate(
    ctx: GateContext,
    gate_name: str,
    command: list[str],
    *,
    narrowed: bool,
    origin: str,
    receipt_names: tuple[tuple[str, str], ...],
) -> list[PlannedStep]:
    """One gate's steps: its command, plus ``coverage combine`` when parallel."""
    tier = gate_tier(gate_name)
    steps = [
        PlannedStep(
            gate=gate_name,
            command=command,
            tier=tier,
            narrowed=narrowed,
            origin=origin,
            receipt_names=receipt_names,
        )
    ]
    if is_parallel_coverage(command):
        steps.append(
            PlannedStep(
                gate=gate_name,
                command=coverage_combine_command(
                    command, coverage_data_file(command, ctx.artifacts)
                ),
                tier=tier,
                narrowed=narrowed,
                origin=GENERATED_NOTE,
                receipt_names=(),
                auxiliary=True,
            )
        )
    return steps


def unit_root_candidates(entry: dict, workdir: Path) -> list[str]:
    """Plausible spellings of the unit suite, relative to *workdir*.

    ``unit_paths`` is written relative to the project root, but gates run in
    ``gates_cwd``; a multi-service project therefore says ``svc/tests/unit``
    while its pytest command says ``tests/unit``. Both are tried.
    """
    raw = str(entry.get("unit_paths") or "tests/unit").strip()
    candidates: list[str] = []

    def _add(value: str) -> None:
        normalised = _norm_rel(value)
        if normalised and normalised not in candidates:
            candidates.append(normalised)

    if os.path.isabs(raw):
        try:
            _add(Path(raw).resolve().relative_to(Path(workdir).resolve()).as_posix())
        except ValueError:
            pass
    else:
        _add(raw)
    gates_cwd = _norm_rel(str(entry.get("gates_cwd") or "."))
    if gates_cwd and gates_cwd != ".":
        for candidate in tuple(candidates):
            if candidate.startswith(f"{gates_cwd}/"):
                _add(candidate[len(gates_cwd) + 1 :])
    _add("tests/unit")
    return candidates


def resolve_unit_root(entry: dict, workdir: Path, command: Sequence[str] = ()) -> str:
    """The unit root *as the gate command spells it*, relative to *workdir*."""
    candidates = unit_root_candidates(entry, workdir)
    existing = [
        candidate for candidate in candidates if (Path(workdir) / candidate).is_dir()
    ]
    pool = existing or candidates
    for candidate in pool:
        if candidate in command:
            return candidate
    for candidate in pool:
        if any(str(part).endswith(f"/{candidate}") for part in command):
            return candidate
    return pool[0] if pool else "tests/unit"


def coverage_covers_unit(command: Sequence[str], unit_root: str) -> bool:
    """Does this coverage command run the project's unit suite?

    Only then may its receipt stand in for ``unit``: a coverage pass that tests
    something narrower (or something else entirely) must not make a downstream
    believe the unit gate ran.
    """
    root = _norm_rel(unit_root)
    if not root:
        return False
    for part in command:
        candidate = _norm_rel(part)
        if candidate and (candidate == root or candidate.endswith(f"/{root}")):
            return True
    return False


def _apply_unit_selection(
    ctx: GateContext, command: Sequence[str]
) -> tuple[list[str], bool]:
    """Narrow ``unit`` to the tests plausibly covering the changed paths."""
    if _pytest_index(command) is None:
        # A gate that is not pytest (a shell runner, a bespoke harness) has no
        # target list to rewrite: run it whole rather than guess.
        return list(command), False
    unit_root = resolve_unit_root(ctx.entry, ctx.workdir, command)
    changes = changed_paths(ctx.workdir)
    if changes.outside:
        # A change outside the gate's working directory can affect anything.
        return list(command), False
    targets = select_unit_targets(
        changes.paths,
        unit_root=unit_root,
        known_test_files=unit_test_index(ctx.workdir, unit_root),
    )
    if not targets:
        return list(command), False
    return narrow_unit_command(command, unit_root, targets), True


def plan_gate(ctx: GateContext, gate_name: str) -> list[PlannedStep]:
    """Expand *gate_name* into the ordered subprocesses it will run."""
    if gate_name in COMPOSITE_STEPS:
        steps: list[PlannedStep] = []
        for sub_gate in COMPOSITE_STEPS[gate_name]:
            if sub_gate not in ctx.gates:
                continue
            capability = disabled_capability(ctx, sub_gate)
            if capability:
                # No command, no receipt: a skipped check must never look passed.
                print(
                    f"gate: skipping {sub_gate!r} in composite {gate_name!r}: "
                    f"capability {capability!r} is disabled for project "
                    f"{ctx.project_name}",
                    file=sys.stderr,
                )
                continue
            command, origin = ctx.gates[sub_gate]
            command = list(command)
            modifier = COMPOSITE_MODIFIERS.get(gate_name, {}).get(sub_gate)
            if modifier and modifier not in command:
                command = [*command, modifier]
            narrowed = False
            receipt_names: tuple[tuple[str, str], ...] = ((sub_gate, ""),)
            if sub_gate == "unit" and gate_name == "fast":
                command, narrowed = _apply_unit_selection(ctx, command)
            prepared = _prepare_command(ctx, command)
            narrowed = narrowed or command_is_narrowed(prepared)
            if (
                sub_gate == "coverage"
                and gate_name == "full"
                and not narrowed
                and coverage_covers_unit(
                    prepared, resolve_unit_root(ctx.entry, ctx.workdir, prepared)
                )
            ):
                # One pytest pass satisfies both gates: never run it twice.
                receipt_names = ((sub_gate, ""), ("unit", sub_gate))
            steps.extend(
                _steps_for_gate(
                    ctx,
                    sub_gate,
                    prepared,
                    narrowed=narrowed,
                    origin=origin,
                    receipt_names=receipt_names,
                )
            )
        return steps

    command, origin = ctx.gates[gate_name]
    prepared = _prepare_command(ctx, command, passthrough=ctx.passthrough)
    narrowed = bool(ctx.passthrough) or command_is_narrowed(prepared)
    return _steps_for_gate(
        ctx,
        gate_name,
        prepared,
        narrowed=narrowed,
        origin=origin,
        receipt_names=((gate_name, ""),),
    )


# ---------------------------------------------------------------------------
# execution
# ---------------------------------------------------------------------------


def _read_text(handle) -> str:
    """Read a spool file, keeping the head and the tail of very long output."""
    try:
        handle.seek(0, os.SEEK_END)
        size = handle.tell()
        budget = OUTPUT_HEAD_CHARS + OUTPUT_TAIL_CHARS
        if size <= budget:
            handle.seek(0)
            raw = handle.read()
            text = (
                raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
            )
            return text
        handle.seek(0)
        head = handle.read(OUTPUT_HEAD_CHARS)
        handle.seek(size - OUTPUT_TAIL_CHARS)
        tail = handle.read(OUTPUT_TAIL_CHARS)
    except OSError:  # pragma: no cover - spool file vanished
        return ""

    def _decode(chunk) -> str:
        return (
            chunk.decode("utf-8", "replace") if isinstance(chunk, bytes) else str(chunk)
        )

    return _decode(head) + TRUNCATION_MARKER + _decode(tail)


def run_command(
    command: Sequence[str],
    workdir: Path,
    env: dict[str, str],
    timeout_seconds: float | None,
) -> tuple[int, bool, str, str]:
    """Run one subprocess with a hard timeout; return (code, timed_out, out, err).

    Output is spooled to temporary files so a hung gate can still be inspected
    and a chatty gate cannot exhaust memory, then replayed by the caller.
    """
    with tempfile.TemporaryFile() as out_handle, tempfile.TemporaryFile() as err_handle:
        try:
            completed = subprocess.run(
                list(command),
                cwd=workdir,
                env=env,
                stdout=out_handle,
                stderr=err_handle,
                timeout=timeout_seconds,
                check=False,
            )
            code, timed_out = completed.returncode, False
        except subprocess.TimeoutExpired:
            code, timed_out = EXIT_TIMEOUT, True
        except FileNotFoundError as error:
            code, timed_out = EXIT_NOT_FOUND, False
            err_handle.seek(0, os.SEEK_END)
            err_handle.write(f"gate: cannot start {command[0]!r}: {error}\n".encode())
        except (PermissionError, NotADirectoryError) as error:
            code, timed_out = EXIT_NOT_EXECUTABLE, False
            err_handle.seek(0, os.SEEK_END)
            err_handle.write(f"gate: cannot start {command[0]!r}: {error}\n".encode())
        return code, timed_out, _read_text(out_handle), _read_text(err_handle)


def _replay(stdout_text: str, stderr_text: str) -> None:
    if stdout_text:
        sys.stdout.write(stdout_text)
        sys.stdout.flush()
    if stderr_text:
        sys.stderr.write(stderr_text)
        sys.stderr.flush()


def receipt_path(ctx: GateContext, gate_name: str, requested: str) -> Path:
    """Where one gate's receipt goes (``--receipt-file`` wins for the request)."""
    if ctx.receipt_file and gate_name == requested:
        return Path(ctx.receipt_file).expanduser().resolve()
    return ctx.artifacts / "receipts" / f"{gate_name}.json"


def _execute_step(
    ctx: GateContext, step: PlannedStep
) -> tuple[int, bool, float, str, str]:
    """Run one step inside an admission slot; propagate slot timeouts."""
    timeout_s = timeout_for(ctx, step.tier)
    started = time.monotonic()
    with slots.acquire_slot(
        ctx.pack,
        step.tier,
        max_slots=slots.max_slots_for(step.tier, ctx.limits),
        wait_seconds=ctx.limits["slot_wait_seconds"],
        gate=step.gate,
        wb_id=_wb_id(),
    ):
        code, timed_out, out, err = run_command(
            step.command, ctx.workdir, ctx.env, timeout_s
        )
    return code, timed_out, time.monotonic() - started, out, err


def _write_step_receipts(
    ctx: GateContext,
    requested: str,
    step: PlannedStep,
    *,
    code: int,
    duration_seconds: float,
    timed_out: bool,
    tree_hash: str,
) -> None:
    names = step.receipt_names or ((step.gate, ""),)
    for receipt_gate, alias_of in names:
        if alias_of and code != 0:
            # An alias says "this gate is satisfied". A failed run satisfies
            # nothing, and it must not overwrite the gate's own good receipt.
            continue
        _write_receipt(
            receipt_path(ctx, receipt_gate, requested),
            project_name=ctx.project_name,
            gate_name=receipt_gate,
            command=step.command,
            exit_code=code,
            duration_seconds=duration_seconds,
            tree_hash=tree_hash,
            narrowed=step.narrowed,
            timed_out=timed_out,
            workdir=str(ctx.workdir),
            alias_of=alias_of,
        )


def run_gate(ctx: GateContext, gate_name: str) -> int:
    """Plan, execute, and receipt one gate. Returns its exit code."""
    steps = plan_gate(ctx, gate_name)
    if not steps:
        print(
            f"gate: no runnable steps for gate {gate_name!r}; "
            f"known: {', '.join(sorted(ctx.gates))}",
            file=sys.stderr,
        )
        return EXIT_USAGE

    # Announce the plan once, before anything can scroll it away. `--dry-run`
    # stops here; a real run continues into the validation + execution below.
    for step in steps:
        print(
            f"gate={gate_name} step={step.gate} tier={step.tier} "
            f"origin={step.origin} narrowed={step.narrowed} cwd={ctx.workdir}\n"
            f"command: {' '.join(step.command)}",
            file=sys.stderr,
        )
    if ctx.dry_run:
        return 0

    if not ctx.workdir.is_dir():
        print(f"gate: gate working directory not found: {ctx.workdir}", file=sys.stderr)
        return EXIT_USAGE

    ctx.artifacts.mkdir(parents=True, exist_ok=True)
    if ctx.env.get("UV_CACHE_DIR"):
        Path(ctx.env["UV_CACHE_DIR"]).mkdir(parents=True, exist_ok=True)

    tree_hash = compute_tree_hash(ctx.workdir)
    started = time.monotonic()
    records: list[dict] = []
    exit_code = 0
    timed_out = False
    failing_step: PlannedStep | None = None
    failing_cause = ""

    for step in steps:
        try:
            code, step_timed_out, duration, out, err = _execute_step(ctx, step)
        except slots.SlotTimeoutError as error:
            print(f"gate: {error}", file=sys.stderr)
            return EXIT_ADMISSION_TIMEOUT
        except slots.SlotError as error:  # pragma: no cover - unwritable slot dir
            print(f"gate: admission control failed: {error}", file=sys.stderr)
            return EXIT_ADMISSION_TIMEOUT
        _replay(out, err)
        records.append(
            {
                "gate": step.gate,
                "command": step.command,
                "exit_code": code,
                "duration_seconds": round(duration, 4),
                "timed_out": step_timed_out,
                "narrowed": step.narrowed,
            }
        )
        if ctx.want_receipt and not step.auxiliary:
            _write_step_receipts(
                ctx,
                gate_name,
                step,
                code=code,
                duration_seconds=duration,
                timed_out=step_timed_out,
                tree_hash=tree_hash,
            )
        if (
            ctx.want_receipt
            and step.narrowed
            and step.gate in NARROWABLE_GATES
            and code == 0
        ):
            # Say it out loud: a narrowed receipt is not a full pass, and a
            # a receipt reader will refuse it.
            print(
                f"gate: {step.gate}.json is narrowed ({' '.join(step.command)}); "
                "a full-gate reader will refuse it — run the "
                f"un-narrowed `{step.gate}` gate to satisfy verification",
                file=sys.stderr,
            )
        if code != 0:
            exit_code, timed_out, failing_step = code, step_timed_out, step
            failing_cause = summarize_cause(
                timed_out=step_timed_out,
                timeout_seconds=ctx.timeouts.get(step.tier),
                exit_code=code,
                stdout_text=out,
                stderr_text=err,
            )
            if ctx.want_receipt and step.auxiliary:
                # The gate as a whole failed, so its receipt must not claim a pass.
                _write_step_receipts(
                    ctx,
                    gate_name,
                    step,
                    code=code,
                    duration_seconds=duration,
                    timed_out=step_timed_out,
                    tree_hash=tree_hash,
                )
            break

    total = time.monotonic() - started
    if ctx.want_receipt and is_composite(gate_name):
        # A composite has no single command: record the ordered step names, and
        # the full `steps` list below carries each real command line.
        summary_command = [f"<composite:{gate_name}>", *[s.gate for s in steps]]
        _write_receipt(
            receipt_path(ctx, gate_name, gate_name),
            project_name=ctx.project_name,
            gate_name=gate_name,
            command=summary_command,
            exit_code=exit_code,
            duration_seconds=total,
            tree_hash=tree_hash,
            narrowed=bool(ctx.passthrough)
            or any(record["narrowed"] for record in records),
            timed_out=timed_out,
            workdir=str(ctx.workdir),
            steps=records,
        )

    if exit_code != 0:
        step_gate = failing_step.gate if failing_step else gate_name
        tier = failing_step.tier if failing_step else gate_tier(gate_name)
        header = format_failure_header(
            gate_name=gate_name,
            exit_code=exit_code,
            duration_seconds=total,
            workdir=ctx.workdir,
            cause=failing_cause,
            next_step=next_action(
                gate_name,
                exit_code,
                timed_out=timed_out,
                timeout_seconds=ctx.timeouts.get(tier),
                tier=tier,
                step_gate=step_gate if is_composite(gate_name) else "",
                command=failing_step.command if failing_step else (),
                cause=failing_cause,
            ),
        )
        sys.stderr.write(header)
        sys.stderr.flush()
    return exit_code


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def disabled_capability(ctx: GateContext, gate_name: str) -> str:
    """The capability that makes *gate_name* unrunnable here, or ``''``."""
    capability = CAPABILITY.get(gate_name)
    if not capability or gate_name not in ctx.gates:
        return ""
    if (ctx.entry.get("capabilities") or {}).get(capability) is False:
        return capability
    return ""


def _validate_requested(ctx: GateContext, gate_name: str) -> str:
    """Return an error message, or ``''`` when the gate is runnable.

    An explicitly requested gate whose capability the project disabled is an
    error, never a silent pass.  A *composite* is different: it means "run what
    this project actually has", so a disabled step is skipped with a loud notice
    and writes no receipt (so it can never look passed).
    """
    if gate_name not in ctx.gates and not is_composite(gate_name):
        return (
            f"gate: unknown gate {gate_name!r}; "
            f"known: {', '.join(gate_names(ctx.gates))}"
        )
    if is_composite(gate_name):
        return ""
    capability = disabled_capability(ctx, gate_name)
    if capability:
        return (
            f"gate: capability {capability!r} is disabled for project "
            f"{ctx.project_name}"
        )
    return ""


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if "--" in raw:
        sep = raw.index("--")
        cli_args, passthrough = raw[:sep], raw[sep + 1 :]
    else:
        cli_args, passthrough = raw, []

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gates", nargs="*", help="gate name(s) to run")
    parser.add_argument(
        "--project", default="", help="project name; default: PACK_PROJECT"
    )
    parser.add_argument("--list", action="store_true", help="print the gate names")
    parser.add_argument(
        "--dry-run", action="store_true", help="print the command, run nothing"
    )
    parser.add_argument(
        "--receipt",
        action="store_true",
        help="write JSON receipt under artifacts/receipts",
    )
    parser.add_argument("--receipt-file", default="", help="explicit JSON receipt path")
    args = parser.parse_args(cli_args)

    try:
        config = packconfig.load(PACK)
        if args.project:
            os.environ["PACK_PROJECT"] = args.project
        name, _ = packconfig.select(config, pack=PACK)
    except packconfig.ConfigError as error:
        print(f"gate: {error}", file=sys.stderr)
        return EXIT_USAGE

    entry = config["projects"][name]
    checkout = (PACK / entry["project_root"]).resolve()
    if not checkout.is_dir():
        print(f"gate: project tree not found: {checkout}", file=sys.stderr)
        return EXIT_USAGE
    # A workbench worktree replaces the checkout for everything that reads code;
    # artifacts stay outside the tree (`<PACK>/tmp/...`), where they belong.
    project = rebase_project(checkout, active_worktree(PACK))
    artifacts = packconfig.artifacts_dir(PACK, entry, checkout)
    gates = resolve(project, entry, config=config, artifacts=artifacts)

    if args.list or not args.gates:
        print("\n".join(gate_names(gates)))
        return 0
    if len(args.gates) > 1 and passthrough:
        print("gate: '--' passthrough requires a single gate", file=sys.stderr)
        return EXIT_USAGE

    ctx = make_context(
        PACK,
        name,
        entry,
        config,
        project=checkout,
        artifacts=artifacts,
        gates=gates,
        passthrough=passthrough,
        dry_run=bool(args.dry_run),
        want_receipt=bool(args.receipt or args.receipt_file or _wb_active()),
        receipt_file=args.receipt_file,
    )

    for gate_name in args.gates:
        error = _validate_requested(ctx, gate_name)
        if error:
            print(error, file=sys.stderr)
            return EXIT_USAGE
    if passthrough and is_composite(args.gates[0]):
        print(
            f"gate: '--' passthrough is not supported for composite gate "
            f"{args.gates[0]!r}; run a single plain gate instead",
            file=sys.stderr,
        )
        return EXIT_USAGE

    for gate_name in args.gates:
        code = run_gate(ctx, gate_name)
        if code != 0:
            return code
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
