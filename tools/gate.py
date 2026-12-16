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

Three composite gates exist so an agent never has to guess the order:

- ``fast``  — ``lint`` -> ``format_check`` -> smart-selected ``unit`` ->
  ``crap --changed`` -> ``dry --changed``.  Only the tests that plausibly
  cover the git-changed paths run; when no narrow target matches, the full
  ``unit`` suite runs instead.
- ``full``  — ``lint`` -> ``format_check`` -> ``coverage`` -> ``lcov`` ->
  ``crap --strict-changed`` -> ``dry`` -> ``acceptance`` (-> ``property`` when
  configured).  ``coverage`` runs ``pytest`` **once** and, when that run is not
  narrowed, also writes the ``unit`` receipt: a downstream receipt reader
  sees ``unit`` satisfied by that same single run instead of paying for a
  second full pytest pass.  ``full`` is the **release** gate; the hot loop is
  ``fast``.
- ``timing`` — ``unit_timing`` -> ``acceptance_timing``, the wall-clock tier.
  A project defines only the leaves it has, so a Python project may configure
  ``unit_timing`` alone (``pytest -m "real_timer or soak"``) and a service
  project may configure ``acceptance_timing`` alone.  A timing run with no
  *runnable* leaf — unconfigured, or configured but disabled by a project
  capability — fails with the crisp header instead of running nothing.
  ``full`` appends the configured timing leaves when a git-changed path matches
  one of the project's ``timing_trigger_paths`` (exact file or directory
  prefix) or when ``--with-timing`` is passed; otherwise it behaves exactly as
  before.  Triggers are written relative to the **project root** — the same
  base as ``unit_paths`` and ``source_roots`` — and are compared against the
  *uncommitted* changes ``git status`` reports in the gate working tree; in a
  subdirectory project the working-directory offset is added to those changed
  paths before matching.  When a
  trigger matches but the project has no runnable timing leaf, ``full`` fails
  before running anything: an unimplemented tier must never read as a green
  one.  If the ``timing`` gate itself is requested in the same
  invocation, ``full`` leaves the tier to that explicit gate, so the wall-clock
  tests never run twice.  The ``full`` receipt records ``timing_required`` and
  ``timing_ran``; a standalone ``timing`` run writes ``timing.json``, whose
  ``timing_ran`` records the explicit run.

- ``verify-task`` — the focused high-concurrency pre-commit tier:
  ``lint`` -> ``format_check`` -> ``unit`` -> ``crap --changed`` ->
  ``dry --changed``.  With ``--tag <tag>`` it appends the configured
  ``acceptance`` gate (when enabled), exporting ``SWARM_ACCEPTANCE_TAG=<tag>``
  to the acceptance subprocess and appending ``-m <tag>`` when that command
  runs pytest; other runners read the tag from the environment.

The gate's exit code is returned unchanged, so a caller can trust it exactly as
it would trust the underlying tool.  Only codes the runner raises on its own are
its own: ``124`` (subprocess timeout, receipt carries ``timed_out: true``),
``75`` (admission-slot timeout — no receipt is written, nothing ran), ``1``
(usage/config error), ``126``/``127`` (the command could not be executed: not
executable / not found) and ``2`` (a coverage step exited 0 but recorded no
executed line — see the coverage integrity guard below).  A composite gate
stops at the first failing step and returns that step's exit code.

Safety rails, all additive:

- **Worktree cwd** — when ``SWARM_WB`` names a workbench whose ``meta.json``
  records a ``worktree_path``, gates run inside that worktree (plus the
  project's ``gates_cwd``), never in the main checkout.
- **Pack-local caches** — pytest's ``cache_dir`` (``-o
  cache_dir=<PACK>/tmp/.cache/pytest/<run-id>``), ``RUFF_CACHE_DIR``,
  ``UV_CACHE_DIR`` and ``CCACHE_DIR`` all default to ``<PACK>/tmp/.cache/``, so
  a gate never scatters dot-cache folders into the project or the workspace
  root. A command that already spells ``cache_dir=`` or passes ``-p
  no:cacheprovider`` keeps its own choice, and an explicit toolchain/gate_env
  value beats the default.
- **Admission slots** — every subprocess is wrapped in
  ``slots.acquire_slot`` so twenty agents cannot thrash one CPU.  Cheap gates
  take the ``fast`` pool, expensive ones the ``heavy`` pool; ``--dry-run``
  acquires nothing.
- **Parallel safety** — ``pytest -n`` is injected only when the project asks
  for workers *and* the gate command itself names the interpreter that will run
  the suite, and that interpreter can import ``xdist``.  The probe is a
  subprocess, never this module's own ``sys.path``; a wrapper such as
  ``uv run pytest`` names no interpreter, so it stays serial — probing the
  project toolchain would answer for an environment the command never uses, and
  a plugin-less wrapper dies on ``unrecognized arguments``.  The effective
  budget is exported as ``SWARM_WORKERS`` to every gate subprocess, so a runner
  that spawns pytest itself (acceptance) spends the same budget instead of
  guessing one.  A parallel run under ``coverage`` gets ``--parallel-mode`` plus an
  automatic ``coverage combine`` so 2,000 tests never corrupt the SQLite data
  file — unless coverage is measured by pytest's own ``--cov`` plugin, which
  starts coverage in every worker and owns the data file itself (see
  :func:`is_pytest_cov`); that command gets neither flag nor combine step.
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
import json
import os
import re
import shlex
import sqlite3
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
import runtimeenv
import slots

PACK_TOKEN = "<PACK>"
PROJECT_TOKEN = "<PROJECT>"
ARTIFACTS_TOKEN = "<ARTIFACTS>"
DEFAULTS_NOTE = "built from the project config"
GENERATED_NOTE = "generated (parallel coverage)"
DEFAULT_THRESHOLDS = {"crap": 10, "dry": 0.82, "min_lines": 4, "min_nodes": 20}

# A gate that depends on an optional capability refuses to run when the project
# disabled it, so a disabled check can never look like a passing one.  A timing
# leaf inherits the capability of the tier it re-runs: acceptance-level timing
# needs the same gherkin support as ``acceptance``.
CAPABILITY = {
    "dry": "duplication",
    "crap": "crap",
    "acceptance": "gherkin",
    "acceptance_timing": "gherkin",
}

# Admission tiers. Anything the pack has never heard of — a native build, a
# project-specific soak test — is assumed heavy: the cost of over-throttling is
# a short wait, the cost of under-throttling is a dead box.
FAST_TIER_GATES = frozenset(
    {"lint", "format_check", "unit", "fast", "verify-task", "dry", "crap"}
)
HEAVY_TIER_GATES = frozenset(
    {
        "coverage",
        "lcov",
        "acceptance",
        "full",
        "property",
        "timing",
        "unit_timing",
        "acceptance_timing",
    }
)

# Mirrors the schema defaults in config/pack.schema.json `gate_timeouts`.
DEFAULT_GATE_TIMEOUTS = {"fast": 120, "heavy": 600}

EXIT_USAGE = 1
# A coverage run that recorded nothing belongs to the same "the artefact is not
# trustworthy" family as a `dry`/`crap` threshold breach, which both exit 2;
# reusing the code keeps the family readable and leaves 1 to usage errors.
EXIT_COVERAGE_EMPTY = 2
EXIT_ADMISSION_TIMEOUT = 75
EXIT_TIMEOUT = 124
EXIT_NOT_FOUND = 127
EXIT_NOT_EXECUTABLE = 126

# The composite gate order is data, not control flow, so it can be asserted.
COMPOSITE_STEPS: dict[str, tuple[str, ...]] = {
    "fast": ("lint", "format_check", "unit", "crap", "dry"),
    "verify-task": ("lint", "format_check", "unit", "crap", "dry"),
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
    "timing": ("unit_timing", "acceptance_timing"),
}
# Extra argument each composite adds to a step it inherits unchanged.
COMPOSITE_MODIFIERS: dict[str, dict[str, str]] = {
    "fast": {"crap": "--changed", "dry": "--changed"},
    "verify-task": {"crap": "--changed", "dry": "--changed"},
    "full": {"crap": "--strict-changed"},
}
# A step that runs a subset of the suite must be visibly narrowed in its receipt.
NARROWABLE_GATES = frozenset(
    {"unit", "coverage", "acceptance", "unit_timing", "acceptance_timing"}
)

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


def pack_cache_root(pack: Path | None = None) -> Path:
    """``<PACK>/tmp/.cache`` — the one place a gate's fallback caches live.

    Nothing a gate runs may write a dot-cache folder into the project or the
    workspace root (``<PACK PARENT>``): a tool run from the workspace root
    would otherwise scatter ``.pytest_cache`` / ``.ruff_cache`` / ``uv``
    directories there. ``pack`` is the pack the caller is planning for, so a
    gate built for a throwaway/fixture pack resolves its cache there and never
    inside the live checkout; omitting it means the module-level ``PACK``.
    """
    base = Path(pack) if pack is not None else PACK
    return (base / "tmp" / ".cache").resolve()


def _pytest_cache_run_id() -> str:
    """The bucket a pytest run writes: its workbench, its project, or ``main``."""
    return (
        os.environ.get("SWARM_WB", "").strip()
        or os.environ.get("PACK_PROJECT", "").strip()
        or "main"
    )


def pytest_cache_dir(pack: Path | None = None, run_id: str | None = None) -> Path:
    """``<PACK>/tmp/.cache/pytest/<run-id>`` — where pytest must keep its cache."""
    bucket = run_id if run_id is not None else _pytest_cache_run_id()
    return (pack_cache_root(pack) / "pytest" / bucket).resolve()


def _expand_str(text: str, project: Path, artifacts: Path, pack: Path) -> str:
    return (
        text.replace(PACK_TOKEN, str(pack))
        .replace(PROJECT_TOKEN, str(project))
        .replace(ARTIFACTS_TOKEN, str(artifacts))
    )


def _resolve_sidecar_root(
    raw: object,
    pack: Path,
    project: Path,
    artifacts: Path | None = None,
) -> Path:
    resolved_artifacts = artifacts or (pack / "tmp")
    text = _expand_str(str(raw).strip(), project, resolved_artifacts, pack)
    path = Path(text).expanduser()
    if not path.is_absolute():
        path = pack / path
    return path.resolve()


def _resolve_entry_path(
    raw: object,
    project: Path,
    pack: Path,
    artifacts: Path | None = None,
) -> Path:
    resolved_artifacts = artifacts or (pack / "tmp")
    text = _expand_str(str(raw).strip(), project, resolved_artifacts, pack)
    path = Path(text).expanduser()
    if not path.is_absolute():
        path = project / path
    return path.resolve()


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


def _toolchain_python(
    entry: dict,
    *,
    config: dict | None = None,
    project: Path | None = None,
    artifacts: Path | None = None,
) -> str:
    """The interpreter this project's gates are supposed to run Python with.

    The configured toolchain is authoritative; ``sys.executable`` is the
    fallback for a project that names none. Every derived default gate and the
    ``xdist`` probe read this one helper, so a run can never probe one
    interpreter and execute another.
    """
    tc = _toolchain(entry, config)
    raw = tc.get("python")
    if not raw:
        return sys.executable
    return _expand_str(str(raw), project or PACK, artifacts or PACK, PACK)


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
    pack: Path | None = None,
) -> dict[str, list[str]]:
    """The Python reference implementation, derived from the project entry."""
    base_pack = Path(pack) if pack is not None else PACK
    resolved_artifacts = artifacts or packconfig.artifacts_dir(
        base_pack, entry, project
    )
    thresh = dict(DEFAULT_THRESHOLDS)
    thresh.update(thresholds or ((config or {}).get("thresholds") or {}))
    tc = _toolchain(entry, config)
    python_exe = _toolchain_python(
        entry, config=config, project=project, artifacts=resolved_artifacts
    )
    ruff_exe = (
        _expand_str(str(tc["ruff"]), project, resolved_artifacts, base_pack)
        if tc.get("ruff")
        else "ruff"
    )
    lint = entry.get("lint_paths", ".")
    unit = entry.get("unit_paths", "tests/unit")
    # A default pytest gate keeps its cache in the pack, never in the project.
    pytest_cache_args = ["-o", f"cache_dir={pytest_cache_dir(base_pack)}"]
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
            baseline_path = _resolve_entry_path(
                baseline_rel, project, base_pack, resolved_artifacts
            )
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
    pack: Path | None = None,
) -> dict[str, tuple[list[str], str]]:
    """Every gate as (command, where it came from). Config overrides defaults.

    Only single-command gates appear here; the composite gates are expansions
    over these names and are produced by :func:`plan_gate`. ``pack`` scopes the
    cache defaults: a fixture pack must never resolve a cache path inside the
    real pack.
    """
    defaults = _default_gates(
        project,
        entry,
        thresholds=thresholds,
        config=config,
        artifacts=artifacts,
        pack=pack,
    )
    gates = {name: (cmd, DEFAULTS_NOTE) for name, cmd in defaults.items()}
    for name, value in (entry.get("gates") or {}).items():
        command = shlex.split(value) if isinstance(value, str) else list(value)
        gates[name] = (command, "config/pack.gates")
    return gates


# ---------------------------------------------------------------------------
# pytest -n / parallel coverage
# ---------------------------------------------------------------------------

_XDIST_PROBE_TIMEOUT_SECONDS = 20
_XDIST_CACHE: dict[str, bool] = {}


def _probe_xdist(interpreter: str) -> bool:
    """Can *interpreter* ``import xdist``? Never raises.

    The probe has to be a subprocess. ``find_spec`` would answer for *this*
    module's environment, which is the wrong question whenever the configured
    toolchain python is a different interpreter — and a toolchain path that is
    missing or not executable must degrade to serial, not abort the gate.
    """
    try:
        completed = subprocess.run(
            [interpreter, "-c", "import xdist"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=_XDIST_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


def _xdist_available(interpreter: str | None = None) -> bool:
    """Is ``pytest-xdist`` importable by *interpreter*? Probed once per path.

    The answer is cached per interpreter path, so a run that probes for the
    toolchain and again for the command's own interpreter pays one subprocess
    at most once each.
    """
    resolved = str(interpreter or sys.executable)
    cached = _XDIST_CACHE.get(resolved)
    if cached is None:
        cached = _probe_xdist(resolved)
        _XDIST_CACHE[resolved] = cached
    return cached


def _reset_xdist_probe() -> None:
    """Forget every cached probe (tests and long-lived processes)."""
    _XDIST_CACHE.clear()


_PYTHON_NAME_RE = re.compile(r"^python(\d+(\.\d+)*)?$")


def command_python(command: Sequence[str]) -> str | None:
    """The Python interpreter a gate command names, or ``None``.

    Handles both ``/path/python3 -m pytest`` and ``python -m pytest``. A
    wrapper such as ``uv run pytest`` names no interpreter, so the caller falls
    back to the project's toolchain python.
    """
    for part in command:
        name = Path(part).name
        if _PYTHON_NAME_RE.match(name) or name in ("pypy", "pypy3"):
            return part
    return None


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
    An explicit ``SWARM_WORKERS=0`` asks for serial, so it is honoured as one
    worker; a value that is not a non-negative integer at all is not a budget
    and the config decides.
    """
    # In swarm mode many agents run pytest at once; nested xdist workers
    # multiply RAM use and thrash the box.  Flatten to one worker unless the
    # caller explicitly pinned SWARM_WORKERS in the environment.
    if (
        os.environ.get("SWARM_SWARM_MODE", "").strip() == "1"
        and "SWARM_WORKERS" not in os.environ
    ):
        return 1
    raw_env = os.environ.get("SWARM_WORKERS", "").strip()
    if raw_env.lstrip("+").isdigit():
        return max(1, int(raw_env))
    concurrency = (config or {}).get("concurrency")
    configured = _positive_int((concurrency or {}).get("pytest_workers_per_agent"))
    return configured if configured is not None else 1


def _export_worker_budget(environment: dict[str, str], config: dict | None) -> None:
    """Publish the effective worker budget to gate subprocesses as ``SWARM_WORKERS``.

    A workbench already exports the variable and :func:`_pytest_workers`
    honoured that value, so it is left exactly as it is — never silently
    replaced with the config's number. Only an absent or unusable value is
    filled in with the budget this invocation resolved, so a child runner that
    starts its own pytest (``run_acceptance.py``) can forward ``-n`` from the
    same number the gate itself uses. The child must still confirm the plugin
    is importable before forwarding it.
    """
    raw = environment.get("SWARM_WORKERS", "").strip()
    if raw.lstrip("+").isdigit():
        # A workbench number is kept; an explicit 0 is serial, which is how a
        # child runner must spell it (never "0 workers").
        environment["SWARM_WORKERS"] = str(max(1, int(raw)))
        return
    environment["SWARM_WORKERS"] = str(_pytest_workers(config))


def _pin_cov_plugin_data_file(
    gates: dict, environment: dict[str, str], artifacts: Path
) -> None:
    """Point a ``--cov`` coverage gate at ``<ARTIFACTS>/.coverage``.

    The plugin writes the data file itself, so without this the file lands in
    the gate working directory and a later ``lcov`` gate — which reads the
    artifacts file — can silently report stale or empty data. A project that
    already set ``COVERAGE_FILE`` (``gate_env`` or the workbench environment)
    keeps its own value.
    """
    coverage_gate = gates.get("coverage")
    if not coverage_gate or not is_pytest_cov(coverage_gate[0]):
        return
    environment.setdefault("COVERAGE_FILE", str(Path(artifacts) / ".coverage"))


def _pytest_index(command: Sequence[str]) -> int | None:
    """Index of the pytest token in *command* (``python -m pytest``, ``pytest``)."""
    for index, part in enumerate(command):
        if part in ("pytest", "py.test") or part.endswith("/pytest"):
            return index
    return None


def _has_pytest_workers_flag(command: Sequence[str]) -> bool:
    """True when the caller already asked for workers (any spelling pytest takes).

    Both the short ``-n``/``-n4`` form and the long ``--numprocesses`` /
    ``--numprocesses=4`` form count, so a project that chose the long flag never
    gets a second, conflicting worker count injected beside it.
    """
    for part in command:
        if part == "-n" or re.fullmatch(r"-n\d+", part):
            return True
        if part == "--numprocesses" or part.startswith("--numprocesses="):
            return True
    return False


def pytest_marker_expression(command: Sequence[str]) -> str | None:
    """The ``-m`` expression a pytest invocation carries, if it carries one.

    The scan starts at the pytest token: ``coverage run … -m pytest`` uses
    ``-m`` for module selection too, and that ``pytest`` is not a marker.
    Whitespace is normalised so two spellings of the same filter compare equal.
    """
    index = _pytest_index(command)
    if index is None:
        return None
    for position in range(index + 1, len(command)):
        part = str(command[position])
        if part == "-m" and position + 1 < len(command):
            expression = str(command[position + 1])
        elif part.startswith("-m") and len(part) > 2 and not part.startswith("--"):
            expression = part[2:]
        else:
            continue
        return " ".join(expression.split())
    return None


def inject_pytest_workers(
    command: Sequence[str],
    *,
    workers: int,
    xdist_available: bool | None = None,
) -> list[str]:
    """Add ``-n <workers>`` to a pytest command when that is safe and useful.

    Nothing is injected when the project asks for a single worker, when the
    command is not pytest, when the caller already passed a worker flag (any
    spelling), when ``xdist`` is not importable by the interpreter the command
    names, or when the command names **no** interpreter at all.

    That last rule is the important one. A wrapper such as ``uv run pytest`` or
    ``.venv/bin/pytest`` decides its own environment, and probing the project
    toolchain would answer for an interpreter the suite never runs in — the
    classic failure is ``-n 4`` handed to a venv without the plugin, which dies
    with ``unrecognized arguments`` instead of degrading. A wrapper therefore
    stays serial unless the project names the interpreter in the gate command
    (``<venv>/bin/python -m pytest …``) or adds the plugin to the wrapper's
    environment. An unavailable plugin must degrade to single-threaded, never
    to a failing gate.

    *xdist_available* overrides the probe (tests, and callers that already know).
    """
    resolved = list(command)
    if int(workers) < 2:
        return resolved
    index = _pytest_index(resolved)
    if index is None or _has_pytest_workers_flag(resolved):
        return resolved
    interpreter = command_python(resolved)
    if xdist_available is None:
        if interpreter is None:
            # No interpreter named: the wrapper owns the environment, so there
            # is nothing we can honestly probe. Serial beats a broken gate.
            return resolved
        available = _xdist_available(interpreter)
    else:
        available = bool(xdist_available)
    if not available:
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


def is_pytest_cov(command: Sequence[str]) -> bool:
    """True when coverage is measured by the test runner's own ``--cov`` plugin.

    That plugin starts coverage inside every worker and combines the data
    itself, which is the only route that measures ``-n`` workers at all: a bare
    ``coverage run … -m pytest -n N`` instruments the controller only, and the
    workers — separate interpreters — write nothing.  A plugin-based command
    therefore must not also get ``--parallel-mode``/``coverage combine``; doing
    both would fork the data file out from under the plugin.
    """
    for part in command:
        if part == "--cov" or part.startswith("--cov="):
            return True
    return False


def is_parallel_coverage(command: Sequence[str]) -> bool:
    """True when *command* runs pytest through ``coverage run`` with ``-n`` active."""
    if is_pytest_cov(command):
        return False
    return _coverage_run_index(command) is not None and _has_pytest_workers_flag(
        command
    )


def add_coverage_parallel_mode(command: Sequence[str]) -> list[str]:
    """Add ``--parallel-mode`` to a ``coverage run`` that executes pytest workers.

    Only a genuinely parallel native run gets the flag: a serial ``coverage run``
    writes one data file directly and must not leave shards behind for a
    ``coverage combine`` nobody will run, and a ``--cov``-plugin command owns
    its own worker data (see :func:`is_pytest_cov`).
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


# ---------------------------------------------------------------------------
# coverage integrity guard
# ---------------------------------------------------------------------------
#
# A coverage run that collects nothing still exits 0, and the CRAP metric then
# scores every source line as untested *and* maximally complex — hundreds of
# points of failure instead of one honest error.  A successful coverage step is
# therefore checked by two independent signals, and either one fails the gate:
# the tool says so out loud, or the data file it wrote holds no executed line.
#
# The report is checked where it is written instead: the ``lcov`` step fails
# closed when the ``lcov.info`` it has just produced records zero hits, which is
# the same lie in the artefact CRAP actually scores.  Reading the report at the
# coverage step would instead judge the current run by whatever an earlier one
# left behind — a stale all-zero report would fail a perfectly healthy run.

#: The literal coverage prints (stderr) when it collected no data at all.
COVERAGE_EMPTY_MARKER = "No data was collected"
#: Prefix of every cause this guard reports, so :func:`next_action` can
#: recognise its own advice instead of guessing from the shared exit code 2.
COVERAGE_EMPTY_CAUSE = "coverage recorded no executed lines"
#: The same failure, seen in the report the ``lcov`` step exports.
LCOV_EMPTY_CAUSE = "lcov report recorded no executed lines"
#: The steps whose successful exit is checked for a silent empty measurement.
INTEGRITY_GUARDED_STEPS = ("coverage", "lcov")


def _coverage_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    """Column names of *table*, or an empty set when it does not exist."""
    try:
        rows = connection.execute(f"pragma table_info({table})").fetchall()
    except sqlite3.DatabaseError:
        return set()
    return {str(row[1]) for row in rows}


def coverage_executed_lines(data_file: Path) -> int | None:
    """Executed lines recorded in a coverage SQLite data file, or ``None``.

    Coverage writes one byte per measured line into ``line_bits`` (a non-zero
    byte means "executed"), so counting non-zero bytes counts executed lines.
    A branch-coverage run keeps **no** ``line_bits`` rows at all: its executed
    lines live in ``arc`` as positive ``fromno`` values, which mean exactly the
    same thing and are counted the same way.  Anything this reader does not
    recognise — a future schema, a file that is not SQLite, a vanished artefact
    — returns ``None``: "signal unavailable" is honest, while a guessed zero
    would fail a gate that may be perfectly healthy.
    """
    path = Path(data_file).expanduser()
    if not path.is_file():
        return None
    try:
        connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    except (OSError, sqlite3.Error):
        return None
    try:
        bit_columns = _coverage_columns(connection, "line_bits")
        executed = 0
        if "numbits" in bit_columns:
            for (blob,) in connection.execute("select numbits from line_bits"):
                if isinstance(blob, (bytes, bytearray)):
                    executed += sum(1 for byte in blob if byte)
        arc_columns = _coverage_columns(connection, "arc")
        if executed == 0 and "fromno" in arc_columns:
            for (fromno,) in connection.execute("select fromno from arc"):
                if isinstance(fromno, int) and fromno > 0:
                    executed += 1
        if executed == 0 and not bit_columns and not arc_columns:
            return None
        return executed
    except sqlite3.DatabaseError:
        return None
    finally:
        connection.close()


def lcov_hit_lines(lcov_file: Path) -> int | None:
    """``DA`` records with a non-zero hit count in an LCOV report, or ``None``.

    ``None`` when the file is absent or carries no ``DA`` record at all — a
    report that proves nothing must not be read as "zero executed lines".
    A populated report returns a positive number; an all-zero one returns 0.
    """
    path = Path(lcov_file).expanduser()
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    records = 0
    hit_lines = 0
    for line in text.splitlines():
        if not line.startswith("DA:"):
            continue
        _lineno, _comma, raw_hits = line[3:].partition(",")
        try:
            hits = int(raw_hits.strip())
        except ValueError:
            continue
        records += 1
        if hits > 0:
            hit_lines += 1
    return hit_lines if records else None


def coverage_lcov_file(ctx: GateContext) -> Path | None:
    """The ``lcov.info`` this project's ``lcov`` gate writes, if it has one.

    ``None`` when the project configures no ``lcov`` gate: then no report is
    part of the contract and an old file on disk is not evidence either way.
    The path honours the gate's own ``-o`` argument (tokens expanded, since
    ``ctx.gates`` holds the command as configured) and falls back to the
    default layout every generated ``lcov`` gate uses.
    """
    configured = ctx.gates.get("lcov")
    if not configured:
        return None
    command, _origin = configured
    expanded = _expand(
        list(command), ctx.project, artifacts=ctx.artifacts, pack=ctx.pack
    )
    for index, part in enumerate(expanded):
        if part == "-o" and index + 1 < len(expanded):
            return Path(expanded[index + 1])
    return Path(ctx.artifacts) / "target" / "coverage" / "python" / "lcov.info"


def coverage_integrity_cause(
    ctx: GateContext,
    step: PlannedStep,
    stdout_text: str,
    stderr_text: str,
) -> str:
    """Why a coverage step that exited 0 cannot be trusted, or ``''``.

    Two signals, either one fatal: coverage itself announced that it collected
    nothing, or the data file it wrote records no executed line.  Only the data
    file is read here — it belongs to *this* run.  The ``lcov`` report is judged
    by :func:`lcov_integrity_cause` at the step that produces it, so a report
    left over from an earlier run can never fail a healthy coverage step.  A
    missing or unreadable artefact is "signal unavailable", never a failure on
    its own: a parallel run writes shards and combines them in a later step,
    which this guard then checks.
    """
    if COVERAGE_EMPTY_MARKER in stdout_text or COVERAGE_EMPTY_MARKER in stderr_text:
        return (
            f"{COVERAGE_EMPTY_CAUSE}: the step printed "
            f"{COVERAGE_EMPTY_MARKER!r} (nothing was collected)"
        )
    override = str(ctx.env.get("COVERAGE_FILE") or "").strip()
    data_file = (
        Path(override).expanduser()
        if override
        else coverage_data_file(step.command, ctx.artifacts)
    )
    executed = coverage_executed_lines(data_file)
    if executed == 0:
        return f"{COVERAGE_EMPTY_CAUSE}: {data_file} records no executed line"
    return ""


def lcov_integrity_cause(ctx: GateContext) -> str:
    """Why a successful ``lcov`` step still proves nothing, or ``''``.

    The report is read immediately after the step that writes it, so it is this
    run's own output — which is exactly the guarantee the coverage-step version
    could not make, because ``lcov`` runs after ``coverage`` and a stale report
    sat there in the meantime.  Zero hits for every ``DA`` record means the
    export recorded no executed line and ``crap`` would score the whole tree as
    untested.  A report carrying no ``DA`` record at all proves nothing, and is
    not evidence either way.
    """
    lcov_file = coverage_lcov_file(ctx)
    if lcov_file is None:
        return ""
    if lcov_hit_lines(lcov_file) != 0:
        return ""
    return f"{LCOV_EMPTY_CAUSE}: every DA record in {lcov_file} reports 0 hits"


def _inject_pack_pytest_cache(
    command: list[str], cache_dir: Path | None = None
) -> list[str]:
    """Point a pytest command's cache at ``<PACK>/tmp/.cache/pytest/<run-id>``.

    pytest writes ``.pytest_cache`` relative to its rootdir by default, which
    means a gate run from the workspace root leaves a dot-cache folder beside
    the pack.  The injection is unconditional — the pack cache is the default,
    not a workbench-only nicety — but it never fights the project:

    - a command that already spells ``cache_dir=`` keeps its own directory;
    - a command that passes ``-p no:cacheprovider`` asked for no cache at all;
    - a command that is not pytest is untouched.
    """
    if not command:
        return command
    if any("cache_dir=" in str(part) for part in command):
        return command
    if any("no:cacheprovider" in str(part) for part in command):
        return command
    index = _pytest_index(command)
    if index is None:
        return command
    resolved_cache = Path(cache_dir) if cache_dir is not None else pytest_cache_dir()
    return [
        *command[: index + 1],
        "-o",
        f"cache_dir={resolved_cache}",
        *command[index + 1 :],
    ]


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
       ``lib/mqtt/`` both land on the mqtt tests.  A chain is matched against
       the part of an index entry *below* ``unit_root``, anchored on ``/``: a
       changed path like ``deepstream/tests/acceptance/generator.py`` must not
       match ``deepstream/tests/unit/...`` merely because ``deepstream/tests``
       is a prefix of that entry;
    3. otherwise a ``test_*<stem>*.py`` whose name contains the module stem
       selects itself.

    Every returned target is validated against the index: it is either a known
    test file, or a directory target that is a prefix of one.  A target pytest
    could not collect is dropped rather than invented.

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
    # Chain matching sees only the subtree below the unit root: comparing
    # against the whole entry would let `deepstream/tests` match
    # `deepstream/tests/unit/...` and invent `deepstream/tests/unit/deepstream/tests`.
    relative_index = (
        [item[len(root_prefix) :] for item in index] if root_prefix else list(index)
    )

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
            needle = f"/{chain}/"
            if any(needle in f"/{entry}" for entry in relative_index):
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

    return sorted(
        item
        for item in selected
        if item in index or any(entry.startswith(f"{item}/") for entry in index)
    )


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


def project_relative_changed_paths(project: Path, workdir: Path) -> list[str]:
    """Changed paths reported relative to the project root, not ``gates_cwd``.

    ``timing_trigger_paths`` uses the same base as ``unit_paths`` and
    ``source_roots`` — the project root — while :func:`changed_paths` reports
    paths relative to the gate working directory (``project / gates_cwd``).
    Prefixing the working directory's offset makes the two comparable; with no
    ``gates_cwd`` (the common case) the result is exactly the workdir-relative
    list.
    """
    project = Path(project).resolve()
    workdir = Path(workdir).resolve()
    try:
        prefix = workdir.relative_to(project).as_posix()
    except ValueError:  # pragma: no cover - a workdir outside the project tree
        prefix = ""
    if prefix == ".":
        prefix = ""
    paths = changed_paths(workdir).paths
    if not prefix:
        return paths
    return [f"{prefix}/{path}" if path else prefix for path in paths]


# ---------------------------------------------------------------------------
# timing tier: trigger paths
# ---------------------------------------------------------------------------


def timing_trigger_paths(entry: dict) -> list[str]:
    """The project's ``timing_trigger_paths``, normalised to the project-root base.

    Paths are written relative to the **project root** — the same base as
    ``unit_paths`` and ``source_roots`` — and are compared against the
    *uncommitted* changes ``git status`` reports in the gate working tree (the
    changes the operator is about to review), not against committed history.

    A malformed value (a number, a mapping) yields no triggers rather than a
    crash: a config mistake must not wedge every gate in the pack.  A bare
    string is accepted as one trigger.
    """
    raw = entry.get("timing_trigger_paths") or []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return []
    return [path for path in (_norm_rel(str(item)) for item in raw) if path]


def timing_trigger_matches(
    changed: Sequence[str], triggers: Sequence[str]
) -> list[str]:
    """The changed paths that hit a trigger (exact file or directory prefix).

    Both sides are project-root-relative.  A trigger names either one file
    (``app/main.py``) or a directory (``app/pipeline/audio/playback``); the
    directory form matches every changed path beneath it, at any depth.  Returns
    the matching changed paths, sorted, so a receipt reader can say exactly what
    forced the timing tier.
    """
    normalised = [path for path in (_norm_rel(str(item)) for item in triggers) if path]
    if not normalised:
        return []
    matches: set[str] = set()
    for raw in changed:
        path = _norm_rel(str(raw))
        if not path:
            continue
        if any(
            path == trigger or path.startswith(f"{trigger}/") for trigger in normalised
        ):
            matches.add(path)
    return sorted(matches)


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
    if cause.startswith(COVERAGE_EMPTY_CAUSE):
        # Not the generic coverage hint: nothing failed under coverage, it
        # simply never ran the suite, and CRAP would score the silence.
        return (
            "make the coverage invocation collect tests: the test path, the "
            "`-m` filter and `--cov`/`--source` must all name real code; then "
            "re-run: python3 tools/gate.py coverage"
        )
    if cause.startswith(LCOV_EMPTY_CAUSE):
        # The run happened; the export it left behind records no hit, so the
        # metrics would score the whole tree as untested.
        return (
            "make the coverage run produce hits before exporting LCOV: check "
            "the `-m` filter and the `--cov`/`--source` target, then re-run: "
            "python3 tools/gate.py coverage lcov"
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
    timing_required: bool | None = None,
    timing_ran: bool | None = None,
) -> None:
    """Write one content-addressed receipt.

    Keys: ``gate``, ``project``, ``command``, ``exit_code``,
    ``duration_seconds``, ``timestamp`` (all pre-existing) plus ``tree_hash``,
    ``narrowed``, ``timed_out``, ``workdir`` and, for composite runs or aliases,
    ``steps`` and ``alias_of``.  A ``full`` receipt also carries
    ``timing_required`` and ``timing_ran`` so a reader can tell why the timing
    tier was in the plan and whether it actually executed.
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
    if timing_required is not None:
        payload["timing_required"] = bool(timing_required)
    if timing_ran is not None:
        payload["timing_ran"] = bool(timing_ran)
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
        "acceptance_tag",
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
        "timing_explicit",
        "timing_matches",
        "timing_required",
        "want_receipt",
        "with_timing",
        "workdir",
        "workers",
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
        limits: dict | None = None,
        timeouts: dict | None = None,
        with_timing: bool = False,
        timing_required: bool = False,
        timing_matches: Sequence[str] = (),
        timing_explicit: bool = False,
        acceptance_tag: str = "",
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
        self.limits = dict(limits or {})
        self.timeouts = dict(timeouts or {})
        #: ``--with-timing`` — force the timing tier into ``full``.
        self.with_timing = bool(with_timing)
        #: Whether ``full`` must include the timing tier this run.
        self.timing_required = bool(timing_required)
        #: The changed paths that hit ``timing_trigger_paths``.
        self.timing_matches = list(timing_matches)
        #: The ``timing`` gate is requested explicitly, so ``full`` must not
        #: schedule the same tier a second time in one invocation.
        self.timing_explicit = bool(timing_explicit)
        #: ``--tag <tag>`` forwarded to acceptance as env + pytest ``-m``.
        self.acceptance_tag = str(acceptance_tag or "").strip()


def _environment(
    name: str,
    entry: dict,
    project: Path,
    *,
    config: dict | None = None,
    artifacts: Path | None = None,
    pack: Path | None = None,
) -> dict[str, str]:
    """The environment every gate subprocess runs with.

    ``project`` is the tree the gate will actually run in: ``make_context`` has
    already applied the worktree rebase, so it is pinned as the entry's root in
    the no-worktree case instead of being re-derived (a second rebase would be
    wrong for a path that is already worktree-anchored).  The tree-identity
    variables come from :func:`runtimeenv.runtime_env`, the builder
    ``workbench.py`` also calls, so a gate subprocess learns the same worktree
    its workbench exports.  Everything else here is this runner's own extra:
    artefacts, caches, toolchain and PYTHONPATH.
    """
    base_pack = Path(pack) if pack is not None else PACK
    resolved_artifacts = artifacts or packconfig.artifacts_dir(
        base_pack, entry, project
    )
    cache_root = pack_cache_root(base_pack)
    environment = dict(os.environ)
    worktree = active_worktree(base_pack)
    identity_entry = (
        entry if worktree is not None else {**entry, "project_root": str(project)}
    )
    environment.update(
        runtimeenv.runtime_env(base_pack, name, identity_entry, worktree=worktree)
    )
    raw_sidecar = str(entry.get("sidecar_root") or "").strip()
    if raw_sidecar and not str(environment.get("SWARM_SIDECAR_ROOT") or "").strip():
        environment["SWARM_SIDECAR_ROOT"] = str(
            _resolve_sidecar_root(
                raw_sidecar, base_pack, project, resolved_artifacts
            )
        )
    environment["SWARM_ARTIFACTS_DIR"] = str(resolved_artifacts)
    environment.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    # Every fallback cache lives in the pack, so a tool run from the workspace
    # root cannot scatter dot-cache folders there. A project value (toolchain
    # `uv_cache`, `gate_env`, or the caller's own exported variable) still wins.
    environment.setdefault("RUFF_CACHE_DIR", str(cache_root / "ruff"))
    extra_py = [
        str(base_pack / "tools"),
        str(base_pack / "tools" / "shared"),
        str(base_pack / "tools" / "refactorer"),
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
            _expand_str(str(p), project, resolved_artifacts, base_pack)
            for p in raw_paths
        ]
        existing_path = environment.get("PATH", "")
        environment["PATH"] = (
            os.pathsep.join([*expanded_paths, existing_path])
            if existing_path
            else os.pathsep.join(expanded_paths)
        )
    if tc.get("cxx"):
        environment["CXX"] = _expand_str(
            str(tc["cxx"]), project, resolved_artifacts, base_pack
        )
    if tc.get("cmake"):
        environment["CMAKE"] = _expand_str(
            str(tc["cmake"]), project, resolved_artifacts, base_pack
        )
    if tc.get("uv_cache") and "UV_CACHE_DIR" not in environment:
        environment["UV_CACHE_DIR"] = _expand_str(
            str(tc["uv_cache"]), project, resolved_artifacts, base_pack
        )
    for key, value in (entry.get("gate_env") or {}).items():
        environment[key] = _expand_str(
            str(value), project, resolved_artifacts, base_pack
        )
    # The pack's own caches are the default — no probing of ``~/.cache``, whose
    # writability is no longer the question. `uv run` in one of these projects
    # would otherwise download a cache per tool invocation from the workspace
    # root; a configured toolchain `uv_cache` / `gate_env` value already won.
    if not environment.get("UV_CACHE_DIR"):
        environment["UV_CACHE_DIR"] = str(cache_root / "uv")
    if not environment.get("CCACHE_DIR"):
        environment["CCACHE_DIR"] = str(cache_root / "ccache")
    return environment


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
    with_timing: bool = False,
    timing_explicit: bool = False,
    acceptance_tag: str = "",
) -> GateContext:
    """Resolve one run into a :class:`GateContext` (no side effects).

    ``project`` is the *configured* checkout.  The worktree rebase is applied
    here, so every caller — CLI and test — gets the same rule: inside a
    workbench worktree the gates run against the worktree, never the checkout.

    The timing trigger is resolved here too, once: a project with no
    ``timing_trigger_paths`` pays no ``git status`` call at all, and one that
    has them reads the uncommitted changes in the gate working tree.  Triggers
    are project-root-relative (the ``unit_paths`` / ``source_roots`` base), so a
    ``gates_cwd`` project prefixes that offset before matching.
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
            resolved_project,
            entry,
            config=config,
            artifacts=resolved_artifacts,
            pack=Path(pack),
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
            pack=Path(pack),
        )
    )
    raw_sidecar = str(entry.get("sidecar_root") or "").strip()
    if raw_sidecar and not str(resolved_env.get("SWARM_SIDECAR_ROOT") or "").strip():
        resolved_env["SWARM_SIDECAR_ROOT"] = str(
            _resolve_sidecar_root(
                raw_sidecar, Path(pack), resolved_project, resolved_artifacts
            )
        )
    resolved_tag = str(acceptance_tag or "").strip()
    if resolved_tag:
        # The acceptance runner may be behave, a bespoke python script, or
        # pytest: the env variable reaches all of them, and pytest also gets
        # `-m <tag>` appended in the plan (see _apply_acceptance_tag).
        resolved_env["SWARM_ACCEPTANCE_TAG"] = resolved_tag
    # Every gate subprocess inherits the same budget, however `env` arrived.
    _export_worker_budget(resolved_env, config)
    _pin_cov_plugin_data_file(resolved_gates, resolved_env, resolved_artifacts)
    triggers = timing_trigger_paths(entry)
    timing_matches = (
        timing_trigger_matches(
            project_relative_changed_paths(resolved_project, resolved_workdir),
            triggers,
        )
        if triggers
        else []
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
        limits=slots.limits_from_config(config),
        timeouts=gate_timeouts(config),
        with_timing=with_timing,
        timing_required=bool(with_timing or timing_matches),
        timing_matches=timing_matches,
        timing_explicit=timing_explicit,
        acceptance_tag=resolved_tag,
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
    prepared = _inject_pack_pytest_cache(prepared, pytest_cache_dir(ctx.pack))
    prepared = inject_pytest_workers(prepared, workers=ctx.workers)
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


def unit_alias_is_sound(ctx: GateContext, coverage_command: Sequence[str]) -> bool:
    """May this coverage pass stand in for the ``unit`` receipt?

    A coverage pass certifies ``unit`` only when it ran at least the same tests:
    if coverage carries a ``-m`` filter, the unit gate must carry the identical
    expression. A coverage pass with no filter ran everything the unit gate
    would, so it certifies any filter; a filtered coverage pass can never
    certify a differently filtered — let alone an unfiltered — unit gate.
    """
    coverage_marker = pytest_marker_expression(coverage_command)
    if coverage_marker is None:
        return True
    unit_entry = ctx.gates.get("unit")
    if unit_entry is None:
        return False
    return pytest_marker_expression(unit_entry[0]) == coverage_marker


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


def timing_leaf_gates(ctx: GateContext) -> list[str]:
    """Every timing leaf this project configures, in the documented order."""
    return [name for name in COMPOSITE_STEPS["timing"] if name in ctx.gates]


def runnable_timing_leaf_gates(ctx: GateContext) -> list[str]:
    """The configured timing leaves whose capability the project still enables."""
    return [
        name for name in timing_leaf_gates(ctx) if not disabled_capability(ctx, name)
    ]


def _timing_failure(ctx: GateContext, gate_name: str) -> tuple[str, str] | None:
    """``(cause, next)`` when a run must refuse because no timing leaf can run.

    Two runs can never be allowed to look green while running nothing: a
    standalone ``timing`` run with no *runnable* leaf, and a ``full`` run whose
    trigger (or ``--with-timing``) demanded the timing tier while no leaf can
    run.  A leaf that exists in the config but is disabled by a project
    capability (``acceptance_timing`` without ``gherkin``) is not runnable:
    treating it as configured would leave ``full`` green with ``timing_ran``
    false and no proof.  Every refusal happens before any subprocess starts and
    prints the crisp ``ERROR`` / ``CAUSE`` / ``NEXT`` header instead.
    """
    configured = timing_leaf_gates(ctx)
    runnable = runnable_timing_leaf_gates(ctx)
    disabled = [
        f"{name!r} (capability {disabled_capability(ctx, name)!r} is disabled)"
        for name in configured
        if name not in runnable
    ]

    def unavailable() -> str:
        if disabled:
            return (
                f"no configured timing leaf is runnable for project "
                f"{ctx.project_name!r}: " + ", ".join(disabled)
            )
        return (
            f"neither 'unit_timing' nor 'acceptance_timing' is configured for "
            f"project {ctx.project_name!r}"
        )

    def next_step_for(gate: str) -> str:
        if disabled:
            return (
                "enable the disabled capability in config/pack.local.json (or "
                "configure a timing leaf whose capability is on), then re-run: "
                f"python3 tools/gate.py {gate}"
            )
        if gate == "full":
            return (
                "define 'unit_timing' and/or 'acceptance_timing' in "
                "config/pack.local.json, or remove the trigger from "
                "timing_trigger_paths; then re-run: python3 tools/gate.py full"
            )
        return (
            "define 'unit_timing' (for example `python3 -m pytest -q -m "
            '"real_timer or soak" <test-root>`) or `acceptance_timing` in '
            "config/pack.local.json, then re-run: python3 tools/gate.py timing"
        )

    if gate_name == "timing" and not runnable:
        return (
            f"the timing gate has no runnable leaf: {unavailable()}",
            next_step_for("timing"),
        )
    if gate_name == "full" and ctx.timing_required and not runnable:
        reasons: list[str] = []
        if ctx.with_timing:
            reasons.append("`--with-timing` was requested")
        if ctx.timing_matches:
            reasons.append(
                "timing_trigger_paths matched " + ", ".join(ctx.timing_matches)
            )
        cause = (
            "full must run the timing tier because "
            + " and ".join(reasons or ["timing is required"])
            + ", but "
            + unavailable()
        )
        return (cause, next_step_for("full"))
    return None


def _apply_acceptance_tag(command: Sequence[str], tag: str) -> list[str]:
    """Forward ``--tag`` to an acceptance command.

    Every acceptance runner receives ``SWARM_ACCEPTANCE_TAG`` through the
    environment (set in :func:`make_context`); when the command itself invokes
    pytest, the tag is also passed as its marker expression via ``-m <tag>``.
    """
    resolved = list(command)
    if not tag:
        return resolved
    if _pytest_index(resolved) is not None:
        resolved.extend(["-m", tag])
    return resolved


def plan_gate(ctx: GateContext, gate_name: str) -> list[PlannedStep]:
    """Expand *gate_name* into the ordered subprocesses it will run."""
    if gate_name in COMPOSITE_STEPS:
        sequence = list(COMPOSITE_STEPS[gate_name])
        if gate_name == "verify-task" and ctx.acceptance_tag:
            # --tag turns verify-task into a tagged acceptance run too; the
            # loop below still skips it when unconfigured or capability-disabled.
            sequence.append("acceptance")
        if gate_name == "full" and ctx.timing_required and not ctx.timing_explicit:
            # Append the timing tier: it is additive proof, never a replacement
            # for any release step that was already in the plan.  When the
            # caller also requested the explicit ``timing`` gate, that gate
            # owns the tier, so ``full`` must not schedule it twice.
            sequence.extend(timing_leaf_gates(ctx))
        steps: list[PlannedStep] = []
        for sub_gate in sequence:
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
            if sub_gate == "acceptance" and ctx.acceptance_tag:
                command = _apply_acceptance_tag(command, ctx.acceptance_tag)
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
                and unit_alias_is_sound(ctx, prepared)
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
    if gate_name == "acceptance" and ctx.acceptance_tag:
        command = _apply_acceptance_tag(command, ctx.acceptance_tag)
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
    weighted_limits: dict | None = None
    if hasattr(slots, "weighted_limits_from_config"):
        try:
            candidate = slots.weighted_limits_from_config(ctx.config)
        except Exception:  # noqa: BLE001 - optional admission mode
            candidate = None
        if isinstance(candidate, dict):
            weighted_limits = candidate
    if (
        weighted_limits is not None
        and weighted_limits.get("weighted") is True
        and hasattr(slots, "acquire_weighted_slot")
    ):
        slot_context = slots.acquire_weighted_slot(
            ctx.pack,
            step.gate,
            max_weight=weighted_limits.get("max_weight"),
            memory_floor_mb=weighted_limits.get("memory_floor_mb"),
            wait_seconds=weighted_limits.get("slot_wait_seconds"),
            wb_id=_wb_id(),
        )
    else:
        slot_context = slots.acquire_slot(
            ctx.pack,
            step.tier,
            max_slots=slots.max_slots_for(step.tier, ctx.limits),
            wait_seconds=ctx.limits["slot_wait_seconds"],
            gate=step.gate,
            wb_id=_wb_id(),
        )
    with slot_context:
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


_CACHE_ENV_KEYS = ("UV_CACHE_DIR", "RUFF_CACHE_DIR", "CCACHE_DIR")


def _ensure_cache_dirs(ctx: GateContext, steps: Sequence[PlannedStep]) -> None:
    """Create every pack-local cache bucket the planned steps will write.

    Only paths under ``<PACK>/tmp/.cache`` are created here. A configured cache
    outside the pack belongs to the project (or a shared/read-only mirror) and
    is left alone — except ``UV_CACHE_DIR``, which `uv` refuses to start
    without and which the runner has always created.
    """
    root = pack_cache_root(ctx.pack)
    for key in _CACHE_ENV_KEYS:
        raw = str(ctx.env.get(key) or "").strip()
        if not raw:
            continue
        path = Path(raw).expanduser()
        try:
            path.resolve().relative_to(root)
        except ValueError:
            if key == "UV_CACHE_DIR":
                path.mkdir(parents=True, exist_ok=True)
            continue
        path.mkdir(parents=True, exist_ok=True)
    for step in steps:
        for index, part in enumerate(step.command):
            text = str(part)
            raw = ""
            if text == "-o" and index + 1 < len(step.command):
                raw = str(step.command[index + 1])
            elif text.startswith("--override-ini="):
                raw = text.split("=", 1)[1]
            if not raw.startswith("cache_dir="):
                continue
            path = Path(raw.split("=", 1)[1]).expanduser()
            try:
                path.resolve().relative_to(root)
            except ValueError:
                continue
            path.mkdir(parents=True, exist_ok=True)


def run_gate(ctx: GateContext, gate_name: str) -> int:
    """Plan, execute, and receipt one gate. Returns its exit code."""
    timing_failure = _timing_failure(ctx, gate_name)
    if timing_failure:
        cause, next_step = timing_failure
        sys.stderr.write(
            format_failure_header(
                gate_name=gate_name,
                exit_code=EXIT_USAGE,
                duration_seconds=0.0,
                workdir=ctx.workdir,
                cause=cause,
                next_step=next_step,
            )
        )
        sys.stderr.flush()
        return EXIT_USAGE

    steps = plan_gate(ctx, gate_name)
    if not steps:
        print(
            f"gate: no runnable steps for gate {gate_name!r}; "
            f"known: {', '.join(sorted(ctx.gates))}",
            file=sys.stderr,
        )
        return EXIT_USAGE

    if gate_name == "full" and ctx.timing_required:
        appended = [
            step.gate for step in steps if step.gate in COMPOSITE_STEPS["timing"]
        ]
        if appended:
            why = (
                "--with-timing"
                if ctx.with_timing
                else "timing_trigger_paths: " + ", ".join(ctx.timing_matches)
            )
            print(
                f"gate=full timing=required ({why}); appended: {', '.join(appended)}",
                file=sys.stderr,
            )
        elif ctx.timing_explicit:
            print(
                "gate=full timing=deferred "
                "(the explicit 'timing' gate runs the tier once)",
                file=sys.stderr,
            )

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
    _ensure_cache_dirs(ctx, steps)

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
        integrity_cause = ""
        if code == 0 and step.gate in INTEGRITY_GUARDED_STEPS:
            # Fail closed here, before the receipt is written: a green receipt
            # for a run that executed nothing is exactly the lie that surfaces
            # later as hundreds of phantom CRAP points.
            integrity_cause = (
                coverage_integrity_cause(ctx, step, out, err)
                if step.gate == "coverage"
                else lcov_integrity_cause(ctx)
            )
            if integrity_cause:
                code = EXIT_COVERAGE_EMPTY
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
            failing_cause = integrity_cause or summarize_cause(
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
        timing_leaves = set(COMPOSITE_STEPS["timing"])
        timing_ran = any(record["gate"] in timing_leaves for record in records)
        full_receipt = gate_name == "full"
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
            timing_required=ctx.timing_required if full_receipt else None,
            timing_ran=timing_ran if full_receipt or gate_name == "timing" else None,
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
    parser.add_argument(
        "--with-timing",
        action="store_true",
        help="force the timing tier into the full gate plan",
    )
    parser.add_argument(
        "--tag",
        default="",
        metavar="TAG",
        help=(
            "acceptance tag/marker: with verify-task appends acceptance and "
            "exports SWARM_ACCEPTANCE_TAG (pytest commands also get -m TAG)"
        ),
    )
    args = parser.parse_args(cli_args)

    try:
        config = packconfig.load(PACK)
        if args.project:
            os.environ["PACK_PROJECT"] = args.project
        name, _ = packconfig.select(config, pack=PACK)
    except packconfig.ConfigError as error:
        if args.list:
            # Listing the built-in composite gates needs no project config;
            # `--list` stays usable before `sf install` has written one.
            print("\n".join(sorted(COMPOSITE_STEPS)))
            return 0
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
    gates = resolve(project, entry, config=config, artifacts=artifacts, pack=PACK)

    if args.list or not args.gates:
        print("\n".join(gate_names(gates)))
        return 0
    if args.with_timing and "full" not in args.gates:
        print(
            "gate: --with-timing only applies to the 'full' composite gate",
            file=sys.stderr,
        )
        return EXIT_USAGE
    if len(args.gates) > 1 and passthrough:
        print("gate: '--' passthrough requires a single gate", file=sys.stderr)
        return EXIT_USAGE

    timing_explicit = "timing" in args.gates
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
        with_timing=bool(args.with_timing),
        timing_explicit=timing_explicit,
        acceptance_tag=args.tag,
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
