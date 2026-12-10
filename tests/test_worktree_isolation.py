"""A worktree gate must never certify the main checkout (split-brain regression).

``tools/gate.py`` and ``tools/workbench.py`` each built the tree-identity
environment by hand, and the two copies drifted: the workbench exported
``SWARM_WORKTREE``/``SWARM_WORKDIR`` while the gate exported neither.  A gate
subprocess therefore never learned which tree it ran in, so a project harness
that resolves its import roots from the pack config imported the *main* checkout
while the gate's paths were re-anchored into a linked worktree — a green gate
over code the agent never touched.

This is a whole-system test on purpose, because only a real ``import`` can prove
which tree was measured.  It builds a synthetic pack copy (copied ``tools/`` and
a ``tmp/`` so ``<copied pack>/../.wt-<id>`` lands inside ``tmp_path``), a real
two-subtree git repository whose harness anchors ``import app`` on
``SWARM_WORKDIR``, a real ``sf wb create --worktree`` checkout, and real gate
subprocesses.  It then breaks one function *only* inside the worktree and
requires the worktree gate to go red while the main checkout stays green: the
one assertion that fails the moment pytest imports the wrong tree.

Nothing here is hermetic by accident: every file, workbench and worktree lives
under ``tmp_path``, and the test never reads the product checkout.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

PACK = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACK / "tools" / "shared"))

import packconfig

WB_ID = "isolation"
MUTATED_CALC = "def add(a, b):\n    return a - b\n"

pytestmark = [
    pytest.mark.skipif(
        shutil.which("git") is None,
        reason="a real linked worktree needs real git",
    ),
    pytest.mark.skipif(
        importlib.util.find_spec("pytest_cov") is None
        or importlib.util.find_spec("coverage") is None,
        reason="the documented --cov route needs pytest-cov and coverage",
    ),
]

# The synthetic project's harness.  It anchors ``import app`` on the tree the
# gate exports, and falls back to the config's ``project_root`` — the *main*
# checkout — exactly like a product harness written before the export existed.
# That fallback is what turns a missing ``SWARM_WORKDIR`` into a wrong-tree
# import instead of a friendly error, which is the defect under test.
PROJECT_CONFTEST = '''"""Anchor ``import app`` on the tree the gate says it runs in.

Why: the pack config names the *main* checkout, while a gate running in a linked
worktree re-anchors its paths there.  A harness that trusts the config alone
therefore imports the main checkout's ``app`` and certifies untested code;
``SWARM_WORKDIR`` is the fact the gate exports to prevent exactly that.
"""

import json
import os
import sys
from pathlib import Path


def _checkout() -> Path:
    """The tree this run must test: the exported workdir, else the checkout."""
    exported = os.environ.get("SWARM_WORKDIR", "").strip()
    if exported:
        return Path(exported).resolve()
    config_path = os.environ.get("SWARM_CONFIG", "").strip()
    config = json.loads(Path(config_path).read_text(encoding="utf-8"))
    return Path(config["projects"]["alpha"]["project_root"]).resolve()


_IMPORT_ROOT = _checkout() / "alpha"
if str(_IMPORT_ROOT) not in sys.path:
    sys.path.insert(0, str(_IMPORT_ROOT))
'''

# Provenance: a gate that does not export ``SWARM_WORKDIR`` cannot tell this
# suite which tree it is running in, so the assertion fails loudly.
PROJECT_TEST_ENV = '''"""Provenance: the gate must name the tree pytest runs in."""

import os
from pathlib import Path

_TREE = Path(__file__).resolve().parents[3]


def test_swarm_workdir_names_the_tree_pytest_runs_in():
    exported = os.environ.get("SWARM_WORKDIR", "").strip()
    assert exported, "the gate exported no SWARM_WORKDIR: the tree is unnamed"
    assert Path(exported).resolve() == _TREE, (
        f"SWARM_WORKDIR is {exported}, but this test lives under {_TREE}"
    )
'''

PROJECT_TEST_CALC = """from app.calc import add


def test_add_adds():
    assert add(1, 2) == 3
"""


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _git(cwd: Path, *args: str) -> None:
    result = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def _build_repo(root: Path) -> Path:
    """A repository with two subtrees, so project identity is not guessable."""
    repo = root / "repo"
    _write(repo / "alpha" / "app" / "__init__.py", "")
    _write(repo / "alpha" / "app" / "calc.py", "def add(a, b):\n    return a + b\n")
    _write(repo / "alpha" / "tests" / "conftest.py", PROJECT_CONFTEST)
    _write(repo / "alpha" / "tests" / "unit" / "test_calc.py", PROJECT_TEST_CALC)
    _write(repo / "alpha" / "tests" / "unit" / "test_env.py", PROJECT_TEST_ENV)
    _write(repo / "beta" / "app" / "__init__.py", "")
    _write(repo / "beta" / "app" / "thing.py", "def thing():\n    return 'thing'\n")
    _write(
        repo / "beta" / "tests" / "unit" / "test_thing.py",
        "def test_ok():\n    assert True\n",
    )
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "regression@example.com")
    _git(repo, "config", "user.name", "Regression")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    return repo


def _build_pack(tmp_path: Path, repo: Path) -> tuple[Path, Path]:
    """Copy ``tools/`` beside a ``tmp/`` so worktrees stay inside ``tmp_path``.

    The copy is what makes ``wb create --worktree`` hermetic: ``wt_root`` is the
    pack's parent, so a pack at ``<tmp_path>/pack`` puts ``.wt-<id>`` next to it
    instead of next to the real pack.
    """
    pack = tmp_path / "pack"
    shutil.copytree(
        PACK / "tools",
        pack / "tools",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    (pack / "config").mkdir(parents=True)
    (pack / "tmp").mkdir()
    config = {
        "selector_env": "PACK_PROJECT",
        "default_project": "alpha",
        "projects": {
            "alpha": {
                "project_root": str(repo),
                "source_roots": ["alpha/app"],
                "test_paths": ["alpha/tests"],
                "gates_cwd": "alpha",
                "artifacts_root": "<PACK>/tmp/alpha",
                "gates": {
                    "unit": [sys.executable, "-m", "pytest", "-v", "tests/unit"],
                    "coverage": [
                        sys.executable,
                        "-m",
                        "pytest",
                        "-q",
                        "--cov=app",
                        "--cov-branch",
                        "--cov-report=",
                        "tests/unit",
                    ],
                    "lcov": [
                        sys.executable,
                        "-m",
                        "coverage",
                        "lcov",
                        "--data-file",
                        "<ARTIFACTS>/.coverage",
                        "-o",
                        "<ARTIFACTS>/target/coverage/python/lcov.info",
                    ],
                },
            },
            "beta": {
                "project_root": str(repo),
                "source_roots": ["beta/app"],
                "test_paths": ["beta/tests"],
                "gates_cwd": "beta",
                "artifacts_root": "<PACK>/tmp/beta",
                "gates": {
                    # A --cov target nothing imports: the coverage guard must
                    # refuse to read this run as green.
                    "coverage": [
                        sys.executable,
                        "-m",
                        "pytest",
                        "-q",
                        "--cov=ghost_module",
                        "--cov-branch",
                        "--cov-report=",
                        "tests/unit",
                    ]
                },
            },
        },
    }
    config_file = pack / "config" / "pack.json"
    config_file.write_text(json.dumps(config, indent=2), encoding="utf-8")
    return pack, config_file


def _run_from(
    cwd: Path, *args: str, env: dict[str, str]
) -> subprocess.CompletedProcess:
    """Run one pack tool from *cwd*.

    ``run_tool`` always starts at the pack root, and this test has one case whose
    whole subject is the cwd (``sf arch env`` from inside the worktree), so that
    case needs its own launcher with the same ``PACK_PROJECT`` scrubbing.
    """
    environment = dict(os.environ)
    environment.pop("PACK_PROJECT", None)
    environment.update(env)
    return subprocess.run(
        [sys.executable, *map(str, args)],
        cwd=cwd,
        capture_output=True,
        text=True,
        env=environment,
        check=False,
    )


@pytest.fixture(autouse=True)
def _isolate_environment(monkeypatch):
    """A developer's workbench environment must never decide this verdict."""
    for key in (
        "PACK_PROJECT",
        "SWARM_WB",
        "SWARM_WORKDIR",
        "SWARM_WORKTREE",
        "SWARM_ARTIFACTS_DIR",
        "SWARM_CONFIG",
        "COVERAGE_FILE",
        "PYTEST_ADDOPTS",
    ):
        monkeypatch.delenv(key, raising=False)


def test_a_worktree_gate_never_certifies_the_main_checkout(run_tool, tmp_path):
    """Mutate the worktree only: the worktree gate must go red, the checkout green."""
    repo = _build_repo(tmp_path)
    pack, config_file = _build_pack(tmp_path, repo)
    config_env = {"SWARM_CONFIG": str(config_file)}

    created = run_tool(
        pack / "tools" / "sf.py",
        "wb",
        "create",
        WB_ID,
        "--project",
        "alpha",
        "--worktree",
        env=config_env,
    )
    assert created.returncode == 0, created.stderr
    meta = json.loads(
        (pack / "tmp" / "wb" / WB_ID / "meta.json").read_text(encoding="utf-8")
    )
    worktree = Path(meta["worktree_path"])
    assert worktree.is_relative_to(tmp_path.resolve()), worktree
    assert worktree.resolve() != repo.resolve()
    assert (worktree / "alpha" / "app" / "calc.py").is_file()
    # A *linked* worktree: a gitdir file, not a copy of the repository.
    assert (worktree / ".git").is_file()

    worktree_env = {**config_env, "SWARM_WB": WB_ID, "PACK_PROJECT": "alpha"}
    checkout_env = {**config_env, "PACK_PROJECT": "alpha"}
    calc = worktree / "alpha" / "app" / "calc.py"
    pristine_calc = calc.read_text(encoding="utf-8")

    # Assertions 1 (baseline) and 3.  A pristine worktree must be green — a gate
    # that cannot run in a worktree at all fails right here — and the project's
    # own provenance assertion must pass inside it, which only happens when the
    # gate exported SWARM_WORKDIR and it names the worktree pytest runs in.
    pristine = run_tool(pack / "tools" / "gate.py", "unit", env=worktree_env)
    assert pristine.returncode == 0, pristine.stderr
    assert "test_add_adds PASSED" in pristine.stdout
    assert "test_swarm_workdir_names_the_tree_pytest_runs_in PASSED" in (
        pristine.stdout
    )

    checkout = run_tool(pack / "tools" / "gate.py", "unit", env=checkout_env)
    assert checkout.returncode == 0, checkout.stderr
    assert "test_add_adds PASSED" in checkout.stdout

    # Assertion 1, the regression itself.  Break the function only inside the
    # worktree: if pytest imports the main checkout the worktree gate stays
    # green and the first assertion below fails.
    calc.write_text(MUTATED_CALC, encoding="utf-8")
    try:
        mutated_worktree = run_tool(
            pack / "tools" / "gate.py", "unit", env=worktree_env
        )
        assert mutated_worktree.returncode != 0, mutated_worktree.stdout
        assert "assert -1 == 3" in mutated_worktree.stdout

        mutated_checkout = run_tool(
            pack / "tools" / "gate.py", "unit", env=checkout_env
        )
        assert mutated_checkout.returncode == 0, mutated_checkout.stderr
        assert "test_add_adds PASSED" in mutated_checkout.stdout
    finally:
        calc.write_text(pristine_calc, encoding="utf-8")

    # Assertion 2.  Coverage must measure the worktree: every SF path resolves
    # to a file under it, never to the main checkout, and at least one DA record
    # was executed (an all-zero report is the defect's silent signature).
    coverage = run_tool(
        pack / "tools" / "gate.py", "coverage", "lcov", env=worktree_env
    )
    assert coverage.returncode == 0, coverage.stderr
    lcov = (
        pack
        / "tmp"
        / "wb"
        / WB_ID
        / "gates"
        / "target"
        / "coverage"
        / "python"
        / "lcov.info"
    )
    assert lcov.is_file(), coverage.stderr
    report = lcov.read_text(encoding="utf-8").splitlines()
    sources = [line[3:].strip() for line in report if line.startswith("SF:")]
    hits = [int(line.split(",", 1)[1]) for line in report if line.startswith("DA:")]
    assert sources, report[:40]
    # `coverage lcov` writes SF paths relative to the gate's working directory,
    # which is `<worktree>/alpha`; an absolute path resolves the same way.
    for source in sources:
        measured = (worktree / "alpha" / source).resolve()
        assert measured.is_relative_to(worktree), (source, measured)
        assert not measured.is_relative_to(repo.resolve()), (source, measured)
    assert hits, "the LCOV report carries no DA record at all"
    assert any(count > 0 for count in hits), f"the report is all zeros: {hits}"

    # Assertion 4.  Identity resolves per subtree, and fails loudly where two
    # projects claim the same worktree.
    config = packconfig.load(pack)
    cwd = worktree / "beta"
    assert packconfig.select(config, pack, cwd) == ("beta", "cwd")
    assert packconfig.select(config, pack, worktree / "alpha") == ("alpha", "cwd")
    with pytest.raises(packconfig.ConfigError) as undetermined:
        packconfig.select(config, pack, worktree)
    message = str(undetermined.value)
    assert "alpha" in message and "beta" in message, message
    assert "PACK_PROJECT" in message, message
    assert packconfig.select(config, pack, pack) == ("alpha", "default_project")

    # The same worktree case through the CLI, from inside the subtree: with
    # PACK_PROJECT unset, cwd identity is the only thing that can answer.
    arch = _run_from(
        worktree / "beta", pack / "tools" / "sf.py", "arch", "env", env=config_env
    )
    assert arch.returncode == 0, arch.stderr
    assert re.search(r"^project:\s+beta$", arch.stdout, re.MULTILINE), arch.stdout
    assert re.search(r"^selected by:\s+cwd$", arch.stdout, re.MULTILINE), arch.stdout

    # Assertion 5.  Fail-closed coverage guard: a --cov target nothing imports
    # collects no line, so the step must exit 2, carry the guard's own
    # CAUSE/NEXT, and leave no green receipt behind.
    ghost = run_tool(
        pack / "tools" / "gate.py",
        "coverage",
        "--receipt",
        env={**config_env, "PACK_PROJECT": "beta"},
    )
    assert ghost.returncode == 2, ghost.stderr
    assert re.search(
        r"^CAUSE: coverage recorded no executed lines", ghost.stderr, re.MULTILINE
    ), ghost.stderr
    assert re.search(
        r"^NEXT: make the coverage invocation collect tests",
        ghost.stderr,
        re.MULTILINE,
    ), ghost.stderr
    receipt = json.loads(
        (pack / "tmp" / "beta" / "receipts" / "coverage.json").read_text(
            encoding="utf-8"
        )
    )
    assert receipt["exit_code"] == 2, receipt
